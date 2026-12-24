"""The hourly reviewer quota check: probe, restore early, report (AT-3851).

No credentials, network or CLI: every probe, org variable and subprocess is
replaced here. What is pinned is the decision each reviewer's state leads
to, that a failed probe never writes, and that the report carries fixed
codes and numbers only.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

import codex_review_auth as codex_auth
import reviewer_quota_check as rqc
import switch_claude_auth as sca

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github/workflows"
QUOTA_WORKFLOW = WORKFLOWS / "reviewer-quota-check.yml"
SINGLE = WORKFLOWS / "base-ai-review-single.yml"

NOW = 1_800_000_000.0
FUTURE = str(int(NOW) + 3600)
PAST = str(int(NOW) - 60)
SECRETS = {
    "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-SENTINEL-CLAUDE",
    "CODEX_ACCESS_TOKEN": "SENTINEL-CODEX-TOKEN",
    "GOOGLE_AI_API_KEY": "SENTINEL-GEMINI-KEY",
    "COPILOT_GITHUB_TOKEN": "ghu_SENTINELCOPILOT",
    "GH_TOKEN": "ghs_SENTINELCONTROL",
}


class Probe:
    """A probe that records its calls and returns a fixed result."""

    def __init__(self, result: rqc.ProbeResult, side_effect: Any = None) -> None:
        self.result = result
        self.side_effect = side_effect
        self.calls = 0

    def __call__(self, _until: str | None = None) -> rqc.ProbeResult:
        self.calls += 1
        if self.side_effect is not None:
            self.side_effect()
        return self.result


OK = rqc.ProbeResult(ok=True, detail="tokens in=12 out=1")
LIMITED = rqc.ProbeResult(ok=False, code="usage_limit")


# --- Claude: the org variables behind switch_claude_auth ---------------------


class ClaudeVars:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = dict(values)
        self.writes: list[tuple[str, str | None]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sca, "_get_org_var", lambda _t, n: self.values.get(n))
        monkeypatch.setattr(sca, "_read_state_var", lambda _t, n: self.values.get(n))

        def set_var(_t: str, name: str, value: str) -> bool:
            self.writes.append((name, value))
            self.values[name] = value
            return True

        def delete_var(_t: str, name: str) -> bool:
            self.writes.append((name, None))
            self.values.pop(name, None)
            return True

        monkeypatch.setattr(sca, "_set_org_var", set_var)
        monkeypatch.setattr(sca, "_delete_org_var", delete_var)
        monkeypatch.setattr(sca.time, "time", lambda: NOW)


def _claude(
    monkeypatch: pytest.MonkeyPatch,
    values: dict[str, str],
    probe: Probe,
    *,
    probe_all: bool = False,
) -> tuple[rqc.Row, ClaudeVars]:
    store = ClaudeVars(values)
    store.install(monkeypatch)
    row = rqc.check_claude("corp-token", probe, probe_all=probe_all, now=NOW)
    return row, store


def test_claude_probe_ok_inside_the_window_restores_flag_first(monkeypatch):
    probe = Probe(OK)
    row, store = _claude(
        monkeypatch, {sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: FUTURE}, probe
    )
    assert probe.calls == 1
    assert store.writes == [(sca._FORCE_API_VAR, None), (sca._UNTIL_VAR, None)]
    assert (row.path, row.status) == ("oauth", rqc.RESTORED_PROBE)


def test_claude_failed_probe_writes_nothing(monkeypatch):
    probe = Probe(LIMITED)
    row, store = _claude(
        monkeypatch, {sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: FUTURE}, probe
    )
    assert probe.calls == 1
    assert store.writes == []
    assert (row.path, row.status, row.code) == (
        "api-key",
        rqc.KEPT_PROBE_FAILED,
        "usage_limit",
    )


def test_claude_window_renewed_during_the_probe_is_kept(monkeypatch):
    store_ref: dict[str, ClaudeVars] = {}

    def renew() -> None:
        store_ref["s"].values[sca._UNTIL_VAR] = str(int(NOW) + 7200)

    store = ClaudeVars({sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: FUTURE})
    store_ref["s"] = store
    store.install(monkeypatch)
    row = rqc.check_claude("corp-token", Probe(OK, renew), probe_all=False, now=NOW)
    assert store.writes == []
    assert (row.path, row.status) == (rqc.UNKNOWN_PATH, rqc.RESTORE_STOPPED)


@pytest.mark.parametrize(
    ("until", "status"), [(FUTURE, rqc.RESTORED_PROBE), (PAST, rqc.RESTORED_DUE)]
)
def test_a_restore_is_reported_without_reading_the_state_again(
    monkeypatch, until, status
):
    store = ClaudeVars({sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: until})
    store.install(monkeypatch)
    reads = {"n": 0}

    def read_once(_t: str, name: str) -> str | None:
        reads["n"] += 1
        if reads["n"] > 2:
            raise sca.StateUnreadable("GET: HTTP 500")
        return store.values.get(name)

    monkeypatch.setattr(sca, "_read_state_var", read_once)
    row = rqc.check_claude("corp-token", Probe(OK), probe_all=False, now=NOW)
    assert (row.path, row.status) == ("oauth", status)


def test_claude_manual_pin_is_neither_probed_nor_restored(monkeypatch):
    probe = Probe(OK)
    row, store = _claude(monkeypatch, {sca._FORCE_API_VAR: "true"}, probe)
    assert probe.calls == 0
    assert store.writes == []
    assert (row.path, row.status) == ("api-key", rqc.KEPT_MANUAL_PIN)


def test_claude_passed_window_restores_without_probing(monkeypatch):
    probe = Probe(LIMITED)
    row, store = _claude(
        monkeypatch, {sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: PAST}, probe
    )
    assert probe.calls == 0
    assert store.writes == [(sca._FORCE_API_VAR, None), (sca._UNTIL_VAR, None)]
    assert (row.path, row.status) == ("oauth", rqc.RESTORED_DUE)


def test_claude_not_forced_is_not_probed(monkeypatch):
    probe = Probe(OK)
    row, store = _claude(monkeypatch, {}, probe)
    assert probe.calls == 0
    assert store.writes == []
    assert (row.path, row.status) == ("oauth", rqc.NOT_FORCED)


@pytest.mark.parametrize(
    ("result", "status"), [(OK, rqc.PROBE_OK), (LIMITED, rqc.PROBE_FAILED)]
)
def test_claude_probe_all_reports_without_writing(monkeypatch, result, status):
    probe = Probe(result)
    row, store = _claude(monkeypatch, {}, probe, probe_all=True)
    assert probe.calls == 1
    assert store.writes == []
    assert (row.path, row.status) == ("oauth", status)


@pytest.mark.parametrize("until", [FUTURE, PAST])
def test_claude_probe_all_never_restores(monkeypatch, until):
    # Report only: an open or a passed window is left as stored.
    probe = Probe(OK)
    row, store = _claude(
        monkeypatch,
        {sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: until},
        probe,
        probe_all=True,
    )
    assert probe.calls == 1
    assert store.writes == []
    path = "api-key" if until == FUTURE else "oauth"
    assert (row.path, row.status) == (path, rqc.PROBE_OK)


def test_claude_passed_window_whose_restore_stops_is_not_reported_not_due(
    monkeypatch,
):
    store = ClaudeVars({sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: PAST})
    store.install(monkeypatch)
    monkeypatch.setattr(sca, "_delete_org_var", lambda _t, _n: False)
    row = rqc.check_claude("corp-token", Probe(OK), probe_all=False, now=NOW)
    assert (row.path, row.status) == (rqc.UNKNOWN_PATH, rqc.RESTORE_STOPPED)


def test_a_window_the_restore_cannot_read_again_is_not_reported_not_forced(
    monkeypatch,
):
    # _get_org_var reads a 403/500 as absent; the state read first says a
    # window is stored, so the row must not claim there is none.
    store = ClaudeVars({sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: PAST})
    store.install(monkeypatch)
    monkeypatch.setattr(sca, "_get_org_var", lambda _t, _n: None)
    row = rqc.check_claude("corp-token", Probe(OK), probe_all=False, now=NOW)
    assert store.writes == []
    assert (row.path, row.status) == (rqc.UNKNOWN_PATH, rqc.RESTORE_STOPPED)


@pytest.mark.parametrize("until", [FUTURE, PAST])
def test_a_half_done_restore_does_not_claim_a_path(monkeypatch, until):
    # FORCE deleted, the UNTIL delete failed: the next review's path is not
    # what was read before, so the row does not guess it.
    store = ClaudeVars({sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: until})
    store.install(monkeypatch)

    def delete_var(_t: str, name: str) -> bool:
        if name == sca._UNTIL_VAR:
            return False
        store.values.pop(name, None)
        return True

    monkeypatch.setattr(sca, "_delete_org_var", delete_var)
    row = rqc.check_claude("corp-token", Probe(OK), probe_all=False, now=NOW)
    assert (row.path, row.status) == (rqc.UNKNOWN_PATH, rqc.RESTORE_STOPPED)


def test_claude_window_ending_now_is_not_due(monkeypatch):
    # restore_if_due's own boundary (now <= epoch is not due) decides it.
    row, store = _claude(
        monkeypatch,
        {sca._FORCE_API_VAR: "false", sca._UNTIL_VAR: str(int(NOW))},
        Probe(OK),
    )
    assert store.writes == []
    assert row.status == rqc.NOT_DUE


@pytest.mark.parametrize("code", [-1, 0, 99, 600, 10**9])
def test_an_integer_that_is_no_http_status_is_not_one(code):
    assert rqc.gemini_error_code(_api_error(code)) == "request_failed"
    out = _claude_result(is_error=True, api_error_status=code)
    assert rqc.claude_probe_result(1, out).code == "exit_1"


def test_restore_if_due_confirmed_skips_the_due_check(monkeypatch):
    store = ClaudeVars({sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: FUTURE})
    store.install(monkeypatch)
    assert sca.restore_if_due("corp-token") == sca.RESTORE_NOT_DUE
    assert store.writes == []
    assert sca.restore_if_due("corp-token", confirmed_until=FUTURE) == (
        sca.RESTORE_DONE
    )
    assert store.writes == [(sca._FORCE_API_VAR, None), (sca._UNTIL_VAR, None)]


def test_restore_if_due_confirmed_refuses_a_different_window(monkeypatch):
    store = ClaudeVars({sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: FUTURE})
    store.install(monkeypatch)
    assert sca.restore_if_due("corp-token", confirmed_until=PAST) == (
        sca.RESTORE_STOPPED
    )
    assert store.writes == []


# --- Codex: codex_review_auth's store --------------------------------------


class CodexVars:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = dict(values)
        self.writes: list[tuple[str, str | None]] = []

    def get(self, name: str) -> str | None:
        return self.values.get(name)

    def set(self, name: str, value: str) -> None:
        self.writes.append((name, value))
        self.values[name] = value

    def delete(self, name: str) -> None:
        self.writes.append((name, None))
        self.values.pop(name, None)


def test_codex_probe_ok_inside_the_window_restores_flag_first():
    store = CodexVars({codex_auth.FORCE: "true", codex_auth.UNTIL: FUTURE})
    probe = Probe(OK)
    row = rqc.check_codex(store, probe, probe_all=False, now=NOW)
    assert probe.calls == 1
    assert store.writes == [(codex_auth.FORCE, None), (codex_auth.UNTIL, None)]
    assert (row.path, row.status) == ("access-token", rqc.RESTORED_PROBE)


def test_codex_failed_probe_writes_nothing():
    store = CodexVars({codex_auth.FORCE: "true", codex_auth.UNTIL: FUTURE})
    row = rqc.check_codex(store, Probe(LIMITED), probe_all=False, now=NOW)
    assert store.writes == []
    assert (row.path, row.status, row.code) == (
        "api-key",
        rqc.KEPT_PROBE_FAILED,
        "usage_limit",
    )


def test_codex_window_renewed_during_the_probe_raises_without_writing():
    store = CodexVars({codex_auth.FORCE: "true", codex_auth.UNTIL: FUTURE})

    def renew() -> None:
        store.values[codex_auth.UNTIL] = str(int(NOW) + 7200)

    with pytest.raises(codex_auth.ControlPlaneError, match="changed"):
        rqc.check_codex(store, Probe(OK, renew), probe_all=False, now=NOW)
    assert store.writes == []


def test_codex_passed_window_restores_without_probing():
    store = CodexVars({codex_auth.FORCE: "true", codex_auth.UNTIL: PAST})
    probe = Probe(LIMITED)
    row = rqc.check_codex(store, probe, probe_all=False, now=NOW)
    assert probe.calls == 0
    assert store.writes == [(codex_auth.FORCE, None), (codex_auth.UNTIL, None)]
    assert (row.path, row.status) == ("access-token", rqc.RESTORED_DUE)


def test_codex_not_forced_is_not_probed():
    store = CodexVars({})
    probe = Probe(OK)
    row = rqc.check_codex(store, probe, probe_all=False, now=NOW)
    assert probe.calls == 0
    assert store.writes == []
    assert (row.path, row.status) == ("access-token", rqc.NOT_FORCED)


@pytest.mark.parametrize("until", [FUTURE, PAST])
def test_codex_probe_all_never_restores(until):
    store = CodexVars({codex_auth.FORCE: "true", codex_auth.UNTIL: until})
    probe = Probe(OK)
    row = rqc.check_codex(store, probe, probe_all=True, now=NOW)
    assert probe.calls == 1
    assert store.writes == []
    path = "api-key" if until == FUTURE else "access-token"
    assert (row.path, row.status) == (path, rqc.PROBE_OK)


def test_codex_probe_all_reports_without_writing():
    store = CodexVars({})
    probe = Probe(LIMITED)
    row = rqc.check_codex(store, probe, probe_all=True, now=NOW)
    assert probe.calls == 1
    assert store.writes == []
    assert (row.path, row.status, row.code) == (
        "access-token",
        rqc.PROBE_FAILED,
        "usage_limit",
    )


def test_codex_restore_confirmed_skips_the_due_check():
    store = CodexVars({codex_auth.FORCE: "true", codex_auth.UNTIL: FUTURE})
    assert codex_auth.restore(store, NOW) is False
    assert store.writes == []
    assert codex_auth.restore(store, NOW, confirmed_until=FUTURE) is True
    assert store.writes == [(codex_auth.FORCE, None), (codex_auth.UNTIL, None)]


# --- Probe output parsing -------------------------------------------------


def _claude_result(**fields: Any) -> str:
    base = {"type": "result", "is_error": False, "result": "OK", "usage": {}}
    return json.dumps(base | fields)


def test_claude_result_success_reports_token_counts():
    out = _claude_result(
        usage={
            "input_tokens": 9,
            "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 0,
            "output_tokens": 1,
        }
    )
    result = rqc.claude_probe_result(0, out)
    assert result == rqc.ProbeResult(ok=True, detail="tokens in=12 out=1")


def test_claude_result_api_error_status_is_the_code():
    # Shape measured locally with Claude Code 2.1.316 and an invalid token.
    out = _claude_result(
        is_error=True,
        api_error_status=401,
        result="Failed to authenticate. API Error: 401 OAuth access token is invalid.",
    )
    assert rqc.claude_probe_result(1, out) == rqc.ProbeResult(ok=False, code="http_401")


def test_claude_result_usage_limit_is_named_from_the_sdk_prefix():
    out = _claude_result(
        is_error=True, api_error_status=429, result="You've hit your limit - resets 5pm"
    )
    assert rqc.claude_probe_result(1, out).code == "usage_limit"


@pytest.mark.parametrize("out", ["", "not json", "[]", json.dumps({"type": "x"})])
def test_claude_result_unreadable_output_is_a_failure(out):
    result = rqc.claude_probe_result(0, out)
    assert not result.ok
    assert result.code == "unreadable_output"


def test_a_signal_is_not_reported_as_exit_zero(tmp_path):
    assert rqc.claude_probe_result(-9, _claude_result(is_error=True)).code == (
        "signal_9"
    )
    events = _events(tmp_path, {"type": "turn.started"})
    assert rqc.codex_probe_result(-15, events, NOW).code == "signal_15"


def test_claude_result_error_flag_wins_over_exit_zero():
    out = _claude_result(is_error=True)
    assert rqc.claude_probe_result(0, out) == rqc.ProbeResult(ok=False, code="exit_0")


def _events(tmp_path: Path, *events: dict) -> Path:
    path = tmp_path / "events.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    return path


def test_codex_result_completed_turn_reports_usage(tmp_path):
    events = _events(
        tmp_path,
        {"type": "turn.started"},
        {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 40,
                "cached_input_tokens": 30,
                "output_tokens": 5,
            },
        },
    )
    assert rqc.codex_probe_result(0, events, NOW) == rqc.ProbeResult(
        ok=True, detail="tokens in=40 cached=30 out=5"
    )


def test_codex_result_usage_limit_uses_the_review_matcher(tmp_path):
    limit = "You've hit your usage limit. Try again later."
    events = _events(tmp_path, {"type": "turn.failed", "error": {"message": limit}})
    assert rqc.codex_probe_result(1, events, NOW) == rqc.ProbeResult(
        ok=False, code="usage_limit"
    )


def test_codex_result_exit_zero_without_a_completed_turn_fails(tmp_path):
    events = _events(tmp_path, {"type": "turn.started"})
    assert not rqc.codex_probe_result(0, events, NOW).ok


# --- Probe processes see only their own credential -------------------------


def test_claude_probe_passes_only_the_oauth_token(monkeypatch, tmp_path):
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-SENTINEL")
    monkeypatch.setattr(rqc.shutil, "which", lambda _name: "/usr/bin/claude")
    seen: dict[str, Any] = {}

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen["args"] = args
        seen["env"] = kwargs["env"]
        return subprocess.CompletedProcess(args, 0, _claude_result(), "")

    monkeypatch.setattr(rqc.subprocess, "run", run)
    assert rqc.probe_claude(SECRETS["CLAUDE_CODE_OAUTH_TOKEN"], "claude-x").ok
    env = seen["env"]
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SECRETS["CLAUDE_CODE_OAUTH_TOKEN"]
    others = set(SECRETS.values()) - {SECRETS["CLAUDE_CODE_OAUTH_TOKEN"]}
    assert not others & set(env.values())
    assert "ANTHROPIC_API_KEY" not in env
    assert seen["args"][seen["args"].index("--tools") + 1] == ""
    assert seen["args"][seen["args"].index("--model") + 1] == "claude-x"


def test_codex_probe_runs_with_no_credential_in_its_environment(monkeypatch, tmp_path):
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-SENTINEL")
    monkeypatch.setattr(rqc.shutil, "which", lambda _name: "/usr/bin/codex")
    logins: list[tuple[str, str]] = []

    def login(credential: str, mode: str, destination: Path) -> bytes:
        logins.append((credential, mode))
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "auth.json").write_bytes(b"{}")
        return b"{}"

    monkeypatch.setattr(rqc.codex_auth, "_login", login)
    seen: dict[str, Any] = {}

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen["args"] = args
        seen["env"] = kwargs["env"]
        out = json.dumps({"type": "turn.completed", "usage": {}}) + "\n"
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(rqc.subprocess, "run", run)
    assert rqc.probe_codex(SECRETS["CODEX_ACCESS_TOKEN"], "gpt-x", NOW).ok
    assert logins == [(SECRETS["CODEX_ACCESS_TOKEN"], "access-token")]
    assert not set(SECRETS.values()) & set(seen["env"].values())
    assert "OPENAI_API_KEY" not in seen["env"]
    assert seen["args"][0] == "/usr/bin/codex"
    assert seen["args"][seen["args"].index("--model") + 1] == "gpt-x"


@pytest.mark.parametrize("probe", ["probe_claude", "probe_codex"])
def test_probe_without_a_credential_is_not_run(monkeypatch, probe):
    monkeypatch.setattr(
        rqc.subprocess, "run", lambda *a, **k: pytest.fail("ran without a credential")
    )
    args = ("", "model") if probe == "probe_claude" else ("", "model", NOW)
    assert getattr(rqc, probe)(*args) == rqc.ProbeResult(ok=False, code="no_credential")


# --- Gemini --------------------------------------------------------------


def _api_error(code: Any, message: str = "", status: str = "") -> Exception:
    exc = Exception(message)
    exc.code = code  # type: ignore[attr-defined]
    exc.message = message  # type: ignore[attr-defined]
    exc.status = status  # type: ignore[attr-defined]
    return exc


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (_api_error(402, "Payment required"), "http_402_payment_required"),
        (
            _api_error(
                429,
                "Your billing account has exceeded its monthly spending cap.",
                "RESOURCE_EXHAUSTED",
            ),
            "http_429_spend_cap",
        ),
        (
            _api_error(429, "Quota exceeded for metric", "RESOURCE_EXHAUSTED"),
            "http_429_resource_exhausted",
        ),
        (_api_error(500, "internal"), "http_500"),
        (_api_error("429", "spending cap"), "request_failed"),
        (ValueError("boom"), "request_failed"),
    ],
)
def test_gemini_error_codes(exc, code):
    assert rqc.gemini_error_code(exc) == code


@pytest.mark.parametrize("code", sorted(rqc.GEMINI_NOTIFY))
def test_gemini_notify_codes_fail_the_run(monkeypatch, code, tmp_path, capsys):
    exit_code, _ = _run(
        monkeypatch, tmp_path, gemini=rqc.ProbeResult(ok=False, code=code)
    )
    assert exit_code == 1
    assert "::error::Gemini" in capsys.readouterr().out


# --- Copilot ---------------------------------------------------------------


def _snapshot(**changes: Any) -> SimpleNamespace:
    fields = {
        "entitlement_requests": 300,
        "is_unlimited_entitlement": False,
        "overage_allowed_with_exhausted_quota": False,
        "remaining_percentage": 40,
        "usage_allowed_with_exhausted_quota": False,
        "used_requests": 180,
    }
    return SimpleNamespace(**(fields | changes))


def test_copilot_row_reports_remaining_premium_requests():
    row = rqc.copilot_row(_snapshot())
    assert (row.path, row.status, row.code) == ("subscription", rqc.QUOTA_OK, "-")
    assert row.detail == "premium remaining 120 of 300 (40%)"


def test_copilot_row_used_up():
    row = rqc.copilot_row(_snapshot(used_requests=300, remaining_percentage=0))
    assert (row.status, row.code) == (rqc.QUOTA_USED_UP, "included_quota_unavailable")
    assert row.detail == "premium remaining 0 of 300 (0%)"


def test_copilot_row_unlimited():
    row = rqc.copilot_row(_snapshot(is_unlimited_entitlement=True))
    assert (row.status, row.detail) == (rqc.QUOTA_OK, "premium unlimited")


def test_copilot_row_inconsistent_report():
    row = rqc.copilot_row(_snapshot(used_requests=300, remaining_percentage=10))
    assert (row.status, row.code) == ("not evaluated", "quota_unverifiable")


def test_copilot_row_without_a_premium_bucket():
    row = rqc.copilot_row(None)
    assert (row.status, row.code) == ("not evaluated", "no_premium_bucket")


# --- The run as a whole: a probe job, then a restore job ------------------


PROBE_SECRETS = {k: v for k, v in SECRETS.items() if k != "GH_TOKEN"}


def _probes(gemini: rqc.ProbeResult = OK, claude: Any = None, codex: Any = None):
    return rqc.Probes(
        claude=claude or (lambda token, model: OK),
        codex=codex or (lambda token, model, now: OK),
        gemini=lambda key, model: gemini,
        copilot=lambda token, cli: rqc.copilot_row(_snapshot()),
    )


def _no_control_plane(monkeypatch: pytest.MonkeyPatch) -> None:
    # The probe job holds no token that reaches the org variables.
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(sca, "_api", lambda *a, **k: pytest.fail("probe job read"))


def _probe_job(
    monkeypatch: pytest.MonkeyPatch,
    probes: rqc.Probes,
    state: dict[str, str] | None = None,
) -> rqc.ProbeReport:
    for name, value in PROBE_SECRETS.items():
        monkeypatch.setenv(name, value)
    _no_control_plane(monkeypatch)
    env = {**PROBE_SECRETS, **(state or {})}
    return rqc.probe_phase(probes, env, NOW)


def _restore_job(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    report: rqc.ProbeReport | None,
    codex_store: CodexVars,
    *,
    probe_all: bool = False,
) -> tuple[int, str]:
    summary = tmp_path / "summary.md"
    env = {
        "GH_TOKEN": SECRETS["GH_TOKEN"],
        "GITHUB_STEP_SUMMARY": str(summary),
        "PROBE_ALL": "true" if probe_all else "false",
    }
    code = rqc.restore_phase(report, codex_store, env, NOW)
    return code, summary.read_text() if summary.exists() else ""


def _run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    gemini: rqc.ProbeResult = OK,
    codex_store: CodexVars | None = None,
) -> tuple[int, str]:
    report = _probe_job(monkeypatch, _probes(gemini))
    ClaudeVars({}).install(monkeypatch)
    store = codex_store if codex_store is not None else CodexVars({})
    return _restore_job(monkeypatch, tmp_path, report, store)


def test_report_has_one_row_per_reviewer_and_no_secret(monkeypatch, tmp_path, capsys):
    code, summary = _run(monkeypatch, tmp_path)
    out = capsys.readouterr()
    assert code == 0
    for reviewer in ("Claude", "Codex", "Gemini", "Copilot"):
        assert (
            sum(line.startswith(f"| {reviewer} |") for line in summary.splitlines())
            == 1
        )
    for value in SECRETS.values():
        assert value not in summary + out.out + out.err


def test_control_plane_error_fails_the_run_after_reporting(monkeypatch, tmp_path):
    class Broken(CodexVars):
        def get(self, name: str) -> str | None:
            raise codex_auth.ControlPlaneError("GET: HTTP 500")

    code, summary = _run(monkeypatch, tmp_path, codex_store=Broken({}))
    assert code == 2
    assert "| Codex | - | not evaluated | control_plane |" in summary
    assert "| Gemini |" in summary


@pytest.mark.parametrize("status", [403, 500, 0])
def test_unreadable_claude_state_is_not_reported_as_no_state(
    monkeypatch, tmp_path, status
):
    report = _probe_job(monkeypatch, _probes())
    monkeypatch.setattr(sca, "_api", lambda *a, **k: (status, {}))
    code, text = _restore_job(monkeypatch, tmp_path, report, CodexVars({}))
    assert code == 0
    assert "| Claude | - | not evaluated | control_plane |" in text
    # CLAUDE_OAUTH_PRIMARY_UNTIL too (AT-4839 review, round 3).
    assert "| Claude token 1 | - | not evaluated | control_plane |" in text
    assert "| Codex |" in text and "| Copilot |" in text


CLAUDE_OPEN = {"CLAUDE_FORCE_API": "true", "CLAUDE_FORCE_API_UNTIL": FUTURE}
CODEX_OPEN = {"CODEX_FORCE_API_UNTIL": FUTURE}


@pytest.mark.parametrize(
    ("state", "claude", "codex"),
    [
        ({}, False, False),
        (CLAUDE_OPEN, True, False),
        (CODEX_OPEN, False, True),
        ({"CLAUDE_FORCE_API": "true", "CLAUDE_FORCE_API_UNTIL": ""}, False, False),
        ({"CLAUDE_FORCE_API": "true", "CLAUDE_FORCE_API_UNTIL": PAST}, False, False),
        ({"CODEX_FORCE_API_UNTIL": PAST}, False, False),
    ],
)
def test_probe_job_probes_only_an_open_window(monkeypatch, state, claude, codex):
    claude_probe, codex_probe = Probe(OK), Probe(OK)
    probes = _probes(
        claude=lambda token, model: claude_probe(),
        codex=lambda token, model, now: codex_probe(),
    )
    report = _probe_job(monkeypatch, probes, state)
    assert (claude_probe.calls, codex_probe.calls) == (int(claude), int(codex))
    assert (report.claude is not None, report.codex is not None) == (claude, codex)
    if claude:
        assert report.claude == rqc.Probed(OK, FUTURE)
    if codex:
        assert report.codex == rqc.Probed(OK, FUTURE)


def test_probe_job_probe_all_probes_whatever_the_state(monkeypatch):
    claude_probe, codex_probe = Probe(OK), Probe(OK)
    probes = _probes(
        claude=lambda token, model: claude_probe(),
        codex=lambda token, model, now: codex_probe(),
    )
    report = _probe_job(monkeypatch, probes, {"PROBE_ALL": "true"})
    assert (claude_probe.calls, codex_probe.calls) == (1, 1)
    assert report.claude == rqc.Probed(OK, "")
    assert report.codex == rqc.Probed(OK, "")


def test_probe_results_round_trip_and_carry_no_secret(monkeypatch):
    report = _probe_job(monkeypatch, _probes(), {**CLAUDE_OPEN, **CODEX_OPEN})
    text = rqc.encode_report(report)
    assert "\n" not in text
    assert not any(value in text for value in SECRETS.values())
    assert rqc.decode_report(text) == report


def test_probe_job_writes_its_results_as_a_job_output(monkeypatch, tmp_path):
    output = tmp_path / "output"
    report = _probe_job(monkeypatch, _probes())
    rqc.write_output(report, {"GITHUB_OUTPUT": str(output)})
    name, _, value = output.read_text().rstrip("\n").partition("=")
    assert name == "results"
    assert rqc.decode_report(value) == report


def _encoded(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    report = _probe_job(monkeypatch, _probes(), {**CLAUDE_OPEN, **CODEX_OPEN})
    return json.loads(rqc.encode_report(report))


@pytest.mark.parametrize(
    "tamper",
    [
        lambda d: d["claude"].__setitem__("code", "leaked text"),
        lambda d: d["claude"].__setitem__("detail", "sk-ant-oat01-x"),
        lambda d: d["claude"].__setitem__("until", "1800003600; rm"),
        lambda d: d["claude"].__setitem__("ok", "true"),
        lambda d: d["codex"].__setitem__("extra", 1),
        lambda d: d["gemini"].__setitem__("status", "anything"),
        lambda d: d["gemini"].__setitem__("reviewer", "Copilot"),
        lambda d: d["copilot"].__setitem__("path", "oauth token"),
        lambda d: d.pop("copilot"),
        lambda d: d.__setitem__("more", None),
    ],
)
def test_malformed_probe_results_are_refused(monkeypatch, tamper):
    data = _encoded(monkeypatch)
    tamper(data)
    with pytest.raises(ValueError):
        rqc.decode_report(json.dumps(data))


@pytest.mark.parametrize(
    "text",
    ["", "not json", "[]", "x" * 10_000],
    ids=["empty", "text", "array", "oversize"],
)
def test_unreadable_probe_results_are_refused(text):
    with pytest.raises(ValueError):
        rqc.decode_report(text)


def test_restore_job_restores_on_a_probe_of_the_same_window(monkeypatch, tmp_path):
    report = _probe_job(monkeypatch, _probes(), {**CLAUDE_OPEN, **CODEX_OPEN})
    claude = ClaudeVars({sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: FUTURE})
    claude.install(monkeypatch)
    codex = CodexVars({codex_auth.FORCE: "true", codex_auth.UNTIL: FUTURE})
    code, text = _restore_job(monkeypatch, tmp_path, report, codex)
    assert code == 0
    assert claude.writes == [(sca._FORCE_API_VAR, None), (sca._UNTIL_VAR, None)]
    assert codex.writes == [(codex_auth.FORCE, None), (codex_auth.UNTIL, None)]
    assert f"| Claude | oauth | {rqc.RESTORED_PROBE} |" in text
    assert f"| Codex | access-token | {rqc.RESTORED_PROBE} |" in text


def test_restore_job_keeps_a_window_renewed_after_the_probe(monkeypatch, tmp_path):
    # A review hit the limit again between the jobs: the probe was of the
    # old window, so it is no evidence about the new one.
    report = _probe_job(monkeypatch, _probes(), {**CLAUDE_OPEN, **CODEX_OPEN})
    renewed = str(int(NOW) + 7200)
    claude = ClaudeVars({sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: renewed})
    claude.install(monkeypatch)
    codex = CodexVars({codex_auth.FORCE: "true", codex_auth.UNTIL: renewed})
    code, text = _restore_job(monkeypatch, tmp_path, report, codex)
    assert code == 0
    assert claude.writes == [] and codex.writes == []
    assert f"| Claude | api-key | {rqc.KEPT_NOT_PROBED} | window_changed |" in text
    assert f"| Codex | api-key | {rqc.KEPT_NOT_PROBED} | window_changed |" in text


def test_restore_job_keeps_a_window_opened_after_the_probe(monkeypatch, tmp_path):
    report = _probe_job(monkeypatch, _probes())
    claude = ClaudeVars({sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: FUTURE})
    claude.install(monkeypatch)
    codex = CodexVars({codex_auth.FORCE: "true", codex_auth.UNTIL: FUTURE})
    code, text = _restore_job(monkeypatch, tmp_path, report, codex)
    assert code == 0
    assert claude.writes == [] and codex.writes == []
    assert f"| Claude | api-key | {rqc.KEPT_NOT_PROBED} | not_probed |" in text
    assert f"| Codex | api-key | {rqc.KEPT_NOT_PROBED} | not_probed |" in text


def test_restore_job_without_probe_results_restores_only_passed_windows(
    monkeypatch, tmp_path, capsys
):
    # The probe job failed: nothing is restored on a probe, a passed window
    # still is, as the old hourly restores did.
    claude = ClaudeVars({sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: FUTURE})
    claude.install(monkeypatch)
    codex = CodexVars({codex_auth.FORCE: "true", codex_auth.UNTIL: PAST})
    code, text = _restore_job(monkeypatch, tmp_path, None, codex)
    assert code == 1
    assert claude.writes == []
    assert codex.writes == [(codex_auth.FORCE, None), (codex_auth.UNTIL, None)]
    assert f"| Claude | api-key | {rqc.KEPT_NOT_PROBED} | not_probed |" in text
    assert f"| Gemini | - | {rqc.NOT_EVALUATED} | probe_job_failed |" in text
    assert f"| Copilot | - | {rqc.NOT_EVALUATED} | probe_job_failed |" in text
    assert "::error::" in capsys.readouterr().out


def test_restore_job_probe_all_reports_the_probe_and_writes_nothing(
    monkeypatch, tmp_path
):
    report = _probe_job(monkeypatch, _probes(), {"PROBE_ALL": "true"})
    claude = ClaudeVars({sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: FUTURE})
    claude.install(monkeypatch)
    codex = CodexVars({codex_auth.FORCE: "true", codex_auth.UNTIL: FUTURE})
    code, text = _restore_job(monkeypatch, tmp_path, report, codex, probe_all=True)
    assert code == 0
    assert claude.writes == [] and codex.writes == []
    assert f"| Claude | api-key | {rqc.PROBE_OK} |" in text
    assert f"| Codex | api-key | {rqc.PROBE_OK} |" in text


def test_a_missing_variable_is_absence_not_a_failure(monkeypatch):
    monkeypatch.setattr(sca, "_api", lambda *a, **k: (404, {}))
    assert sca.auth_state("corp-token") == (None, None)


@pytest.mark.parametrize("probe", ["probe_claude", "probe_codex"])
def test_a_cli_that_cannot_start_is_a_code(monkeypatch, probe):
    monkeypatch.setattr(rqc.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(rqc.codex_auth, "_login", lambda *a: b"{}")

    def run(*_a: Any, **_k: Any) -> Any:
        raise PermissionError("not executable")

    monkeypatch.setattr(rqc.subprocess, "run", run)
    args = ("token", "model") if probe == "probe_claude" else ("token", "model", NOW)
    assert getattr(rqc, probe)(*args) == rqc.ProbeResult(ok=False, code="cli_failed")


def test_an_unforeseen_copilot_shape_is_one_row(monkeypatch):
    monkeypatch.setattr(rqc.asyncio, "run", lambda coro: (coro.close(), _snapshot())[1])
    monkeypatch.setattr(
        rqc, "copilot_row", lambda _s: (_ for _ in ()).throw(TypeError("shape"))
    )
    row = rqc.read_copilot("token", "/usr/bin/copilot")
    assert (row.status, row.code) == (rqc.NOT_EVALUATED, "quota_unverifiable")


def test_a_failed_client_shutdown_keeps_the_quota_read(monkeypatch):
    import asyncio
    import sys
    import types

    import review_copilot

    snapshot = _snapshot()

    class Client:
        def __init__(self, **_k: Any) -> None:
            async def get_quota(*_a: Any, **_k: Any) -> Any:
                return SimpleNamespace(
                    quota_snapshots={"premium_interactions": snapshot}
                )

            self.rpc = SimpleNamespace(account=SimpleNamespace(get_quota=get_quota))

        async def start(self) -> None:
            return None

        async def get_auth_status(self) -> Any:
            return SimpleNamespace(isAuthenticated=True)

        async def stop(self) -> None:
            raise RuntimeError("stop")

        async def force_stop(self) -> None:
            raise RuntimeError("force_stop")

    async def verify_cli(*_a: Any) -> None:
        return None

    copilot = types.ModuleType("copilot")
    copilot.CopilotClient = Client  # type: ignore[attr-defined]
    copilot.RuntimeConnection = SimpleNamespace(  # type: ignore[attr-defined]
        for_stdio=lambda path: path
    )
    rpc = types.ModuleType("copilot.generated.rpc")
    rpc.AccountGetQuotaRequest = lambda **k: k  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "copilot", copilot)
    monkeypatch.setitem(sys.modules, "copilot.generated", types.ModuleType("g"))
    monkeypatch.setitem(sys.modules, "copilot.generated.rpc", rpc)
    monkeypatch.setattr(review_copilot, "verify_cli", verify_cli)
    got = asyncio.run(rqc._copilot_snapshot("token", "/usr/bin/copilot"))
    assert got is snapshot


def test_missing_credentials_are_reported_not_probed(monkeypatch, tmp_path):
    _no_control_plane(monkeypatch)
    fail = lambda *a: pytest.fail("probed without a credential")  # noqa: E731
    probes = rqc.Probes(claude=fail, codex=fail, gemini=fail, copilot=fail)
    report = rqc.probe_phase(probes, {}, NOW)
    ClaudeVars({}).install(monkeypatch)
    code, text = _restore_job(monkeypatch, tmp_path, report, CodexVars({}))
    assert code == 0
    assert "| Gemini | api-key | not evaluated | no_credential |" in text
    assert "| Copilot | subscription | not evaluated | no_credential |" in text


def test_row_rejects_a_code_that_is_not_a_fixed_identifier():
    with pytest.raises(ValueError):
        rqc.Row("Gemini", "api-key", rqc.REQUEST_FAILED, code="leaked text")


# --- The reusable workflow -------------------------------------------------

CLI_DIR = ROOT / ".github/quota-check-cli"


def _workflow() -> Any:
    return yaml.safe_load(QUOTA_WORKFLOW.read_text())


def _job(name: str) -> dict[str, Any]:
    return _workflow()["jobs"][name]


def _step(job: str, name: str) -> dict[str, Any]:
    (step,) = [s for s in _job(job)["steps"] if s.get("name") == name]
    return step


def test_workflow_is_called_not_scheduled():
    on = _workflow()[True]  # YAML 1.1 reads the key `on` as True
    assert set(on) == {"workflow_call"}
    secrets = set(on["workflow_call"]["secrets"])
    assert secrets == {
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN_2",
        "CODEX_ACCESS_TOKEN",
        "GOOGLE_AI_API_KEY",
        "COPILOT_GITHUB_TOKEN",
        "REVIEWER_APP_PRIVATE_KEY",
    }


def test_the_jobs_are_a_probe_then_a_restore():
    assert set(_workflow()["jobs"]) == {"probe", "restore"}
    restore = _job("restore")
    assert restore["needs"] == "probe"
    # A failed probe job still lets a passed window be restored.
    assert restore["if"] == "${{ !cancelled() }}"
    assert _job("probe")["outputs"] == {"results": "${{ steps.probe.outputs.results }}"}
    run = _step("restore", "Restore and report")
    assert run["env"]["PROBE_RESULTS"] == "${{ needs.probe.outputs.results }}"


def test_no_cli_shares_a_job_with_the_org_variable_token():
    # The CLIs run third-party install scripts; the write token never sits
    # in the job that runs them, and the probe job holds no App key at all.
    probe = yaml.safe_dump(_job("probe"))
    assert "REVIEWER_APP_PRIVATE_KEY" not in probe
    assert "create-github-app-token" not in probe
    assert "GH_TOKEN" not in probe
    for step in _job("restore")["steps"]:
        run = str(step.get("run", ""))
        for word in ("npm", "npx", "pip", "curl", "copilot", "codex", "claude"):
            assert word not in run.lower(), (step.get("name"), word)


def test_overlapping_restores_are_serialised():
    assert _job("restore")["concurrency"] == {
        "group": "reviewer-quota-check",
        "cancel-in-progress": False,
    }


def test_workflow_mint_is_narrowed_to_org_variables():
    mint = _step("restore", "Mint corp App token")
    permissions = {k: v for k, v in mint["with"].items() if k.startswith("permission-")}
    assert permissions == {"permission-organization-actions-variables": "write"}
    assert mint["with"]["owner"] == "ignite-corp"
    assert mint["with"]["repositories"] == "ai-dev-pr-review"


def test_token_2_is_optional_and_reaches_the_probe_job_only():
    secret = _workflow()[True]["workflow_call"]["secrets"]["CLAUDE_CODE_OAUTH_TOKEN_2"]
    assert secret == {"required": False}
    env = _step("probe", "Probe reviewers")["env"]
    assert env["CLAUDE_CODE_OAUTH_TOKEN_2"] == (
        "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN_2 }}"
    )
    assert "CLAUDE_CODE_OAUTH_TOKEN_2" not in yaml.safe_dump(_job("restore"))


def test_probe_job_reads_the_window_from_the_vars_context():
    env = _step("probe", "Probe reviewers")["env"]
    for name in ("CLAUDE_FORCE_API", "CLAUDE_FORCE_API_UNTIL", "CODEX_FORCE_API_UNTIL"):
        assert env[name] == f"${{{{ vars.{name} }}}}"


def test_clis_install_from_the_committed_lockfile():
    install = _step("probe", "Install Codex and Claude Code CLIs")
    assert install["working-directory"] == "ai-dev-pr-review/.github/quota-check-cli"
    assert install["run"].split("\n")[0].startswith("npm ci ")
    # Install scripts are left to npm, not switched off here (the workflow says why).
    assert "--ignore-scripts" not in install["run"]


def test_lockfile_pins_the_reviews_cli_versions_with_integrity():
    single = SINGLE.read_text()
    package = json.loads((CLI_DIR / "package.json").read_text())
    lock = json.loads((CLI_DIR / "package-lock.json").read_text())
    assert package["dependencies"] == {
        "@anthropic-ai/claude-code": rqc.CLAUDE_CODE_VERSION,
        "@openai/codex": "0.166.0",
    }
    assert "npm install -g @openai/codex@0.166.0" in single
    assert lock["packages"][""]["dependencies"] == package["dependencies"]
    installed = {k: v for k, v in lock["packages"].items() if k}
    for name, version in package["dependencies"].items():
        assert installed[f"node_modules/{name}"]["version"] == version
    for name, entry in installed.items():
        assert str(entry.get("integrity", "")).startswith("sha512-"), name
        assert str(entry["resolved"]).startswith("https://registry.npmjs.org/"), name


def test_probe_models_match_the_reviews():
    single = SINGLE.read_text()
    run = _step("probe", "Probe reviewers")
    for var in ("CLAUDE_MODEL", "CODEX_MODEL", "GEMINI_MODEL"):
        expression = run["env"][var]
        assert expression in single, f"{var} default drifted from the review"
    # The review's CLI is the one bundled by the Agent SDK the pinned
    # claude-code-action installs: `npm view @anthropic-ai/claude-agent-sdk@0.3.316
    # claudeCodeVersion` is 2.1.316 (read 2026-11-30). The probe runs that
    # same CLI, so an action bump that moves the SDK fails here.
    assert sca._PREFIXES_SDK_VERSION == "0.3.316"
    assert rqc.CLAUDE_CODE_VERSION == "2.1.316"


def test_a_failed_copilot_download_does_not_stop_the_other_probes():
    # Copilot is report only: its install failing must not cost the hour's
    # Claude and Codex probes, and a file that failed its checksum is never
    # handed to the probe.
    install = _step("probe", "Install Copilot CLI")
    assert install["continue-on-error"] is True
    path = _step("probe", "Probe reviewers")["env"]["COPILOT_CLI_PATH"]
    assert f"steps.{install['id']}.outcome == 'success'" in path
    assert path.endswith("|| '' }}")


def test_copilot_cli_download_matches_the_review():
    single = SINGLE.read_text()
    download = _step("probe", "Install Copilot CLI")["run"]
    for line in download.splitlines():
        line = line.strip()
        if "releases/download" in line or "sha256sum" in line:
            assert line in single


@pytest.mark.parametrize("job", ["probe", "restore"])
def test_scripts_checkout_is_pinned_to_a_release_tag(job):
    checkout = _step(job, "Checkout ai-dev-pr-review scripts (pinned to release tag)")
    assert checkout["with"]["repository"] == "ignite-corp/ai-dev-pr-review"
    assert str(checkout["with"]["ref"]).startswith("v1.")


def test_the_quota_check_is_the_only_restore():
    # AT-3851 folds the hourly claude/codex restores into this check, so no
    # workflow here runs a restore of its own.
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        text = path.read_text()
        assert "restore-if-due" not in text, path.name
        assert "codex_review_auth.py restore" not in text, path.name
    assert not (WORKFLOWS / "claude-auth-restore.yml").exists()
    assert not (WORKFLOWS / "codex-auth-restore.yml").exists()


# --- OAuth token 2 (AT-4839) -------------------------------------------------

TOKEN_2 = "sk-ant-oat01-SENTINEL-CLAUDE-TWO"
PRIMARY = sca._PRIMARY_UNTIL_VAR


def _by_token(token_1: rqc.ProbeResult, token_2: rqc.ProbeResult) -> Any:
    """A Claude probe that answers by which token it was handed."""
    calls: list[str] = []

    def probe(token: str, _model: str) -> rqc.ProbeResult:
        calls.append("2" if token == TOKEN_2 else "1")
        return token_2 if token == TOKEN_2 else token_1

    probe.calls = calls  # type: ignore[attr-defined]
    return probe


def _token_2_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    probe: Any,
    state: dict[str, str],
    *,
    token_2: bool = True,
    probe_all: bool = False,
) -> tuple[ClaudeVars, str]:
    probe_env = {**state, **({"CLAUDE_CODE_OAUTH_TOKEN_2": TOKEN_2} if token_2 else {})}
    if probe_all:
        probe_env["PROBE_ALL"] = "true"
    report = _probe_job(monkeypatch, _probes(claude=probe), probe_env)
    claude = ClaudeVars({k: v for k, v in state.items() if k.startswith("CLAUDE_")})
    claude.install(monkeypatch)
    _, text = _restore_job(
        monkeypatch, tmp_path, report, CodexVars({}), probe_all=probe_all
    )
    return claude, text


def test_without_token_2_the_report_and_the_probes_are_as_before(monkeypatch, tmp_path):
    probe = _by_token(LIMITED, OK)
    _, text = _token_2_run(monkeypatch, tmp_path, probe, {**CLAUDE_OPEN}, token_2=False)
    assert probe.calls == ["1"]
    assert "token 2" not in text and "token 1" not in text
    assert f"| Claude | api-key | {rqc.KEPT_PROBE_FAILED} | usage_limit |" in text


@pytest.mark.parametrize("token_2", [OK, LIMITED])
def test_token_2_neither_clears_nor_is_probed_for_the_window(
    monkeypatch, tmp_path, token_2
):
    # The CLAUDE_FORCE_API window says token 1 is out; callers with token 2
    # already start on it, so token 2's state says nothing about the window
    # and is not spent on it (AT-4839 review, round 4).
    state = {**CLAUDE_OPEN, PRIMARY: FUTURE}
    probe = _by_token(LIMITED, token_2)
    claude, text = _token_2_run(monkeypatch, tmp_path, probe, state)
    assert probe.calls == ["1"]
    assert claude.writes == []
    assert f"| Claude | api-key | {rqc.KEPT_PROBE_FAILED} | usage_limit |" in text
    assert "Claude token 2" not in text
    assert f"| Claude token 1 | - | {rqc.NOT_DUE} |" in text


def test_token_2_is_not_probed_when_token_1_passed(monkeypatch, tmp_path):
    # Token 2's result is read only when token 1's probe failed, so a probe
    # of it then would spend its quota for nothing (AT-4839 review).
    probe = _by_token(OK, OK)
    _, text = _token_2_run(monkeypatch, tmp_path, probe, {**CLAUDE_OPEN})
    assert probe.calls == ["1"]
    assert "Claude token 2" not in text


def test_token_1_ok_restores_the_window_and_token_1(monkeypatch, tmp_path):
    state = {**CLAUDE_OPEN, PRIMARY: FUTURE}
    claude, text = _token_2_run(monkeypatch, tmp_path, _by_token(OK, LIMITED), state)
    assert claude.values == {}
    assert claude.writes[-1] == (PRIMARY, None)
    assert f"| Claude | oauth | {rqc.RESTORED_PROBE} |" in text
    assert f"| Claude token 1 | - | {rqc.RESTORED_PROBE} |" in text


def test_a_token_1_record_written_after_the_probe_is_kept(monkeypatch, tmp_path):
    # The probe job ran with no record; a review wrote one before the
    # restore job read it. Token 1's probe says nothing about that record
    # (AT-4839 review, round 5).
    report = _probe_job(
        monkeypatch,
        _probes(claude=_by_token(OK, OK)),
        {**CLAUDE_OPEN, "CLAUDE_CODE_OAUTH_TOKEN_2": TOKEN_2},
    )
    assert report.claude_primary == ""
    claude = ClaudeVars({**CLAUDE_OPEN, PRIMARY: FUTURE})
    claude.install(monkeypatch)
    _, text = _restore_job(monkeypatch, tmp_path, report, CodexVars({}))
    assert claude.values.get(PRIMARY) == FUTURE
    assert (PRIMARY, None) not in claude.writes
    assert f"| Claude | oauth | {rqc.RESTORED_PROBE} |" in text
    assert f"| Claude token 1 | - | {rqc.NOT_DUE} |" in text


def test_a_passed_record_written_after_the_probe_reads_as_due(monkeypatch, tmp_path):
    # Deleted because its own epoch has passed, so the row does not name
    # token 1's probe as the reason (AT-4839 review, round 6).
    report = _probe_job(
        monkeypatch,
        _probes(claude=_by_token(OK, OK)),
        {**CLAUDE_OPEN, "CLAUDE_CODE_OAUTH_TOKEN_2": TOKEN_2},
    )
    claude = ClaudeVars({**CLAUDE_OPEN, PRIMARY: PAST})
    claude.install(monkeypatch)
    _, text = _restore_job(monkeypatch, tmp_path, report, CodexVars({}))
    assert (PRIMARY, None) in claude.writes
    assert f"| Claude | oauth | {rqc.RESTORED_PROBE} |" in text
    assert f"| Claude token 1 | - | {rqc.RESTORED_DUE} |" in text


def test_probe_job_snapshots_the_token_1_record(monkeypatch):
    state = {**CLAUDE_OPEN, PRIMARY: FUTURE}
    report = _probe_job(monkeypatch, _probes(claude=_by_token(OK, OK)), state)
    assert report.claude_primary == FUTURE
    assert rqc.decode_report(rqc.encode_report(report)) == report
    env = _step("probe", "Probe reviewers")["env"]
    assert env[PRIMARY] == f"${{{{ vars.{PRIMARY} }}}}"


def test_token_1_recorded_alone_is_not_probed(monkeypatch, tmp_path):
    # Reviews are on token 2 then: nothing is billed, and a probe would
    # spend quota.
    probe = _by_token(OK, OK)
    claude, text = _token_2_run(monkeypatch, tmp_path, probe, {PRIMARY: FUTURE})
    assert probe.calls == []
    assert claude.writes == []
    assert f"| Claude token 1 | - | {rqc.NOT_DUE} |" in text


@pytest.mark.parametrize("value", [PAST, "not-an-epoch", str(int(NOW) + 8 * 86400)])
def test_a_passed_or_invalid_token_1_record_is_deleted(monkeypatch, tmp_path, value):
    claude, text = _token_2_run(
        monkeypatch, tmp_path, _by_token(OK, OK), {PRIMARY: value}
    )
    assert claude.writes == [(PRIMARY, None)]
    assert f"| Claude token 1 | - | {rqc.RESTORED_DUE} |" in text


def test_a_token_1_record_is_cleared_without_token_2_too(monkeypatch, tmp_path):
    claude, _ = _token_2_run(
        monkeypatch, tmp_path, _by_token(OK, OK), {PRIMARY: PAST}, token_2=False
    )
    assert claude.writes == [(PRIMARY, None)]


def test_a_window_renewed_after_the_probe_is_kept_whichever_token_passed(
    monkeypatch, tmp_path
):
    probe_env = {**CLAUDE_OPEN, "CLAUDE_CODE_OAUTH_TOKEN_2": TOKEN_2}
    report = _probe_job(monkeypatch, _probes(claude=_by_token(OK, OK)), probe_env)
    renewed = str(int(NOW) + 7200)
    claude = ClaudeVars(
        {sca._FORCE_API_VAR: "true", sca._UNTIL_VAR: renewed, PRIMARY: renewed}
    )
    claude.install(monkeypatch)
    _, text = _restore_job(monkeypatch, tmp_path, report, CodexVars({}))
    assert claude.writes == []
    assert f"| Claude | api-key | {rqc.KEPT_NOT_PROBED} | window_changed |" in text


def test_token_1_record_renewed_before_its_delete_is_kept(monkeypatch):
    store = ClaudeVars({PRIMARY: PAST})
    store.install(monkeypatch)
    # First read PAST, the re-read before the delete FUTURE.
    monkeypatch.setattr(sca, "_get_org_var", lambda _t, n: FUTURE)
    assert sca.restore_primary("corp-token") == sca.RESTORE_STOPPED
    assert store.writes == []


def test_probe_all_probes_token_2_and_writes_nothing(monkeypatch, tmp_path):
    probe = _by_token(OK, LIMITED)
    claude, text = _token_2_run(
        monkeypatch, tmp_path, probe, {PRIMARY: PAST}, probe_all=True
    )
    assert sorted(probe.calls) == ["1", "2"]
    assert claude.writes == []
    assert f"| Claude token 2 | - | {rqc.PROBE_FAILED} | usage_limit |" in text


def test_token_2_results_round_trip_and_carry_no_secret(monkeypatch):
    probe_env = {**CLAUDE_OPEN, "CLAUDE_CODE_OAUTH_TOKEN_2": TOKEN_2}
    probe_env["PROBE_ALL"] = "true"
    report = _probe_job(monkeypatch, _probes(claude=_by_token(LIMITED, OK)), probe_env)
    assert report.claude_2 is not None
    text = rqc.encode_report(report)
    assert TOKEN_2 not in text
    assert rqc.decode_report(text) == report
