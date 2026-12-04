"""Execute the selected Actions boundaries without credentials or provider calls."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import re
import socket
import shutil
import shlex
import subprocess
import sys
import tarfile
from typing import Any
from unittest.mock import Mock

import pytest
import yaml

import aggregate_reviews

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / ".github/scripts"
WORKFLOWS = ROOT / ".github/workflows"
ALL = ("claude", "codex", "gemini", "copilot")
DEFAULT = ALL[:3]
OK = {"summary": "Reviewed", "status": "ok", "early_exit": False, "issues": []}
DIGEST = "aba1f06f27bc0447656647f76e0a4cf58b4b2a341c75ff04a750982b6aeb6bd2"


def workflow(name: str) -> dict[Any, Any]:
    return yaml.safe_load((WORKFLOWS / f"{name}.yml").read_text())


def step(name: str, base: str = "single") -> dict[str, Any]:
    jobs = workflow(f"base-ai-review-{base}")["jobs"]
    return next(s for s in jobs[next(iter(jobs))]["steps"] if s.get("name") == name)


def evaluate(expression: str, values: dict[str, Any], cancelled: bool = False) -> Any:
    """Only the small expression subset actually used by the slot graph."""
    expression = expression.removeprefix("${{").removesuffix("}}")
    expression = expression.replace("!cancelled()", repr(not cancelled))
    expression = re.sub(
        r"(?:needs|vars|inputs|secrets)\.[A-Za-z0-9_.-]+",
        lambda match: repr(values.get(match[0], "")),
        expression,
    )
    expression = expression.replace("&&", " and ").replace("||", " or ")
    assert not re.search(r"needs\.|vars\.|inputs\.|secrets\.|cancelled\(", expression)
    return eval(expression, {"__builtins__": {}}, {})


def shell(
    script: str, directory: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=directory,
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def read_outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def prepare_roster(directory: Path, raw: str) -> subprocess.CompletedProcess[str]:
    trusted = directory / ".ai-dev-pr-review/.github/scripts"
    trusted.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SCRIPTS / "reviewer_roster.py", trusted)
    return shell(
        step("Validate ordered reviewer roster", "prepare")["run"],
        directory,
        {"REVIEWERS": raw, "GITHUB_OUTPUT": str(directory / "outputs")},
    )


def slot_values(names: tuple[str, ...], mode: str) -> dict[str, Any]:
    return {
        "vars.REVIEW_MODE": mode,
        "needs.prepare.outputs.skip": "false",
        **{
            f"needs.prepare.outputs.reviewer_{i}": names[i - 1]
            if i <= len(names)
            else ""
            for i in range(1, 5)
        },
    }


@pytest.mark.parametrize(
    ("name", "nested"),
    [
        ("review_mode", "aggregate"),
        ("review_mode", "prepare"),
        ("pr_size_limit", "prepare"),
        ("allow_auto_approve", "aggregate"),
        ("allow_auto_approve", "prepare"),
    ],
)
def test_optional_settings_reach_the_workflow_that_reads_them(
    name: str, nested: str
) -> None:
    orchestrator = workflow("base-ai-review-orchestrator")
    for document in (orchestrator, workflow(f"base-ai-review-{nested}")):
        declared = document[True]["workflow_call"]["inputs"][name]
        assert declared["type"] == "string"
        assert declared["required"] is False
        assert declared["default"] == ""
    assert orchestrator["jobs"][nested]["with"][name] == f"${{{{ inputs.{name} }}}}"


@pytest.mark.parametrize("variable", ["", "parallel", "sequential"])
@pytest.mark.parametrize("override", ["", "parallel", "sequential"])
def test_mode_override_selects_jobs_and_aggregate_consistently(
    variable: str, override: str
) -> None:
    jobs = workflow("base-ai-review-orchestrator")["jobs"]
    values = slot_values(DEFAULT, variable)
    values["inputs.review_mode"] = override
    effective = override or variable or "parallel"
    for i in range(1, 5):
        for suffix in ("p", "s"):
            values[f"needs.review-{i}-{suffix}.result"] = f"{suffix}-slot-{i}"
            values[f"needs.review-{i}-{suffix}.outputs.early_exit"] = "false"
            for provider in ALL:
                values[f"needs.review-{i}-{suffix}.outputs.{provider}_failure"] = (
                    f"{suffix}-{provider}-{i}"
                )
            selected = bool(evaluate(jobs[f"review-{i}-{suffix}"]["if"], values))
            assert selected is (i <= len(DEFAULT) and suffix == effective[0])
    for i, provider in enumerate(DEFAULT, 1):
        assert evaluate(jobs["aggregate"]["with"][f"{provider}_result"], values) == (
            f"{effective[0]}-slot-{i}"
        )
        assert evaluate(jobs["aggregate"]["with"][f"{provider}_failure"], values) == (
            f"{effective[0]}-{provider}-{i}"
        )
    forwarded = evaluate(jobs["aggregate"]["with"]["review_mode"], values)
    assert (
        evaluate(
            step("Aggregate and post verdict", "aggregate")["env"]["REVIEW_MODE"],
            {"inputs.review_mode": forwarded, "vars.REVIEW_MODE": variable},
        )
        == effective
    )


@pytest.mark.parametrize("value", ["", "parallel", "sequential"])
def test_valid_mode_override_can_finish_prepare(tmp_path: Path, value: str) -> None:
    validation = step("Validate review mode override", "prepare")
    assert validation["env"]["REVIEW_MODE_INPUT"] == "${{ inputs.review_mode }}"
    result = shell(validation["run"], tmp_path, {"REVIEW_MODE_INPUT": value})
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "value", ["other", "PARALLEL", "$(touch owned)", "parallel\n::error::injected"]
)
def test_invalid_mode_override_fails_prepare_without_interpolation(
    tmp_path: Path, value: str
) -> None:
    validation = step("Validate review mode override", "prepare")
    result = shell(validation["run"], tmp_path, {"REVIEW_MODE_INPUT": value})
    assert result.returncode == 1
    assert "Invalid review_mode input" in result.stdout
    assert value not in result.stdout
    assert not (tmp_path / "owned").exists()


@pytest.mark.parametrize("variable", ["", "false", "true"])
@pytest.mark.parametrize("override", ["", "false", "true"])
def test_auto_approve_override_cannot_enable_a_disabled_posting_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, override: str
) -> None:
    jobs = workflow("base-ai-review-orchestrator")["jobs"]
    validation = step("Validate auto-approve override", "prepare")
    assert validation["env"]["AUTO_APPROVE_INPUT"] == "${{ inputs.allow_auto_approve }}"
    validation_result = shell(
        validation["run"], tmp_path, {"AUTO_APPROVE_INPUT": override}
    )
    assert validation_result.returncode == 0, validation_result.stderr
    forwarded = evaluate(
        jobs["aggregate"]["with"]["allow_auto_approve"],
        {"inputs.allow_auto_approve": override},
    )
    effective = evaluate(
        step("Aggregate and post verdict", "aggregate")["env"]["ALLOW_AUTO_APPROVE"],
        {"inputs.allow_auto_approve": forwarded, "vars.ALLOW_AUTO_APPROVE": variable},
    )
    monkeypatch.setenv("ALLOW_AUTO_APPROVE", effective)
    monkeypatch.setenv("PR_NUMBER", "42")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/repository")
    monkeypatch.setattr(
        aggregate_reviews, "_fold_prior_round_items", lambda *a, **k: []
    )
    comment = Mock(return_value=True)
    review = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(aggregate_reviews, "_post_comment", comment)
    monkeypatch.setattr(aggregate_reviews, "_submit_review", review)
    assert aggregate_reviews.post_verdict(
        "Clean review",
        "approve",
        comment_only=aggregate_reviews._is_comment_only(),
        unreviewed_majors=0,
    )
    enabled = variable == "true" and override != "false"
    assert review.called is enabled
    assert comment.called is not enabled


@pytest.mark.parametrize(
    "value",
    [
        "flase",
        "no",
        "0",
        "off",
        "FALSE",
        "TRUE",
        " false",
        "$(touch owned)",
        "'\"; touch owned; #",
        "false\n::warning::forged",
    ],
)
def test_invalid_auto_approve_override_blocks_prepare_without_echoing_input(
    tmp_path: Path, value: str
) -> None:
    validation = step("Validate auto-approve override", "prepare")
    assert "inputs.allow_auto_approve" not in validation["run"]
    result = shell(validation["run"], tmp_path, {"AUTO_APPROVE_INPUT": value})
    assert result.returncode == 1
    assert result.stdout == (
        "::error::Invalid allow_auto_approve input (must be true or false)\n"
    )
    assert "::warning::forged" not in result.stdout
    assert not (tmp_path / "owned").exists()


def run_direct_aggregate_settings(
    tmp_path: Path, mode: str, approval: str, variable: str = "true"
) -> subprocess.CompletedProcess[str]:
    """Execute the workflow guard and its real posting command with a local sink."""
    steps = workflow("base-ai-review-aggregate")["jobs"]["aggregate"]["steps"]
    guard = next(
        (s for s in steps if s.get("name") == "Validate aggregate setting overrides"),
        {},
    )
    post = step("Aggregate and post verdict", "aggregate")
    sink = tmp_path / ".ai-dev-pr-review/.github/scripts/aggregate_reviews.py"
    sink.parent.mkdir(parents=True)
    sink.write_text(
        "from pathlib import Path\nimport os\n"
        "Path('posting-command-ran').write_text(os.environ['ALLOW_AUTO_APPROVE'])\n"
    )
    return shell(
        str(guard.get("run", "")) + "\n" + post["run"],
        tmp_path,
        {
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
            "REVIEW_MODE_INPUT": mode,
            "AUTO_APPROVE_INPUT": approval,
            "LENS_TARGET_REPOSITORY": "example/repository",
            "ALLOW_AUTO_APPROVE": evaluate(
                post["env"]["ALLOW_AUTO_APPROVE"],
                {
                    "inputs.allow_auto_approve": approval,
                    "vars.ALLOW_AUTO_APPROVE": variable,
                },
            ),
        },
    )


@pytest.mark.parametrize(
    ("mode", "approval"),
    [
        ("sequental", ""),
        ("PARALLEL", ""),
        ("$(touch owned)", ""),
        ("parallel\n::warning::forged", ""),
        ("", "flase"),
        ("", "no"),
        ("", "0"),
        ("", "off"),
        ("", "FALSE"),
        ("", "'\"; touch owned; #"),
        ("", "false\n::warning::forged"),
    ],
)
def test_invalid_direct_aggregate_input_cannot_reach_posting(
    tmp_path: Path, mode: str, approval: str
) -> None:
    result = run_direct_aggregate_settings(tmp_path, mode, approval)
    assert result.returncode == 1
    name, values = (
        ("review_mode", "parallel or sequential")
        if mode
        else ("allow_auto_approve", "true or false")
    )
    assert result.stdout == f"::error::Invalid {name} input (must be {values})\n"
    assert not (tmp_path / "posting-command-ran").exists()
    assert not (tmp_path / "owned").exists()


@pytest.mark.parametrize("mode", ["", "parallel", "sequential"])
@pytest.mark.parametrize("approval", ["", "true", "false"])
@pytest.mark.parametrize("variable", ["false", "true"])
def test_valid_direct_aggregate_input_preserves_posting_permission(
    tmp_path: Path, mode: str, approval: str, variable: str
) -> None:
    result = run_direct_aggregate_settings(tmp_path, mode, approval, variable)
    assert result.returncode == 0, result.stderr
    expected = "false" if approval == "false" else variable
    assert (tmp_path / "posting-command-ran").read_text() == expected


def test_aggregate_guards_inputs_before_every_posting_step() -> None:
    steps = workflow("base-ai-review-aggregate")["jobs"]["aggregate"]["steps"]
    guard = steps[0]
    assert guard["name"] == "Validate aggregate setting overrides"
    assert "if" not in guard
    assert guard["env"] == {
        "REVIEW_MODE_INPUT": "${{ inputs.review_mode }}",
        "AUTO_APPROVE_INPUT": "${{ inputs.allow_auto_approve }}",
    }
    assert "inputs." not in guard["run"]
    for name in ("Report a skip by design", "Aggregate and post verdict"):
        condition = step(name, "aggregate")["if"]
        assert not re.search(r"\b(always|success|failure|cancelled)\s*\(", condition)


@pytest.mark.parametrize("size", range(1, 5))
def test_every_supported_order_dispatches_exactly_its_selected_slots(
    tmp_path: Path, size: int
) -> None:
    jobs = workflow("base-ai-review-orchestrator")["jobs"]
    for names in itertools.permutations(ALL, size):
        result = prepare_roster(tmp_path, json.dumps(names))
        assert result.returncode == 0, result.stderr
        outputs = read_outputs(tmp_path / "outputs")
        assert json.loads(outputs["reviewers"]) == list(names)
        for mode in ("parallel", "sequential"):
            values = slot_values(names, mode)
            for i in range(1, 5):
                assert (
                    outputs[f"reviewer_{i}"]
                    == values[f"needs.prepare.outputs.reviewer_{i}"]
                )
                values[f"needs.review-{i}-s.result"] = "success"
                values[f"needs.review-{i}-s.outputs.early_exit"] = "false"
                for suffix in ("p", "s"):
                    job = jobs[f"review-{i}-{suffix}"]
                    expected = i <= size and suffix == mode[0]
                    assert bool(evaluate(job["if"], values)) is expected
                    if expected:
                        assert evaluate(job["with"]["reviewer"], values) == names[i - 1]


def test_default_remains_three_and_invalid_rosters_cannot_dispatch(
    tmp_path: Path,
) -> None:
    orchestrator = workflow("base-ai-review-orchestrator")
    declared = orchestrator[True]["workflow_call"]["inputs"]["reviewers"]["default"]
    assert json.loads(declared) == list(DEFAULT)
    for raw in (
        "",
        "[]",
        "null",
        '["copilot","copilot"]',
        '["unknown"]',
        "$(touch owned)",
        '["copilot\n::error::injected"]',
    ):
        result = prepare_roster(tmp_path, raw)
        assert result.returncode != 0
        assert raw not in result.stdout or not raw
        assert "Invalid reviewers" in result.stdout
        assert not (tmp_path / "owned").exists()
    for job in orchestrator["jobs"].values():
        if job.get("uses", "").endswith("base-ai-review-single.yml"):
            assert not evaluate(job["if"], {})
            assert not evaluate(job["if"], {"vars.REVIEW_MODE": "sequential"})
    assert orchestrator["jobs"]["aggregate"]["if"] == "always()"
    assert (
        workflow("base-ai-review-aggregate")["jobs"]["aggregate"]["name"]
        == "Aggregate & Verdict"
    )


def test_all_prior_slot_states_gate_the_whole_ordered_chain() -> None:
    jobs = workflow("base-ai-review-orchestrator")["jobs"]
    states = (
        ("success", "false"),
        ("success", "true"),
        ("failure", "true"),
        ("skipped", ""),
        ("cancelled", ""),
    )
    names = ("copilot", "gemini", "claude", "codex")
    for index in range(1, 5):
        job = jobs[f"review-{index}-s"]
        expected_needs = ["prepare", *(f"review-{j}-s" for j in range(1, index))]
        actual_needs = job["needs"]
        assert (
            [actual_needs] if isinstance(actual_needs, str) else actual_needs
        ) == expected_needs
        for prior in itertools.product(states, repeat=index - 1):
            values = slot_values(names, "sequential")
            for j, (conclusion, early) in enumerate(prior, 1):
                values[f"needs.review-{j}-s.result"] = conclusion
                values[f"needs.review-{j}-s.outputs.early_exit"] = early
            assert bool(evaluate(job["if"], values)) is not any(
                conclusion != "failure" and early == "true"
                for conclusion, early in prior
            )
            assert not evaluate(job["if"], values, cancelled=True)
            assert not evaluate(
                job["if"], {**values, "needs.prepare.outputs.skip": "true"}
            )
            assert not evaluate(job["if"], {**values, "needs.prepare.outputs.skip": ""})


@pytest.mark.parametrize(
    "requested",
    ["", '["copilot","claude","codex","gemini"]', '["unknown"]'],
)
def test_manual_self_review_forwards_selection_without_changing_the_default(
    requested: str,
) -> None:
    caller = workflow("self-review")
    default = caller[True]["workflow_dispatch"]["inputs"]["reviewers"]["default"]
    assert json.loads(default) == list(DEFAULT)
    job = caller["jobs"]["review"]
    selected = evaluate(job["with"]["reviewers"], {"inputs.reviewers": requested})
    assert selected == (requested or default)
    # Only this named account credential is forwarded; selection cannot choose
    # a different secret, and the default PR event still dispatches three.
    assert job["secrets"]["COPILOT_GITHUB_TOKEN"] == (
        "${{ secrets.COPILOT_GITHUB_TOKEN }}"
    )


@pytest.mark.parametrize("mode", ["parallel", "sequential"])
def test_provider_conclusions_follow_slot_identity_and_never_unselected_jobs(
    mode: str,
) -> None:
    jobs = workflow("base-ai-review-orchestrator")["jobs"]
    for size in range(1, 5):
        for names in itertools.permutations(ALL, size):
            values = slot_values(names, mode)
            for i in range(1, 5):
                for suffix in ("p", "s"):
                    values[f"needs.review-{i}-{suffix}.result"] = f"{suffix}-slot-{i}"
            for provider in ALL:
                actual = evaluate(
                    jobs["aggregate"]["with"][f"{provider}_result"], values
                )
                expected = (
                    f"{mode[0]}-slot-{names.index(provider) + 1}"
                    if provider in names
                    else ""
                )
                assert actual == expected
                assert (
                    evaluate(jobs["aggregate"]["with"][f"{provider}_result"], {}) == ""
                )


@pytest.mark.parametrize(
    "names",
    [
        DEFAULT,
        ("copilot",),
        ("gemini", "copilot"),
        ("copilot", "gemini", "codex", "claude"),
    ],
)
@pytest.mark.parametrize("mode", ["parallel", "sequential"])
def test_actual_roster_outputs_artifacts_and_aggregate_denominator_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...], mode: str
) -> None:
    assert prepare_roster(tmp_path, json.dumps(names)).returncode == 0
    outputs = read_outputs(tmp_path / "outputs")
    selected = json.loads(outputs["reviewers"])
    values = slot_values(names, mode)
    for i in range(1, 5):
        for suffix in ("p", "s"):
            values[f"needs.review-{i}-{suffix}.result"] = (
                "failure" if i == len(names) else "success"
            )
    # The actual aggregate clear step removes every precommitted provider file,
    # including Copilot when absent from this particular selected roster.
    for provider in ALL:
        (tmp_path / f"review-{provider}.json").write_text(json.dumps(OK))
    result = shell(
        step("Clear verdict files the PR checked out", "aggregate")["run"], tmp_path, {}
    )
    assert result.returncode == 0, result.stderr
    assert not list(tmp_path.glob("review-*.json"))
    for provider in selected[:-1]:
        (tmp_path / f"review-{provider}.json").write_text(json.dumps(OK))
    # A failed artifact has the same fixed denominator as an absent artifact.
    failed = {**OK, "status": "failed", "error": "invocation_incomplete"}
    (tmp_path / f"review-{selected[-1]}.json").write_text(json.dumps(failed))
    monkeypatch.chdir(tmp_path)
    aggregate_job = workflow("base-ai-review-orchestrator")["jobs"]["aggregate"]
    for key, value in {
        "REVIEWERS": outputs["reviewers"],
        "PR_NUMBER": "42",
        "GITHUB_REPOSITORY": "owner/repo",
        "HEAD_SHA": "a" * 40,
        "PREPARE_RESULT": "success",
        "SIZE_SKIPPED": "false",
        "POLICY_SKIPPED": "false",
        "REVIEW_MODE": mode,
        "ALLOW_AUTO_APPROVE": "true",
        "BLOCK_MERGE_ON_VERDICT": "false",
        "GITHUB_OUTPUT": str(tmp_path / "aggregate-outputs"),
        "GITHUB_STEP_SUMMARY": "",
    }.items():
        monkeypatch.setenv(key, value)
    for provider in ALL:
        monkeypatch.setenv(
            f"REVIEWER_RESULT_{provider.upper()}",
            evaluate(aggregate_job["with"][f"{provider}_result"], values),
        )
    spec = importlib.util.spec_from_file_location(
        "_workflow_selected_aggregate", SCRIPTS / "aggregate_reviews.py"
    )
    assert spec is not None and spec.loader is not None
    aggregate = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, aggregate)
    spec.loader.exec_module(aggregate)
    monkeypatch.setattr(aggregate, "_head_is_stale", lambda: False)
    monkeypatch.setattr(aggregate, "fetch_round_count", lambda *args: 0)
    for method in (
        "_fetch_fold_comments",
        "_fetch_inline_posts",
        "_fetch_disposition_threads",
        "_fetch_quoted_dispositions",
    ):
        monkeypatch.setattr(aggregate, method, lambda *args: [])
    post = Mock(return_value=True)
    monkeypatch.setattr(aggregate, "post_verdict", post)
    try:
        aggregate.main()
    except SystemExit as exc:
        assert exc.code == int(len(names) - 1 < (len(names) + 1) // 2)
    emitted = read_outputs(tmp_path / "aggregate-outputs")
    roster = json.loads(emitted["reviewer_roster"])
    assert roster["expected"] == selected
    assert roster["responded"] == selected[:-1]
    assert selected[-1] in roster["missing"]
    assert emitted["reviewers_expected_count"] == str(len(selected))
    assert post.call_args.kwargs["approve_quorum"] is (
        len(names) >= 3 and len(names) - 1 >= (len(names) + 1) // 2 + 1
    )


@pytest.fixture
def copilot_job(tmp_path: Path) -> dict[str, str]:
    trusted = tmp_path / "runner/ai-dev-pr-review/.github/scripts"
    trusted.parent.mkdir(parents=True)
    shutil.copytree(
        SCRIPTS, trusted, ignore=shutil.ignore_patterns("__pycache__", "tests", ".venv")
    )
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("python", "python3"):
        launcher = tools / name
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        launcher.chmod(0o755)
    return {
        "PATH": str(tools) + os.pathsep + os.environ["PATH"],
        "RUNNER_TEMP": str(tmp_path / "runner"),
        "STEP_OUTCOME": "success",
    }


@pytest.mark.parametrize("outcome", ["failure", "cancelled", "skipped", "success"])
@pytest.mark.parametrize(
    "shape", ["ok", "array", "malformed", "directory", "symlink", "absent"]
)
def test_failure_net_rejects_forged_or_unowned_results(
    tmp_path: Path, copilot_job: dict[str, str], outcome: str, shape: str
) -> None:
    verdict = tmp_path / "review-copilot.json"
    target = tmp_path / "outside.json"
    target.write_text("must not change")
    if shape == "directory":
        verdict.mkdir()
    elif shape == "symlink":
        verdict.symlink_to(target)
    elif shape != "absent":
        verdict.write_text(
            json.dumps(OK) if shape == "ok" else "[]" if shape == "array" else "{"
        )
    result = shell(
        step("Verify Copilot verdict file")["run"],
        tmp_path,
        {**copilot_job, "STEP_OUTCOME": outcome},
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(verdict.read_text())
    assert payload["status"] == (
        "ok" if outcome == "success" and shape == "ok" else "failed"
    )
    assert target.read_text() == "must not change"
    assert not verdict.is_symlink()
    assert not list(tmp_path.glob("copilot-verdict.*"))


def test_missing_account_credential_runs_real_adapter_and_normalizes_failure(
    tmp_path: Path, copilot_job: dict[str, str]
) -> None:
    (tmp_path / "review-copilot.json").write_text(json.dumps(OK))
    # These modules would execute if Python put the PR directory on sys.path.
    for name in ("json.py", "pip.py", "review_status.py", "copilot.py"):
        (tmp_path / name).write_text("raise RuntimeError('PR module executed')")
    run = step("Run Copilot review")
    assert run["env"]["COPILOT_GITHUB_TOKEN"] == "${{ secrets.COPILOT_GITHUB_TOKEN }}"
    assert run["env"]["COPILOT_MODEL"] == "${{ vars.COPILOT_MODEL || 'auto' }}"
    assert not any(
        key in run["env"]
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    )
    result = shell(run["run"], tmp_path, copilot_job)
    assert result.returncode == 0, result.stderr
    payload = json.loads((tmp_path / "review-copilot.json").read_text())
    assert payload["status"] == "failed" and payload["error"] == "credential_missing"
    assert "PR module executed" not in result.stderr
    assert (
        shell(
            step("Verify Copilot verdict file")["run"], tmp_path, copilot_job
        ).returncode
        == 0
    )
    assert json.loads((tmp_path / "review-copilot.json").read_text()) == payload


@pytest.mark.parametrize("early_exit", [False, True])
def test_completed_adapter_result_reaches_extract_upload_and_inline_entrypoint(
    tmp_path: Path, copilot_job: dict[str, str], early_exit: bool
) -> None:
    trusted = Path(copilot_job["RUNNER_TEMP"]) / "ai-dev-pr-review/.github/scripts"
    # Provider service substitute only: execute the real workflow wrapper,
    # then the real posting/extraction scripts on its adapter-owned result.
    payload = {
        **OK,
        "early_exit": early_exit,
        "status": "early_exit" if early_exit else "ok",
    }
    (trusted / "review_copilot.py").write_text(
        "from review_status import write_verdict_json\n"
        + f"write_verdict_json('review-copilot.json', {payload!r})\n"
    )
    assert (
        shell(step("Run Copilot review")["run"], tmp_path, copilot_job).returncode == 0
    )
    assert (
        shell(
            step("Verify Copilot verdict file")["run"], tmp_path, copilot_job
        ).returncode
        == 0
    )
    env = {
        **copilot_job,
        "REVIEWER": "copilot",
        "GITHUB_OUTPUT": str(tmp_path / "extracted"),
        "PR_NUMBER": "42",
        "LENS_TARGET_REPOSITORY": "owner/repo",
    }
    extracted = shell(step("Extract early exit flag")["run"], tmp_path, env)
    assert extracted.returncode == 0, extracted.stderr
    assert read_outputs(tmp_path / "extracted")["early_exit"] == str(early_exit).lower()
    posted = shell(step("Post inline comments")["run"], tmp_path, env)
    assert posted.returncode == 0, posted.stderr
    assert "copilot: no issues to post" in posted.stdout
    artifact = step("Upload review artifact")["with"]
    assert artifact["name"] == "review-${{ inputs.reviewer }}"
    assert artifact["path"] == "review-${{ inputs.reviewer }}.json"


@pytest.mark.parametrize("valid_checksum", [False, True])
def test_installer_checks_digest_before_extracting_or_executing(
    tmp_path: Path, copilot_job: dict[str, str], valid_checksum: bool
) -> None:
    archive = tmp_path / "native.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        executable = b"#!/bin/sh\nprintf 'fake native executable\\n'\n"
        info = tarfile.TarInfo("copilot")
        info.size = len(executable)
        bundle.addfile(info, io.BytesIO(executable))
    fake_curl = tmp_path / "tools/curl"
    fake_curl.write_text(
        '#!/bin/sh\nfor arg; do output="$arg"; done\ncp -- "$TEST_ASSET" "$output"\n'
    )
    fake_curl.chmod(0o755)
    script = step("Install trusted Copilot CLI")["run"]
    assert f"{DIGEST}  " in script
    assert (
        "https://github.com/github/copilot-cli/releases/download/v1.0.105/copilot-linux-x64.tar.gz"
        in script
    )
    if valid_checksum:
        script = script.replace(
            DIGEST, hashlib.sha256(archive.read_bytes()).hexdigest()
        )
    result = shell(
        script,
        Path(copilot_job["RUNNER_TEMP"]),
        {**copilot_job, "TEST_ASSET": str(archive)},
    )
    installed = Path(copilot_job["RUNNER_TEMP"]) / "lens-copilot-cli/copilot"
    assert (result.returncode == 0) is valid_checksum
    assert installed.exists() is valid_checksum
    if valid_checksum:
        assert installed.stat().st_mode & 0o777 == 0o700
    else:
        # Model run is skipped after this failed setup; the always() net
        # must replace even a plausible PR-provided success artifact.
        (tmp_path / "review-copilot.json").write_text(json.dumps(OK))
        net = shell(
            step("Verify Copilot verdict file")["run"],
            tmp_path,
            {**copilot_job, "STEP_OUTCOME": "skipped"},
        )
        assert net.returncode == 0
        assert (
            json.loads((tmp_path / "review-copilot.json").read_text())["status"]
            == "failed"
        )


def test_stalled_native_download_leaves_time_to_replace_a_pr_verdict(
    tmp_path: Path, copilot_job: dict[str, str]
) -> None:
    install = step("Install trusted Copilot CLI")
    assert install["timeout-minutes"] == 3
    script = install["run"]
    assert "--connect-timeout 15 --max-time 120" in script
    assert install["timeout-minutes"] * 60 > 120
    (tmp_path / "review-copilot.json").write_text(json.dumps(OK))
    # A listening TCP socket accepts the handshake but sends no HTTP response.
    # Use real curl with shorter test deadlines; no external service is called.
    with socket.socket() as stalled:
        stalled.bind(("127.0.0.1", 0))
        stalled.listen()
        local_url = f"http://127.0.0.1:{stalled.getsockname()[1]}/native.tar.gz"
        script = script.replace(
            "https://github.com/github/copilot-cli/releases/download/v1.0.105/copilot-linux-x64.tar.gz",
            local_url,
        ).replace("--proto '=https'", "--proto '=http'")
        script = script.replace(
            "--connect-timeout 15 --max-time 120",
            "--connect-timeout 0.1 --max-time 0.2",
        )
        result = shell(script, Path(copilot_job["RUNNER_TEMP"]), copilot_job)
    assert result.returncode == 28, result.stderr
    assert not (Path(copilot_job["RUNNER_TEMP"]) / "lens-copilot-cli/copilot").exists()
    net = shell(
        step("Verify Copilot verdict file")["run"],
        tmp_path,
        {**copilot_job, "STEP_OUTCOME": "skipped"},
    )
    assert net.returncode == 0, net.stderr
    verdict = json.loads((tmp_path / "review-copilot.json").read_text())
    assert verdict["status"] == "failed"
    assert verdict["error"] == "invocation_incomplete"


def test_dependency_install_does_not_import_pr_modules_or_use_pr_directory() -> None:
    install = step("Install dependencies (Gemini / Copilot)")
    assert install["working-directory"] == "${{ runner.temp }}"
    assert install["run"].startswith("python -I -m pip --isolated install ")
    for name in ("base-ai-review-single", "base-ai-review-orchestrator"):
        secrets = workflow(name)[True]["workflow_call"]["secrets"]
        assert secrets["COPILOT_GITHUB_TOKEN"]["required"] is False
        assert secrets["GOOGLE_AI_API_KEY"]["required"] is False


def test_interrupted_adapter_cannot_leave_a_usable_verdict(
    tmp_path: Path, copilot_job: dict[str, str]
) -> None:
    trusted = Path(copilot_job["RUNNER_TEMP"]) / "ai-dev-pr-review/.github/scripts"
    (trusted / "review_copilot.py").write_text(
        "import time\nfrom review_status import write_verdict_json\n"
        + f"write_verdict_json('review-copilot.json', {OK!r})\n"
        + "time.sleep(10)\n"
    )
    # The deadline kills the same process group as a runner step timeout,
    # after the adapter has written an otherwise plausible success result.
    result = shell(
        "timeout --signal=TERM --kill-after=1s 0.5s bash -e -c "
        + shlex.quote(step("Run Copilot review")["run"]),
        tmp_path,
        copilot_job,
    )
    assert result.returncode == 124
    assert json.loads((tmp_path / "review-copilot.json").read_text())["status"] == "ok"
    normalized = shell(
        step("Verify Copilot verdict file")["run"],
        tmp_path,
        {**copilot_job, "STEP_OUTCOME": "failure"},
    )
    assert normalized.returncode == 0, normalized.stderr
    assert (
        json.loads((tmp_path / "review-copilot.json").read_text())["status"] == "failed"
    )


def test_copilot_findings_reach_the_actual_inline_api_entrypoint(
    tmp_path: Path, copilot_job: dict[str, str]
) -> None:
    issues = [
        {
            "severity": "major",
            "file": "a.py",
            "line": 1,
            "description": "A concrete defect",
            "suggestion": None,
        }
    ]
    (tmp_path / "review-copilot.json").write_text(json.dumps({**OK, "issues": issues}))
    (tmp_path / "pr.diff").write_text(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+value = 1\n"
    )
    fake_gh = tmp_path / "tools/gh"
    fake_gh.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\nfrom pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if 'graphql' in args:\n"
        " print(json.dumps({'data': {'repository': {'pullRequest': {'reviewThreads': {'nodes': [], 'pageInfo': {'hasNextPage': False}}}}}}))\n"
        "elif '--paginate' in args: print('0')\n"
        "elif args[:2] == ['pr', 'view']: print('a' * 40)\n"
        "elif '--input' in args:\n"
        " Path(os.environ['POST_CAPTURE']).write_text(sys.stdin.read())\n"
        " print('{}')\n"
        "else: raise SystemExit('unexpected fake request')\n"
    )
    fake_gh.chmod(0o755)
    capture = tmp_path / "posted.json"
    env = {
        **copilot_job,
        "REVIEWER": "copilot",
        "PR_NUMBER": "42",
        "LENS_TARGET_REPOSITORY": "owner/repo",
        "POST_CAPTURE": str(capture),
        "ROUND_CUTOFF_ENABLED": "false",
    }
    result = shell(step("Post inline comments")["run"], tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert "copilot: posted 1 inline comment(s)" in result.stdout
    payload = json.loads(capture.read_text())
    assert payload["event"] == "COMMENT" and payload["commit_id"] == "a" * 40
    assert payload["comments"][0]["path"] == "a.py"
    assert "(copilot)" in payload["comments"][0]["body"]


def test_slot_auth_control_and_existing_timeouts_follow_the_actual_provider() -> None:
    jobs = workflow("base-ai-review-orchestrator")["jobs"]
    for names in itertools.permutations(ALL):
        values = {
            **slot_values(names, "parallel"),
            "inputs.review-job-timeout-minutes": 25,
            "secrets.AUTH_APP_PRIVATE_KEY": "test-auth-control-key",
        }
        for i, provider in enumerate(names, 1):
            for mode in ("p", "s"):
                job = jobs[f"review-{i}-{mode}"]
                control = provider in ("claude", "codex")
                assert evaluate(job["secrets"]["AUTH_APP_PRIVATE_KEY"], values) == (
                    "test-auth-control-key" if control else ""
                )
                assert evaluate(job["with"]["review-job-timeout-minutes"], values) == (
                    25 if control else 15
                )


def test_dependency_command_uses_isolation_and_the_runner_directory(
    tmp_path: Path, copilot_job: dict[str, str]
) -> None:
    launcher = tmp_path / "tools/python"
    capture = tmp_path / "dependency-invocation"
    launcher.write_text(
        '#!/bin/sh\npwd > "$INSTALL_CAPTURE"\nprintf "%s\\n" "$@" >> "$INSTALL_CAPTURE"\n'
    )
    launcher.chmod(0o755)
    result = shell(
        step("Install dependencies (Gemini / Copilot)")["run"],
        Path(copilot_job["RUNNER_TEMP"]),
        {**copilot_job, "INSTALL_CAPTURE": str(capture)},
    )
    assert result.returncode == 0, result.stderr
    recorded = capture.read_text().splitlines()
    assert recorded == [
        copilot_job["RUNNER_TEMP"],
        "-I",
        "-m",
        "pip",
        "--isolated",
        "install",
        "-r",
        str(
            Path(copilot_job["RUNNER_TEMP"])
            / "ai-dev-pr-review/.github/scripts/requirements.txt"
        ),
    ]


# AT-3487: the Copilot failure code a target check may trust. It leaves the
# adapter as a step output, passes a fixed allowlist in its own step, and is
# forwarded by slot like copilot_result -- never read from the artifact.
TRUSTED_CODES = (
    "credential_missing",
    "cli_path_invalid",
    "cli_version_mismatch",
    "authentication_failed",
    "included_quota_unavailable",
    "quota_unverifiable",
    # AT-3500: the stage a generic failure happened in.
    "review_failed:start",
    "review_failed:quota",
    "review_failed:session",
    "review_failed:send",
    "review_failed:timeout",
)
PUBLISH = "Publish trusted Copilot failure code"


def publish(tmp_path: Path, code: str, outcome: str = "success") -> dict[str, str]:
    output = tmp_path / "publish-outputs"
    output.unlink(missing_ok=True)
    published = step(PUBLISH)
    assert published["env"]["FAILURE_CODE"] == (
        "${{ steps.copilot-review.outputs.failure_code }}"
    )
    assert published["env"]["STEP_OUTCOME"] == "${{ steps.copilot-review.outcome }}"
    result = shell(
        published["run"],
        tmp_path,
        {"FAILURE_CODE": code, "STEP_OUTCOME": outcome, "GITHUB_OUTPUT": str(output)},
    )
    assert result.returncode == 0, result.stderr
    return read_outputs(output) if output.exists() and output.read_text() else {}


@pytest.mark.parametrize("code", TRUSTED_CODES)
def test_known_failure_code_passes_the_allowlist_unchanged(
    tmp_path: Path, code: str
) -> None:
    assert publish(tmp_path, code) == {"code": code}


@pytest.mark.parametrize(
    "code",
    [
        "review_failed",
        "review_failed:",
        "review_failed:other",
        "review_failed:send:quota",
        # Retired by AT-3525: the adapter no longer raises it.
        "overage_enabled",
        "INCLUDED_QUOTA_UNAVAILABLE",
        "included_quota_unavailable ",
        "included_quota_unavailable\ncode=included_quota_unavailable",
        "$(touch owned)",
        "invocation_incomplete",
    ],
)
def test_unknown_failure_code_becomes_a_generic_failure(
    tmp_path: Path, code: str
) -> None:
    assert publish(tmp_path, code) == {"code": "review_failed"}
    assert not (tmp_path / "owned").exists()


@pytest.mark.parametrize("outcome", ["failure", "cancelled", "skipped"])
def test_failure_code_of_an_unfinished_adapter_is_not_published(
    tmp_path: Path, outcome: str
) -> None:
    assert publish(tmp_path, "included_quota_unavailable", outcome) == {}


def test_no_failure_code_publishes_nothing(tmp_path: Path) -> None:
    assert publish(tmp_path, "") == {}


def test_real_adapter_failure_code_reaches_the_published_output(
    tmp_path: Path, copilot_job: dict[str, str]
) -> None:
    adapter_output = tmp_path / "adapter-outputs"
    run = step("Run Copilot review")
    result = shell(
        run["run"], tmp_path, {**copilot_job, "GITHUB_OUTPUT": str(adapter_output)}
    )
    assert result.returncode == 0, result.stderr
    code = read_outputs(adapter_output)["failure_code"]
    assert code == "credential_missing"
    assert publish(tmp_path, code) == {"code": code}


def test_failure_code_leaves_the_job_and_the_reusable_workflow() -> None:
    single = workflow("base-ai-review-single")
    assert single["jobs"]["review"]["outputs"]["copilot_failure"] == (
        "${{ steps.copilot-failure.outputs.code }}"
    )
    assert single[True]["workflow_call"]["outputs"]["copilot_failure"]["value"] == (
        "${{ jobs.review.outputs.copilot_failure }}"
    )
    steps = single["jobs"]["review"]["steps"]
    names = [s.get("name") for s in steps]
    published = steps[names.index(PUBLISH)]
    assert published["id"] == "copilot-failure"
    assert published["if"] == "inputs.reviewer == 'copilot' && always()"
    assert names.index(PUBLISH) > names.index("Verify Copilot verdict file")


@pytest.mark.parametrize("mode", ["parallel", "sequential"])
def test_failure_code_is_forwarded_by_copilot_slot_only(mode: str) -> None:
    jobs = workflow("base-ai-review-orchestrator")["jobs"]
    expression = jobs["aggregate"]["with"]["copilot_failure"]
    assert evaluate(expression, {}) == ""
    for size in range(1, 5):
        for names in itertools.permutations(ALL, size):
            values = slot_values(names, mode)
            for i in range(1, 5):
                for suffix in ("p", "s"):
                    values[f"needs.review-{i}-{suffix}.outputs.copilot_failure"] = (
                        f"{suffix}-slot-{i}"
                    )
            expected = (
                f"{mode[0]}-slot-{names.index('copilot') + 1}"
                if "copilot" in names
                else ""
            )
            assert evaluate(expression, values) == expected


def test_aggregate_reads_the_forwarded_code_from_its_input_only() -> None:
    aggregate_workflow = workflow("base-ai-review-aggregate")
    declared = aggregate_workflow[True]["workflow_call"]["inputs"]["copilot_failure"]
    assert declared["type"] == "string" and declared["default"] == ""
    run = next(
        s
        for s in aggregate_workflow["jobs"]["aggregate"]["steps"]
        if s.get("id") == "aggregate"
    )
    assert run["env"]["REVIEWER_FAILURE_COPILOT"] == "${{ inputs.copilot_failure }}"


def test_allowlist_is_exactly_the_adapters_failure_codes() -> None:
    """The codes are literals in three places; drift must turn this red.

    A code the adapter raises but the allowlist lacks reaches the aggregate
    as review_failed, and a quota code spelled differently on either side
    silently turns the exemption off.
    """
    tree = ast.parse((SCRIPTS / "review_copilot.py").read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "ReviewFailure"
    ]
    # A computed code could not be listed here, so none may exist.
    assert calls and all(
        len(call.args) == 1
        and isinstance(call.args[0], ast.Constant)
        and isinstance(call.args[0].value, str)
        for call in calls
    )
    raised = {call.args[0].value for call in calls}  # type: ignore[union-attr]
    case = re.search(
        r'case "\$FAILURE_CODE" in(.*?)\)\s*\n', step(PUBLISH)["run"], re.S
    )
    assert case is not None
    allowed = {code.strip() for code in case[1].replace("\\", "").split("|")}
    assert raised == allowed == set(TRUSTED_CODES)
    assert aggregate_reviews.QUOTA_UNAVAILABLE_CODE in raised
