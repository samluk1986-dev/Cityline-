"""Tkinter desktop GUI for the Cityline human-in-the-loop ticket assistant."""

from __future__ import annotations

import os
import queue
import threading
import traceback
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, scrolledtext, ttk
from typing import Optional

from src.assistant import TicketAssistant
from src.card import CardInfo, luhn_valid
from src.config import (
    MIN_QUEUE_RETRY_SECONDS,
    AppConfig,
    StepConfig,
    default_config,
    default_steps,
    get_app_base_dir,
    load_config,
    save_config,
)
from src.notifier import Notifier

CONFIG_FILENAME = "config.json"

BROWSER_CHOICES = {
    "內置 Chromium（推薦）": None,
    "Microsoft Edge": "msedge",
    "Google Chrome": "chrome",
}

# (step name, field label, hint, field kind) — field kind: "text" uses step.text, "value" uses step.value
SIMPLE_STEPS = [
    ("選擇演出", "演出名稱關鍵字", "例如：MIRROR、張學友", "text"),
    ("選擇日期或場次", "日期／場次關鍵字", "例如：2026-12-31 或 20:00", "text"),
    ("選擇票價或區域", "票價／區域關鍵字", "例如：HK$980 或 A區", "text"),
    ("選擇票數", "票數", "例如：2", "value"),
    ("前往結帳", "下一步按鈕文字", "例如：下一步、確認、Continue", "text"),
]


class AssistantGUI:
    """Main application window."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Cityline 半自動購票輔助工具")
        self.root.geometry("800x780")
        self.root.minsize(700, 680)

        self.config_path = get_app_base_dir() / CONFIG_FILENAME
        self.config = self._load_or_create_config()

        self.log_queue: "queue.Queue[str]" = queue.Queue()
        self.worker: Optional[threading.Thread] = None
        self.stop_event = threading.Event()
        # Card details live only in memory; never saved to config or logged.
        self.card_info: Optional[CardInfo] = None

        self._build_widgets()
        self._populate_from_config()
        self.root.after(150, self._drain_log_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------ config
    def _load_or_create_config(self) -> AppConfig:
        if self.config_path.exists():
            try:
                return load_config(self.config_path)
            except ValueError as exc:
                messagebox.showwarning(
                    "設定檔有問題",
                    f"讀取設定檔失敗，將使用預設設定：\n{exc}",
                )
        cfg = default_config()
        try:
            save_config(cfg, self.config_path)
        except OSError:
            pass
        return cfg

    def _find_step(self, name: str) -> StepConfig:
        for step in self.config.steps:
            if step.name == name:
                return step
        template = next(s for s in default_steps() if s.name == name)
        self.config.steps.append(template)
        return template

    # ----------------------------------------------------------------- widgets
    def _build_widgets(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure("Hint.TLabel", foreground="#777777")
        style.configure("Big.TButton", padding=(10, 6))

        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True, padx=10, pady=(10, 4))

        # --- Tab 1: ticket selection
        tab_ticket = ttk.Frame(notebook, padding=12)
        notebook.add(tab_ticket, text="1. 揀票設定")

        ttk.Label(tab_ticket, text="活動／起始網址：").grid(row=0, column=0, sticky="w")
        self.var_url = tk.StringVar()
        ttk.Entry(tab_ticket, textvariable=self.var_url, width=70).grid(
            row=0, column=1, columnspan=2, sticky="we", pady=4
        )

        ttk.Label(tab_ticket, text="使用瀏覽器：").grid(row=1, column=0, sticky="w")
        self.var_browser = tk.StringVar()
        ttk.Combobox(
            tab_ticket,
            textvariable=self.var_browser,
            values=list(BROWSER_CHOICES.keys()),
            state="readonly",
            width=28,
        ).grid(row=1, column=1, sticky="w", pady=4)

        ttk.Separator(tab_ticket).grid(row=2, column=0, columnspan=3, sticky="we", pady=10)
        ttk.Label(
            tab_ticket,
            text="勾選要自動輔助嘅步驟，並填入網頁上顯示嘅文字（唔使完全一樣，包含即可）：",
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(0, 6))

        self.step_vars: dict[str, tuple[tk.BooleanVar, tk.StringVar]] = {}
        for idx, (name, label, hint, _kind) in enumerate(SIMPLE_STEPS):
            row = 4 + idx
            en_var = tk.BooleanVar()
            txt_var = tk.StringVar()
            ttk.Checkbutton(tab_ticket, text=label, variable=en_var).grid(
                row=row, column=0, sticky="w", pady=3
            )
            ttk.Entry(tab_ticket, textvariable=txt_var, width=36).grid(
                row=row, column=1, sticky="we", pady=3
            )
            ttk.Label(tab_ticket, text=hint, style="Hint.TLabel").grid(
                row=row, column=2, sticky="w", padx=6
            )
            self.step_vars[name] = (en_var, txt_var)

        ttk.Label(
            tab_ticket,
            text=(
                "※ 排隊／驗證畫面及付款頁面，程式會自動停手，由你親自處理。\n"
                "※ 付款請用瀏覽器自動填表或 Apple Pay / Google Pay，本程式唔會儲存信用卡資料。"
            ),
            style="Hint.TLabel",
            justify="left",
        ).grid(row=10, column=0, columnspan=3, sticky="w", pady=(14, 0))
        tab_ticket.columnconfigure(1, weight=1)

        ttk.Separator(tab_ticket).grid(row=11, column=0, columnspan=3, sticky="we", pady=10)
        retry_row = ttk.Frame(tab_ticket)
        retry_row.grid(row=12, column=0, columnspan=3, sticky="w")
        self.var_retry_enabled = tk.BooleanVar()
        self.var_retry_seconds = tk.StringVar()
        ttk.Checkbutton(
            retry_row, text="排隊頁自動撳「重試」，每", variable=self.var_retry_enabled
        ).pack(side="left")
        ttk.Spinbox(
            retry_row,
            from_=MIN_QUEUE_RETRY_SECONDS,
            to=10,
            increment=1,
            width=4,
            textvariable=self.var_retry_seconds,
        ).pack(side="left", padx=4)
        ttk.Label(retry_row, text="秒一次").pack(side="left")
        ttk.Label(
            tab_ticket,
            text=(
                "Cityline 講明短過 3 秒不斷重試有機會被封鎖，所以最少 4 秒。\n"
                "只會撳頁面上嘅重試掛（唔會刷新頁面）；見到驗證碼會停手。"
            ),
            style="Hint.TLabel",
            justify="left",
        ).grid(row=13, column=0, columnspan=3, sticky="w", pady=(4, 0))

        # --- Tab 2: notifications
        tab_notify = ttk.Frame(notebook, padding=12)
        notebook.add(tab_notify, text="2. 通知設定")

        self.var_sound = tk.BooleanVar()
        self.var_popup = tk.BooleanVar()
        ttk.Checkbutton(tab_notify, text="電腦提示音", variable=self.var_sound).grid(
            row=0, column=0, sticky="w", pady=3
        )
        ttk.Checkbutton(tab_notify, text="Windows 桌面彈窗", variable=self.var_popup).grid(
            row=1, column=0, sticky="w", pady=3
        )

        ttk.Separator(tab_notify).grid(row=2, column=0, columnspan=2, sticky="we", pady=10)
        ttk.Label(tab_notify, text="Telegram Bot Token：").grid(row=3, column=0, sticky="w")
        self.var_tg_token = tk.StringVar()
        ttk.Entry(tab_notify, textvariable=self.var_tg_token, width=55, show="•").grid(
            row=3, column=1, sticky="we", pady=4
        )
        ttk.Label(tab_notify, text="Telegram Chat ID：").grid(row=4, column=0, sticky="w")
        self.var_tg_chat = tk.StringVar()
        ttk.Entry(tab_notify, textvariable=self.var_tg_chat, width=55).grid(
            row=4, column=1, sticky="we", pady=4
        )
        ttk.Label(tab_notify, text="Discord Webhook 網址：").grid(row=5, column=0, sticky="w")
        self.var_discord = tk.StringVar()
        ttk.Entry(tab_notify, textvariable=self.var_discord, width=55, show="•").grid(
            row=5, column=1, sticky="we", pady=4
        )
        ttk.Label(
            tab_notify,
            text=(
                "Telegram：搵 @BotFather 輸入 /newbot 取得 Token；同你個 Bot 講句 hello，\n"
                "再開 https://api.telegram.org/bot<Token>/getUpdates 搵 \"chat\":{\"id\":…} 就係 Chat ID。\n"
                "Discord：頻道設定 → 整合 → Webhook → 新增並複製網址。\n"
                "唔用手機通知可以留空。"
            ),
            style="Hint.TLabel",
            justify="left",
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(10, 0))
        tab_notify.columnconfigure(1, weight=1)

        # --- Buttons
        btn_bar = ttk.Frame(self.root, padding=(10, 4))
        btn_bar.pack(fill="x")
        ttk.Button(btn_bar, text="💾 儲存設定", command=self._on_save).pack(side="left", padx=3)
        ttk.Button(btn_bar, text="🔔 測試通知", command=self._on_test_notify).pack(
            side="left", padx=3
        )
        ttk.Button(btn_bar, text="👀 預演（唔會點擊）", command=self._on_dry_run).pack(
            side="left", padx=3
        )
        self.btn_start = ttk.Button(
            btn_bar, text="▶ 開始", style="Big.TButton", command=self._on_start
        )
        self.btn_start.pack(side="left", padx=3)
        self.btn_stop = ttk.Button(
            btn_bar, text="■ 停止", command=self._on_stop, state="disabled"
        )
        self.btn_stop.pack(side="left", padx=3)
        ttk.Button(btn_bar, text="進階設定檔", command=self._on_open_config).pack(
            side="right", padx=3
        )
        ttk.Button(btn_bar, text="💳 卡資料", command=self._on_card_dialog).pack(
            side="right", padx=3
        )

        self.var_card_status = tk.StringVar(value="卡資料：未輸入（到付款頁會由你人手填）")
        ttk.Label(
            self.root, textvariable=self.var_card_status, padding=(12, 0)
        ).pack(fill="x")

        self.var_status = tk.StringVar(value="狀態：待命")
        ttk.Label(self.root, textvariable=self.var_status, padding=(12, 0)).pack(
            fill="x"
        )

        self.log_box = scrolledtext.ScrolledText(
            self.root, height=11, state="disabled", font=("Microsoft JhengHei UI", 9)
        )
        self.log_box.pack(fill="both", expand=False, padx=10, pady=(4, 10))

    def _populate_from_config(self) -> None:
        cfg = self.config
        self.var_url.set(cfg.browser.start_url)
        browser_label = next(
            (k for k, v in BROWSER_CHOICES.items() if v == cfg.browser.channel),
            "內置 Chromium（推薦）",
        )
        self.var_browser.set(browser_label)

        for name, _label, _hint, kind in SIMPLE_STEPS:
            step = self._find_step(name)
            en_var, txt_var = self.step_vars[name]
            en_var.set(step.enabled)
            current = step.value if kind == "value" else step.text
            if current and current.startswith("請填入"):
                current = ""
            txt_var.set(current or "")

        n = cfg.notifications
        self.var_sound.set(n.sound_enabled)
        self.var_retry_enabled.set(cfg.queue_retry.enabled)
        self.var_retry_seconds.set(f"{cfg.queue_retry.interval_seconds:g}")
        self.var_popup.set(n.desktop_popup_enabled)
        self.var_tg_token.set(n.telegram_bot_token)
        self.var_tg_chat.set(n.telegram_chat_id)
        self.var_discord.set(n.discord_webhook_url)

    def _collect_into_config(self) -> bool:
        url = self.var_url.get().strip()
        if not url:
            messagebox.showerror("缺少網址", "請填入活動／起始網址。")
            return False
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url

        cfg = self.config
        cfg.browser.start_url = url
        cfg.browser.channel = BROWSER_CHOICES.get(self.var_browser.get())

        for name, label, _hint, kind in SIMPLE_STEPS:
            step = self._find_step(name)
            en_var, txt_var = self.step_vars[name]
            text = txt_var.get().strip()
            if en_var.get() and not text:
                messagebox.showerror("資料未填", f"已勾選「{label}」，請填入內容或取消勾選。")
                return False
            step.enabled = bool(en_var.get())
            if kind == "value":
                step.value = text or None
            else:
                step.text = text or None
            # Only first step is restricted to the events listing page; others apply anywhere.
            if name != "選擇演出":
                step.when_url_contains = []

        n = cfg.notifications
        n.sound_enabled = self.var_sound.get()

        try:
            seconds = float(self.var_retry_seconds.get().strip())
        except ValueError:
            messagebox.showerror("重試間隔無效", "請喺重試間隔填數字，例如 4。")
            return False
        if seconds < MIN_QUEUE_RETRY_SECONDS:
            messagebox.showerror(
                "重試間隔太短",
                f"最少要 {MIN_QUEUE_RETRY_SECONDS:g} 秒（Cityline 講明短過 3 秒有機會被封鎖）。",
            )
            return False
        cfg.queue_retry.enabled = bool(self.var_retry_enabled.get())
        cfg.queue_retry.interval_seconds = seconds
        n.desktop_popup_enabled = self.var_popup.get()
        n.telegram_bot_token = self.var_tg_token.get().strip()
        n.telegram_chat_id = self.var_tg_chat.get().strip()
        n.discord_webhook_url = self.var_discord.get().strip()
        return True

    # ---------------------------------------------------------------- actions
    def _save(self, silent: bool = False) -> bool:
        if not self._collect_into_config():
            return False
        try:
            save_config(self.config, self.config_path)
        except (ValueError, OSError) as exc:
            messagebox.showerror("儲存失敗", str(exc))
            return False
        if not silent:
            self.log(f"已儲存設定：{self.config_path}")
        return True

    def _on_save(self) -> None:
        if self._save():
            messagebox.showinfo("已儲存", "設定已儲存。")

    def _on_test_notify(self) -> None:
        if not self._save(silent=True):
            return
        self.log("正在發送測試通知...")
        notifier = Notifier(self.config.notifications, log_callback=self.log)

        def _task() -> None:
            results = notifier.notify(
                title="Cityline 購票助手測試通知",
                message="收到呢個通知即代表設定正常！",
                event_key="test_notify",
                urgent=True,
                force=True,
                wait=True,
            )
            if not results:
                self.log("所有通知渠道都未啟用。")
            names = {
                "sound": "提示音",
                "desktop_popup": "桌面彈窗",
                "telegram": "Telegram",
                "discord": "Discord",
            }
            for ch, ok in results.items():
                self.log(f"  - {names.get(ch, ch)}：{'成功' if ok else '失敗'}")

        threading.Thread(target=_task, daemon=True).start()

    def _on_dry_run(self) -> None:
        self._start_worker(dry_run=True)

    def _on_start(self) -> None:
        self._start_worker(dry_run=False)

    def _start_worker(self, dry_run: bool) -> None:
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("運行中", "程式已經喺運行緊。")
            return
        if not self._save(silent=True):
            return
        if not dry_run and not any(s.enabled for s in self.config.steps):
            if not messagebox.askyesno(
                "未有揀票步驟",
                "你未勾選任何揀票步驟，程式只會監察頁面並喺到達付款頁時通知你。\n要繼續嗎？",
            ):
                return

        self.stop_event.clear()
        notifier = Notifier(self.config.notifications, log_callback=self.log)
        assistant = TicketAssistant(
            self.config,
            notifier,
            dry_run=dry_run,
            stop_event=self.stop_event,
            log_callback=self.log,
            card_info=self.card_info if not dry_run else None,
        )

        def _task() -> None:
            try:
                assistant.run()
            except Exception as exc:  # noqa: BLE001 - surface any failure to user
                self.log(f"[錯誤] {exc}")
                self.log(traceback.format_exc())
            finally:
                self.root.after(0, self._on_worker_done)

        self.worker = threading.Thread(target=_task, daemon=True)
        self.worker.start()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.var_status.set("狀態：預演中（只標記，唔會點擊）" if dry_run else "狀態：運行中")

    def _on_stop(self) -> None:
        self.stop_event.set()
        self.var_status.set("狀態：停止中...")

    def _on_worker_done(self) -> None:
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.var_status.set("狀態：待命")

    def _on_open_config(self) -> None:
        if not self._save(silent=True):
            return
        try:
            os.startfile(str(self.config_path))  # type: ignore[attr-defined]
        except OSError as exc:
            messagebox.showerror("無法開啟", str(exc))

    def _on_card_dialog(self) -> None:
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("運行中", "請先停止程式，再修改卡資料。")
            return
        CardDialog(self.root, self._on_card_result, has_card=self.card_info is not None)

    def _on_card_result(self, card: Optional[CardInfo]) -> None:
        if self.card_info is not None:
            self.card_info.clear()
        self.card_info = card
        if card is None:
            self.var_card_status.set("卡資料：未輸入（到付款頁會由你人手填）")
            self.log("已清除卡資料。")
        else:
            self.var_card_status.set(
                f"卡資料：已載入（尾號 {card.last4}）— 只存喺記憶體，關程式即消失；到付款頁會預填，付款按鈕要你自己撳"
            )
            self.log(f"已載入卡資料（尾號 {card.last4}）。")

    def _on_close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno("確認離開", "程式仲運行緊，確定要關閉？"):
                return
            self.stop_event.set()
        if self.card_info is not None:
            self.card_info.clear()
            self.card_info = None
        self.root.destroy()

    # ------------------------------------------------------------------ logging
    def log(self, msg: str) -> None:
        """Thread-safe log append."""
        self.log_queue.put(msg)

    def _drain_log_queue(self) -> None:
        try:
            while True:
                msg = self.log_queue.get_nowait()
                self.log_box.configure(state="normal")
                self.log_box.insert("end", msg.rstrip("\n") + "\n")
                self.log_box.see("end")
                self.log_box.configure(state="disabled")
        except queue.Empty:
            pass
        self.root.after(150, self._drain_log_queue)


class CardDialog:
    """Modal dialog to enter card details for this session only (memory only)."""

    def __init__(self, parent: tk.Tk, on_result, has_card: bool) -> None:
        self.on_result = on_result
        self.win = tk.Toplevel(parent)
        self.win.title("輸入卡資料（只係今次使用）")
        self.win.resizable(False, False)
        self.win.transient(parent)
        self.win.grab_set()

        frm = ttk.Frame(self.win, padding=14)
        frm.pack(fill="both", expand=True)

        self.var_number = tk.StringVar()
        self.var_expiry = tk.StringVar()
        self.var_cvv = tk.StringVar()
        self.var_name = tk.StringVar()

        rows = [
            ("卡號：", self.var_number, "", 28),
            ("到期日 (MM/YY)：", self.var_expiry, "", 10),
            ("CVV：", self.var_cvv, "•", 6),
            ("持卡人姓名（可選）：", self.var_name, "", 28),
        ]
        first_entry = None
        for r, (label, var, show, width) in enumerate(rows):
            ttk.Label(frm, text=label).grid(row=r, column=0, sticky="w", pady=4)
            ent = ttk.Entry(frm, textvariable=var, show=show, width=width)
            ent.grid(row=r, column=1, sticky="w", pady=4)
            if first_entry is None:
                first_entry = ent

        ttk.Label(
            frm,
            text=(
                "• 只存喺記憶體：唔會寫入設定檔、檔案或記錄，關閉程式即消失。\n"
                "• 到付款頁會自動預填，但「付款」按鈕及銀行 OTP 要你自己完成。\n"
                "• 「預演」模式唔會填卡資料。"
            ),
            style="Hint.TLabel",
            justify="left",
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(10, 6))

        btns = ttk.Frame(frm)
        btns.grid(row=5, column=0, columnspan=2, sticky="e", pady=(6, 0))
        if has_card:
            ttk.Button(btns, text="清除卡資料", command=self._clear).pack(side="left", padx=4)
        ttk.Button(btns, text="取消", command=self.win.destroy).pack(side="left", padx=4)
        ttk.Button(btns, text="確定", command=self._ok).pack(side="left", padx=4)

        self.win.bind("<Return>", lambda _e: self._ok())
        self.win.bind("<Escape>", lambda _e: self.win.destroy())
        if first_entry is not None:
            first_entry.focus_set()

    def _wipe_vars(self) -> None:
        for var in (self.var_number, self.var_expiry, self.var_cvv, self.var_name):
            var.set("")

    def _ok(self) -> None:
        try:
            card = CardInfo.parse(
                self.var_number.get(),
                self.var_expiry.get(),
                self.var_cvv.get(),
                self.var_name.get(),
            )
        except ValueError as exc:
            messagebox.showerror("卡資料格式不正確", str(exc), parent=self.win)
            return
        if not luhn_valid(card.number):
            if not messagebox.askyesno(
                "卡號可能有誤",
                "卡號檢查碼唔對，可能打錯字。仍然使用？",
                parent=self.win,
            ):
                return
        self._wipe_vars()
        self.win.destroy()
        self.on_result(card)

    def _clear(self) -> None:
        self._wipe_vars()
        self.win.destroy()
        self.on_result(None)


def run_gui() -> None:
    """Launch the desktop GUI."""
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
    except Exception:
        pass
    root = tk.Tk()
    AssistantGUI(root)
    root.mainloop()
