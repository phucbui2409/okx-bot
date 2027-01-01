from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_STATE_PATH = Path(__file__).resolve().parent.parent / "state" / "bot_state.json"


def save_state(data: dict[str, Any], path: str | Path = DEFAULT_STATE_PATH) -> Path:
    """Atomically write bot state JSON via a temporary file and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(data)
    payload.setdefault("updated_at", datetime.now(timezone.utc).isoformat())

    tmp_path = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def load_state(path: str | Path = DEFAULT_STATE_PATH) -> dict[str, Any] | None:
    """Load saved bot state JSON, returning None if missing or unreadable."""
    target = Path(path)
    if not target.exists():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("Không đọc được file state (%s): %s", target, exc)
        return None
    if not isinstance(data, dict):
        log.warning("File state không hợp lệ (không phải JSON object): %s", target)
        return None
    return data


def clear_state(path: str | Path = DEFAULT_STATE_PATH) -> bool:
    """Delete saved state file if it exists. Returns True when removed."""
    target = Path(path)
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        log.warning("Không xóa được file state (%s): %s", target, exc)
        return False
