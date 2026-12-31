import logging
import sys

import httpx

log = logging.getLogger(__name__)
MAX_DISCORD_LEN = 1990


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


def send_discord(webhook_url: str, message: str) -> bool:
    """Send a notification message via Discord Webhook (no-op if URL empty)."""
    if not webhook_url:
        return False
    content = message[:MAX_DISCORD_LEN] + ("..." if len(message) > MAX_DISCORD_LEN else "")
    try:
        resp = httpx.post(webhook_url, json={"content": content}, timeout=5.0)
        resp.raise_for_status()
        return True
    except Exception as exc:
        log.warning("Discord webhook failed: %s", exc)
        return False


def notify(webhook_url: str, message: str, bell_enabled: bool = False) -> bool:
    if bell_enabled:
        play_bell()
    return send_discord(webhook_url, message)
