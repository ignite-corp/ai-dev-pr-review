"""The Claude review honours an expired CLAUDE_FORCE_API_UNTIL at start (AT-3439).

The hourly reviewer quota check is not the only way back to OAuth: the
step that resolves force_api treats an UNTIL in the past as no force, so the
first review after the reset uses the subscription. CLAUDE_FORCE_API=true
with no UNTIL still forces the API path, as an operator's manual pin.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import switch_claude_auth as sca
import yaml
from tests_support import evaluate

_SINGLE = Path(__file__).resolve().parents[2] / "workflows/base-ai-review-single.yml"
_STEP = "Resolve Claude auth path"


def _steps() -> list[dict[str, Any]]:
    return yaml.safe_load(_SINGLE.read_text())["jobs"]["review"]["steps"]


def _step(name: str) -> dict[str, Any]:
    return next(s for s in _steps() if s.get("name") == name)


def _resolve(
    tmp_path: Path,
    force: str,
    until: str,
    *,
    primary: str = "",
    token_2: str = "false",
    key: str = "force_api",
) -> str:
    output = tmp_path / "output"
    output.write_text("")
    env = {
        "PATH": os.environ["PATH"],
        "FORCE_API": force,
        "FORCE_API_UNTIL": until,
        "PRIMARY_UNTIL": primary,
        "TOKEN_2_PRESENT": token_2,
        "GITHUB_OUTPUT": str(output),
    }
    result = subprocess.run(
        ["bash", "-e", "-c", _step(_STEP)["run"]],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    lines = [ln for ln in output.read_text().splitlines() if ln.startswith(f"{key}=")]
    assert len(lines) == 1, output.read_text()
    return lines[0].removeprefix(f"{key}=")


def _now() -> int:
    return int(time.time())


@pytest.mark.parametrize(
    ("force", "until", "expected"),
    [
        ("true", "", "true"),  # manual pin: no expiry
        ("true", "{future}", "true"),
        ("true", "{past}", "false"),  # expired: OAuth without the cron
        ("true", "not-an-int", "false"),  # restore deletes this too
        ("true", "99999999999999999999999", "false"),  # no shell overflow
        ("true", " {future}\n", "true"),  # surrounding whitespace
        ("true", "+{future}", "false"),  # as _epoch: plain digits only
        ("true", "{future_split}", "false"),  # inner whitespace is not stripped
        ("true", "{future}\u00a0", "false"),  # as _epoch: ASCII whitespace only
        ("false", "{future}", "false"),
        ("false", "", "false"),
    ],
)
def test_force_api_resolution(tmp_path: Path, force: str, until: str, expected: str):
    future = str(_now() + 3600)
    until = until.format(
        future=future, past=_now() - 60, future_split=future[:5] + " " + future[5:]
    )
    assert _resolve(tmp_path, force, until) == expected


def test_resolution_reads_both_org_vars():
    step = _step(_STEP)
    assert step["env"]["FORCE_API"] == "${{ vars.CLAUDE_FORCE_API == 'true' }}"
    assert step["env"]["FORCE_API_UNTIL"] == "${{ vars.CLAUDE_FORCE_API_UNTIL }}"
    assert step["if"] == "inputs.reviewer == 'claude'"


def test_claude_review_takes_force_api_from_the_resolution():
    names = [s.get("name") for s in _steps()]
    assert names.index(_STEP) < names.index("Run Claude review")
    step_id = _step(_STEP)["id"]
    forwarded = _step("Run Claude review")["with"]["force_api"]
    assert forwarded == f"${{{{ steps.{step_id}.outputs.force_api == 'true' }}}}"


# --- OAuth token 2 (AT-4839): CLAUDE_OAUTH_PRIMARY_UNTIL -------------------


@pytest.mark.parametrize(
    ("force", "until", "primary", "token_2", "expected"),
    [
        ("false", "", "{future}", "true", "true"),  # token 1 out: start on 2
        ("false", "", " {future}\n", "true", "true"),
        ("false", "", "{past}", "true", "false"),  # passed: back to token 1
        ("false", "", "not-an-int", "true", "false"),
        ("false", "", "+{future}", "true", "false"),
        ("false", "", "99999999999999999999999", "true", "false"),
        ("false", "", "", "true", "false"),
        ("false", "", "{future}", "false", "false"),  # no token 2: ignored
        # A CLAUDE_FORCE_API window says token 1 is out, whoever wrote it:
        # a caller with token 2 starts on it (AT-4839 review, round 4).
        ("true", "{future}", "{future}", "true", "true"),
        ("true", "{future}", "", "true", "true"),
        ("true", " {future}\n", "", "true", "true"),
        ("true", "{future}", "", "false", "false"),  # no token 2: API path
        ("true", "", "{future}", "true", "false"),  # manual pin
        ("true", "", "", "true", "false"),
        ("true", "{past}", "{future}", "true", "true"),  # API window over
        ("true", "{past}", "", "true", "false"),  # over: token 1, as today
        ("true", "not-an-epoch", "", "true", "false"),  # counts as expired
        ("true", "not-an-epoch", "{future}", "true", "true"),
    ],
)
def test_start_on_token_2_resolution(
    tmp_path: Path, force: str, until: str, primary: str, token_2: str, expected: str
):
    values = {"future": str(_now() + 3600), "past": str(_now() - 60)}
    result = _resolve(
        tmp_path,
        force,
        until.format(**values),
        primary=primary.format(**values),
        token_2=token_2,
        key="start_on_token_2",
    )
    assert result == expected


def test_a_manual_pin_still_forces_the_api_with_token_2(tmp_path: Path):
    future = str(_now() + 3600)
    assert _resolve(tmp_path, "true", "", primary=future, token_2="true") == "true"


def test_resolution_reads_the_primary_until_and_token_2s_presence():
    env = _step(_STEP)["env"]
    assert env["PRIMARY_UNTIL"] == "${{ vars.CLAUDE_OAUTH_PRIMARY_UNTIL }}"
    # Token 2 is tried only after token 1, so without token 1 it is not in
    # play at all (AT-4839 review, round 2).
    assert env["TOKEN_2_PRESENT"] == (
        "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN != '' && "
        "secrets.CLAUDE_CODE_OAUTH_TOKEN_2 != '' }}"
    )


def test_claude_review_takes_token_2_and_the_start_from_the_resolution():
    step_id = _step(_STEP)["id"]
    review = _step("Run Claude review")["with"]
    assert review["claude_code_oauth_token_2"] == (
        "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN_2 }}"
    )
    assert review["start_on_token_2"] == (
        f"${{{{ steps.{step_id}.outputs.start_on_token_2 == 'true' }}}}"
    )


def test_the_switch_reads_token_2s_log_and_how_the_review_started():
    env = _step("Switch Claude auth on usage limit")["env"]
    assert env["EXEC_FILE_2"] == (
        "${{ steps.claude-review.outputs.oauth_2_execution_file }}"
    )
    assert env["TOKEN_2"] == (
        "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN != '' && "
        "secrets.CLAUDE_CODE_OAUTH_TOKEN_2 != '' && "
        "steps.claude-auth.outputs.force_api != 'true' }}"
    )
    assert env["STARTED_ON_TOKEN_2"] == (
        "${{ steps.claude-auth.outputs.start_on_token_2 == 'true' }}"
    )


@pytest.mark.parametrize(
    ("token_1", "token_2", "force_api", "expected"),
    [
        # Token 2 in play: only token 1's kept log is token 1's. Without
        # it the last attempt's log may be token 2's, whose limit would be
        # recorded as token 1's (AT-4839 review, round 8).
        ("t1", "t2", "false", ""),
        # Otherwise exactly as before: the last attempt's log.
        ("t1", "", "false", "/last.json"),
        ("", "t2", "false", "/last.json"),
        ("t1", "t2", "true", "/last.json"),
    ],
)
def test_the_switch_reads_token_1s_log_only_from_its_kept_copy(
    token_1, token_2, force_api, expected
):
    expression = _step("Switch Claude auth on usage limit")["env"]["EXEC_FILE"]
    for name, value in (
        ("secrets.CLAUDE_CODE_OAUTH_TOKEN_2", token_2),
        ("secrets.CLAUDE_CODE_OAUTH_TOKEN", token_1),
    ):
        expression = expression.replace(name, repr(value))
    values = {
        "steps.claude-review.outputs.oauth_execution_file": "",
        "steps.claude-review.outputs.execution_file": "/last.json",
        "steps.claude-auth.outputs.force_api": force_api,
    }
    assert evaluate(expression, values) == expected
    values["steps.claude-review.outputs.oauth_execution_file"] = "/kept.json"
    assert evaluate(expression, values) == "/kept.json"


def test_token_2_is_an_optional_secret_of_single_and_the_orchestrator():
    workflows = _SINGLE.parent
    single = yaml.safe_load(_SINGLE.read_text())
    declared = single[True]["workflow_call"]["secrets"]["CLAUDE_CODE_OAUTH_TOKEN_2"]
    assert declared == {"required": False}
    orchestrator = yaml.safe_load(
        (workflows / "base-ai-review-orchestrator.yml").read_text()
    )
    declared = orchestrator[True]["workflow_call"]["secrets"]
    assert declared["CLAUDE_CODE_OAUTH_TOKEN_2"] == {"required": False}
    calls = [
        job
        for job in orchestrator["jobs"].values()
        if job.get("uses") == "./.github/workflows/base-ai-review-single.yml"
    ]
    assert len(calls) == 8
    for job in calls:
        assert job["secrets"]["CLAUDE_CODE_OAUTH_TOKEN_2"] == (
            "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN_2 }}"
        )


@pytest.mark.parametrize(
    ("force", "until", "token_2", "expected"),
    [
        ("true", "{future}", "true", "false"),  # window: token 2, not the key
        ("true", "{future}", "false", "true"),  # no token 2: as today
        ("true", "", "true", "true"),  # manual pin: the key
        ("true", "{past}", "true", "false"),
        ("true", "not-an-epoch", "true", "false"),
    ],
)
def test_force_api_with_token_2(
    tmp_path: Path, force: str, until: str, token_2: str, expected: str
):
    values = {"future": str(_now() + 3600), "past": str(_now() - 60)}
    result = _resolve(tmp_path, force, until.format(**values), token_2=token_2)
    assert result == expected


def test_a_window_from_a_caller_without_token_2_starts_token_2_callers_on_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Cross-caller (AT-4839 review, round 4): the org variables are shared,
    so a caller without token 2 that hits token 1's limit writes the
    CLAUDE_FORCE_API pair, and the next caller with token 2 must start on
    token 2 rather than bill the API key."""
    stored: dict[str, str] = {}
    reset = _now() + 3600
    monkeypatch.setattr(sca, "_get_org_var", lambda _t, n: stored.get(n))
    monkeypatch.setattr(
        sca, "_set_org_var", lambda _t, n, v: stored.__setitem__(n, v) is None
    )
    monkeypatch.setattr(sca, "_scan", lambda _e, _l, _n: reset)
    monkeypatch.setenv("TOKEN_2", "false")
    sca.detect_and_switch("corp-token")
    assert stored == {sca._UNTIL_VAR: str(reset), sca._FORCE_API_VAR: "true"}

    force = "true" if stored[sca._FORCE_API_VAR] == "true" else "false"
    until = stored[sca._UNTIL_VAR]
    with_2 = tmp_path / "with-2"
    with_2.mkdir()
    assert _resolve(with_2, force, until, token_2="true", key="start_on_token_2") == (
        "true"
    )
    assert _resolve(with_2, force, until, token_2="true") == "false"
    without_2 = tmp_path / "without-2"
    without_2.mkdir()
    assert _resolve(without_2, force, until, token_2="false") == "true"
