"""In-memory card details and checkout-page autofill.

Card details are NEVER written to disk, config files, or logs. They live only in
process memory and are gone when the program closes. The assistant only fills
the fields; the final "pay" click and any bank OTP / 3-D Secure step stay manual.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Locator, Page

CARD_FIELD_SELECTORS: dict[str, list[str]] = {
    "number": [
        "input[autocomplete='cc-number']",
        "input[name*='cardnumber' i]",
        "input[name*='card_number' i]",
        "input[name*='cardno' i]",
        "input[id*='cardnumber' i]",
        "input[id*='card_number' i]",
        "input[id*='cardno' i]",
        "input[placeholder*='卡號']",
        "input[placeholder*='卡号']",
        "input[placeholder*='信用卡號']",
        "input[placeholder*='信用卡号']",
        "input[placeholder*='Card Number' i]",
    ],
    "name": [
        "input[autocomplete='cc-name']",
        "input[name*='cardholder' i]",
        "input[name*='holdername' i]",
        "input[id*='cardholder' i]",
        "input[placeholder*='持卡人']",
        "input[placeholder*='Cardholder' i]",
        "input[placeholder*='Name on Card' i]",
    ],
    "exp": [
        "input[autocomplete='cc-exp']",
        "input[name*='expiry' i]",
        "input[name*='expdate' i]",
        "input[name*='exp_date' i]",
        "input[placeholder*='MM/YY' i]",
        "input[placeholder*='MM / YY' i]",
        "input[placeholder*='到期日']",
        "input[placeholder*='有效期']",
        "input[placeholder*='Expiry' i]",
        "input[placeholder*='Expiration' i]",
    ],
    "exp_month": [
        "[autocomplete='cc-exp-month']",
        "select[name*='month' i]",
        "input[name*='expmonth' i]",
        "input[name*='exp_month' i]",
    ],
    "exp_year": [
        "[autocomplete='cc-exp-year']",
        "select[name*='year' i]",
        "input[name*='expyear' i]",
        "input[name*='exp_year' i]",
    ],
    "cvv": [
        "input[autocomplete='cc-csc']",
        "input[name*='cvv' i]",
        "input[name*='cvc' i]",
        "input[name*='csc' i]",
        "input[name*='securitycode' i]",
        "input[id*='cvv' i]",
        "input[id*='cvc' i]",
        "input[placeholder*='安全碼']",
        "input[placeholder*='安全码']",
        "input[placeholder*='Security Code' i]",
        "input[placeholder*='CVV' i]",
        "input[placeholder*='CVC' i]",
    ],
}

FIELD_LABELS = {
    "number": "卡號",
    "name": "持卡人姓名",
    "exp": "到期日",
    "exp_month": "到期月",
    "exp_year": "到期年",
    "cvv": "CVV",
}


def luhn_valid(number: str) -> bool:
    """Return True if the digit string passes the Luhn checksum."""
    digits = [int(c) for c in number if c.isdigit()]
    if len(digits) < 12:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


@dataclass(repr=False)
class CardInfo:
    """Card details kept only in memory. repr/str never reveal the values."""

    number: str
    exp_month: str  # "01".."12"
    exp_year: str  # 2-digit "28"
    cvv: str
    holder_name: str = ""

    def __repr__(self) -> str:
        return f"CardInfo(尾號 {self.last4})"

    __str__ = __repr__

    @property
    def last4(self) -> str:
        return self.number[-4:] if len(self.number) >= 4 else "????"

    @property
    def exp_mm_yy(self) -> str:
        return f"{self.exp_month}/{self.exp_year}"

    @property
    def exp_year_full(self) -> str:
        return f"20{self.exp_year}"

    @classmethod
    def parse(
        cls, number: str, expiry: str, cvv: str, holder_name: str = ""
    ) -> "CardInfo":
        """Validate raw user input; raise ValueError with a Chinese message."""
        num = "".join(c for c in number if c.isdigit())
        if not 12 <= len(num) <= 19:
            raise ValueError("卡號應為 12 至 19 位數字。")

        exp = expiry.replace(" ", "").replace("-", "/")
        if "/" in exp:
            mm, _, yy = exp.partition("/")
        elif len(exp) == 4 and exp.isdigit():
            mm, yy = exp[:2], exp[2:]
        else:
            raise ValueError("到期日格式應為 MM/YY，例如 08/28。")
        if len(yy) == 4:
            yy = yy[2:]
        if not (mm.isdigit() and yy.isdigit() and len(yy) == 2 and 1 <= int(mm) <= 12):
            raise ValueError("到期日格式應為 MM/YY，例如 08/28。")

        c = cvv.strip()
        if not (c.isdigit() and len(c) in (3, 4)):
            raise ValueError("CVV 應為 3 或 4 位數字。")

        return cls(
            number=num,
            exp_month=f"{int(mm):02d}",
            exp_year=yy,
            cvv=c,
            holder_name=holder_name.strip(),
        )

    def clear(self) -> None:
        """Drop references to the values (best effort; Python strings are immutable)."""
        self.number = ""
        self.exp_month = ""
        self.exp_year = ""
        self.cvv = ""
        self.holder_name = ""


def _first_visible(frame: Frame, selectors: list[str]) -> Optional[Locator]:
    for sel in selectors:
        try:
            loc = frame.locator(sel)
            for i in range(min(loc.count(), 5)):
                cand = loc.nth(i)
                if cand.is_visible() and cand.is_enabled():
                    return cand
        except PlaywrightError:
            continue
    return None


def _is_select(loc: Locator) -> bool:
    try:
        return loc.evaluate("el => el.tagName.toLowerCase()") == "select"
    except PlaywrightError:
        return False


def _current_value(loc: Locator) -> str:
    try:
        return loc.input_value(timeout=1000)
    except PlaywrightError:
        return ""


def _select_matching(loc: Locator, candidates: list[str]) -> bool:
    """Pick the first <option> whose value or text equals one of the candidates."""
    try:
        options = loc.evaluate(
            "el => Array.from(el.options).map(o => [o.value, o.text.trim()])"
        )
    except PlaywrightError:
        return False
    wanted = [c.lower() for c in candidates]
    for idx, (val, text) in enumerate(options):
        if str(val).lower() in wanted or str(text).lower() in wanted:
            try:
                loc.select_option(index=idx, timeout=2000)
                return True
            except PlaywrightError:
                return False
    return False


def has_visible_card_fields(page: Page) -> bool:
    """Return True if any credit-card number or CVV input is visible across frames."""
    try:
        frames = list(page.frames)
    except PlaywrightError:
        return False

    check_selectors = CARD_FIELD_SELECTORS["number"] + CARD_FIELD_SELECTORS["cvv"]
    for frame in frames:
        if _first_visible(frame, check_selectors) is not None:
            return True
    return False


def fill_card_fields(
    page: Page,
    card: CardInfo,
    log: Callable[[str], None],
    already_filled: set[str],
) -> set[str]:
    """Fill any visible, empty card fields across all frames. Never clicks submit.

    Returns the set of field keys filled so far (including ``already_filled``).
    Values are never logged; only field names.
    """
    filled = set(already_filled)
    values = {
        "number": card.number,
        "name": card.holder_name,
        "exp": card.exp_mm_yy,
        "cvv": card.cvv,
    }

    try:
        frames = list(page.frames)
    except PlaywrightError:
        return filled

    for key, selectors in CARD_FIELD_SELECTORS.items():
        if key in filled:
            continue
        if key == "name" and not card.holder_name:
            continue
        # Combined MM/YY field and separate month/year fields are alternatives.
        if key in ("exp_month", "exp_year") and "exp" in filled:
            continue
        if key == "exp" and ("exp_month" in filled or "exp_year" in filled):
            continue

        for frame in frames:
            loc = _first_visible(frame, selectors)
            if loc is None:
                continue
            try:
                if key == "exp_month":
                    month_int = str(int(card.exp_month))
                    ok = (
                        _select_matching(loc, [card.exp_month, month_int])
                        if _is_select(loc)
                        else (loc.fill(card.exp_month, timeout=2000) or True)
                    )
                elif key == "exp_year":
                    ok = (
                        _select_matching(loc, [card.exp_year_full, card.exp_year])
                        if _is_select(loc)
                        else (loc.fill(card.exp_year, timeout=2000) or True)
                    )
                else:
                    if _current_value(loc).strip():
                        # User (or browser autofill) already typed something; leave it.
                        filled.add(key)
                        break
                    loc.fill(values[key], timeout=2000)
                    ok = True
            except PlaywrightError:
                # Do not include the exception text: it could echo the value.
                log(f"[卡資料] 填寫「{FIELD_LABELS[key]}」失敗，請人手輸入。")
                ok = False

            if ok:
                filled.add(key)
                log(f"[卡資料] 已預填「{FIELD_LABELS[key]}」")
            break

    return filled
