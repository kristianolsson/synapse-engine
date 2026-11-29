"""Tests for the in-memory Claude auth gate."""

import pytest

from services.ingestion.core import auth_gate


@pytest.fixture(autouse=True)
def reset_gate():
    auth_gate._reset_for_tests()
    yield
    auth_gate._reset_for_tests()


def test_is_auth_error_matches_prefix_only():
    assert auth_gate.is_auth_error(auth_gate.AUTH_ERROR_PREFIX + "OAuth session expired")
    assert not auth_gate.is_auth_error("Quota limit reached: resets 8pm")
    assert not auth_gate.is_auth_error("")
    assert not auth_gate.is_auth_error(None)


def test_claim_alert_once_per_block():
    assert not auth_gate.claim_alert()  # not blocked → never alert
    auth_gate.block()
    assert auth_gate.is_blocked()
    assert auth_gate.claim_alert()
    assert not auth_gate.claim_alert()
    auth_gate.block()  # re-block while blocked doesn't re-arm the alert
    assert not auth_gate.claim_alert()


def test_clear_rearms_alert():
    auth_gate.block()
    assert auth_gate.claim_alert()
    auth_gate.clear("test")
    assert not auth_gate.is_blocked()
    auth_gate.block()
    assert auth_gate.claim_alert()


def test_observe_blocks_on_claude_auth_error():
    auth_gate.observe("claude", True, auth_gate.AUTH_ERROR_PREFIX + "expired")
    assert auth_gate.is_blocked()


def test_observe_clears_on_claude_success():
    auth_gate.block()
    auth_gate.observe("claude", False, "hi")
    assert not auth_gate.is_blocked()


def test_observe_ignores_other_providers():
    auth_gate.block()
    auth_gate.observe("agy", False, "hi")
    assert auth_gate.is_blocked()
    auth_gate.clear("test")
    auth_gate.observe("agy", True, auth_gate.AUTH_ERROR_PREFIX + "x")
    assert not auth_gate.is_blocked()


def test_observe_non_auth_error_leaves_state():
    auth_gate.block()
    auth_gate.observe("claude", True, "Claude CLI timed out")
    assert auth_gate.is_blocked()
