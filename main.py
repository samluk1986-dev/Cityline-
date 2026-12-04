"""CLI entry point for the Cityline ticket-selection and notification assistant."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from src.assistant import TicketAssistant
from src.config import load_config
from src.notifier import Notifier


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cityline-assistant",
        description="Cityline 半自動購票輔助及到站通知工具（可見瀏覽器 + 人手確認付款）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser(
        "run",
        help="開啟可見瀏覽器並執行半自動輔助與狀態通知",
    )
    run_parser.add_argument(
        "--config",
        default="config.json",
        help="設定檔路徑（預設：config.json）",
    )
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="預演模式：只喺畫面標記將會操作嘅元素框線，唔會實際點擊或輸入",
    )

    notify_parser = subparsers.add_parser(
        "test-notify",
        help="測試電腦提示音、Windows 桌面彈窗、Telegram 同 Discord 通知",
    )
    notify_parser.add_argument(
        "--config",
        default="config.json",
        help="設定檔路徑（預設：config.json）",
    )

    inspect_parser = subparsers.add_parser(
        "inspect",
        help="開啟可見瀏覽器及 Playwright Inspector 檢查目標頁面 selector",
    )
    inspect_parser.add_argument(
        "--config",
        default="config.json",
        help="設定檔路徑（預設：config.json）",
    )
    inspect_parser.add_argument(
        "--url",
        default=None,
        help="指定要開啟嘅網址（唔填則使用 config.json 入面嘅 browser.start_url）",
    )

    return parser


def _cmd_test_notify(config_path: str) -> int:
    config = load_config(config_path)
    notifier = Notifier(config.notifications)

    print("正在測試所有已啟用嘅通知渠道...")
    if not (
        config.notifications.telegram_bot_token and config.notifications.telegram_chat_id
    ):
        print("[提示] Telegram 未設定 bot_token 或 chat_id，已略過。")
    if not config.notifications.discord_webhook_url:
        print("[提示] Discord 未設定 webhook_url，已略過。")

    results = notifier.notify(
        title="Cityline 購票助手測試通知",
        message="呢個係測試通知！如果見到彈窗、聽到提示音或者手機收到訊息，即代表通知設定正常。",
        event_key="test_notify",
        urgent=True,
        force=True,
        wait=True,
    )

    for channel, ok in results.items():
        status = "成功" if ok else "失敗"
        print(f"  - {channel}: {status}")

    if not results:
        print("[提示] 所有通知渠道均未啟用。")
        return 0

    return 0 if all(results.values()) else 1


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    if argv is None and len(sys.argv) == 1:
        from src.gui import run_gui

        run_gui()
        return 0
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "test-notify":
            return _cmd_test_notify(args.config)

        config = load_config(args.config)
        notifier = Notifier(config.notifications)
        assistant = TicketAssistant(
            config=config,
            notifier=notifier,
            dry_run=getattr(args, "dry_run", False),
        )

        if args.command == "run":
            assistant.run()
            return 0
        if args.command == "inspect":
            assistant.inspect(url=args.url)
            return 0
    except ValueError as exc:
        print(f"[設定錯誤] {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"[找不到檔案] {Path(str(exc))}", file=sys.stderr)
        return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
