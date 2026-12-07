"""Structured 4-step Cityline flow runner (Landing -> Overview -> Ticket -> Basket)."""

from __future__ import annotations

import re
from typing import Callable, Optional

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page

from src.card import has_visible_card_fields
from src.config import FlowConfig

SOLD_OUT_MARKERS = (
    "售罄",
    "已售完",
    "已售罄",
    "暫滿",
    "暂满",
    "soldout",
    "unavailable",
    "notavailable",
    "quotaexceeded",
)
EXCLUDE_BUTTON_MARKERS = (
    "返回",
    "取消",
    "更改",
    "購買更多",
    "购买更多",
    "分享",
    "登出",
    "登入",
    "back",
    "cancel",
    "edit",
    "change",
    "buymore",
    "share",
    "logout",
    "login",
    "signin",
    "signout",
)
MARKETING_CHECKBOX_MARKERS = (
    "推廣",
    "推广",
    "宣傳",
    "宣传",
    "優惠資訊",
    "优惠资讯",
    "接收",
    "marketing",
    "promo",
    "promotional",
    "newsletter",
    "directmail",
)
TERMS_CHECKBOX_MARKERS = (
    "同意",
    "條款",
    "条款",
    "細則",
    "细则",
    "閱讀",
    "阅读",
    "確認",
    "确认",
    "agree",
    "terms",
    "conditions",
    "accept",
)

CHINESE_MONTHS: dict[int, tuple[str, ...]] = {
    1: ("一月", "1月", "01月", "jan", "january"),
    2: ("二月", "2月", "02月", "feb", "february"),
    3: ("三月", "3月", "03月", "mar", "march"),
    4: ("四月", "4月", "04月", "apr", "april"),
    5: ("五月", "5月", "05月", "may"),
    6: ("六月", "6月", "06月", "jun", "june"),
    7: ("七月", "7月", "07月", "jul", "july"),
    8: ("八月", "8月", "08月", "aug", "august"),
    9: ("九月", "9月", "09月", "sep", "sept", "september"),
    10: ("十月", "10月", "10月", "oct", "october"),
    11: ("十一月", "11月", "nov", "november"),
    12: ("十二月", "12月", "dec", "december"),
}

# Bilingual delivery method keyword expansion so typing e.g. "快遞" also matches "Courier"
DELIVERY_SYNONYMS: tuple[tuple[str, ...], ...] = (
    ("快遞", "快递", "速遞", "速递", "courier", "delivery", "post", "mail"),
    ("電子", "电子", "eticket", "e-ticket", "electronic", "mobileticket"),
    ("自助", "取票機", "取票机", "kiosk", "self-pickup", "selfpickup", "selfcollect"),
)

# Built-in bilingual button defaults merged even if loading an older config.json
BUILTIN_BUY_TEXTS = (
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
)
BUILTIN_CONTINUE_TEXTS = ("繼續", "继续", "Continue", "Proceed")
BUILTIN_CONFIRM_TEXTS = ("確定", "确定", "Confirm")

# Payment method -> (include tokens, exclude tokens)
PAYMENT_METHOD_TOKENS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "Visa": (("visa",), ()),
    "MasterCard": (("mastercard", "master"), ()),
    "PayMe": (("payme",), ()),
    "AlipayHK": (("alipayhk", "alipay_hk", "alipay-hk", "支付寶香港"), ()),
    "支付寶 (Alipay)": (("alipay", "支付寶", "支付宝"), ("alipayhk", "alipay_hk", "alipay-hk", "支付寶香港")),
    "微信支付 (WeChat Pay)": (("wechat", "weixin", "微信"), ()),
    "八達通 (Octopus)": (("octopus", "八達通"), ()),
    "銀聯 (UnionPay)": (("unionpay", "銀聯", "银联", "cup"), ()),
    "BoC Pay": (("bocpay", "boc_pay", "boc-pay", "boc", "中銀"), ()),
    "MPay": (("mpay", "澳門錢包"), ()),
    "AE (American Express)": (("amex", "americanexpress", "ae"), ()),
    "轉數快 (FPS)": (("fps", "轉數快"), ()),
}


def compact_text(text: str) -> str:
    """Remove all whitespace and lowercase for resilient Chinese/English button matching."""
    return re.sub(r"\s+", "", text or "").lower()


def _is_sold_out(text: str) -> bool:
    comp = compact_text(text)
    return any(marker in comp for marker in SOLD_OUT_MARKERS)


def _match_price_token(row_text: str, token: str) -> bool:
    """Match a price number (comma/currency insensitive) or zone label cleanly."""
    clean_tok = token.strip()
    if not clean_tok:
        return False

    digits_only = re.sub(r"^(hk\$|mop\$|\$|hkd|mop)", "", clean_tok, flags=re.I)
    digits_only = digits_only.replace(",", "").replace(" ", "")
    if digits_only.isdigit():
        no_comma = row_text.replace(",", "")
        return bool(re.search(rf"(?<!\d){re.escape(digits_only)}(?!\d)", no_comma))

    if re.fullmatch(r"[A-Za-z0-9]+", clean_tok):
        return bool(
            re.search(rf"(?<![A-Za-z0-9]){re.escape(clean_tok)}(?![A-Za-z0-9])", row_text, re.I)
        )

    return compact_text(clean_tok) in compact_text(row_text)


def _match_date_text(card_text: str, date_kw: str) -> bool:
    """Match either literal keyword or parsed month+day (e.g. 2026-12-27 -> 十二月 + 27)."""
    if not date_kw:
        return True
    comp_card = compact_text(card_text)
    comp_kw = compact_text(date_kw)
    if comp_kw in comp_card:
        return True

    # Try YYYY-MM-DD, MM/DD, MM-DD, M月D日
    m = re.search(r"(?:20\d{2}[-/年.])?(\d{1,2})[-/月.](\d{1,2})日?", date_kw)
    if m:
        month_num = int(m.group(1))
        day_num = int(m.group(2))
        month_aliases = CHINESE_MONTHS.get(month_num, ())
        has_month = any(alias in comp_card for alias in month_aliases)
        has_day = bool(re.search(rf"(?<!\d)0?{day_num}(?!\d)", card_text))
        if has_month and has_day:
            return True
    return False


def _highlight(loc: Locator) -> None:
    try:
        loc.scroll_into_view_if_needed(timeout=2000)
        loc.evaluate("el => { el.style.outline = '3px solid #00c853'; }")
    except PlaywrightError:
        pass


class CitylineFlowRunner:
    """Executes the 4-step Cityline purchasing flow with dry-run & safety checks."""

    def __init__(
        self,
        flow: FlowConfig,
        log: Callable[[str], None],
        dry_run: bool = False,
    ) -> None:
        self.flow = flow
        self._log = log
        self.dry_run = dry_run
        self._dry_logged: set[str] = set()

        # Per-flow progress flags
        self._buy_clicked_urls: set[str] = set()
        self._event_clicked_urls: set[str] = set()
        self._continue_clicked_urls: set[str] = set()
        self._ticket_date_done = False
        self._ticket_price_done = False
        self._ticket_qty_done = False
        self._ticket_confirm_done = False

        self.basket_form_filled = False
        self.basket_submitted = False
        self.preview_confirmed = False

    def reset_ticket_progress(self) -> None:
        self._ticket_date_done = False
        self._ticket_price_done = False
        self._ticket_qty_done = False
        self._ticket_confirm_done = False

    def reset_basket_progress(self) -> None:
        self.basket_form_filled = False
        self.basket_submitted = False
        self.preview_confirmed = False

    def _log_dry(self, key: str, message: str) -> None:
        if key not in self._dry_logged:
            self._log(f"[預演] {message}")
            self._dry_logged.add(key)

    def _effective_buy_texts(self) -> list[str]:
        return list(dict.fromkeys([*self.flow.buy_button_texts, *BUILTIN_BUY_TEXTS]))

    def _effective_continue_texts(self) -> list[str]:
        return list(dict.fromkeys([*self.flow.continue_button_texts, *BUILTIN_CONTINUE_TEXTS]))

    def _effective_confirm_texts(self) -> list[str]:
        return list(dict.fromkeys([*self.flow.ticket_confirm_texts, *BUILTIN_CONFIRM_TEXTS]))

    # -------------------------------------------------------- page detection
    def _visible_body_text(self, page: Page) -> str:
        try:
            return page.evaluate("() => (document.body && document.body.innerText) || ''")
        except PlaywrightError:
            return ""

    def is_basket_page(self, page: Page) -> bool:
        """Detect Cityline 01 購物籃 / Shopping Basket editable form page (TC/SC/EN)."""
        body = self._visible_body_text(page)
        comp = compact_text(body)
        personal_markers = (
            "個人資料",
            "个人资料",
            "聯絡電話",
            "联络电话",
            "联系电话",
            "取票方法",
            "personalinformation",
            "personaldetails",
            "contactphone",
            "contactnumber",
            "deliverymethod",
            "collectionmethod",
        )
        basket_markers = (
            "購物籃",
            "购物篮",
            "购物车",
            "付款方法",
            "付款方式",
            "取票方法",
            "shoppingbasket",
            "shoppingcart",
            "paymentmethod",
            "paymentdetails",
            "deliverymethod",
        )
        if not any(m in comp for m in personal_markers):
            return False
        if not any(m in comp for m in basket_markers):
            return False
        # Confirm at least one visible form control exists (distinguishes 01 from 02 preview).
        try:
            has_form = page.evaluate(
                """() => {
                const els = document.querySelectorAll('input:not([type="hidden"]), select, textarea');
                for (const el of els) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) return true;
                }
                return false;
            }"""
            )
            return bool(has_form)
        except PlaywrightError:
            return False

    def is_preview_page(self, page: Page) -> bool:
        """Detect Cityline 02 交易預覽 / Transaction Preview read-only page (TC/SC/EN)."""
        if self.is_basket_page(page):
            return False
        body = self._visible_body_text(page)
        comp = compact_text(body)
        receipt_markers = (
            "收據編號",
            "收据编号",
            "交易完成",
            "付款成功",
            "transactioncompleted",
            "paymentsuccessful",
            "receiptno",
            "orderconfirmed",
        )
        if any(m in comp for m in receipt_markers):
            return False
        preview_markers = ("交易預覽", "交易预览", "transactionpreview", "orderpreview", "ordersummary")
        context_markers = ("購物籃", "购物篮", "收據", "收据", "合計", "合计", "basket", "receipt", "total")
        return any(m in comp for m in preview_markers) and any(m in comp for m in context_markers)

    def is_ticket_selection_page(self, page: Page) -> bool:
        """Detect Step 3 ticket selection page (TC/SC/EN)."""
        if self.is_basket_page(page) or self.is_preview_page(page):
            return False
        body = self._visible_body_text(page)
        comp = compact_text(body)
        direct_markers = (
            "門票種類及數目",
            "门票种类及数目",
            "請選擇票價",
            "请选择票价",
            "tickettype&quantity",
            "tickettypeandquantity",
            "ticketquantity",
            "pleaseselectprice",
            "selectprice",
        )
        if any(m in comp for m in direct_markers):
            return True
        price_markers = ("票價", "票价", "price")
        qty_markers = ("正價票", "正价票", "剩餘時間", "剩余时间", "standard", "timeremaining", "remainingtime")
        if any(m in comp for m in price_markers) and any(m in comp for m in qty_markers):
            return True
        return False

    def classify_page(self, page: Page) -> str:
        """Return one of: basket, preview, ticket_selection, overview, event_select, landing, other."""
        if self.is_basket_page(page):
            return "basket"
        if self.is_preview_page(page):
            return "preview"
        if self.is_ticket_selection_page(page):
            return "ticket_selection"
        if self._find_button_by_texts(page, self._effective_continue_texts()) is not None:
            return "overview"

        buy_count = self._count_buttons_by_texts(page, self._effective_buy_texts())
        if self.flow.select_event_enabled and self.flow.event_keyword.strip():
            # Multi-show listing (multiple buy buttons) or intermediate show-picker (0 buy buttons)
            if buy_count != 1 and self._find_event_button(page) is not None:
                return "event_select"

        if buy_count >= 1:
            return "landing"
        return "other"

    # ------------------------------------------------------- element helpers
    def _find_button_by_texts(
        self,
        page: Page,
        texts: list[str],
        exclude_extra: tuple[str, ...] = (),
    ) -> Optional[Locator]:
        wanted = [compact_text(t) for t in texts if t.strip()]
        if not wanted:
            return None
        excluded = [compact_text(e) for e in (*EXCLUDE_BUTTON_MARKERS, *exclude_extra)]

        selector_groups = [
            "button, a, input[type='button'], input[type='submit'], [role='button']",
            "div[class*='btn' i], span[class*='btn' i]",
        ]
        for group in selector_groups:
            try:
                loc = page.locator(group)
                count = min(loc.count(), 80)
            except PlaywrightError:
                continue

            for idx in range(count):
                cand = loc.nth(idx)
                try:
                    if not cand.is_visible() or not cand.is_enabled():
                        continue
                    box = cand.bounding_box()
                    if not box or box["width"] <= 0 or box["height"] <= 0 or box["height"] > 220:
                        continue
                    raw = (cand.inner_text() or "").strip()
                    if not raw:
                        raw = (cand.get_attribute("value") or "").strip()
                    comp = compact_text(raw)
                    if not comp or len(comp) > 40:
                        continue
                    if any(ex in comp for ex in excluded):
                        continue
                    if any(w in comp for w in wanted):
                        return cand
                except PlaywrightError:
                    continue
        return None

    def _count_buttons_by_texts(self, page: Page, texts: list[str]) -> int:
        """Count visible clickable buttons matching any of texts (capped at 2)."""
        wanted = [compact_text(t) for t in texts if t.strip()]
        if not wanted:
            return 0
        excluded = [compact_text(e) for e in EXCLUDE_BUTTON_MARKERS]
        found = 0
        for group in (
            "button, a, input[type='button'], input[type='submit'], [role='button']",
            "div[class*='btn' i], span[class*='btn' i]",
        ):
            try:
                loc = page.locator(group)
                count = min(loc.count(), 80)
            except PlaywrightError:
                continue
            for idx in range(count):
                cand = loc.nth(idx)
                try:
                    if not cand.is_visible() or not cand.is_enabled():
                        continue
                    box = cand.bounding_box()
                    if not box or box["width"] <= 0 or box["height"] <= 0 or box["height"] > 220:
                        continue
                    raw = (cand.inner_text() or "").strip() or (cand.get_attribute("value") or "").strip()
                    comp = compact_text(raw)
                    if not comp or len(comp) > 40:
                        continue
                    if any(ex in comp for ex in excluded):
                        continue
                    if any(w in comp for w in wanted):
                        found += 1
                        if found >= 2:
                            return found
                except PlaywrightError:
                    continue
            if found > 0:
                return found
        return found

    def _find_event_button(self, page: Page) -> Optional[Locator]:
        """Find a clickable button/link for the target show/event by keyword.

        Priority 1: a button/link whose own text contains event_keyword.
        Priority 2: a button/link inside a compact show card whose text contains event_keyword.
        """
        kw = compact_text(self.flow.event_keyword)
        if not kw:
            return None
        excluded = [compact_text(e) for e in EXCLUDE_BUTTON_MARKERS]

        # Priority 1: direct button/link containing the keyword
        for group in (
            "button, a, input[type='button'], input[type='submit'], [role='button']",
            "div[class*='btn' i], span[class*='btn' i]",
        ):
            try:
                loc = page.locator(group)
                count = min(loc.count(), 100)
            except PlaywrightError:
                continue
            for idx in range(count):
                cand = loc.nth(idx)
                try:
                    if not cand.is_visible() or not cand.is_enabled():
                        continue
                    box = cand.bounding_box()
                    if not box or box["width"] <= 0 or box["height"] <= 0 or box["height"] > 260:
                        continue
                    raw = (cand.inner_text() or "").strip() or (cand.get_attribute("value") or "").strip()
                    comp = compact_text(raw)
                    if not comp or len(comp) > 120:
                        continue
                    if any(ex in comp for ex in excluded):
                        continue
                    if kw in comp:
                        return cand
                except PlaywrightError:
                    continue

        # Priority 2: a button/link inside a show card containing the keyword
        clickable_sel = "button, a, input[type='button'], input[type='submit'], [role='button']"
        try:
            match_idx = page.evaluate(
                """([kw, excluded, clickableSel]) => {
                const norm = s => (s || '').replace(/\\s+/g, '').toLowerCase();
                const allClickables = Array.from(document.querySelectorAll(clickableSel));
                const isVis = el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0 && r.height <= 240 && !el.disabled;
                };
                const cards = Array.from(document.querySelectorAll('article, li, tr, section, div'));
                let bestCard = null;
                let bestLen = Infinity;
                for (const card of cards) {
                    const text = norm(card.innerText);
                    if (!text || text.length > 260 || !text.includes(kw)) continue;
                    const btns = Array.from(card.querySelectorAll(clickableSel)).filter(isVis);
                    if (btns.length === 0) continue;
                    if (text.length < bestLen) {
                        bestLen = text.length;
                        bestCard = { card, btns };
                    }
                }
                if (!bestCard) return -1;
                // Prefer a buy/select button inside the matched card, otherwise the first button
                const prefer = ['前往購票', '前往购票', '立即購票', '立即购票', '購票', '购票', '選擇', '选择', '進入', '进入', 'gotopurchase', 'purchase', 'buy', 'book', 'select'];
                for (const b of bestCard.btns) {
                    const t = norm(b.innerText || b.value || '');
                    if (excluded.some(ex => t.includes(ex))) continue;
                    if (prefer.some(p => t.includes(p))) return allClickables.indexOf(b);
                }
                for (const b of bestCard.btns) {
                    const t = norm(b.innerText || b.value || '');
                    if (!excluded.some(ex => t.includes(ex))) return allClickables.indexOf(b);
                }
                return -1;
            }""",
                [kw, excluded, clickable_sel],
            )
        except PlaywrightError:
            match_idx = -1

        if isinstance(match_idx, int) and match_idx >= 0:
            try:
                return page.locator(clickable_sel).nth(match_idx)
            except PlaywrightError:
                return None
        return None

    def _find_date_time_card(self, page: Page) -> Optional[Locator]:
        date_kw = self.flow.date_keyword.strip()
        time_kw = self.flow.time_keyword.strip()
        if not date_kw and not time_kw:
            return None

        # Search clickable cards/buttons/items, excluding the bottom Confirm button.
        selectors = [
            ".performance-item",
            "[class*='date' i]",
            "[class*='perf' i]",
            "[class*='session' i]",
            "button",
            "a",
            "li",
        ]
        for sel in selectors:
            try:
                loc = page.locator(sel)
                count = min(loc.count(), 50)
            except PlaywrightError:
                continue
            for idx in range(count):
                cand = loc.nth(idx)
                try:
                    if not cand.is_visible():
                        continue
                    raw = (cand.inner_text() or "").strip()
                    comp = compact_text(raw)
                    if not comp or len(comp) > 160:
                        continue
                    if "確定" in comp or "确定" in comp or "confirm" in comp or _is_sold_out(raw):
                        continue
                    if date_kw and not _match_date_text(raw, date_kw):
                        continue
                    if time_kw and compact_text(time_kw) not in comp:
                        continue
                    return cand
                except PlaywrightError:
                    continue
        return None

    def _select_price_tier(self, page: Page) -> Optional[str]:
        """Select the highest-priority available (non-sold-out) price tier.

        Returns matched description if selected/highlighted, or None if not found.
        """
        raw_kw = self.flow.price_keywords.strip()
        tokens = [
            t.strip()
            for t in re.split(r"[/,，;、|]+", raw_kw)
            if t.strip()
        ]
        # Empty means pick first available tier.
        search_tokens: list[Optional[str]] = list(tokens) if tokens else [None]

        # Inspect radio inputs first (matches Cityline's Screenshot 3 layout).
        try:
            radios = page.locator("input[type='radio'], [role='radio']")
            radio_count = min(radios.count(), 30)
        except PlaywrightError:
            radio_count = 0

        for tok in search_tokens:
            for idx in range(radio_count):
                radio = radios.nth(idx)
                try:
                    info = radio.evaluate(
                        """el => {
                        const disabled = Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true');
                        let row = el.closest('label, tr, li, .price-row, [class*="price" i], [class*="tier" i], [class*="zone" i]') || el.parentElement;
                        let hops = 0;
                        while (row && row.parentElement && (row.innerText || '').trim().length < 4 && hops < 3) {
                            row = row.parentElement;
                            hops++;
                        }
                        const rect = (row || el).getBoundingClientRect();
                        const visible = rect.width > 0 && rect.height > 0;
                        const text = row ? (row.innerText || '').trim() : '';
                        const checked = Boolean(el.checked || el.getAttribute('aria-checked') === 'true');
                        return { disabled, visible, text, checked };
                    }"""
                    )
                except PlaywrightError:
                    continue

                if not info["visible"] or info["disabled"]:
                    continue
                row_text = info["text"] or ""
                # Ignore non-price radios (e.g., refund radios) if they don't look like prices when tok is None
                if "退款" in row_text or "refund" in row_text.lower():
                    continue
                if _is_sold_out(row_text):
                    continue
                if tok is not None and not _match_price_token(row_text, tok):
                    continue

                # Found matching available price radio!
                if self.dry_run:
                    try:
                        target = radio.locator("xpath=ancestor::*[self::label or self::tr or self::li or self::div][1]")
                        _highlight(target if target.count() else radio)
                    except PlaywrightError:
                        _highlight(radio)
                    self._log_dry(
                        "step3_price",
                        f"3) 選票價：{row_text.replace(chr(10), ' ')[:40]}",
                    )
                    return row_text

                if not info["checked"]:
                    try:
                        if radio.is_visible():
                            radio.scroll_into_view_if_needed(timeout=2000)
                            radio.click(timeout=2000)
                        else:
                            # CSS-styled hidden radio -> click its label/row
                            radio.evaluate(
                                """el => {
                                const target = el.closest('label') || el.parentElement || el;
                                target.click();
                            }"""
                            )
                    except PlaywrightError:
                        try:
                            radio.click(force=True, timeout=2000)
                        except PlaywrightError:
                            continue
                return row_text.replace("\n", " ")[:40]

        # Fallback: clickable price pills/buttons (if page uses buttons instead of radios)
        for tok in search_tokens:
            try:
                pills = page.locator("button, .price-zone, [class*='price' i]")
                count = min(pills.count(), 40)
            except PlaywrightError:
                continue
            for idx in range(count):
                cand = pills.nth(idx)
                try:
                    if not cand.is_visible() or not cand.is_enabled():
                        continue
                    raw = (cand.inner_text() or "").strip()
                    if not raw or len(raw) > 60 or _is_sold_out(raw):
                        continue
                    if "確定" in raw or "繼續" in raw or "返回" in raw:
                        continue
                    if tok is None:
                        if not re.search(r"\d{3,}", raw.replace(",", "")):
                            continue
                    elif not _match_price_token(raw, tok):
                        continue

                    if self.dry_run:
                        _highlight(cand)
                        self._log_dry("step3_price", f"3) 選票價：{raw}")
                        return raw
                    cand.scroll_into_view_if_needed(timeout=2000)
                    cand.click(timeout=2000)
                    return raw
                except PlaywrightError:
                    continue

        return None

    def _select_ticket_quantity(self, page: Page) -> bool:
        qty = self.flow.ticket_quantity.strip()
        if not qty:
            return False

        # 1) Try native <select> elements
        try:
            selects = page.locator("select")
            count = min(selects.count(), 15)
        except PlaywrightError:
            count = 0

        for idx in range(count):
            sel = selects.nth(idx)
            try:
                if not sel.is_visible() or not sel.is_enabled():
                    continue
                options = sel.evaluate(
                    "el => Array.from(el.options).map(o => [o.value, o.text.trim()])"
                )
            except PlaywrightError:
                continue

            # Skip country code selects (e.g. 852) or language selects
            opt_vals = [str(v).strip() for v, _ in options]
            opt_texts = [str(t).strip() for _, t in options]
            if "852" in opt_vals or "852" in opt_texts:
                continue

            match_idx: Optional[int] = None
            qty_variants = (
                qty,
                f"{qty}張",
                f"{qty} 張",
                f"{qty}张",
                f"{qty} 张",
                f"{qty} ticket",
                f"{qty} tickets",
            )
            for o_idx, (val, text) in enumerate(options):
                if str(val).strip() == qty or str(text).strip().lower() in qty_variants:
                    match_idx = o_idx
                    break
            if match_idx is None:
                continue

            if self.dry_run:
                _highlight(sel)
                self._log_dry("step3_qty", f"3) 選門票數目：{qty}")
                return True

            try:
                sel.scroll_into_view_if_needed(timeout=2000)
                sel.select_option(index=match_idx, timeout=2000)
                return True
            except PlaywrightError:
                continue

        # 2) Fallback: custom dropdown (combobox / listbox showing "0")
        custom_triggers = page.locator(
            "[role='combobox'], [aria-haspopup='listbox'], .dropdown-toggle, .ant-select, .el-select"
        )
        try:
            t_count = min(custom_triggers.count(), 10)
        except PlaywrightError:
            t_count = 0

        for idx in range(t_count):
            trig = custom_triggers.nth(idx)
            try:
                if not trig.is_visible():
                    continue
                cur = (trig.inner_text() or "").strip()
                if cur == qty:
                    return True
                if self.dry_run:
                    _highlight(trig)
                    self._log_dry("step3_qty", f"3) 選門票數目（自訂下拉）：{qty}")
                    return True
                trig.scroll_into_view_if_needed(timeout=2000)
                trig.click(timeout=2000)
                page.wait_for_timeout(250)
                opts = page.locator("[role='option'], .dropdown-menu li, .dropdown-item, li")
                for o_idx in range(min(opts.count(), 30)):
                    opt = opts.nth(o_idx)
                    if not opt.is_visible():
                        continue
                    ot = (opt.inner_text() or "").strip()
                    if ot in (qty, f"{qty}張", f"{qty} 張"):
                        opt.click(timeout=2000)
                        return True
            except PlaywrightError:
                continue

        return False

    # -------------------------------------------------------- basket helpers
    def _fill_input_by_hints(
        self,
        page: Page,
        value: str,
        *,
        placeholders: tuple[str, ...] = (),
        names: tuple[str, ...] = (),
        labels: tuple[str, ...] = (),
        only_if_empty: bool = True,
        log_label: str = "",
    ) -> bool:
        if not value:
            return False

        # 1) Direct CSS matching via placeholder / name / id
        selectors: list[str] = []
        for ph in placeholders:
            selectors.append(f"input[placeholder*='{ph}' i]")
            selectors.append(f"textarea[placeholder*='{ph}' i]")
        for nm in names:
            selectors.append(f"input[name*='{nm}' i]")
            selectors.append(f"input[id*='{nm}' i]")

        for sel in selectors:
            try:
                loc = page.locator(sel)
                for i in range(min(loc.count(), 5)):
                    cand = loc.nth(i)
                    if not cand.is_visible() or not cand.is_enabled():
                        continue
                    cur = (cand.input_value(timeout=1000) or "").strip()
                    if only_if_empty and cur:
                        return False
                    if self.dry_run:
                        _highlight(cand)
                        self._log_dry(f"basket_{log_label}", f"4) 填寫「{log_label}」")
                        return True
                    cand.scroll_into_view_if_needed(timeout=2000)
                    cand.fill(value, timeout=2000)
                    self._log(f"[購物籃] 已填寫「{log_label}」")
                    return True
            except PlaywrightError:
                continue

        # 2) Label-proximity matching (handles Cityline's blank-placeholder 地區* / 室/樓/大廈*)
        if labels:
            try:
                idx = page.evaluate(
                    """(wantedLabels) => {
                    const norm = s => (s || '').replace(/[\\s*:：]/g, '').toLowerCase();
                    const targets = wantedLabels.map(norm);
                    const allInputs = Array.from(document.querySelectorAll('input:not([type="hidden"]):not([type="radio"]):not([type="checkbox"]), textarea'));
                    const isVis = el => {
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0 && !el.disabled && !el.readOnly;
                    };

                    // Pass A: <label for="...">
                    for (const lbl of document.querySelectorAll('label')) {
                        const t = norm(lbl.innerText);
                        if (!t || !targets.some(w => t === w || t.startsWith(w))) continue;
                        const forId = lbl.getAttribute('for');
                        let inp = forId ? document.getElementById(forId) : lbl.querySelector('input, textarea');
                        if (!inp && lbl.parentElement) {
                            inp = lbl.parentElement.querySelector('input:not([type="hidden"]):not([type="radio"]):not([type="checkbox"]), textarea');
                        }
                        if (inp && isVis(inp)) {
                            const pos = allInputs.indexOf(inp);
                            if (pos >= 0) return pos;
                        }
                    }

                    // Pass B: label-like text container immediately preceding an input
                    const textEls = document.querySelectorAll('div, span, p, th, td, h4, h5, label');
                    for (const el of textEls) {
                        if (el.children.length > 2) continue;
                        const t = norm(el.innerText);
                        if (!t || t.length > 20) continue;
                        if (!targets.some(w => t === w || t.startsWith(w))) continue;
                        const container = el.parentElement;
                        if (!container) continue;
                        const inp = container.querySelector('input:not([type="hidden"]):not([type="radio"]):not([type="checkbox"]), textarea');
                        if (inp && isVis(inp)) {
                            const pos = allInputs.indexOf(inp);
                            if (pos >= 0) return pos;
                        }
                    }
                    return -1;
                }""",
                    list(labels),
                )
            except PlaywrightError:
                idx = -1

            if isinstance(idx, int) and idx >= 0:
                try:
                    cand = page.locator(
                        'input:not([type="hidden"]):not([type="radio"]):not([type="checkbox"]), textarea'
                    ).nth(idx)
                    cur = (cand.input_value(timeout=1000) or "").strip()
                    if only_if_empty and cur:
                        return False
                    if self.dry_run:
                        _highlight(cand)
                        self._log_dry(f"basket_{log_label}", f"4) 填寫「{log_label}」")
                        return True
                    cand.scroll_into_view_if_needed(timeout=2000)
                    cand.fill(value, timeout=2000)
                    self._log(f"[購物籃] 已填寫「{log_label}」")
                    return True
                except PlaywrightError:
                    return False

        return False

    def _select_dropdown_by_keyword(
        self, page: Page, keyword: str, *, log_label: str, use_delivery_synonyms: bool = False
    ) -> bool:
        if not keyword:
            return False
        comp_kw = compact_text(keyword)
        candidates = [comp_kw]
        if use_delivery_synonyms:
            for group in DELIVERY_SYNONYMS:
                if any(tok in comp_kw or comp_kw in tok for tok in group):
                    candidates.extend(group)
        try:
            selects = page.locator("select")
            count = min(selects.count(), 15)
        except PlaywrightError:
            count = 0

        for idx in range(count):
            sel = selects.nth(idx)
            try:
                if not sel.is_visible() or not sel.is_enabled():
                    continue
                options = sel.evaluate(
                    "el => Array.from(el.options).map(o => [o.value, o.text.trim(), o.selected])"
                )
            except PlaywrightError:
                continue

            for o_idx, (val, text, is_sel) in enumerate(options):
                t_comp = compact_text(str(text))
                v_comp = compact_text(str(val))
                if any(c in t_comp or c == v_comp for c in candidates):
                    if is_sel:
                        return False
                    if self.dry_run:
                        _highlight(sel)
                        self._log_dry(f"basket_{log_label}", f"4) 揀選「{log_label}」：{text}")
                        return True
                    try:
                        sel.scroll_into_view_if_needed(timeout=2000)
                        sel.select_option(index=o_idx, timeout=2000)
                        self._log(f"[購物籃] 已揀選「{log_label}」：{text}")
                        return True
                    except PlaywrightError:
                        return False
        return False

    def _select_refund_option(self, page: Page, choice: str) -> bool:
        if not choice or choice == "唔自動揀":
            return False
        want_non_refundable = "不可" in choice or "non" in choice.lower()
        search_phrases = (
            ("不可退款", "non-refundable", "nonrefundable")
            if want_non_refundable
            else ("可退款", "refundable")
        )
        for phrase in search_phrases:
            try:
                matched = page.locator(f"text={phrase}")
                count = min(matched.count(), 10)
            except PlaywrightError:
                continue

            for idx in range(count):
                el = matched.nth(idx)
                try:
                    if not el.is_visible():
                        continue
                    raw = (el.inner_text() or "").strip()
                    comp = compact_text(raw)
                    if not want_non_refundable and (
                        "不可退款" in comp or "non-refundable" in comp or "nonrefundable" in comp
                    ):
                        continue
                    if len(raw) > 50:
                        continue
                    if self.dry_run:
                        _highlight(el)
                        self._log_dry("basket_refund", f"4) 揀選退款選項：{choice}")
                        return True
                    el.scroll_into_view_if_needed(timeout=2000)
                    el.click(timeout=2000)
                    self._log(f"[購物籃] 已揀選：{choice}")
                    return True
                except PlaywrightError:
                    continue
        return False

    def _select_payment_method(self, page: Page, method: str) -> bool:
        if not method or method == "唔自動揀":
            return False

        includes, excludes = PAYMENT_METHOD_TOKENS.get(
            method, ((compact_text(method),), ())
        )
        try:
            match_index = page.evaluate(
                """([includes, excludes]) => {
                const norm = s => (s || '').replace(/\\s+/g, '').toLowerCase();
                const selector = 'button, label, li, a, input[type="radio"], [role="radio"], [role="button"], div[class*="pay" i], img';
                const nodes = Array.from(document.querySelectorAll(selector));
                for (let i = 0; i < nodes.length; i++) {
                    const el = nodes[i];
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0 || r.width > 420 || r.height > 180) continue;
                    const parts = [
                        el.innerText || '',
                        el.getAttribute('alt') || '',
                        el.getAttribute('title') || '',
                        el.getAttribute('aria-label') || '',
                        el.getAttribute('value') || '',
                        el.getAttribute('src') || '',
                        el.getAttribute('id') || '',
                        el.getAttribute('name') || '',
                        el.getAttribute('data-paytype') || '',
                        el.getAttribute('data-method') || '',
                    ];
                    if (el.tagName !== 'IMG') {
                        const img = el.querySelector('img');
                        if (img) {
                            parts.push(img.getAttribute('alt') || '', img.getAttribute('title') || '', img.getAttribute('src') || '');
                        }
                    }
                    const blob = norm(parts.join(' '));
                    if (!blob || blob.length > 300) continue;
                    if (excludes.some(ex => blob.includes(ex))) continue;
                    if (includes.some(inc => blob.includes(inc))) {
                        return i;
                    }
                }
                return -1;
            }""",
                [list(includes), list(excludes)],
            )
        except PlaywrightError:
            match_index = -1

        if not isinstance(match_index, int) or match_index < 0:
            return False

        selector = (
            'button, label, li, a, input[type="radio"], [role="radio"], '
            '[role="button"], div[class*="pay" i], img'
        )
        try:
            target = page.locator(selector).nth(match_index)
            if self.dry_run:
                _highlight(target)
                self._log_dry("basket_payment", f"4) 揀選付款方式：{method}")
                return True
            target.scroll_into_view_if_needed(timeout=2000)
            target.click(timeout=2000)
            self._log(f"[購物籃] 已揀選付款方式：{method}")
            return True
        except PlaywrightError:
            return False

    def _tick_required_terms_checkboxes(self, page: Page) -> None:
        """Tick visible unchecked Terms/Agreement checkboxes while skipping marketing opt-ins."""
        try:
            boxes = page.locator("input[type='checkbox']")
            count = min(boxes.count(), 15)
        except PlaywrightError:
            return

        for idx in range(count):
            box = boxes.nth(idx)
            try:
                info = box.evaluate(
                    """el => {
                    const row = el.closest('label, div, p, li') || el.parentElement;
                    const rect = (row || el).getBoundingClientRect();
                    return {
                        visible: rect.width > 0 && rect.height > 0,
                        disabled: Boolean(el.disabled),
                        checked: Boolean(el.checked),
                        text: row ? (row.innerText || '').trim() : '',
                    };
                }"""
                )
            except PlaywrightError:
                continue

            if not info["visible"] or info["disabled"] or info["checked"]:
                continue
            comp = compact_text(info["text"])
            if any(m in comp for m in MARKETING_CHECKBOX_MARKERS):
                continue
            if not any(t in comp for t in TERMS_CHECKBOX_MARKERS):
                continue

            if self.dry_run:
                _highlight(box)
                self._log_dry("basket_terms", "4) 勾選同意條款")
                continue

            try:
                if box.is_visible():
                    box.check(timeout=2000)
                else:
                    box.evaluate("el => (el.closest('label') || el).click()")
                self._log("[購物籃] 已勾選條款同意框")
            except PlaywrightError:
                pass

    # --------------------------------------------------------- step execution
    def step_once(self, page: Page) -> bool:
        """Run one safe action for the current Cityline flow page."""
        page_kind = self.classify_page(page)
        try:
            current_url = page.url or ""
        except PlaywrightError:
            current_url = ""

        # Step 1: Landing page -> "前往購票" / "Go to Purchase"
        if page_kind == "landing":
            self.reset_ticket_progress()
            self.reset_basket_progress()
            if not self.flow.click_buy_button or current_url in self._buy_clicked_urls:
                return False
            btn = self._find_button_by_texts(page, self._effective_buy_texts())
            if btn is None:
                return False
            if self.dry_run:
                _highlight(btn)
                self._log_dry("step1_buy", "1) 按「前往購票」")
                return False
            try:
                btn.scroll_into_view_if_needed(timeout=2000)
                btn.click(timeout=3000)
                self._buy_clicked_urls.add(current_url)
                self._log("[步驟 1] 已按「前往購票」")
                page.wait_for_timeout(600)
                return True
            except PlaywrightError as exc:
                self._log(f"[步驟 1 重試] 未能點擊「前往購票」：{exc}")
                return False

        # Step 1.5: Optional intermediate show/event selection page (between 1 and 2)
        if page_kind == "event_select":
            self.reset_ticket_progress()
            self.reset_basket_progress()
            if (
                not self.flow.select_event_enabled
                or not self.flow.event_keyword.strip()
                or current_url in self._event_clicked_urls
            ):
                return False
            btn = self._find_event_button(page)
            if btn is None:
                return False
            if self.dry_run:
                _highlight(btn)
                self._log_dry(
                    "step1_5_event",
                    f"1.5) 選演出節目：{self.flow.event_keyword}",
                )
                return False
            try:
                btn.scroll_into_view_if_needed(timeout=2000)
                btn.click(timeout=3000)
                self._event_clicked_urls.add(current_url)
                self._log(f"[步驟 1.5] 已按演出節目按鈕：{self.flow.event_keyword}")
                page.wait_for_timeout(600)
                return True
            except PlaywrightError as exc:
                self._log(f"[步驟 1.5 重試] 未能點擊演出節目按鈕：{exc}")
                return False

        # Step 2: Overview page -> "繼續" / "Continue"
        if page_kind == "overview":
            self.reset_ticket_progress()
            self.reset_basket_progress()
            if not self.flow.click_continue_button or current_url in self._continue_clicked_urls:
                return False
            btn = self._find_button_by_texts(page, self._effective_continue_texts())
            if btn is None:
                return False
            if self.dry_run:
                _highlight(btn)
                self._log_dry("step2_continue", "2) 按「繼續」")
                return False
            try:
                btn.scroll_into_view_if_needed(timeout=2000)
                btn.click(timeout=3000)
                self._continue_clicked_urls.add(current_url)
                self._log("[步驟 2] 已按「繼續」")
                page.wait_for_timeout(600)
                return True
            except PlaywrightError as exc:
                self._log(f"[步驟 2 重試] 未能點擊「繼續」：{exc}")
                return False

        # Step 3: Ticket Selection -> Date/Time -> Price -> Quantity -> "確定"
        if page_kind == "ticket_selection":
            self.reset_basket_progress()

            # 3a) Date / Time
            if self.flow.select_date_enabled and not self._ticket_date_done:
                if not self.flow.date_keyword and not self.flow.time_keyword:
                    self._ticket_date_done = True
                else:
                    card = self._find_date_time_card(page)
                    if card is not None:
                        if self.dry_run:
                            _highlight(card)
                            self._log_dry(
                                "step3_date",
                                f"3) 選日期／時間：{self.flow.date_keyword} {self.flow.time_keyword}".strip(),
                            )
                        else:
                            try:
                                card.scroll_into_view_if_needed(timeout=2000)
                                card.click(timeout=2000)
                                self._ticket_date_done = True
                                self._log(
                                    f"[步驟 3] 已選日期／時間：{self.flow.date_keyword} {self.flow.time_keyword}".strip()
                                )
                                page.wait_for_timeout(400)
                                return True
                            except PlaywrightError:
                                return False
            else:
                self._ticket_date_done = True

            # 3b) Price / Zone
            if self.flow.select_price_enabled and not self._ticket_price_done:
                picked = self._select_price_tier(page)
                if picked is not None:
                    if not self.dry_run:
                        self._ticket_price_done = True
                        self._log(f"[步驟 3] 已選票價：{picked}")
                        page.wait_for_timeout(350)
                        return True
            else:
                self._ticket_price_done = True

            # 3c) Ticket Quantity
            if self.flow.select_quantity_enabled and not self._ticket_qty_done:
                ok = self._select_ticket_quantity(page)
                if ok:
                    if not self.dry_run:
                        self._ticket_qty_done = True
                        self._log(f"[步驟 3] 已選門票數目：{self.flow.ticket_quantity}")
                        page.wait_for_timeout(350)
                        return True
            else:
                self._ticket_qty_done = True

            # 3d) Confirm button ("確定") — only after date/price/qty are done (or in dry_run)
            ready_to_confirm = self.dry_run or (
                self._ticket_date_done and self._ticket_price_done and self._ticket_qty_done
            )
            if self.flow.click_ticket_confirm and ready_to_confirm and not self._ticket_confirm_done:
                btn = self._find_button_by_texts(page, self._effective_confirm_texts())
                if btn is not None:
                    if self.dry_run:
                        _highlight(btn)
                        self._log_dry("step3_confirm", "3) 按「確定」")
                        return False
                    try:
                        btn.scroll_into_view_if_needed(timeout=2000)
                        btn.click(timeout=3000)
                        self._ticket_confirm_done = True
                        self._log("[步驟 3] 已按「確定」，前往購物籃...")
                        page.wait_for_timeout(700)
                        return True
                    except PlaywrightError as exc:
                        self._log(f"[步驟 3 重試] 未能點擊「確定」：{exc}")
                        return False
            return False

        # Step 4: Shopping Basket (01 購物籃)
        if page_kind == "basket":
            b = self.flow.basket
            if not b.enabled or self.basket_submitted:
                return False

            if not self.basket_form_filled:
                if b.contact_name:
                    self._fill_input_by_hints(
                        page,
                        b.contact_name,
                        placeholders=("姓名", "Name", "Full Name"),
                        names=("name", "fullname"),
                        labels=("姓名", "Name", "Full Name", "Contact Name"),
                        only_if_empty=True,
                        log_label="姓名",
                    )
                if b.phone_country_code:
                    self._select_dropdown_by_keyword(
                        page, b.phone_country_code, log_label="電話區碼"
                    )
                if b.phone_number:
                    self._fill_input_by_hints(
                        page,
                        b.phone_number,
                        placeholders=(
                            "聯絡電話",
                            "联络电话",
                            "联系电话",
                            "電話號碼",
                            "电话号码",
                            "Contact Phone",
                            "Phone Number",
                            "Phone",
                            "Mobile",
                        ),
                        names=("phone", "mobile", "tel"),
                        labels=(
                            "聯絡電話號碼",
                            "联络电话号码",
                            "聯絡電話",
                            "Contact Phone",
                            "Contact Number",
                            "Phone Number",
                            "Telephone",
                            "Mobile",
                        ),
                        only_if_empty=True,
                        log_label="聯絡電話號碼",
                    )
                if b.delivery_method:
                    changed = self._select_dropdown_by_keyword(
                        page,
                        b.delivery_method,
                        log_label="取票方法",
                        use_delivery_synonyms=True,
                    )
                    if changed and not self.dry_run:
                        page.wait_for_timeout(350)

                address_fields = [
                    (
                        b.district,
                        ("地區", "地区", "District"),
                        ("district",),
                        ("地區", "地区", "District"),
                        "地區",
                    ),
                    (
                        b.area,
                        ("輸入區域", "输入区域", "區域", "区域", "Area", "Region"),
                        ("area", "region"),
                        ("區域", "区域", "Area", "Region"),
                        "區域",
                    ),
                    (
                        b.postal_code,
                        ("郵遞區號", "邮递区号", "郵政號碼", "邮政号码", "Postal", "Zip"),
                        ("postal", "zip"),
                        ("郵遞區號", "邮递区号", "郵政號碼", "Postal Code", "Zip Code"),
                        "郵遞區號",
                    ),
                    (
                        b.street,
                        ("輸入街道", "输入街道", "街道", "Street", "Road"),
                        ("street", "road"),
                        ("街道", "Street", "Road"),
                        "街道",
                    ),
                    (
                        b.unit_building,
                        ("室", "大廈", "大厦", "Flat", "Floor", "Building", "Room", "Unit", "Address"),
                        ("building", "flat", "unit", "address1"),
                        (
                            "室/樓/大廈",
                            "室/楼/大厦",
                            "室樓大廈",
                            "Flat/Floor/Building",
                            "Room/Floor/Building",
                            "Unit/Floor/Building",
                            "Building",
                        ),
                        "室 / 樓 / 大廈",
                    ),
                ]
                for val, phs, nms, lbls, label_name in address_fields:
                    if val:
                        self._fill_input_by_hints(
                            page,
                            val,
                            placeholders=phs,
                            names=nms,
                            labels=lbls,
                            only_if_empty=True,
                            log_label=label_name,
                        )

                if b.refund_option:
                    self._select_refund_option(page, b.refund_option)

                if b.payment_method:
                    picked_pay = self._select_payment_method(page, b.payment_method)
                    if picked_pay and not self.dry_run:
                        page.wait_for_timeout(400)

                if not self.dry_run:
                    self.basket_form_filled = True

            # Safety: if credit card fields appeared inline on basket, STOP before clicking 確定!
            if has_visible_card_fields(page):
                if not self.dry_run:
                    self.basket_submitted = True
                    self._log("[步驟 4] 偵測到信用卡輸入欄，自動停手交由付款階段預填並通知你！")
                return False

            if b.auto_submit_basket:
                self._tick_required_terms_checkboxes(page)
                btn = self._find_button_by_texts(
                    page, ["確定", "確認", "下一步", "繼續", "Confirm", "Continue"]
                )
                if btn is not None:
                    if self.dry_run:
                        _highlight(btn)
                        self._log_dry("step4_confirm", "4) 購物籃按「確定」")
                        return False
                    try:
                        btn.scroll_into_view_if_needed(timeout=2000)
                        btn.click(timeout=3000)
                        self.basket_submitted = True
                        self._log("[步驟 4] 已按購物籃「確定」，前往付款／預覽頁...")
                        page.wait_for_timeout(700)
                        return True
                    except PlaywrightError as exc:
                        self._log(f"[步驟 4 重試] 未能點擊購物籃「確定」：{exc}")
                        return False
            elif not self.dry_run:
                self.basket_submitted = True
                self._log("[步驟 4] 已填妥購物籃資料，請人手核對後按「確定」。")

            return False

        # Optional: Step 4b (02 交易預覽) when auto_confirm_preview is enabled and no card fields yet
        if page_kind == "preview":
            if (
                self.flow.basket.enabled
                and self.flow.basket.auto_confirm_preview
                and not self.preview_confirmed
                and not has_visible_card_fields(page)
            ):
                self._tick_required_terms_checkboxes(page)
                btn = self._find_button_by_texts(
                    page, ["確定", "確認付款", "繼續", "Confirm", "Proceed"]
                )
                if btn is not None:
                    if self.dry_run:
                        _highlight(btn)
                        self._log_dry("step4_preview_confirm", "4) 交易預覽按「確定」進入付款頁")
                        return False
                    try:
                        btn.scroll_into_view_if_needed(timeout=2000)
                        btn.click(timeout=3000)
                        self.preview_confirmed = True
                        self._log("[步驟 4] 已按交易預覽「確定」，正在進入付款頁...")
                        page.wait_for_timeout(700)
                        return True
                    except PlaywrightError:
                        return False
            return False

        return False
