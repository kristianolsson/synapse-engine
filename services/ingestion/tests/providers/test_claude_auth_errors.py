"""ClaudeProvider auth-failure detection: one attempt, normalized prefix."""

import json
from unittest.mock import patch, MagicMock

import pytest

from services.ingestion.core.auth_gate import AUTH_ERROR_PREFIX
from services.ingestion.providers.claude import ClaudeProvider

AUTH_MSG = "Failed to authenticate: OAuth session expired and could not be refreshed"


@pytest.fixture
def mock_config():
    with patch("services.ingestion.providers.claude.config") as m:
        m.CLAUDE_CMD = "claude"
        m.VAULT_PATH = "/tmp/vault"
        m.CUSTOM_BIN_PATH = "/tmp/bin"
        m.CLAUDE_DEFAULT_MODEL = "sonnet"
        m.CLAUDE_WORK_MODEL = "opus"
        m.CLAUDE_FALLBACK_MODELS = ["opus", "haiku"]
        m.CLAUDE_MAX_RETRIES = 3
        m.CLAUDE_TIMEOUT_SECONDS = 60
        m.CLAUDE_MAX_BUDGET_USD = None
        m.CLAUDE_PERMISSION_MODE = "auto"
        yield m


def _proc(stdout, returncode=1, stderr=""):
    p = MagicMock()
    p.stdout, p.stderr, p.returncode = stdout, stderr, returncode
    return p


@pytest.mark.parametrize("payload", [
    {"is_error": True, "result": AUTH_MSG, "error": "authentication_failed", "session_id": "s1"},
    {"is_error": True, "result": AUTH_MSG, "session_id": "s1"},  # no structured field
])
@patch("services.ingestion.providers.claude.subprocess.run")
def test_auth_error_json_single_attempt(mock_run, payload, mock_config):
    mock_run.return_value = _proc(json.dumps(payload))
    res = ClaudeProvider().generate_response("hi", session_id="prev-session")
    assert res.is_error
    assert res.text.startswith(AUTH_ERROR_PREFIX)
    assert AUTH_MSG in res.text
    assert mock_run.call_count == 1  # no model fallback, no --resume retry


@patch("services.ingestion.providers.claude.subprocess.run")
def test_auth_error_non_json_stderr(mock_run, mock_config):
    mock_run.return_value = _proc("", returncode=1, stderr=AUTH_MSG)
    res = ClaudeProvider().generate_response("hi")
    assert res.text.startswith(AUTH_ERROR_PREFIX)
    assert mock_run.call_count == 1


@patch("services.ingestion.providers.claude.subprocess.run")
def test_non_auth_error_still_retries(mock_run, mock_config):
    mock_run.return_value = _proc(json.dumps({"is_error": True, "result": "Overloaded", "session_id": "s1"}))
    ClaudeProvider().generate_response("hi")
    assert mock_run.call_count == 3


@patch("services.ingestion.providers.claude.subprocess.run")
def test_auth_error_structured_field_only(mock_run, mock_config):
    payload = {"is_error": True, "result": "Something unrelated", "error": "authentication_failed", "session_id": "s1"}
    mock_run.return_value = _proc(json.dumps(payload))
    res = ClaudeProvider().generate_response("hi")
    assert res.text.startswith(AUTH_ERROR_PREFIX)
    assert mock_run.call_count == 1


@patch("services.ingestion.providers.claude.subprocess.run")
def test_quota_error_not_classified_as_auth(mock_run, mock_config):
    payload = {"is_error": True, "result": "You've hit your limit · resets 8pm", "session_id": "s1"}
    mock_run.return_value = _proc(json.dumps(payload))
    res = ClaudeProvider().generate_response("hi")
    assert res.text.startswith("Quota limit reached: ")
    assert not res.text.startswith(AUTH_ERROR_PREFIX)
