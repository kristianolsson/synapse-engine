"""In-memory gate tracking whether the Claude CLI's OAuth login is dead.

Set when a Claude call fails with an auth error, cleared by the next
successful Claude call or a successful /update-claude-auth login. Scheduled
work still makes one (instant, zero-token) attempt per task while blocked —
the gate only dedupes the re-auth alert and skips the AI failure-logger —
so credentials fixed by any means (button, slash command, SSH bootstrap)
clear it on the next run and it can't get stuck. In-memory only: the
listener and scheduler share one process (main.py), and a restart simply
starts unblocked.
"""

import logging
import threading

logger = logging.getLogger(__name__)

AUTH_ERROR_PREFIX = "Claude authentication failed: "

_lock = threading.Lock()
_blocked = False
_alert_sent = False


def is_auth_error(text) -> bool:
    return bool(text) and text.startswith(AUTH_ERROR_PREFIX)


def block() -> None:
    global _blocked
    with _lock:
        if not _blocked:
            logger.warning("Claude auth gate: BLOCKED (OAuth login needs re-auth)")
        _blocked = True


def clear(reason: str) -> None:
    global _blocked, _alert_sent
    with _lock:
        if _blocked:
            logger.info("Claude auth gate: cleared (%s)", reason)
        _blocked = False
        _alert_sent = False


def is_blocked() -> bool:
    with _lock:
        return _blocked


def claim_alert() -> bool:
    """True exactly once per blocked period — the caller that gets True
    sends the re-auth alert."""
    global _alert_sent
    with _lock:
        if not _blocked or _alert_sent:
            return False
        _alert_sent = True
        return True


def observe(provider_name: str, is_error: bool, text: str) -> None:
    """Update the gate from one provider result. Only Claude results count."""
    if provider_name != "claude":
        return
    if not is_error:
        clear("successful Claude call")
    elif is_auth_error(text):
        block()


def _reset_for_tests() -> None:
    global _blocked, _alert_sent
    with _lock:
        _blocked = False
        _alert_sent = False
