"""Automated tests for config, notifier, and local-mock Playwright assistant."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from playwright.sync_api import sync_playwright

from src.assistant import TicketAssistant
from src.card import CardInfo, luhn_valid
from src.config import (
    AppConfig,
    BrowserConfig,
    NotificationConfig,
    StageRule,
    StagesConfig,
    StepConfig,
    default_config,
    load_config,
    save_config,
)
from src.notifier import HTTP_USER_AGENT, Notifier


class FakeClock:
    """Deterministic clock for testing cooldown windows."""

    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _MockTicketHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/en/landing"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Event EN</title></head>
<body>
  <h1>2026 BESTie FANMEETING IN MACAU</h1>
  <a id="en-buy" href="/en/queue">Go to Purchase</a>
</body></html>"""
        elif self.path.startswith("/en/queue"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Queue EN</title></head>
<body>
  <p>You are in-line, please wait a moment</p>
  <button id="en-retry" onclick="window.location.href='/en/overview'">Retry(10)</button>
</body></html>"""
        elif self.path.startswith("/en/overview"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Overview EN</title></head>
<body>
  <h2>2026 BESTie FANMEETING</h2>
  <button id="en-continue" onclick="window.location.href='/en/tickets'">Continue</button>
</body></html>"""
        elif self.path.startswith("/en/tickets"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Tickets EN</title></head>
<body>
  <h3>Please select price, ticket type &amp; quantity</h3>
  <div class="date-card" onclick="window.__enDate = true">
    December, 2026 <span>27</span> Sun, 17:00 BESTie
  </div>
  <div class="prices">
    <label class="price-row"><input type="radio" name="tier" value="vip" disabled /> VIP HK$1,480 Sold Out</label>
    <label class="price-row"><input id="en-tier-a" type="radio" name="tier" value="a" /> A HK$1,180</label>
  </div>
  <div>
    <span>Ticket Type &amp; Quantity - Standard</span>
    <select id="en-qty">
      <option value="0">0</option>
      <option value="1">1 Ticket</option>
      <option value="2">2 Tickets</option>
    </select>
  </div>
  <button id="en-confirm" onclick="window.location.href='/en/basket'">27 Dec 2026 17:00<br/>Confirm</button>
</body></html>"""
        elif self.path.startswith("/en/basket"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Basket EN</title></head>
<body>
  <div>01 Shopping Basket — 02 Transaction Preview — 03 Receipt</div>
  <h3>Personal Information</h3>
  <div><label>Name *</label><input id="en-name" type="text" value="Anthony Leung" /></div>
  <div>
    <label>Contact Phone *</label>
    <select id="en-code"><option value="852">852</option></select>
    <input id="en-phone" type="text" placeholder="Enter Contact Phone" value="" />
  </div>
  <h3>Delivery Method</h3>
  <select id="en-delivery">
    <option value="eticket">E-Ticket</option>
    <option value="courier">Local Courier ($50)</option>
  </select>
  <div><div>District *</div><input id="en-district" type="text" value="" /></div>
  <div><div>Flat / Floor / Building *</div><input id="en-building" type="text" value="" /></div>
  <h3>Ticket Protection</h3>
  <label><input id="en-ref-yes" type="radio" name="ref" /> Refundable Ticket HK$128</label>
  <label><input id="en-ref-no" type="radio" name="ref" /> Non-refundable Ticket</label>
  <h3>Payment Method *</h3>
  <button id="en-visa" type="button" onclick="window.__enPay='visa'"><img alt="Visa" src="/img/visa.png" /></button>
  <label><input id="en-terms" type="checkbox" /> I agree to the Terms and Conditions</label>
  <button id="en-basket-confirm" type="button" onclick="window.location.href='/flow/gateway'">Confirm</button>
</body></html>"""
        elif self.path.startswith("/flow/landing"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Event Landing</title></head>
<body>
  <h1>2026 BESTie FANMEETING IN MACAU</h1>
  <a id="buy-btn" href="/flow/queue">前 往 購 票</a>
</body></html>"""
        elif self.path.startswith("/flow/queue"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Queue</title></head>
<body>
  <p>你正在隊伍中，請稍候片刻</p>
  <p>You are in-line, please wait a moment</p>
  <button id="retry-btn" onclick="window.location.href='/flow/overview'">請重試 Retry(10)</button>
</body></html>"""
        elif self.path.startswith("/flow/eventpicker"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Event Picker</title></head>
<body>
  <h2>請選擇演出節目</h2>
  <button id="show-other" onclick="window.__wrongShow=true">其他演唱會 2026</button>
  <button id="show-bestie" onclick="window.location.href='/flow/overview'">2026 BESTie FANMEETING 澳門場</button>
</body></html>"""
        elif self.path.startswith("/flow/multicard"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Multi Show Cards</title></head>
<body>
  <div class="card">
    <h3>其他節目 A</h3>
    <a href="/wrong">前往購票</a>
  </div>
  <div class="card">
    <h3>2026 BESTie FANMEETING IN MACAU</h3>
    <a href="/flow/overview">前往購票</a>
  </div>
</body></html>"""
        elif self.path.startswith("/flow/overview"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Overview</title></head>
<body>
  <h2>2026 BESTie FANMEETING</h2>
  <button id="continue-btn" onclick="window.location.href='/flow/tickets'">繼續</button>
</body></html>"""
        elif self.path.startswith("/flow/tickets"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Tickets</title></head>
<body>
  <h3>請選擇票價、門票種類及數目</h3>
  <div class="date-card" onclick="window.__datePicked = true">
    十二月, 2026 <span>27</span> 周日, 17:00 2026 BESTie FANMEETING
  </div>
  <div class="prices">
    <label class="price-row"><input type="radio" name="tier" value="vip" disabled /> VIP HK$1,480 售罄</label>
    <label class="price-row"><input id="tier-a" type="radio" name="tier" value="a" /> A HK$1,180</label>
    <label class="price-row"><input id="tier-b" type="radio" name="tier" value="b" /> B HK$780</label>
  </div>
  <div>
    <span>門票種類及數目 正價票</span>
    <select id="ticket-qty">
      <option value="0">0</option>
      <option value="1">1</option>
      <option value="2">2</option>
    </select>
  </div>
  <button id="confirm-ticket" onclick="window.location.href='/flow/basket'">2026年 12月 27日 17:00<br/>確定</button>
</body></html>"""
        elif self.path.startswith("/flow/basket"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Basket</title></head>
<body>
  <div>01 購物籃 — 02 交易預覽 — 03 收據</div>
  <h3>個人資料</h3>
  <div><label>姓名 *</label><input id="name-inp" type="text" value="Anthony Leung" /></div>
  <div>
    <label>聯絡電話號碼 *</label>
    <select id="phone-code"><option value="852">852</option><option value="853">853</option></select>
    <input id="phone-inp" type="text" placeholder="輸入聯絡電話號碼" value="" />
  </div>
  <h3>取票方法</h3>
  <select id="delivery-sel">
    <option value="courier">本地快遞 ($50)</option>
    <option value="eticket">電子門票</option>
  </select>
  <div><div>地區 *</div><input id="district-inp" type="text" value="" /></div>
  <div><div>區域</div><input id="area-inp" type="text" placeholder="輸入區域" value="" /></div>
  <div><div>街道</div><input id="street-inp" type="text" placeholder="輸入街道" value="" /></div>
  <div><div>室 / 樓 / 大廈 *</div><input id="building-inp" type="text" value="" /></div>
  <h3>將我的門票退款</h3>
  <label><input id="ref-yes" type="radio" name="refund" value="yes" /> 可退款門票 HK$128</label>
  <label><input id="ref-no" type="radio" name="refund" value="no" /> 不可退款門票</label>
  <h3>付款方法 *</h3>
  <button id="pay-alipay" type="button" onclick="window.__payMethod='alipay'"><img alt="Alipay" src="/img/alipay.png" /></button>
  <button id="pay-alipayhk" type="button" onclick="window.__payMethod='alipayhk'"><img alt="AlipayHK" src="/img/alipayhk.png" /></button>
  <button id="pay-visa" type="button" onclick="window.__payMethod='visa'"><img alt="Visa" src="/img/visa.png" /></button>
  <label><input id="chk-promo" type="checkbox" /> 我願意接收推廣宣傳優惠資訊</label>
  <label><input id="chk-terms" type="checkbox" /> 我已閱讀並同意條款及細則</label>
  <button id="basket-confirm" type="button" onclick="window.__basketSnap={phone:document.getElementById('phone-inp').value,district:document.getElementById('district-inp').value,building:document.getElementById('building-inp').value,refNo:document.getElementById('ref-no').checked,pay:window.__payMethod,terms:document.getElementById('chk-terms').checked,promo:document.getElementById('chk-promo').checked}; window.location.href='/flow/gateway';">確定</button>
</body></html>"""
        elif self.path.startswith("/flow/gateway"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Payment Gateway</title></head>
<body>
  <h2>Credit Card Payment</h2>
  <input id="gw-card" autocomplete="cc-number" />
  <input id="gw-exp" autocomplete="cc-exp" />
  <input id="gw-cvv" autocomplete="cc-csc" />
  <button id="gw-pay" onclick="window.__finalPaid = true">Pay HK$1,280</button>
</body></html>"""
        elif self.path.startswith("/queuepage"):
            captcha = '<iframe class="x" src="about:blank#recaptcha" title="recaptcha"></iframe><div class="g-captcha">captcha</div>' if "captcha" in self.path else ""
            html = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Queue</title></head>
<body>
  <p>你正在隊伍中，請稍候片刻</p>
  <p>You are in-line, please wait a moment</p>
  <button id="retry" onclick="window.__retries=(window.__retries||0)+1">請重試 Retry(10)</button>
  {captcha}
</body></html>"""
        elif self.path.startswith("/retrying"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"></head>
<body>
  <p>你正在隊伍中，請稍候片刻</p>
  <button id="retry" onclick="window.__retries=(window.__retries||0)+1">重試中... Retrying...</button>
</body></html>"""
        elif self.path.startswith("/paycheckout"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"><title>Pay</title></head>
<body>
  <h1>Checkout</h1>
  <iframe id="pf" src="/payframe" width="500" height="300"></iframe>
  <button id="pay-btn" onclick="window.__clickedPay = true">Pay Now</button>
</body></html>"""
        elif self.path.startswith("/payframe"):
            html = """<!doctype html>
<html><head><meta charset="utf-8"></head>
<body>
  <input id="cn" autocomplete="cc-number" />
  <input id="holder" name="cardholderName" />
  <select id="mm" name="expMonth"><option value="">MM</option>
    <option value="1">1</option><option value="8">8</option><option value="12">12</option></select>
  <select id="yy" name="expYear"><option value="">YYYY</option>
    <option value="2027">2027</option><option value="2028">2028</option></select>
  <input id="cvv" name="cvv" />
</body></html>"""
        elif self.path.startswith("/verification"):
            html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Verification</title></head>
<body>
  <div id="queue-box" class="captcha-wrap">Waiting room / Verification</div>
  <button id="verify-btn" onclick="window.__clickedVerify = true">Concert A</button>
</body>
</html>"""
        elif self.path.startswith("/checkout"):
            html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Checkout</title></head>
<body>
  <form id="paymentForm">
    <input id="card-input" name="cardNumber" type="text" value="" />
    <button id="pay-btn" type="button" onclick="window.__clickedPay = true">Pay Now</button>
  </form>
</body>
</html>"""
        else:
            html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Selection</title></head>
<body>
  <div id="status">init</div>
  <button class="show-btn" onclick="document.getElementById('status').textContent='show_selected'; document.getElementById('dates').style.display='block';">Concert A</button>
  <div id="dates" style="display:none;">
    <button class="date-btn" onclick="document.getElementById('status').textContent='date_selected'; document.getElementById('qty-wrap').style.display='block';">2026-12-31</button>
  </div>
  <div id="qty-wrap" style="display:none;">
    <select id="qty-select" onchange="document.getElementById('status').textContent='qty_' + this.value; document.getElementById('proceed-btn').style.display='inline-block';">
      <option value="1">1 張</option>
      <option value="2">2 張</option>
    </select>
    <button id="proceed-btn" style="display:none;" onclick="window.location.href='/checkout'">Next</button>
  </div>
</body>
</html>"""

        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ConfigTests(unittest.TestCase):
    def test_valid_load_and_single_selector_normalization(self) -> None:
        payload = {
            "browser": {
                "start_url": "http://127.0.0.1:8000/selection",
                "poll_interval_ms": 500,
            },
            "steps": [
                {
                    "name": "Single selector step",
                    "action": "click",
                    "selector": "#proceed-btn",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            cfg_path.write_text(json.dumps(payload), encoding="utf-8")
            cfg = load_config(cfg_path)

        self.assertEqual(cfg.browser.poll_interval_ms, 500)
        self.assertEqual(len(cfg.steps), 1)
        self.assertEqual(cfg.steps[0].selectors, ["#proceed-btn"])

    def test_reject_invalid_action(self) -> None:
        payload = {
            "browser": {"start_url": "http://127.0.0.1:8000/selection"},
            "steps": [
                {
                    "name": "Bad step",
                    "action": "bypass_captcha",
                    "selectors": ["#btn"],
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            cfg_path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(cfg_path)

    def test_reject_queue_retry_below_four_seconds(self) -> None:
        payload = {
            "browser": {"start_url": "http://127.0.0.1:8000/selection"},
            "queue_retry": {"enabled": True, "interval_seconds": 3},
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            cfg_path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(cfg_path)

    def test_reject_poll_interval_below_minimum(self) -> None:
        payload = {
            "browser": {
                "start_url": "http://127.0.0.1:8000/selection",
                "poll_interval_ms": 200,
            },
            "steps": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            cfg_path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(cfg_path)


class NotifierTests(unittest.TestCase):
    def test_cooldown_deduplication_and_force_bypass(self) -> None:
        clock = FakeClock()
        cfg = NotificationConfig(
            sound_enabled=False,
            desktop_popup_enabled=False,
            cooldown_seconds=15,
            discord_webhook_url="https://discord.com/api/webhooks/123/abc",
        )
        notifier = Notifier(cfg, clock=clock)

        fake_resp = MagicMock()
        fake_resp.status = 204
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        with patch("urllib.request.urlopen", return_value=fake_resp) as mock_open:
            res1 = notifier.notify("T1", "M1", event_key="stage_checkout", wait=True)
            self.assertEqual(res1, {"discord": True})
            self.assertEqual(mock_open.call_count, 1)

            # Inside cooldown -> skipped
            clock.advance(5)
            res2 = notifier.notify("T2", "M2", event_key="stage_checkout", wait=True)
            self.assertEqual(res2, {})
            self.assertEqual(mock_open.call_count, 1)

            # force=True bypasses cooldown
            res3 = notifier.notify(
                "T3", "M3", event_key="stage_checkout", force=True, wait=True
            )
            self.assertEqual(res3, {"discord": True})
            self.assertEqual(mock_open.call_count, 2)

            # After cooldown elapses -> sends again
            clock.advance(20)
            res4 = notifier.notify("T4", "M4", event_key="stage_checkout", wait=True)
            self.assertEqual(res4, {"discord": True})
            self.assertEqual(mock_open.call_count, 3)

    def test_telegram_and_discord_payloads_and_user_agent(self) -> None:
        cfg = NotificationConfig(
            sound_enabled=False,
            desktop_popup_enabled=False,
            cooldown_seconds=0,
            telegram_bot_token="999:TOKEN",
            telegram_chat_id="12345",
            discord_webhook_url="https://discord.com/api/webhooks/1/2",
        )
        notifier = Notifier(cfg)

        captured_requests = []

        def _fake_urlopen(req, timeout=10):
            captured_requests.append((req, timeout))
            resp = MagicMock()
            resp.status = 200
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res = notifier.notify("標題", "內容", force=True, wait=True)

        self.assertEqual(res, {"telegram": True, "discord": True})
        self.assertEqual(len(captured_requests), 2)

        tg_req, tg_timeout = captured_requests[0]
        self.assertEqual(
            tg_req.full_url, "https://api.telegram.org/bot999:TOKEN/sendMessage"
        )
        self.assertEqual(tg_timeout, 10)
        self.assertEqual(tg_req.get_header("User-agent"), HTTP_USER_AGENT)
        tg_body = json.loads(tg_req.data.decode("utf-8"))
        self.assertEqual(tg_body, {"chat_id": "12345", "text": "標題\n\n內容"})

        dc_req, dc_timeout = captured_requests[1]
        self.assertEqual(dc_req.full_url, "https://discord.com/api/webhooks/1/2")
        self.assertEqual(dc_timeout, 10)
        self.assertEqual(dc_req.get_header("User-agent"), HTTP_USER_AGENT)
        dc_body = json.loads(dc_req.data.decode("utf-8"))
        self.assertEqual(dc_body, {"content": "**標題**\n內容"})


class CardTests(unittest.TestCase):
    def test_parse_and_repr_hides_values(self) -> None:
        card = CardInfo.parse("4111 1111 1111 1111", "8/28", "123", "CHAN TAI MAN")
        self.assertEqual(card.number, "4111111111111111")
        self.assertEqual(card.exp_mm_yy, "08/28")
        self.assertEqual(card.exp_year_full, "2028")
        self.assertTrue(luhn_valid(card.number))
        self.assertNotIn("4111", repr(card))
        self.assertNotIn("123", str(card))
        self.assertIn("1111", repr(card))  # last 4 only

    def test_parse_rejects_bad_input(self) -> None:
        with self.assertRaises(ValueError):
            CardInfo.parse("1234", "08/28", "123")
        with self.assertRaises(ValueError):
            CardInfo.parse("4111111111111111", "13/28", "123")
        with self.assertRaises(ValueError):
            CardInfo.parse("4111111111111111", "08/28", "12")

    def test_card_never_saved_in_config(self) -> None:
        cfg = default_config()
        card = CardInfo.parse("4111111111111111", "08/28", "987")
        TicketAssistant(cfg, Notifier(cfg.notifications), card_info=card)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save_config(cfg, path)
            text = path.read_text(encoding="utf-8")
        self.assertNotIn("4111111111111111", text)
        self.assertNotIn("987", text)


class AssistantPlaywrightIntegrationTests(unittest.TestCase):
    server: ThreadingHTTPServer
    base_url: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _MockTicketHandler)
        port = cls.server.server_address[1]
        cls.base_url = f"http://127.0.0.1:{port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def _build_config(self, user_data_dir: str) -> AppConfig:
        return AppConfig(
            browser=BrowserConfig(
                start_url=f"{self.base_url}/selection",
                user_data_dir=user_data_dir,
                poll_interval_ms=500,
            ),
            notifications=NotificationConfig(
                sound_enabled=False,
                desktop_popup_enabled=False,
                cooldown_seconds=0,
            ),
            stages=StagesConfig(
                checkout=StageRule(
                    url_contains=["/checkout"],
                    selectors=["#paymentForm"],
                    notify_on_enter=True,
                    message="Reach checkout",
                ),
                verification=StageRule(
                    url_contains=["/verification"],
                    selectors=["#queue-box"],
                    notify_on_enter=True,
                    message="Verification required",
                ),
                selection=StageRule(
                    url_contains=["/selection"],
                    selectors=[],
                    notify_on_enter=True,
                    message="Selection ready",
                ),
            ),
            assist_enabled=True,
            steps=[
                StepConfig(
                    name="Select Show",
                    action="click_by_text",
                    selectors=["button.show-btn", "#verify-btn"],
                    text="Concert A",
                    wait_after_ms=50,
                ),
                StepConfig(
                    name="Select Date",
                    action="click_by_text",
                    selectors=["button.date-btn"],
                    text="2026-12-31",
                    wait_after_ms=50,
                ),
                StepConfig(
                    name="Select Quantity",
                    action="select_option",
                    selectors=["#qty-select"],
                    value="2",
                    wait_after_ms=50,
                ),
                StepConfig(
                    name="Proceed",
                    action="click",
                    selectors=["#proceed-btn"],
                    wait_after_ms=50,
                ),
                StepConfig(
                    name="Unsafe Pay Click",
                    action="click",
                    selectors=["#pay-btn"],
                    wait_after_ms=50,
                ),
            ],
        )

    def test_verification_dry_run_selection_and_checkout_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._build_config(tmp)
            notifier = Notifier(cfg.notifications)
            notifier.notify = MagicMock(return_value={})  # type: ignore[method-assign]

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()

                # 1) Verification page must never click anything
                assistant = TicketAssistant(
                    cfg, notifier, dry_run=False, _test_headless=True
                )
                page.goto(f"{self.base_url}/verification", wait_until="domcontentloaded")
                self.assertEqual(assistant.detect_stage(page), "verification")
                acted = assistant.run_steps_once(page)
                self.assertFalse(acted)
                self.assertIsNone(page.evaluate("() => window.__clickedVerify ?? null"))

                # 2) Selection page with dry_run=True highlights without clicking
                dry_assistant = TicketAssistant(
                    cfg, notifier, dry_run=True, _test_headless=True
                )
                page.goto(f"{self.base_url}/selection", wait_until="domcontentloaded")
                self.assertEqual(dry_assistant.detect_stage(page), "selection")
                dry_acted = dry_assistant.run_steps_once(page)
                self.assertFalse(dry_acted)
                outline = page.locator("button.show-btn").evaluate(
                    "el => el.style.outline"
                )
                self.assertTrue("rgb(0, 200, 83)" in outline or "#00c853" in outline)
                self.assertEqual(page.locator("#status").inner_text(), "init")

                # 3) Selection page with dry_run=False steps through to /checkout
                live_assistant = TicketAssistant(
                    cfg, notifier, dry_run=False, _test_headless=True
                )
                page.goto(f"{self.base_url}/selection", wait_until="domcontentloaded")

                for _ in range(4):
                    live_assistant.handle_stage(page)

                page.wait_for_url("**/checkout", timeout=3000)
                stage = live_assistant.handle_stage(page)
                self.assertEqual(stage, "checkout")
                self.assertTrue(live_assistant.paused_for_checkout)

                # Urgent checkout notification fired
                urgent_calls = [
                    call
                    for call in notifier.notify.call_args_list
                    if call.kwargs.get("event_key") == "stage_checkout"
                ]
                self.assertEqual(len(urgent_calls), 1)
                self.assertTrue(urgent_calls[0].kwargs.get("urgent"))

                # 4) Even if a step targets #pay-btn on /checkout, it is NOT executed
                self.assertFalse(live_assistant.run_steps_once(page))
                self.assertIsNone(page.evaluate("() => window.__clickedPay ?? null"))
                self.assertEqual(page.locator("#card-input").input_value(), "")

                browser.close()

    def _queue_assistant(self, tmp: str, clock: FakeClock, dry_run: bool = False) -> TicketAssistant:
        cfg = self._build_config(tmp)
        cfg.queue_retry.enabled = True
        cfg.queue_retry.interval_seconds = 4
        notifier = Notifier(cfg.notifications)
        notifier.notify = MagicMock(return_value={})  # type: ignore[method-assign]
        return TicketAssistant(
            cfg, notifier, dry_run=dry_run, _test_headless=True,
            log_callback=lambda _m: None, clock=clock,
        )

    def test_queue_retry_clicks_every_four_seconds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock(0.0)
            assistant = self._queue_assistant(tmp, clock)
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()
                page.goto(f"{self.base_url}/queuepage", wait_until="load")
                retries = lambda: page.evaluate("() => window.__retries || 0")  # noqa: E731

                self.assertEqual(assistant.handle_stage(page), "verification")  # t=0 start timer
                clock.advance(3.9)
                assistant.handle_stage(page)
                self.assertEqual(retries(), 0)
                clock.advance(0.1)  # t=4.0
                assistant.handle_stage(page)
                self.assertEqual(retries(), 1)
                clock.advance(1.0)  # t=5
                assistant.handle_stage(page)
                clock.advance(2.0)  # t=7
                assistant.handle_stage(page)
                self.assertEqual(retries(), 1)
                clock.advance(1.0)  # t=8
                assistant.handle_stage(page)
                self.assertEqual(retries(), 2)
                browser.close()

    def test_queue_retry_skips_captcha_retrying_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()
                for path, dry in (("/queuepage?captcha=1", False), ("/retrying", False), ("/queuepage", True)):
                    clock = FakeClock(0.0)
                    assistant = self._queue_assistant(tmp, clock, dry_run=dry)
                    page.goto(f"{self.base_url}{path}", wait_until="load")
                    for _ in range(4):
                        assistant.handle_stage(page)
                        clock.advance(5)
                    self.assertEqual(
                        page.evaluate("() => window.__retries || 0"), 0, msg=path
                    )
                browser.close()

    def test_card_autofill_in_iframe_never_clicks_pay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._build_config(tmp)
            cfg.stages.checkout.url_contains = ["/paycheckout"]
            notifier = Notifier(cfg.notifications)
            notifier.notify = MagicMock(return_value={})  # type: ignore[method-assign]
            logs: list[str] = []
            card = CardInfo.parse("4111111111111111", "08/28", "321", "CHAN TAI MAN")
            assistant = TicketAssistant(
                cfg, notifier, _test_headless=True, log_callback=logs.append, card_info=card
            )

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()
                page.goto(f"{self.base_url}/paycheckout", wait_until="load")
                frame = page.frame_locator("#pf")
                frame.locator("#cn").wait_for()

                for _ in range(3):
                    self.assertEqual(assistant.handle_stage(page), "checkout")

                self.assertEqual(frame.locator("#cn").input_value(), "4111111111111111")
                self.assertEqual(frame.locator("#holder").input_value(), "CHAN TAI MAN")
                self.assertEqual(frame.locator("#mm").input_value(), "8")
                self.assertEqual(frame.locator("#yy").input_value(), "2028")
                self.assertEqual(frame.locator("#cvv").input_value(), "321")
                # Pay button must never be clicked automatically.
                self.assertIsNone(page.evaluate("() => window.__clickedPay ?? null"))
                browser.close()

            joined = "\n".join(logs)
            self.assertNotIn("4111111111111111", joined)
            self.assertNotIn("321", joined)
            self.assertIn("已預填", joined)

    def test_dry_run_does_not_fill_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._build_config(tmp)
            cfg.stages.checkout.url_contains = ["/paycheckout"]
            notifier = Notifier(cfg.notifications)
            notifier.notify = MagicMock(return_value={})  # type: ignore[method-assign]
            card = CardInfo.parse("4111111111111111", "08/28", "321")
            assistant = TicketAssistant(
                cfg, notifier, dry_run=True, _test_headless=True,
                log_callback=lambda _m: None, card_info=card,
            )
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()
                page.goto(f"{self.base_url}/paycheckout", wait_until="load")
                page.frame_locator("#pf").locator("#cn").wait_for()
                assistant.handle_stage(page)
                self.assertEqual(page.frame_locator("#pf").locator("#cn").input_value(), "")
                browser.close()

    def test_full_4step_cityline_flow_with_queue_and_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = default_config()
            cfg.browser.start_url = f"{self.base_url}/flow/landing"
            cfg.browser.user_data_dir = tmp
            cfg.notifications.sound_enabled = False
            cfg.notifications.desktop_popup_enabled = False
            cfg.notifications.cooldown_seconds = 0
            cfg.queue_retry.enabled = True
            cfg.queue_retry.interval_seconds = 4
            cfg.flow.enabled = True
            cfg.flow.select_date_enabled = True
            cfg.flow.date_keyword = "2026-12-27"
            cfg.flow.time_keyword = "17:00"
            cfg.flow.select_price_enabled = True
            cfg.flow.price_keywords = "1480 / 1180"
            cfg.flow.select_quantity_enabled = True
            cfg.flow.ticket_quantity = "2"
            cfg.flow.basket.enabled = True
            cfg.flow.basket.phone_number = "91234567"
            cfg.flow.basket.district = "九龍"
            cfg.flow.basket.unit_building = "10樓A室"
            cfg.flow.basket.refund_option = "不可退款門票"
            cfg.flow.basket.payment_method = "Visa"
            cfg.flow.basket.auto_submit_basket = True

            notifier = Notifier(cfg.notifications)
            notifier.notify = MagicMock(return_value={})  # type: ignore[method-assign]
            clock = FakeClock(0.0)
            card = CardInfo.parse("4111111111111111", "08/28", "321")
            assistant = TicketAssistant(
                cfg,
                notifier,
                _test_headless=True,
                log_callback=lambda _m: None,
                card_info=card,
                clock=clock,
            )

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()

                # Step 1: Landing ("前 往 購 票" with spaces) -> Queue
                page.goto(f"{self.base_url}/flow/landing", wait_until="load")
                assistant.handle_stage(page)
                page.wait_for_url("**/flow/queue", timeout=3000)

                # Queue: waits 4s, clicks Retry -> Overview
                self.assertEqual(assistant.handle_stage(page), "verification")
                clock.advance(4.1)
                assistant.handle_stage(page)
                page.wait_for_url("**/flow/overview", timeout=3000)

                # Step 2: Overview ("繼續") -> Tickets
                assistant.handle_stage(page)
                page.wait_for_url("**/flow/tickets", timeout=3000)

                # Step 3: Date (2026-12-27 + 17:00) -> Price (skips sold-out 1480, picks 1180) -> Qty 2 -> Confirm
                for _ in range(4):
                    assistant.handle_stage(page)
                page.wait_for_url("**/flow/basket", timeout=3000)

                # Step 4: Basket (phone, district, building, non-refundable, Visa, terms only) -> Gateway
                assistant.handle_stage(page)
                page.wait_for_url("**/flow/gateway", timeout=3000)

                # Final Payment Gateway: pre-fills card, fires urgent alert, NEVER clicks Pay
                stage = assistant.handle_stage(page)
                self.assertEqual(stage, "checkout")
                self.assertEqual(page.locator("#gw-card").input_value(), "4111111111111111")
                self.assertEqual(page.locator("#gw-exp").input_value(), "08/28")
                self.assertEqual(page.locator("#gw-cvv").input_value(), "321")
                self.assertIsNone(page.evaluate("() => window.__finalPaid ?? null"))

                urgent_calls = [
                    c for c in notifier.notify.call_args_list
                    if c.kwargs.get("event_key") == "stage_checkout"
                ]
                self.assertEqual(len(urgent_calls), 1)
                browser.close()

    def test_step1_5_event_picker_and_multicard_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = default_config()
            cfg.browser.user_data_dir = tmp
            cfg.notifications.sound_enabled = False
            cfg.notifications.desktop_popup_enabled = False
            cfg.flow.enabled = True
            cfg.flow.select_event_enabled = True
            cfg.flow.event_keyword = "BESTie"

            notifier = Notifier(cfg.notifications)
            notifier.notify = MagicMock(return_value={})  # type: ignore[method-assign]

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()

                # Case A: Intermediate show picker page (button text has keyword)
                assistant_a = TicketAssistant(
                    cfg, notifier, _test_headless=True, log_callback=lambda _m: None
                )
                page.goto(f"{self.base_url}/flow/eventpicker", wait_until="load")
                assistant_a.handle_stage(page)
                page.wait_for_url("**/flow/overview", timeout=3000)

                # Case B: Multi-show card list (multiple 前往購票 buttons -> picks BESTie card)
                assistant_b = TicketAssistant(
                    cfg, notifier, _test_headless=True, log_callback=lambda _m: None
                )
                page.goto(f"{self.base_url}/flow/multicard", wait_until="load")
                assistant_b.handle_stage(page)
                page.wait_for_url("**/flow/overview", timeout=3000)
                browser.close()

    def test_english_4step_cityline_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = default_config()
            cfg.browser.start_url = f"{self.base_url}/en/landing"
            cfg.browser.user_data_dir = tmp
            cfg.notifications.sound_enabled = False
            cfg.notifications.desktop_popup_enabled = False
            cfg.queue_retry.enabled = True
            cfg.queue_retry.interval_seconds = 4
            cfg.flow.enabled = True
            cfg.flow.select_date_enabled = True
            cfg.flow.date_keyword = "2026-12-27"
            cfg.flow.time_keyword = "17:00"
            cfg.flow.select_price_enabled = True
            cfg.flow.price_keywords = "1480 / 1180"
            cfg.flow.select_quantity_enabled = True
            cfg.flow.ticket_quantity = "2"
            cfg.flow.basket.enabled = True
            cfg.flow.basket.phone_number = "91234567"
            cfg.flow.basket.delivery_method = "快遞"
            cfg.flow.basket.district = "Kowloon"
            cfg.flow.basket.unit_building = "Flat A, 10/F"
            cfg.flow.basket.refund_option = "不可退款門票"
            cfg.flow.basket.payment_method = "Visa"
            cfg.flow.basket.auto_submit_basket = True

            notifier = Notifier(cfg.notifications)
            notifier.notify = MagicMock(return_value={})  # type: ignore[method-assign]
            clock = FakeClock(0.0)
            card = CardInfo.parse("4111111111111111", "08/28", "321")
            assistant = TicketAssistant(
                cfg,
                notifier,
                _test_headless=True,
                log_callback=lambda _m: None,
                card_info=card,
                clock=clock,
            )

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()

                # Step 1: Go to Purchase -> Queue
                page.goto(f"{self.base_url}/en/landing", wait_until="load")
                assistant.handle_stage(page)
                page.wait_for_url("**/en/queue", timeout=3000)

                # Queue: waits 4s, clicks Retry(10) -> Overview
                self.assertEqual(assistant.handle_stage(page), "verification")
                clock.advance(4.1)
                assistant.handle_stage(page)
                page.wait_for_url("**/en/overview", timeout=3000)

                # Step 2: Continue -> Tickets
                assistant.handle_stage(page)
                page.wait_for_url("**/en/tickets", timeout=3000)

                # Step 3: Date -> Price (skips Sold Out 1480, picks 1180) -> Qty 2 -> Confirm
                for _ in range(4):
                    assistant.handle_stage(page)
                page.wait_for_url("**/en/basket", timeout=3000)

                # Step 4: English Basket -> Gateway
                assistant.handle_stage(page)
                page.wait_for_url("**/flow/gateway", timeout=3000)

                # Gateway: pre-fills card, stops before Pay
                self.assertEqual(assistant.handle_stage(page), "checkout")
                self.assertEqual(page.locator("#gw-card").input_value(), "4111111111111111")
                browser.close()


if __name__ == "__main__":
    unittest.main()
