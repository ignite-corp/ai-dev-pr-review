#!/usr/bin/env python3
"""Hourly reviewer quota check: probe, restore early, report (AT-3851).

A review that runs out of subscription quota moves Claude or Codex onto its
API key until CLAUDE_FORCE_API_UNTIL / CODEX_FORCE_API_UNTIL. The restore
used to wait for that time even when the quota had already been reset: on
2026-11-30 Codex reviews kept using the API key for about four hours after
the owner's reset. This check sends one minimal request on the subscription
credential while a window is open, and on success deletes the window the
way the existing restores do, flag first, re-reading UNTIL before each
delete. A failed probe changes nothing: failing is not evidence either way.

Per reviewer:

- Claude: probed only while CLAUDE_FORCE_API=true and UNTIL is a future
  epoch inside the seven-day bound. FORCE with no UNTIL is an operator's
  manual pin and is left alone. Any other state goes to
  switch_claude_auth.restore_if_due unchanged, which restores a window
  that has passed without probing. With OAuth token 2 (AT-4839) the
  window still records token 1 as out, so only token 1's probe restores
  it: callers with token 2 start on token 2 inside it, and token 2 is
  probed only under PROBE_ALL. Token 1 succeeding also deletes
  CLAUDE_OAUTH_PRIMARY_UNTIL if it still holds the value the probe job
  read (a record a review wrote after the probe is kept), which
  is otherwise deleted once it has passed (switch_claude_auth.
  restore_primary) and never probed on alone: reviews are on token 2
  then, which bills nothing, and a probe would spend its quota.
- Codex: probed only while UNTIL is a future epoch (the expiry is
  authoritative, as in codex_review_auth). Unlike Claude there is no upper
  bound and no manual pin: Codex state is only ever written by the review's
  quota fallback, so any future UNTIL, however far ahead, is cleared once a
  probe succeeds. Any other state goes to codex_review_auth.restore
  unchanged.
- Gemini: one request, reported only. 402 and the spend-cap 429 are named
  and fail the run, so a scheduled run turns red.
- Copilot: the premium_interactions bucket the review's preflight reads,
  through the same SDK call; no request is spent. Reported only.

PROBE_ALL=true (a dispatch input) is report only: Claude and Codex are
probed whatever their state, and nothing is restored or written. A run
without it is what restores.

Two jobs, so no CLI shares a job with the org-variable write token
(reviewer-quota-check.yml). `probe` runs the CLIs with the four reviewer
credentials and no App key; it reads the window from the `vars` context and
hands its results on as one job output, which carries only fixed codes,
integer-built details and the UNTIL each probe ran under. `restore` holds the
write token, runs no CLI, refuses results that do not match those fixed
forms, re-reads the state, and restores on a probe only while UNTIL still
holds the value that probe ran under. A window opened or renewed after the
probe is kept: the probe is no evidence about it. With no usable results
(the probe job failed), a window that has passed is still restored.

A Claude restore that stops is reported, and the run stays green, as the
Claude restore always has been: switch_claude_auth logs and never fails.
A Codex control-plane failure fails the run, as codex-auth-restore did.

PUBLIC-repo log policy: the summary and the log carry reviewer names, fixed
status strings, fixed or `http_<int>` / `exit_<int>` codes and integer
counts. No provider text, and no credential, is ever printed.

Usage: python3 reviewer_quota_check.py probe|restore
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import codex_review_auth as codex_auth
import switch_claude_auth as sca
from github_pr_support import is_json_object, object_field

# The CLI the Claude review runs: the one the Agent SDK of the pinned
# claude-code-action bundles (test_reviewer_quota_check.py holds the pair).
CLAUDE_CODE_VERSION = "2.1.316"
PROBE_PROMPT = "Reply with the single word OK."
PROBE_TIMEOUT_SEC = 180

RESTORED_PROBE = "restored: probe ok"
RESTORED_DUE = "restored: window passed"
KEPT_PROBE_FAILED = "kept: probe failed"
RESTORE_STOPPED = "kept: restore stopped"
KEPT_NOT_PROBED = "kept: not probed"
KEPT_MANUAL_PIN = "kept: manual pin"
NOT_FORCED = "not forced"
NOT_DUE = "not due"
PROBE_OK = "probe ok"
PROBE_FAILED = "probe failed"
NOT_EVALUATED = "not evaluated"
UNKNOWN_PATH = "unknown"
QUOTA_OK = "ok"
QUOTA_USED_UP = "used up"
REQUEST_FAILED = "failed"

STATUSES = frozenset(
    {
        RESTORED_PROBE,
        RESTORED_DUE,
        KEPT_PROBE_FAILED,
        RESTORE_STOPPED,
        KEPT_NOT_PROBED,
        KEPT_MANUAL_PIN,
        NOT_FORCED,
        NOT_DUE,
        PROBE_OK,
        PROBE_FAILED,
        NOT_EVALUATED,
        QUOTA_OK,
        QUOTA_USED_UP,
        REQUEST_FAILED,
    }
)
PATHS = frozenset(
    {"oauth", "api-key", "access-token", "subscription", UNKNOWN_PATH, "-"}
)

# A probe the restore job has no result for, or one of a different window.
NOT_PROBED = "not_probed"
WINDOW_CHANGED = "window_changed"
PROBE_JOB_FAILED = "probe_job_failed"

# Gemini outcomes that need an owner: billing, not a passing rate limit.
GEMINI_NOTIFY = frozenset({"http_402_payment_required", "http_429_spend_cap"})
# The spend-cap 429 has no structured field we have measured; the texts
# reported for it read "...exceeded its monthly spending cap". Matched, never
# printed.
_SPEND_CAP_TEXT = "spending cap"

_CODE_RE = re.compile(r"[a-z0-9_]{1,64}")
# Details are built from fixed words and integers only: "tokens in=362
# out=4", "premium remaining 5 of 300 (2%)". Lower-case words with no digits
# inside them, so a credential cannot pass as one.
_DETAIL_WORD = r"(?:[a-z]+(?:=[0-9]+)?|[0-9]+|\([0-9]+%\))"
_DETAIL_RE = re.compile(rf"-|(?=.{{1,80}}$){_DETAIL_WORD}(?: {_DETAIL_WORD})*")
_UNTIL_RE = re.compile(r"[0-9]{1,12}")
# Well above what four fixed-form rows take; anything longer is refused.
_RESULTS_MAX_CHARS = 2048


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    code: str = "-"
    detail: str = "-"


@dataclass(frozen=True)
class Row:
    reviewer: str
    path: str
    status: str
    code: str = "-"
    detail: str = "-"

    def __post_init__(self) -> None:
        # Only fixed identifiers and integer-built details may be printed.
        if self.code != "-" and not _CODE_RE.fullmatch(self.code):
            raise ValueError("row code is not a fixed identifier")
        if not _DETAIL_RE.fullmatch(self.detail):
            raise ValueError("row detail is not a fixed form")


@dataclass(frozen=True)
class Probes:
    claude: Callable[[str, str], ProbeResult]
    codex: Callable[[str, str, float], ProbeResult]
    gemini: Callable[[str, str], ProbeResult]
    copilot: Callable[[str, str], Row]


@dataclass(frozen=True)
class Probed:
    """A probe result and the UNTIL it ran under ("" when none)."""

    result: ProbeResult
    until: str


@dataclass(frozen=True)
class ProbeReport:
    """What the probe job hands the restore job. `claude_2` is OAuth token
    2's probe (AT-4839), None when token 2 was not passed or not probed."""

    claude: Probed | None
    codex: Probed | None
    gemini: Row
    copilot: Row
    claude_2: Probed | None = None
    # CLAUDE_OAUTH_PRIMARY_UNTIL when token 1 was probed ("" for none, or
    # not an epoch): only that record may be cleared on the probe.
    claude_primary: str = ""


def _int(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def _http_status(value: object) -> bool:
    return type(value) is int and 100 <= value <= 599


def _exit_code(returncode: int) -> str:
    """subprocess reports a process killed by signal N as -N."""
    return f"signal_{-returncode}" if returncode < 0 else f"exit_{returncode}"


def _kept(result: ProbeResult) -> str:
    if result.code in (NOT_PROBED, WINDOW_CHANGED):
        return KEPT_NOT_PROBED
    return KEPT_PROBE_FAILED


# --- Claude ------------------------------------------------------------------


def check_claude(
    corp_token: str,
    probe: Callable[[str | None], ProbeResult],
    *,
    probe_all: bool,
    now: float,
) -> Row:
    """Token 1's row and the CLAUDE_FORCE_API window. The window records
    token 1 as out, so only token 1's probe restores it: callers with OAuth
    token 2 already start on token 2 inside it (AT-4839)."""
    force, raw = sca.auth_state(corp_token)
    if probe_all:
        result = probe(raw)
        status = PROBE_OK if result.ok else PROBE_FAILED
        path = "api-key" if sca.forces_api(force, raw, now) else "oauth"
        return Row("Claude", path, status, result.code, result.detail)
    if force == "true" and raw is None:
        return Row("Claude", "api-key", KEPT_MANUAL_PIN)
    if sca.open_window(force, raw, now):
        result = probe(raw)
        if not result.ok:
            return Row("Claude", "api-key", _kept(result), result.code, result.detail)
        outcome = sca.restore_if_due(corp_token, confirmed_until=raw)
        done = outcome == sca.RESTORE_DONE
        status = RESTORED_PROBE if done else RESTORE_STOPPED
        # From the outcome, not a re-read: a read failing after the deletes
        # must not report a restore that happened as not evaluated. A restore
        # that stopped may have deleted FORCE already, so its path is unknown.
        path = "oauth" if done else UNKNOWN_PATH
        return Row("Claude", path, status, "-", result.detail)
    outcome = sca.restore_if_due(corp_token)
    if outcome == sca.RESTORE_ABSENT and raw is not None:
        # restore_if_due reads a failed GET as absent, but a window was read
        # above: the state is unknown, not gone.
        outcome = sca.RESTORE_STOPPED
    status = {
        sca.RESTORE_DONE: RESTORED_DUE,
        sca.RESTORE_STOPPED: RESTORE_STOPPED,
        sca.RESTORE_NOT_DUE: NOT_DUE,
        sca.RESTORE_ABSENT: NOT_FORCED,
    }[outcome]
    if outcome == sca.RESTORE_DONE:
        path = "oauth"
    elif outcome == sca.RESTORE_STOPPED:
        path = UNKNOWN_PATH
    else:
        # Nothing was deleted, so the state read above still holds.
        path = "api-key" if sca.forces_api(force, raw, now) else "oauth"
    return Row("Claude", path, status)


def claude_probe_result(returncode: int, stdout: str) -> ProbeResult:
    """Read `claude -p --output-format json`: one result object."""
    try:
        parsed: object = json.loads(stdout)
    except ValueError:
        parsed = None
    if not is_json_object(parsed) or parsed.get("type") != "result":
        return ProbeResult(ok=False, code="unreadable_output")
    result = parsed
    if returncode == 0 and result.get("is_error") is False:
        usage = object_field(result, "usage")
        tokens_in = sum(
            _int(usage.get(key))
            for key in (
                "input_tokens",
                "cache_creation_input_tokens",
                "cache_read_input_tokens",
            )
        )
        tokens_out = _int(usage.get("output_tokens"))
        return ProbeResult(ok=True, detail=f"tokens in={tokens_in} out={tokens_out}")
    text = result.get("result")
    if isinstance(text, str) and sca.is_usage_limit_text(text):
        return ProbeResult(ok=False, code="usage_limit")
    status = result.get("api_error_status")
    if _http_status(status):
        return ProbeResult(ok=False, code=f"http_{status}")
    return ProbeResult(ok=False, code=_exit_code(returncode))


def probe_claude(token: str, model: str) -> ProbeResult:
    """One tool-less request through the review's own CLI on the OAuth token."""
    if not token:
        return ProbeResult(ok=False, code="no_credential")
    cli = shutil.which("claude")
    if cli is None:
        return ProbeResult(ok=False, code="cli_missing")
    with tempfile.TemporaryDirectory() as root:
        home = Path(root, "home")
        work = Path(root, "work")
        home.mkdir()
        work.mkdir()
        # The OAuth token alone: ANTHROPIC_API_KEY would take precedence and
        # probe the wrong path.
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_OAUTH_TOKEN": token,
        }
        args = [
            cli,
            "-p",
            "--model",
            model,
            "--tools",
            "",
            "--system-prompt",
            PROBE_PROMPT,
            "--output-format",
            "json",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--disable-slash-commands",
            PROBE_PROMPT,
        ]
        try:
            done = subprocess.run(
                args,
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT_SEC,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return ProbeResult(ok=False, code="timeout")
        except OSError:
            return ProbeResult(ok=False, code="cli_failed")
        return claude_probe_result(done.returncode, done.stdout)


# --- Codex -------------------------------------------------------------------


def check_codex(
    store: codex_auth.Variables,
    probe: Callable[[str | None], ProbeResult],
    *,
    probe_all: bool,
    now: float,
) -> Row:
    """Raises codex_auth.ControlPlaneError, as the scheduled restore did."""
    raw = store.get(codex_auth.UNTIL)
    if probe_all:
        result = probe(raw)
        status = PROBE_OK if result.ok else PROBE_FAILED
        path = "api-key" if codex_auth.api_override(store, now) else "access-token"
        return Row("Codex", path, status, result.code, result.detail)
    if codex_auth.api_override(store, now):
        result = probe(raw)
        if not result.ok:
            return Row("Codex", "api-key", _kept(result), result.code, result.detail)
        # restore raises rather than return False on a changed window.
        restored = codex_auth.restore(store, now, confirmed_until=raw)
        status = RESTORED_PROBE if restored else RESTORE_STOPPED
        path = "access-token" if restored else "api-key"
        return Row("Codex", path, status, "-", result.detail)
    restored = codex_auth.restore(store, now)
    return Row("Codex", "access-token", RESTORED_DUE if restored else NOT_FORCED)


def codex_probe_result(returncode: int, events: Path, now: float) -> ProbeResult:
    completed: dict[str, Any] | None = None
    try:
        lines = events.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        lines = []
    for line in lines:
        try:
            event: object = json.loads(line)
        except ValueError:
            continue
        if is_json_object(event) and event.get("type") == "turn.completed":
            completed = event
    if returncode == 0 and completed is not None:
        usage = object_field(completed, "usage")
        return ProbeResult(
            ok=True,
            detail=(
                f"tokens in={_int(usage.get('input_tokens'))}"
                f" cached={_int(usage.get('cached_input_tokens'))}"
                f" out={_int(usage.get('output_tokens'))}"
            ),
        )
    if codex_auth.quota_until(events, returncode, now) is not None:
        return ProbeResult(ok=False, code="usage_limit")
    return ProbeResult(ok=False, code=_exit_code(returncode))


def probe_codex(token: str, model: str, now: float) -> ProbeResult:
    """One `codex exec` turn, the review's CLI and model, on the access token."""
    if not token:
        return ProbeResult(ok=False, code="no_credential")
    cli = shutil.which("codex")
    if cli is None:
        return ProbeResult(ok=False, code="cli_missing")
    with tempfile.TemporaryDirectory() as root:
        codex_home = Path(root, "codex")
        home = Path(root, "home")
        work = Path(root, "work")
        home.mkdir()
        work.mkdir()
        try:
            codex_auth.login_access_token(token, codex_home)
        except (ValueError, OSError):
            return ProbeResult(ok=False, code="login_failed")
        # The stored login authenticates the run; no credential is inherited.
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "CODEX_HOME": str(codex_home),
            "LANG": "C.UTF-8",
            "TZ": "UTC",
        }
        args = [
            cli,
            "exec",
            "--skip-git-repo-check",
            "--ephemeral",
            "--sandbox",
            "read-only",
            "-c",
            'cli_auth_credentials_store="file"',
            "--model",
            model,
            "--json",
            PROBE_PROMPT,
        ]
        try:
            done = subprocess.run(
                args,
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT_SEC,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return ProbeResult(ok=False, code="timeout")
        except OSError:
            return ProbeResult(ok=False, code="cli_failed")
        events = Path(root, "events.jsonl")
        events.write_text(done.stdout, encoding="utf-8")
        return codex_probe_result(done.returncode, events, now)


# --- Gemini ------------------------------------------------------------------


def gemini_error_code(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    if not _http_status(code):
        return "request_failed"
    if code == 402:
        return "http_402_payment_required"
    if code == 429:
        message = getattr(exc, "message", None)
        if isinstance(message, str) and _SPEND_CAP_TEXT in message.lower():
            return "http_429_spend_cap"
        return "http_429_resource_exhausted"
    return f"http_{code}"


def probe_gemini(key: str, model: str) -> ProbeResult:
    """One generate_content call capped at one output token."""
    if not key:
        return ProbeResult(ok=False, code="no_credential")
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=key)
        response = client.models.generate_content(  # pyright: ignore[reportUnknownMemberType]
            model=model,
            contents=PROBE_PROMPT,
            config=types.GenerateContentConfig(max_output_tokens=1),
        )
    except Exception as exc:  # noqa: BLE001 -- every failure becomes a code
        return ProbeResult(ok=False, code=gemini_error_code(exc))
    usage = getattr(response, "usage_metadata", None)
    return ProbeResult(
        ok=True,
        detail=(
            f"tokens in={_int(getattr(usage, 'prompt_token_count', None))}"
            f" out={_int(getattr(usage, 'candidates_token_count', None))}"
            f" thinking={_int(getattr(usage, 'thoughts_token_count', None))}"
        ),
    )


# --- Copilot -----------------------------------------------------------------


def copilot_row(snapshot: Any) -> Row:
    """The premium_interactions bucket, judged by the review's own rules."""
    if snapshot is None:
        return Row("Copilot", "subscription", NOT_EVALUATED, "no_premium_bucket")
    import review_copilot

    try:
        review_copilot.check_quota_snapshot(snapshot)
    except review_copilot.ReviewFailure as failure:
        code = str(failure)
        if code != "included_quota_unavailable":
            return Row("Copilot", "subscription", NOT_EVALUATED, "quota_unverifiable")
        # Well formed, so the counts below are finite numbers.
        return Row("Copilot", "subscription", QUOTA_USED_UP, code, _premium(snapshot))
    if getattr(snapshot, "is_unlimited_entitlement", False) is True:
        return Row("Copilot", "subscription", QUOTA_OK, "-", "premium unlimited")
    return Row("Copilot", "subscription", QUOTA_OK, "-", _premium(snapshot))


def _premium(snapshot: Any) -> str:
    entitlement = int(snapshot.entitlement_requests)
    used = int(snapshot.used_requests)
    percent = int(snapshot.remaining_percentage)
    remaining = max(entitlement - used, 0)
    return f"premium remaining {remaining} of {entitlement} ({percent}%)"


async def _copilot_snapshot(token: str, cli: str) -> Any:
    import review_copilot
    from copilot import CopilotClient, RuntimeConnection
    from copilot.generated.rpc import AccountGetQuotaRequest

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        env = review_copilot.isolated_env(root)
        await review_copilot.verify_cli(cli, root, env)
        client = CopilotClient(
            connection=RuntimeConnection.for_stdio(path=cli),
            mode="empty",
            github_token=token,
            use_logged_in_user=False,
            base_directory=str(root / "copilot"),
            working_directory=str(root / "work"),
            env=env,
            log_level="error",
        )
        timeout = review_copilot.CONTROL_TIMEOUT
        try:
            await asyncio.wait_for(client.start(), timeout)
            auth = await asyncio.wait_for(client.get_auth_status(), timeout)
            if not auth.isAuthenticated:
                raise review_copilot.ReviewFailure("authentication_failed")
            result = await client.rpc.account.get_quota(
                AccountGetQuotaRequest(git_hub_token=token), timeout=timeout
            )
            return result.quota_snapshots.get("premium_interactions")
        finally:
            try:
                await asyncio.wait_for(client.stop(), timeout)
            except Exception:  # noqa: BLE001 -- cleanup must not mask the read
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(client.force_stop(), timeout)


def read_copilot(token: str, cli: str) -> Row:
    """Read the quota; the service is asked for no completion."""
    if not cli:
        return Row("Copilot", "subscription", NOT_EVALUATED, "cli_missing")
    try:
        import review_copilot
    except ImportError:
        return Row("Copilot", "subscription", NOT_EVALUATED, "quota_read_failed")
    try:
        snapshot = asyncio.run(_copilot_snapshot(token, cli))
    except review_copilot.ReviewFailure as failure:
        code = str(failure)
        if not _CODE_RE.fullmatch(code):
            code = "quota_read_failed"
        return Row("Copilot", "subscription", NOT_EVALUATED, code)
    except Exception:  # noqa: BLE001 -- every failure becomes a code
        return Row("Copilot", "subscription", NOT_EVALUATED, "quota_read_failed")
    try:
        return copilot_row(snapshot)
    except (TypeError, ValueError, OverflowError):
        # A shape the review's checks did not foresee; one row, not the run.
        return Row("Copilot", "subscription", NOT_EVALUATED, "quota_unverifiable")


# --- Report ------------------------------------------------------------------


def render(rows: list[Row]) -> str:
    lines = [
        "## Reviewer quota check",
        "",
        "| Reviewer | Path in use | Status | Error code | Detail |",
        "|---|---|---|---|---|",
    ]
    lines += [
        f"| {r.reviewer} | {r.path} | {r.status} | {r.code} | {r.detail} |"
        for r in rows
    ]
    return "\n".join(lines) + "\n"


class _VarsSnapshot:
    """The `vars` context's copy of the Codex window, read only."""

    def __init__(self, until: str | None) -> None:
        self.until = until

    def get(self, name: str) -> str | None:
        return self.until if name == codex_auth.UNTIL else None

    def set(self, name: str, value: str) -> None:
        raise codex_auth.ControlPlaneError("the probe job writes nothing")

    def delete(self, name: str) -> None:
        raise codex_auth.ControlPlaneError("the probe job writes nothing")


def _var(env: Mapping[str, str], name: str) -> str | None:
    # The vars context gives "" for a variable that does not exist.
    return env.get(name) or None


def _probed(result: ProbeResult, until: str | None) -> Probed:
    return Probed(result, until if until and _UNTIL_RE.fullmatch(until) else "")


def probe_phase(probes: Probes, env: Mapping[str, str], now: float) -> ProbeReport:
    """The probe job: no control-plane token, the window from `vars`."""
    probe_all = env.get("PROBE_ALL", "").lower() == "true"

    claude: Probed | None = None
    claude_2: Probed | None = None
    claude_primary = ""
    force, until = _var(env, "CLAUDE_FORCE_API"), _var(env, "CLAUDE_FORCE_API_UNTIL")
    if probe_all or sca.open_window(force, until, now):
        primary = env.get("CLAUDE_OAUTH_PRIMARY_UNTIL", "")
        claude_primary = primary if _UNTIL_RE.fullmatch(primary) else ""
        token = env.get("CLAUDE_CODE_OAUTH_TOKEN", "")
        claude = _probed(probes.claude(token, env.get("CLAUDE_MODEL", "")), until)
        # Token 2 (AT-4839) only under probe_all, and only when it was
        # passed: no restore reads its result, so outside a report run a
        # probe would spend its quota for nothing.
        token_2 = env.get("CLAUDE_CODE_OAUTH_TOKEN_2", "")
        if token_2 and probe_all:
            result_2 = probes.claude(token_2, env.get("CLAUDE_MODEL", ""))
            claude_2 = _probed(result_2, until)

    codex: Probed | None = None
    codex_until = _var(env, "CODEX_FORCE_API_UNTIL")
    if probe_all or codex_auth.api_override(_VarsSnapshot(codex_until), now):
        token = env.get("CODEX_ACCESS_TOKEN", "")
        result = probes.codex(token, env.get("CODEX_MODEL", ""), now)
        codex = _probed(result, codex_until)

    gemini_key = env.get("GOOGLE_AI_API_KEY", "")
    if gemini_key:
        result = probes.gemini(gemini_key, env.get("GEMINI_MODEL", ""))
        status = QUOTA_OK if result.ok else REQUEST_FAILED
        gemini = Row("Gemini", "api-key", status, result.code, result.detail)
    else:
        gemini = Row("Gemini", "api-key", NOT_EVALUATED, "no_credential")

    copilot_token = env.get("COPILOT_GITHUB_TOKEN", "")
    if copilot_token:
        copilot = probes.copilot(copilot_token, env.get("COPILOT_CLI_PATH", ""))
    else:
        copilot = Row("Copilot", "subscription", NOT_EVALUATED, "no_credential")
    return ProbeReport(claude, codex, gemini, copilot, claude_2, claude_primary)


def _encode_probed(probed: Probed | None) -> dict[str, Any] | None:
    if probed is None:
        return None
    return {
        "ok": probed.result.ok,
        "code": probed.result.code,
        "detail": probed.result.detail,
        "until": probed.until,
    }


def _encode_row(row: Row) -> dict[str, str]:
    return {
        "reviewer": row.reviewer,
        "path": row.path,
        "status": row.status,
        "code": row.code,
        "detail": row.detail,
    }


def encode_report(report: ProbeReport) -> str:
    return json.dumps(
        {
            "claude": _encode_probed(report.claude),
            "codex": _encode_probed(report.codex),
            "gemini": _encode_row(report.gemini),
            "copilot": _encode_row(report.copilot),
            "claude_2": _encode_probed(report.claude_2),
            "claude_primary": report.claude_primary,
        },
        separators=(",", ":"),
    )


def _str_field(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{key} is not a string")
    return value


def _decode_probed(value: object) -> Probed | None:
    if value is None:
        return None
    if not is_json_object(value) or set(value) != {"ok", "code", "detail", "until"}:
        raise ValueError("probe record has the wrong shape")
    ok = value["ok"]
    if not isinstance(ok, bool):
        raise ValueError("ok is not a boolean")
    code = _str_field(value, "code")
    detail = _str_field(value, "detail")
    until = _str_field(value, "until")
    if code != "-" and not _CODE_RE.fullmatch(code):
        raise ValueError("probe code is not a fixed identifier")
    if not _DETAIL_RE.fullmatch(detail):
        raise ValueError("probe detail is not a fixed form")
    if until and not _UNTIL_RE.fullmatch(until):
        raise ValueError("until is not an epoch")
    return Probed(ProbeResult(ok, code, detail), until)


def _decode_row(value: object, reviewer: str) -> Row:
    keys = {"reviewer", "path", "status", "code", "detail"}
    if not is_json_object(value) or set(value) != keys:
        raise ValueError("row has the wrong shape")
    if _str_field(value, "reviewer") != reviewer:
        raise ValueError("row is for another reviewer")
    path = _str_field(value, "path")
    status = _str_field(value, "status")
    if path not in PATHS or status not in STATUSES:
        raise ValueError("row path or status is not a fixed value")
    # Row checks the code and the detail.
    return Row(
        reviewer, path, status, _str_field(value, "code"), _str_field(value, "detail")
    )


def decode_report(text: str) -> ProbeReport:
    """The probe job's output, refused unless every field is a fixed form."""
    if len(text) > _RESULTS_MAX_CHARS:
        raise ValueError("probe results are too long")
    data: object = json.loads(text)  # ValueError on anything but JSON
    if not is_json_object(data) or set(data) != {
        "claude",
        "codex",
        "gemini",
        "copilot",
        "claude_2",
        "claude_primary",
    }:
        raise ValueError("probe results have the wrong shape")
    claude_primary = _str_field(data, "claude_primary")
    if claude_primary and not _UNTIL_RE.fullmatch(claude_primary):
        raise ValueError("claude_primary is not an epoch")
    return ProbeReport(
        _decode_probed(data["claude"]),
        _decode_probed(data["codex"]),
        _decode_row(data["gemini"], "Gemini"),
        _decode_row(data["copilot"], "Copilot"),
        _decode_probed(data["claude_2"]),
        claude_primary,
    )


def write_output(report: ProbeReport, env: Mapping[str, str]) -> None:
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        stream.write(f"results={encode_report(report)}\n")


def recorded(
    probed: Probed | None, *, probe_all: bool
) -> Callable[[str | None], ProbeResult]:
    """The restore job's probe: the probe job's result, for its own window."""

    def lookup(until: str | None) -> ProbeResult:
        if probed is None:
            return ProbeResult(ok=False, code=NOT_PROBED)
        if not probe_all and probed.until != (until or ""):
            return ProbeResult(ok=False, code=WINDOW_CHANGED)
        return probed.result

    return lookup


def _claude_token_rows(
    corp_token: str,
    report: ProbeReport | None,
    claude_row: Row | None,
    *,
    probe_all: bool,
) -> list[Row]:
    """The OAuth token 2 rows (AT-4839): token 2's probe, and
    CLAUDE_OAUTH_PRIMARY_UNTIL's restore under "Claude token 1"."""
    rows: list[Row] = []
    probed_2 = report.claude_2 if report else None
    if probed_2 is not None:
        result_2 = probed_2.result
        status_2 = PROBE_OK if result_2.ok else PROBE_FAILED
        rows.append(
            Row("Claude token 2", "-", status_2, result_2.code, result_2.detail)
        )
    if not corp_token or probe_all:
        return rows
    # Token 1 is usable again when its own probe restored the window.
    # Only the record the probe job read may be cleared on its success.
    confirmed = (
        report.claude_primary
        if claude_row is not None
        and claude_row.status == RESTORED_PROBE
        and report is not None
        and report.claude is not None
        and report.claude.result.ok
        else None
    )
    try:
        primary = sca.restore_primary(corp_token, confirmed=confirmed)
    except sca.StateUnreadable:
        rows.append(Row("Claude token 1", "-", NOT_EVALUATED, "control_plane"))
        return rows
    if primary != sca.RESTORE_ABSENT:
        status_1 = {
            sca.RESTORE_CONFIRMED: RESTORED_PROBE,
            sca.RESTORE_DONE: RESTORED_DUE,
            sca.RESTORE_STOPPED: RESTORE_STOPPED,
            sca.RESTORE_NOT_DUE: NOT_DUE,
        }[primary]
        rows.append(Row("Claude token 1", "-", status_1))
    return rows


def restore_phase(
    report: ProbeReport | None,
    codex_store: codex_auth.Variables,
    env: Mapping[str, str],
    now: float,
) -> int:
    """The restore job: the write token, no CLI. `report` None: no results."""
    probe_all = env.get("PROBE_ALL", "").lower() == "true"
    corp_token = env.get("GH_TOKEN", "")
    exit_code = 0
    rows: list[Row] = []

    claude = recorded(report.claude if report else None, probe_all=probe_all)
    if corp_token:
        # Best effort, as the Claude restore always is: the row says the state
        # was unreadable, and the run goes on.
        try:
            row = check_claude(corp_token, claude, probe_all=probe_all, now=now)
            rows.append(row)
        except sca.StateUnreadable:
            row = None
            rows.append(Row("Claude", "-", NOT_EVALUATED, "control_plane"))
    else:
        row = None
        rows.append(Row("Claude", "-", NOT_EVALUATED, "no_control_plane_token"))
    rows.extend(_claude_token_rows(corp_token, report, row, probe_all=probe_all))

    codex = recorded(report.codex if report else None, probe_all=probe_all)
    try:
        rows.append(check_codex(codex_store, codex, probe_all=probe_all, now=now))
    except codex_auth.ControlPlaneError:
        rows.append(Row("Codex", "-", NOT_EVALUATED, "control_plane"))
        exit_code = 2

    if report is None:
        print("::error::No usable probe results; nothing was restored on a probe")
        rows.append(Row("Gemini", "-", NOT_EVALUATED, PROBE_JOB_FAILED))
        rows.append(Row("Copilot", "-", NOT_EVALUATED, PROBE_JOB_FAILED))
        exit_code = exit_code or 1
    else:
        rows += [report.gemini, report.copilot]
        if report.gemini.code in GEMINI_NOTIFY:
            print(f"::error::Gemini API refused for billing: {report.gemini.code}")
            exit_code = exit_code or 1

    text = render(rows)
    print(text)
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(text)
    return exit_code


def main(argv: list[str]) -> int:
    phase = argv[1] if len(argv) == 2 else ""
    if phase == "probe":
        probes = Probes(
            claude=probe_claude,
            codex=probe_codex,
            gemini=probe_gemini,
            copilot=read_copilot,
        )
        write_output(probe_phase(probes, os.environ, time.time()), os.environ)
        return 0
    if phase == "restore":
        try:
            report = decode_report(os.environ.get("PROBE_RESULTS", ""))
        except ValueError:
            report = None
        store = codex_auth.OrgVariables(os.environ.get("GH_TOKEN", ""))
        return restore_phase(report, store, os.environ, time.time())
    print("usage: reviewer_quota_check.py probe|restore", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
