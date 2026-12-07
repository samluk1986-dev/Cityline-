"""Playwright human-in-the-loop ticket-selection and notification assistant."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from playwright.sync_api import BrowserContext, Error as PlaywrightError
from playwright.sync_api import Locator, Page, Playwright, sync_playwright

from src.card import CardInfo, fill_card_fields, has_visible_card_fields
from src.config import (
    MIN_QUEUE_RETRY_SECONDS,
    AppConfig,
    StageRule,
    StepConfig,
    get_app_base_dir,
)
from src.flow import CitylineFlowRunner
from src.notifier import Notifier

# Number of checkout poll cycles to keep trying card autofill (payment iframes load late).
CARD_FILL_MAX_ATTEMPTS = 30

# If any of these is visible, a human challenge is on screen: never click anything.
CHALLENGE_SELECTORS = [
    "iframe[src*='turnstile']",
    "iframe[src*='challenges.cloudflare.com']",
    "iframe[src*='recaptcha']",
    "iframe[src*='hcaptcha']",
    "[class*='captcha' i]",
    "[id*='captcha' i]",
]


def _ensure_playwright_browsers_env() -> None:
    """Point frozen PyInstaller builds to the user's Playwright browser cache when available."""
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        ms_pw = Path(local_app_data) / "ms-playwright"
        if ms_pw.exists():
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(ms_pw)


class TicketAssistant:
    """Watches a visible persistent browser tab and assists with configured steps."""

    def __init__(
        self,
        config: AppConfig,
        notifier: Notifier,
        dry_run: bool = False,
        _test_headless: bool = False,
        stop_event: Optional[threading.Event] = None,
        log_callback: Optional[Callable[[str], None]] = None,
        card_info: Optional[CardInfo] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.config = config
        self._clock = clock or time.monotonic
        self._queue_timer_start: Optional[float] = None
        self._queue_retry_count = 0
        self.card_info = card_info
        self._card_filled: set[str] = set()
        self._card_attempts = 0
        self.notifier = notifier
        self.dry_run = dry_run
        self._test_headless = _test_headless
        self.stop_event = stop_event
        self._log_callback = log_callback
        self.completed_steps: set[str] = set()
        self._dry_run_logged: set[str] = set()
        self.paused_for_checkout: bool = False
        self.paused_by_step: bool = False
        self.current_stage: str = "idle"
        self.flow_runner: Optional[CitylineFlowRunner] = (
            CitylineFlowRunner(config.flow, self._log, dry_run=dry_run)
            if config.flow.enabled
            else None
        )

    def _log(self, msg: str) -> None:
        if self._log_callback is not None:
            self._log_callback(msg)
            return
        if sys.stdout is not None:
            print(msg)

    def _should_stop(self) -> bool:
        return bool(self.stop_event and self.stop_event.is_set())

    def _resolve_user_data_dir(self) -> Path:
        raw = Path(self.config.browser.user_data_dir)
        if raw.is_absolute():
            return raw
        return (get_app_base_dir() / raw).resolve()

    def _matches_stage_rule(self, page: Page, rule: StageRule) -> bool:
        try:
            current_url = (page.url or "").lower()
        except PlaywrightError:
            return False

        for fragment in rule.url_contains:
            if fragment.lower() in current_url:
                return True

        for selector in rule.selectors:
            if self._is_selector_visible(page, selector):
                return True

        return False

    def _is_selector_visible(self, page: Page, selector: str) -> bool:
        try:
            locator = page.locator(selector)
            count = locator.count()
            for idx in range(min(count, 5)):
                if locator.nth(idx).is_visible():
                    return True
        except PlaywrightError:
            return False
        return False

    def detect_stage(self, page: Page) -> str:
        """Detect the current page stage in strict safety priority order."""
        if self.flow_runner is not None:
            # 1) Queue / Verification can appear between ANY two steps -> handle first.
            if self._matches_stage_rule(page, self.config.stages.verification):
                return "verification"
            for selector in self.config.queue_retry.queue_page_selectors:
                if self._is_selector_visible(page, selector):
                    return "verification"
            if self._challenge_visible(page):
                return "verification"

            is_basket = self.flow_runner.is_basket_page(page)
            has_card = has_visible_card_fields(page)

            # 2) Credit card fields visible -> checkout (unless basket personal info not filled yet).
            if has_card and (
                not is_basket
                or not self.config.flow.basket.enabled
                or self.flow_runner.basket_form_filled
            ):
                return "checkout"

            # 3) Editable 01 購物籃 form -> stay in selection until Step 4 completes.
            if is_basket:
                if (
                    self.config.flow.basket.enabled
                    and not self.flow_runner.basket_submitted
                ):
                    return "selection"
                return "checkout"

            # 4) Read-only 02 交易預覽 -> optionally click confirm to enter gateway, else checkout.
            if self.flow_runner.is_preview_page(page):
                if (
                    self.config.flow.basket.enabled
                    and self.config.flow.basket.auto_confirm_preview
                    and not self.flow_runner.preview_confirmed
                    and not has_card
                ):
                    return "selection"
                return "checkout"

            # 5) External payment gateway / checkout rules.
            if self._matches_stage_rule(page, self.config.stages.checkout):
                return "checkout"

            if self._matches_stage_rule(page, self.config.stages.selection):
                return "selection"
            if self.flow_runner.classify_page(page) != "other":
                return "selection"
            return "idle"

        # Legacy generic-steps mode
        if self._matches_stage_rule(page, self.config.stages.checkout):
            return "checkout"
        if self._matches_stage_rule(page, self.config.stages.verification):
            return "verification"
        for selector in self.config.queue_retry.queue_page_selectors:
            if self._is_selector_visible(page, selector):
                return "verification"
        if self._matches_stage_rule(page, self.config.stages.selection):
            return "selection"
        return "idle"

    def _find_visible_locator(self, page: Page, step: StepConfig) -> Optional[Locator]:
        for selector in step.selectors:
            try:
                base = page.locator(selector)
                if step.action == "click_by_text" and step.text:
                    needle = step.text.lower()
                    count = base.count()
                    for idx in range(count):
                        candidate = base.nth(idx)
                        if not candidate.is_visible():
                            continue
                        content = (candidate.inner_text() or "").strip()
                        if not content:
                            content = (candidate.get_attribute("value") or "").strip()
                        if needle in content.lower():
                            return candidate
                else:
                    count = base.count()
                    for idx in range(count):
                        candidate = base.nth(idx)
                        if candidate.is_visible():
                            return candidate
            except PlaywrightError:
                continue
        return None

    def _select_option(self, locator: Locator, step: StepConfig) -> None:
        if step.value is not None and step.value != "":
            try:
                locator.select_option(value=step.value, timeout=3000)
                return
            except PlaywrightError:
                if step.label is None and step.text is None:
                    # Also try matching option label/text if user entered visible text into value
                    needle = step.value.lower()
                    options = locator.locator("option")
                    for idx in range(options.count()):
                        opt = options.nth(idx)
                        if needle in (opt.inner_text() or "").strip().lower():
                            locator.select_option(index=idx, timeout=3000)
                            return
                    raise
        if step.label is not None and step.label != "":
            locator.select_option(label=step.label, timeout=3000)
            return
        if step.text is not None and step.text != "":
            needle = step.text.lower()
            options = locator.locator("option")
            count = options.count()
            for idx in range(count):
                opt = options.nth(idx)
                text = (opt.inner_text() or "").strip()
                if needle in text.lower():
                    val = opt.get_attribute("value")
                    if val is not None:
                        locator.select_option(value=val, timeout=3000)
                    else:
                        locator.select_option(index=idx, timeout=3000)
                    return
            raise PlaywrightError(f"找不到包含文字 '{step.text}' 的選項。")
        raise PlaywrightError(f"步驟 '{step.name}' 的 select_option 未指定 value / label / text。")

    def _highlight_locator(self, locator: Locator) -> None:
        try:
            locator.scroll_into_view_if_needed(timeout=2000)
            locator.evaluate("el => { el.style.outline = '2px solid #00c853'; }")
        except PlaywrightError:
            pass

    def run_steps_once(self, page: Page) -> bool:
        """Execute at most one eligible step, then return so stage can be re-checked."""
        if not self.config.assist_enabled or self.paused_for_checkout or self.paused_by_step:
            return False

        stage = self.detect_stage(page)
        if stage in ("checkout", "verification"):
            return False

        try:
            current_url = (page.url or "").lower()
        except PlaywrightError:
            return False

        for step in self.config.steps:
            if not step.enabled:
                continue
            if step.once and step.name in self.completed_steps:
                continue
            if step.when_url_contains and not any(
                frag.lower() in current_url for frag in step.when_url_contains
            ):
                continue

            if step.action == "notify_and_pause":
                if self.dry_run:
                    if step.name not in self._dry_run_logged:
                        self._log(f"[DRY-RUN] 將會執行暫停通知步驟：{step.name}")
                        self._dry_run_logged.add(step.name)
                    continue

                msg = step.message or f"已到達步驟「{step.name}」，請手動確認。"
                self._log(f"[暫停] {msg}")
                self.notifier.notify(
                    title=f"輔助步驟暫停：{step.name}",
                    message=msg,
                    event_key=f"step_pause_{step.name}",
                    urgent=True,
                )
                if step.once:
                    self.completed_steps.add(step.name)
                if self._log_callback is None and sys.stdin and sys.stdin.isatty():
                    input("請在瀏覽器完成操作後，按 Enter 繼續...")
                else:
                    self.paused_by_step = True
                return True

            locator = self._find_visible_locator(page, step)
            if locator is None:
                continue

            if self.dry_run:
                self._highlight_locator(locator)
                if step.name not in self._dry_run_logged:
                    self._log(f"[DRY-RUN] 會執行步驟：{step.name} ({step.action})")
                    self._dry_run_logged.add(step.name)
                continue

            try:
                if step.action in ("click", "click_by_text"):
                    locator.scroll_into_view_if_needed(timeout=3000)
                    locator.click(timeout=3000)
                elif step.action == "select_option":
                    locator.scroll_into_view_if_needed(timeout=3000)
                    self._select_option(locator, step)
                elif step.action == "fill":
                    locator.scroll_into_view_if_needed(timeout=3000)
                    locator.fill(step.value or "", timeout=3000)
            except PlaywrightError as exc:
                self._log(f"[步驟重試] 執行「{step.name}」時未成功：{exc}")
                return False

            self._log(f"[輔助] 已執行步驟：{step.name}")
            if step.once:
                self.completed_steps.add(step.name)
            if step.wait_after_ms > 0:
                page.wait_for_timeout(step.wait_after_ms)
            return True

        return False

    def handle_stage(self, page: Page) -> str:
        """Detect stage, fire transition alerts, and run safe assist steps."""
        stage = self.detect_stage(page)
        prev_stage = self.current_stage

        if stage != prev_stage:
            self.current_stage = stage
            if stage == "checkout":
                self.paused_for_checkout = True
                msg = self.config.stages.checkout.message or (
                    "已到達付款頁面，自動操作已暫停，請立即人手核對並付款！"
                )
                self._log(f"\n[付款階段] {msg}")
                if self.config.stages.checkout.notify_on_enter:
                    self.notifier.notify(
                        title="到達付款頁面！請立即手動付款",
                        message=msg,
                        event_key="stage_checkout",
                        urgent=True,
                    )
            else:
                if self.paused_for_checkout:
                    self.paused_for_checkout = False
                    self._log("[狀態] 已離開付款頁面，恢復一般監察。")

                if stage == "verification":
                    msg = self.config.stages.verification.message or (
                        "偵測到排隊或驗證畫面，請在瀏覽器中人手完成。"
                    )
                    self._log(f"\n[排隊/驗證階段] {msg}")
                    qr = self.config.queue_retry
                    if qr.enabled and not self.dry_run:
                        self._log(
                            f"[排隊] 已開啟自動重試：每 {max(qr.interval_seconds, MIN_QUEUE_RETRY_SECONDS):g} 秒撳一次「重試」；"
                            "見到驗證碼會停手，等你人手處理。"
                        )
                    if self.config.stages.verification.notify_on_enter:
                        self.notifier.notify(
                            title="偵測到排隊或驗證畫面",
                            message=msg,
                            event_key="stage_verification",
                            urgent=False,
                        )
                elif stage == "selection":
                    msg = self.config.stages.selection.message or (
                        "已進入選票頁面，輔助步驟將依設定執行。"
                    )
                    self._log(f"\n[選票階段] {msg}")
                    if self.config.stages.selection.notify_on_enter:
                        self.notifier.notify(
                            title="已進入選票頁面！",
                            message=msg,
                            event_key="stage_selection",
                            urgent=True,
                        )

        if stage == "checkout":
            self._try_card_autofill(page)
        elif stage == "verification":
            self._maybe_click_queue_retry(page)
        elif stage in ("selection", "idle") and not self.paused_for_checkout:
            if self.flow_runner is not None:
                acted = self.flow_runner.step_once(page)
                if not acted and self.config.steps:
                    self.run_steps_once(page)
            else:
                self.run_steps_once(page)

        if stage != "verification":
            self._queue_timer_start = None
            self._queue_retry_count = 0

        if stage != "checkout":
            # Allow a fresh autofill attempt if the user comes back to checkout later.
            self._card_filled = set()
            self._card_attempts = 0

        return stage

    def _challenge_visible(self, page: Page) -> bool:
        return any(self._is_selector_visible(page, s) for s in CHALLENGE_SELECTORS)

    def _find_retry_button(self, page: Page) -> Optional[Locator]:
        qr = self.config.queue_retry
        wanted = list(
            dict.fromkeys([t.lower() for t in qr.button_texts] + ["請重試", "请重试", "retry"])
        )
        excluded = list(
            dict.fromkeys([t.lower() for t in qr.exclude_texts] + ["重試中", "重试中", "retrying"])
        )
        for selector in qr.button_selectors:
            try:
                loc = page.locator(selector)
                for i in range(min(loc.count(), 20)):
                    cand = loc.nth(i)
                    if not cand.is_visible():
                        continue
                    text = (cand.inner_text() or "").strip()
                    if not text:
                        text = (cand.get_attribute("value") or "").strip()
                    low = text.lower()
                    if any(x in low for x in excluded):
                        continue
                    if any(w in low for w in wanted):
                        return cand
            except PlaywrightError:
                continue
        return None

    def _maybe_click_queue_retry(self, page: Page) -> bool:
        """Click the queue page's Retry button at most once every interval_seconds (>= 4 s).

        Never reloads the page, and never clicks while a CAPTCHA / challenge is visible.
        """
        qr = self.config.queue_retry
        if not qr.enabled or self.dry_run:
            return False

        now = self._clock()
        if self._queue_timer_start is None:
            # Start counting from when the queue page is first seen.
            self._queue_timer_start = now
            return False

        interval = max(qr.interval_seconds, MIN_QUEUE_RETRY_SECONDS)
        if now - self._queue_timer_start < interval:
            return False

        if self._challenge_visible(page):
            return False

        button = self._find_retry_button(page)
        if button is None:
            return False
        try:
            if not button.is_enabled():
                return False
            button.click(timeout=2000)
        except PlaywrightError:
            return False

        # Restart the timer only after a real click, so clicks are always >= interval apart.
        self._queue_timer_start = self._clock()
        self._queue_retry_count += 1
        self._log(f"[排隊] 已撳「重試」（第 {self._queue_retry_count} 次，間隔 {interval:g} 秒）")
        return True

    def _try_card_autofill(self, page: Page) -> None:
        """Pre-fill card fields on checkout. Never clicks pay / submit."""
        if self.card_info is None or self.dry_run:
            return
        if "number" in self._card_filled and "cvv" in self._card_filled:
            return
        if self._card_attempts >= CARD_FILL_MAX_ATTEMPTS:
            return
        self._card_attempts += 1
        before = len(self._card_filled)
        self._card_filled = fill_card_fields(
            page, self.card_info, self._log, self._card_filled
        )
        if len(self._card_filled) > before and "number" in self._card_filled:
            self._log("[卡資料] 已預填，請核對金額後自己撳「付款」及完成銀行驗證。")
        elif self._card_attempts == CARD_FILL_MAX_ATTEMPTS and not self._card_filled:
            self._log("[卡資料] 搵唔到卡號欄位，請人手輸入。")

    def _launch_persistent_context(
        self, p: Playwright, headless: bool
    ) -> BrowserContext:
        _ensure_playwright_browsers_env()
        user_data_path = str(self._resolve_user_data_dir())
        kwargs: dict[str, object] = {
            "user_data_dir": user_data_path,
            "headless": headless,
            "viewport": None,
        }
        if self.config.browser.channel:
            kwargs["channel"] = self.config.browser.channel
            return p.chromium.launch_persistent_context(**kwargs)

        try:
            return p.chromium.launch_persistent_context(**kwargs)
        except PlaywrightError as exc:
            if sys.platform == "win32" and "Executable doesn't exist" in str(exc):
                self._log("[提示] 未找到內置 Chromium，自動改用系統 Microsoft Edge 開啟。")
                kwargs["channel"] = "msedge"
                return p.chromium.launch_persistent_context(**kwargs)
            raise

    def _resolve_active_page(
        self, context: BrowserContext, current_page: Page, known_pages: set[int]
    ) -> Optional[Page]:
        """Follow newly opened Cityline/payment tabs automatically."""
        open_pages = [p for p in context.pages if not p.is_closed()]
        if not open_pages:
            return None

        # Detect any newly opened tab (e.g. clicking 前往購票 opens a new tab).
        for p in reversed(open_pages):
            if id(p) not in known_pages:
                known_pages.add(id(p))
                try:
                    p.wait_for_load_state("domcontentloaded", timeout=3000)
                except PlaywrightError:
                    pass
                try:
                    p.bring_to_front()
                except PlaywrightError:
                    pass
                self._log(f"[分頁] 偵測到新分頁，已自動切換跟進：{p.url}")
                return p

        if current_page.is_closed():
            return open_pages[-1]
        return current_page

    def run(self) -> None:
        """Open the visible persistent browser and run the passive assist loop."""
        mode_label = (
            "DRY-RUN 預演模式（只標記框線，唔會點擊）"
            if self.dry_run
            else "半自動輔助模式"
        )
        self._log(f"啟動 Cityline 購票輔助助手（{mode_label}）")
        self._log(f"目標網址：{self.config.browser.start_url}")
        self._log(f"瀏覽器設定檔目錄：{self._resolve_user_data_dir()}")
        self._log("提示：如要停止程式，可按介面「停止」或直接關閉瀏覽器視窗。\n")

        with sync_playwright() as p:
            context = self._launch_persistent_context(p, headless=self._test_headless)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                known_pages: set[int] = {id(pg) for pg in context.pages}
                page.goto(self.config.browser.start_url, wait_until="domcontentloaded")

                while not self._should_stop():
                    active = self._resolve_active_page(context, page, known_pages)
                    if active is None:
                        break
                    page = active

                    self.handle_stage(page)
                    remaining = self.config.browser.poll_interval_ms
                    while remaining > 0 and not self._should_stop() and not page.is_closed():
                        chunk = min(remaining, 250)
                        page.wait_for_timeout(chunk)
                        remaining -= chunk

                if self._should_stop():
                    self._log("\n已收到停止指令，正在關閉瀏覽器...")
            except KeyboardInterrupt:
                self._log("\n收到中斷指令，正在關閉輔助程式...")
            except PlaywrightError as exc:
                if "Target page, context or browser has been closed" in str(exc):
                    self._log("\n瀏覽器視窗已關閉，程式結束。")
                else:
                    raise
            finally:
                try:
                    context.close()
                except PlaywrightError:
                    pass

    def inspect(self, url: Optional[str] = None) -> None:
        """Open the visible browser and pause with Playwright Inspector for selector lookup."""
        target_url = url or self.config.browser.start_url
        self._log("啟動網頁元素檢查模式（Inspect Mode）")
        self._log(f"開啟網址：{target_url}")
        self._log(
            "使用說明：可用彈出嘅 Playwright Inspector「Pick locator」點選按鈕，或喺瀏覽器按 F12 -> Inspect -> Copy selector。完成後關閉瀏覽器視窗即可。\n"
        )

        with sync_playwright() as p:
            context = self._launch_persistent_context(p, headless=False)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(target_url, wait_until="domcontentloaded")
                page.pause()
            except KeyboardInterrupt:
                self._log("\n已結束檢查模式。")
            except PlaywrightError as exc:
                if "Target page, context or browser has been closed" not in str(exc):
                    raise
            finally:
                try:
                    context.close()
                except PlaywrightError:
                    pass
