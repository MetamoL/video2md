"""複数の公開YouTube URLを、本解析（video2md.py）に回す価値があるか一括で選別する前処理ツール。

Gemini Decision 2（POST /v1beta/decisions）に、動画1本あたり1回の呼び出しで
「テーマに合うか」「映像情報が多いか」「推奨モード」を低解像度で尋ねる。
video2md.py本体・MCPサーバーには影響しない独立スクリプト。標準ライブラリのみ。
"""

from __future__ import annotations

import argparse
import http.client
import json
from pathlib import Path
import sys
from typing import Any
from urllib import error, parse, request

import video2md


DECISIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
DECISION_MODEL = "gemini-decision-2"
RESOLUTIONS = ("low", "medium")
DEFAULT_RESOLUTION = "low"
DEFAULT_THRESHOLD = 0.65
LOW_CONFIDENCE = 0.6
REQUEST_TIMEOUT = 180
TOPIC_MAX_CHARS = 2000
SAFETY_CODES = frozenset({"safety", "prohibited_content", "blocklist", "image_safety", "content_blocked"})

VISUAL_DENSITY_CRITERIA = {
    "visual_heavy": "スライド・コード・図表・画面操作など映像情報が多く、映像付き本解析の価値が高い",
    "audio_mostly": "雑談・ラジオ・顔出しトーク中心で、音声・要約（--digest）で十分",
    "low_value": "釣り・内容希薄・目的外で解析不要",
}
RECOMMENDED_MODE_CRITERIA = {
    "full": "通常モード（video2md.py）で全文・映像を詳しく解析すべき",
    "digest": "--digest モードで要点抽出で十分",
    "skip": "本解析をスキップすべき",
}


class TriageAPIError(Exception):
    """Decisions APIから正常な応答を得られなかったことを表す（秘密値は含めない）。"""

    def __init__(self, status: int | None, message: str, error_code: str = "") -> None:
        self.status = status
        self.message = message
        self.error_code = error_code
        super().__init__(message)


class TriageParseError(ValueError):
    """Decisions APIの応答が想定の形でないことを表す。"""


def _stderr(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _redact(text: str, api_key: str | None) -> str:
    if api_key:
        text = text.replace(api_key, "***")
    return text


# ---------------------------------------------------------------- 入力

def read_url_file(path: Path) -> list[str]:
    """1行1URLのファイルを読む。空行と # で始まる行は無視する。"""

    text = path.read_text(encoding="utf-8-sig", errors="replace")
    urls = []
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            urls.append(line)
    return urls


def normalize_urls(inputs: list[str]) -> list[tuple[str, str]]:
    """入力を検証し、(動画ID, 標準形URL) を重複なしで返す。不正が1つでもあればValueError。"""

    invalid = []
    seen: set[str] = set()
    result: list[tuple[str, str]] = []
    for item in inputs:
        stripped = item.strip()
        scheme = parse.urlsplit(stripped).scheme.lower()
        video_id = video2md.extract_video_id(stripped) if scheme in ("http", "https") else None
        if video_id is None:
            invalid.append(item if len(item) <= 120 else item[:117] + "...")
            continue
        if video_id in seen:
            continue
        seen.add(video_id)
        result.append((video_id, video2md.canonical_video_url(video_id)))
    if invalid:
        raise ValueError(
            "対応しているYouTube動画のURLではありません（API送信前に中止しました）: "
            + " / ".join(invalid)
        )
    return result


# ---------------------------------------------------------------- 要求・応答

def build_payload(url: str, topic: str, resolution: str = DEFAULT_RESOLUTION) -> dict[str, Any]:
    """1動画分のDecisions API要求本文を組み立てる。"""

    if resolution not in RESOLUTIONS:
        raise ValueError(f"未対応の解像度です: {resolution}")
    return {
        "model": DECISION_MODEL,
        "input": [
            {"type": "video", "uri": url, "mime_type": "video/mp4", "resolution": resolution}
        ],
        "questions": {
            "matches_topic": {
                "type": "noul",
                "instructions": (
                    "この動画は、次のテーマ・調査目的に直接役立つ実質的な内容を含んでいるか："
                    + topic
                ),
            },
            "visual_density": {
                "type": "choice",
                "instructions": "この動画の映像情報の多さと解析価値を分類してください。",
                "criteria": dict(VISUAL_DENSITY_CRITERIA),
            },
            "recommended_mode": {
                "type": "choice",
                "instructions": "この動画をvideo2md.pyで本解析する場合の推奨モードを選んでください。",
                "criteria": dict(RECOMMENDED_MODE_CRITERIA),
            },
        },
    }


def _unit_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TriageParseError(f"{name} が数値ではありません")
    number = float(value)
    if not 0.0 <= number <= 1.0:
        raise TriageParseError(f"{name} が0〜1の範囲外です: {number}")
    return number


def _parse_choice(answer: object, name: str, options: dict[str, str]) -> tuple[str, float]:
    if not isinstance(answer, dict):
        raise TriageParseError(f"{name} の回答がありません")
    if answer.get("type", "choice") != "choice":
        raise TriageParseError(f"{name} の回答型が想定外です")
    raw_probs = answer.get("probabilities")
    validated_probs: dict[str, float] = {}
    if raw_probs is not None:
        if not isinstance(raw_probs, dict):
            raise TriageParseError(f"{name}.probabilities の形式が不正です")
        for k, v in raw_probs.items():
            if not isinstance(k, str) or k not in options:
                raise TriageParseError(f"{name}.probabilities に想定外のキーがあります")
            validated_probs[k] = _unit_number(v, f"{name}.probabilities[{k}]")
    choice = answer.get("choice")
    if choice is None:
        if not validated_probs:
            raise TriageParseError(f"{name} の選択肢がありません")
        choice = max(validated_probs, key=lambda k: validated_probs[k])
    if not isinstance(choice, str) or choice not in options:
        raise TriageParseError(f"{name} の選択肢が想定外です")
    confidence = answer.get("confidence")
    if confidence is not None:
        conf_val = _unit_number(confidence, f"{name}.confidence")
    elif choice in validated_probs:
        conf_val = validated_probs[choice]
    else:
        raise TriageParseError(f"{name} の信頼度がありません")
    return choice, conf_val


def parse_response(resp: object) -> dict[str, Any]:
    """Decisions APIの応答を、検証済みの判定結果にする。

    noul は [0, 1] 全域をそのまま受け入れる（0.01〜0.99を前提にしない）。
    """

    answers = resp.get("answers") if isinstance(resp, dict) else None
    if not isinstance(answers, dict):
        raise TriageParseError("応答に answers がありません")

    noul_answer = answers.get("matches_topic")
    if not isinstance(noul_answer, dict):
        raise TriageParseError("matches_topic の回答がありません")
    if noul_answer.get("type", "noul") != "noul":
        raise TriageParseError("matches_topic の回答型が想定外です")
    relevance = _unit_number(noul_answer.get("noul"), "matches_topic.noul")
    noul_confidence = noul_answer.get("confidence")
    if noul_confidence is None:
        noul_confidence_value = max(relevance, 1.0 - relevance)
    else:
        noul_confidence_value = _unit_number(noul_confidence, "matches_topic.confidence")

    density, density_conf = _parse_choice(
        answers.get("visual_density"), "visual_density", VISUAL_DENSITY_CRITERIA
    )
    mode, mode_conf = _parse_choice(
        answers.get("recommended_mode"), "recommended_mode", RECOMMENDED_MODE_CRITERIA
    )
    return {
        "matches_topic": relevance,
        "visual_density": density,
        "recommended_mode": mode,
        "confidence": min(noul_confidence_value, density_conf, mode_conf),
        "confidence_by_question": {
            "matches_topic": noul_confidence_value,
            "visual_density": density_conf,
            "recommended_mode": mode_conf,
        },
    }


def decide_recommendation(parsed: dict[str, Any], threshold: float) -> str:
    """関連度・視覚密度・推奨モードから、最終的な full / digest / skip を決める。"""

    if parsed["matches_topic"] < threshold:
        return "skip"
    if parsed["recommended_mode"] == "skip" or parsed["visual_density"] == "low_value":
        return "skip"
    return parsed["recommended_mode"]


# ---------------------------------------------------------------- 通信

def _valid_api_key(api_key: str) -> bool:
    return bool(api_key) and all(33 <= ord(ch) <= 126 for ch in api_key)


def call_decisions(payload: dict[str, Any], api_key: str, timeout: float = REQUEST_TIMEOUT) -> Any:
    """Decisions APIを1回呼ぶ。再試行はしない（課金・送信を増やさない）。"""

    if not _valid_api_key(api_key):
        raise TriageAPIError(401, "APIキーに無効な文字が含まれています", "API_KEY_INVALID")
    try:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = request.Request(
            DECISIONS_ENDPOINT,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        # リダイレクト先へAPIキーが自動転送されないよう非リダイレクトヘッダーとして付与する
        req.add_unredirected_header("x-goog-api-key", api_key)
    except (ValueError, UnicodeEncodeError):
        raise TriageAPIError(None, "リクエストの組み立てに失敗しました") from None

    try:
        with request.urlopen(req, timeout=timeout) as response:
            body = response.read()
    except error.HTTPError as exc:
        raw_text = ""
        err_code = ""
        try:
            raw_text = exc.read().decode("utf-8", errors="replace")
            try:
                err_obj = json.loads(raw_text).get("error", {})
                err_code = str(err_obj.get("code") or "")
                raw_text = str(err_obj.get("message") or raw_text)
            except (ValueError, AttributeError):
                pass
        except (OSError, http.client.HTTPException):
            raw_text = ""
        detail = _redact(raw_text, api_key)[:500]
        raise TriageAPIError(exc.code, detail, err_code) from None
    except error.URLError as exc:
        raise TriageAPIError(
            None, _redact(f"接続に失敗しました: {exc.reason}", api_key)
        ) from None
    except TimeoutError:
        raise TriageAPIError(None, "タイムアウトしました") from None
    except (http.client.HTTPException, OSError) as exc:
        raise TriageAPIError(None, _redact(f"通信に失敗しました: {exc}", api_key)) from None
    except (ValueError, UnicodeEncodeError):
        raise TriageAPIError(None, "リクエストの組み立てに失敗しました") from None

    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise TriageAPIError(None, "応答をJSONとして解釈できません") from None


def _is_fatal_api_error(exc: TriageAPIError) -> bool:
    if exc.status in (401, 403, 429):
        return True
    if exc.status == 400 and (
        exc.error_code.upper() == "API_KEY_INVALID" or "api key" in exc.message.lower()
    ):
        return True
    return False


def _describe_error(exc: TriageAPIError) -> str:
    if exc.status == 429:
        return "HTTP 429: レート制限またはクォータ超過"
    if exc.status in (401, 403):
        return f"HTTP {exc.status}: APIキー認証エラー（GEMINI_API_KEYを確認してください）: {exc.message[:200]}"
    if exc.status == 400:
        if exc.error_code.lower() in SAFETY_CODES:
            return f"HTTP 400: 安全フィルタにより拒否されました（{exc.error_code}）: {exc.message[:200]}"
        if exc.error_code.upper() == "API_KEY_INVALID" or "api key" in exc.message.lower():
            return f"HTTP 400: APIキーが無効です: {exc.message[:200]}"
        return f"HTTP 400: リクエスト不正または動画取得不可: {exc.message[:200]}"
    if exc.status is not None:
        return f"HTTP {exc.status}: {exc.message[:200]}"
    return exc.message


def triage(
    videos: list[tuple[str, str]],
    topic: str,
    api_key: str,
    resolution: str = DEFAULT_RESOLUTION,
    threshold: float = DEFAULT_THRESHOLD,
) -> list[dict[str, Any]]:
    """動画ごとに判定する。1本の失敗は記録して続行し、429・認証失敗では以降を中止して報告する。"""

    results: list[dict[str, Any]] = []
    stop_reason: str | None = None
    for video_id, url in videos:
        item: dict[str, Any] = {"url": url, "video_id": video_id}
        if stop_reason is not None:
            item.update(status="not_attempted", error=f"{stop_reason} のため未実行")
            results.append(item)
            continue
        try:
            raw = call_decisions(build_payload(url, topic, resolution), api_key)
            parsed = parse_response(raw)
        except TriageAPIError as exc:
            item.update(status="error", error=_describe_error(exc), http_status=exc.status)
            if _is_fatal_api_error(exc):
                stop_reason = f"HTTP {exc.status}" if exc.status is not None else "致命的エラー"
        except TriageParseError as exc:
            item.update(status="error", error=f"応答を解釈できません: {exc}")
        else:
            item.update(parsed)
            item["status"] = "ok"
            item["low_confidence"] = parsed["confidence"] < LOW_CONFIDENCE
            item["recommendation"] = decide_recommendation(parsed, threshold)
        results.append(item)
    return results


# ---------------------------------------------------------------- 出力

def format_table(results: list[dict[str, Any]]) -> str:
    header = "| URL | 関連度 | 視覚密度 | 推奨 | 信頼度 |"
    lines = [header, "|---|---|---|---|---|"]
    notes: list[str] = []
    for item in results:
        if item["status"] != "ok":
            lines.append(f"| {item['url']} | - | - | - | - |")
            notes.append(f"{item['url']}: {item['error']}")
            continue
        confidence = f"{item['confidence']:.2f}"
        if item["low_confidence"]:
            confidence += " ※低信頼"
            notes.append(f"{item['url']}: 信頼度が{LOW_CONFIDENCE}未満です。参考程度にしてください。")
        recommendation = item["recommendation"]
        if recommendation != item["recommended_mode"]:
            recommendation += f"（モデル推奨: {item['recommended_mode']}）"
        lines.append(
            f"| {item['url']} | {item['matches_topic']:.2f} | {item['visual_density']} "
            f"| {recommendation} | {confidence} |"
        )
    if notes:
        lines.append("")
        lines.extend(f"- {note}" for note in notes)
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="複数のYouTube URLを、video2md.pyで本解析する価値があるかGemini Decision 2で一括選別します。"
    )
    parser.add_argument("urls", metavar="URL", nargs="*", help="公開YouTube動画のURL")
    parser.add_argument("--topic", required=True, help="調べたいテーマ・条件")
    parser.add_argument("--url-file", type=Path, help="1行1URLのファイル（空行と # 行は無視）")
    parser.add_argument(
        "--resolution", choices=RESOLUTIONS, default=DEFAULT_RESOLUTION, help="動画の入力解像度"
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_THRESHOLD,
        help=f"本解析に回す関連度の下限（0〜1、既定 {DEFAULT_THRESHOLD}）",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="APIを呼ばず、送信予定の内容だけを表示する"
    )
    parser.add_argument("--json", action="store_true", help="JSONで出力する")
    return parser


def _run(argv: list[str] | None) -> int:
    args = _parser().parse_args(argv)

    topic = args.topic.strip()
    if not topic or len(topic) > TOPIC_MAX_CHARS:
        _stderr(f"エラー: --topic は1〜{TOPIC_MAX_CHARS}文字で指定してください。")
        return 2
    if not 0.0 <= args.threshold <= 1.0:
        _stderr("エラー: --threshold は0〜1で指定してください。")
        return 2

    inputs = list(args.urls)
    if args.url_file is not None:
        try:
            inputs.extend(read_url_file(args.url_file))
        except OSError as exc:
            _stderr(f"エラー: URLファイルを読めません: {exc}")
            return 2
    if not inputs:
        _stderr("エラー: URLを1つ以上指定してください（引数または --url-file）。")
        return 2
    try:
        videos = normalize_urls(inputs)
    except ValueError as exc:
        _stderr(f"エラー: {exc}")
        return 2

    if args.dry_run:
        requests = [build_payload(url, topic, args.resolution) for _, url in videos]
        if args.json:
            print(json.dumps({"dry_run": True, "requests": requests}, ensure_ascii=False, indent=2))
        else:
            print(f"dry-run: {len(requests)} 件（API送信なし） endpoint={DECISIONS_ENDPOINT}")
            for payload in requests:
                print(json.dumps(payload, ensure_ascii=False))
        return 0

    api_key = video2md.get_api_key()
    _stderr(f"Decision 2で{len(videos)}本を選別中…")
    results = triage(videos, topic, api_key, args.resolution, args.threshold)

    if args.json:
        document = {
            "topic": topic,
            "model": DECISION_MODEL,
            "resolution": args.resolution,
            "threshold": args.threshold,
            "results": results,
        }
        print(json.dumps(document, ensure_ascii=False, indent=2))
    else:
        print(format_table(results))
    return 0 if all(item["status"] == "ok" for item in results) else 4


def main(argv: list[str] | None = None) -> int:
    video2md._reconfigure_streams()
    try:
        return _run(argv)
    except KeyboardInterrupt:
        _stderr("中断しました")
        return 130


if __name__ == "__main__":
    sys.exit(main())
