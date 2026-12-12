import logging
import os
import subprocess
import json
import threading
from typing import Optional, List, Dict

from .. import config
from ..core.auth_gate import AUTH_ERROR_PREFIX, is_auth_error
from .claude_agent_settings import agent_settings_json
from .base import AIProvider, ProviderResult, GLOBAL_PROVIDER_LOCK

logger = logging.getLogger(__name__)

_DENIAL_SUMMARY_MAX = 200

_AUTH_TEXT_MARKERS = ("failed to authenticate",)


def _looks_like_auth_error(text: str, data: Optional[dict] = None) -> bool:
    """Structured field first (stable across CLI versions), text second
    (in case the --output-format json result omits the field)."""
    if data and data.get("error") == "authentication_failed":
        return True
    return any(m in (text or "").lower() for m in _AUTH_TEXT_MARKERS)


def _summarize_denial(d: dict) -> dict:
    """Compact, log-safe view of one CLI permission denial."""
    if not isinstance(d, dict):
        return {"tool": "unknown", "summary": ""}
    tool = d.get("tool_name") or "unknown"
    inp = d.get("tool_input") if isinstance(d.get("tool_input"), dict) else {}
    summary = inp.get("command") or inp.get("file_path") or inp.get("url") or inp.get("pattern") or ""
    return {"tool": tool, "summary": str(summary)[:_DENIAL_SUMMARY_MAX]}


class ClaudeProvider(AIProvider):
    """
    Implementation of Claude provider using the Claude Code CLI.
    """

    def _base_cmd(self) -> list[str]:
        """CLI prefix shared by the main call and the --resume fallback, so
        the permission flags can never drift between them."""
        cmd = [config.CLAUDE_CMD, "-p", "--output-format", "json"]
        if config.CLAUDE_PERMISSION_MODE == "bypass":
            cmd.append("--dangerously-skip-permissions")
        else:
            cmd.extend([
                "--permission-mode", "auto",
                "--permission-prompts", "none",
                "--settings", agent_settings_json(),
            ])
        return cmd

    def generate_response(self, prompt: str, session_id: Optional[str] = None, attachments: List[str] = [], model: Optional[str] = None, auto_retry: bool = True, cleanup_on_error: bool = False, extra_env: Optional[Dict[str, str]] = None) -> ProviderResult:
        """
        Execute the Claude CLI with the given prompt inside the vault directory.
        """
        vault_path = config.VAULT_PATH

        # Build env with the Claude CLI's directory and our custom bin in PATH
        env = os.environ.copy()
        custom_bin = config.CUSTOM_BIN_PATH
        claude_dir = os.path.dirname(config.CLAUDE_CMD)
        if claude_dir:
            env["PATH"] = custom_bin + ":" + claude_dir + ":" + env.get("PATH", "")
        else:
            env["PATH"] = custom_bin + ":" + env.get("PATH", "")
        # Disable claude.ai account connectors (Gmail, Drive, Docs, ...). The
        # agent must use the vault's own CLIs (gmail, calendar, ...) instead.
        # Must be in the process env; settings.json `env` reportedly ignores it.
        # setdefault so a .env entry can still opt back in.
        env.setdefault("ENABLE_CLAUDEAI_MCP_SERVERS", "false")
        if extra_env:
            env.update(extra_env)

        def _run_cmd(current_cmd: list[str], stdin_prompt: str = "") -> ProviderResult:
            logger.debug("Waiting for GLOBAL_PROVIDER_LOCK...")
            with GLOBAL_PROVIDER_LOCK:
                logger.debug("Acquired GLOBAL_PROVIDER_LOCK for Claude CLI.")
                try:
                    result = subprocess.run(
                        current_cmd,
                        cwd=vault_path,
                        capture_output=True,
                        text=True,
                        timeout=config.CLAUDE_TIMEOUT_SECONDS,
                        env=env,
                        input=stdin_prompt,
                    )

                    stdout = result.stdout.strip()
                    stderr = result.stderr.strip()

                    # Claude outputs clean JSON with --output-format json even on API errors (codes like 1)
                    try:
                        data = json.loads(stdout)
                    except json.JSONDecodeError:
                        data = None

                    if data is None:
                        if result.returncode != 0:
                            error_msg = stderr or stdout or f"Claude CLI exited with code {result.returncode}"
                            if _looks_like_auth_error(error_msg):
                                error_msg = AUTH_ERROR_PREFIX + error_msg
                            logger.error("Claude CLI error (code %d): %s", result.returncode, error_msg)
                            return ProviderResult(is_error=True, requires_reply=True, text=error_msg, return_code=result.returncode, provider_name="claude")

                        # Fallback for non-JSON output (e.g. fatal crashes before JSON emission)
                        if stdout:
                            logger.info("Claude CLI returned non-JSON output: %s", stdout[:200])
                            return ProviderResult(is_error=True, requires_reply=True, text=stdout, return_code=0, provider_name="claude")
                        logger.info("Claude CLI completed successfully (silent)")
                        return ProviderResult(is_error=False, requires_reply=False, text="", return_code=0, provider_name="claude")

                    response = data.get("result", "").strip()
                    returned_session_id = data.get("session_id", "")
                    is_error_flag = data.get("is_error", False)

                    # Build stats dict from Claude's usage data
                    stats = {}
                    if data.get("modelUsage"):
                        stats["modelUsage"] = data["modelUsage"]
                    if data.get("total_cost_usd") is not None:
                        stats["total_cost_usd"] = data["total_cost_usd"]
                    if data.get("duration_api_ms") is not None:
                        stats["duration_api_ms"] = data["duration_api_ms"]
                    elif data.get("duration_ms") is not None:
                        stats["duration_api_ms"] = data["duration_ms"]

                    denials = [_summarize_denial(d) for d in (data.get("permission_denials") or [])]
                    if denials:
                        stats["permission_denials"] = denials
                        for d in denials:
                            logger.warning("Claude safety check blocked %s: %s", d["tool"], d["summary"])

                    # Check for error from Claude's own is_error flag or subtype
                    if is_error_flag or data.get("subtype", "").startswith("error"):
                        error_msg = response or data.get("subtype", "Unknown Claude error")
                        # Normalize Claude quota limit messages so they match
                        # the generic keyword detection ("quota") used downstream.
                        if _looks_like_auth_error(error_msg, data):
                            error_msg = AUTH_ERROR_PREFIX + error_msg
                        elif any(s in error_msg.lower() for s in ["hit your limit", "resets"]):
                            error_msg = f"Quota limit reached: {error_msg}"
                        logger.error("Claude CLI returned API error: %s", error_msg[:200])
                        return ProviderResult(is_error=True, requires_reply=True, text=error_msg, return_code=result.returncode if result.returncode else 0, session_id=returned_session_id, stats=stats, provider_name="claude")

                    if response:
                        # Check for success signal code word
                        if response.strip() == "SYNAPSE_OK":
                            logger.info("Claude CLI completed successfully (SYNAPSE_OK)")
                            return ProviderResult(is_error=False, requires_reply=False, text="", return_code=result.returncode if result.returncode else 0, session_id=returned_session_id, stats=stats, provider_name="claude")

                        # Non-empty response = agent wants to relay something (question/answer)
                        logger.info("Claude CLI returned response: %s", response[:200])
                        return ProviderResult(is_error=False, requires_reply=True, text=response, return_code=0, session_id=returned_session_id, stats=stats, provider_name="claude")

                    # Empty response = silent success
                    logger.info("Claude CLI completed successfully (silent response)")
                    return ProviderResult(is_error=False, requires_reply=False, text="", return_code=0, session_id=returned_session_id, stats=stats, provider_name="claude")

                except subprocess.TimeoutExpired:
                    logger.error("Claude CLI timed out after %ds", config.CLAUDE_TIMEOUT_SECONDS)
                    return ProviderResult(
                        is_error=True,
                        requires_reply=True,
                        text=f"Claude CLI timed out after {config.CLAUDE_TIMEOUT_SECONDS} seconds.",
                        return_code=-1,
                        provider_name="claude",
                    )
                except FileNotFoundError:
                    logger.error("Claude CLI not found at '%s'", config.CLAUDE_CMD)
                    return ProviderResult(
                        is_error=True,
                        requires_reply=True,
                        text=f"Claude CLI not found at '{config.CLAUDE_CMD}'. Is it installed and in PATH?",
                        return_code=-1,
                        provider_name="claude",
                    )
                except Exception as e:
                    logger.error("Unexpected error piping to Claude CLI: %s", e)
                    return ProviderResult(is_error=True, requires_reply=True, text=str(e), return_code=-1, provider_name="claude")

        # Build the list of models to try
        models_to_try = []
        if model == "scheduler":
            models_to_try.append(config.CLAUDE_DEFAULT_MODEL)
        elif model == "work":
            models_to_try.append(config.CLAUDE_WORK_MODEL)
        elif model:
            models_to_try.append(model)
        else:
            # Use the configured default model (e.g. sonnet) instead of CLI default
            models_to_try.append(config.CLAUDE_DEFAULT_MODEL)

        for m in config.CLAUDE_FALLBACK_MODELS:
            if m not in models_to_try:
                models_to_try.append(m)

        if not auto_retry:
            models_to_try = models_to_try[:1]

        for attempt in range(min(config.CLAUDE_MAX_RETRIES, len(models_to_try))):
            current_model = models_to_try[attempt]

            # Build cmd for this attempt
            cmd = self._base_cmd()
            if session_id:
                cmd.extend(["--resume", session_id])
            if current_model:
                cmd.extend(["--model", current_model])
            if config.CLAUDE_MAX_BUDGET_USD:
                cmd.extend(["--max-budget-usd", config.CLAUDE_MAX_BUDGET_USD])
            # Use Claude's built-in fallback for automatic overload handling on first attempt
            if attempt == 0 and len(models_to_try) > 1:
                cmd.extend(["--fallback-model", models_to_try[1]])
            # Prompt is piped via stdin to avoid shell parsing issues (e.g. prompts starting with --)

            logger.info("Piping prompt to Claude CLI (vault=%s, session_id=%s, model=%s)",
                        vault_path, session_id or "none", current_model or "default")
            logger.debug("Prompt:\n%s", prompt)

            res = _run_cmd(cmd, stdin_prompt=prompt)

            # Automatic Fallback: If we tried to --resume and it failed due to a session-specific error,
            # strip the --resume flag and try once more.
            # Do NOT drop the session for transient API errors — those should go to model fallback.
            if session_id and res.is_error and not is_auth_error(res.text) and "--resume" in " ".join(cmd):
                is_transient = any(s in res.text.lower() for s in ["overloaded", "rate limit", "capacity", "529"])
                if not is_transient:
                    logger.warning("Claude CLI failed with --resume (session issue). Retrying as a fresh session...")
                    fallback_cmd = self._base_cmd()
                    if current_model:
                        fallback_cmd.extend(["--model", current_model])
                    if config.CLAUDE_MAX_BUDGET_USD:
                        fallback_cmd.extend(["--max-budget-usd", config.CLAUDE_MAX_BUDGET_USD])
                    res = _run_cmd(fallback_cmd, stdin_prompt=prompt)

            if not res.is_error:
                if attempt > 0 and res.requires_reply and res.text:
                    res.text = f"\u26a0\ufe0f Processed using fallback model ({current_model or 'default'}) due to capacity limits.\n\n{res.text}"
                return res

            if is_auth_error(res.text):
                logger.error("Claude auth failed — not retrying: %s", res.text[:200])
                return res

            # Log error and prepare for next retry if applicable
            logger.warning("Attempt %d failed using model %s: %s", attempt + 1, current_model or "default", res.text[:200])

            # On the final attempt, return the error
            if attempt == min(config.CLAUDE_MAX_RETRIES, len(models_to_try)) - 1:
                return res

            # If cleanup is requested, log it (Claude has no session deletion, but clear our tracking)
            if cleanup_on_error and res.session_id:
                logger.info("Cleanup requested for session %s (no-op for Claude)", res.session_id)

        return res

    def cleanup_session(self, session_id: str) -> None:
        """
        Claude CLI does not support session deletion. No-op.
        """
        if not session_id:
            return
        logger.debug("cleanup_session called for Claude (no-op): %s", session_id)
