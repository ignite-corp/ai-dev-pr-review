"""Claude's quota chain with OAuth token 2: token 1 -> token 2 -> API key (AT-4839).

The composite is walked step by step: each step's `if` is evaluated on the
outcomes of the steps before it, the three action calls answer with the
outcome a scenario gives them, and the classifiers with the limit it gives
them. The same walk over v1.32.0's composite (a fixture, copied from the
tag) pins the feature-off invariant: with token 2 empty, every scenario
runs the same steps on the same credentials and ends in the same outputs
and failure code as before.
"""

from __future__ import annotations

import itertools
import os
from pathlib import Path
import subprocess
from typing import Any

import pytest
import yaml

from tests_support import evaluate

ROOT = Path(__file__).resolve().parents[3]
ACTION = ROOT / ".github/actions/claude-review/action.yml"
V1_32_0 = Path(__file__).parent / "fixtures/claude-review-action-v1.32.0.yml"
QUOTA = "included_quota_unavailable"

ATTEMPTS = ("claude-review", "claude-review-oauth2", "claude-review-api")
CLASSIFIERS = {
    "oauth-limit": "claude-review",
    "oauth2-limit": None,  # whichever attempt used token 2
    "api-limit": None,
}
# Credentials by label, so a test reads which one an attempt was given.
TOKEN_1, TOKEN_2, KEY = "token-1", "token-2", "key"


def load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())


def value(raw: object, values: dict[str, Any]) -> Any:
    """A `with:` value: an expression, or a literal such as ''."""
    text = str(raw)
    return evaluate(text, values) if text.startswith("${{") else text


def rendered(result: Any) -> str:
    """What the runner puts in env: a boolean as 'true'/'false'."""
    return str(result).lower() if isinstance(result, bool) else str(result)


def credential(step: dict[str, Any], values: dict[str, Any]) -> str:
    """The one credential an attempt runs on: the CLI prefers the API key
    when both are passed, so both being passed would be a defect."""
    key = value(step["with"]["anthropic_api_key"], values)
    token = value(step["with"]["claude_code_oauth_token"], values)
    assert not (key and token), f"{step['id']} passes both credentials"
    return key or token or "none"


def failure_code(env: dict[str, str]) -> str:
    step = next(s for s in load(ACTION)["runs"]["steps"] if s["id"] == "failure-code")
    output = Path(os.environ.get("TMPDIR", "/tmp")) / f"fc-{os.getpid()}"
    output.write_text("")
    try:
        subprocess.run(
            [
                "bash",
                "--noprofile",
                "--norc",
                "-e",
                "-o",
                "pipefail",
                "-c",
                step["run"],
            ],
            env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output), **env},
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return output.read_text().strip().removeprefix("failure_code=")
    finally:
        output.unlink()


KEEPS = {"keep-oauth-log": "oauth-limit", "keep-oauth2-log": "oauth2-limit"}


def walk(
    path: Path,
    *,
    force_api: str = "false",
    token_1: str = TOKEN_1,
    token_2: str = "",
    key: str = KEY,
    start_on_token_2: str = "false",
    outcomes: dict[str, str] | None = None,
    limited: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Run the composite's step graph. `outcomes` answers each action call
    that runs (default failure), `limited` each classifier (default no)."""
    outcomes = outcomes or {}
    limited = limited or {}
    action = load(path)
    values: dict[str, Any] = {
        "inputs.force_api": force_api,
        "inputs.claude_code_oauth_token": token_1,
        "inputs.claude_code_oauth_token_2": token_2,
        "inputs.anthropic_api_key": key,
        "inputs.start_on_token_2": start_on_token_2,
    }
    ran: list[tuple[str, str]] = []
    skipped: list[str] = []
    env: dict[str, str] = {}
    for step in action["runs"]["steps"]:
        sid = step["id"]
        condition = str(step.get("if", "")).strip()
        if condition and condition != "always()" and not evaluate(condition, values):
            values[f"steps.{sid}.outcome"] = "skipped"
            skipped.append(sid)
            continue
        if sid in ATTEMPTS:
            ran.append((sid, credential(step, values)))
            outcome = outcomes.get(sid, "failure")
            values[f"steps.{sid}.outcome"] = outcome
            values[f"steps.{sid}.outputs.execution_file"] = f"/tmp/{sid}.json"
            values[f"steps.{sid}.outputs.structured_output"] = (
                f"verdict-of-{sid}" if outcome == "success" else ""
            )
            continue
        values[f"steps.{sid}.outcome"] = "success"
        if sid in CLASSIFIERS:
            ran.append((sid, evaluate(step["env"]["EXEC_FILE"], values)))
            values[f"steps.{sid}.outputs.limited"] = (
                "true" if limited.get(sid) else "false"
            )
        elif sid.startswith("keep-"):
            # A keep step copies its attempt's log only when that attempt's
            # classifier found a limit.
            if values.get(f"steps.{KEEPS[sid]}.outputs.limited") == "true":
                values[f"steps.{sid}.outputs.path"] = f"/tmp/kept-{sid}.json"
        elif sid == "failure-code":
            env = {k: rendered(value(v, values)) for k, v in step["env"].items()}
            values["steps.failure-code.outputs.failure_code"] = failure_code(env)
    outputs = {
        name: evaluate(str(spec["value"]), values)
        for name, spec in action["outputs"].items()
    }
    return {"ran": ran, "skipped": skipped, "outputs": outputs}


# --- the feature-off invariant ----------------------------------------------

GRID = list(
    itertools.product(
        ["false", "true"],  # force_api
        [TOKEN_1, ""],  # token 1
        [KEY, ""],  # key
        ["false", "true"],  # start_on_token_2: a stale var must change nothing
        ["success", "failure"],  # first attempt
        [False, True],  # first attempt limited (oauth classifier)
        ["success", "failure"],  # API retry
        [False, True],  # API attempt limited
    )
)


@pytest.mark.parametrize(
    ("force", "token_1", "key", "start", "first", "first_limited", "api", "api_lim"),
    GRID,
)
def test_without_token_2_every_scenario_ends_as_in_v1_32_0(
    force: str,
    token_1: str,
    key: str,
    start: str,
    first: str,
    first_limited: bool,
    api: str,
    api_lim: bool,
) -> None:
    scenario: dict[str, Any] = {
        "force_api": force,
        "token_1": token_1,
        "key": key,
        "outcomes": {"claude-review": first, "claude-review-api": api},
        "limited": {"oauth-limit": first_limited, "api-limit": api_lim},
    }
    before = walk(V1_32_0, **scenario)
    after = walk(ACTION, start_on_token_2=start, **scenario)
    assert after["ran"] == before["ran"]
    new_outputs = {"oauth_2_execution_file"}
    assert set(after["outputs"]) == set(before["outputs"]) | new_outputs
    assert {k: v for k, v in after["outputs"].items() if k not in new_outputs} == (
        before["outputs"]
    )
    assert after["outputs"]["oauth_2_execution_file"] == ""


def test_the_old_steps_keep_their_ids_and_order() -> None:
    old = [s["id"] for s in load(V1_32_0)["runs"]["steps"]]
    new = [s["id"] for s in load(ACTION)["runs"]["steps"]]
    assert [i for i in new if i in old] == old


# --- token 1 -> token 2 -> API key ------------------------------------------


def test_token_1_limited_then_token_2_reviews() -> None:
    result = walk(
        ACTION,
        token_2=TOKEN_2,
        outcomes={"claude-review": "failure", "claude-review-oauth2": "success"},
        limited={"oauth-limit": True},
    )
    attempts = [r for r in result["ran"] if r[0] in ATTEMPTS]
    assert attempts == [("claude-review", TOKEN_1), ("claude-review-oauth2", TOKEN_2)]
    out = result["outputs"]
    assert out["structured_output"] == "verdict-of-claude-review-oauth2"
    assert out["execution_file"] == "/tmp/claude-review-oauth2.json"
    assert out["inner_outcome"] == "success"
    assert out["oauth_execution_file"] == "/tmp/kept-keep-oauth-log.json"
    assert out["oauth_2_execution_file"] == ""
    assert out["failure_code"] == ""


@pytest.mark.parametrize("token_2_limited", [True, False])
def test_token_2_failing_for_any_reason_goes_to_the_api_key(
    token_2_limited: bool,
) -> None:
    result = walk(
        ACTION,
        token_2=TOKEN_2,
        outcomes={
            "claude-review": "failure",
            "claude-review-oauth2": "failure",
            "claude-review-api": "success",
        },
        limited={"oauth-limit": True, "oauth2-limit": token_2_limited},
    )
    attempts = [r for r in result["ran"] if r[0] in ATTEMPTS]
    assert attempts == [
        ("claude-review", TOKEN_1),
        ("claude-review-oauth2", TOKEN_2),
        ("claude-review-api", KEY),
    ]
    # Token 2's classifier read token 2's log.
    assert ("oauth2-limit", "/tmp/claude-review-oauth2.json") in result["ran"]
    out = result["outputs"]
    assert out["structured_output"] == "verdict-of-claude-review-api"
    assert out["failure_code"] == ""
    assert out["oauth_2_execution_file"] == (
        "/tmp/kept-keep-oauth2-log.json" if token_2_limited else ""
    )


def test_both_tokens_limited_and_no_key_is_excluded() -> None:
    result = walk(
        ACTION,
        token_2=TOKEN_2,
        key="",
        limited={"oauth-limit": True, "oauth2-limit": True},
    )
    assert "claude-review-api" not in [r[0] for r in result["ran"]]
    assert result["outputs"]["failure_code"] == QUOTA


def test_token_2_failing_otherwise_with_no_key_stays_a_failure() -> None:
    result = walk(
        ACTION,
        token_2=TOKEN_2,
        key="",
        limited={"oauth-limit": True, "oauth2-limit": False},
    )
    assert result["outputs"]["failure_code"] == ""
    assert result["outputs"]["inner_outcome"] == "failure"


def test_token_2_reviewing_clears_token_1s_limit_with_no_key() -> None:
    result = walk(
        ACTION,
        token_2=TOKEN_2,
        key="",
        outcomes={"claude-review-oauth2": "success"},
        limited={"oauth-limit": True},
    )
    assert result["outputs"]["failure_code"] == ""


def test_token_1_failing_otherwise_does_not_try_token_2() -> None:
    result = walk(ACTION, token_2=TOKEN_2, limited={"oauth-limit": False})
    assert [r[0] for r in result["ran"] if r[0] in ATTEMPTS] == ["claude-review"]


# --- starting on token 2 ----------------------------------------------------


def test_a_review_started_on_token_2_succeeds_without_token_1() -> None:
    result = walk(
        ACTION,
        token_2=TOKEN_2,
        start_on_token_2="true",
        outcomes={"claude-review": "success"},
    )
    assert result["ran"] == [("claude-review", TOKEN_2)]
    assert result["outputs"]["structured_output"] == "verdict-of-claude-review"


@pytest.mark.parametrize("token_2_limited", [True, False])
def test_a_failed_start_on_token_2_goes_to_the_key_never_token_1(
    token_2_limited: bool,
) -> None:
    result = walk(
        ACTION,
        token_2=TOKEN_2,
        start_on_token_2="true",
        outcomes={"claude-review": "failure", "claude-review-api": "success"},
        limited={"oauth2-limit": token_2_limited},
    )
    assert [r for r in result["ran"] if r[0] in ATTEMPTS] == [
        ("claude-review", TOKEN_2),
        ("claude-review-api", KEY),
    ]
    # Token 1's classifier and log copy belong to token 1's attempt only.
    assert "oauth-limit" not in [r[0] for r in result["ran"]]
    assert ("oauth2-limit", "/tmp/claude-review.json") in result["ran"]
    assert result["outputs"]["oauth_execution_file"] == ""


def test_a_start_on_token_2_out_of_quota_with_no_key_is_excluded() -> None:
    result = walk(
        ACTION,
        token_2=TOKEN_2,
        key="",
        start_on_token_2="true",
        limited={"oauth2-limit": True},
    )
    assert result["outputs"]["failure_code"] == QUOTA


@pytest.mark.parametrize("token_1", [TOKEN_1, ""])
def test_starting_on_token_2_withholds_the_key(token_1: str) -> None:
    result = walk(
        ACTION,
        token_1=token_1,
        token_2=TOKEN_2,
        start_on_token_2="true",
        outcomes={"claude-review": "success"},
    )
    assert result["ran"] == [("claude-review", TOKEN_2)]


def test_force_api_beats_a_start_on_token_2() -> None:
    result = walk(
        ACTION,
        force_api="true",
        token_2=TOKEN_2,
        start_on_token_2="true",
        outcomes={"claude-review": "success"},
    )
    assert result["ran"] == [("claude-review", KEY)]


def test_a_start_on_token_2_without_token_2_starts_on_token_1() -> None:
    result = walk(
        ACTION, start_on_token_2="true", outcomes={"claude-review": "success"}
    )
    assert result["ran"] == [("claude-review", TOKEN_1)]


# --- the three action calls -------------------------------------------------

AUTH_KEYS = ("anthropic_api_key", "claude_code_oauth_token")


def test_the_three_attempts_run_the_same_pinned_action_with_the_same_arguments() -> (
    None
):
    steps = {s["id"]: s for s in load(ACTION)["runs"]["steps"]}
    first = steps["claude-review"]
    for sid in ("claude-review-oauth2", "claude-review-api"):
        retry = steps[sid]
        assert retry["uses"] == first["uses"]
        assert retry["env"] == first["env"]
        assert retry.get("continue-on-error") is True
        assert {k: v for k, v in retry["with"].items() if k not in AUTH_KEYS} == {
            k: v for k, v in first["with"].items() if k not in AUTH_KEYS
        }
    assert steps["claude-review-oauth2"]["with"]["anthropic_api_key"] == ""
    assert steps["claude-review-oauth2"]["with"]["claude_code_oauth_token"] == (
        "${{ inputs.claude_code_oauth_token_2 }}"
    )


def keep(step_id: str, tmp_path: Path, **env: str) -> tuple[Path, str]:
    temp = tmp_path / "runner-temp"
    temp.mkdir()
    shared = temp / "claude-execution-output.json"
    shared.write_text("log")
    output = tmp_path / "out"
    output.write_text("")
    step = next(s for s in load(ACTION)["runs"]["steps"] if s["id"] == step_id)
    subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
        env={
            "PATH": os.environ["PATH"],
            "RUNNER_TEMP": str(temp),
            "GITHUB_OUTPUT": str(output),
            "EXEC_FILE": str(shared),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return shared, output.read_text()


def test_token_1s_log_leaves_the_shared_path_before_token_2_writes_there(
    tmp_path: Path,
) -> None:
    shared, out = keep(
        "keep-oauth-log", tmp_path, API_KEY_PRESENT="false", TOKEN_2_PRESENT="true"
    )
    assert not shared.exists()
    assert out.startswith("path=") and out.strip().endswith(
        "claude-oauth-execution.json"
    )


@pytest.mark.parametrize(("key", "removed"), [("true", True), ("false", False)])
def test_token_2s_log_is_kept_and_moved_only_before_the_api_retry(
    tmp_path: Path, key: str, removed: bool
) -> None:
    shared, out = keep("keep-oauth2-log", tmp_path, API_KEY_PRESENT=key, LIMITED="true")
    assert shared.exists() is not removed
    assert out.strip().endswith("claude-oauth2-execution.json")


def test_token_2s_log_leaves_the_shared_path_when_it_failed_otherwise() -> None:
    # Token 2 failed without a limit and the API retry runs: its log must
    # not stay where the retry's own would be (AT-4839 review).
    result = walk(
        ACTION,
        token_2=TOKEN_2,
        outcomes={"claude-review-oauth2": "failure", "claude-review-api": "failure"},
        limited={"oauth-limit": True, "oauth2-limit": False},
    )
    assert "keep-oauth2-log" not in result["skipped"]
    assert ("claude-review-api", KEY) in result["ran"]
    assert result["outputs"]["oauth_2_execution_file"] == ""


def test_an_unlimited_token_2_log_is_removed_but_not_kept(tmp_path: Path) -> None:
    shared, out = keep(
        "keep-oauth2-log", tmp_path, API_KEY_PRESENT="true", LIMITED="false"
    )
    assert not shared.exists()
    assert "path=" not in out


def test_token_2s_log_path_is_worked_out_once() -> None:
    steps = {s["id"]: s for s in load(ACTION)["runs"]["steps"]}
    assert steps["keep-oauth2-log"]["env"]["EXEC_FILE"] == (
        "${{ steps.oauth2-limit.outputs.exec_file }}"
    )
    assert (
        'echo "exec_file=$EXEC_FILE" >> "$GITHUB_OUTPUT"'
        in (steps["oauth2-limit"]["run"])
    )


def test_self_review_passes_token_2_to_the_orchestrator() -> None:
    """Self-review gets the chain too: its local orchestrator declares the secret."""
    self_review = load(ROOT / ".github/workflows/self-review.yml")
    orchestrator = ROOT / ".github/workflows/base-ai-review-orchestrator.yml"
    # PyYAML reads the `on:` key as True.
    declared = yaml.safe_load(orchestrator.read_text())[True]["workflow_call"]
    assert "CLAUDE_CODE_OAUTH_TOKEN_2" in declared["secrets"]
    assert self_review["jobs"]["review"]["secrets"]["CLAUDE_CODE_OAUTH_TOKEN_2"] == (
        "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN_2 }}"
    )
