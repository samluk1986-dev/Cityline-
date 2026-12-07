"""Tkinter desktop GUI for the Cityline 4-step human-in-the-loop ticket assistant."""

from __future__ import annotations

import os
import queue
import threading
import traceback
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
from typing import Optional

from src.assistant import TicketAssistant
from src.card import CardInfo, luhn_valid
from src.config import (
    MIN_QUEUE_RETRY_SECONDS,
    AppConfig,
    default_config,
    get_app_base_dir,
    load_config,
    save_config,
)
from src.flow import PAYMENT_METHOD_TOKENS
from src.notifier import Notifier

CONFIG_FILENAME = "config.json"

BROWSER_CHOICES = {
    "內置 Chromium（推薦）": None,
    "Microsoft Edge": "msedge",
    "Google Chrome": "chrome",
}

REFUND_CHOICES = [
    "不可退款門票",
    "可退款門票",
    "唔自動揀",
]

PAYMENT_CHOICES = ["唔自動揀"] + list(PAYMENT_METHOD_TOKENS.keys())


class AssistantGUI:
    """Main application window matching Cityline's 4-step flow."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Cityline 半自動購票輔助工具")
        self.root.geometry("880x780")
        self.root.minsize(820, 680)

        self.config_path = get_app_base_dir() / CONFIG_FILENAME
        self.config = self._load_or_create_config()
        # Ensure the GUI always uses the structured 4-step flow
        self.config.flow.enabled = True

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

    # ----------------------------------------------------------------- widgets
    def _build_widgets(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure("Hint.TLabel", foreground="#666666")
        style.configure("Section.TLabel", font=("Microsoft JhengHei UI", 9, "bold"))
        style.configure("Big.TButton", padding=(10, 6))

        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True, padx=10, pady=(10, 4))

        # ==================== Tab 1: Steps 1-3 + Queue ====================
        tab_flow = ttk.Frame(notebook, padding=12)
        notebook.add(tab_flow, text="1. 活動與選票 (步驟 1–3)")

        ttk.Label(tab_flow, text="貼上活動連結：").grid(row=0, column=0, sticky="w")
        self.var_url = tk.StringVar()
        ttk.Entry(tab_flow, textvariable=self.var_url, width=70).grid(
            row=0, column=1, columnspan=2, sticky="we", pady=3
        )

        ttk.Label(tab_flow, text="使用瀏覽器：").grid(row=1, column=0, sticky="w")
        self.var_browser = tk.StringVar()
        ttk.Combobox(
            tab_flow,
            textvariable=self.var_browser,
            values=list(BROWSER_CHOICES.keys()),
            state="readonly",
            width=28,
        ).grid(row=1, column=1, sticky="w", pady=3)

        ttk.Separator(tab_flow).grid(row=2, column=0, columnspan=3, sticky="we", pady=8)
        ttk.Label(tab_flow, text="步驟 1 & 2：進入購票頁", style="Section.TLabel").grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(0, 4)
        )

        self.var_step1_buy = tk.BooleanVar()
        ttk.Checkbutton(
            tab_flow,
            text="1) 自動按「前往購票」（開新分頁會自動跟進）",
            variable=self.var_step1_buy,
        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=2)

        self.var_event_enabled = tk.BooleanVar()
        self.var_event_kw = tk.StringVar()
        ttk.Checkbutton(
            tab_flow,
            text="1.5) 選擇演出節目：",
            variable=self.var_event_enabled,
        ).grid(row=5, column=0, sticky="w", pady=3)
        ttk.Entry(tab_flow, textvariable=self.var_event_kw, width=32).grid(
            row=5, column=1, sticky="we", pady=3
        )
        ttk.Label(
            tab_flow,
            text="1→2 中間有節目頁時填關鍵字，例如：BESTie / MIRROR",
            style="Hint.TLabel",
        ).grid(row=5, column=2, sticky="w", padx=6)

        self.var_step2_continue = tk.BooleanVar()
        ttk.Checkbutton(
            tab_flow,
            text="2) 自動按「繼續」",
            variable=self.var_step2_continue,
        ).grid(row=6, column=0, columnspan=3, sticky="w", pady=2)

        ttk.Separator(tab_flow).grid(row=7, column=0, columnspan=3, sticky="we", pady=8)
        ttk.Label(
            tab_flow,
            text="步驟 3：選擇日期、時間 → 票價 → 門票數目 → 按「確定」",
            style="Section.TLabel",
        ).grid(row=8, column=0, columnspan=3, sticky="w", pady=(0, 4))

        # Date & Time
        self.var_date_enabled = tk.BooleanVar()
        self.var_date_kw = tk.StringVar()
        self.var_time_kw = tk.StringVar()
        ttk.Checkbutton(
            tab_flow, text="選擇日期／時間：", variable=self.var_date_enabled
        ).grid(row=9, column=0, sticky="w", pady=3)
        dt_frame = ttk.Frame(tab_flow)
        dt_frame.grid(row=9, column=1, sticky="we", pady=3)
        ttk.Label(dt_frame, text="日期").pack(side="left")
        self.ent_date = ttk.Entry(dt_frame, textvariable=self.var_date_kw, width=13)
        self.ent_date.pack(side="left", padx=(4, 10))
        ttk.Label(dt_frame, text="時間").pack(side="left")
        self.ent_time = ttk.Entry(dt_frame, textvariable=self.var_time_kw, width=9)
        self.ent_time.pack(side="left", padx=4)
        ttk.Label(
            tab_flow,
            text="例如：2026-12-27 / 17:00（得一場可唔勾）",
            style="Hint.TLabel",
        ).grid(row=9, column=2, sticky="w", padx=6)

        # Price / Zone
        self.var_price_enabled = tk.BooleanVar()
        self.var_price_kw = tk.StringVar()
        ttk.Checkbutton(
            tab_flow, text="選擇票價／區域：", variable=self.var_price_enabled
        ).grid(row=10, column=0, sticky="w", pady=3)
        ttk.Entry(tab_flow, textvariable=self.var_price_kw, width=32).grid(
            row=10, column=1, sticky="we", pady=3
        )
        ttk.Label(
            tab_flow,
            text="可用 / 填候補，例如：1480 / 1180 / 780（自動跳過售罄）",
            style="Hint.TLabel",
        ).grid(row=10, column=2, sticky="w", padx=6)

        # Quantity
        self.var_qty_enabled = tk.BooleanVar()
        self.var_qty = tk.StringVar()
        ttk.Checkbutton(
            tab_flow, text="選擇門票數目：", variable=self.var_qty_enabled
        ).grid(row=11, column=0, sticky="w", pady=3)
        ttk.Spinbox(
            tab_flow, from_=1, to=10, increment=1, width=6, textvariable=self.var_qty
        ).grid(row=11, column=1, sticky="w", pady=3)
        ttk.Label(tab_flow, text="張（揀好數目後先會按確定）", style="Hint.TLabel").grid(
            row=11, column=2, sticky="w", padx=6
        )

        # Ticket confirm
        self.var_ticket_confirm = tk.BooleanVar()
        ttk.Checkbutton(
            tab_flow, text="選好票價及數目後，自動按「確定」", variable=self.var_ticket_confirm
        ).grid(row=12, column=0, columnspan=3, sticky="w", pady=3)

        # Queue retry
        ttk.Separator(tab_flow).grid(row=13, column=0, columnspan=3, sticky="we", pady=8)
        retry_row = ttk.Frame(tab_flow)
        retry_row.grid(row=14, column=0, columnspan=3, sticky="w")
        self.var_retry_enabled = tk.BooleanVar()
        self.var_retry_seconds = tk.StringVar()
        ttk.Checkbutton(
            retry_row,
            text="中途遇到排隊頁時，自動撳「重試」，每",
            variable=self.var_retry_enabled,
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
            tab_flow,
            text="※ Cityline 講明短過 3 秒有機會被封鎖，所以最少 4 秒；只撳重試掣唔刷頁，見到驗證碼自動停手。",
            style="Hint.TLabel",
        ).grid(row=15, column=0, columnspan=3, sticky="w", pady=(3, 0))
        tab_flow.columnconfigure(1, weight=1, minsize=250)

        # ==================== Tab 2: Step 4 Basket ====================
        tab_basket = ttk.Frame(notebook, padding=12)
        notebook.add(tab_basket, text="2. 個人資料與付款 (步驟 4)")

        self.var_basket_enabled = tk.BooleanVar()
        ttk.Checkbutton(
            tab_basket,
            text="4) 到達「01 購物籃」時，自動填寫個人資料、取票地址及揀選付款方式",
            variable=self.var_basket_enabled,
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))

        ttk.Label(tab_basket, text="個人資料（只填網頁空白欄）", style="Section.TLabel").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(2, 4)
        )

        self.var_name = tk.StringVar()
        ttk.Label(tab_basket, text="姓名（選填）：").grid(row=2, column=0, sticky="w", pady=2)
        ttk.Entry(tab_basket, textvariable=self.var_name, width=30).grid(
            row=2, column=1, sticky="we", pady=2
        )
        ttk.Label(tab_basket, text="登入後網頁通常已自動填好", style="Hint.TLabel").grid(
            row=2, column=2, sticky="w", padx=6
        )

        self.var_phone_code = tk.StringVar()
        self.var_phone = tk.StringVar()
        ttk.Label(tab_basket, text="聯絡電話號碼 *：").grid(row=3, column=0, sticky="w", pady=2)
        ph_frame = ttk.Frame(tab_basket)
        ph_frame.grid(row=3, column=1, sticky="we", pady=2)
        ttk.Entry(ph_frame, textvariable=self.var_phone_code, width=6).pack(side="left")
        ttk.Label(ph_frame, text=" - ").pack(side="left")
        ttk.Entry(ph_frame, textvariable=self.var_phone, width=22).pack(
            side="left", fill="x", expand=True
        )
        ttk.Label(tab_basket, text="例如：852 - 91234567", style="Hint.TLabel").grid(
            row=3, column=2, sticky="w", padx=6
        )

        ttk.Separator(tab_basket).grid(row=4, column=0, columnspan=3, sticky="we", pady=7)
        ttk.Label(
            tab_basket, text="取票方法與地址（如網頁要求快遞地址先會填入）", style="Section.TLabel"
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(0, 4))

        self.var_delivery = tk.StringVar()
        ttk.Label(tab_basket, text="取票方法關鍵字：").grid(row=6, column=0, sticky="w", pady=2)
        ttk.Entry(tab_basket, textvariable=self.var_delivery, width=30).grid(
            row=6, column=1, sticky="we", pady=2
        )
        ttk.Label(tab_basket, text="留空維持網頁預設；可填 快遞 / 電子 / 自助", style="Hint.TLabel").grid(
            row=6, column=2, sticky="w", padx=6
        )

        self.var_district = tk.StringVar()
        self.var_area = tk.StringVar()
        self.var_postal = tk.StringVar()
        self.var_street = tk.StringVar()
        self.var_building = tk.StringVar()

        addr_rows = [
            ("地區：", self.var_district, "例如：九龍 / 香港島 / 新界"),
            ("區域：", self.var_area, "例如：旺角 / 灣仔"),
            ("街道：", self.var_street, "例如：彌敦道 123 號"),
            ("室 / 樓 / 大廈：", self.var_building, "例如：10樓 A室 XX大廈"),
            ("郵遞區號（可選）：", self.var_postal, "香港地址可留空或填 000000"),
        ]
        for idx, (lbl, var, hint) in enumerate(addr_rows, start=7):
            ttk.Label(tab_basket, text=lbl).grid(row=idx, column=0, sticky="w", pady=2)
            ttk.Entry(tab_basket, textvariable=var, width=30).grid(
                row=idx, column=1, sticky="we", pady=2
            )
            ttk.Label(tab_basket, text=hint, style="Hint.TLabel").grid(
                row=idx, column=2, sticky="w", padx=6
            )

        ttk.Separator(tab_basket).grid(row=12, column=0, columnspan=3, sticky="we", pady=7)
        ttk.Label(tab_basket, text="退款選項與付款方式", style="Section.TLabel").grid(
            row=13, column=0, columnspan=3, sticky="w", pady=(0, 4)
        )

        self.var_refund = tk.StringVar()
        ttk.Label(tab_basket, text="門票退款選項：").grid(row=14, column=0, sticky="w", pady=2)
        ttk.Combobox(
            tab_basket,
            textvariable=self.var_refund,
            values=REFUND_CHOICES,
            state="readonly",
            width=26,
        ).grid(row=14, column=1, sticky="w", pady=2)

        self.var_payment = tk.StringVar()
        ttk.Label(tab_basket, text="付款方式：").grid(row=15, column=0, sticky="w", pady=2)
        ttk.Combobox(
            tab_basket,
            textvariable=self.var_payment,
            values=PAYMENT_CHOICES,
            state="readonly",
            width=26,
        ).grid(row=15, column=1, sticky="w", pady=2)
        ttk.Label(
            tab_basket, text="信用卡請撳下面「💳 卡資料」預填", style="Hint.TLabel"
        ).grid(row=15, column=2, sticky="w", padx=6)

        self.var_auto_submit_basket = tk.BooleanVar()
        ttk.Checkbutton(
            tab_basket,
            text="填妥購物籃資料後，自動勾選條款並按「確定」",
            variable=self.var_auto_submit_basket,
        ).grid(row=16, column=0, columnspan=3, sticky="w", pady=(6, 2))

        self.var_auto_confirm_preview = tk.BooleanVar()
        ttk.Checkbutton(
            tab_basket,
            text="若有「02 交易預覽」頁（未出現卡欄前），亦自動按「確定」跳去付款頁",
            variable=self.var_auto_confirm_preview,
        ).grid(row=17, column=0, columnspan=3, sticky="w", pady=2)

        tab_basket.columnconfigure(1, weight=1)

        # ==================== Tab 3: Notifications ====================
        tab_notify = ttk.Frame(notebook, padding=12)
        notebook.add(tab_notify, text="3. 通知設定")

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

        # ==================== Control Bar & Log ====================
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
            self.root, height=10, state="disabled", font=("Microsoft JhengHei UI", 9)
        )
        self.log_box.pack(fill="both", expand=False, padx=10, pady=(4, 10))

    # -------------------------------------------------------- load / collect
    def _populate_from_config(self) -> None:
        cfg = self.config
        self.var_url.set(cfg.browser.start_url)
        browser_label = next(
            (k for k, v in BROWSER_CHOICES.items() if v == cfg.browser.channel),
            "內置 Chromium（推薦）",
        )
        self.var_browser.set(browser_label)

        f = cfg.flow
        self.var_step1_buy.set(f.click_buy_button)
        self.var_event_enabled.set(f.select_event_enabled)
        self.var_event_kw.set(f.event_keyword)
        self.var_step2_continue.set(f.click_continue_button)
        self.var_date_enabled.set(f.select_date_enabled)
        self.var_date_kw.set(f.date_keyword)
        self.var_time_kw.set(f.time_keyword)
        self.var_price_enabled.set(f.select_price_enabled)
        self.var_price_kw.set(f.price_keywords)
        self.var_qty_enabled.set(f.select_quantity_enabled)
        self.var_qty.set(f.ticket_quantity or "2")
        self.var_ticket_confirm.set(f.click_ticket_confirm)

        self.var_retry_enabled.set(cfg.queue_retry.enabled)
        self.var_retry_seconds.set(f"{cfg.queue_retry.interval_seconds:g}")

        b = f.basket
        self.var_basket_enabled.set(b.enabled)
        self.var_name.set(b.contact_name)
        self.var_phone_code.set(b.phone_country_code or "852")
        self.var_phone.set(b.phone_number)
        self.var_delivery.set(b.delivery_method)
        self.var_district.set(b.district)
        self.var_area.set(b.area)
        self.var_postal.set(b.postal_code)
        self.var_street.set(b.street)
        self.var_building.set(b.unit_building)
        self.var_refund.set(b.refund_option if b.refund_option in REFUND_CHOICES else "不可退款門票")
        self.var_payment.set(b.payment_method if b.payment_method in PAYMENT_CHOICES else "唔自動揀")
        self.var_auto_submit_basket.set(b.auto_submit_basket)
        self.var_auto_confirm_preview.set(b.auto_confirm_preview)

        n = cfg.notifications
        self.var_sound.set(n.sound_enabled)
        self.var_popup.set(n.desktop_popup_enabled)
        self.var_tg_token.set(n.telegram_bot_token)
        self.var_tg_chat.set(n.telegram_chat_id)
        self.var_discord.set(n.discord_webhook_url)

    def _collect_into_config(self) -> bool:
        url = self.var_url.get().strip()
        if not url:
            messagebox.showerror("缺少網址", "請貼上活動連結。")
            return False
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url

        try:
            seconds = float(self.var_retry_seconds.get().strip())
        except ValueError:
            messagebox.showerror("重試間隔無效", "請喺排隊重試間隔填數字，例如 4。")
            return False
        if seconds < MIN_QUEUE_RETRY_SECONDS:
            messagebox.showerror(
                "重試間隔太短",
                f"最少要 {MIN_QUEUE_RETRY_SECONDS:g} 秒（Cityline 講明短過 3 秒有機會被封鎖）。",
            )
            return False

        if self.var_event_enabled.get() and not self.var_event_kw.get().strip():
            messagebox.showerror("缺少演出節目關鍵字", "已勾選「1.5) 選擇演出節目」，請填入節目關鍵字或取消勾選。")
            return False

        qty = self.var_qty.get().strip()
        if self.var_qty_enabled.get() and (not qty.isdigit() or int(qty) < 1):
            messagebox.showerror("門票數目無效", "門票數目請填 >= 1 嘅整數。")
            return False

        cfg = self.config
        cfg.browser.start_url = url
        cfg.browser.channel = BROWSER_CHOICES.get(self.var_browser.get())

        cfg.queue_retry.enabled = bool(self.var_retry_enabled.get())
        cfg.queue_retry.interval_seconds = seconds

        f = cfg.flow
        f.enabled = True
        f.click_buy_button = bool(self.var_step1_buy.get())
        f.select_event_enabled = bool(self.var_event_enabled.get())
        f.event_keyword = self.var_event_kw.get().strip()
        f.click_continue_button = bool(self.var_step2_continue.get())
        f.select_date_enabled = bool(self.var_date_enabled.get())
        f.date_keyword = self.var_date_kw.get().strip()
        f.time_keyword = self.var_time_kw.get().strip()
        f.select_price_enabled = bool(self.var_price_enabled.get())
        f.price_keywords = self.var_price_kw.get().strip()
        f.select_quantity_enabled = bool(self.var_qty_enabled.get())
        f.ticket_quantity = qty or "1"
        f.click_ticket_confirm = bool(self.var_ticket_confirm.get())

        b = f.basket
        b.enabled = bool(self.var_basket_enabled.get())
        b.contact_name = self.var_name.get().strip()
        b.phone_country_code = self.var_phone_code.get().strip() or "852"
        b.phone_number = self.var_phone.get().strip()
        b.delivery_method = self.var_delivery.get().strip()
        b.district = self.var_district.get().strip()
        b.area = self.var_area.get().strip()
        b.postal_code = self.var_postal.get().strip()
        b.street = self.var_street.get().strip()
        b.unit_building = self.var_building.get().strip()
        b.refund_option = self.var_refund.get().strip()
        pay_val = self.var_payment.get().strip()
        b.payment_method = "" if pay_val == "唔自動揀" else pay_val
        b.auto_submit_basket = bool(self.var_auto_submit_basket.get())
        b.auto_confirm_preview = bool(self.var_auto_confirm_preview.get())

        n = cfg.notifications
        n.sound_enabled = self.var_sound.get()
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
