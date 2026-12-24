"""prepare's approval carry-over decision (AT-4820).

carry_over.py publishes this head's diff id and review configuration id on
every reviewed head, and carries an earlier head's approval only when the
caller's record matches both exactly, names the configured roster, met the
approval quorum, and formal verdict reviews are on. Everything else -- no
record, a malformed one, a different diff, an unknown id, a changed
configuration -- reviews in full, as before.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests_support import _GIT_ENV, _commit, _git, _step

import carry_over

WORKFLOWS = Path(__file__).resolve().parents[2] / "workflows"
ROSTER = ("claude", "codex", "gemini", "copilot")
ORIGIN = "1" * 40
DIFF = "2" * 40
CONFIG = "3" * 64


def record(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "version": 1,
        "origin_head": ORIGIN,
        "diff_id": DIFF,
        "config_id": CONFIG,
        "expected": list(ROSTER),
        "responded": ["claude", "codex", "gemini"],
        "quota_unavailable": ["copilot"],
    }
    value.update(overrides)
    return value


def text(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


def decide(candidate_text: str, **overrides: Any) -> str | None:
    kwargs: dict[str, Any] = {
        "reviewers": ROSTER,
        "diff_id": DIFF,
        "config_id": CONFIG,
        "auto_approve": True,
    }
    kwargs.update(overrides)
    return carry_over.refusal(carry_over.parse_candidate(candidate_text), **kwargs)


def test_same_diff_and_configuration_carries() -> None:
    assert decide(text(record())) is None


def test_a_full_roster_record_carries_too() -> None:
    full = record(responded=list(ROSTER), quota_unavailable=[])
    assert decide(text(full)) is None


def test_a_different_diff_reviews_in_full() -> None:
    assert decide(text(record()), diff_id="4" * 40) is not None


@pytest.mark.parametrize("field", ["diff_id", "config_id"])
def test_an_id_that_could_not_be_computed_reviews_in_full(field: str) -> None:
    assert decide(text(record()), **{field: ""}) is not None


def test_a_changed_configuration_reviews_in_full() -> None:
    assert decide(text(record()), config_id="5" * 64) is not None


def test_a_changed_roster_reviews_in_full() -> None:
    reordered = ("codex", "claude", "gemini", "copilot")
    assert decide(text(record()), reviewers=reordered) is not None
    assert decide(text(record()), reviewers=ROSTER[:3]) is not None


def test_formal_reviews_off_never_carries() -> None:
    assert decide(text(record()), auto_approve=False) is not None


def test_a_record_under_the_approval_quorum_is_not_carried() -> None:
    short = record(responded=["claude", "codex"], quota_unavailable=["copilot"])
    assert decide(text(short)) is not None


@pytest.mark.parametrize(
    "candidate",
    [
        "",
        "not json",
        "[]",
        text(record(version=2)),
        text(record(version=True)),
        text(record(version="1")),
        text(record(origin_head="A" * 40)),
        text(record(origin_head="1" * 39)),
        text(record(diff_id="2" * 64)),
        text(record(config_id="3" * 40)),
        text(record(expected=["claude", "codex", "gemini", "someone"])),
        text(record(expected=["claude", "claude", "codex", "gemini"])),
        text(record(responded=["claude", "codex", "gemini", "gemini"])),
        text(record(expected="claude")),
        text(record(responded=["claude", "codex", "gemini", "copilot"])),
        text(record(expected=["claude", "codex", "gemini"])),
        text({**record(), "verdict": "approve"}),
        text({k: v for k, v in record().items() if k != "quota_unavailable"}),
    ],
    ids=[
        "empty",
        "not-json",
        "not-an-object",
        "other-version",
        "bool-version",
        "string-version",
        "uppercase-head",
        "short-head",
        "long-diff-id",
        "short-config-id",
        "unknown-reviewer",
        "duplicate-expected",
        "duplicate-responded",
        "expected-not-a-list",
        "responded-and-quota-overlap",
        "quota-outside-expected",
        "extra-key",
        "missing-key",
    ],
)
def test_a_malformed_record_is_not_a_candidate(candidate: str) -> None:
    assert carry_over.parse_candidate(candidate) is None
    assert decide(candidate) is not None


def config(**overrides: Any) -> str:
    kwargs: dict[str, Any] = {
        "scripts_commit": "6" * 40,
        "reviewers": ROSTER,
        "system_prompt": b"system\n",
        "checklist": b"checklist\n",
        "lens_ignore": b"",
        "verdict_policy": dict.fromkeys(carry_over.VERDICT_POLICY_KEYS, ""),
    }
    kwargs.update(overrides)
    return carry_over.config_id(**kwargs)


@pytest.mark.parametrize(
    "change",
    [
        {"scripts_commit": "7" * 40},
        {"reviewers": ROSTER[:3]},
        {"reviewers": ("codex", "claude", "gemini", "copilot")},
        {"system_prompt": b"system \n"},
        {"checklist": b"checklist\n\n"},
        {"lens_ignore": b"docs/\n"},
        *(
            {
                "verdict_policy": {
                    **dict.fromkeys(carry_over.VERDICT_POLICY_KEYS, ""),
                    key: "1",
                }
            }
            for key in carry_over.VERDICT_POLICY_KEYS
        ),
    ],
    ids=[
        "release",
        "roster",
        "roster-order",
        "prompt",
        "checklist",
        "lens-ignore",
        *(f"policy-{key}" for key in carry_over.VERDICT_POLICY_KEYS),
    ],
)
def test_every_configuration_input_moves_the_id(change: dict[str, Any]) -> None:
    assert config(**change) != config()


def test_the_configuration_id_is_stable_and_hex() -> None:
    assert config() == config()
    assert carry_over.is_config_id(config())


@pytest.mark.parametrize(
    ("expected", "responded", "met"),
    [(3, 3, True), (3, 2, False), (4, 3, True), (4, 2, False), (2, 2, False)],
)
def test_the_quorum_is_the_aggregates(expected: int, responded: int, met: bool) -> None:
    assert carry_over.approval_quorum(expected, responded) is met


# --- evaluate(): the script as prepare runs it -------------------------------


@pytest.fixture
def prepared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A workspace shaped like prepare's after 'Extract diff and context'."""
    monkeypatch.chdir(tmp_path)
    scripts = tmp_path / ".ai-dev-pr-review"
    scripts.mkdir()
    _git(scripts, "init", "-q")
    commit = _commit(scripts, "release", {"README": "scripts\n"})
    temp = tmp_path / "runner-temp"
    temp.mkdir()
    (temp / "lens-diff-id").write_text(DIFF + "\n")
    (temp / "system.md").write_bytes(b"system\n")
    (temp / "checklist.md").write_bytes(b"checklist\n")
    env = {
        "REVIEWERS": text(list(ROSTER)),
        "ALLOW_AUTO_APPROVE": "true",
        "DIFF_ID_FILE": str(temp / "lens-diff-id"),
        "SYSTEM_PROMPT_FILE": str(temp / "system.md"),
        "CHECKLIST_FILE": str(temp / "checklist.md"),
        "CARRY_OVER_FROM": "",
    }
    expected_config = config(scripts_commit=commit)
    env["_EXPECTED_CONFIG"] = expected_config
    return env


def test_no_input_publishes_the_ids_and_carries_nothing(
    prepared: dict[str, str],
) -> None:
    outputs = carry_over.evaluate(prepared)
    assert outputs == {
        "diff_id": DIFF,
        "config_id": prepared["_EXPECTED_CONFIG"],
        "carried_from": "",
    }


def test_a_matching_record_is_carried(
    prepared: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    prepared["CARRY_OVER_FROM"] = text(record(config_id=prepared["_EXPECTED_CONFIG"]))
    outputs = carry_over.evaluate(prepared)
    assert outputs["carried_from"] == ORIGIN
    assert f"approval of {ORIGIN} carried over" in capsys.readouterr().out


def test_a_tightened_verdict_policy_reviews_the_head_again(
    prepared: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    # The origin round approved under CRITICAL_THRESHOLD=2; the same payload
    # would not approve under 1, so the record must not carry (codex, PR 337).
    prepared["CRITICAL_THRESHOLD"] = "2"
    origin = carry_over.evaluate(prepared)["config_id"]
    capsys.readouterr()
    prepared["CRITICAL_THRESHOLD"] = "1"
    prepared["CARRY_OVER_FROM"] = text(record(config_id=origin))
    outputs = carry_over.evaluate(prepared)
    assert outputs["config_id"] != origin
    assert outputs["carried_from"] == ""
    assert "lens-ignore or verdict policy)" in capsys.readouterr().out


def test_a_record_from_another_configuration_is_reviewed(
    prepared: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    prepared["CARRY_OVER_FROM"] = text(record())
    assert carry_over.evaluate(prepared)["carried_from"] == ""
    assert "review configuration changed" in capsys.readouterr().out


def test_a_lens_ignore_file_enters_the_configuration(
    prepared: dict[str, str], tmp_path: Path
) -> None:
    rules = tmp_path / ".github" / "lens-ignore"
    rules.parent.mkdir()
    rules.write_text("docs/\n")
    assert carry_over.evaluate(prepared)["config_id"] == config(
        scripts_commit=_git(tmp_path / ".ai-dev-pr-review", "rev-parse", "HEAD"),
        lens_ignore=b"docs/\n",
    )


@pytest.mark.parametrize(
    "missing", ["DIFF_ID_FILE", "SYSTEM_PROMPT_FILE", "CHECKLIST_FILE"]
)
def test_an_unreadable_input_empties_its_id_and_carries_nothing(
    prepared: dict[str, str], tmp_path: Path, missing: str
) -> None:
    prepared["CARRY_OVER_FROM"] = text(record(config_id=prepared["_EXPECTED_CONFIG"]))
    prepared[missing] = str(tmp_path / "absent")
    outputs = carry_over.evaluate(prepared)
    assert outputs["carried_from"] == ""
    key = "diff_id" if missing == "DIFF_ID_FILE" else "config_id"
    assert outputs[key] == ""


def test_a_scripts_checkout_that_is_no_git_tree_empties_the_config_id(
    prepared: dict[str, str], tmp_path: Path
) -> None:
    prepared["SCRIPTS_CHECKOUT"] = str(tmp_path / "runner-temp")
    assert carry_over.evaluate(prepared)["config_id"] == ""


def test_a_malformed_diff_id_file_is_unknown(
    prepared: dict[str, str], tmp_path: Path
) -> None:
    Path(prepared["DIFF_ID_FILE"]).write_bytes(b"\xff\xfe not an id")
    assert carry_over.evaluate(prepared)["diff_id"] == ""


def test_main_writes_one_line_per_output(
    prepared: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "github-output"
    for key, value in prepared.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv(
        "CARRY_OVER_FROM",
        # Newlines and workflow-command text in the input never reach the
        # outputs: only validated ids do.
        text(record(config_id=prepared["_EXPECTED_CONFIG"]))
        + "\ncarried_from=evil\n::error::x",
    )
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    carry_over.main()
    assert output.read_text().splitlines() == [
        f"diff_id={DIFF}",
        f"config_id={prepared['_EXPECTED_CONFIG']}",
        "carried_from=",
    ]


# --- the workflow wiring -------------------------------------------------------


def _workflow(name: str) -> Any:
    return yaml.safe_load((WORKFLOWS / f"base-ai-review-{name}.yml").read_text())


def test_keeping_the_prompts_for_the_id_never_fails_prepare() -> None:
    # The step runs under bash -e: an unguarded cp on a full or unwritable
    # RUNNER_TEMP would fail prepare, which the id must never do (claude,
    # PR 337 round 4). A failed copy leaves the id empty instead.
    run = _step("Extract diff and context")["run"]
    copy = run[run.index('cp "$part"') :].split("\n", 2)
    assert copy[0].endswith("\\")
    assert copy[1].strip().startswith("|| echo ")


def test_the_carry_step_runs_only_when_neither_skip_did() -> None:
    step = _step("Decide approval carry-over")
    assert step["if"] == (
        "steps.size-check.outputs.skip == 'false'"
        " && steps.policy.outputs.policy_skipped != 'true'"
    )


def test_a_carried_head_skips_the_reviewers_through_the_existing_gate() -> None:
    outputs = _workflow("prepare")["jobs"]["prepare"]["outputs"]
    assert "steps.carry.outputs.carried_from != ''" in outputs["skip"]
    # A size skip still wins as today: the carry step does not run then, and
    # size_skipped is the size step's alone.
    assert outputs["size_skipped"] == "${{ steps.size-check.outputs.skip }}"
    for key in ("diff_id", "config_id", "carried_from"):
        assert outputs[key] == f"${{{{ steps.carry.outputs.{key} }}}}"


def test_formal_reviews_are_judged_by_the_aggregates_expression() -> None:
    carry = _step("Decide approval carry-over")["env"]["ALLOW_AUTO_APPROVE"]
    aggregate_steps = _workflow("aggregate")["jobs"]["aggregate"]["steps"]
    posting = next(s for s in aggregate_steps if s.get("id") == "aggregate")
    assert carry == posting["env"]["ALLOW_AUTO_APPROVE"]


def test_the_verdict_policy_is_read_with_the_aggregates_expressions() -> None:
    carry = _step("Decide approval carry-over")["env"]
    aggregate_steps = _workflow("aggregate")["jobs"]["aggregate"]["steps"]
    posting = next(s for s in aggregate_steps if s.get("id") == "aggregate")
    for key in carry_over.VERDICT_POLICY_KEYS:
        assert carry[key] == posting["env"][key], key


def test_the_minimum_response_count_is_the_aggregates() -> None:
    assert [carry_over.minimum_responses(n) for n in (1, 2, 3, 4, 5)] == [1, 1, 2, 2, 3]


def test_the_orchestrator_forwards_the_input_and_defaults_to_empty() -> None:
    orchestrator = _workflow("orchestrator")
    events = orchestrator.get("on", orchestrator.get(True))
    assert events["workflow_call"]["inputs"]["carry_over_from"]["default"] == ""
    jobs = orchestrator["jobs"]
    assert jobs["prepare"]["with"]["carry_over_from"] == "${{ inputs.carry_over_from }}"
    passed = jobs["aggregate"]["with"]
    assert passed["carry_over_from"] == "${{ inputs.carry_over_from }}"
    for key in ("carried_from", "diff_id", "config_id"):
        assert passed[key] == f"${{{{ needs.prepare.outputs.{key} }}}}"


def _run_carry_step(
    tmp_path: Path, script: str | None
) -> subprocess.CompletedProcess[str]:
    if script is not None:
        scripts = tmp_path / ".ai-dev-pr-review" / ".github" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "carry_over.py").write_text(script)
    output = tmp_path / "github-output"
    output.touch()
    env = dict(_GIT_ENV)
    env.update(GITHUB_OUTPUT=str(output), RUNNER_TEMP=str(tmp_path))
    return subprocess.run(
        ["bash", "-e", "-c", _step("Decide approval carry-over")["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_a_pinned_checkout_without_the_script_carries_nothing(tmp_path: Path) -> None:
    result = _run_carry_step(tmp_path, None)
    assert result.returncode == 0, result.stderr
    assert "carry_over.py not in pinned checkout" in result.stdout
    assert (tmp_path / "github-output").read_text().splitlines() == [
        "diff_id=",
        "config_id=",
        "carried_from=",
    ]


def test_a_failing_script_never_fails_prepare(tmp_path: Path) -> None:
    result = _run_carry_step(tmp_path, "raise SystemExit(3)\n")
    assert result.returncode == 0, result.stderr
    assert "reviewing this head in full" in result.stdout
    assert (tmp_path / "github-output").read_text() == ""
