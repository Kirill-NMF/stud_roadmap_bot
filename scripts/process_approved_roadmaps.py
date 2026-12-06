#!/usr/bin/env python3
"""Generate roadmap articles for runs approved through Telegram."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


DEFAULT_RUNS_DIR = "/var/lib/zoom-audio-pipeline/runs"
DEFAULT_EVENTS_FILE = "/var/log/zoom-audio-pipeline/events.jsonl"
DEFAULT_ARTICLE_SCRIPT = "/usr/local/bin/generate-article-with-gemini-rewrite"
DEFAULT_NOTIFY_SCRIPT = "/usr/local/bin/telegram-roadmap-notify"
DEFAULT_MARKDOWN_TO_HTML = "/usr/local/bin/roadmap-markdown-to-html"
DEFAULT_RETRY_BASE_SECONDS = 120
DEFAULT_RETRY_MAX_SECONDS = 1800
MAX_GEMINI_ATTEMPTS = 3


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def append_event(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    event = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **event}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def notify(script_path: str, args: list[str]) -> None:
    if not script_path:
        return
    try:
        subprocess.run([script_path, *args], check=True)
    except Exception as error:
        print(f"telegram_notify_error: {error!r}", file=sys.stderr)


def save_json(path: Path, value: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def notify_article_if_needed(
    status_path: Path,
    status: dict[str, Any],
    notify_script: str,
    audio_name: str,
    run_dir: Path,
) -> None:
    if status.get("article_notified_at"):
        return
    notify_args = ["--stage", "article_ready", "--audio", str(audio_name), "--run-dir", str(run_dir)]
    if status.get("telegram_chat_id"):
        notify_args = ["--chat-id", str(status["telegram_chat_id"]), *notify_args]
    notify(notify_script, notify_args)
    status["article_notified_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save_json(status_path, status)


def notify_validation_warning_if_needed(
    status_path: Path,
    status: dict[str, Any],
    notify_script: str,
    audio_name: str,
) -> None:
    warnings = status.get("article_validation_warnings") or []
    if status.get("article_validation_status") != "warning" or not isinstance(warnings, list) or not warnings:
        return
    if status.get("article_validation_notified_at"):
        return
    lines = ["Проверка финальной статьи:", ""]
    lines.extend(f"{index}. {warning}" for index, warning in enumerate(warnings, start=1))
    lines.extend(["", f"Файл: {audio_name}"])
    notify_args = ["--stage", "custom", "--text", "\n".join(lines)]
    if status.get("telegram_chat_id"):
        notify_args = ["--chat-id", str(status["telegram_chat_id"]), *notify_args]
    notify(notify_script, notify_args)
    status["article_validation_notified_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save_json(status_path, status)


def notify_article_recovery_if_needed(
    status_path: Path,
    status: dict[str, Any],
    notify_script: str,
    audio_name: str,
    run_dir: Path,
) -> None:
    if status.get("article_recovery_notified_at"):
        return
    notify_args = ["--stage", "article_recovery", "--audio", audio_name, "--run-dir", str(run_dir)]
    if status.get("telegram_chat_id"):
        notify_args = ["--chat-id", str(status["telegram_chat_id"]), *notify_args]
    notify(notify_script, notify_args)
    status["article_recovery_notified_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save_json(status_path, status)


def gemini_fallback_reason(run_dir: Path, status: dict[str, Any]) -> str | None:
    if status.get("gemini_rewrite_failed_reason") != "gemini_rewrite_command_failed":
        return None
    draft = run_dir / "roadmap-article-draft.md"
    notes = run_dir / "teacher-notes.md"
    if not draft.is_file() or not draft.stat().st_size:
        return None
    if notes.is_file() and notes.stat().st_mtime_ns >= draft.stat().st_mtime_ns:
        return None
    try:
        with (run_dir / "gemini-rewrite.log").open(encoding="utf-8") as log:
            error = json.loads(log.read(16384)).get("error", {})
        if error.get("code") == 404 and "no provider serves this model anymore" in str(error.get("message", "")).lower():
            return "model_retired"
    except (OSError, ValueError, AttributeError):
        pass
    if int(status.get("article_retry_attempt") or 0) >= MAX_GEMINI_ATTEMPTS - 1:
        return "retry_limit"
    return None


def finalize_gpt_draft(run_dir: Path, status_path: Path, markdown_to_html: str) -> None:
    draft = run_dir / "roadmap-article-draft.md"
    article = run_dir / "roadmap-article.md"
    html = run_dir / "roadmap-article.html"
    if not draft.is_file() or draft.stat().st_size == 0:
        raise FileNotFoundError(f"GPT draft is missing: {draft}")
    shutil.copyfile(draft, article)
    subprocess.run([markdown_to_html, str(article), "-o", str(html)], check=True)
    status = load_json(status_path)
    bypass_status = "bypassed_automatically" if status.get("article_gpt_fallback_reason") else "bypassed_by_teacher"
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    status.update({
        "article_status": "done",
        "article_done_at": now,
        "article_source": "gpt_draft",
        "article": str(article),
        "article_bytes": article.stat().st_size,
        "html": str(html),
        "html_bytes": html.stat().st_size if html.exists() else 0,
        "article_retry_pending": False,
        "gemini_rewrite_status": bypass_status,
        "article_validation_status": bypass_status,
        "article_validation_warnings": [],
    })
    for key in (
        "article_recovery_status",
        "article_recovery_reason",
        "article_recovery_action",
        "article_recovery_notified_at",
        "article_next_retry_at",
        "article_next_retry_at_epoch",
        "gemini_force_retry",
    ):
        status.pop(key, None)
    save_json(status_path, status)


def retry_delay_seconds(attempt: int, base_seconds: int, max_seconds: int) -> int:
    exponent = min(max(0, attempt - 1), 32)
    return min(max_seconds, base_seconds * (2 ** exponent))


def retry_is_due(status: dict[str, Any], now: float | None = None) -> bool:
    try:
        next_retry = float(status.get("article_next_retry_at_epoch") or 0)
    except (TypeError, ValueError):
        return True
    return next_retry <= (time.time() if now is None else now)


def schedule_article_retry(
    status_path: Path,
    status: dict[str, Any],
    *,
    base_seconds: int,
    max_seconds: int,
) -> tuple[int, int]:
    attempt = int(status.get("article_retry_attempt") or 0) + 1
    delay = retry_delay_seconds(attempt, base_seconds, max_seconds)
    now = time.time()
    status["article_status"] = "failed"
    status["article_retry_attempt"] = attempt
    status["article_retry_pending"] = True
    status["article_next_retry_at_epoch"] = now + delay
    status["article_next_retry_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + delay))
    status["article_last_error_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    save_json(status_path, status)
    return attempt, delay


def notify_article_retry_if_needed(
    status_path: Path,
    status: dict[str, Any],
    notify_script: str,
    audio_name: str,
) -> None:
    if status.get("article_retry_notified_at"):
        return
    message = (
        "При создании финальных материалов возникла временная ошибка внешнего сервиса. "
        "Файлы и правки сохранены, pipeline повторит этот этап автоматически.\n"
        f"Файл: {audio_name}"
    )
    notify_args = ["--stage", "custom", "--text", message]
    if status.get("telegram_chat_id"):
        notify_args = ["--chat-id", str(status["telegram_chat_id"]), *notify_args]
    notify(notify_script, notify_args)
    status["article_retry_notified_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save_json(status_path, status)


def main() -> int:
    parser = argparse.ArgumentParser(description="Process Telegram-approved roadmap runs.")
    parser.add_argument("--runs-dir", default=DEFAULT_RUNS_DIR)
    parser.add_argument("--events-file", default=DEFAULT_EVENTS_FILE)
    parser.add_argument("--article-script", default=DEFAULT_ARTICLE_SCRIPT)
    parser.add_argument("--notify-script", default=DEFAULT_NOTIFY_SCRIPT)
    parser.add_argument("--markdown-to-html", default=DEFAULT_MARKDOWN_TO_HTML)
    parser.add_argument("--retry-base-seconds", type=int, default=DEFAULT_RETRY_BASE_SECONDS)
    parser.add_argument("--retry-max-seconds", type=int, default=DEFAULT_RETRY_MAX_SECONDS)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    runs_dir = Path(args.runs_dir)
    events_path = Path(args.events_file)
    run_dirs = sorted(path for path in runs_dir.iterdir() if path.is_dir()) if runs_dir.exists() else []
    print(f"run_dirs={len(run_dirs)}")

    for run_dir in run_dirs:
        status_path = run_dir / "status.json"
        status = load_json(status_path)
        audio_name = status.get("audio_name") or run_dir.name
        decision = status.get("teacher_verification_decision")
        article_status = status.get("article_status")
        if decision != "approved_for_article":
            continue
        if not status.get("audio_path") and not args.force:
            continue
        if article_status == "done" and not args.force:
            notify_article_if_needed(status_path, status, args.notify_script, audio_name, run_dir)
            status = load_json(status_path)
            notify_validation_warning_if_needed(status_path, status, args.notify_script, audio_name)
            continue
        if status.get("article_recovery_action") == "use_gpt_draft":
            try:
                finalize_gpt_draft(run_dir, status_path, args.markdown_to_html)
            except Exception as error:
                status = load_json(status_path)
                status["article_status"] = "recovery_required"
                status["article_recovery_status"] = "awaiting_choice"
                status["article_recovery_reason"] = "gpt_draft_finalize_failed"
                save_json(status_path, status)
                append_event(events_path, {
                    "stage": "article_gpt_recovery_failed",
                    "audio": audio_name,
                    "run_dir": str(run_dir),
                    "error": repr(error),
                })
                notify_article_recovery_if_needed(status_path, status, args.notify_script, audio_name, run_dir)
                continue
            status = load_json(status_path)
            append_event(events_path, {
                "stage": "article_gpt_recovery_done",
                "audio": audio_name,
                "run_dir": str(run_dir),
            })
            notify_article_if_needed(status_path, status, args.notify_script, audio_name, run_dir)
            continue
        if status.get("article_recovery_status") == "awaiting_choice" and not args.force:
            notify_article_recovery_if_needed(status_path, status, args.notify_script, audio_name, run_dir)
            continue
        if article_status == "failed" and not args.force and not retry_is_due(status):
            print(f"article_retry_waiting: {audio_name} -> {status.get('article_next_retry_at', '')}")
            continue
        if not (run_dir / "verification.md").exists():
            print(f"article_waiting_for_verification: {audio_name} -> {run_dir}")
            continue

        append_event(events_path, {"stage": "article_started", "audio": audio_name, "run_dir": str(run_dir)})
        print(f"article: {audio_name} -> {run_dir / 'roadmap-article.md'}")
        try:
            subprocess.run([args.article_script, str(run_dir)], check=True)
        except Exception as error:
            status = load_json(status_path)
            if status.get("article_recovery_status") == "awaiting_choice":
                append_event(events_path, {
                    "stage": "article_recovery_required",
                    "audio": audio_name,
                    "run_dir": str(run_dir),
                    "reason": status.get("article_recovery_reason", "validation_failed"),
                })
                notify_article_recovery_if_needed(status_path, status, args.notify_script, audio_name, run_dir)
                print(f"article_recovery_required: {audio_name}")
                continue
            fallback_reason = gemini_fallback_reason(run_dir, status)
            if fallback_reason:
                status["article_recovery_action"] = "use_gpt_draft"
                status["article_gpt_fallback_reason"] = fallback_reason
                status["article_retry_pending"] = False
                save_json(status_path, status)
                append_event(events_path, {
                    "stage": "article_gpt_fallback_queued",
                    "run_dir": str(run_dir),
                    "reason": fallback_reason,
                })
                continue
            attempt, delay = schedule_article_retry(
                status_path,
                status,
                base_seconds=args.retry_base_seconds,
                max_seconds=args.retry_max_seconds,
            )
            status = load_json(status_path)
            append_event(events_path, {
                "stage": "article_retry_scheduled",
                "audio": audio_name,
                "run_dir": str(run_dir),
                "error": repr(error),
                "attempt": attempt,
                "retry_delay_seconds": delay,
                "next_retry_at": status.get("article_next_retry_at"),
            })
            notify_article_retry_if_needed(status_path, status, args.notify_script, audio_name)
            print(f"article_retry_scheduled: {audio_name} attempt={attempt} delay={delay}s")
            continue

        status = load_json(status_path)
        status["article_retry_pending"] = False
        status.pop("article_next_retry_at_epoch", None)
        status.pop("article_next_retry_at", None)
        save_json(status_path, status)
        append_event(events_path, {
            "stage": "article_done",
            "audio": audio_name,
            "run_dir": str(run_dir),
            "article": status.get("article", str(run_dir / "roadmap-article.md")),
            "html": status.get("html", str(run_dir / "roadmap-article.html")),
        })
        notify_article_if_needed(status_path, status, args.notify_script, audio_name, run_dir)
        status = load_json(status_path)
        notify_validation_warning_if_needed(status_path, status, args.notify_script, audio_name)
        print(f"article_done: {audio_name} -> {status.get('article')}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
