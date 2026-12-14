"""Standalone Windows Desktop App (PyWebView) for Jarvis Competition Assistant."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import requests
import webview

try:
    import winsound
except ImportError:
    winsound = None  # type: ignore[assignment]

try:
    from plyer import notification
except ImportError:
    notification = None  # type: ignore[assignment]

DEFAULT_SERVER_URL = "https://onrender.com"
SESSION_FILE = Path.home() / ".jarvis_desktop_session.json"
POLL_INTERVAL_SECONDS = 15


def _resource_path(relative_path: str) -> Path:
    base_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
    return base_dir / relative_path


class DesktopBridge:
    """JS-to-Python bridge & background alarm poller."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._token = ""
        self._server_url = DEFAULT_SERVER_URL
        self._last_alarm_ts = ""
        self._load_session()

    def _load_session(self) -> None:
        if not SESSION_FILE.exists():
            return
        try:
            data = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
            self._token = str(data.get("token", ""))
            self._server_url = str(data.get("server_url", DEFAULT_SERVER_URL)).rstrip("/")
        except Exception:
            pass

    def sync_session(self, token: str, server_url: str) -> None:
        """Receive JWT token and server URL from index.html."""
        with self._lock:
            self._token = (token or "").strip()
            self._server_url = (server_url or DEFAULT_SERVER_URL).strip().rstrip("/")
            payload = {"token": self._token, "server_url": self._server_url}
        try:
            SESSION_FILE.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass

    def stop(self) -> None:
        self._stop_event.set()

    def start_poller(self) -> None:
        thread = threading.Thread(target=self._poll_loop, daemon=True)
        thread.start()

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                token = self._token
                server_url = self._server_url

            if token and server_url:
                try:
                    resp = requests.get(
                        f"{server_url}/api/alarm/active",
                        headers={"Authorization": f"Bearer {token}"},
                        timeout=8,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        active = data.get("active")
                        if active:
                            ts = str(active.get("triggered_at", ""))
                            if ts and ts != self._last_alarm_ts:
                                self._last_alarm_ts = ts
                                self._notify_and_ring(
                                    str(active.get("title", "Jarvis Alarm")),
                                    str(active.get("message", "Upcoming competition deadline!")),
                                )
                except Exception:
                    pass

            self._stop_event.wait(POLL_INTERVAL_SECONDS)

    def _notify_and_ring(self, title: str, message: str) -> None:
        if notification is not None:
            try:
                notification.notify(
                    title=title[:64],
                    message=message[:256],
                    app_name="Jarvis Competition Assistant",
                    timeout=10,
                )
            except Exception:
                pass

        if winsound is not None:
            for _ in range(8):
                if self._stop_event.is_set():
                    break
                try:
                    winsound.Beep(1200, 300)
                    winsound.Beep(880, 300)
                except RuntimeError:
                    try:
                        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                    except Exception:
                        pass
                    time.sleep(0.6)
                time.sleep(0.15)


def main() -> None:
    index_path = _resource_path("index.html")
    bridge = DesktopBridge()
    bridge.start_poller()

    window = webview.create_window(
        title="Jarvis Competition Assistant",
        url=index_path.resolve().as_uri(),
        width=1280,
        height=820,
        js_api=bridge,
    )
    try:
        webview.start()
    finally:
        bridge.stop()


if __name__ == "__main__":
    main()
