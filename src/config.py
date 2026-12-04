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

    enabled: bool = False
    interval_seconds: float = MIN_QUEUE_RETRY_SECONDS
    button_texts: list[str] = field(default_factory=lambda: ["請重試", "Retry"])
    # Text shown while a retry is already in progress; never click these.
    exclude_texts: list[str] = field(
        default_factory=lambda: ["重試中", "Retrying"]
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
            "text=You are in-line",
        ]
    )


@dataclass
class AppConfig:
    """Top-level application configuration."""

    browser: BrowserConfig
    notifications: NotificationConfig
    stages: StagesConfig
    assist_enabled: bool = True
    steps: list[StepConfig] = field(default_factory=list)
    queue_retry: QueueRetryConfig = field(default_factory=QueueRetryConfig)


def default_stages() -> StagesConfig:
    """Return sensible default stage detection rules."""
    return StagesConfig(
        checkout=StageRule(
            url_contains=["checkout", "payment", "pay", "order/confirm"],
            selectors=[
                "input[name*='card' i]",
                "iframe[src*='payment' i]",
                "iframe[src*='cybersource' i]",
                "iframe[src*='stripe' i]",
                "#paymentForm",
            ],
            notify_on_enter=True,
            message="已到達付款頁面，自動操作已暫停！請立即人手核對資料並用瀏覽器 Autofill / Apple Pay / Google Pay 完成付款。",
        ),
        verification=StageRule(
            url_contains=["queue", "waiting", "challenge"],
            selectors=[
                "iframe[src*='turnstile']",
                "iframe[src*='recaptcha']",
                "iframe[src*='hcaptcha']",
                "[class*='captcha' i]",
                "[id*='queue' i]",
            ],
            notify_on_enter=True,
            message="偵測到排隊或驗證畫面，程式已暫停點擊，請等官方頁面自然排隊或人手完成驗證。",
        ),
        selection=StageRule(
            url_contains=["eventdetail", "performance", "buy", "ticket"],
            selectors=[],
            notify_on_enter=True,
            message="已進入購票／選票頁面，將會依照已啟用嘅步驟輔助揀選。",
        ),
    )


def default_steps() -> list[StepConfig]:
    """Return disabled starter template steps so users can easily fill in keywords."""
    return [
        StepConfig(
            name="選擇演出",
            enabled=False,
            action="click_by_text",
            selectors=["a", "button"],
            text="請填入目標演出關鍵字",
            when_url_contains=["Events.html"],
            once=True,
            wait_after_ms=800,
        ),
        StepConfig(
            name="選擇日期或場次",
            enabled=False,
            action="click_by_text",
            selectors=["button", "a", ".performance-item"],
            text="2026-12-31",
            when_url_contains=["event"],
            once=True,
            wait_after_ms=600,
        ),
        StepConfig(
            name="選擇票價或區域",
            enabled=False,
            action="click_by_text",
            selectors=["button", ".price-zone", "li"],
            text="HK$980",
            when_url_contains=[],
            once=True,
            wait_after_ms=500,
        ),
        StepConfig(
            name="選擇票數",
            enabled=False,
            action="select_option",
            selectors=["select.ticket-qty", "select[name*='qty' i]", "select"],
            value="2",
            when_url_contains=[],
            once=True,
            wait_after_ms=500,
        ),
        StepConfig(
            name="前往結帳",
            enabled=False,
            action="click_by_text",
            selectors=["button", "input[type='submit']"],
            text="下一步",
            when_url_contains=[],
            once=True,
            wait_after_ms=800,
        ),
    ]


def default_config() -> AppConfig:
    """Create a fresh default configuration."""
    return AppConfig(
        browser=BrowserConfig(),
        notifications=NotificationConfig(),
        stages=default_stages(),
        assist_enabled=True,
        steps=default_steps(),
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
    qr_default = QueueRetryConfig()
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

    return AppConfig(
        browser=browser,
        notifications=notifications,
        stages=stages,
        assist_enabled=bool(root.get("assist_enabled", True)),
        steps=steps,
        queue_retry=queue_retry,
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
