"""Per-room read cursors of the user-mode adapter, kept across restarts.

Without them every start began at the newest message of each room, so a
message posted while the gateway was down (an update, a restart, a crash) was
never seen. The adapter now records the last ``X-Chat-Last-Given`` it handled
per room and resumes from it.

One small JSON file per agent account, next to the poll state
(``$NEXTCLOUD_TALK_STATE_DIR`` or ``$HERMES_HOME/nctalk``), rewritten
atomically. Stdlib only. A missing, unreadable or malformed file is treated as
empty: the adapter then falls back to the old behaviour (start at the newest
message), it never fails to start because of this file.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Dict, Tuple

try:
    from .pollstate import STATE_DIR_ENV
except ImportError:  # pragma: no cover - loaded as a loose module
    from pollstate import STATE_DIR_ENV  # type: ignore

logger = logging.getLogger(__name__)

# Entries of rooms not seen for this long are dropped on the next write.
KEEP_SECONDS = 30 * 24 * 3600

Cursors = Dict[str, Tuple[int, float]]  # room token -> (last given id, saved at)


def state_path(server: str, user: str) -> Path:
    base = os.getenv(STATE_DIR_ENV, "").strip()
    if not base:
        home = os.getenv("HERMES_HOME", "").strip() or os.path.expanduser("~/.hermes")
        base = os.path.join(home, "nctalk")
    acct = hashlib.sha256(f"{server.rstrip('/')}|{user.lower()}".encode()).hexdigest()[:12]
    return Path(base) / f"cursors-{acct}.json"


def load(path: Path) -> Cursors:
    try:
        raw = json.loads(path.read_text() or "{}")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        logger.warning("Nextcloud Talk: ignoring unreadable cursor state %s: %s", path, e)
        return {}
    out: Cursors = {}
    rooms = raw.get("rooms") if isinstance(raw, dict) else None
    if not isinstance(rooms, dict):
        return {}
    for token, rec in rooms.items():
        try:
            cursor, saved_at = int(rec["id"]), float(rec["at"])
        except (KeyError, TypeError, ValueError):
            continue
        if cursor > 0:
            out[str(token)] = (cursor, saved_at)
    return out


def save(path: Path, cursors: Cursors) -> None:
    """Write atomically; a failure is logged, never raised (cursors are best effort)."""
    now = time.time()
    rooms = {token: {"id": cursor, "at": round(saved_at, 3)}
             for token, (cursor, saved_at) in cursors.items()
             if now - saved_at < KEEP_SECONDS}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"rooms": rooms}, indent=1, sort_keys=True))
        os.replace(tmp, path)
    except OSError as e:
        logger.warning("Nextcloud Talk: could not save cursor state %s: %s", path, e)
