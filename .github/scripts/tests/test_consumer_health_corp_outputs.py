"""consumer-health.yml corp ``health`` job: a reviewer-error streak check
that did not run must never read as a healthy consumer (AT-2164).

Step 4 of the job ("Consecutive reviewer error verdicts") wrapped its verdict
fetch in ``|| echo '{}'`` and its jq streak computation in ``|| echo 0``, so
a ``gh`` failure (network, permissions, rate limit) or a malformed payload
was absorbed as streak 0 and the consumer was logged as ``OK`` -- the same
defect PR #135 (AT-2121) fixed in the pilot scan that used to sit in the same
file (removed in AT-3036), which the corp job did not share because it has no
``scan_errors`` / ``all_ok`` gate.

This test runs the job's consumer loop (from ``any_flag=0`` through the final
exit) under bash with ``gh`` replaced by a stub that answers the GraphQL
verdict query with a canned payload or fails, and asserts on the log lines
and exit code the run is judged by. By default the consumer under test is the
base repo itself, whose entry skips the workflow-file and pin lookups; the
stub also serves ``repos/<slug>/contents/<path>`` from a fixture tree (the
prompts, the runner's review workflow, a consumer's review workflow), and
``run_health_tail(consumers=...)`` runs a non-base entry, as
TestPromptGuidanceCheck does (AT-2844).
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from aggregate_reviews import (
    REVIEWER_NAMES,
    _count_unreviewed_majors,
    apply_verdict_rules,
    format_summary,
)
from prompt_guidance import PIN
from github_pr_support import REVIEW_MARKER

REPO_ROOT = Path(__file__).resolve().parents[3]
CONSUMER_HEALTH = REPO_ROOT / ".github" / "workflows" / "consumer-health.yml"
HEALTH_JOB = "health"
HEALTH_STEP_NAME = "Consumer health check"
LOOP_START = "any_flag=0"
BASE_REPO = "ai-dev-pr-review"
NOT_EVALUATED_NOTICE = "::notice::recovery not confirmed -- 1 consumer(s) could not be fetched or evaluated"
STREAK_THRESHOLD = 5

requires_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")


def _verdict_body(failed: str | None) -> str:
    reviews: dict[str, dict[str, Any] | None] = {
        name: {
            "summary": "Looks fine",
            "status": "ok",
            "early_exit": False,
            "issues": [],
        }
        for name in REVIEWER_NAMES
    }
    if failed is not None:
        reviews[failed] = {
            "summary": f"{failed} produced no review",
            "status": "failed",
            "early_exit": False,
            "issues": [],
            "error": "cli_invocation_failed",
        }
    verdict, reason, available = apply_verdict_rules(reviews)
    conclusions = {name: "success" for name in REVIEWER_NAMES}
    return (
        REVIEW_MARKER
        + "\n"
        + format_summary(
            reviews,
            verdict,
            reason,
            available,
            conclusions,
            unreviewed_majors=_count_unreviewed_majors(available),
        )
    )


def _graphql_payload(bodies: list[str]) -> dict[str, Any]:
    return {
        "data": {
            "repository": {
                "pullRequests": {
                    "nodes": [
                        {
                            "reviews": {"nodes": []},
                            "comments": {
                                "nodes": [
                                    {"body": b, "createdAt": "2026-01-01T00:00:00Z"}
                                ]
                            },
                        }
                        for b in bodies
                    ]
                }
            }
        }
    }


def _health_step_tail(workflow: Path) -> str:
    doc = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    steps = doc["jobs"][HEALTH_JOB]["steps"]
    run = next(s["run"] for s in steps if s.get("name") == HEALTH_STEP_NAME)
    start = run.index(LOOP_START)
    return run[start:]


# Prompt fixtures the stubbed ``gh api .../contents/...`` serves. A request
# carrying ``?ref=`` (the positive control, read at the run's own commit) is
# served from REF_ROOT, any other from HEAD_ROOT, so a test can break the
# base entry's prompt without breaking the separate base-instructions control.
REF_ROOT = "ref"
HEAD_ROOT = "head"
EXAMPLE_PROMPT_DIR = "examples/prompts"
RUNNER_PROMPT_DIR = "default-prompts"
PROMPT_FILES = ("code-review-system.md", "code-review-checklist.md")
RUNNER_WORKFLOW = ".github/workflows/review.yml"
RUNNER_TARGET_LIST = ".github/review-targets.txt"
# A made-up list with no ignite-corp record, so no consumer in these tests is
# a runner target unless a test says so. Not the runner's list, which is
# private.
DEFAULT_RUNNER_TARGETS = "example-org/* .github/prompts\nother-org/x .prompts\n"
LATEST_RELEASE = "v1.15.1"
# A fixture value meaning "the fetch fails with something other than 404".
FETCH_FAILS = object()
# A fixture value meaning "the first fetch succeeds, every later one fails
# with something other than 404" -- a transient failure after discovery.
FAILS_AFTER_FIRST = object()
RUN_SHA = "0" * 40
PROMPT_GUIDANCE = REPO_ROOT / ".github" / "scripts" / "prompt_guidance.py"
RUNNER_TARGETS = REPO_ROOT / ".github" / "scripts" / "runner_targets.py"


def _runner_workflow(ref: str) -> str:
    return (
        "jobs:\n  review:\n"
        "    uses: ignite-corp/ai-dev-pr-review/.github/workflows/"
        f"base-ai-review-orchestrator.yml@{ref}\n"
    )


def _default_prompt_fixtures() -> dict[str, str]:
    fixtures: dict[str, str] = {}
    for name in PROMPT_FILES:
        text = (REPO_ROOT / EXAMPLE_PROMPT_DIR / name).read_text(encoding="utf-8")
        fixtures[f"{REF_ROOT}/{EXAMPLE_PROMPT_DIR}/{name}"] = text
        fixtures[f"{HEAD_ROOT}/{EXAMPLE_PROMPT_DIR}/{name}"] = text
        fixtures[f"{HEAD_ROOT}/{RUNNER_PROMPT_DIR}/{name}"] = text
    fixtures[f"{HEAD_ROOT}/{RUNNER_WORKFLOW}"] = _runner_workflow(LATEST_RELEASE)
    fixtures[f"{HEAD_ROOT}/{RUNNER_TARGET_LIST}"] = DEFAULT_RUNNER_TARGETS
    fixtures[f"{REF_ROOT}/.github/scripts/review_prompt.md"] = (
        REPO_ROOT / ".github/scripts/review_prompt.md"
    ).read_text(encoding="utf-8")
    return fixtures


def _crashing_matcher(tmp_path: Path, crash_if: str) -> Path:
    """A stand-in for prompt_guidance.py that raises -- CPython then exits 1,
    the matcher's own "items missing" code, printing nothing -- when the
    Python expression ``crash_if`` holds, and runs the real module otherwise."""
    stub = tmp_path / "crashing_prompt_guidance.py"
    stub.write_text(
        "import runpy, sys\n"
        "from pathlib import Path\n"
        f"if {crash_if}:\n"
        "    raise AssertionError('matcher crashed')\n"
        f"sys.argv[0] = {str(PROMPT_GUIDANCE)!r}\n"
        f"runpy.run_path({str(PROMPT_GUIDANCE)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    return stub


def _write_consumer_listing(runs_dir: Path, consumer_runs: object) -> Path:
    """What the stubbed run listing serves for check 1; FETCH_FAILS leaves
    a marker the stub fails on instead."""
    listing = runs_dir / "consumer_listing"
    if consumer_runs is FETCH_FAILS:
        listing.with_name("consumer_listing.fail").touch()
    else:
        listed = consumer_runs if isinstance(consumer_runs, list) else []
        listing.write_text(json.dumps(listed), encoding="utf-8")
    return listing


def run_health_tail(
    workflow: Path,
    tmp_path: Path,
    *,
    gh_stdout: str,
    gh_exit: int = 0,
    prompts: dict[str, object] | None = None,
    consumers: tuple[str, ...] = (BASE_REPO,),
    prompt_guidance: Path = PROMPT_GUIDANCE,
    runner_targets: Path = RUNNER_TARGETS,
    required_secrets: tuple[str, ...] = (),
    secrets: dict[str, object] | None = None,
    runner_runs: object = None,
    runner_jobs: dict[int, list[dict[str, Any]]] | None = None,
    runner_annotations: dict[int, list[str]] | None = None,
    consumer_runs: object = None,
) -> tuple[int, str]:
    """Run the health step's consumer loop with a stubbed ``gh``.

    Only ``gh api graphql`` (the verdict fetch) returns ``gh_stdout`` with
    ``gh_exit``. ``gh api repos/<owner>/<repo>/contents/<path>`` answers from
    the fixtures: the base instructions control comes from REF_ROOT, while
    consumer/runner prompt pairs come from HEAD_ROOT using examples/prompts.
    ``prompts`` overrides fixtures by key (``<root>/<path>``): a string
    replaces the content, bytes are served verbatim (including invalid UTF-8),
    ``None`` makes it a 404, ``FETCH_FAILS`` makes the
    fetch fail otherwise, and ``FAILS_AFTER_FIRST`` serves the default
    review workflow body once and then fails like ``FETCH_FAILS``. Every other ``gh`` call answers an empty JSON list
    so the run-conclusion and Dependabot checks see nothing to flag.
    ``prompt_guidance`` replaces the matcher script the step runs.
    ``required_secrets`` is the step's REQUIRED_SECRETS (empty by default,
    so check 3 does not run); ``secrets`` answers a secret metadata path
    (``orgs/...`` or ``repos/...``, as the step requests it): a dict is
    served as its JSON, an int is that HTTP error, and a path not listed
    is a 404.
    ``runner_runs`` is the runner's review.yml run listing, already in the
    shape the step's ``--jq`` projects (a list of run objects; ``None`` serves
    an empty listing, ``FETCH_FAILS`` fails the listing), and
    ``runner_jobs`` the projected jobs per run id; a run id with no entry
    fails its jobs fetch. ``runner_annotations`` is the projected message
    list per job id; a job id with no entry fails its annotations fetch.
    ``consumer_runs`` is what ``gh run list`` answers for every consumer's
    review workflow (check 1), in its ``--json`` field names; ``None`` is an
    empty listing and ``FETCH_FAILS`` fails it. Its runs' jobs and annotations are served from
    ``runner_jobs`` and ``runner_annotations`` too, keyed by id.

    Returns (exit code, combined stdout+stderr). The job summary the step
    writes is left at ``tmp_path / "summary.md"``.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fixture_dir = tmp_path / "fixtures"
    fixtures: dict[str, object] = {**_default_prompt_fixtures(), **(prompts or {})}
    for key, value in fixtures.items():
        target = fixture_dir / key
        target.parent.mkdir(parents=True, exist_ok=True)
        if value is FETCH_FAILS:
            target.with_name(target.name + ".fail").touch()
        elif value is FAILS_AFTER_FIRST:
            target.write_text(_runner_workflow(LATEST_RELEASE), encoding="utf-8")
            target.with_name(target.name + ".once").touch()
        elif isinstance(value, str):
            target.write_text(value, encoding="utf-8")
        elif isinstance(value, bytes):
            target.write_bytes(value)
    release_tags = tmp_path / "release_tags"
    release_tags.write_text(
        "\n".join(
            json.dumps({"name": tag, "sha": f"{n:040d}"})
            for n, tag in enumerate(
                ["v1.13.0", "v1.14.0", "v1.15.0", LATEST_RELEASE], 1
            )
        ),
        encoding="utf-8",
    )
    secret_dir = tmp_path / "secrets"
    secret_dir.mkdir()
    for path, answer in (secrets or {}).items():
        target = secret_dir / path.replace("/", "__")
        if isinstance(answer, int):
            target.with_name(target.name + ".status").write_text(
                str(answer), encoding="utf-8"
            )
        else:
            target.write_text(json.dumps(answer), encoding="utf-8")
    runs_dir = tmp_path / "runner_runs"
    runs_dir.mkdir()
    runs_listing = runs_dir / "listing"
    if runner_runs is FETCH_FAILS:
        runs_listing.with_name("listing.fail").touch()
    else:
        runs = runner_runs if isinstance(runner_runs, list) else []
        runs_listing.write_text(
            "".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8"
        )
    for job_id, messages in (runner_annotations or {}).items():
        (runs_dir / f"{job_id}.ann").write_text(json.dumps(messages), encoding="utf-8")
    for run_id, jobs in (runner_jobs or {}).items():
        (runs_dir / f"{run_id}.jobs").write_text(
            "".join(json.dumps(j) + "\n" for j in jobs), encoding="utf-8"
        )
    consumer_listing = _write_consumer_listing(runs_dir, consumer_runs)
    payload_file = tmp_path / "gh_stdout"
    payload_file.write_text(gh_stdout, encoding="utf-8")
    gh_stub = bin_dir / "gh"
    gh_stub.write_text(
        "\n".join(
            [
                "#!/bin/bash",
                'if [ "$1" = "run" ] && [ "$2" = "list" ]; then',
                f'  [ -e "{runs_dir}/consumer_listing.fail" ] && {{ echo "gh: Bad Gateway (HTTP 502)" >&2; exit 1; }}',
                f'  cat "{consumer_listing}"; exit 0',
                "fi",
                # The selected-repositories listing is fetched with --paginate.
                'if [ "$1" = "api" ] && [ "$2" = "--paginate" ] && [[ "$3" == */secrets/* ]]; then',
                '  set -- api "$3"',
                "fi",
                'if [ "$1" = "api" ] && [ "$2" = "--paginate" ] && [[ "$3" == */actions/workflows/*/runs\\?* ]]; then',
                f'  [ -e "{runs_dir}/listing.fail" ] && {{ echo "gh: Bad Gateway (HTTP 502)" >&2; exit 1; }}',
                f'  cat "{runs_listing}"; exit 0',
                "fi",
                'if [ "$1" = "api" ] && [ "$2" = "--paginate" ] && [[ "$3" == */actions/runs/*/jobs\\?* ]]; then',
                '  id="${3#*/actions/runs/}"; id="${id%%/*}"',
                f'  f="{runs_dir}/${{id}}.jobs"',
                '  [ -f "$f" ] || { echo "gh: Bad Gateway (HTTP 502)" >&2; exit 1; }',
                '  cat "$f"; exit 0',
                "fi",
                'if [ "$1" = "api" ] && [[ "$2" == */check-runs/*/annotations\\?* ]]; then',
                '  id="${2#*/check-runs/}"; id="${id%%/*}"',
                f'  f="{runs_dir}/${{id}}.ann"',
                '  [ -f "$f" ] || { echo "gh: Bad Gateway (HTTP 502)" >&2; exit 1; }',
                '  cat "$f"; exit 0',
                "fi",
                'if [ "$1" = "api" ] && [ "$2" = "graphql" ]; then',
                f'  cat "{payload_file}"',
                f"  exit {gh_exit}",
                "fi",
                'if [ "$1" = "api" ] && [[ "$2" == repos/*/*/contents/* ]]; then',
                '  rel="${2#repos/*/*/contents/}"',
                f'  root="{fixture_dir}/{HEAD_ROOT}"',
                f'  [[ "$rel" == *"?ref="* ]] && root="{fixture_dir}/{REF_ROOT}"',
                '  f="${root}/${rel%%\\?*}"',
                '  if [ -e "${f}.fail" ]; then echo "gh: Bad Gateway (HTTP 502)" >&2; exit 1; fi',
                '  if [ -e "${f}.once" ]; then mv "${f}.once" "${f}.fail"; fi',
                '  if [ -f "$f" ]; then printf \'{"content":"%s"}\\n\' "$(base64 -w0 < "$f")"; exit 0; fi',
                '  echo "gh: Not Found (HTTP 404)" >&2',
                "  exit 1",
                "fi",
                'if [ "$1" = "api" ] && [[ "$2" == */secrets/* ]]; then',
                f'  f="{secret_dir}/${{2//\\//__}}"',
                '  if [ -f "${f}.status" ]; then echo "gh: request failed (HTTP $(cat "${f}.status"))" >&2; exit 1; fi',
                '  if [ -f "$f" ]; then cat "$f"; exit 0; fi',
                '  echo "gh: Not Found (HTTP 404)" >&2',
                "  exit 1",
                "fi",
                "echo '[]'",
                "exit 0",
                "",
            ]
        ),
        encoding="utf-8",
    )
    gh_stub.chmod(gh_stub.stat().st_mode | stat.S_IXUSR)
    script = "\n".join(
        [
            # The step declares no `shell:`, so Actions runs it as
            # `bash -e {0}`; `set -u` is the step's own first line.
            "set -eu",
            f"CONSUMERS=({' '.join(consumers)})",
            f"BASE_REPO={BASE_REPO}",
            f"REQUIRED_SECRETS=({' '.join(required_secrets)})",
            "STALE_BEFORE=2026-06-09T00:00:00Z",
            f"CONSECUTIVE_ERROR_THRESHOLD={STREAK_THRESHOLD}",
            "RECENT_PR_COUNT=10",
            "TIMELINE_ITEM_COUNT=10",
            f"PROMPT_GUIDANCE={prompt_guidance}",
            "CONSUMER_PROMPT_DIR=.github/prompts",
            f"BASE_PROMPT_DIR={EXAMPLE_PROMPT_DIR}",
            "RUNNER_REPO=ignite-corp/ai-dev-pr-review-runner",
            f"RUNNER_PROMPT_DIR={RUNNER_PROMPT_DIR}",
            f"RUNNER_WORKFLOW={RUNNER_WORKFLOW}",
            f"RUNNER_TARGET_LIST={RUNNER_TARGET_LIST}",
            f"RUNNER_TARGETS={runner_targets}",
            f"PIN_FRESHNESS={REPO_ROOT / '.github' / 'scripts' / 'pin_freshness.py'}",
            f"RELEASE_TAGS={release_tags}",
            f"RUN_HEALTH={REPO_ROOT / '.github' / 'scripts' / 'review_run_health.py'}",
            _health_step_tail(workflow),
        ]
    )
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["GITHUB_REPOSITORY"] = f"ignite-corp/{BASE_REPO}"
    env["GITHUB_SHA"] = RUN_SHA
    env["GITHUB_STEP_SUMMARY"] = str(tmp_path / "summary.md")
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        check=False,
    )
    return result.returncode, result.stdout + result.stderr


@requires_jq
class TestCorpHealthOutputs:
    def test_token_only_auth_is_not_evaluated_rather_than_clean_ok(
        self, tmp_path: Path
    ) -> None:
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=json.dumps(_graphql_payload([])),
            required_secrets=("OPENAI_API_KEY",),
            secrets={
                "orgs/ignite-corp/actions/secrets/CODEX_ACCESS_TOKEN": {
                    "visibility": "all"
                }
            },
        )
        assert code == 0
        assert "token validity not probed" in log
        assert "Consumer 1/1: not evaluated" in log
        assert "Consumer 1/1: OK" not in log
        assert NOT_EVALUATED_NOTICE in log

    def test_fetch_failure_is_not_evaluated_not_ok(self, tmp_path: Path) -> None:
        code, log = run_health_tail(CONSUMER_HEALTH, tmp_path, gh_stdout="", gh_exit=1)
        assert code == 0
        assert "[WARN] entry 1/1: could not fetch recent PR data" in log
        assert "Consumer 1/1: not evaluated" in log
        assert "Consumer 1/1: OK" not in log
        assert NOT_EVALUATED_NOTICE in log

    @pytest.mark.parametrize(
        "gh_stdout",
        ["this is not json", "{}", '{"data": {"repository": null}}'],
        ids=["not-json", "empty-object", "missing-pr-list"],
    )
    def test_unexpected_shape_is_not_evaluated_not_ok(
        self, tmp_path: Path, gh_stdout: str
    ) -> None:
        # Valid JSON without the PR list used to fall through the jq
        # program's optional traversal as an empty list, i.e. streak 0.
        code, log = run_health_tail(CONSUMER_HEALTH, tmp_path, gh_stdout=gh_stdout)
        assert code == 0
        assert "[WARN] entry 1/1: recent PR data has an unexpected shape" in log
        assert "Consumer 1/1: not evaluated" in log
        assert "Consumer 1/1: OK" not in log
        assert NOT_EVALUATED_NOTICE in log
        # Log names the entry index only, never payload content.
        assert "this is not json" not in log

    def test_jq_failure_is_not_evaluated_not_ok(self, tmp_path: Path) -> None:
        # Well-shaped list whose verdict body is not a string: the streak
        # program itself fails (jq exit 5) rather than the shape check.
        payload = _graphql_payload([])
        payload["data"]["repository"]["pullRequests"]["nodes"].append(
            {
                "reviews": {"nodes": []},
                "comments": {
                    "nodes": [{"body": 123, "createdAt": "2026-01-01T00:00:00Z"}]
                },
            }
        )
        code, log = run_health_tail(
            CONSUMER_HEALTH, tmp_path, gh_stdout=json.dumps(payload)
        )
        assert code == 0
        assert "[WARN] entry 1/1: streak check for reviewer" in log
        assert "Consumer 1/1: not evaluated" in log
        assert "Consumer 1/1: OK" not in log
        assert NOT_EVALUATED_NOTICE in log
        # One increment per consumer, not per reviewer.
        assert log.count("[WARN] entry 1/1: streak check for reviewer") == 1

    def test_no_recent_prs_is_ok(self, tmp_path: Path) -> None:
        # An empty PR list is a valid shape with nothing to evaluate.
        code, log = run_health_tail(
            CONSUMER_HEALTH, tmp_path, gh_stdout=json.dumps(_graphql_payload([]))
        )
        assert code == 0
        assert "Consumer 1/1: OK" in log
        assert "[WARN]" not in log

    def test_healthy_payload_is_ok_with_no_warning(self, tmp_path: Path) -> None:
        payload = _graphql_payload([_verdict_body(None)] * 3)
        code, log = run_health_tail(
            CONSUMER_HEALTH, tmp_path, gh_stdout=json.dumps(payload)
        )
        assert code == 0
        assert "Consumer 1/1: OK" in log
        assert "[WARN]" not in log
        assert "[FLAG]" not in log
        assert "recovery not confirmed" not in log

    def test_sustained_streak_still_flags_and_fails(self, tmp_path: Path) -> None:
        payload = _graphql_payload([_verdict_body("codex")] * STREAK_THRESHOLD)
        code, log = run_health_tail(
            CONSUMER_HEALTH, tmp_path, gh_stdout=json.dumps(payload)
        )
        assert code == 1
        assert "[FLAG] entry 1/1: reviewer codex error verdict" in log
        assert "Consumer 1/1: 1 flag(s)" in log
        assert "::error::One or more consumers flagged" in log
        assert "recovery not confirmed" not in log


def _healthy_verdicts() -> str:
    return json.dumps(_graphql_payload([_verdict_body(None)] * 3))


_BASE_SYSTEM = f"{HEAD_ROOT}/{EXAMPLE_PROMPT_DIR}/code-review-system.md"
_CONTROL_SYSTEM = f"{REF_ROOT}/.github/scripts/review_prompt.md"
_RUNNER_SYSTEM = f"{HEAD_ROOT}/{RUNNER_PROMPT_DIR}/code-review-system.md"
_RUNNER_WF = f"{HEAD_ROOT}/{RUNNER_WORKFLOW}"
# The AT-2801 drift: a pin section that knows one 404 label and not the rest.
_PARTIAL_PINS = '# System\n\n- `error="repo-not-found"` -- suggestion\n'
_NO_PIN_SECTION = "# System\n\nReview the diff.\n"
# A prompt line the crashing matcher stub raises on.
_CRASH_MARKER = "MATCHER-CRASH-MARKER"


@requires_jq
class TestPromptGuidanceCheck:
    """Check 6, the runner default prompts and the runner pin (AT-2844).

    The consumer under test is the base repo, whose prompts sit in
    examples/prompts; the positive control reads the actual base Codex
    instructions at the run's own commit, from a separate fixture root.
    """

    def test_complete_prompts_are_ok_and_summarised_by_index(
        self, tmp_path: Path
    ) -> None:
        code, log = run_health_tail(
            CONSUMER_HEALTH, tmp_path, gh_stdout=_healthy_verdicts()
        )
        assert code == 0
        assert "prompt guidance positive control: complete" in log
        assert "Consumer 1/1: OK" in log
        assert "runner pin freshness:" in log
        assert "prompt availability: readable" in log
        assert "prompt guidance: complete" not in log
        summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
        assert "Reviewer prompt availability and base guidance (AT-3159)" in summary
        assert "Consumer and runner entries report prompt availability" in summary
        assert "Base guidance positive control" in summary
        assert "matched against" in summary
        # A consumer row names its entry by index only (public summary).
        assert "| 1/1 | readable |" in summary.splitlines()
        assert (
            "| ignite-corp/ai-dev-pr-review-runner `default-prompts/` | readable |"
            in summary
        )
        assert (
            f"| ignite-corp/ai-dev-pr-review-runner `{RUNNER_WORKFLOW}` pin | pin fresh |"
            in summary
        )

    def test_a_prompt_with_no_pin_section_is_complete(self, tmp_path: Path) -> None:
        """MIGRATION.md: a prompt with no SHA Pins section owes nothing."""
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_BASE_SYSTEM: _NO_PIN_SECTION},
        )
        assert code == 0
        assert "Consumer 1/1: OK" in log

    def test_partial_consumer_copy_owes_no_shared_rules(self, tmp_path: Path) -> None:
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_BASE_SYSTEM: _PARTIAL_PINS},
        )
        assert code == 0
        assert "Consumer 1/1: OK" in log
        assert "reviewer prompt lacks" not in log

    def test_absent_prompt_flags_and_fails(self, tmp_path: Path) -> None:
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_BASE_SYSTEM: None},
        )
        assert code == 1
        assert (
            "[FLAG] entry 1/1: no reviewer prompt at examples/prompts/code-review-system.md"
            in log
        )

    def test_an_absent_checklist_names_the_checklist(self, tmp_path: Path) -> None:
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={
                f"{HEAD_ROOT}/{EXAMPLE_PROMPT_DIR}/code-review-checklist.md": None
            },
        )
        assert code == 1
        assert (
            "[FLAG] entry 1/1: no reviewer prompt at examples/prompts/code-review-checklist.md"
            in log
        )

    def test_an_unreadable_control_skips_check_6_and_runs_the_rest(
        self, tmp_path: Path
    ) -> None:
        """A transient fetch error proves nothing about the matcher path, so
        it must not take the pin, secret and streak checks down with it."""
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_CONTROL_SYSTEM: FETCH_FAILS},
        )
        assert code == 0
        assert "::notice::prompt guidance positive control could not be read" in log
        assert (
            "Consumer 1/1: OK (prompt availability not evaluated: positive control not read)"
            in log
        )
        assert "prompt availability: skipped (positive control not read)" in log
        assert "::error::" not in log

    def test_fetch_failure_is_not_evaluated_not_ok(self, tmp_path: Path) -> None:
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_BASE_SYSTEM: FETCH_FAILS},
        )
        assert code == 0
        assert "[WARN] entry 1/1: could not read the reviewer prompt" in log
        assert "Consumer 1/1: not evaluated" in log
        assert "Consumer 1/1: OK" not in log
        assert NOT_EVALUATED_NOTICE in log

    @pytest.mark.parametrize(
        "control",
        [_NO_PIN_SECTION, _PARTIAL_PINS, None],
        ids=["no-pin-section", "partial", "absent"],
    )
    def test_a_failed_positive_control_fails_before_any_consumer(
        self, tmp_path: Path, control: object
    ) -> None:
        """A zero needs a positive control: an empty fetch must not read
        clean, and a missing base policy must never let the control pass."""
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_CONTROL_SYSTEM: control},
        )
        assert code == 1
        assert "::error::prompt guidance positive control failed" in log
        assert "Consumer 1/1" not in log

    @pytest.mark.parametrize("dropped", list(PIN.items))
    def test_real_base_control_rejects_each_omitted_pin_rule(
        self, tmp_path: Path, dropped: str
    ) -> None:
        text = (REPO_ROOT / ".github/scripts/review_prompt.md").read_text(
            encoding="utf-8"
        )
        assert PIN.items[dropped] in text
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_CONTROL_SYSTEM: text.replace(PIN.items[dropped], "")},
        )
        assert code == 1
        assert "::error::prompt guidance positive control failed" in log
        assert dropped in log
        assert "Consumer 1/1" not in log

    def test_runner_copy_owes_no_shared_rules(self, tmp_path: Path) -> None:
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_RUNNER_SYSTEM: _PARTIAL_PINS},
        )
        assert code == 0
        assert "Consumer 1/1: OK" in log
        assert "runner default prompts lack" not in log

    def test_runner_fetch_failure_is_a_notice_not_a_consumer_error(
        self, tmp_path: Path
    ) -> None:
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_RUNNER_SYSTEM: FETCH_FAILS},
        )
        assert code == 0
        assert "[WARN] could not read the runner default prompts" in log
        assert (
            "::notice::runner default prompts, target list, review pin or review runs could not be fetched"
            in log
        )
        assert "recovery not confirmed" not in log

    def test_a_stale_runner_pin_flags_and_fails(self, tmp_path: Path) -> None:
        """The questions reach a runner target only through the runner's pin."""
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_RUNNER_WF: _runner_workflow("v1.13.0")},
        )
        assert code == 1
        assert "Consumer 1/1: OK" in log
        assert "[FLAG] runner .github/workflows/review.yml:" in log
        assert (
            "::error::Runner default prompts, target list, review pin or review runs flagged"
            in log
        )

    def test_an_unreadable_runner_workflow_is_a_notice(self, tmp_path: Path) -> None:
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_RUNNER_WF: FETCH_FAILS},
        )
        assert code == 0
        assert "[WARN] could not read the runner's .github/workflows/review.yml" in log
        assert (
            "::notice::runner default prompts, target list, review pin or review runs could not be fetched"
            in log
        )

    def test_an_absent_runner_workflow_flags(self, tmp_path: Path) -> None:
        """Check 2 flags a consumer with no review workflow; so does this."""
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_RUNNER_WF: None},
        )
        assert code == 1
        assert "[FLAG] runner has no .github/workflows/review.yml" in log

    @staticmethod
    def _consumer_workflow(system: str, checklist: str) -> str:
        return (
            _runner_workflow(LATEST_RELEASE)
            + f"    with:\n      code-review-system-prompt-path: {system}\n"
            + f"      code-review-checklist-path: {checklist}\n"
        )

    def test_a_custom_prompt_path_is_read_where_the_consumer_points(
        self, tmp_path: Path
    ) -> None:
        text = (REPO_ROOT / EXAMPLE_PROMPT_DIR / "code-review-system.md").read_text(
            encoding="utf-8"
        )
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            consumers=("other-consumer",),
            prompts={
                f"{HEAD_ROOT}/.github/workflows/review-ai.yml": self._consumer_workflow(
                    "docs/review/system.md", "docs/review/checklist.md"
                ),
                f"{HEAD_ROOT}/docs/review/system.md": text,
                f"{HEAD_ROOT}/docs/review/checklist.md": "# Checklist\n",
            },
        )
        assert code == 0, log
        assert "prompt availability: readable" in log
        assert "Consumer 1/1: OK" in log

    @pytest.mark.parametrize(
        "declared",
        [
            "${{ vars.PROMPT }}",
            "../../orgs/x/actions/secrets",
            "/etc/passwd",
            "a?ref=b",
        ],
        ids=["expression", "dot-dot", "absolute", "query"],
    )
    def test_a_path_that_is_not_a_plain_repo_path_is_not_fetched(
        self, tmp_path: Path, declared: str
    ) -> None:
        """The path comes from a consumer's file and goes into a URL the
        fleet App requests, so only a plain relative path is used. The
        condition never clears on its own, so it has its own notice rather
        than the transient 'recovery not confirmed' one."""
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            consumers=("other-consumer",),
            prompts={
                f"{HEAD_ROOT}/.github/workflows/review-ai.yml": self._consumer_workflow(
                    declared, ".github/prompts/code-review-checklist.md"
                ),
            },
        )
        assert code == 0, log
        assert (
            "prompt availability: not evaluated (declared prompt path is not a plain repository path)"
            in log
        )
        assert (
            "::notice::1 consumer(s) declare a prompt path this check does not read"
            in log
        )
        assert "recovery not confirmed" not in log
        assert declared not in log

    @pytest.mark.parametrize(
        "directory",
        ["docs/secret-product", ".github/prompts/secret-product"],
        ids=["elsewhere", "under-the-default-directory"],
    )
    def test_an_absent_declared_path_is_not_printed(
        self, tmp_path: Path, directory: str
    ) -> None:
        """A declared path can name a product; the public log keys an entry
        by index, so only a default path -- the exact default file, not
        anything under its directory -- is printed."""
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            consumers=("other-consumer",),
            prompts={
                f"{HEAD_ROOT}/.github/workflows/review-ai.yml": self._consumer_workflow(
                    f"{directory}/system.md", f"{directory}/checklist.md"
                ),
            },
        )
        assert code == 1
        assert "[FLAG] entry 1/1: no reviewer prompt at its declared prompt path" in log
        assert "secret-product" not in log
        assert "secret-product" not in (tmp_path / "summary.md").read_text(
            encoding="utf-8"
        )

    @pytest.mark.parametrize(
        "workflow",
        [None, ""],
        ids=["no-workflow-file", "empty-workflow-body"],
    )
    def test_an_unread_review_workflow_leaves_check_6_not_evaluated(
        self, tmp_path: Path, workflow: str | None
    ) -> None:
        """Check 6 takes the prompt paths from the workflow body check 2
        read. When check 2 read none, the defaults are a guess about this
        consumer, so an absent default prompt is not something it found.
        A consumer with no review workflow is a standing condition check 2
        already flags, not a fetch to retry, so it is no scan error: the
        "recovery not confirmed" notice would otherwise never clear."""
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            consumers=("other-consumer",),
            prompts={f"{HEAD_ROOT}/.github/workflows/review-ai.yml": workflow},
        )
        assert code == 1, log
        assert "[FLAG] entry 1/1: no review workflow found" in log
        assert "no reviewer prompt at" not in log
        assert (
            "[WARN] entry 1/1: prompt availability not evaluated (no review workflow found)"
            in log
        )
        assert "recovery not confirmed" not in log
        summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
        assert "| 1/1 | not evaluated (no review workflow found) |" in summary

    def test_a_review_workflow_fetch_failure_leaves_check_6_not_evaluated(
        self, tmp_path: Path
    ) -> None:
        """A transient failure on check 2's fetch is a check not performed,
        so it counts as a scan error and keeps the notice up."""
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            consumers=("other-consumer",),
            prompts={f"{HEAD_ROOT}/.github/workflows/review-ai.yml": FAILS_AFTER_FIRST},
        )
        assert "workflow=review-ai.yml" in log
        assert "no reviewer prompt at" not in log
        assert (
            "[WARN] entry 1/1: prompt availability not evaluated (review workflow could not be read)"
            in log
        )
        assert NOT_EVALUATED_NOTICE in log, log
        summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
        assert "| 1/1 | not evaluated (review workflow could not be read) |" in summary

    def test_a_matcher_crash_is_not_evaluated_not_a_flag(self, tmp_path: Path) -> None:
        """CPython exits 1 on an unhandled exception, the code the matcher
        uses for "items missing"; a crash with nothing printed must not
        read as a verdict that lacks an empty list."""
        stub = _crashing_matcher(
            tmp_path,
            "any(\n"
            f"    {_CRASH_MARKER!r} in Path(a).read_text(encoding='utf-8')\n"
            "    for a in sys.argv[1:]\n"
            "    if not a.startswith('--')\n"
            ")",
        )
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_BASE_SYSTEM: f"# System\n\n{_CRASH_MARKER}\n"},
            prompt_guidance=stub,
        )
        assert code == 0, log
        assert "prompt guidance positive control: complete" in log
        assert "AssertionError: matcher crashed" in log
        assert "reviewer prompt lacks" not in log
        assert "[WARN] entry 1/1: could not read the reviewer prompt" in log
        assert "Consumer 1/1: not evaluated" in log
        assert NOT_EVALUATED_NOTICE in log

    @pytest.mark.parametrize("name", PROMPT_FILES)
    def test_each_decoded_consumer_file_reaches_the_real_matcher(
        self, tmp_path: Path, name: str
    ) -> None:
        # Invalid UTF-8 survives fetch/base64 decoding, but the real CLI must
        # reject it regardless of which member of the pair carries it.
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={f"{HEAD_ROOT}/{EXAMPLE_PROMPT_DIR}/{name}": b"\xff"},
        )
        assert code == 0, log
        assert "prompt guidance positive control: complete" in log
        assert "cannot read prompt file: UnicodeDecodeError" in log
        assert "[WARN] entry 1/1: could not read the reviewer prompt" in log
        assert "Consumer 1/1: not evaluated" in log
        assert "Consumer 1/1: OK" not in log
        assert NOT_EVALUATED_NOTICE in log

    def test_a_matcher_crash_on_the_control_fails_the_run(self, tmp_path: Path) -> None:
        """Unlike a control that could not be fetched, a matcher that
        crashes on the control proves the matcher path broken; read as a
        notice, a matcher that always crashed would stop check 6 silently."""
        stub = _crashing_matcher(tmp_path, "'--control' in sys.argv[1:]")
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompt_guidance=stub,
        )
        assert code == 1, log
        assert "AssertionError: matcher crashed" in log
        assert "::error::prompt guidance positive control failed" in log
        assert "positive control could not be read" not in log
        assert "Consumer 1/1" not in log

    def test_an_empty_prompt_is_not_read_as_complete(self, tmp_path: Path) -> None:
        """An empty pair owes no shared rule, so reading it as a
        verdict would be a false clean; prepare fails on it too."""
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            prompts={_BASE_SYSTEM: ""},
        )
        assert code == 0
        assert "[WARN] entry 1/1: could not read the reviewer prompt" in log
        assert "Consumer 1/1: not evaluated" in log


_SECRET = "OPENAI_API_KEY"
_ORG_ACTIONS = f"orgs/ignite-corp/actions/secrets/{_SECRET}"
_ORG_DEPENDABOT = f"orgs/ignite-corp/dependabot/secrets/{_SECRET}"
_REPO_DEPENDABOT = f"repos/ignite-corp/{BASE_REPO}/dependabot/secrets/{_SECRET}"
_SELECTED_URL = f"https://api.github.com/{_ORG_DEPENDABOT}/repositories"


def _selected_meta() -> dict[str, str]:
    return {
        "name": _SECRET,
        "visibility": "selected",
        "selected_repositories_url": _SELECTED_URL,
    }


_PERMISSION_NOTICE = (
    "::notice::org-level Dependabot secrets could not be read (HTTP 403)"
)


@requires_jq
class TestDependabotSecretProbe:
    """Check 3, Dependabot scope (AT-2888): org-level secrets are probed
    with the fleet App's token, the way org Actions secrets are. The Actions
    secret is reachable at org level in every case, so only the Dependabot
    answer varies."""

    def _run(self, tmp_path: Path, secrets: dict[str, object]) -> tuple[int, str]:
        return run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            required_secrets=(_SECRET,),
            secrets={_ORG_ACTIONS: {"name": _SECRET, "visibility": "all"}, **secrets},
        )

    def test_an_org_level_secret_reaching_the_consumer_counts(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(
            tmp_path, {_ORG_DEPENDABOT: {"name": _SECRET, "visibility": "all"}}
        )
        assert code == 0
        assert f"  {_SECRET}: actions=1 dependabot=1 (org)" in log
        assert _PERMISSION_NOTICE not in log
        assert "Consumer 1/1: OK" in log

    def test_a_missing_org_level_secret_reads_as_absent(self, tmp_path: Path) -> None:
        # Org 404 and no repo-level secret: absent, reported, not a failure.
        code, log = self._run(tmp_path, {})
        assert code == 0
        assert f"  {_SECRET}: actions=1 dependabot=0" in log
        assert _PERMISSION_NOTICE not in log
        assert "Consumer 1/1: OK" in log

    def test_a_repo_level_secret_still_counts_when_org_level_is_missing(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(tmp_path, {_REPO_DEPENDABOT: {"name": _SECRET}})
        assert code == 0
        assert f"  {_SECRET}: actions=1 dependabot=1 (repo)" in log
        assert _PERMISSION_NOTICE not in log

    def test_a_permission_failure_is_a_notice_naming_the_permission(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(tmp_path, {_ORG_DEPENDABOT: 403})
        assert code == 0
        # Neither present nor absent: the org level was not read.
        assert f"  {_SECRET}: actions=1 dependabot=unknown" in log
        assert f"  {_SECRET}: actions=1 dependabot=0" not in log
        assert _PERMISSION_NOTICE in log
        assert "organization_dependabot_secrets: read" in log
        assert "Consumer 1/1: OK" in log

    def test_a_permission_failure_is_named_even_when_a_repo_copy_answers(
        self, tmp_path: Path
    ) -> None:
        # A repo-level copy settles this consumer, but the org level was still
        # not read: a fleet where every repo holds a copy must not hide a 403.
        code, log = self._run(
            tmp_path, {_ORG_DEPENDABOT: 403, _REPO_DEPENDABOT: {"name": _SECRET}}
        )
        assert code == 0
        assert f"  {_SECRET}: actions=1 dependabot=1 (repo)" in log
        assert _PERMISSION_NOTICE in log

    def test_a_failed_org_probe_is_unknown_not_absent(self, tmp_path: Path) -> None:
        # Only a 404 confirms absence; a 5xx is a probe that did not answer.
        code, log = self._run(tmp_path, {_ORG_DEPENDABOT: 502})
        assert code == 0
        assert (
            f"  {_SECRET}: actions=1 dependabot=unknown (org-level probe failed)" in log
        )
        assert f"  {_SECRET}: actions=1 dependabot=0" not in log
        assert "::notice::Dependabot secret probe failed" in log
        assert _PERMISSION_NOTICE not in log

    def test_a_selected_org_secret_listing_the_consumer_counts(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(
            tmp_path,
            {
                _ORG_DEPENDABOT: _selected_meta(),
                _SELECTED_URL: {"repositories": [{"name": BASE_REPO}]},
            },
        )
        assert code == 0
        assert f"  {_SECRET}: actions=1 dependabot=1 (org)" in log

    def test_a_selected_org_secret_not_listing_the_consumer_is_absent(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(
            tmp_path,
            {
                _ORG_DEPENDABOT: _selected_meta(),
                _SELECTED_URL: {"repositories": [{"name": "another-repo"}]},
            },
        )
        assert code == 0
        assert f"  {_SECRET}: actions=1 dependabot=0" in log
        assert "::notice::Dependabot secret probe failed" not in log

    def test_a_failed_selected_listing_is_unknown_not_absent(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(
            tmp_path, {_ORG_DEPENDABOT: _selected_meta(), _SELECTED_URL: 502}
        )
        assert code == 0
        assert (
            f"  {_SECRET}: actions=1 dependabot=unknown (org-level probe failed)" in log
        )
        assert "::notice::Dependabot secret probe failed" in log

    def test_a_malformed_selected_listing_is_unknown_not_absent(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(
            tmp_path,
            {_ORG_DEPENDABOT: _selected_meta(), _SELECTED_URL: {"message": "odd"}},
        )
        assert code == 0
        assert (
            f"  {_SECRET}: actions=1 dependabot=unknown (org-level probe failed)" in log
        )

    def test_both_levels_failing_count_as_two_unread_levels(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(tmp_path, {_ORG_DEPENDABOT: 502, _REPO_DEPENDABOT: 502})
        assert code == 0
        assert "-- 2 org or repo level(s) not read" in log

    def test_a_failed_repo_probe_is_unknown_not_absent(self, tmp_path: Path) -> None:
        # Org 404 is a verdict; the repo level failing is not.
        code, log = self._run(tmp_path, {_REPO_DEPENDABOT: 502})
        assert code == 0
        assert (
            f"  {_SECRET}: actions=1 dependabot=unknown (repo-level probe failed)"
            in log
        )
        assert "::notice::Dependabot secret probe failed" in log


def _runner_run(run_id: int, minutes_ago: int, conclusion: str) -> dict[str, Any]:
    created = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return {
        "id": run_id,
        "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": "completed",
        "conclusion": conclusion,
    }


def _failed_job(
    run_id: int, name: str, step: str, job_id: int | None = None
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "id": job_id if job_id is not None else run_id * 10,
        "name": name,
        "conclusion": "failure",
        "steps": [{"name": step, "conclusion": "failure"}],
    }


_SETUP_PYTHON = "Run actions/setup-python@a309ff8b426b58ec0e2a45f0f869d46889d02405"
_AGGREGATE_JOB = "review / aggregate / Aggregate & Verdict"
_POSTED_BLOCK = (
    "BLOCK_MERGE_ON_VERDICT is on and the verdict does not pass (request_changes)"
    " -- failing the check so it blocks the merge; see the verdict comment"
)


def _verdict_step_jobs(run_id: int) -> list[dict[str, Any]]:
    return [
        _failed_job(
            run_id, _AGGREGATE_JOB, "Aggregate and post verdict", run_id * 10 + 1
        ),
        _failed_job(
            run_id,
            "Complete this attempt's target check",
            "Complete only the check created by start",
            run_id * 10 + 2,
        ),
    ]


# A runner run id is private; the tests use one no other log value contains.
_RUN_ID_BASE = 987650000


@requires_jq
class TestRunnerReviewRuns:
    """The runner's review runs, judged by review_run_health.py (AT-3383).

    Drives the real shell and the real script through the stubbed ``gh``.
    """

    def _run(
        self,
        tmp_path: Path,
        runs: object,
        jobs: dict[int, list[dict[str, Any]]] | None = None,
        annotations: dict[int, list[str]] | None = None,
    ) -> tuple[int, str]:
        return run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            runner_runs=runs,
            runner_jobs=jobs,
            runner_annotations=annotations,
        )

    def test_a_setup_python_streak_flags_names_the_step_and_fails(
        self, tmp_path: Path
    ) -> None:
        ids = [_RUN_ID_BASE + n for n in range(6)]
        runs = [_runner_run(i, n * 10, "failure") for n, i in enumerate(ids)]
        jobs = {i: [_failed_job(i, "Start target check", _SETUP_PYTHON)] for i in ids}
        code, log = self._run(tmp_path, runs, jobs)
        assert code == 1
        assert "[FLAG] runner review runs: 6/6 recent review runs failed" in log
        assert f"most common: Start target check / {_SETUP_PYTHON}" in log
        assert (
            "::error::Runner default prompts, target list, review pin or review runs flagged"
            in log
        )
        assert "One or more consumers flagged" not in log
        assert str(_RUN_ID_BASE) not in log
        summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
        assert f"`{RUNNER_WORKFLOW}` runs | FLAG: 6/6" in summary
        assert str(_RUN_ID_BASE) not in summary

    def test_a_healthy_runner_passes(self, tmp_path: Path) -> None:
        runs = [_runner_run(_RUN_ID_BASE + n, n * 10, "success") for n in range(12)]
        code, log = self._run(tmp_path, runs)
        assert code == 0
        assert "runner review runs: 0/12 recent review runs failed" in log
        summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
        assert f"`{RUNNER_WORKFLOW}` runs | 0/12 recent review runs failed" in summary

    def test_verdict_only_failures_do_not_flag(self, tmp_path: Path) -> None:
        ids = [_RUN_ID_BASE + n for n in range(8)]
        runs = [_runner_run(i, n * 10, "failure") for n, i in enumerate(ids)]
        jobs = {i: _verdict_step_jobs(i) for i in ids}
        annotations = {i * 10 + 1: [_POSTED_BLOCK] for i in ids}
        code, log = self._run(tmp_path, runs, jobs, annotations)
        assert code == 0
        assert "0/8 recent review runs failed as infrastructure" in log
        assert "8 verdict-only failure(s) not counted" in log
        assert "BLOCK_MERGE_ON_VERDICT" not in log

    def test_a_verdict_step_that_failed_to_post_flags(self, tmp_path: Path) -> None:
        """Same jobs and steps as a blocked verdict, but no block annotation:
        the posting failed, which is an outage (round 2, codex)."""
        ids = [_RUN_ID_BASE + n for n in range(6)]
        runs = [_runner_run(i, n * 10, "failure") for n, i in enumerate(ids)]
        jobs = {i: _verdict_step_jobs(i) for i in ids}
        annotations: dict[int, list[str]] = {i * 10 + 1: [] for i in ids}
        code, log = self._run(tmp_path, runs, jobs, annotations)
        assert code == 1
        assert "[FLAG] runner review runs: 6/6 recent review runs failed" in log
        assert f"most common: {_AGGREGATE_JOB} / Aggregate and post verdict" in log

    def test_an_unreadable_annotation_is_a_notice_not_a_verdict(
        self, tmp_path: Path
    ) -> None:
        ids = [_RUN_ID_BASE + n for n in range(6)]
        runs = [_runner_run(i, n * 10, "failure") for n, i in enumerate(ids)]
        jobs = {i: _verdict_step_jobs(i) for i in ids}
        code, log = self._run(tmp_path, runs, jobs, {})
        assert code == 0
        assert "[WARN] could not read the runner's review runs" in log
        assert "[FLAG] runner review runs" not in log

    def test_startup_failures_with_empty_job_listings_flag(
        self, tmp_path: Path
    ) -> None:
        """A run that started no job lists none; a successful fetch of that
        empty list is an outage, not a run that was never read."""
        ids = [_RUN_ID_BASE + n for n in range(5)]
        runs = [_runner_run(i, n * 10, "startup_failure") for n, i in enumerate(ids)]
        code, log = self._run(tmp_path, runs, {i: [] for i in ids})
        assert code == 1
        assert "[FLAG] runner review runs: 5/5 recent review runs failed" in log
        assert "most common: no failed job (run did not start)" in log
        assert "could not read the runner's review runs" not in log
        assert str(_RUN_ID_BASE) not in log

    def test_an_unreadable_run_listing_is_a_notice(self, tmp_path: Path) -> None:
        code, log = self._run(tmp_path, FETCH_FAILS)
        assert code == 0
        assert "[WARN] could not read the runner's review runs" in log
        assert (
            "::notice::runner default prompts, target list, review pin or review runs could not be fetched"
            in log
        )

    def test_an_unreadable_jobs_listing_is_a_notice_not_a_verdict(
        self, tmp_path: Path
    ) -> None:
        """Without a failed run's jobs, outage and verdict look the same."""
        runs = [_runner_run(_RUN_ID_BASE + n, n, "failure") for n in range(6)]
        code, log = self._run(tmp_path, runs, {})
        assert code == 0
        assert "[WARN] could not read the runner's review runs" in log
        assert "[FLAG] runner review runs" not in log


# A consumer run id is private too; distinct from the runner's.
_CONSUMER_RUN_ID_BASE = 876540000
_CONSUMER_FLAG = ">=2 recent review runs failed"


def _consumer_run(run_id: int, minutes_ago: int, conclusion: str) -> dict[str, Any]:
    """A run as the run listing's ``--json`` names its fields."""
    created = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return {
        "databaseId": run_id,
        "status": "completed",
        "conclusion": conclusion,
        "headBranch": "task/AT-0000",
        "createdAt": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _consumer_verdict_jobs(run_id: int) -> list[dict[str, Any]]:
    """A consumer's blocked verdict: its thin trigger calls the base
    orchestrator, so the aggregate carries the caller prefix and there is no
    finish job (measured on the tracked consumers' runs, 2026-11-10)."""
    return [
        _failed_job(
            run_id, _AGGREGATE_JOB, "Aggregate and post verdict", run_id * 10 + 1
        )
    ]


@requires_jq
class TestConsumerRecentRuns:
    """Check 1 counts only infrastructure failures (AT-3393).

    On 2026-11-10 the base entry flagged because two review rounds of one PR
    drew majors and BLOCK_MERGE_ON_VERDICT failed both runs.
    """

    def _run(
        self,
        tmp_path: Path,
        runs: list[dict[str, Any]],
        jobs: dict[int, list[dict[str, Any]]] | None = None,
        annotations: dict[int, list[str]] | None = None,
    ) -> tuple[int, str]:
        return run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            consumer_runs=runs,
            runner_jobs=jobs,
            runner_annotations=annotations,
        )

    def test_a_verdict_only_window_does_not_flag(self, tmp_path: Path) -> None:
        ids = [_CONSUMER_RUN_ID_BASE + n for n in range(2)]
        runs = [_consumer_run(_CONSUMER_RUN_ID_BASE + 9, 1, "success")]
        runs += [_consumer_run(i, 10 + n, "failure") for n, i in enumerate(ids)]
        jobs = {i: _consumer_verdict_jobs(i) for i in ids}
        annotations = {i * 10 + 1: [_POSTED_BLOCK] for i in ids}
        code, log = self._run(tmp_path, runs, jobs, annotations)
        assert code == 0
        assert _CONSUMER_FLAG not in log
        assert (
            "recent review runs: 0 infrastructure failure(s),"
            " 2 verdict-only failure(s) not counted" in log
        )
        assert "Consumer 1/1: OK" in log
        assert str(_CONSUMER_RUN_ID_BASE) not in log
        assert "BLOCK_MERGE_ON_VERDICT" not in log

    def test_an_infrastructure_window_flags(self, tmp_path: Path) -> None:
        ids = [_CONSUMER_RUN_ID_BASE + n for n in range(3)]
        runs = [_consumer_run(i, n, "failure") for n, i in enumerate(ids)]
        prepare = "review / prepare / Prepare Review Context"
        jobs = {i: [_failed_job(i, prepare, _SETUP_PYTHON)] for i in ids}
        code, log = self._run(tmp_path, runs, jobs)
        assert code == 1
        assert (
            f"[FLAG] entry 1/1: {_CONSUMER_FLAG} as infrastructure"
            " (0 verdict-only failure(s) not counted)" in log
        )
        assert "::error::One or more consumers flagged" in log
        assert str(_CONSUMER_RUN_ID_BASE) not in log

    @pytest.mark.parametrize(
        ("infra", "verdict", "flagged"),
        [(1, 2, False), (2, 1, True)],
        ids=["one-outage-two-verdicts", "two-outages-one-verdict"],
    )
    def test_a_mixed_window_counts_only_infrastructure(
        self, tmp_path: Path, infra: int, verdict: int, flagged: bool
    ) -> None:
        """The outages here are verdict steps that never posted: the same
        job and step as a blocked verdict, so only the annotation tells them
        apart."""
        ids = [_CONSUMER_RUN_ID_BASE + n for n in range(infra + verdict)]
        runs = [_consumer_run(i, n, "failure") for n, i in enumerate(ids)]
        jobs = {i: _consumer_verdict_jobs(i) for i in ids}
        annotations = {
            i * 10 + 1: (
                ["Process completed with exit code 1."]
                if n < infra
                else [_POSTED_BLOCK]
            )
            for n, i in enumerate(ids)
        }
        code, log = self._run(tmp_path, runs, jobs, annotations)
        assert (code == 1) is flagged
        assert (_CONSUMER_FLAG in log) is flagged
        if not flagged:
            assert f"recent review runs: {infra} infrastructure failure(s)" in log
        assert f"{verdict} verdict-only failure(s) not counted" in log

    def test_runs_still_in_progress_are_not_classified(self, tmp_path: Path) -> None:
        """The listing includes them with an empty conclusion; no jobs are
        fetched for them, so the missing jobs fixture must not matter."""
        runs = [
            {**_consumer_run(_CONSUMER_RUN_ID_BASE + n, n, ""), "status": "in_progress"}
            for n in range(3)
        ]
        code, log = self._run(tmp_path, runs)
        assert code == 0
        assert _CONSUMER_FLAG not in log
        assert "recent review runs could not be read or classified" not in log
        assert "Consumer 1/1: OK" in log

    def test_unreadable_jobs_are_not_evaluated_not_ok(self, tmp_path: Path) -> None:
        """Without a failed run's jobs, outage and verdict look the same."""
        runs = [
            _consumer_run(_CONSUMER_RUN_ID_BASE + n, n, "failure") for n in range(3)
        ]
        code, log = self._run(tmp_path, runs, {})
        assert code == 0
        assert (
            "[WARN] entry 1/1: recent review runs could not be read or classified"
            " -- not evaluated this run" in log
        )
        assert _CONSUMER_FLAG not in log
        assert "Consumer 1/1: not evaluated" in log
        assert NOT_EVALUATED_NOTICE in log

    def test_an_unreadable_run_listing_is_not_evaluated_not_ok(
        self, tmp_path: Path
    ) -> None:
        """A failed listing used to read as an empty one, so OK."""
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            consumer_runs=FETCH_FAILS,
        )
        assert code == 0
        assert (
            "[WARN] entry 1/1: recent review runs could not be read or classified"
            in log
        )
        assert "Consumer 1/1: OK" not in log
        assert "Consumer 1/1: not evaluated" in log
        assert NOT_EVALUATED_NOTICE in log

    def test_an_unreadable_annotation_is_not_evaluated(self, tmp_path: Path) -> None:
        ids = [_CONSUMER_RUN_ID_BASE + n for n in range(3)]
        runs = [_consumer_run(i, n, "failure") for n, i in enumerate(ids)]
        jobs = {i: _consumer_verdict_jobs(i) for i in ids}
        code, log = self._run(tmp_path, runs, jobs, {})
        assert code == 0
        assert "recent review runs could not be read or classified" in log
        assert _CONSUMER_FLAG not in log


# A consumer name no log line may carry: the runner list is private, and
# which repository it covers must not reach this public repo's logs.
_PILOT = "secret-pilot-name"
_PILOT_RECORD = f"ignite-corp/{_PILOT}"
_TARGET_LIST = f"{HEAD_ROOT}/{RUNNER_TARGET_LIST}"
_CONSUMER_WF = f"{HEAD_ROOT}/.github/workflows/review-ai.yml"
_RUNNER_TARGET_NOTE = "runner target: workflow, pin and secret checks skipped"
_RUNNER_DEFAULTS = "readable (runner default prompts in use)"
_LIST_ROW = f"| ignite-corp/ai-dev-pr-review-runner `{RUNNER_TARGET_LIST}` | {{}} |"


def _prompts_in(directory: str) -> dict[str, object]:
    return {
        f"{HEAD_ROOT}/{directory}/{name}": (
            REPO_ROOT / EXAMPLE_PROMPT_DIR / name
        ).read_text(encoding="utf-8")
        for name in PROMPT_FILES
    }


def _lacking_matcher(tmp_path: Path) -> Path:
    """A matcher that reports one missing item for any consumer pair and
    runs the real module for the positive control."""
    stub = tmp_path / "lacking_prompt_guidance.py"
    stub.write_text(
        "import runpy, sys\n"
        "if '--control' not in sys.argv[1:]:\n"
        "    print('some-item')\n"
        "    sys.exit(1)\n"
        f"sys.argv[0] = {str(PROMPT_GUIDANCE)!r}\n"
        f"runpy.run_path({str(PROMPT_GUIDANCE)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    return stub


@requires_jq
class TestRunnerTargets:
    """A consumer the runner reviews has no review workflow on purpose
    (AT-3980). Checks 1-3 judge a direct caller's own workflow, pin and
    secrets, so they are skipped for it; the runner entry judges the pin and
    runs that review it instead."""

    def _run(
        self,
        tmp_path: Path,
        target_list: object = f"{_PILOT_RECORD} .github/prompts\n",
        prompts: dict[str, object] | None = None,
        **kwargs: Any,
    ) -> tuple[int, str]:
        fixtures: dict[str, object] = {
            _TARGET_LIST: target_list,
            **_prompts_in(".github/prompts"),
            **(prompts or {}),
        }
        options: dict[str, Any] = {
            # Checks 1 and 3 would each report this consumer if they ran:
            # the run listing fails, and no secret reaches it.
            "required_secrets": ("OPENAI_API_KEY",),
            "consumer_runs": FETCH_FAILS,
            **kwargs,
        }
        code, log = run_health_tail(
            CONSUMER_HEALTH,
            tmp_path,
            gh_stdout=_healthy_verdicts(),
            consumers=(_PILOT,),
            prompts=fixtures,
            **options,
        )
        assert _PILOT not in log
        assert _PILOT not in (tmp_path / "summary.md").read_text(encoding="utf-8")
        return code, log

    def test_a_runner_target_skips_checks_1_to_3_and_is_ok(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(tmp_path)
        assert code == 0, log
        assert f"entry 1/1: {_RUNNER_TARGET_NOTE}" in log
        assert "no review workflow found" not in log
        assert "[FLAG]" not in log
        assert "[WARN]" not in log
        assert "OPENAI_API_KEY" not in log
        assert "prompt availability: readable" in log
        assert "Consumer 1/1: OK" in log
        summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
        assert "| 1/1 | readable |" in summary.splitlines()
        assert _LIST_ROW.format("readable") in summary.splitlines()

    def test_a_wildcard_record_with_dot_prompts_reads_that_directory(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(
            tmp_path,
            target_list="IGNITE-CORP/* .prompts\n",
            prompts={
                **{f"{HEAD_ROOT}/.github/prompts/{n}": None for n in PROMPT_FILES},
                **_prompts_in(".prompts"),
            },
        )
        assert code == 0, log
        assert "prompt availability: readable" in log
        assert _RUNNER_DEFAULTS not in log

    def test_a_consumer_neither_calling_nor_listed_still_flags(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(tmp_path, target_list=DEFAULT_RUNNER_TARGETS)
        assert code == 1, log
        assert "[FLAG] entry 1/1: no review workflow found" in log
        assert _RUNNER_TARGET_NOTE not in log

    def test_both_paths_is_a_notice_and_checked_as_a_direct_caller(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(
            tmp_path,
            prompts={_CONSUMER_WF: _runner_workflow(LATEST_RELEASE)},
            required_secrets=(),
            consumer_runs=None,
        )
        assert code == 0, log
        assert (
            "::notice::entry 1/1: a review workflow and a runner record both "
            "cover it (migration in progress); checked as a direct caller"
        ) in log
        assert "workflow=review-ai.yml" in log
        assert "pin freshness:" in log
        assert _RUNNER_TARGET_NOTE not in log
        assert "Consumer 1/1: OK" in log

    def test_an_unreadable_list_leaves_a_workflowless_entry_not_evaluated(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(tmp_path, target_list=FETCH_FAILS)
        assert code == 0, log
        assert "no review workflow found" not in log
        assert (
            "[WARN] entry 1/1: no review workflow, and the runner target list "
            "was not read -- not evaluated this run"
        ) in log
        assert "Consumer 1/1: not evaluated" in log
        assert NOT_EVALUATED_NOTICE in log
        assert "[WARN] could not read the runner target list" in log
        assert (
            "::notice::runner default prompts, target list, review pin or review runs could not be fetched"
            in log
        )
        summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
        assert "| 1/1 | not evaluated (runner target list not read) |" in summary
        assert _LIST_ROW.format("not evaluated") in summary.splitlines()

    @pytest.mark.parametrize(
        "target_list",
        [f"{_PILOT_RECORD} .github/prompts extra\n", None],
        ids=["malformed", "absent"],
    )
    def test_a_list_the_runner_refuses_flags_the_runner_not_the_consumer(
        self, tmp_path: Path, target_list: str | None
    ) -> None:
        code, log = self._run(tmp_path, target_list=target_list)
        assert code == 1, log
        assert (
            "[FLAG] runner target list is absent or malformed -- the runner "
            "refuses every dispatch"
        ) in log
        assert (
            "::error::Runner default prompts, target list, review pin or review runs flagged"
            in log
        )
        assert "::error::One or more consumers flagged" not in log
        assert "no review workflow found" not in log
        assert (
            "[WARN] entry 1/1: no review workflow, and the runner target list "
            "is refused -- not evaluated this run"
        ) in log
        assert "Consumer 1/1: not evaluated" in log
        assert "extra" not in log
        summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
        assert "| 1/1 | not evaluated (runner target list refused) |" in summary
        assert _LIST_ROW.format("FLAG: absent or malformed") in summary.splitlines()

    @pytest.mark.parametrize("name", PROMPT_FILES)
    def test_a_missing_runner_target_prompt_is_the_runner_default(
        self, tmp_path: Path, name: str
    ) -> None:
        code, log = self._run(
            tmp_path, prompts={f"{HEAD_ROOT}/.github/prompts/{name}": None}
        )
        assert code == 0, log
        assert f"prompt availability: {_RUNNER_DEFAULTS}" in log
        assert "no reviewer prompt at" not in log
        assert "Consumer 1/1: OK" in log
        assert "recovery not confirmed" not in log
        summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
        assert f"| 1/1 | {_RUNNER_DEFAULTS} |" in summary.splitlines()

    def test_an_incomplete_runner_target_prompt_still_flags(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(tmp_path, prompt_guidance=_lacking_matcher(tmp_path))
        assert code == 1, log
        assert "[FLAG] entry 1/1: reviewer prompt lacks: some-item" in log

    def test_an_unread_runner_target_prompt_is_not_evaluated(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(
            tmp_path,
            prompts={f"{HEAD_ROOT}/.github/prompts/code-review-system.md": FETCH_FAILS},
        )
        assert code == 0, log
        assert "[WARN] entry 1/1: could not read the reviewer prompt" in log
        assert "Consumer 1/1: not evaluated" in log
        assert NOT_EVALUATED_NOTICE in log

    @pytest.mark.parametrize(
        "checklist", ["", FETCH_FAILS], ids=["empty-checklist", "checklist-unread"]
    )
    def test_a_missing_system_prompt_does_not_hide_the_checklist(
        self, tmp_path: Path, checklist: object
    ) -> None:
        """The runner falls back file by file, so an absent system prompt
        says nothing about the checklist: an empty one fails prepare, and an
        unread one proves nothing (PR #332 round 1, codex)."""
        code, log = self._run(
            tmp_path,
            prompts={
                f"{HEAD_ROOT}/.github/prompts/code-review-system.md": None,
                f"{HEAD_ROOT}/.github/prompts/code-review-checklist.md": checklist,
            },
        )
        assert code == 0, log
        assert _RUNNER_DEFAULTS not in log
        assert "[WARN] entry 1/1: could not read the reviewer prompt" in log
        assert "Consumer 1/1: not evaluated" in log
        assert NOT_EVALUATED_NOTICE in log

    def test_an_incomplete_prompt_beside_a_missing_one_still_flags(
        self, tmp_path: Path
    ) -> None:
        code, log = self._run(
            tmp_path,
            prompts={f"{HEAD_ROOT}/.github/prompts/code-review-system.md": None},
            prompt_guidance=_lacking_matcher(tmp_path),
        )
        assert code == 1, log
        assert "[FLAG] entry 1/1: reviewer prompt lacks: some-item" in log

    def test_a_failed_lookup_is_not_reported_as_an_unread_list(
        self, tmp_path: Path
    ) -> None:
        """The list was read, and the runner row says so; only this entry's
        lookup failed (PR #332 round 1, claude)."""
        stub = tmp_path / "crashing_runner_targets.py"
        stub.write_text(
            "import runpy, sys\n"
            "if '--repo' in sys.argv[1:]:\n"
            "    raise AssertionError('lookup crashed')\n"
            f"sys.argv[0] = {str(RUNNER_TARGETS)!r}\n"
            f"runpy.run_path({str(RUNNER_TARGETS)!r}, run_name='__main__')\n",
            encoding="utf-8",
        )
        code, log = self._run(tmp_path, runner_targets=stub)
        assert code == 0, log
        assert (
            "[WARN] entry 1/1: no review workflow, and the runner target lookup "
            "failed -- not evaluated this run"
        ) in log
        assert "was not read" not in log
        assert "target list: readable" in log
        summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
        assert "| 1/1 | not evaluated (runner target list lookup failed) |" in summary

    def test_a_direct_callers_missing_prompt_still_flags(self, tmp_path: Path) -> None:
        code, log = self._run(
            tmp_path,
            target_list=DEFAULT_RUNNER_TARGETS,
            prompts={
                _CONSUMER_WF: _runner_workflow(LATEST_RELEASE),
                f"{HEAD_ROOT}/.github/prompts/code-review-system.md": None,
            },
            required_secrets=(),
            consumer_runs=None,
        )
        assert code == 1, log
        assert (
            "[FLAG] entry 1/1: no reviewer prompt at .github/prompts/code-review-system.md"
            in log
        )
        assert _RUNNER_DEFAULTS not in log


def test_every_expression_opener_in_the_workflow_is_closed() -> None:
    """GitHub parses ``${{`` anywhere in the file, run scripts and shell
    quoting included, and an unclosed one fails the whole workflow at load
    -- every job, not only the step. The harness above runs the step's shell
    directly and cannot see that, so this reads the raw text (#229 round 3:
    a shell pattern matching a literal expression opener did it). The whole
    file is read as one string, so an expression wrapped across lines counts
    as closed."""
    text = CONSUMER_HEALTH.read_text(encoding="utf-8")
    index = text.find("${{")
    while index != -1:
        close = text.find("}}", index + 3)
        line = text.count("\n", 0, index) + 1
        assert close != -1, f"consumer-health.yml:{line}: '${{{{' never closed"
        index = text.find("${{", close + 2)
