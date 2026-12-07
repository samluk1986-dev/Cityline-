"""Configuration loader, serializer, and validator for the ticket assistant."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

ALLOWED_ACTIONS = frozenset(
    {"click", "click_by_text", "select_option", "fill", "notify_and_pause"}
)
MIN_POLL_INTERVAL_MS = 500
# Cityline's queue page warns that retrying faster than every 3 seconds may get the
# user blocked. Enforce a hard floor of 4 seconds (1 second safety margin).
MIN_QUEUE_RETRY_SECONDS = 4.0


def get_app_base_dir() -> Path:
    """Return the folder containing the EXE (when frozen) or the project root."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


@dataclass
class BrowserConfig:
    """Browser launch and passive DOM-inspection settings."""

    start_url: str = "https://www.cityline.com/Events.html"
    channel: Optional[str] = None
    user_data_dir: str = "browser_profile"
    poll_interval_ms: int = 1000


@dataclass
class NotificationConfig:
    """Notification delivery settings across desktop and mobile channels."""

    sound_enabled: bool = True
    desktop_popup_enabled: bool = True
    cooldown_seconds: int = 15
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    discord_webhook_url: str = ""


@dataclass
class StageRule:
    """URL and selector rules identifying a page stage."""

    url_contains: list[str] = field(default_factory=list)
    selectors: list[str] = field(default_factory=list)
    notify_on_enter: bool = True
    message: str = ""


@dataclass
class StagesConfig:
    """Stage rules evaluated in priority order: checkout -> verification -> selection."""

    checkout: StageRule = field(default_factory=StageRule)
    verification: StageRule = field(default_factory=StageRule)
    selection: StageRule = field(default_factory=StageRule)


@dataclass
class StepConfig:
    """A single configurable UI assistance step."""

    name: str
    action: str
    selectors: list[str] = field(default_factory=list)
    enabled: bool = True
    when_url_contains: list[str] = field(default_factory=list)
    text: Optional[str] = None
    value: Optional[str] = None
    label: Optional[str] = None
    once: bool = True
    wait_after_ms: int = 500
    message: Optional[str] = None


@dataclass
class QueueRetryConfig:
    """Click the queue page's own Retry button at a safe interval (>= 4 s)."""

    enabled: bool = True
    interval_seconds: float = MIN_QUEUE_RETRY_SECONDS
    button_texts: list[str] = field(
        default_factory=lambda: ["請重試", "请重试", "重試", "重试", "Retry"]
    )
    # Text shown while a retry is already in progress; never click these.
    exclude_texts: list[str] = field(
        default_factory=lambda: ["重試中", "重试中", "Retrying"]
    )
    button_selectors: list[str] = field(
        default_factory=lambda: [
            "button",
            "a",
            "input[type='button']",
            "input[type='submit']",
            "[role='button']",
            "[class*='retry' i]",
            "[id*='retry' i]",
        ]
    )
    # Used to recognise the queue page even when the URL does not say "queue".
    queue_page_selectors: list[str] = field(
        default_factory=lambda: [
            "text=你正在隊伍中",
            "text=你正在队伍中",
            "text=You are in-line",
        ]
    )


@dataclass
class BasketConfig:
    """Step 4: Shopping basket (01 購物籃) personal info, delivery, refund & payment method."""

    enabled: bool = True
    contact_name: str = ""
    phone_country_code: str = "852"
    phone_number: str = ""
    delivery_method: str = ""
    district: str = ""
    area: str = ""
    postal_code: str = ""
    street: str = ""
    unit_building: str = ""
    refund_option: str = "不可退款門票"
    payment_method: str = ""
    auto_submit_basket: bool = True
    auto_confirm_preview: bool = False


@dataclass
class FlowConfig:
    """Structured 4-step Cityline flow (前往購票 -> 繼續 -> 日期/票價/數量/確定 -> 購物籃)."""

    enabled: bool = False
    click_buy_button: bool = True
    buy_button_texts: list[str] = field(
        default_factory=lambda: [
            "前往購票",
            "前往购票",
            "立即購票",
            "立即购票",
            "購票",
            "购票",
            "Go to Purchase",
            "Purchase",
            "Buy Tickets",
            "Buy Now",
            "Book Now",
        ]
    )
    # Optional Step 1.5: Select show/event between Step 1 (前往購票) and Step 2 (繼續)
    select_event_enabled: bool = False
    event_keyword: str = ""
    click_continue_button: bool = True
    continue_button_texts: list[str] = field(
        default_factory=lambda: ["繼續", "继续", "Continue", "Proceed"]
    )
    select_date_enabled: bool = False
    date_keyword: str = ""
    time_keyword: str = ""
    select_price_enabled: bool = True
    price_keywords: str = ""
    select_quantity_enabled: bool = True
    ticket_quantity: str = "2"
    click_ticket_confirm: bool = True
    ticket_confirm_texts: list[str] = field(
        default_factory=lambda: ["確定", "确定", "Confirm"]
    )
    basket: BasketConfig = field(default_factory=BasketConfig)


@dataclass
class AppConfig:
    """Top-level application configuration."""

    browser: BrowserConfig
    notifications: NotificationConfig
    stages: StagesConfig
    assist_enabled: bool = True
    steps: list[StepConfig] = field(default_factory=list)
    queue_retry: QueueRetryConfig = field(default_factory=QueueRetryConfig)
    flow: FlowConfig = field(default_factory=FlowConfig)


def default_stages() -> StagesConfig:
    """Return sensible default stage detection rules."""
    return StagesConfig(
        checkout=StageRule(
            url_contains=["cybersource", "asiapay", "paydollar", "stripe", "mpgs", "order/receipt"],
            selectors=[
                "input[autocomplete='cc-number']",
                "input[name*='cardnumber' i]",
                "input[name*='card_number' i]",
                "iframe[src*='payment' i]",
                "iframe[src*='cybersource' i]",
                "iframe[src*='asiapay' i]",
                "iframe[src*='stripe' i]",
                "#paymentForm",
            ],
            notify_on_enter=True,
            message="已到達付款頁面，自動點擊已暫停！請核對金額並完成付款／銀行 OTP 驗證。",
        ),
        verification=StageRule(
            url_contains=["queue", "waiting", "challenge", "msg.cityline.com"],
            selectors=[
                "iframe[src*='turnstile']",
                "iframe[src*='recaptcha']",
                "iframe[src*='hcaptcha']",
                "[class*='captcha' i]",
                "[id*='queue' i]",
            ],
            notify_on_enter=True,
            message="偵測到排隊或驗證畫面，將會按設定等候／重試；如出現驗證碼請人手完成。",
        ),
        selection=StageRule(
            url_contains=["cityline.com", "event", "performance", "buy", "ticket"],
            selectors=[],
            notify_on_enter=True,
            message="已進入購票流程頁面，將會依照設定逐步輔助。",
        ),
    )


def default_steps() -> list[StepConfig]:
    """Return disabled starter template steps for custom advanced rules."""
    return []


def default_config() -> AppConfig:
    """Create a fresh default configuration with the 4-step Cityline flow enabled."""
    return AppConfig(
        browser=BrowserConfig(),
        notifications=NotificationConfig(),
        stages=default_stages(),
        assist_enabled=True,
        steps=default_steps(),
        queue_retry=QueueRetryConfig(enabled=True),
        flow=FlowConfig(enabled=True),
    )


def _ensure_dict(raw: Any, section: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"設定區段 '{section}' 必須為物件 (JSON object)。")
    return raw


def _ensure_str_list(raw: Any, field_name: str) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        stripped = raw.strip()
        return [stripped] if stripped else []
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError(f"欄位 '{field_name}' 必須為字串陣列。")
    return [item for item in raw if item.strip()]


def _parse_stage_rule(
    raw: Any, name: str, fallback: StageRule
) -> StageRule:
    if raw is None:
        return fallback
    data = _ensure_dict(raw, f"stages.{name}")
    return StageRule(
        url_contains=_ensure_str_list(
            data.get("url_contains", fallback.url_contains),
            f"stages.{name}.url_contains",
        ),
        selectors=_ensure_str_list(
            data.get("selectors", fallback.selectors),
            f"stages.{name}.selectors",
        ),
        notify_on_enter=bool(data.get("notify_on_enter", fallback.notify_on_enter)),
        message=str(data.get("message", fallback.message)),
    )


def _parse_step(raw: Any, index: int) -> StepConfig:
    data = _ensure_dict(raw, f"steps[{index}]")
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"steps[{index}].name 不能為空。")

    action = data.get("action")
    if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
        allowed = ", ".join(sorted(ALLOWED_ACTIONS))
        raise ValueError(
            f"steps[{index}] ('{name}') 的 action '{action}' 無效；只允許：{allowed}。"
        )

    selectors: list[str] = []
    if "selectors" in data and data["selectors"] is not None:
        selectors.extend(_ensure_str_list(data["selectors"], f"steps[{index}].selectors"))
    if "selector" in data and data["selector"] is not None:
        selectors.extend(_ensure_str_list(data["selector"], f"steps[{index}].selector"))

    if action != "notify_and_pause" and not selectors:
        raise ValueError(
            f"steps[{index}] ('{name}') 必須提供至少一個 selector / selectors。"
        )

    wait_after_ms = data.get("wait_after_ms", 500)
    if not isinstance(wait_after_ms, int) or wait_after_ms < 0:
        raise ValueError(f"steps[{index}].wait_after_ms 必須為大於或等於 0 的整數。")

    return StepConfig(
        name=name.strip(),
        enabled=bool(data.get("enabled", True)),
        action=action,
        selectors=selectors,
        when_url_contains=_ensure_str_list(
            data.get("when_url_contains"), f"steps[{index}].when_url_contains"
        ),
        text=data.get("text"),
        value=data.get("value"),
        label=data.get("label"),
        once=bool(data.get("once", True)),
        wait_after_ms=wait_after_ms,
        message=data.get("message"),
    )


def _parse_flow(raw: Any) -> FlowConfig:
    if raw is None:
        return FlowConfig(enabled=False)
    data = _ensure_dict(raw, "flow")
    defaults = FlowConfig()
    b_raw = _ensure_dict(data.get("basket"), "flow.basket")
    b_def = BasketConfig()
    basket = BasketConfig(
        enabled=bool(b_raw.get("enabled", b_def.enabled)),
        contact_name=str(b_raw.get("contact_name", b_def.contact_name)).strip(),
        phone_country_code=str(
            b_raw.get("phone_country_code", b_def.phone_country_code)
        ).strip(),
        phone_number=str(b_raw.get("phone_number", b_def.phone_number)).strip(),
        delivery_method=str(b_raw.get("delivery_method", b_def.delivery_method)).strip(),
        district=str(b_raw.get("district", b_def.district)).strip(),
        area=str(b_raw.get("area", b_def.area)).strip(),
        postal_code=str(b_raw.get("postal_code", b_def.postal_code)).strip(),
        street=str(b_raw.get("street", b_def.street)).strip(),
        unit_building=str(b_raw.get("unit_building", b_def.unit_building)).strip(),
        refund_option=str(b_raw.get("refund_option", b_def.refund_option)).strip(),
        payment_method=str(b_raw.get("payment_method", b_def.payment_method)).strip(),
        auto_submit_basket=bool(
            b_raw.get("auto_submit_basket", b_def.auto_submit_basket)
        ),
        auto_confirm_preview=bool(
            b_raw.get("auto_confirm_preview", b_def.auto_confirm_preview)
        ),
    )

    qty = str(data.get("ticket_quantity", defaults.ticket_quantity)).strip()
    select_qty_enabled = bool(
        data.get("select_quantity_enabled", defaults.select_quantity_enabled)
    )
    if select_qty_enabled and (not qty.isdigit() or int(qty) < 1):
        raise ValueError("flow.ticket_quantity（門票數目）必須為 >= 1 的整數。")

    return FlowConfig(
        enabled=bool(data.get("enabled", True)),
        click_buy_button=bool(
            data.get("click_buy_button", defaults.click_buy_button)
        ),
        buy_button_texts=_ensure_str_list(
            data.get("buy_button_texts", defaults.buy_button_texts),
            "flow.buy_button_texts",
        ),
        select_event_enabled=bool(
            data.get("select_event_enabled", defaults.select_event_enabled)
        ),
        event_keyword=str(data.get("event_keyword", defaults.event_keyword)).strip(),
        click_continue_button=bool(
            data.get("click_continue_button", defaults.click_continue_button)
        ),
        continue_button_texts=_ensure_str_list(
            data.get("continue_button_texts", defaults.continue_button_texts),
            "flow.continue_button_texts",
        ),
        select_date_enabled=bool(
            data.get("select_date_enabled", defaults.select_date_enabled)
        ),
        date_keyword=str(data.get("date_keyword", defaults.date_keyword)).strip(),
        time_keyword=str(data.get("time_keyword", defaults.time_keyword)).strip(),
        select_price_enabled=bool(
            data.get("select_price_enabled", defaults.select_price_enabled)
        ),
        price_keywords=str(data.get("price_keywords", defaults.price_keywords)).strip(),
        select_quantity_enabled=select_qty_enabled,
        ticket_quantity=qty or "1",
        click_ticket_confirm=bool(
            data.get("click_ticket_confirm", defaults.click_ticket_confirm)
        ),
        ticket_confirm_texts=_ensure_str_list(
            data.get("ticket_confirm_texts", defaults.ticket_confirm_texts),
            "flow.ticket_confirm_texts",
        ),
        basket=basket,
    )


def config_to_dict(config: AppConfig) -> dict[str, Any]:
    """Convert an AppConfig instance into a clean JSON-serializable dict."""
    def _stage_dict(rule: StageRule) -> dict[str, Any]:
        return {
            "url_contains": list(rule.url_contains),
            "selectors": list(rule.selectors),
            "notify_on_enter": bool(rule.notify_on_enter),
            "message": rule.message,
        }

    steps_list: list[dict[str, Any]] = []
    for step in config.steps:
        item: dict[str, Any] = {
            "name": step.name,
            "enabled": bool(step.enabled),
            "action": step.action,
            "selectors": list(step.selectors),
            "when_url_contains": list(step.when_url_contains),
            "once": bool(step.once),
            "wait_after_ms": int(step.wait_after_ms),
        }
        if step.text is not None:
            item["text"] = step.text
        if step.value is not None:
            item["value"] = step.value
        if step.label is not None:
            item["label"] = step.label
        if step.message is not None:
            item["message"] = step.message
        steps_list.append(item)

    f = config.flow
    b = f.basket

    return {
        "browser": {
            "start_url": config.browser.start_url,
            "channel": config.browser.channel,
            "user_data_dir": config.browser.user_data_dir,
            "poll_interval_ms": int(config.browser.poll_interval_ms),
        },
        "notifications": {
            "sound_enabled": bool(config.notifications.sound_enabled),
            "desktop_popup_enabled": bool(config.notifications.desktop_popup_enabled),
            "cooldown_seconds": int(config.notifications.cooldown_seconds),
            "telegram_bot_token": config.notifications.telegram_bot_token,
            "telegram_chat_id": config.notifications.telegram_chat_id,
            "discord_webhook_url": config.notifications.discord_webhook_url,
        },
        "stages": {
            "checkout": _stage_dict(config.stages.checkout),
            "verification": _stage_dict(config.stages.verification),
            "selection": _stage_dict(config.stages.selection),
        },
        "assist_enabled": bool(config.assist_enabled),
        "steps": steps_list,
        "queue_retry": {
            "enabled": bool(config.queue_retry.enabled),
            "interval_seconds": float(config.queue_retry.interval_seconds),
            "button_texts": list(config.queue_retry.button_texts),
            "exclude_texts": list(config.queue_retry.exclude_texts),
            "button_selectors": list(config.queue_retry.button_selectors),
            "queue_page_selectors": list(config.queue_retry.queue_page_selectors),
        },
        "flow": {
            "enabled": bool(f.enabled),
            "click_buy_button": bool(f.click_buy_button),
            "buy_button_texts": list(f.buy_button_texts),
            "select_event_enabled": bool(f.select_event_enabled),
            "event_keyword": f.event_keyword,
            "click_continue_button": bool(f.click_continue_button),
            "continue_button_texts": list(f.continue_button_texts),
            "select_date_enabled": bool(f.select_date_enabled),
            "date_keyword": f.date_keyword,
            "time_keyword": f.time_keyword,
            "select_price_enabled": bool(f.select_price_enabled),
            "price_keywords": f.price_keywords,
            "select_quantity_enabled": bool(f.select_quantity_enabled),
            "ticket_quantity": f.ticket_quantity,
            "click_ticket_confirm": bool(f.click_ticket_confirm),
            "ticket_confirm_texts": list(f.ticket_confirm_texts),
            "basket": {
                "enabled": bool(b.enabled),
                "contact_name": b.contact_name,
                "phone_country_code": b.phone_country_code,
                "phone_number": b.phone_number,
                "delivery_method": b.delivery_method,
                "district": b.district,
                "area": b.area,
                "postal_code": b.postal_code,
                "street": b.street,
                "unit_building": b.unit_building,
                "refund_option": b.refund_option,
                "payment_method": b.payment_method,
                "auto_submit_basket": bool(b.auto_submit_basket),
                "auto_confirm_preview": bool(b.auto_confirm_preview),
            },
        },
    }


def load_config_from_dict(raw_data: Any) -> AppConfig:
    """Validate and parse configuration from an already-parsed dict."""
    root = _ensure_dict(raw_data, "root")

    browser_raw = _ensure_dict(root.get("browser"), "browser")
    start_url = browser_raw.get("start_url")
    if not isinstance(start_url, str) or not start_url.strip():
        raise ValueError("browser.start_url（目標網址）不能為空。")

    poll_interval_ms = browser_raw.get("poll_interval_ms", 1000)
    if not isinstance(poll_interval_ms, int) or poll_interval_ms < MIN_POLL_INTERVAL_MS:
        raise ValueError(
            f"browser.poll_interval_ms（檢查間隔）必須為 >= {MIN_POLL_INTERVAL_MS} 毫秒的整數（目前為 {poll_interval_ms}）。"
        )

    channel = browser_raw.get("channel")
    if channel is not None and (not isinstance(channel, str) or not channel.strip()):
        channel = None

    user_data_dir = browser_raw.get("user_data_dir", "browser_profile")
    if not isinstance(user_data_dir, str) or not user_data_dir.strip():
        raise ValueError("browser.user_data_dir 必須為有效路徑字串。")

    browser = BrowserConfig(
        start_url=start_url.strip(),
        channel=channel,
        user_data_dir=user_data_dir.strip(),
        poll_interval_ms=poll_interval_ms,
    )

    notif_raw = _ensure_dict(root.get("notifications"), "notifications")
    cooldown = notif_raw.get("cooldown_seconds", 15)
    if not isinstance(cooldown, int) or cooldown < 0:
        raise ValueError("notifications.cooldown_seconds 必須為大於或等於 0 的整數。")

    notifications = NotificationConfig(
        sound_enabled=bool(notif_raw.get("sound_enabled", True)),
        desktop_popup_enabled=bool(notif_raw.get("desktop_popup_enabled", True)),
        cooldown_seconds=cooldown,
        telegram_bot_token=str(notif_raw.get("telegram_bot_token", "")).strip(),
        telegram_chat_id=str(notif_raw.get("telegram_chat_id", "")).strip(),
        discord_webhook_url=str(notif_raw.get("discord_webhook_url", "")).strip(),
    )

    stages_raw = _ensure_dict(root.get("stages"), "stages")
    fallbacks = default_stages()
    stages = StagesConfig(
        checkout=_parse_stage_rule(
            stages_raw.get("checkout"), "checkout", fallbacks.checkout
        ),
        verification=_parse_stage_rule(
            stages_raw.get("verification"), "verification", fallbacks.verification
        ),
        selection=_parse_stage_rule(
            stages_raw.get("selection"), "selection", fallbacks.selection
        ),
    )

    steps_raw = root.get("steps", [])
    if not isinstance(steps_raw, list):
        raise ValueError("steps 必須為陣列。")
    steps = [_parse_step(item, idx) for idx, item in enumerate(steps_raw)]

    qr_raw = _ensure_dict(root.get("queue_retry"), "queue_retry")
    qr_default = QueueRetryConfig(enabled=False)
    interval = qr_raw.get("interval_seconds", qr_default.interval_seconds)
    if (
        isinstance(interval, bool)
        or not isinstance(interval, (int, float))
        or interval < MIN_QUEUE_RETRY_SECONDS
    ):
        raise ValueError(
            f"queue_retry.interval_seconds（排隊重試間隔）最少要 {MIN_QUEUE_RETRY_SECONDS:g} 秒"
            f"（Cityline 提示短過 3 秒有機會被封鎖），目前為 {interval}。"
        )
    queue_retry = QueueRetryConfig(
        enabled=bool(qr_raw.get("enabled", qr_default.enabled)),
        interval_seconds=float(interval),
        button_texts=_ensure_str_list(
            qr_raw.get("button_texts", qr_default.button_texts), "queue_retry.button_texts"
        ),
        exclude_texts=_ensure_str_list(
            qr_raw.get("exclude_texts", qr_default.exclude_texts), "queue_retry.exclude_texts"
        ),
        button_selectors=_ensure_str_list(
            qr_raw.get("button_selectors", qr_default.button_selectors),
            "queue_retry.button_selectors",
        ),
        queue_page_selectors=_ensure_str_list(
            qr_raw.get("queue_page_selectors", qr_default.queue_page_selectors),
            "queue_retry.queue_page_selectors",
        ),
    )
    if queue_retry.enabled and not queue_retry.button_texts:
        raise ValueError("queue_retry.button_texts 不能為空。")

    flow = _parse_flow(root.get("flow"))

    return AppConfig(
        browser=browser,
        notifications=notifications,
        stages=stages,
        assist_enabled=bool(root.get("assist_enabled", True)),
        steps=steps,
        queue_retry=queue_retry,
        flow=flow,
    )


def load_config(path: str | Path) -> AppConfig:
    """Load, normalize, and validate a JSON configuration file."""
    config_path = Path(path)
    if not config_path.exists():
        raise ValueError(f"找不到設定檔：{config_path}")

    try:
        raw_data = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"設定檔 JSON 格式錯誤（{config_path}）：{exc}") from exc

    return load_config_from_dict(raw_data)


def save_config(config: AppConfig, path: str | Path) -> None:
    """Validate and save an AppConfig to UTF-8 JSON."""
    data = config_to_dict(config)
    validated = load_config_from_dict(data)
    serialized = json.dumps(config_to_dict(validated), ensure_ascii=False, indent=2) + "\n"
    config_path = Path(path)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(serialized, encoding="utf-8")
