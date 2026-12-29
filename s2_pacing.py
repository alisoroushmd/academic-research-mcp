"""Pace Semantic Scholar requests: one a second, whichever process sends them.

Semantic Scholar allows one request per second for an API key, counted across
all endpoints. zotero-mcp and academic-research-mcp can share a key, and the
desktop app and the CLI each start their own copies, so the next free slot is
kept in a small file that every process reads. The two servers have no common
package: keep the copy of this module in each repository identical.
"""

import asyncio
import logging
import threading
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: pace within this process only
    fcntl = None

logger = logging.getLogger(__name__)

HOST = "api.semanticscholar.org"
#: Seconds between requests. Slightly over one, so network jitter cannot put
#: two requests in the same second at the other end.
INTERVAL = 1.1
SLOT_FILE = Path.home() / ".cache" / "semantic-scholar" / "next-request"
# A slot further off than this means the clock moved, not that a queue formed.
_MAX_QUEUE = 120.0

_lock = threading.Lock()
_next_free = 0.0


def _claim(next_free: float) -> tuple[float, float]:
    """Return the wait before the next free slot and when the one after opens."""
    now = time.time()
    start = next_free if now < next_free < now + _MAX_QUEUE else now
    return start - now, start + INTERVAL


def reserve() -> float:
    """Claim the next free slot and return the seconds to wait for it."""
    global _next_free
    with _lock:
        try:
            SLOT_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(SLOT_FILE, "a+", encoding="ascii") as f:
                if fcntl:
                    fcntl.flock(f, fcntl.LOCK_EX)  # released when the file closes
                f.seek(0)
                try:
                    shared = float(f.read())
                except ValueError:  # new or damaged file
                    shared = 0.0
                wait, _next_free = _claim(max(_next_free, shared))
                f.truncate(0)
                f.write(repr(_next_free))
        except OSError as exc:
            logger.warning("Cannot share the Semantic Scholar rate limit: %s", exc)
            wait, _next_free = _claim(_next_free)
    return wait


def pace() -> None:
    """Block until this process may send a Semantic Scholar request."""
    wait = reserve()
    if wait > 0:
        time.sleep(wait)


async def async_pace() -> None:
    """Wait, without blocking the event loop, until a request may be sent."""
    wait = reserve()
    if wait > 0:
        await asyncio.sleep(wait)
