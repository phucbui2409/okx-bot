import logging
import sys

import httpx

log = logging.getLogger(__name__)


def play_bell() -> None:
    """Play a short notification beep (stdlib only)."""
    try:
        if sys.platform == "win32":
            import winsound

            winsound.Beep(1000, 300)
            winsound.Beep(1400, 300)
        else:
            print("\a", end="", flush=True)
    except Exception as exc:
        log.warning("Bell sound failed: %s", exc)


def send_discord(webhook_url: str, message: str) -> None:
    """Send a notification message via Discord Webhook (no-op if URL empty)."""
    if not webhook_url:
        return
    try:
        resp = httpx.post(webhook_url, json={"content": message}, timeout=5.0)
        resp.raise_for_status()
    except Exception as exc:
        log.warning("Discord webhook failed: %s", exc)


def notify(webhook_url: str, message: str) -> None:
    play_bell()
    send_discord(webhook_url, message)
