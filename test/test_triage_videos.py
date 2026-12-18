# triage_videos の仕様テスト（完全オフライン。ネットワーク・実APIキーは使わない）
# 実行: リポジトリルートで  python -m unittest discover -s test
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from urllib import error

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import triage_videos  # noqa: E402

SECRET = "AIzaSECRETKEY1234567890"
ID1, ID2, ID3 = "9hE5-98ZeCg", "jNQXAC9IVRw", "dQw4w9WgXcQ"
URL1 = f"https://www.youtube.com/watch?v={ID1}"
URL2 = f"https://youtu.be/{ID2}"
URL3 = f"https://www.youtube.com/shorts/{ID3}"


def make_response(noul=0.9, density="visual_heavy", mode="full", conf=0.95):
    return {
        "answers": {
            "matches_topic": {"type": "noul", "noul": noul, "confidence": conf},
            "visual_density": {"type": "choice", "choice": density, "confidence": conf,
                               "probabilities": {density: conf}},
            "recommended_mode": {"type": "choice", "choice": mode, "confidence": conf,
                                 "probabilities": {mode: conf}},
        },
        "usage": {"total_output_tokens": 0},
    }


class FakeResponse:
    def __init__(self, data):
        self._body = json.dumps(data).encode("utf-8") if not isinstance(data, bytes) else data

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code, body="boom"):
    return error.HTTPError("u", code, "msg", {}, io.BytesIO(body.encode("utf-8")))


def run_main(argv, env_key=SECRET):
    out, err = io.StringIO(), io.StringIO()
    patches = [mock.patch.object(triage_videos.video2md, "get_api_key", return_value=env_key)]
    with patches[0], redirect_stdout(out), redirect_stderr(err):
        code = triage_videos.main(argv)
    return code, out.getvalue(), err.getvalue()


class TestUrlValidation(unittest.TestCase):
    def test_normalizes_and_dedupes(self):
        videos = triage_videos.normalize_urls(
            [URL1 + "&t=10s&si=x", f"https://youtu.be/{ID1}", URL2]
        )
        self.assertEqual(
            videos,
            [(ID1, f"https://www.youtube.com/watch?v={ID1}"),
             (ID2, f"https://www.youtube.com/watch?v={ID2}")],
        )

    def test_rejects_invalid_and_local_paths(self):
        for bad in ["https://example.com/watch?v=abcdefghijk", "C:\\videos\\a.mp4",
                    "/tmp/a.mp4", "not a url", "file:///C:/a.mp4",
                    "file://youtu.be/abcdefghijk", "ftp://youtube.com/watch?v=abcdefghijk", ""]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                triage_videos.normalize_urls([URL1, bad])

    def test_invalid_url_exits_2_without_api_call(self):
        with mock.patch.object(triage_videos.request, "urlopen") as urlopen:
            code, out, err = run_main(["--topic", "t", URL1, "C:\\a.mp4"])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()
        self.assertEqual(out, "")

    def test_requires_urls_and_topic(self):
        code, _, _ = run_main(["--topic", "t"])
        self.assertEqual(code, 2)
        with self.assertRaises(SystemExit) as ctx, redirect_stderr(io.StringIO()):
            triage_videos.main([URL1])
        self.assertEqual(ctx.exception.code, 2)

    def test_threshold_and_topic_bounds(self):
        self.assertEqual(run_main(["--topic", "t", "--threshold", "1.5", URL1])[0], 2)
        self.assertEqual(run_main(["--topic", "t", "--threshold", "-0.1", URL1])[0], 2)
        self.assertEqual(run_main(["--topic", "   ", URL1])[0], 2)
        self.assertEqual(run_main(["--topic", "x" * 2001, URL1])[0], 2)


class TestUrlFile(unittest.TestCase):
    def test_reads_lines_skipping_comments_and_blanks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "urls.txt"
            path.write_text(f"\ufeff# comment\n\n{URL1}\n  {URL2}  \n", encoding="utf-8")
            self.assertEqual(triage_videos.read_url_file(path), [URL1, URL2])

    def test_url_file_combined_with_args_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "urls.txt"
            path.write_text(f"{URL2}\n{URL1}\n", encoding="utf-8")
            code, out, _ = run_main(
                ["--dry-run", "--json", "--topic", "t", URL1, URL3, "--url-file", str(path)]
            )
        self.assertEqual(code, 0)
        requests = json.loads(out)["requests"]
        self.assertEqual(len(requests), 3)  # URL1 は重複排除

    def test_missing_url_file_exits_2(self):
        code, _, err = run_main(["--topic", "t", "--url-file", "Z:\\nope\\urls.txt"])
        self.assertEqual(code, 2)

    def test_invalid_line_in_file_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "urls.txt"
            path.write_text(f"{URL1}\nhttps://evil.example/x\n", encoding="utf-8")
            code, _, _ = run_main(["--topic", "t", "--url-file", str(path)])
        self.assertEqual(code, 2)


class TestPayload(unittest.TestCase):
    def test_payload_shape(self):
        payload = triage_videos.build_payload(URL1, "Pythonの入門")
        self.assertEqual(payload["model"], "gemini-decision-2")
        self.assertEqual(
            payload["input"],
            [{"type": "video", "uri": URL1, "mime_type": "video/mp4", "resolution": "low"}],
        )
        questions = payload["questions"]
        self.assertEqual(set(questions), {"matches_topic", "visual_density", "recommended_mode"})
        self.assertEqual(questions["matches_topic"]["type"], "noul")
        self.assertIn("Pythonの入門", questions["matches_topic"]["instructions"])
        self.assertEqual(questions["visual_density"]["type"], "choice")
        self.assertEqual(
            set(questions["visual_density"]["criteria"]),
            {"visual_heavy", "audio_mostly", "low_value"},
        )
        self.assertEqual(set(questions["recommended_mode"]["criteria"]), {"full", "digest", "skip"})

    def test_resolution_medium_and_invalid(self):
        payload = triage_videos.build_payload(URL1, "t", "medium")
        self.assertEqual(payload["input"][0]["resolution"], "medium")
        with self.assertRaises(ValueError):
            triage_videos.build_payload(URL1, "t", "high")

    def test_dry_run_text_and_no_key_needed(self):
        with mock.patch.object(triage_videos.request, "urlopen") as urlopen, \
                mock.patch.object(triage_videos.video2md, "get_api_key") as get_key:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = triage_videos.main(["--dry-run", "--topic", "日本語テーマ", URL1])
        self.assertEqual(code, 0)
        urlopen.assert_not_called()
        get_key.assert_not_called()
        self.assertIn("gemini-decision-2", out.getvalue())
        self.assertIn("日本語テーマ", out.getvalue())

    def test_resolution_cli_choice(self):
        code, out, _ = run_main(
            ["--dry-run", "--json", "--resolution", "medium", "--topic", "t", URL1]
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["requests"][0]["input"][0]["resolution"], "medium")
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            triage_videos.main(["--resolution", "high", "--topic", "t", URL1])


class TestParseResponse(unittest.TestCase):
    def test_parses_normal(self):
        parsed = triage_videos.parse_response(make_response(0.8, "audio_mostly", "digest", 0.9))
        self.assertEqual(parsed["matches_topic"], 0.8)
        self.assertEqual(parsed["visual_density"], "audio_mostly")
        self.assertEqual(parsed["recommended_mode"], "digest")
        self.assertEqual(parsed["confidence"], 0.9)

    def test_noul_full_range_accepted(self):
        for value in (0, 0.0, 1, 1.0, 0.001, 0.999):
            with self.subTest(value=value):
                parsed = triage_videos.parse_response(make_response(noul=value))
                self.assertEqual(parsed["matches_topic"], float(value))

    def test_noul_out_of_range_or_wrong_type_rejected(self):
        for value in (-0.01, 1.01, "0.5", None, True):
            with self.subTest(value=value), self.assertRaises(triage_videos.TriageParseError):
                triage_videos.parse_response(make_response(noul=value))

    def test_noul_confidence_derived_when_missing(self):
        resp = make_response(noul=0.2)
        del resp["answers"]["matches_topic"]["confidence"]
        del resp["answers"]["visual_density"]["confidence"]
        del resp["answers"]["recommended_mode"]["confidence"]
        # choice の confidence 欠落時は probabilities[choice] (=0.95) を使い、min(0.8, 0.95, 0.95) = 0.8
        self.assertAlmostEqual(triage_videos.parse_response(resp)["confidence"], 0.8)
        # choice の確率が低い場合は低信頼として反映される
        resp["answers"]["recommended_mode"]["probabilities"] = {"full": 0.35}
        self.assertAlmostEqual(triage_videos.parse_response(resp)["confidence"], 0.35)

    def test_choice_from_probabilities_when_choice_missing(self):
        resp = make_response()
        resp["answers"]["recommended_mode"] = {
            "probabilities": {"full": 0.1, "digest": 0.7, "skip": 0.2}, "confidence": 0.7
        }
        self.assertEqual(triage_videos.parse_response(resp)["recommended_mode"], "digest")

    def test_invalid_probabilities_raise_parse_error_not_type_error(self):
        resp = make_response()
        resp["answers"]["recommended_mode"] = {"probabilities": {"full": None, "skip": 0.2}}
        with self.assertRaises(triage_videos.TriageParseError):
            triage_videos.parse_response(resp)
        # confidence も probabilities も欠落していれば TriageParseError
        resp2 = make_response()
        resp2["answers"]["recommended_mode"] = {"choice": "full"}
        with self.assertRaises(triage_videos.TriageParseError):
            triage_videos.parse_response(resp2)

    def test_malformed_rejected(self):
        for bad in (None, [], {}, {"answers": []}, {"answers": {}},
                    make_response(density="unknown_label"), make_response(mode="maybe")):
            with self.subTest(bad=bad), self.assertRaises(triage_videos.TriageParseError):
                triage_videos.parse_response(bad)

    def test_confidence_out_of_range_rejected(self):
        with self.assertRaises(triage_videos.TriageParseError):
            triage_videos.parse_response(make_response(conf=1.5))


class TestRecommendation(unittest.TestCase):
    def rec(self, noul, density, mode, threshold=0.65):
        parsed = triage_videos.parse_response(make_response(noul, density, mode))
        return triage_videos.decide_recommendation(parsed, threshold)

    def test_threshold_boundary_inclusive(self):
        self.assertEqual(self.rec(0.65, "visual_heavy", "full"), "full")
        self.assertEqual(self.rec(0.6499, "visual_heavy", "full"), "skip")
        self.assertEqual(self.rec(0.0, "visual_heavy", "full", threshold=0.0), "full")
        self.assertEqual(self.rec(1.0, "visual_heavy", "full", threshold=1.0), "full")
        self.assertEqual(self.rec(0.99, "visual_heavy", "full", threshold=1.0), "skip")

    def test_skip_conditions(self):
        self.assertEqual(self.rec(0.95, "low_value", "full"), "skip")
        self.assertEqual(self.rec(0.95, "visual_heavy", "skip"), "skip")
        self.assertEqual(self.rec(0.95, "audio_mostly", "digest"), "digest")


class TestCallAndTriage(unittest.TestCase):
    def test_request_headers_and_body(self):
        with mock.patch.object(
            triage_videos.request, "urlopen", return_value=FakeResponse(make_response())
        ) as urlopen:
            triage_videos.call_decisions(triage_videos.build_payload(URL1, "t"), SECRET)
        req = urlopen.call_args.args[0]
        self.assertEqual(req.full_url, "https://generativelanguage.googleapis.com/v1beta/decisions")
        self.assertEqual(req.get_method(), "POST")
        # リダイレクト先へ引き継がれない unredirected_hdrs に設定されていること
        self.assertEqual(req.get_header("X-goog-api-key"), SECRET)
        self.assertIn("X-goog-api-key", req.unredirected_hdrs)
        self.assertNotIn("X-goog-api-key", req.headers)
        self.assertNotIn(SECRET, req.data.decode("utf-8"))
        self.assertNotIn(SECRET, req.full_url)

    def test_auth_error_stops_remaining_and_safety_code_distinguished(self):
        effects = [http_error(403, "forbidden"), FakeResponse(make_response())]
        with mock.patch.object(triage_videos.request, "urlopen", side_effect=effects) as urlopen:
            results = triage_videos.triage([(ID1, URL1), (ID2, URL2)], "t", SECRET)
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(results[0]["http_status"], 403)
        self.assertEqual(results[1]["status"], "not_attempted")

        safety_body = json.dumps({"error": {"code": "safety", "message": "blocked"}})
        with mock.patch.object(triage_videos.request, "urlopen", side_effect=[http_error(400, safety_body)]):
            results = triage_videos.triage([(ID1, URL1)], "t", SECRET)
        self.assertIn("安全フィルタ", results[0]["error"])
        self.assertIn("safety", results[0]["error"])

    def test_partial_failure_continues(self):
        effects = [
            FakeResponse(make_response(0.9, "visual_heavy", "full")),
            http_error(400, "video unavailable"),
            TimeoutError(),
            FakeResponse(make_response(0.7, "audio_mostly", "digest", 0.5)),
        ]
        videos = [(ID1, URL1), (ID2, URL2), (ID3, URL3), ("abcdefghijk", "https://www.youtube.com/watch?v=abcdefghijk")]
        with mock.patch.object(triage_videos.request, "urlopen", side_effect=effects):
            results = triage_videos.triage(videos, "t", SECRET)
        self.assertEqual([r["status"] for r in results], ["ok", "error", "error", "ok"])
        self.assertIn("HTTP 400", results[1]["error"])
        self.assertIn("タイムアウト", results[2]["error"])
        self.assertEqual(results[0]["recommendation"], "full")
        self.assertFalse(results[0]["low_confidence"])
        self.assertTrue(results[3]["low_confidence"])
        self.assertEqual(results[3]["recommendation"], "digest")

    def test_429_reported_and_stops_remaining(self):
        effects = [http_error(429, "quota"), FakeResponse(make_response())]
        videos = [(ID1, URL1), (ID2, URL2)]
        with mock.patch.object(triage_videos.request, "urlopen", side_effect=effects) as urlopen:
            results = triage_videos.triage(videos, "t", SECRET)
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(results[0]["http_status"], 429)
        self.assertIn("429", results[0]["error"])
        self.assertEqual(results[1]["status"], "not_attempted")

    def test_network_and_bad_json_errors(self):
        for effect, expect in [
            (error.URLError("dns"), "接続"),
            (ConnectionResetError("reset"), "通信"),
            (FakeResponse(b"not json"), "JSON"),
            (FakeResponse({"unexpected": 1}), "解釈"),
        ]:
            with self.subTest(expect=expect), mock.patch.object(
                triage_videos.request, "urlopen", side_effect=[effect]
            ):
                results = triage_videos.triage([(ID1, URL1)], "t", SECRET)
            self.assertEqual(results[0]["status"], "error")
            self.assertIn(expect, results[0]["error"])

    def test_api_key_never_exposed(self):
        leaky = [
            http_error(403, f"bad key {SECRET}"),
            error.URLError(f"failed with {SECRET}"),
            ConnectionResetError(f"reset {SECRET}"),
        ]
        for effect in leaky:
            with mock.patch.object(triage_videos.request, "urlopen", side_effect=[effect]):
                code, out, err = run_main(["--topic", "t", "--json", URL1])
            self.assertEqual(code, 4)
            self.assertNotIn(SECRET, out + err)
        with mock.patch.object(
            triage_videos.request, "urlopen", return_value=FakeResponse(make_response())
        ):
            code, out, err = run_main(["--topic", "t", URL1])
        self.assertEqual(code, 0)
        self.assertNotIn(SECRET, out + err)


class TestOutput(unittest.TestCase):
    def test_table_output(self):
        effects = [FakeResponse(make_response(0.9)), FakeResponse(make_response(0.3, conf=0.55))]
        with mock.patch.object(triage_videos.request, "urlopen", side_effect=effects):
            code, out, _ = run_main(["--topic", "t", URL1, URL2])
        self.assertEqual(code, 0)
        self.assertIn("| URL | 関連度 | 視覚密度 | 推奨 | 信頼度 |", out)
        self.assertIn(f"watch?v={ID1} | 0.90 | visual_heavy | full | 0.95", out)
        self.assertIn("skip（モデル推奨: full）", out)
        self.assertIn("低信頼", out)

    def test_json_output_with_failure_exit_4(self):
        effects = [http_error(400), FakeResponse(make_response(1.0, "visual_heavy", "full"))]
        with mock.patch.object(triage_videos.request, "urlopen", side_effect=effects):
            code, out, _ = run_main(["--topic", "t", "--json", "--threshold", "0.8", URL1, URL2])
        self.assertEqual(code, 4)
        doc = json.loads(out)
        self.assertEqual(doc["model"], "gemini-decision-2")
        self.assertEqual(doc["threshold"], 0.8)
        self.assertEqual(doc["results"][0]["status"], "error")
        self.assertEqual(doc["results"][1]["matches_topic"], 1.0)
        self.assertEqual(doc["results"][1]["recommendation"], "full")


if __name__ == "__main__":
    unittest.main()
