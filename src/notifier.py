"""Multi-channel notification dispatcher (Windows sound, toast popup, Telegram, Discord)."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Callable
from xml.sax.saxutils import escape as xml_escape

from src.config import NotificationConfig

try:
    import winsound
except ImportError:  # pragma: no cover - non-Windows platforms
    winsound = None  # type: ignore[assignment]

POWERSHELL_APP_ID = (
    r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
)
HTTP_USER_AGENT = "CitylineAssistant/1.0"


class Notifier:
    """Dispatches notifications with per-event cooldown deduplication."""

    def __init__(
        self,
        config: NotificationConfig,
        clock: Callable[[], float] | None = None,
        log_callback: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self._clock = clock or time.monotonic
        self._log_callback = log_callback
        self._last_sent: dict[str, float] = {}
        self._lock = threading.Lock()

    def _log(self, msg: str) -> None:
        if self._log_callback is not None:
            self._log_callback(msg)
            return
        if sys.stdout is not None:
            print(msg)

    def notify(
        self,
        title: str,
        message: str,
        event_key: str = "general",
        urgent: bool = False,
        force: bool = False,
        wait: bool = False,
    ) -> dict[str, bool]:
        """Send alerts across all enabled channels unless still inside cooldown."""
        if not force and self.config.cooldown_seconds > 0:
            with self._lock:
                now = self._clock()
                prev = self._last_sent.get(event_key)
                if prev is not None and (now - prev) < self.config.cooldown_seconds:
                    return {}
                self._last_sent[event_key] = now
        elif force:
            with self._lock:
                self._last_sent[event_key] = self._clock()

        results: dict[str, bool] = {}
        threads: list[threading.Thread] = []

        if self.config.sound_enabled:
            if wait:
                results["sound"] = self._play_sound(urgent=urgent)
            else:
                t = threading.Thread(
                    target=self._play_sound, kwargs={"urgent": urgent}, daemon=True
                )
                t.start()
                threads.append(t)
                results["sound"] = True

        if self.config.desktop_popup_enabled:
            if wait:
                results["desktop_popup"] = self._show_desktop_popup(title, message)
            else:
                t = threading.Thread(
                    target=self._show_desktop_popup,
                    args=(title, message),
                    daemon=True,
                )
                t.start()
                threads.append(t)
                results["desktop_popup"] = True

        if self.config.telegram_bot_token and self.config.telegram_chat_id:
            if wait:
                results["telegram"] = self._send_telegram(title, message)
            else:
                def _tg_task() -> None:
                    self._send_telegram(title, message)

                t = threading.Thread(target=_tg_task, daemon=True)
                t.start()
                threads.append(t)
                results["telegram"] = True

        if self.config.discord_webhook_url:
            if wait:
                results["discord"] = self._send_discord(title, message)
            else:
                def _dc_task() -> None:
                    self._send_discord(title, message)

                t = threading.Thread(target=_dc_task, daemon=True)
                t.start()
                threads.append(t)
                results["discord"] = True

        if wait:
            for t in threads:
                t.join(timeout=12)

        return results

    def _play_sound(self, urgent: bool = False) -> bool:
        if sys.platform != "win32" or winsound is None:
            self._log("[通知] 非 Windows 環境，略過系統提示音。")
            return False

        tones = (
            [(880, 180), (1175, 180), (1568, 260)] * 2
            if urgent
            else [(784, 160), (1046, 220)]
        )
        try:
            for freq, dur in tones:
                winsound.Beep(freq, dur)
            return True
        except RuntimeError:
            try:
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                return True
            except Exception as exc:  # pragma: no cover - defensive fallback
                self._log(f"[通知警告] 無法播放提示音：{exc}")
                return False

    def _show_desktop_popup(self, title: str, message: str) -> bool:
        if sys.platform != "win32":
            self._log("[通知] 非 Windows 環境，略過桌面彈窗。")
            return False

        safe_title = xml_escape(title)
        safe_msg = xml_escape(message)
        ps_script = f"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml(@"
<toast duration="long">
  <visual>
    <binding template="ToastGeneric">
      <text>{safe_title}</text>
      <text>{safe_msg}</text>
    </binding>
  </visual>
</toast>
"@)
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("{POWERSHELL_APP_ID}").Show($toast)
""".strip()

        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-EncodedCommand",
                    encoded,
                ],
                capture_output=True,
                timeout=10,
                creationflags=creationflags,
            )
            if proc.returncode != 0:
                raw_err = proc.stderr or proc.stdout or b""
                err = raw_err.decode("utf-8", errors="replace").strip()
                self._log(f"[通知警告] Windows 桌面彈窗失敗：{err}")
                return False
            return True
        except Exception as exc:
            self._log(f"[通知警告] 無法顯示桌面彈窗：{exc}")
            return False

    def _send_telegram(self, title: str, message: str) -> bool:
        url = (
            f"https://api.telegram.org/bot{self.config.telegram_bot_token}/sendMessage"
        )
        payload = {
            "chat_id": self.config.telegram_chat_id,
            "text": f"{title}\n\n{message}",
        }
        return self._post_json("Telegram", url, payload)

    def _send_discord(self, title: str, message: str) -> bool:
        payload = {
            "content": f"**{title}**\n{message}",
        }
        return self._post_json("Discord", self.config.discord_webhook_url, payload)

    def _post_json(self, channel_name: str, url: str, payload: dict[str, object]) -> bool:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": HTTP_USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                status = getattr(resp, "status", 200)
                if 200 <= status < 300:
                    return True
                self._log(f"[通知警告] {channel_name} 回應狀態碼 {status}。")
                return False
        except urllib.error.HTTPError as exc:
            self._log(f"[通知警告] {channel_name} HTTP 錯誤 {exc.code}：{exc.reason}")
            return False
        except Exception as exc:
            self._log(f"[通知警告] {channel_name} 發送失敗：{exc}")
            return False
