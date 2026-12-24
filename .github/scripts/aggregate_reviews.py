#!/usr/bin/env python3
"""Aggregate multi-LLM review results and post rule-based verdict.

Reads review-claude.json, review-codex.json, review-gemini.json,
applies severity-based rules, and posts a consolidated PR review.

Inline comments are posted by each reviewer job -- this script
handles only the summary verdict.

Reviewer payload contract (AT-1799):
    Every reviewer payload carries a first-class ``status`` field with one
    of three values:
      - "ok"          -- review completed normally; counts toward verdict
      - "early_exit"  -- reviewer stopped early on a fundamental flaw;
                         counts and drives the sequential early-exit bypass
      - "failed"      -- reviewer infrastructure failed; NEVER counted as
                         a performed review
    Parsing is fail-closed: a missing ``status`` field, or a
    present-but-unknown value, is normalized to "failed" (with a
    ::warning) so a payload that violates the contract can never
    masquerade as a healthy review.

    ``status`` is the single source of truth and is never inferred from
    other keys such as ``error`` or ``early_exit``. The inference shim for
    emitters pinned to pre-contract releases was removed once every
    emitter (base + wrapper) shipped ``status`` (AT-1954; contract
    introduced 2026-08-08).
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple, NoReturn, TypeGuard, cast

# Standard library only, through github_pr_support and review_status: this
# aggregate runs with no `pip install` (AT-2510), and
# test_actions_path_imports.py holds actual_models to that.
from actual_models import FIELD as ACTUAL_MODELS_FIELD, sanitize as sanitize_models

# The carry-over record and the response quorum have one home, read by
# prepare and by this aggregate alike (AT-4820).
from carry_over import (
    Candidate,
    approval_quorum,
    minimum_responses,
    is_config_id,
    is_diff_id,
    parse_candidate,
    refusal,
)

# The payload-shape pair is written once, in github_pr_support, so the two
# reviewer shims can gate their direct-write path on the SAME test this
# module applies -- see usable_verdict there. Imported under the names this
# module already used, because the shape is still this module's contract.
#
# It sits in github_pr_support and NOT in local_reviewer_support: this
# script is the Actions-path aggregate, run straight after setup-python
# with no `pip install`, so importing the local driver's support module
# put it behind that module's PyYAML dependency and broke every consumer
# (AT-2510).
from github_pr_support import (
    COMBINED_SIZE_AXIS,
    COMBINED_SIZE_VAR,
    REVIEW_MARKER,
    REVIEWER_NAMES as REVIEWER_NAMES,
    SEVERITY_ICONS,
    GH_TIMEOUT_SEC,
    describe_size_breach,
    describe_size_overage,
    describe_size_warning,
    display_path,
    fetch_paginated_nodes,
    fetch_round_count,
    trusted_post_author,
    fold_envelope,
    fold_markers_for,
    int_env,
    inline_post_envelope,
    inline_run_identity,
    is_valid_review as _is_valid_review,
    is_json_object,
    normalize_severity as _normalize_severity,
    array_field,
    object_field,
)

# The posting step's own thread matcher (stdlib-only, like this script): a
# re-raised major is the same finding a thread holds exactly when the
# posting step would have deduplicated it against that thread (AT-2843).
from post_inline_comments import DEDUP_STRONG_JACCARD, is_duplicate, normalize_body
from reviewer_roster import SUPPORTED_REVIEWERS, configured_reviewers

logger = logging.getLogger(__name__)

# Validate trusted configuration before any PR lookup, output or posting.
REVIEWERS: dict[str, str] = {
    name: f"review-{name}.json" for name in configured_reviewers()
}

# Max chars for issue description in verdict reason string.
# Keeps the PR review title concise while showing enough context.
DESC_TRUNCATE_LEN = 80
ERROR_TRUNCATE_LEN = 60
# Why a reviewer net wrote a failed verdict, as classified by that net in
# base-ai-review-single.yml: claude's (AT-2276), and gemini's and codex's for
# a step cut by its timeout (AT-2603). The payload keeps its ``error`` kind
# for every regex keyed on it and carries the class in ``error_cause``; only
# a value in this closed set is rendered, so a payload cannot put arbitrary
# text after the error.
ERROR_CAUSE_TEXT: dict[str, str] = {
    "rejected": "rejected -- actor not in allowed_bots",
    "timeout": "timeout -- step time limit reached",
    "action_error": "action_error -- action failed before producing a log",
    "quota_exhausted": "quota_exhausted -- token quota exhausted and API fallback unavailable",
    "attempt_timeout": "attempt_timeout -- per-attempt time limit reached",
}
# Which causes each net's kind may carry. A cause on any other kind, or one
# that kind's net never emits, would name the wrong cause, so it is not
# rendered.
ERROR_CAUSES_BY_KIND: dict[str, frozenset[str]] = {
    "action_invocation_failed": frozenset({"rejected", "timeout", "action_error"}),
    "script_invocation_failed": frozenset({"timeout"}),
    "cli_invocation_failed": frozenset(
        {"timeout", "quota_exhausted", "attempt_timeout"}
    ),
}
# Why a reviewer job was cancelled, as its 'Record cancel cause' step in
# base-ai-review-single.yml classified it (AT-3410). Only external_cancel is
# acted on; timeout is written so the two are told apart in the artifact.
CANCEL_CAUSE_FIELD = "cancel_cause"
CANCEL_CAUSE_EXTERNAL = "external_cancel"
# Bullet icon of a major an earlier round's thread disposes of (AT-2843).
DISPOSITIONED_ICON = "="
_DISMISS_MESSAGE = "Superseded by new review"
_REVIEW_MODE_SEQUENTIAL = "sequential"
_REVIEW_MODE_PARALLEL = "parallel"


def _is_comment_only() -> bool:
    return os.environ.get("ALLOW_AUTO_APPROVE", "false").lower() != "true"


def _blocks_merge_on_verdict() -> bool:
    """BLOCK_MERGE_ON_VERDICT: fail the job on a verdict that does not pass (AT-3114).

    Separate from ALLOW_AUTO_APPROVE, which decides what is posted; this
    decides only the job's conclusion, so a repository that keeps
    approvals off can still make the verdict a required check. Off unless
    exactly "true" (any case), like the killswitch.
    """
    return os.environ.get("BLOCK_MERGE_ON_VERDICT", "false").lower() == "true"


_PR_AUTHOR = os.environ.get("PR_AUTHOR", "")


def _resolve_thresholds(
    is_dependabot: bool,
) -> tuple[int, float]:
    """Return (CRITICAL_THRESHOLD, MAJOR_CONSENSUS_OVERLAP) based on PR author.

    Dependabot PRs use higher thresholds to tolerate single LLM false-positives;
    human-authored PRs retain strict defaults (1 critical blocks immediately).
    """
    if is_dependabot:
        return (
            int_env("DEPENDABOT_CRITICAL_THRESHOLD", 2),
            float(os.environ.get("DEPENDABOT_MAJOR_CONSENSUS_OVERLAP", "0.5")),
        )
    return (
        int_env("CRITICAL_THRESHOLD", 1),
        float(os.environ.get("MAJOR_CONSENSUS_OVERLAP", "0.3")),
    )


CRITICAL_THRESHOLD, MAJOR_CONSENSUS_OVERLAP = _resolve_thresholds(
    _PR_AUTHOR == "dependabot[bot]"
)

MAJOR_CONSENSUS_MIN = int_env("MAJOR_CONSENSUS_MIN", 2)
# The identity the aggregate's own verdict comments are posted under.
# NOTHING IN THIS MODULE READS IT TODAY: the stale fold used to, and since
# AT-2599 it keys on the review marker instead, because tidying needs no
# identity. It is kept, rather than deleted, for the reads that do need one
# -- a read that must decide whether to trust a verdict, not merely fold it,
# cannot use the marker, which anyone can quote. The local driver resolves
# this name from the default the aggregate step declares, so the two stay in
# step. Delete it if no such read lands.
BOT_LOGIN = os.environ.get("BOT_LOGIN", "github-actions[bot]")
# Fold evidence trusts only the actual inline/fold posting author (AT-2553),
# which can differ from the configurable aggregate-verdict identity.
INLINE_BOT_LOGIN = os.environ.get("INLINE_BOT_LOGIN", "github-actions[bot]")

# Map job conclusion -> human-readable missing-verdict reason.
# "skipped" means the job was conditionally excluded (e.g. wrong REVIEW_MODE).
_CONCLUSION_REASON: dict[str, str] = {
    "success": "early-exit or no-output",
    "failure": "failed (see logs)",
    "cancelled": "cancelled",
    "skipped": "skipped",
}
_CONCLUSION_REASON_UNKNOWN = "no verdict (unknown)"

STATUS_OK = "ok"
STATUS_EARLY_EXIT = "early_exit"
STATUS_FAILED = "failed"
_VALID_STATUSES = frozenset({STATUS_OK, STATUS_EARLY_EXIT, STATUS_FAILED})


def _normalize_status(name: str, review: dict[str, Any]) -> str:
    """Normalize and stamp ``status`` on the payload, returning it.

    A missing ``status`` field and a present-but-unknown value are both
    fail-closed to "failed" so a payload that violates the contract can
    never count as a performed review. Status is never inferred from
    ``error`` or ``early_exit``. Idempotent: downstream logic reads the
    stamped field as the single source of truth.
    """
    raw = review.get("status")
    if isinstance(raw, str) and raw in _VALID_STATUSES:
        return raw
    if "status" in review:
        print(
            f"::warning title={name.title()} unknown status::"
            f"status={raw!r} not in {sorted(_VALID_STATUSES)};"
            " treating as failed (fail-closed)",
            file=sys.stderr,
        )
    else:
        print(
            f"::warning title={name.title()} missing status::"
            f"status absent, expected one of {sorted(_VALID_STATUSES)};"
            " treating as failed (fail-closed)",
            file=sys.stderr,
        )
    # "failed" is what lets a net's error_cause render (_error_with_cause);
    # a status this function supplied is no evidence a net wrote the payload.
    review.pop("error_cause", None)
    review["status"] = STATUS_FAILED
    return STATUS_FAILED


def load_reviewer_conclusions() -> dict[str, str]:
    """Read per-reviewer job conclusions from env vars set by the workflow.

    Returns a dict mapping reviewer name -> conclusion string.
    Missing or empty env vars produce an empty string.
    """
    return {
        name: os.environ.get(f"REVIEWER_RESULT_{name.upper()}", "")
        for name in REVIEWERS
    }


def _missing_reason(conclusion: str) -> str:
    """Convert a job conclusion into a display reason for a missing verdict."""
    return _CONCLUSION_REASON.get(conclusion, _CONCLUSION_REASON_UNKNOWN)


def _get_available(
    reviews: Mapping[str, dict[str, Any] | None],
) -> dict[str, dict[str, Any]]:
    """Filter reviews to only those with valid responses.

    Reads the normalized ``status``: anything except "failed" counts.
    A partial-failure review that still reports status "ok" (an 'error'
    alongside 'issues') stays included so its issues contribute to verdict
    calculation; payloads whose status is "failed" -- including those that
    fail closed for a missing or unknown status -- are excluded entirely.
    """
    return {
        k: v
        for k, v in reviews.items()
        if k in REVIEWERS
        and v is not None
        and "summary" in v  # must have summary key (rejects empty {})
        and _normalize_status(k, v) != STATUS_FAILED
    }


def load_reviews() -> dict[str, dict[str, Any] | None]:
    reviews: dict[str, dict[str, Any] | None] = {}
    for name, filename in REVIEWERS.items():
        path = Path(filename)
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                _normalize_severity(data)
                if _is_valid_review(data):
                    _normalize_status(name, data)
                    reviews[name] = data
                else:
                    print(f"Malformed review payload: {name}", file=sys.stderr)
                    reviews[name] = None
            except (json.JSONDecodeError, OSError):  # fmt: skip
                reviews[name] = None
        else:
            reviews[name] = None
    return reviews


def _has_early_exit(available: dict[str, dict[str, Any]]) -> bool:
    """Check if any reviewer's normalized status is early_exit."""
    return any(
        _normalize_status(k, v) == STATUS_EARLY_EXIT for k, v in available.items()
    )


def _minimum_reviewers_for_verdict() -> int:
    """Require ceil(N/2) usable responses from the configured roster (AT-3164)."""
    return minimum_responses(len(REVIEWERS))


def _has_approval_quorum(available: dict[str, dict[str, Any]]) -> bool:
    """Require ceil(N/2)+1 responses, with at least three selected reviewers.

    This is a response quorum, not approval votes: the existing issue and
    disposition rules still decide the verdict. Usable ``ok`` and
    ``early_exit`` payloads count, including partial payloads already admitted
    by ``_get_available``; failed, missing and malformed payloads do not.
    Sequential early exit bypasses only insufficient-response handling, never
    this formal approval threshold. Count only configured identities.

    AT-3164 explicitly replaces AT-2124's full-coverage approval policy for
    N >= 4: approval attests to this response quorum, not to every configured
    reviewer having run. The roster still reports missing reviewers. For the
    shipped N = 3 roster, all three responses remain required, so its formal
    approval behavior is unchanged.
    """
    return approval_quorum(len(REVIEWERS), len(set(available) & set(REVIEWERS)))


_PARTIAL_SUMMARY_PREFIX = "partial:"


def _is_partial(review: dict[str, Any] | None) -> bool:
    """Return True if the reviewer hit a partial failure.

    Partial means: missing payload, an ``error`` field, a normalized
    ``status`` of "failed", or a summary that starts with ``partial:``
    (case-insensitive). These signals are emitted
    by ``review_gemini.py`` / ``review_codex.py`` / ``review_claude.py``
    when the underlying API call raised or returned a truncated response.
    """
    if review is None:
        return True
    if review.get("error"):
        return True
    if review.get("status") == STATUS_FAILED:
        return True
    summary = review.get("summary", "")
    return isinstance(summary, str) and summary.strip().lower().startswith(
        _PARTIAL_SUMMARY_PREFIX
    )


def _partial_short_message(
    name: str,
    review: dict[str, Any] | None,
    conclusion: str,
) -> str:
    """Build a short human-readable description for a partial reviewer."""
    if review is None:
        if conclusion:
            return _missing_reason(conclusion)
        return "no payload"
    err = review.get("error")
    if isinstance(err, str) and err:
        return _error_with_cause(err, review)
    summary = review.get("summary", "")
    if isinstance(summary, str) and summary:
        return summary[:ERROR_TRUNCATE_LEN]
    return "partial output"


def _emit_partial_observability(
    reviews: Mapping[str, dict[str, Any] | None],
    conclusions: dict[str, str],
) -> list[str]:
    """Emit GHA warnings + Job Summary rows per partial-failed reviewer.

    Returns the list of partial reviewer names so the caller can use the
    count when deciding whether to downgrade the verdict.
    """
    partial_names: list[str] = []
    summary_rows: list[str] = []
    for name in REVIEWERS:
        review = reviews.get(name)
        if not _is_partial(review):
            continue
        partial_names.append(name)
        msg = _partial_short_message(name, review, conclusions.get(name, ""))
        print(
            f"::warning title={name.title()} partial-fail::{msg}",
            file=sys.stderr,
        )
        summary_rows.append(f"| {name.title()} | {msg} |")

    step_summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary_rows and step_summary_path:
        try:
            with open(step_summary_path, "a", encoding="utf-8") as fh:
                fh.write("\n### Multi-LLM partial-fail reviewers\n\n")
                fh.write("| Reviewer | Reason |\n")
                fh.write("| --- | --- |\n")
                fh.write("\n".join(summary_rows))
                fh.write("\n")
        except OSError as e:
            print(
                f"::warning::Failed to write GITHUB_STEP_SUMMARY: {e}",
                file=sys.stderr,
            )
    return partial_names


def _all_reviewer_jobs_succeeded(total: int) -> bool:
    """True when every reviewer job reported `success`.

    Says nothing about why no payload arrived. The reviewer step in
    base-ai-review-single.yml is continue-on-error, so a reviewer whose CLI
    or action dies on a missing or bad credential reports `success` having
    uploaded nothing. Callers must not treat it as a benign classification;
    it only selects the indeterminate reason, and the round still fails CI
    (AT-2569).
    """
    conclusions = load_reviewer_conclusions()
    return len(conclusions) == total and all(
        v == "success" for v in conclusions.values()
    )


def _no_valid_payloads(
    reviews: Mapping[str, dict[str, Any] | None],
) -> bool:
    """True when no reviewer has a valid payload.

    ``reviews`` comes from load_reviews, which maps a missing file, an
    unparseable one and a schema-invalid one alike to None, so this cannot
    tell "nothing was written" from "something unusable was written".
    Error-bearing fallback payloads (e.g. the codex CLI-failure verdict) are
    valid payloads: their presence marks an infrastructure failure the
    reviewer was able to report, which is strictly more than this predicate
    can tell its callers.
    """
    return all(v is None for v in reviews.values())


def _check_insufficient(
    available: dict[str, dict[str, Any]],
    reviews: Mapping[str, dict[str, Any] | None],
    total: int,
) -> tuple[str, str] | None:
    if len(available) < _minimum_reviewers_for_verdict():
        # Only bypass minimum-reviewer check in sequential mode where
        # early_exit intentionally skips subsequent reviewers.
        review_mode = os.environ.get("REVIEW_MODE", _REVIEW_MODE_PARALLEL)
        if review_mode == _REVIEW_MODE_SEQUENTIAL and _has_early_exit(available):
            return None
        if len(available) == 0:
            if _no_valid_payloads(reviews) and _all_reviewer_jobs_succeeded(total):
                return (
                    "comment",
                    f"0/{total} LLM responses -- no reviewer output,"
                    " cause indeterminate",
                )
            return (
                "comment",
                f"0/{total} LLM responses -- all failed, manual review required",
            )
        n = len(available)
        return "request_changes", f"{n}/{total} LLM responses -- manual review required"
    return None


def _check_criticals(all_issues: list[dict[str, Any]]) -> tuple[str, str] | None:
    criticals = [i for i in all_issues if i.get("severity") == "critical"]
    if len(criticals) >= CRITICAL_THRESHOLD:
        reviewers = sorted({str(r) for i in criticals if (r := i.get("reviewer"))})
        desc = criticals[0].get("description", "")[:DESC_TRUNCATE_LEN]
        return (
            "request_changes",
            f"{len(criticals)} critical issue(s) ({', '.join(reviewers)}): {desc}",
        )
    return None


def _normalize_desc(text: str) -> set[str]:
    """Extract lowercase words from a description for consensus matching."""
    return set(re.findall(r"\w+", text.lower()))


def _check_major_consensus(all_issues: list[dict[str, Any]]) -> tuple[str, str] | None:
    """Check if 2+ reviewers flagged similar major issues on the same file.

    Consensus requires same file + overlapping description words (>30%).
    Major issues without a file path fall through to a comment verdict.
    """
    majors = [i for i in all_issues if i.get("severity") == "major"]
    if not majors:
        return None
    # Group by file, then check if different reviewers raised similar issues
    file_issues: dict[str, list[dict[str, Any]]] = {}
    for issue in majors:
        file_path = issue.get("file")
        if not file_path:
            continue
        if not issue.get("reviewer"):
            continue
        file_issues.setdefault(file_path, []).append(issue)
    consensus_files: list[str] = []
    for fp, issues in file_issues.items():
        reviewers_with_consensus: set[str] = set()
        for i, a in enumerate(issues):
            for b in issues[i + 1 :]:
                if a["reviewer"] == b["reviewer"]:
                    continue
                words_a = _normalize_desc(a.get("description", ""))
                words_b = _normalize_desc(b.get("description", ""))
                if not words_a or not words_b:
                    continue
                overlap = len(words_a & words_b) / min(len(words_a), len(words_b))
                if overlap > MAJOR_CONSENSUS_OVERLAP:
                    reviewers_with_consensus.add(a["reviewer"])
                    reviewers_with_consensus.add(b["reviewer"])
        if len(reviewers_with_consensus) >= MAJOR_CONSENSUS_MIN:
            consensus_files.append(fp)
    if consensus_files:
        files_str = ", ".join(consensus_files)
        return "request_changes", f"Major issue consensus ({files_str})"
    return None


def _current_pr_head(pr_number: str, repo: str) -> str | None:
    """The PR's head SHA as GitHub reports it now, or None if unobtainable.

    None is "could not determine", never "not stale" -- the caller decides
    what to do with that, and the two must not be confused here.
    """
    try:
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}/pulls/{pr_number}", "--jq", ".head.sha"],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SEC,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"::warning::Head lookup failed: {exc}", file=sys.stderr)
        return None
    if result.returncode != 0:
        print(
            f"::warning::Head lookup failed: {result.stderr.strip()}", file=sys.stderr
        )
        return None
    return result.stdout.strip() or None


def _reviewed_head_against_live() -> tuple[str, str | None] | None:
    """The head this run reviewed and the PR's head now, or None if unasked.

    None means there is nothing to compare: no HEAD_SHA (prepare failed,
    AT-2087, or skipped for size, AT-1975) or no PR to ask about. A live head
    of None means the lookup itself failed.
    """
    reviewed = os.environ.get("HEAD_SHA", "").strip()
    if not reviewed:
        return None
    pr_number = os.environ.get("PR_NUMBER", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not pr_number or not repo:
        return None
    return reviewed, _current_pr_head(pr_number, repo)


def _head_is_stale() -> bool:
    """True when a newer commit has superseded the head this run reviewed.

    One of two ways a run learns it does not owe the PR a verdict; the other
    is _cancelled_before_any_review (AT-3410), which covers the same head.
    Neither reads the reviewer job conclusions: a cancel and a job timeout
    both report every reviewer `cancelled` (probe runs 43020520145,
    43020532010, 43020544005), and a cancel lands wherever the reviewers
    happen to be -- run 33615176056 had all three `cancelled` and two of them
    had already uploaded real reviews. No threshold over those values is
    correct in both directions, so none is taken.

    If the head has moved, this run's verdict is about a commit nobody is
    looking at any more; a run for the current commit exists or will, and
    posting would race it for the same slot (AT-2092). Under runner queueing
    (ai-dev-pr-review-runner#22) that run starts only after this one ends, so
    a verdict posted here would be the newest one on the PR, about the wrong
    commit, until that run finishes.

    Two cases are deliberately not stale:

    * no HEAD_SHA -- prepare never resolved one, so it either failed
      (AT-2087) or skipped for size (AT-1975). Both owe the PR a verdict and
      there is nothing to compare anyway.
    * the head could not be determined -- rate limit, network, a PR that no
      longer exists. Failing that way posts a verdict that may be redundant;
      failing the other way drops one silently. Redundancy is visible and a
      later run's verdict supersedes it; a dropped verdict is the defect this
      whole file exists to prevent.
    """
    heads = _reviewed_head_against_live()
    if heads is None or heads[1] is None:
        return False
    return heads[0] != heads[1]


def _head_is_unchanged() -> bool:
    """True only when the PR's head is confirmed to be the one reviewed.

    Not ``not _head_is_stale()``: that is also true when nothing could be
    compared, and this answer suppresses a verdict, so it must fail toward
    posting instead.
    """
    heads = _reviewed_head_against_live()
    return heads is not None and heads[1] is not None and heads[0] == heads[1]


def _external_cancel_reviewers(
    reviews: Mapping[str, dict[str, Any] | None],
) -> list[str]:
    """Reviewers whose job recorded it was cancelled from outside (AT-3410).

    ``cancel_cause`` is written by the reviewer job's 'Record cancel cause'
    step in base-ai-review-single.yml, which runs after every model step and
    strips the field when the job is not being cancelled, so a model cannot
    leave one behind. Only the exact value counts; a missing field -- a
    reviewer pinned before AT-3410 -- or any other value is no cancel.
    """
    return [
        name
        for name, review in reviews.items()
        if name in REVIEWERS
        and review is not None
        and review.get(CANCEL_CAUSE_FIELD) == CANCEL_CAUSE_EXTERNAL
    ]


def _cancelled_before_any_review(
    reviews: Mapping[str, dict[str, Any] | None],
) -> bool:
    """True when this run was cancelled from outside before anyone reviewed.

    All three must hold, so that a verdict only this run could give is never
    dropped (AT-3410):

    * a reviewer recorded ``external_cancel`` -- a cancel that landed short
      of its job's cap, so not a timeout, which is a real outcome of this
      round and still posts;
    * the head is confirmed unchanged -- a moved head is _head_is_stale's,
      and an unknown one fails toward posting;
    * no reviewer produced a usable payload -- run 33615176056 was cancelled
      after two real reviews, and its partial verdict still posts.

    What remains is a run a cancel stopped before any reviewer had a review
    to give. Its "0/N all failed" says the reviewers failed when they were
    stopped, which dev-dotfiles#252 showed for three minutes (run
    42937609117).
    """
    if not _external_cancel_reviewers(reviews):
        return False
    if _get_available(reviews):
        return False
    return _head_is_unchanged()


def _prepare_failure_result() -> str | None:
    """prepare's result when it did not succeed, else None.

    The orchestrator gates the reviewer jobs on prepare but cannot gate this
    job on it: its name is a required status context, and a job that never
    runs reports nothing, so the check sits Pending with no failure to explain
    it -- the AT-1975 defect reached through a different door (AT-2087).

    Unset is treated as success so that a caller pinned to a tag that predates
    this input keeps the old path.
    """
    result = os.environ.get("PREPARE_RESULT", "").strip().lower()
    if result in ("", "success"):
        return None
    return result


def format_prepare_failure_summary(result: str, run_url: str) -> str:
    """Verdict body for a run where prepare did not succeed.

    prepare dies before publishing anything -- no head_sha, no size numbers, no
    reviewer artifacts -- so the body cannot name a measurement the way the
    size-skip body does. It names the job to open instead: the reason is in
    that job's log, and pointing at it is the difference between a check that
    blocks and a check that blocks actionably.
    """
    headline = (
        f"**Result: [X] Review did not run -- the prepare job reported `{result}`**"
    )
    why_red = (
        "No reviewer ran, so this check reports a failure rather than a"
        " verdict. That is deliberate: a required check that is never"
        " reported stays Pending forever with nothing to act on."
    )
    where = (
        "The reason is in the `review / prepare / Prepare Review Context` job"
        " of this run"
    )
    where += f": {run_url}" if run_url else "."
    causes = [
        "Known causes:",
        "",
        "1. **`PR_SIZE_LIMIT` (or `PR_SIZE_LIMIT_ADDITIONS` /"
        " `PR_SIZE_LIMIT_DELETIONS`) is not an integer, or `PR_SIZE_WARN_PERCENT`"
        " is not an integer from 1 to 99.** Fix the repository variable"
        " (Settings -> Secrets and variables -> Actions -> Variables) or remove"
        " it to fall back to the default.",
        "2. **The PR head could not be resolved**, or the checked-out tree did"
        " not match the commit the diff is about. The log names the two SHAs.",
        "3. **Checkout, GitHub API, or runner failure.** Usually transient --"
        " re-run the workflow.",
        "4. **The diff is empty.** The PR changes nothing against its base,"
        " or a merged PR's changes could not be reconstructed from its merge"
        " commit. The log names the diff strategy that came up empty.",
    ]
    lines = [
        REVIEW_MARKER,
        "## [bot] Multi-LLM Review Summary",
        "",
        headline,
        "",
        "---",
        "",
        why_red,
        "",
        where,
        "",
        *causes,
        "",
        "This check turns green once prepare succeeds and the reviewers report.",
    ]
    return "\n".join(lines)


class SizeBreach(NamedTuple):
    """One size limit the PR exceeded, as prepare measured it (AT-3052).

    `axis` is `changed` on the combined gate, `added` or `deleted` on the
    per-axis one; `var` is the variable the axis was held to, which is
    PR_SIZE_LIMIT for an axis whose own variable is unset.
    """

    value: str
    axis: str
    var: str
    limit: str

    def describe(self) -> str:
        return describe_size_breach(self.value, self.axis, self.var, self.limit)


def _size_skip_details() -> list[SizeBreach] | None:
    """Each exceeded size limit when prepare skipped for size, else None.

    prepare gates the reviewer jobs on the size limits but cannot skip this
    job: its name is a required status context, and a job that never runs
    reports nothing, so the check sits Pending with no failure to explain it.
    The aggregate therefore runs on the skip path and renders it (AT-1975).

    SIZE_EXCEEDED / SIZE_AXES / SIZE_TOTAL / SIZE_LIMIT are space-separated
    and aligned by position. An empty SIZE_EXCEEDED is a prepare from before
    AT-3052, which only ever had the combined gate.
    """
    if os.environ.get("SIZE_SKIPPED", "false").strip().lower() != "true":
        return None
    exceeded = os.environ.get("SIZE_EXCEEDED", "").split() or [COMBINED_SIZE_VAR]
    axes = os.environ.get("SIZE_AXES", "").split()
    totals = os.environ.get("SIZE_TOTAL", "").split()
    limits = os.environ.get("SIZE_LIMIT", "").split()

    def at(values: list[str], index: int, fallback: str) -> str:
        return values[index] if index < len(values) else fallback

    return [
        SizeBreach(
            value=at(totals, index, "unknown"),
            axis=at(axes, index, COMBINED_SIZE_AXIS),
            var=var,
            limit=at(limits, index, "unknown"),
        )
        for index, var in enumerate(exceeded)
    ]


def _size_warnings() -> list[str]:
    """One warning line per size check prepare found near its limit (AT-2415).

    SIZE_WARNED / SIZE_WARN_AXES / SIZE_WARN_TOTAL / SIZE_WARN_LIMIT are
    aligned by position like the SIZE_EXCEEDED lists. An entry whose numbers
    are missing or unparseable is dropped: a warning is advice, and a
    percentage made up from "unknown" would be worse than none.

    Rendered on the reviewed path only. On the size-skip verdict the review
    is already blocked and its remedy already says how to split, so a
    sibling axis near its own limit is left to prepare's `::notice::`.
    """
    warned = os.environ.get("SIZE_WARNED", "").split()
    axes = os.environ.get("SIZE_WARN_AXES", "").split()
    totals = os.environ.get("SIZE_WARN_TOTAL", "").split()
    limits = os.environ.get("SIZE_WARN_LIMIT", "").split()
    lines: list[str] = []
    for var, axis, total, limit in zip(warned, axes, totals, limits):
        if total.isdigit() and limit.isdigit() and int(limit) > 0:
            lines.append(describe_size_warning(int(total), axis, var, int(limit)))
    return lines


# Paths named on the size-exclusion line; a vendored tree runs to thousands
# of files, and the count says how many more there are (AT-3592).
SIZE_EXCLUDED_LIST_MAX = 20


def _size_exclusion_note() -> str | None:
    """The lines prepare left out of the size count, or None when none were.

    prepare subtracts files `.github/lens-ignore` excludes at both the base
    and the head commit before comparing against the size limits (AT-3592), so the count it
    compared can be lower than GitHub's. Said on the verdict, paths only,
    so that is never silent.
    """
    raw_lines = os.environ.get("SIZE_EXCLUDED_LINES", "").strip()
    if not raw_lines.isdigit() or int(raw_lines) == 0:
        return None
    paths = [
        line.strip()
        for line in os.environ.get("SIZE_EXCLUDED_PATHS", "").splitlines()
        if line.strip()
    ]
    raw_files = os.environ.get("SIZE_EXCLUDED_FILES", "").strip()
    files = int(raw_files) if raw_files.isdigit() else len(paths)
    shown = paths[:SIZE_EXCLUDED_LIST_MAX]
    listed = ", ".join(f"`{display_path(path)}`" for path in shown)
    rest = files - len(shown)
    if rest > 0:
        listed = f"{listed} and {rest} more" if listed else f"{rest} paths not listed"
    return (
        f"[i] size: {raw_lines} changed lines in {files} file(s) matched by"
        f" `{LENS_IGNORE_PATH}` at both the base and the head were not counted toward"
        f" the size limit: {listed or 'paths not reported'}"
    )


def _size_overage_sentence(breaches: list[SizeBreach]) -> str:
    """` Over by ...; split into at least K PRs.`, or "" when not computable."""
    if not breaches or not all(
        b.value.isdigit() and b.limit.isdigit() for b in breaches
    ):
        return ""
    overage = describe_size_overage(
        [(int(b.value), b.axis, int(b.limit)) for b in breaches]
    )
    return f" {overage[0].upper()}{overage[1:]}."


def format_size_skip_reason(breaches: list[SizeBreach]) -> str:
    """`{value} {axis} lines exceeds {VAR} {limit}`, joined with `; `."""
    return "; ".join(breach.describe() for breach in breaches)


def _is_combined_breach(breaches: list[SizeBreach]) -> bool:
    return (
        len(breaches) == 1
        and breaches[0].axis == COMBINED_SIZE_AXIS
        and breaches[0].var == COMBINED_SIZE_VAR
    )


def format_size_skip_summary(breaches: list[SizeBreach]) -> str:
    """Verdict body for a review skipped because the PR is too large.

    Names the measurement and both remedies: the original defect was not that
    large PRs are blocked -- they already were -- but that nothing said so or
    said what to do about it. On the combined gate the headline keeps its
    pre-AT-3052 wording, which consumers' gates and the drill pin.
    """
    if _is_combined_breach(breaches):
        only = breaches[0]
        measurement = f"{only.value} changed lines exceeds the limit of {only.limit}"
    else:
        measurement = format_size_skip_reason(breaches)
    headline = f"**Result: [X] Review skipped -- PR too large** -- {measurement}"
    exclusion = _size_exclusion_note()
    if exclusion:
        headline = f"{headline}\n\n> {exclusion}"
    why_red = (
        "No reviewer ran, so this check reports a failure rather than a"
        " verdict. That is deliberate: a required check that is never"
        " reported stays Pending forever with nothing to act on."
    )
    each_part = " and ".join(f"{b.limit} {b.axis} lines" for b in breaches)
    remedy_split = (
        f"1. **Split this PR** so each part is at or under {each_part}."
        f"{_size_overage_sentence(breaches)}"
    )
    raise_vars = " and ".join(
        f"the `{b.var}` repository variable above {b.value}" for b in breaches
    )
    remedy_limit = (
        f"2. **Raise the limit for this repository** by setting {raise_vars}"
        " (Settings -> Secrets and variables -> Actions -> Variables),"
        " then re-run this workflow."
    )
    tradeoff = (
        "Raising the limit makes the reviewers read a larger diff, which costs"
        " more and reviews less closely -- splitting is preferred where it is"
        " possible."
    )
    lines = [
        REVIEW_MARKER,
        "## [bot] Multi-LLM Review Summary",
        "",
        headline,
        "",
        "---",
        "",
        why_red,
        "",
        "To proceed, either:",
        "",
        remedy_split,
        remedy_limit,
        "",
        tradeoff,
    ]
    return "\n".join(lines)


LENS_IGNORE_PATH = ".github/lens-ignore"
# Machine-readable marker for the policy-skip verdict, in the same family as
# REVIEW_MARKER. A consumer gate that must not merge on a skipped review keys
# on it: conclusion == success AND the latest LENS comment lacks this marker.
# It cannot key on the conclusion alone, because that path reports success by
# decision (see main), and a job conclusion cannot be neutral.
POLICY_SKIP_MARKER = "<!-- lens:skipped reason=policy-excluded-only files={n} -->"
# Roster reason on the policy-skip path. Spelled apart from the plain
# "skipped" of a REVIEW_MODE-excluded job: that one means the round ran
# without this reviewer, this one means no round ran at all, and a gate
# reading a zero roster on a green run has only the reason to tell them apart.
POLICY_SKIP_ROSTER_REASON = "skipped (policy)"
# Roster reason on a carried approval (AT-4820): no reviewer ran on this
# head. Not benign by default: a gate that accepts carried approvals says so.
CARRIED_OVER_ROSTER_REASON = "skipped (carried over)"


def _excluded_paths() -> list[str]:
    """Paths prepare removed from the diff by policy, one per input line."""
    raw = os.environ.get("EXCLUDED_PATHS", "")
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _binary_paths() -> list[str]:
    """Paths pr.diff carried as binary, one per input line (AT-3593)."""
    raw = os.environ.get("BINARY_PATHS", "")
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _excluded_count() -> int:
    """EXCLUDED_COUNT as an int; the path list's length when it is unusable."""
    raw = os.environ.get("EXCLUDED_COUNT", "").strip()
    if raw.isdigit():
        return int(raw)
    return len(_excluded_paths())


def _policy_skip_details() -> list[str] | None:
    """The excluded paths when prepare skipped the review by policy, else None.

    Like the size skip, prepare gates the reviewer jobs but cannot skip this
    job, so the aggregate renders the skip. Unlike the size skip it is not a
    failure: nothing in the PR was review material, by the consumer's own
    rule, and the check reports success (AT-2206).
    """
    if os.environ.get("POLICY_SKIPPED", "false").strip().lower() != "true":
        return None
    return _excluded_paths()


def format_policy_skip_summary(paths: list[str]) -> str:
    """Verdict body for a review skipped because every file was policy-excluded.

    Names the rule file and the paths (never their content) so the skip is
    auditable on the PR, and carries POLICY_SKIP_MARKER to record why the
    round was skipped. A comment never carries a merge decision.
    """
    count = len(paths)
    headline = "**Result: [OK] Review skipped -- only policy-excluded files changed**"
    why = (
        f"No reviewer ran: every changed file in this PR matched"
        f" `{LENS_IGNORE_PATH}`, so its hunks were removed from the diff before"
        " review and nothing was left to review."
    )
    # prepare already sanitizes; rendered through display_path again so a
    # path list from any other producer cannot close the code span either.
    listed = [f"- `{display_path(path)}`" for path in paths] or [
        "- (paths not reported)"
    ]
    outcome = (
        "This check reports success by policy: the excluded content is not"
        " review material, and this is not a review of it. The"
        " `<!-- lens:skipped ... -->` marker in this comment records why this"
        " round was skipped. The merge is decided by the repository's"
        " ruleset, not by this comment."
    )
    lines = [
        REVIEW_MARKER,
        POLICY_SKIP_MARKER.format(n=count),
        "## [bot] Multi-LLM Review Summary",
        "",
        headline,
        "",
        "---",
        "",
        why,
        "",
        f"{count} file(s) excluded by policy ({LENS_IGNORE_PATH}):",
        "",
        *listed,
        "",
        outcome,
    ]
    return "\n".join(lines)


def apply_verdict_rules(
    reviews: Mapping[str, dict[str, Any] | None],
    dispositioned: Mapping[tuple[str, int], str] | None = None,
) -> tuple[str, str, dict[str, dict[str, Any]]]:
    """Apply severity-based verdict rules. Returns (verdict, reason, available).

    A major ``dispositioned`` names (``_dispositioned_majors``) is left out
    of the rules entirely, so it cannot reach major consensus either: a
    dispositioned major counts nowhere (AT-2843, the leader's extension of
    the user's 2026-10-27 decision).
    """
    available = _get_available(reviews)
    total = len(REVIEWERS)

    result = _check_insufficient(available, reviews, total)
    if result:
        return (*result, available)

    skip = dispositioned or {}
    all_issues: list[dict[str, Any]] = []
    for name, review in available.items():
        for index, issue in enumerate(review.get("issues", [])):
            if (name, index) not in skip:
                all_issues.append({**issue, "reviewer": name})

    if not all_issues:
        n = len(available)
        # "standing" when the skip emptied the list: issues were raised.
        none = "no issues standing" if skip else "no issues"
        return "approve", f"{n}/{total} LLM responses -- {none}", available

    result = _check_criticals(all_issues)
    if result:
        return (*result, available)

    result = _check_major_consensus(all_issues)
    if result:
        return (*result, available)

    severity_counts = Counter(
        i["severity"] for i in all_issues if i.get("severity") in SEVERITY_ICONS
    )
    if severity_counts.get("major", 0) > 0:
        n_major = severity_counts["major"]
        reason = (
            f"{len(available)}/{total} LLM responses -- "
            f"{n_major} major issue(s) (no consensus, review recommended)"
        )
        return "approve", reason, available

    reason = f"{len(available)}/{total} LLM responses -- minor/suggestion only"
    return "approve", reason, available


def _count_unreviewed_majors(
    available: dict[str, dict[str, Any]],
    dispositioned: Mapping[tuple[str, int], str] | None = None,
) -> int:
    """Count major issues in this round that no disposition has closed.

    "Unreviewed" is the headline's own word for them: a major counts
    unless ``dispositioned`` names it -- (reviewer, issue index) pairs
    ``_dispositioned_majors`` matched to a resolved thread an earlier round
    opened and a human answered (AT-2843). Omitting it counts every major,
    which is the side that withholds.

    One computation, two readers: main() calls this once and passes the
    value to both ``format_summary``, which renders it, and
    ``post_verdict``, which gates the formal approval on it -- so the
    comment can never say "2 unreviewed major issue(s)" over a posted
    APPROVED review (AT-2823). Neither reader recounts; the value is a
    parameter on both, the way ``approve_quorum`` is. ``format_summary``
    is handed the same ``dispositioned`` map, so the body's major lines
    are the headline's N.
    """
    skip = dispositioned or {}
    return sum(
        1
        for name, review in available.items()
        for index, issue in enumerate(review.get("issues", []))
        if issue.get("severity") == "major" and (name, index) not in skip
    )


# The Resolve Policy closes (AGENTS.md) that stand across rounds, as the
# reply that closes a thread opens with them. Not "Fixed:": it claims the
# code changed, so a reviewer raising the finding again is evidence the fix
# did not hold, and a real fix needs no suppression -- the reviewers stop
# raising it. Not "Handled in thread" (a Duplicate close): it asserts
# nothing itself and points at a thread this does not read; the canonical
# thread, same text on the same file, matches on its own close. Outdated is
# not one either: it minimizes and carries no reply.
_DISPOSITION_PREFIXES = (
    "By design:",
    "Deferred to",
    "Won't fix",
)
# Trusted authorAssociation is the fast path: the repository's owner, a
# member of the owning org, or an invited collaborator. A visible read-only
# org member still passes. When a token hides that association, only an
# independently verified repository writer/admin passes the fallback. The PR
# author is not excluded, by decision: here the author is normally a member
# and disposes of majors on their own PR, as the merge ruleset already lets
# them resolve threads. So with auto-approve on, the formal approval that
# follows is author-clearable; a repository that needs an independent
# approval must require a human one.
_DISPOSING_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
# The first comment's rendered first line, as post_inline_comments writes
# it for a major: `+ **major** (<reviewer>): <description>`.
_POSTED_MAJOR_RE = re.compile(
    rf"^{re.escape(SEVERITY_ICONS['major'])} \*\*major\*\* "
    rf"\((?:{'|'.join(re.escape(r) for r in SUPPORTED_REVIEWERS)})\): \S"
)
# Newest comments read per thread. A disposition followed by more than this
# many comments falls out of the window and the major withholds again --
# the safe side.
_DISPOSITION_TAIL_COMMENTS = 20
# `head` is the thread's opening comment; `tail` its newest replies, read
# separately so a long thread cannot push either out of one window.
_DISPOSITION_THREADS_QUERY = f"""
query($owner: String!, $name: String!, $pr: Int!,
      $first: Int!, $after: String) {{
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $pr) {{
      reviewThreads(first: $first, after: $after) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{
          isResolved
          path
          line
          head: comments(first: 1) {{
            nodes {{ author {{ login __typename }} authorAssociation body }}
          }}
          tail: comments(last: {_DISPOSITION_TAIL_COMMENTS}) {{
            nodes {{ author {{ login __typename }} authorAssociation body }}
          }}
        }}
      }}
    }}
  }}
}}
"""
_DISPOSITION_PAGE_SIZE = 50


def _comment_fields(node: dict[str, Any]) -> dict[str, Any]:
    author = object_field(node, "author")
    return {
        "login": author.get("login") or "",
        "author_type": author.get("__typename") or "",
        "association": node.get("authorAssociation") or "",
        "body": node.get("body") or "",
    }


def _repository_writer(repo: str, login: str) -> bool:
    """Verify effective write access when a token hides org membership (AT-3213)."""
    parts = repo.split("/")
    if (
        len(parts) != 2
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", parts[0])
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", parts[1])
        or parts[1] in (".", "..")
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", login)
    ):
        return False
    try:
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}/collaborators/{login}/permission"],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SEC,
        )
        if result.returncode != 0:
            return False
        data = json.loads(result.stdout)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return False
    if not is_json_object(data):
        return False
    response_login = object_field(data, "user").get("login")
    # GitHub maps maintain to legacy write and triage to read here. Custom
    # role_name strings alone say nothing about the base access granted.
    return (
        data.get("permission") in ("write", "admin")
        and isinstance(response_login, str)
        and response_login.casefold() == login.casefold()
    )


def _parse_disposition_threads(
    nodes: list[dict[str, Any]],
    *,
    repo: str = "",
    permission_cache: dict[tuple[str, str], bool] | None = None,
) -> list[dict[str, Any]]:
    """The resolved threads that close a posted major, in ``is_duplicate``'s shape.

    Narrow on purpose, because a match lets a reply neutralize a
    reviewer's major. A thread qualifies only when all hold:

    * it is resolved;
    * its first comment is the posting step's -- authored by
      ``INLINE_BOT_LOGIN`` (``trusted_post_author``, the identity the PR
      cannot post under) and rendered as a major, so a thread a person
      opened, or one a minor opened, disposes of nothing;
    * its newest reply from a person (a non-Bot account that still exists)
      opens with a standing disposition prefix -- a silent resolve, a bare
      "thanks", or a later reply that withdraws the disposition does not
      count -- and that person is the repository's OWNER, MEMBER or
      COLLABORATOR, or independently verified to have effective write/admin
      access. Org membership can be hidden from workflow tokens; a weaker
      association alone never clears a major (anyone's later reply can
      still withdraw one: the failure side withholds).

    Each kept thread carries the disposition and who gave it, for the body
    to show.
    """
    kept: list[dict[str, Any]] = []
    if permission_cache is None:
        permission_cache = {}
    for node in nodes:
        if node.get("isResolved") is not True:
            continue
        head = array_field(object_field(node, "head"), "nodes")
        if not head:
            continue
        first = _comment_fields(head[0])
        if not trusted_post_author(first, INLINE_BOT_LOGIN):
            continue
        envelope = inline_post_envelope(first["body"])
        posted = envelope[3] if envelope else first["body"]
        if not _POSTED_MAJOR_RE.match(posted.partition("\n")[0]):
            continue
        tail = [
            _comment_fields(c) for c in array_field(object_field(node, "tail"), "nodes")
        ]
        # The opening comment is in the window only on a short thread; on
        # the local driver it is a User's, so it is excluded by identity.
        human = [
            c
            for c in tail
            if c["login"] and c["author_type"] not in ("", "Bot") and c != first
        ]
        if not human:
            continue
        reply = human[-1]["body"].lstrip()
        prefix = next((p for p in _DISPOSITION_PREFIXES if reply.startswith(p)), None)
        if prefix is None:
            continue
        if not _trusted_disposer(human[-1], repo, permission_cache):
            continue
        kept.append(
            {
                "path": node.get("path") or "",
                # `line` alone, as _parse_thread_nodes reads it: GitHub nulls
                # it on an outdated thread, and both readers must then skip
                # the window alike.
                "line": node.get("line"),
                # The whole posted body, as _parse_thread_nodes normalizes it
                # for the posting step's own dedup, so both score alike.
                "body": normalize_body(posted),
                # In backticks, not a bare @login: the verdict is reposted
                # every round, and a mention would re-notify each time.
                "disposition": f"{prefix.rstrip(':')} by `{human[-1]['login']}`",
            }
        )
    return kept


def _fetch_disposition_threads(repo: str, pr_number: str) -> list[dict[str, Any]]:
    """The PR's dispositioned major threads; [] on failure, which withholds."""
    parts = repo.split("/", 1)
    if len(parts) != 2:
        return []
    owner, name = parts
    permission_cache: dict[tuple[str, str], bool] = {}
    return fetch_paginated_nodes(
        _DISPOSITION_THREADS_QUERY,
        "reviewThreads",
        owner,
        name,
        pr_number,
        page_size=_DISPOSITION_PAGE_SIZE,
        transform=lambda nodes: _parse_disposition_threads(
            nodes, repo=repo, permission_cache=permission_cache
        ),
    )


def _dispositioned_majors(
    available: dict[str, dict[str, Any]],
    threads: list[dict[str, Any]],
    quoted: list[dict[str, Any]] | None = None,
) -> dict[tuple[str, int], str]:
    """This round's majors an earlier round already disposes of (AT-2843, AT-3428).

    A major matches a thread when the posting step would deduplicate it
    against that thread -- ``post_inline_comments.is_duplicate``, same
    file and near-identical text, line distance ignored at the strong
    threshold because a rebase moves lines -- which is also why a re-raised
    major opens no new thread: the old one is the only place its
    disposition can be.

    A major no thread holds -- folded into a fold comment, or with no file
    or no line -- matches ``quoted``, the replies
    ``_parse_quoted_dispositions`` read, at the strong threshold alone, on
    its description's first line, which is what a fold comment or a verdict
    renders. The newest reply that addresses it decides, so a later one
    can withdraw. A reply bound to a verdict answers only a major without
    a line. A major that any posting-step thread matches (``holds``
    entries, resolved or not, opened before or after the reply) is the
    thread route's alone: the finding is answered on its thread, as the
    skill's Stage 1 says, and a thread that stays open or is reopened
    outranks a quoted reply. Keyed (reviewer, issue index) into
    ``available``.

    Read everywhere a major counts: the verdict rules (so two reviewers
    re-raising a dispositioned major reach no consensus), the approve
    withhold, the headline and the body -- the user's 2026-10-27 decision
    as the leader extended it to the consensus rule.
    """
    out: dict[tuple[str, int], str] = {}
    for name, review in available.items():
        for index, issue in enumerate(review.get("issues", [])):
            if issue.get("severity") != "major":
                continue
            try:
                line = int(issue["line"]) if issue.get("line") is not None else None
            except (TypeError, ValueError):
                line = None
            path = issue.get("file") or ""
            if path:
                for thread in threads:
                    if is_duplicate(
                        path, issue.get("description"), [thread], line=line
                    ):
                        out[(name, index)] = thread["disposition"]
                        break
            if (name, index) in out:
                continue
            # Any thread the posting step opened for this major holds it,
            # resolved or not and whenever it was opened: its own replies
            # decide, so a quoted reply cannot clear a major a thread keeps
            # open or reopened.
            if path and any(
                is_duplicate(path, issue.get("description"), [held], line=line)
                for held in quoted or []
                if held.get("holds")
            ):
                continue
            first_line = str(issue.get("description") or "").split("\n", 1)[0]
            has_line = bool(path) and line is not None
            # A verdict-bound reply names no marker, so it reaches only a
            # major that has no fold comment or thread to name; a
            # fold-bound one reaches its finding re-raised without a line
            # too, as a thread does.
            addressing = [
                entry
                for entry in quoted or []
                if not entry.get("holds")
                and (entry["has_line"] or not has_line)
                and _strong_match(path, first_line, entry)
            ]
            if not addressing:
                continue
            # Chronological, so on a tie the later quote in one comment wins.
            newest = addressing[0]
            for entry in addressing:
                if entry["created_at"] >= newest["created_at"]:
                    newest = entry
            if newest["disposition"]:
                out[(name, index)] = _QuotedDisposition(newest["disposition"])
    return out


class _QuotedDisposition(str):
    """A disposition read from a quoted-response issue comment, not a thread.

    A ``str`` so every reader of the map keeps treating it as one; the type
    is only what the body reads to say which route answered the major.
    """


# A quoted-response disposition (AT-3428): the issue comment the
# pr-response-cycle skill's Stage 4 posts for an item that has no thread
# (worked example: ignite-corp/ai-dev-pr-review#188, comment 6015452260).
# The skill's `cutoff_marker`: a fold comment's whole first line is the
# marker's HTML comment.
_FOLD_MARKER_LINE_RE = re.compile(
    r"^<!--\s*(?P<marker>(?:round-cutoff|inline-fallback)-\S+?)\s*-->$"
)
# The skill's `finding_key` decoder, both renderings: the fold comment's
# `**<path>:<line>** -- <icon> **<severity>** (<reviewer>): <description>`
# and the verdict's `**<severity>** [`<location>`] -- <description>`, read
# after any `>` quoting, indentation and up to two bullet or icon tokens.
_QUOTE_PREFIX_RE = re.compile(r"^[ \t]*(?:>[ \t]*)+")
_QUOTE_BULLETS_RE = re.compile(r"^(?:[-*+!?][ \t]+){0,2}")
_FOLD_ITEM_RE = re.compile(
    r"^\*\*(?P<loc>.+?:[0-9]+)\*\* -- \S+ "
    r"\*\*(?P<sev>critical|major|minor|suggestion)\*\* \([^()\r\n]*\): (?P<desc>.+)$"
)
_VERDICT_ITEM_RE = re.compile(
    r"^\*\*(?P<sev>critical|major|minor|suggestion)\*\*"
    r"(?: `(?P<loc>[^`]+)`)? -- (?P<desc>.+)$"
)
_LOCATION_LINE_RE = re.compile(r"^(?P<path>.*):(?P<line>[0-9]+)$")
# The verdict's own line for a standing major, as the skill's gate selects it.
_VERDICT_MAJOR_PREFIX = f"- {SEVERITY_ICONS['major']} **major**"


def _decode_finding(line: str) -> re.Match[str] | None:
    """A finding of any severity rendered on ``line``, quoted or not."""
    text = _QUOTE_PREFIX_RE.sub("", line.replace("\r", ""))
    text = _QUOTE_BULLETS_RE.sub("", text.lstrip(" \t")).rstrip(" \t")
    return _FOLD_ITEM_RE.match(text) or _VERDICT_ITEM_RE.match(text)


def _decode_major(line: str) -> dict[str, Any] | None:
    """The major rendered on ``line``, quoted or not, in ``is_duplicate``'s shape.

    Only a major decodes: a quote of a minor disposes of no major. The
    location splits into path and line only where a number follows the
    last colon, as the skill's key does -- a path may contain colons.
    """
    match = _decode_finding(line)
    if match is None or match.group("sev") != "major":
        return None
    loc = match.group("loc") or ""
    at = _LOCATION_LINE_RE.match(loc)
    return {
        "path": at.group("path") if at else loc,
        "has_line": at is not None,
        "line": None,
        "body": normalize_body(match.group("desc")),
    }


def _strong_match(path: str, description: str, item: dict[str, Any]) -> bool:
    """``is_duplicate`` at its strong threshold alone, line distance ignored."""
    return is_duplicate(
        path,
        description,
        [{"path": item["path"], "line": None, "body": item["body"]}],
        line=None,
        threshold=DEDUP_STRONG_JACCARD,
        strong_threshold=DEDUP_STRONG_JACCARD,
    )


def _quote_replies(body: str) -> list[tuple[dict[str, Any], str]]:
    """Each quoted major in a comment, with the line that answers it.

    The skill's format quotes one item per ``>`` line and explains its
    disposition "separately on the following line"; #188's example puts a
    blank line between. So the answer is the first line after the quote
    that is neither blank nor quoted -- unless another quoted finding comes
    first: then this one has no answer of its own, and the next one's does
    not reach back to it. A quote is any line ``_QUOTE_PREFIX_RE`` opens,
    indented or not, the same rule ``_decode_major`` strips by.
    """
    lines = body.replace("\r", "").split("\n")
    out: list[tuple[dict[str, Any], str]] = []
    for index, line in enumerate(lines):
        if not _QUOTE_PREFIX_RE.match(line):
            continue
        item = _decode_major(line)
        if item is None:
            continue
        answer = ""
        for rest in lines[index + 1 :]:
            if not rest.strip():
                continue
            if _QUOTE_PREFIX_RE.match(rest):
                if _decode_finding(rest) is not None:
                    break
                continue
            answer = rest.strip()
            break
        out.append((item, answer))
    return out


def _first_line(body: str) -> str:
    return body.replace("\r", "").split("\n", 1)[0]


def _producer_comment(body: str) -> bool:
    """True for a comment this pipeline shapes: a fold comment or a verdict.

    Under the local driver both are a User's, so identity cannot exclude
    them; their first line can, as the skill's reply scan does.
    """
    first = _first_line(body)
    return bool(_FOLD_MARKER_LINE_RE.match(first)) or first == REVIEW_MARKER


def _trusted_disposer(
    comment: dict[str, Any], repo: str, permission_cache: dict[tuple[str, str], bool]
) -> bool:
    """The one author rule both routes share: a trusted association, or a verified writer."""
    if comment["association"] in _DISPOSING_ASSOCIATIONS:
        return True
    key = (repo.casefold(), comment["login"].casefold())
    if key not in permission_cache:
        permission_cache[key] = _repository_writer(repo, comment["login"])
    return permission_cache[key]


def _parse_quoted_dispositions(
    comments: list[dict[str, Any]],
    verdicts: list[dict[str, Any]],
    *,
    repo: str = "",
    permission_cache: dict[tuple[str, str], bool] | None = None,
) -> list[dict[str, Any]]:
    """Every quoted reply that addresses a major, disposing of it or not.

    The thread path's trust rules, carried to the skill's quoted-response
    contract (AT-3428). A ``>`` line in a comment addresses a major when
    all hold:

    * the comment is a person's (``author_type`` ``User``) and is not
      itself a fold comment or a verdict;
    * the quote is bound to a source the pipeline wrote and the comment
      postdates. A quote with a ``path:line`` location binds to a fold
      comment authored by ``INLINE_BOT_LOGIN`` whose marker the comment
      names -- the skill's bounded match, so ``-r1`` is not ``-r10`` --
      and whose items include it. A quote with no line -- a major no fold
      comment and no thread can carry -- binds to a verdict authored by
      ``BOT_LOGIN`` that lists it as a standing major, the skill's
      ``major_dispositions`` route, which names no marker;
    * the quote decodes as a major and matches the source item at
      ``is_duplicate``'s strong threshold.

    It disposes of the major only when the line answering the quote opens
    with a ``_DISPOSITION_PREFIXES`` prefix and the comment's author is
    OWNER, MEMBER or COLLABORATOR, or a verified repository writer. Every
    other addressing quote is kept with ``disposition`` None:
    ``_dispositioned_majors`` reads the newest per major, so an untrusted
    or prefix-less later reply withdraws the disposition, as on a thread.
    """
    if permission_cache is None:
        permission_cache = {}
    folds: list[tuple[str, str, list[dict[str, Any]]]] = []
    for comment in comments:
        marker = _FOLD_MARKER_LINE_RE.match(_first_line(comment["body"]))
        if marker is None or not trusted_post_author(comment, INLINE_BOT_LOGIN):
            continue
        items = [
            item
            for line in comment["body"].replace("\r", "").split("\n")[1:]
            if (item := _decode_major(line)) is not None and item["has_line"]
        ]
        folds.append((marker.group("marker"), comment["created_at"], items))
    lineless = [
        (verdict["created_at"], item)
        for verdict in verdicts
        if _first_line(verdict["body"]) == REVIEW_MARKER
        and trusted_post_author(verdict, BOT_LOGIN)
        for line in verdict["body"].replace("\r", "").split("\n")
        if line.startswith(_VERDICT_MAJOR_PREFIX)
        and (item := _decode_major(line)) is not None
        and not item["has_line"]
    ]
    entries: list[dict[str, Any]] = []
    for comment in comments:
        if (
            comment["author_type"] != "User"
            or not comment["login"]
            or _producer_comment(comment["body"])
        ):
            continue
        at = comment["created_at"]
        sources = [
            item
            for marker, posted_at, items in folds
            if posted_at < at
            and re.search(
                rf"(?<![0-9A-Za-z_-]){re.escape(marker)}(?![0-9A-Za-z_-])",
                comment["body"],
            )
            for item in items
        ] + [item for posted_at, item in lineless if posted_at < at]
        for quoted, answer in _quote_replies(comment["body"]):
            if not any(
                source["has_line"] == quoted["has_line"]
                and _strong_match(source["path"], source["body"], quoted)
                for source in sources
            ):
                continue
            prefix = next(
                (p for p in _DISPOSITION_PREFIXES if answer.startswith(p)), None
            )
            disposition: str | None = None
            if prefix is not None and _trusted_disposer(
                comment, repo, permission_cache
            ):
                disposition = f"{prefix.rstrip(':')} by `{comment['login']}`"
            entries.append({**quoted, "created_at": at, "disposition": disposition})
    return entries


def _gh_rows(endpoint: str, jq_filter: str, label: str) -> list[list[str]] | None:
    """Every row of a paginated REST listing; None on any failure.

    None, not a partial list: a missing page could hold the newer reply
    that withdraws a disposition, so a read that did not complete is not
    read as one that found nothing. Each refusal says which listing and
    why, so a withheld approval can be traced to it; ``label`` names the
    listing without the repository, which this public log does not print.
    """
    try:
        result = subprocess.run(
            ["gh", "api", "--paginate", endpoint, "--jq", jq_filter],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SEC,
        )
    except (subprocess.TimeoutExpired, OSError):
        print(f"Warning: {label} listing did not complete", file=sys.stderr)
        return None
    if result.returncode != 0:
        print(f"Warning: {label} listing failed", file=sys.stderr)
        return None
    rows: list[list[str]] = []
    for line in result.stdout.splitlines():
        try:
            row: object = json.loads(line)
        except ValueError:
            row = None
        values = (
            [v for v in cast("list[object]", row) if isinstance(v, str)]
            if isinstance(row, list)
            else []
        )
        if (
            not isinstance(row, list)
            or len(values) != _DISPOSITION_ROW_FIELDS
            or len(values) != len(cast("list[object]", row))
            or not values[3]
        ):
            print(
                f"Warning: {label} listing returned a malformed row;"
                " no quoted disposition is read this round",
                file=sys.stderr,
            )
            return None
        rows.append(values)
    return rows


# login, author type, association, timestamp, body -- in that order.
_DISPOSITION_ROW_FIELDS = 5
_DISPOSITION_ROW = (
    '[.user.login // "", .user.type // "", .author_association // "", {at},'
    ' .body // ""] | @json'
)


def _fetch_quoted_dispositions(repo: str, pr_number: str) -> list[dict[str, Any]]:
    """The PR's quoted replies to majors; [] on any failure, which withholds."""
    if not pr_number.isdigit() or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9_.-]+", repo
    ):
        return []
    comments = _gh_rows(
        f"repos/{repo}/issues/{pr_number}/comments",
        ".[] | " + _DISPOSITION_ROW.format(at=".created_at // null"),
        "issue comment",
    )
    # A pending review has no submitted_at and is no verdict; the local
    # driver's own token lists the operator's, so it is skipped, not refused.
    reviews = _gh_rows(
        f"repos/{repo}/pulls/{pr_number}/reviews",
        '.[] | select(.state != "PENDING") | '
        + _DISPOSITION_ROW.format(at=".submitted_at // null"),
        "review",
    )
    # The opening comment of every review thread: path is never empty on
    # one, so it takes the slot the other listings fill with a timestamp.
    openers = _gh_rows(
        f"repos/{repo}/pulls/{pr_number}/comments",
        ".[] | select(.in_reply_to_id == null)"
        ' | [.user.login // "", .user.type // "", (.line // "" | tostring),'
        ' .path // "", .body // ""] | @json',
        "thread opener",
    )
    if comments is None or reviews is None or openers is None:
        return []
    keys = ("login", "author_type", "association", "created_at", "body")
    issue_comments: list[dict[str, Any]] = [
        dict(zip(keys, row, strict=True)) for row in comments
    ]
    verdicts: list[dict[str, Any]] = issue_comments + [
        dict(zip(keys, row, strict=True)) for row in reviews
    ]
    held = _parse_holding_threads(
        [
            dict(
                zip(("login", "author_type", "line", "path", "body"), row, strict=True)
            )
            for row in openers
        ]
    )
    return _parse_quoted_dispositions(issue_comments, verdicts, repo=repo) + held


def _parse_holding_threads(openers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The threads the posting step opened for a major, resolved or not.

    Marked ``holds``: a major one of them matches is the thread route's to
    decide, so ``_dispositioned_majors`` does not read a quoted reply for it.
    The first comment is trusted as the thread route trusts it.
    """
    held: list[dict[str, Any]] = []
    for opener in openers:
        if not trusted_post_author(opener, INLINE_BOT_LOGIN):
            continue
        envelope = inline_post_envelope(opener["body"])
        posted = envelope[3] if envelope else opener["body"]
        if not _POSTED_MAJOR_RE.match(posted.partition("\n")[0]):
            continue
        held.append(
            {
                "holds": True,
                "path": opener["path"],
                "line": int(opener["line"]) if opener["line"].isdigit() else None,
                "body": normalize_body(posted),
            }
        )
    return held


def _read_dispositions(
    available: dict[str, dict[str, Any]], repo: str, pr_number: str
) -> dict[tuple[str, int], str]:
    """``_dispositioned_majors`` over the PR's threads and quoted replies.

    Read only when a major is there.
    """
    if not any(
        issue.get("severity") == "major"
        for review in available.values()
        for issue in review.get("issues", [])
    ):
        return {}
    return _dispositioned_majors(
        available,
        _fetch_disposition_threads(repo, pr_number),
        _fetch_quoted_dispositions(repo, pr_number),
    )


def _format_issue_line(issue: dict[str, Any], *, icon: str | None = None) -> str:
    """Format a single issue as a markdown list item.

    ``icon`` overrides the severity's: a dispositioned major is rendered
    with ``DISPOSITIONED_ICON`` so it is not a ``- + **major**`` line, the
    shape the merge gate counts against the headline's N (AT-2843).
    """
    sev = issue.get("severity", "suggestion")
    icon = icon or SEVERITY_ICONS.get(sev, "*")
    file_part = ""
    if issue.get("file"):
        file_part = f" `{issue['file']}"
        if issue.get("line"):
            file_part += f":{issue['line']}"
        file_part += "`"
    desc = issue.get("description", "")
    line = f"- {icon} **{sev}**{file_part} -- {desc}"
    if issue.get("suggestion"):
        line += f"\n  > ? {issue['suggestion']}"
    return line


def _failed_status_detail(review: dict[str, Any]) -> str:
    """Human-readable reason for a payload whose normalized status is "failed".

    Used both on the headline and in a reviewer's own section: a normalized
    status of "failed" means the reviewer's infrastructure broke and the
    payload never counts as a performed review (AT-1799), regardless of
    whether an ``error`` string happens to be attached.
    """
    err = review.get("error")
    if isinstance(err, str) and err:
        return _error_with_cause(err, review)
    return "reviewer reported status=failed"


def _error_with_cause(err: str, review: dict[str, Any]) -> str:
    """The truncated ``error`` string, followed by its class when one is known.

    Only on the error kinds the nets write, only the causes each net emits
    (``ERROR_CAUSES_BY_KIND``), and only on a payload whose status is
    "failed". That status is the provenance: every model-output path
    re-derives a model-emitted status to ok/early_exit before the file is
    final -- review_status.stamp_model_status in the extract scripts and
    review_gemini.py, and promote_legacy_verdict.sh for codex's direct
    write, including a write left by a run step cut before it stamped it,
    which 'Normalize review file name' promotes with model semantics -- so
    a model can copy a net's kind and cause but not its status, and
    ``_normalize_status`` drops the cause of a payload it fail-closes.
    """
    cause = review.get("error_cause")
    text = (
        ERROR_CAUSE_TEXT.get(cause)
        if isinstance(cause, str)
        and cause in ERROR_CAUSES_BY_KIND.get(err, ())
        and review.get("status") == STATUS_FAILED
        else None
    )
    head = err[:ERROR_TRUNCATE_LEN]
    return f"{head}: {text}" if text else head


def _has_payload(review: dict[str, Any] | None) -> TypeGuard[dict[str, Any]]:
    """True when a reviewer wrote a payload carrying a summary.

    A ``TypeGuard`` rather than a plain ``bool`` so callers can pass the
    narrowed value straight on: with a plain ``bool`` the type checker
    still sees ``dict | None`` inside the branch, and the ``or {}``
    fallbacks that used to satisfy it read as defensive code guarding a
    case this predicate has already excluded.
    """
    return review is not None and "summary" in review


# Roster reason for the one sub-quorum green path the aggregate can
# positively recognise, in the same family as POLICY_SKIP_ROSTER_REASON and
# coined for the same reason: a gate reading `responded < expected` on a run
# that ended green has only the reason to tell a benign round from a
# degraded one. It is spelled apart from the conclusion-derived reason it
# displaces, because a reviewer a sequential early exit gated off reads as
# the same bare "skipped" as one the REVIEW_MODE condition excluded from a
# round that did run (AT-2511). What makes it safe to coin is the payload it
# rests on: some reviewer wrote an artifact whose `early_exit` is true, so
# the round is known to have run and to have stopped on purpose.
#
# There is deliberately no counterpart for the parallel round where no
# reviewer wrote any artifact at all. That signature -- every job green,
# nothing uploaded -- has no known producer short of every net dying with
# its step: each reviewer path records its own death as a `failed` verdict
# (base-ai-review-single.yml, the note above 'Run Claude review'; AT-2539
# closed gemini's gap; AT-2603 closed codex's, which failed the job instead,
# and claude's for a file cut mid-write), and the nets are ordinary steps
# that can die with the job. What is left is that, or a job this pipeline's
# reviewer steps did not produce, and the aggregate is given nothing that
# separates either from a caller's deliberate exclusion: it reads job
# conclusions and artifacts, and both say only that nothing was written --
# it cannot tell from here. Nor is there a trivial-diff round hiding behind
# it to protect -- every "nothing to review" state is decided before the
# reviewers run and is reported elsewhere: prepare fails the round on an
# empty diff (extract_pr_diff.sh, AT-2201), a size skip exits 1, and a
# policy skip takes its own branch in main() with POLICY_SKIP_ROSTER_REASON.
# base-ai-review-single.yml says the same thing from the reviewer's side --
# "the prompt requires a verdict file even for early_exit, so a missing file
# here is always an infrastructure failure, never a benign skip". Those
# reviewers therefore keep the conclusion-derived "early-exit or no-output",
# which is honest about not knowing.
SEQUENTIAL_EARLY_EXIT_ROSTER_REASON = "skipped (sequential early exit)"
# Every reason that means "this round was fine without them". Exported so a
# reader has one place to find the partition the output descriptions and
# README promise, rather than two constants to collect by hand.
BENIGN_ROSTER_REASONS = frozenset(
    {
        POLICY_SKIP_ROSTER_REASON,
        SEQUENTIAL_EARLY_EXIT_ROSTER_REASON,
    }
)
# The one reason in the roster that is not chosen from a closed set here:
# a failed reviewer's own ``error`` text, which is LLM-authored over PR
# content this project's prompt treats as untrusted (context.md R6). A
# gate decides on whole-string equality against BENIGN_ROSTER_REASONS, so
# without a namespace of its own that text can spell a benign reason and
# a broken reviewer presents itself as a skipped one. Prefixing is
# unconditional -- a conditional escape would have to re-derive the
# collision every time the benign set grows.
FAILED_DETAIL_PREFIX = "failed: "


def _payload_failure_reason(review: dict[str, Any]) -> str:
    """Roster reason for a reviewer whose own payload reported failure.

    The single place payload-derived text enters ``missing``: everything
    else there is a module constant or a ``_missing_reason`` lookup over a
    closed set of job conclusions. Keeping it to one function is what lets
    the namespacing be a property of the roster rather than of one branch.
    """
    return f"{FAILED_DETAIL_PREFIX}{_failed_status_detail(review)}"


def _missing_reviewer_reasons(
    reviews: Mapping[str, dict[str, Any] | None],
    available: dict[str, dict[str, Any]],
    conclusions: dict[str, str] | None,
    *,
    sequential_bypass: bool = False,
) -> dict[str, str]:
    """Reason per configured reviewer that produced no usable verdict.

    Keyed on absence from ``available`` -- the same set the coverage figure
    counts -- so the prose headline and the machine-readable roster can
    never name different reviewers as missing (AT-2511). Ordered by
    ``REVIEWERS`` so both renderings list them the same way.

    The reason strings are the ones already in use: a job conclusion for a
    reviewer that wrote no payload, the payload's own detail -- namespaced
    by ``_payload_failure_reason`` -- for one whose normalized status is
    "failed". The two are conflated in places (AT-2276) and that is fixed
    there, not by a second spelling introduced here.

    The exception is the sequential early-exit round, which the caller
    identifies because it is not visible from a reviewer's conclusion
    alone: the same "skipped" means gated off by an early exit or excluded
    by REVIEW_MODE. It gets a reason of its own so ``missing`` partitions
    into benign and did-not-run -- the distinction a gate cannot make from
    the count, which is honestly 1/3 on that path.

    A parallel round where no reviewer wrote an artifact gets no such
    exception, and deliberately: see SEQUENTIAL_EARLY_EXIT_ROSTER_REASON's
    comment. Nothing the aggregate is given separates that round from a
    credential outage, so those reviewers keep the conclusion-derived
    "early-exit or no-output" -- which names the ambiguity rather than
    resolving it in the direction that merges.
    """
    reasons: dict[str, str] = {}
    for name in REVIEWERS:
        if name in available:
            continue
        review = reviews.get(name)
        if _has_payload(review):
            reasons[name] = _payload_failure_reason(review)
            continue
        conclusion = (conclusions or {}).get(name, "")
        # The benign reason is narrowed to the conclusion its path actually
        # produces, so a reviewer that failed on such a round is still
        # reported as failed. Redundant against today's flag -- and
        # deliberately so: the naming stays correct here rather than
        # depending on how the caller happens to define it.
        if sequential_bypass and conclusion == "skipped":
            # Keyed on the conclusion alone, so on a sequential early-exit
            # round every reviewer reporting "skipped" reads as gated off
            # by that exit -- including one a caller excluded for its own
            # reasons. Base's orchestrator dispatches all three in
            # sequential mode and falls the parallel-mode conclusion
            # through to its sequential twin, so there the two cannot
            # differ; a caller that reimplements the chain can make them.
            # Telling them apart needs a dispatched-reviewer set the
            # aggregate is not given, which is a new consumer-facing input
            # on the orchestrator -- so the
            # wider meaning is documented in the README reason table
            # instead of narrowed here (AT-2511).
            reasons[name] = SEQUENTIAL_EARLY_EXIT_ROSTER_REASON
        else:
            reasons[name] = _missing_reason(conclusion)
    return reasons


# Conclusions that say nothing worth putting on the headline: a reviewer the
# workflow deliberately excluded, or one whose job reported nothing at all.
_QUIET_CONCLUSIONS = frozenset({"", "skipped"})


_FOLD_COMMENTS_QUERY = """
query($owner: String!, $name: String!, $pr: Int!,
      $first: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $pr) {
      comments(first: $first, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { author { login __typename } body }
      }
    }
  }
}
"""
_FOLD_PAGE_SIZE = 50
# The first line of every inline comment the posting step writes:
# `{icon} **{severity}** ({reviewer}): {description}`. Anchored at the start
# of the body, where the LLM-authored description cannot reach, so a
# description that mentions another reviewer by name cannot pass as that
# reviewer's post.
_INLINE_POST_RE = re.compile(
    rf"^\S+ \*\*(?:{'|'.join(SEVERITY_ICONS)}|unknown)\*\* "
    rf"\((?P<reviewer>{'|'.join(REVIEWERS)})\):"
)


def _fetch_fold_comments(repo: str, pr_number: str) -> list[dict[str, Any]]:
    """Every issue comment with its login, author type and body; [] on failure."""
    parts = repo.split("/", 1)
    if len(parts) != 2:
        return []
    owner, name = parts
    return [
        {
            "login": object_field(node, "author").get("login") or "",
            "author_type": object_field(node, "author").get("__typename") or "",
            "body": node.get("body") or "",
        }
        for node in fetch_paginated_nodes(
            _FOLD_COMMENTS_QUERY,
            "comments",
            owner,
            name,
            pr_number,
            page_size=_FOLD_PAGE_SIZE,
        )
    ]


def _fetch_inline_posts(repo: str, pr_number: str) -> list[dict[str, Any]]:
    """Every inline comment with its login, type, original posting head and body.

    Read over REST for immutable ``original_commit_id``. GitHub can remap
    ``commit_id`` to a later head without another post; that mutable value
    must never establish evidence that this run posted. An absent original
    supplies no evidence. [] on any failure.
    """
    try:
        result = subprocess.run(
            [
                "gh",
                "api",
                "--paginate",
                f"repos/{repo}/pulls/{pr_number}/comments",
                "--jq",
                ".[] | [.user.login, .user.type, .original_commit_id, .body] | @json",
            ],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        print("Warning: inline comment listing timed out", file=sys.stderr)
        return []
    if result.returncode != 0:
        print(
            f"Warning: inline comment listing failed: {result.stderr.strip()}",
            file=sys.stderr,
        )
        return []
    posts: list[dict[str, Any]] = []
    for line in result.stdout.splitlines():
        try:
            login, author_type, original, body = json.loads(line)
        except (ValueError, TypeError):
            continue
        posts.append(
            {
                "login": login or "",
                "author_type": author_type or "",
                # GitHub remaps commit_id when a later push moves a diff;
                # only original_commit_id identifies the actual posting head.
                "posted_commit": original or "",
                "body": body or "",
            }
        )
    return posts


def _fold_comment_count(
    comments: list[dict[str, Any]], reviewer: str, round_number: int, head_sha: str
) -> int | None:
    """The count the reviewer's fold comments for this round carry, or None.

    ``comments`` are already INLINE_BOT_LOGIN's. Read as envelopes
    (``fold_envelope``): the marker is the whole first line, the count the
    whole second, and nothing else in the body is searched -- a marker or
    count quoted in a description reaches bot-authored comments verbatim,
    and a body-wide match let a previous verdict comment, or another
    reviewer's fold comment, stand in for this reviewer's (round 10). A
    comment that names a head other than this run's is a superseded run's
    and is skipped; one with the marker but no readable count line is
    skipped too, never read as zero.
    """
    counts: list[int] = []
    markers = fold_markers_for(reviewer, round_number)
    for comment in comments:
        envelope = fold_envelope(comment["body"])
        if envelope is None:
            continue
        marker, count, head = envelope
        if marker not in markers:
            continue
        if head and head_sha and head != head_sha:
            continue
        counts.append(count)
    # A timed-out dedup lookup can post the same reviewer/round fold twice.
    return max(counts) if counts else None


def _reviewers_posted_inline(
    repo: str, pr_number: str, head_sha: str, bot: str, round_number: int
) -> set[str]:
    """Reviewers whose complete batch posted on this invocation and head.

    Require an anchored posting envelope for this reviewer, round and run
    identity as well as the immutable original head and posting author.
    Missing invocation identity supplies no evidence.
    """
    posted: set[str] = set()
    run_identity = inline_run_identity()
    if not head_sha or not run_identity:
        return posted
    for post in _fetch_inline_posts(repo, pr_number):
        if not trusted_post_author(post, bot):
            continue
        if head_sha != post["posted_commit"]:
            continue
        envelope = inline_post_envelope(post["body"])
        if (
            envelope is None
            or envelope[1] != round_number
            or envelope[2] != run_identity
        ):
            continue
        match = _INLINE_POST_RE.match(envelope[3])
        if match and match.group("reviewer") == envelope[0]:
            posted.add(match.group("reviewer"))
    return posted


def _folded_findings(
    available: dict[str, dict[str, Any]],
    repo: str,
    pr_number: str,
    head_sha: str,
) -> dict[str, int | None]:
    """Per responded reviewer, how many findings its posting step folded.

    Read from the PR, never from the verdict file (AT-2553): a fold comment
    -- the round-cutoff summary or the inline fallback -- is written by the
    posting step under ``INLINE_BOT_LOGIN``, opens with a marker bound to the
    reviewer and the round, and carries ``fold_count_line``. The verdict
    file is the reviewer's own JSON, written over PR content, so a count
    recorded there can be planted there; ``INLINE_BOT_LOGIN`` is the identity
    the PR cannot post under -- the workflow's token on Actions, the
    operator's login on the local driver, which sets it -- distinct from
    the configurable aggregate-verdict ``BOT_LOGIN``. It is the
    trust boundary here. The round is this run's own ``fetch_round_count``,
    the same function the posting step used, so an earlier round's comment
    does not match; a comment that names a head is refused when it is not
    this one, so a superseded run's comment does not either.

    A zero is derived only where the PR cannot have authored it: the
    payload lists no findings, so there was nothing to fold; or this
    reviewer's complete inline batch carries this invocation's anchored
    reviewer/round/run envelope, and was originally posted on this head
    under ``INLINE_BOT_LOGIN``. Otherwise ``None`` -- unknown. A reviewer
    that reported findings and left neither a fold comment nor inline
    comments on this head is one whose posting step died before posting,
    or posted nothing because every finding was deduplicated against an
    earlier round's thread or dropped as unlocatable; partially accepted
    batches carry no zero-evidence envelope either. The aggregate cannot
    tell these apart and does not guess -- the all-deduplicated round reads
    as unknown by decision (2026-10-16), not as a zero nothing on this head
    proves. The documented gate blocks on unknown and lets a label through
    it (README, "Output contract reference").

    Keyed on ``available``, the dict the roster's ``responded`` is derived
    from, so a reviewer the roster lists as missing contributes nothing.
    """
    folded: dict[str, int | None] = {}
    with_findings = [
        n for n in REVIEWERS if n in available and available[n].get("issues")
    ]
    for name in REVIEWERS:
        if name in available and name not in with_findings:
            folded[name] = 0
    if not with_findings:
        return folded
    bot = INLINE_BOT_LOGIN
    round_number = fetch_round_count(repo, pr_number) + 1
    comments = [
        c for c in _fetch_fold_comments(repo, pr_number) if trusted_post_author(c, bot)
    ]
    # Fetched only when a fold comment does not settle every reviewer: the
    # common round posts inline, and this is one more paginated read.
    inline: set[str] | None = None
    for name in with_findings:
        from_comment = _fold_comment_count(comments, name, round_number, head_sha)
        if from_comment is not None:
            folded[name] = from_comment
            continue
        # No fold comment for this reviewer and round. That has two
        # producers, and the rule separating them is where the evidence
        # comes from: the batch went to threads, so the step is DONE and
        # the count is a zero the PR could not have authored -- provable
        # only by this reviewer's inline comments on this head under
        # INLINE_BOT_LOGIN; or the step DIED (or posted nothing: every finding
        # deduplicated against an earlier round, or dropped as
        # unlocatable), which leaves nothing on the PR at all. A zero needs
        # the evidence; its absence is unknown, never a zero.
        if inline is None:
            inline = _reviewers_posted_inline(
                repo, pr_number, head_sha, bot, round_number
            )
        folded[name] = 0 if name in inline else None
    return folded


def _folded_findings_total(folded: dict[str, int | None]) -> int | None:
    """The sum a gate reads, or ``None`` when any part of it is unknown."""
    if any(count is None for count in folded.values()):
        return None
    return sum(count for count in folded.values() if count is not None)


def _folded_segment(
    folded: dict[str, int | None], available: dict[str, dict[str, Any]]
) -> str:
    """Headline rendering of ``_folded_findings``; empty when there is nothing to say.

    An unknown says what the aggregate looked at and did not find: the
    reviewer reported N findings and this head carries neither a fold
    comment nor inline comments of its own. A derived zero needs no
    segment -- a plain headline is the statement, and the roster shows the
    0 -- so the two producers of "no fold comment" never read alike.

    Names no route: either comment -- the round-cutoff summary or the inline
    fallback -- is on the PR under the reviewer's name, and a reader sent to
    look for a "Round Cutoff Summary" on a round the fallback folded would
    be looking for a comment that does not exist.

    Names the reviewers that folded, and never a number of comments. The
    fold is per reviewer, one comment each, so a sum over three reviewers
    described as "one comment" sends a reader to find a third of it and
    stop.
    """
    parts: list[str] = []
    by_reviewer = {name: n for name, n in folded.items() if n}
    known = sum(by_reviewer.values())
    if known:
        who = ", ".join(f"{name} {n}" for name, n in by_reviewer.items())
        parts.append(f"{known} finding(s) folded into comments ({who})")
    unknown = [
        f"{name}: {len(available.get(name, {}).get('issues') or [])} finding(s)"
        " reported, none on this head as threads or a fold comment"
        for name, count in folded.items()
        if count is None
    ]
    if unknown:
        parts.append(f"fold count unknown ({'; '.join(unknown)})")
    return "".join(f" | {part}" for part in parts)


def write_reviewer_roster(
    available: dict[str, dict[str, Any]],
    missing_reasons: dict[str, str],
    folded: dict[str, int | None] | None = None,
) -> None:
    """Publish who reviewed, and who did not, to ``$GITHUB_OUTPUT`` (AT-2511).

    Everything here is already known -- it reaches the reader as a prose
    sentence on the summary comment -- but a merge gate cannot read prose.
    All a gate sees is the job's conclusion, and that is `success` whether
    three reviewers produced a verdict or one did: on PR #174 the job ended
    green in 10m26s with claude cut at the step timeout, and the only trace
    was a parenthesis in the comment body.

    This changes no conclusion and no exit status. Whether a 2/3 round
    should go red is a fleet policy question -- every consumer of the
    orchestrator -- and the point of emitting the roster is to let
    that decision be made somewhere it can be made, not to pre-empt it here.

    ``responded`` is derived from ``available``, the same dict the coverage
    figure counts, rather than recomputed: a roster that could disagree
    with the headline would reproduce the defect it exists to report.

    ``folded`` and ``folded_findings_count`` are the same fact for the fold
    (AT-2553): a finding put in one comment rather than an inline thread --
    by the round cutoff, or by the inline fallback -- is not a thread, so a
    gate counting unresolved threads reads a round with folded findings as a
    round with none.

    A zero says those two routes folded nothing. It does NOT say every
    finding reached a thread: a finding with no file or line, or one outside
    the diff, is dropped by the posting step and lives only in the verdict
    comment's body, and no count here covers it. That is pre-existing
    behaviour, unchanged by AT-2553 -- counting those too would make a
    common round block on the documented gate, which is a fleet decision
    rather than this ticket's. The count is empty, not 0, when any
    responded reviewer's count is unknown (``_folded_findings``) -- the
    same reading the README's emptiness guard already gives an absent
    roster. ``folded`` is computed once by the caller and shared with the
    headline, so the two cannot disagree.
    """
    output_path = os.environ.get("GITHUB_OUTPUT", "")
    if not output_path:
        return
    responded = [name for name in REVIEWERS if name in available]
    folded = folded if folded is not None else {}
    folded_total = _folded_findings_total(folded)
    roster = {
        "expected": list(REVIEWERS),
        "responded": responded,
        "missing": missing_reasons,
        "folded": folded,
    }
    # One line, no heredoc delimiter: reviewer-supplied reason text can carry
    # newlines, and json.dumps escapes them, so the value cannot break out of
    # the line-oriented $GITHUB_OUTPUT format or forge a second key.
    payload = json.dumps(roster, separators=(",", ":"))
    # Degrades to a ::warning the way _emit_partial_observability does. An
    # unwritable or full $GITHUB_OUTPUT must not abort main before
    # post_verdict runs: the PR would get a red required check and no
    # comment saying why, and an annotation would have taken down the
    # verdict it exists only to annotate -- which is also what the
    # docstring above promises.
    try:
        with open(output_path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"reviewer_roster={payload}\n")
            fh.write(f"reviewers_expected_count={len(REVIEWERS)}\n")
            fh.write(f"reviewers_responded_count={len(responded)}\n")
            fh.write(
                "folded_findings_count="
                f"{'' if folded_total is None else folded_total}\n"
            )
    except OSError as e:
        print(f"::warning::Failed to write GITHUB_OUTPUT: {e}", file=sys.stderr)


# 58 statements on the day PLR0915 was switched on; splitting it belongs
# with a change to this module, not with the one that turned the check on
# (AT-2420).
def format_summary(  # noqa: PLR0915
    reviews: Mapping[str, dict[str, Any] | None],
    verdict: str,
    reason: str,
    available: dict[str, dict[str, Any]],
    conclusions: dict[str, str] | None = None,
    *,
    comment_only: bool = False,
    approve_quorum: bool = True,
    unreviewed_majors: int,
    sequential_bypass: bool = False,
    folded: dict[str, int | None] | None = None,
    dispositioned: Mapping[tuple[str, int], str] | None = None,
    quota_unavailable: list[str] | None = None,
) -> str:
    """Build the headline as three independent axes (AT-2240).

    The three questions a reader needs answered can each vary independently,
    so a single fused label collapses distinct situations onto the same
    text: what the rules decided (verdict), whether that was actually
    posted as a formal review or only as a comment (posting), and how many
    of the configured reviewers produced a verdict (coverage). Callers pass
    the same ``approve_quorum`` used for ``post_verdict`` so the headline
    can never describe a different outcome than the one actually posted.

    ``unreviewed_majors`` is a parameter for that same reason, not a count
    taken off ``available`` here (AT-2823): recomputing it would agree with
    ``post_verdict`` only while both happened to be handed the same
    mapping, and a caller passing a different one would reintroduce exactly
    the headline/posted-event disagreement this withhold exists to close.

    It is required rather than defaulted, on both readers. The gate is
    ``unreviewed_majors > 0``, so 0 is the permissive value: a default
    would make a caller that forgot the keyword indistinguishable from a
    clean round, and the silent outcome of that confusion is a formal
    APPROVED review posted over majors nobody counted -- the thing
    AT-2823 exists to prevent. ``approve_quorum`` has the same shape and
    keeps its default: that one predates this change, and widening it is
    not this PR's to do.

    ``sequential_bypass`` is passed for the same reason and forwarded to
    ``_missing_reviewer_reasons``: sharing the helper only makes the prose
    and the roster one rendering of one computation if both are told which
    round this is. Without it a sequential early-exit round says
    "skipped" on the comment about the same reviewers the roster is at
    that moment reporting as gated off by that exit (AT-2511).

    ``dispositioned`` is the map ``unreviewed_majors`` was counted without
    (AT-2843): those majors leave their reviewer's list and are listed in a
    section of their own, so the body's ``- + **major**`` lines are the
    headline's N -- the equality the pr-response-cycle merge gate (c)
    checks. Omitted, every major is listed as unreviewed.

    ``quota_unavailable`` is ``_quota_unavailable``'s list, the same one
    review_result carries (AT-3714). It is rendered as a segment of the bold
    Result -- ``| quota-exempt: copilot`` -- which is what the merge gate's
    ``headline_roster`` reads to stop counting those reviewers as missing.
    The names come only from that trusted list, never from a payload: the
    ``(copilot: ...)`` reason further along is payload text, outside the
    bold Result, and a gate must not read it as an exemption.
    """
    total = len(REVIEWERS)
    skip = dispositioned or {}
    disposed_lines: list[str] = []
    n_available = len(available)
    coverage = f"{n_available}/{total} reviewers"

    approve_has_majors = verdict == "approve" and unreviewed_majors > 0
    approve_quorum_short = verdict == "approve" and not approve_quorum
    # The two states that withhold the formal approval, read off the same
    # flags post_verdict is handed (AT-2823, AT-2511).
    approve_withheld = approve_has_majors or approve_quorum_short

    if verdict == "approve":
        label = "Approved"
        if approve_has_majors:
            label += f" with {unreviewed_majors} unreviewed major issue(s)"
        icon = "[!]" if approve_withheld else "[OK]"
    elif verdict == "request_changes":
        label = "Changes Requested"
        icon = "[!]" if comment_only else "[X]"
    else:
        label = "Comment Only"
        icon = "[!]"

    # The coverage segment names the quorum shortfall whenever one exists,
    # independent of comment_only -- otherwise a PR that is both
    # comment_only and quorum-short would report the auto-approve killswitch
    # but never mention that a reviewer didn't respond (AT-2240 follow-up).
    coverage_segment = (
        f"approval response quorum not met ({coverage})"
        if approve_quorum_short
        else coverage
    )

    # The posting axis: only rendered when it diverges from the plain
    # coverage figure, so a clean, fully-posted verdict states just the
    # verdict and the coverage.
    if comment_only and verdict in ("approve", "request_changes"):
        label += f" | posted as comment (auto-approve off) | {coverage_segment}"
    elif approve_quorum_short:
        # The colon introduces a reason, and here the coverage segment is
        # one: "comment only: approval response quorum not met (2/3
        # reviewers)" (AT-2511).
        label += f" | comment only: {coverage_segment}"
    elif approve_withheld:
        # Majors with an approval quorum. The coverage figure is not the reason
        # -- the majors are, and the label already names them -- so this
        # keeps the plain axis separator. Under a colon it rendered
        # "comment only: 3/3 reviewers", which reads as though a complete
        # roster were the cause of its own downgrade.
        label += f" | comment only | {coverage_segment}"
    else:
        label += f" | {coverage_segment}"

    exempt = [name for name in REVIEWERS if name in (quota_unavailable or [])]
    if exempt:
        label += f" | {QUOTA_EXEMPT_SEGMENT}{', '.join(exempt)}"

    # The fold axis (AT-2553): findings a reviewer put in one comment -- a
    # round-cutoff summary, or the inline fallback -- are not threads, so a
    # reader counting unresolved threads sees none of them. The verdict word
    # stays; the headline stops being plain. One source with the roster --
    # the map the caller computed once, rendered.
    label += _folded_segment(folded or {}, available)

    # Append per-reviewer reason annotations for any missing verdicts, and for
    # reviewers that did produce a payload but reported status "failed" -- an
    # infrastructure failure has to be named on the headline too, not only in
    # that reviewer's section further down (AT-1837).
    #
    # Shared with the machine-readable roster (AT-2511): the headline shows a
    # subset of the same reasons -- a reviewer that wrote no payload and was
    # either skipped on purpose or reported no conclusion at all is not news
    # here, but it is still absent, so the roster names it.
    #
    # One source, two renderings: FAILED_DETAIL_PREFIX namespaces the roster
    # value a gate compares as a whole string, and nothing compares this
    # prose, so it comes off at the rendering edge rather than being
    # re-derived here. Left on, the detail's own wording doubles it --
    # "claude: failed: reviewer reported status=failed".
    missing_reasons = _missing_reviewer_reasons(
        reviews,
        available,
        conclusions,
        sequential_bypass=sequential_bypass,
    )
    missing_notes = [
        f"{name}: {reason.removeprefix(FAILED_DETAIL_PREFIX)}"
        for name, reason in missing_reasons.items()
        if _has_payload(reviews.get(name))
        or (conclusions or {}).get(name, "") not in _QUIET_CONCLUSIONS
    ]
    reason_suffix = f" ({', '.join(missing_notes)})" if missing_notes else ""

    lines = [
        REVIEW_MARKER,
        "## [bot] Multi-LLM Review Summary",
        "",
        f"**Result: {icon} {label}** -- {reason}{reason_suffix}",
    ]
    # A PR approaching its size limit is warned under the headline, which
    # stays as it is: the next round over the limit reviews nothing (AT-2415).
    for warning in _size_warnings():
        lines.append(f"\n> {warning}")
    exclusion = _size_exclusion_note()
    if exclusion:
        lines.append(f"\n> {exclusion}")
    # A partial diff is announced on the verdict, paths only (AT-2206).
    excluded_count = _excluded_count()
    if excluded_count > 0:
        listed = ", ".join(f"`{display_path(path)}`" for path in _excluded_paths())
        lines.append(
            f"\n> [i] {excluded_count} file(s) excluded by policy"
            f" ({LENS_IGNORE_PATH}): {listed or 'paths not reported'}"
        )
    # So is every binary entry: the reviewers read one "Binary files ...
    # differ" line for it, not its content (AT-3593).
    binaries = _binary_paths()
    if binaries:
        listed = ", ".join(f"`{display_path(path)}`" for path in binaries)
        lines.append(
            f"\n> [i] {len(binaries)} binary file(s) not reviewed (content not in"
            f" the diff): {listed}"
        )
    review_mode = os.environ.get("REVIEW_MODE", _REVIEW_MODE_PARALLEL)
    if (
        review_mode == _REVIEW_MODE_SEQUENTIAL
        and len(available) < _minimum_reviewers_for_verdict()
        and _has_early_exit(available)
    ):
        lines.append(
            f"\n> [!] Early exit: verdict derived from"
            f" {len(available)}/{len(REVIEWERS)} reviewer(s)."
        )
    lines += [
        "",
        "---",
    ]

    for name in REVIEWERS:
        review = reviews.get(name)
        if review is None or "summary" not in review:
            err_msg = (review or {}).get("error", "")
            conclusion = (conclusions or {}).get(name, "")
            # The same reason the headline and the roster carry, not a
            # third derivation of it: on a benign round the conclusion-
            # derived spelling would contradict both, two paragraphs apart
            # in one comment.
            na_label = (
                f"[ ] N/A -- {missing_reasons[name]}" if conclusion else "[ ] N/A"
            )
            lines += ["", f"### {name.title()} -- {na_label}"]
            if err_msg:
                lines.append(f"_{err_msg}_")
            lines.append("")
            continue

        issues = review.get("issues", [])
        summary = review.get("summary", "")
        status = _normalize_status(name, review)
        # A normalized status of "failed" means the reviewer never produced a
        # performed review (AT-1799) -- this takes priority over the generic
        # `error` check below, even when both are present, because "N issue(s)"
        # implies looking and a failed reviewer never looked (AT-2123).
        if status == STATUS_FAILED:
            header = (
                f"### {name.title()} -- [ ] not run ({_failed_status_detail(review)})"
            )
        else:
            header = f"### {name.title()} -- {len(issues)} issue(s)"
            if review.get("error"):
                header += f" [!] (partial: {review['error'][:ERROR_TRUNCATE_LEN]})"
        listed, disposed = _split_reviewer_issues(name, issues, skip)
        if disposed:
            header += f" ({len(disposed)} dispositioned earlier, listed below)"
        # The blank line keeps the summary out of the models line's paragraph.
        lines += ["", header, _models_line(review), "", summary, *listed]
        disposed_lines += disposed

    return "\n".join(lines + _dispositioned_section(disposed_lines))


def _models_line(review: dict[str, Any]) -> str:
    """The models this reviewer actually ran on (AT-3591).

    The payload comes back as a downloaded artifact, so the value is
    re-checked here: only model-ID-shaped strings are rendered, and anything
    else, an absent field included, reads ``unknown``.
    """
    models = sanitize_models(review.get(ACTUAL_MODELS_FIELD))
    return "Model: " + ", ".join(f"`{model}`" for model in models)


def _split_reviewer_issues(
    name: str, issues: list[dict[str, Any]], skip: Mapping[tuple[str, int], str]
) -> tuple[list[str], list[str]]:
    """One reviewer's issue lines: (listed in its section, dispositioned).

    A dispositioned major's note goes between the item and its suggestion:
    after the ``> ?`` line it would read as a lazy continuation of that
    quote.
    """
    listed: list[str] = []
    disposed: list[str] = []
    for index, issue in enumerate(issues):
        disposition = skip.get((name, index))
        if not disposition:
            listed.append(_format_issue_line(issue))
            continue
        line = _format_issue_line(
            {**issue, "suggestion": None}, icon=DISPOSITIONED_ICON
        )
        if isinstance(disposition, _QuotedDisposition):
            line += f"\n  {name}: answered {disposition} in a quoted reply"
        else:
            line += f"\n  {name}: thread answered {disposition}, and resolved"
        if issue.get("suggestion"):
            line += f"\n  > ? {issue['suggestion']}"
        disposed.append(line)
    return listed, disposed


def _dispositioned_section(disposed_lines: list[str]) -> list[str]:
    """The closing section for majors an earlier round's thread disposes of."""
    if not disposed_lines:
        return []
    return [
        "",
        "### Dispositioned in an earlier round --"
        f" {len(disposed_lines)} major issue(s), not counted above",
        "Raised again this round; each matches a resolved thread the review"
        " opened as a major, or a fold comment's or verdict's item quoted in"
        " a later comment, whose newest human reply, from the repository's"
        " owner, an org member or a collaborator, carries a standing Resolve"
        " Policy disposition.",
        *disposed_lines,
    ]


def _post_comment(pr_number: str, repo: str, body: str) -> bool:
    cmd = ["gh", "pr", "comment", pr_number, "--body-file", "-"]
    if repo:
        cmd += ["--repo", repo]
    try:
        result = subprocess.run(
            cmd, input=body, capture_output=True, text=True, timeout=GH_TIMEOUT_SEC
        )
    except subprocess.TimeoutExpired:
        print("Post comment timed out", file=sys.stderr)
        return False
    if result.returncode != 0:
        print(f"Post comment failed: {result.stderr}", file=sys.stderr)
        return False
    return True


def _annotation_value(text: str) -> str:
    """Escape a value so a workflow command keeps it on its one line."""
    stripped = text.strip()
    return stripped.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


_REASON_REVIEW_FAILED = "review API failed"
_REASON_REVIEW_TIMED_OUT = "review API timed out"


def _intended_verdict_note(verdict: str, reason: str) -> str:
    """The note a review fallback appends, so it reads apart from a comment."""
    return f"\n\n> [!] Intended verdict: **{verdict}** ({reason}, posted as comment)"


_MINIMIZE_QUERY = """
mutation($id: ID!) {
  minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) {
    minimizedComment { isMinimized }
  }
}
"""

_DISMISS_QUERY = f"""
mutation($id: ID!) {{
  dismissPullRequestReview(input: {{
    pullRequestReviewId: $id,
    message: "{_DISMISS_MESSAGE}"
  }}) {{ pullRequestReview {{ state }} }}
}}
"""


def _run_gql_mutation(query: str, node_id: str, label: str) -> None:
    """Run a GraphQL mutation with a single ID parameter."""
    try:
        subprocess.run(
            ["gh", "api", "graphql", "-f", f"query={query}", "-F", f"id={node_id}"],
            capture_output=True,
            text=True,
            check=True,
            timeout=GH_TIMEOUT_SEC,
        )
    except subprocess.CalledProcessError as e:
        print(f"::warning::GQL {label} failed: {e.stderr.strip()}", file=sys.stderr)
    except subprocess.TimeoutExpired:
        print(f"::warning::GQL {label} timed out", file=sys.stderr)


_STALE_COMMENTS_QUERY = """
query($owner: String!, $name: String!, $pr: Int!,
      $first: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $pr) {
      comments(first: $first, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { id isMinimized body }
      }
    }
  }
}
"""

_STALE_REVIEWS_QUERY = """
query($owner: String!, $name: String!, $pr: Int!,
      $first: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $pr) {
      reviews(first: $first, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { id state body commit { oid } }
      }
    }
  }
}
"""

_STALE_PAGE_SIZE = 50

# dismissPullRequestReview "dismisses an approved or rejected pull request
# review" (GitHub GraphQL reference) and errors on every other state, which
# _run_gql_mutation would surface as a warning every round for as long as the
# review exists. These two are also the only states a ruleset counts, so a
# marker review in any other state has nothing to dismiss.
_DISMISSABLE_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED"})


def _is_prior_round(body: str | None) -> bool:
    """Was this body posted by a round of this pipeline?

    Every verdict this pipeline posts opens with REVIEW_MARKER on line 1 --
    the verdict itself (format_summary), the prepare-failure, size-skip and
    policy-skip comments, and the local driver's two skip comments -- so the
    marker's position is as reliable as its presence and discriminates what
    containment cannot: GitHub's "Quote reply" copies the raw markdown of
    the quoted body, HTML comments included, so a human who quote-replies a
    verdict and approves in the same review would have that approval
    dismissed under a containment test. The rule is that the marker sits at
    column 0 once blank lines are skipped: blank lines render nothing, so
    they are tolerated; any leading space is refused, because no producer
    in this pipeline writes one -- each puts REVIEW_MARKER as element 0 of
    a join -- so a body that opens with " <!-- multi-llm-review -->" is not
    a verdict of ours, and four spaces would besides make it an indented
    code block, someone documenting the marker. A quoted line starts with
    "> ".
    """
    return (body or "").lstrip("\r\n").startswith(REVIEW_MARKER)


def _fold_prior_round_items(pr_number: str, repo: str, *, head_sha: str) -> list[str]:
    """Minimize prior-round verdict comments and dismiss prior-round reviews.

    Runs right before the new verdict is posted, so a review of a superseded
    head -- an approval included -- never outlives the round that replaces
    it. The ruleset otherwise keeps counting a head-A approval on head B
    wherever dismiss_stale_reviews_on_push is off (AT-2599).

    An APPROVED review of head_sha itself is the one item left standing,
    and its ids are returned for _dismiss_replaced_approvals to fold once
    this round has posted a review of its own. The caller does not yet
    know whether it will: the approve-quorum withhold, the comment_only
    downgrade and the fallback after a failed `gh pr review` all post a
    comment and no review, and an approval's permitting force lives only
    in the review, so dismissing it ahead of those turns a PR that was
    green on this head into one blocked by a transient failure of the
    re-run.

    The AT-2823 withhold also posts a comment and no review, and is NOT
    carved out: an undispositioned major is a finding about this head
    rather than a flake of the re-run, so post_verdict dismisses the
    standing approval itself once its comment is up (see
    _Withhold.transient). Left standing it would keep the PR green on
    precisely the same-head re-run the withhold note asks for, with the
    comment saying the approval was withheld. A request_changes verdict
    downgraded by comment_only is folded the same way, for the same reason
    (AT-2889). The carve-out is for rounds that found nothing wrong and
    could not say so -- the prepare-failure and size-skip exits among them,
    whose request_changes means no review ran (retires_approval=False).

    A CHANGES_REQUESTED of this head goes up front all the same:
    the required check's exit code carries its block for as long as the
    verdict stands, so losing the review loses nothing the gate needs.

    When head_sha is empty, prepare never resolved one (AT-2087, AT-1975).
    Both of those paths post a verdict and, with the killswitch off, no
    review -- so folding a same-head approval up front there is exactly
    the outcome above. The head GitHub reports now stands in: _head_is_stale
    let this run post because nothing could show it superseded, so the
    live head is the head this round is about. Only when that lookup fails
    too is there nothing to compare, and then every approval goes up front:
    the invariant (a superseded approval never outlives the round) needs no
    evidence, the carve-out needs positive evidence of the head, and the
    two failure modes are not symmetric -- an approval of this head folded
    here is visible, since this round's verdict names why it ran, and the
    next round that posts a review replaces it, while a superseded approval
    left standing is silent and stays until a review happens to land. Each
    branch says so in the run log (AT-1975: block visibly). A review that
    names no commit cannot be vouched for either and is folded the same way.

    An item is prior-round when its body opens with REVIEW_MARKER (see
    _is_prior_round); who wrote it is not read. The marker is this
    pipeline's own HTML comment, and the
    verdicts that carry it are posted under whichever identity a path has
    -- github-actions[bot], the reviewer App for a review, the operator's
    own login on the local driver (review_pr_local.py) -- so any author
    filter folds one path's history and leaves another's standing. Folding
    is housekeeping, not trust: a consumer's merge gate decides whether to
    believe a verdict and needs identity for that; this pass decides what
    to tidy and does not. The worst case, some other account quoting the
    marker in a review of its own, costs that review a dismissal.
    """
    if not repo:
        return []
    parts = repo.split("/", 1)
    if len(parts) != 2:
        print(f"Invalid GITHUB_REPOSITORY format: {repo}", file=sys.stderr)
        return []
    owner, name = parts

    for node in fetch_paginated_nodes(
        _STALE_COMMENTS_QUERY,
        "comments",
        owner,
        name,
        pr_number,
        page_size=_STALE_PAGE_SIZE,
    ):
        if not node.get("isMinimized") and _is_prior_round(node.get("body")):
            _run_gql_mutation(_MINIMIZE_QUERY, node["id"], "minimize")

    head = head_sha.strip()
    if not head:
        head = _current_pr_head(pr_number, repo) or ""
        if head:
            print(
                "::notice::HEAD_SHA unset; prior-round approvals compared"
                f" against {head}, the PR head GitHub reports now",
                file=sys.stderr,
            )
        else:
            print(
                "::notice::HEAD_SHA unset and the PR head lookup failed -- no"
                " head to compare, so every prior-round approval is dismissed"
                " up front",
                file=sys.stderr,
            )
    standing: list[str] = []
    for node in fetch_paginated_nodes(
        _STALE_REVIEWS_QUERY,
        "reviews",
        owner,
        name,
        pr_number,
        page_size=_STALE_PAGE_SIZE,
    ):
        if node.get("state") not in _DISMISSABLE_STATES or not _is_prior_round(
            node.get("body")
        ):
            continue
        reviewed = object_field(node, "commit").get("oid")
        if node["state"] == "APPROVED" and head and reviewed == head:
            standing.append(node["id"])
            continue
        _run_gql_mutation(_DISMISS_QUERY, node["id"], "dismiss")
        _run_gql_mutation(_MINIMIZE_QUERY, node["id"], "minimize")
    return standing


def _dismiss_replaced_approvals(review_ids: list[str]) -> None:
    """Fold the same-head approvals _fold_prior_round_items left standing.

    Called once this round's own verdict is on the PR -- either a review
    that `gh pr review` returned 0 for, unless the caller passed
    retires_approval=False, or the comment that deliberately
    replaces one -- on AT-2823's majors withhold, or on a request_changes
    verdict the comment_only downgrade posted (AT-2889). They differ in
    kind: the review path replaces the approval, so something still
    vouches for the head; the comment paths remove it and put nothing
    back, which is the point, because something was found on this head
    and the PR must not stay green on a prior round's say-so.
    What both guarantee is that the page already explains itself before
    the old approval goes.

    The other comment-and-no-review paths -- the approve-quorum withhold,
    the comment_only downgrade of an approve verdict that nothing
    withheld, the fallback after a failed review -- do NOT call this, and
    neither do the prepare-failure and size-skip exits, which pass
    retires_approval=False because no review ran (AT-2889): see
    _fold_prior_round_items for why a transient round must leave a
    same-head approval alone.

    The ids come from the fold's own read of the page, not a fresh one: a
    re-read now would find this round's review, which opens with the
    marker and is of this head too.
    """
    for review_id in review_ids:
        _run_gql_mutation(_DISMISS_QUERY, review_id, "dismiss")
        _run_gql_mutation(_MINIMIZE_QUERY, review_id, "minimize")


class _Withhold(NamedTuple):
    """Why an approve verdict is not posted, and whether that is a flake.

    ``transient`` is what _fold_prior_round_items needs to know. Its
    carve-out leaves an APPROVED review of this same head standing
    because re-blocking a PR that was green on this head would be a
    regression caused by a transient failure of the re-run -- a reviewer
    that did not answer, the killswitch, an API error. An undispositioned
    major is not one of those: it is a finding about this very head, so
    the approval it contradicts has to go, or the withhold does nothing
    at all on the same-head re-run its own note asks the reader to run.

    The two fields answer different questions and must not be coupled:
    the reason is "what do I tell the reader", the flag is "is this head
    vouched for". They come apart when both withholds apply at once. A
    short roster is reported first, because the missing reviewer may yet
    raise more and that is the more useful thing to say -- but a major
    was still found on this head, so the round is NOT transient and the
    standing approval goes. Putting the flag on the branch that chose the
    prose is what made the combined case transient, and it reopened
    AT-2823 behind a second, unrelated fault.

    The flag travels with the reason rather than being re-derived at the
    call site, because the function that decides *why* is the one that
    knows *which kind*.
    """

    reason: str
    transient: bool


def _approval_withhold(
    verdict: str, approve_quorum: bool, unreviewed_majors: int
) -> _Withhold | None:
    """Why this approve verdict must not be posted as a formal approval.

    Both states mean the same thing -- this round is not finished -- so both
    take one branch and produce one note, rather than a second mechanism
    beside the first. A short roster was the original (AT-2511); majors
    nobody dispositioned were posted green until AT-2823, which is the
    asymmetry this returns a single reason to close. Coverage is named
    first: with both true, the missing reviewer may yet raise more.

    The majors reason carries how it clears, because the reader it
    reaches is the one it blocks. There is no key to hold: the aggregate
    re-decides every round from that round's payloads, so the approval
    posts as soon as a round ends with no major standing. A major raised
    again over a resolved thread whose reply carries a Resolve Policy
    disposition is not in the count (AT-2843, ``_dispositioned_majors``),
    so the reason names that route. A major with no thread -- folded into
    a fold comment, or with no file or no line -- is answered instead by a
    later comment that quotes it (AT-3428, ``_parse_quoted_dispositions``),
    so the reason names that route too; one outside the diff that no fold
    comment lists has neither, and the human approval below is its way
    through. The same route lifts a consensus major too: the verdict
    rules read the same map, so a dispositioned major requests no changes.

    The human path is named too: a human approving the PR satisfies a
    required-approving-review rule on its own, independently of anything
    the App does or does not post.
    """
    if verdict != "approve":
        return None
    if not approve_quorum:
        # Coverage is named first, but the two questions are separate: the
        # reason answers "what do I tell the reader", the flag answers "is
        # this head vouched for". A short roster alone is transient -- the
        # missing reviewer may answer next run and nothing has been found
        # wrong -- while majors alongside it still mean a finding on this
        # head, so the flag reads the majors even when the prose does not.
        return _Withhold(
            "the configured approval response quorum was not met",
            unreviewed_majors == 0,
        )
    if unreviewed_majors > 0:
        return _Withhold(
            f"{unreviewed_majors} major issue(s) raised this round are not"
            " dispositioned. The next round decides again: push a fix, or"
            " reply on the thread with a Resolve Policy disposition"
            f" ({', '.join(_DISPOSITION_PREFIXES)}) and"
            " resolve it (a finding that already has a review thread is"
            " answered there, never by a quote) -- or, for a major with no"
            " thread, post a comment"
            " that quotes the item's line with `>` and answers it on the next"
            " line with that disposition, naming the fold comment's marker"
            " when the major was folded into one, or quoting the line as this"
            " verdict lists it when the major has no line -- then re-run the"
            " review (push a commit, or re-run"
            " the workflow) -- the approval posts once a round ends with no"
            " major standing that such a reply does not answer. A human"
            " approving this PR satisfies a required-review rule on its own",
            False,
        )
    return None


def _post_withheld_verdict(
    pr_number: str,
    repo: str,
    comment: str,
    withhold: _Withhold,
    standing: list[str],
) -> None:
    """Post a withheld approve verdict as a comment, and fold if it must.

    Split out of post_verdict, which the withhold grew past the 80-line
    guideline; the block was already self-contained.
    """
    # The outcome leads and the reason follows, rather than the reason
    # leading and the outcome trailing behind a semicolon: the majors
    # reason is several sentences now, and a trailing "; posted as
    # comment" read as a clause of whichever sentence happened to end it.
    print(
        "::notice::Auto-approve withheld, posting comment instead of"
        f" approval -- {withhold.reason}.",
        file=sys.stderr,
    )
    note = f"\n\n> [!] Auto-approve withheld, posted as comment: {withhold.reason}."
    if not _post_comment(pr_number, repo, comment + note):
        print("Failed to post comment", file=sys.stderr)
        sys.exit(1)
    # A non-transient withhold retires the standing same-head approval
    # that _fold_prior_round_items deliberately left alone. Its carve-out
    # is for rounds that post no review because something flaked; a major
    # found on this head is not that, and leaving the approval up would
    # keep the PR green on exactly the same-head re-run the note above
    # tells the reader to make.
    #
    # The position is load-bearing, not incidental: _post_comment exits 1
    # above on failure, so reaching this line means the explanation is
    # already on the PR. Dismissing before it would let a failed comment
    # pull the approval and leave nothing saying why -- a silently
    # blocked PR, which is the failure AT-1975 ("block visibly") exists
    # to prevent.
    if not withhold.transient:
        _dismiss_replaced_approvals(standing)


def _submit_review(
    args: list[str], comment: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run one `gh pr review` call; TimeoutExpired propagates to the caller."""
    return subprocess.run(
        args,
        input=comment,
        capture_output=True,
        text=True,
        timeout=GH_TIMEOUT_SEC,
        env=env,
    )


def post_verdict(
    comment: str,
    verdict: str,
    *,
    comment_only: bool,
    unreviewed_majors: int,
    approve_quorum: bool = True,
    retires_approval: bool = True,
) -> bool:
    """Post the verdict; return whether a review or fallback comment landed.

    ``retires_approval=False`` keeps a same-head approval standing after
    a request_changes verdict lands (an approve verdict's withhold retires
    it on its own non-transient rule): the prepare-failure and size-skip
    exits post
    request_changes because no review ran, not because anything was
    found on this head, which is the transient case
    _fold_prior_round_items carves out (AT-2889).
    """
    pr_number = os.environ.get("PR_NUMBER", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not pr_number or not pr_number.isdigit():
        print(f"PR_NUMBER missing or invalid: {pr_number!r}", file=sys.stderr)
        sys.exit(1)

    standing = _fold_prior_round_items(
        pr_number, repo, head_sha=os.environ.get("HEAD_SHA", "")
    )

    # Never send a formal APPROVED review for a round that is not finished:
    # an approval asserts a response quorum that was not met, or fills the
    # ruleset's required approval over issues still awaiting a disposition.
    # The verdict (and thus the merge-gate exit code) is unchanged; only the
    # posted event is downgraded to a comment, and the next round approves
    # once the reason is gone.
    #
    # Computed unconditionally. comment_only gates the *prose* below and
    # nothing else: the headline already says "posted as comment
    # (auto-approve off)", so a withhold note would be a second reason for
    # one downgrade -- but the fold is not an explanation, it is the
    # retirement of an approval this round's finding contradicts, and it
    # has to happen on every path that found something.
    withhold = _approval_withhold(verdict, approve_quorum, unreviewed_majors)

    if withhold is not None and not comment_only:
        _post_withheld_verdict(pr_number, repo, comment, withhold, standing)
        return True

    # Downgrade formal review verdicts to comment when killswitch is off.
    if verdict in ("approve", "request_changes") and comment_only:
        if not _post_comment(pr_number, repo, comment):
            print("Failed to post comment", file=sys.stderr)
            sys.exit(1)
        # The same fold the withheld path does, for the same reason and in
        # the same position -- after the comment lands. The killswitch
        # suppresses the second explanation, not the consequence: a round
        # that found a major on this head must not leave a prior APPROVED
        # of this head standing to satisfy the required-review rule.
        # request_changes folds here exactly as its posted review does on
        # the killswitch-on path (AT-2889), except from the no-review exits,
        # which pass retires_approval=False on both settings alike.
        if (verdict == "request_changes" and retires_approval) or (
            withhold is not None and not withhold.transient
        ):
            _dismiss_replaced_approvals(standing)
        return True

    if verdict in ("approve", "request_changes"):
        base_args = ["gh", "pr", "review", pr_number, "--body-file", "-"]
        if repo:
            base_args += ["--repo", repo]
        flag = "--approve" if verdict == "approve" else "--request-changes"
        # When a dedicated reviewer App token is provided, the App posts every
        # formal verdict, approve and request_changes alike, so one identity
        # carries both on a repository with the App (AT-2597).
        # github-actions[bot] cannot approve, which is why the App exists.
        # Only this review call uses it; fold, dismiss and comment calls keep
        # GH_TOKEN. A missing or empty token falls back to GH_TOKEN, which
        # repositories without the App rely on.
        review_env = os.environ.copy()
        reviewer_token = os.environ.get("REVIEWER_TOKEN", "").strip()
        if reviewer_token:
            review_env["GH_TOKEN"] = reviewer_token
        elif verdict == "approve":
            # The mint step is skipped or continue-on-error, so an absent
            # token is otherwise invisible in the run (AT-2597). A notice,
            # not a warning: auto-approve with no App is a supported setup;
            # the warning belongs to the fallback below, if it happens.
            print(
                "::notice::No reviewer App token; approve will be attempted"
                " under GH_TOKEN; if the API rejects it, the verdict is posted"
                f" as a comment marked '{_REASON_REVIEW_FAILED}'",
                file=sys.stderr,
            )
        else:
            # GH_TOKEN may request changes, so only the identity differs.
            print(
                "::notice::No reviewer App token; request_changes will be"
                " attempted under GH_TOKEN, not the reviewer App identity",
                file=sys.stderr,
            )
        try:
            result = _submit_review(base_args + [flag], comment, review_env)
            # gh reads GH_TOKEN, then GITHUB_TOKEN; the retry runs under that.
            ambient_token = (
                os.environ.get("GH_TOKEN", "").strip()
                or os.environ.get("GITHUB_TOKEN", "").strip()
            )
            if (
                result.returncode != 0
                and reviewer_token
                and reviewer_token != ambient_token
                and verdict != "approve"
            ):
                # A bad or expired App token must not cost a blocking
                # review that GH_TOKEN can post. Approve gains nothing from
                # this: github-actions[bot] cannot approve. A cross run sets
                # both to the target's App token, where a retry would only
                # repeat the same call under the same identity.
                print(
                    "::warning::Post review under the reviewer App token"
                    " failed, retrying under GH_TOKEN: "
                    + _annotation_value(result.stderr),
                    file=sys.stderr,
                )
                result = _submit_review(base_args + [flag], comment, os.environ.copy())
        except subprocess.TimeoutExpired:
            print(
                "::warning::Post review timed out, falling back to comment",
                file=sys.stderr,
            )
            timeout_note = _intended_verdict_note(verdict, _REASON_REVIEW_TIMED_OUT)
            # Returning False, not exiting, is deliberate: review_result
            # records it as posted=false (AT-2520), pinned by
            # test_aggregate_review_result.py
            # test_timed_out_review_returns_the_actual_comment_fallback_outcome.
            return _post_comment(pr_number, repo, comment + timeout_note)
        if result.returncode != 0:
            print(
                "::warning::Post review failed, falling back to comment: "
                + _annotation_value(result.stderr),
                file=sys.stderr,
            )
            fallback_note = _intended_verdict_note(verdict, _REASON_REVIEW_FAILED)
            if not _post_comment(pr_number, repo, comment + fallback_note):
                print("Both review and fallback comment failed", file=sys.stderr)
                sys.exit(1)
            return True
        if retires_approval:
            _dismiss_replaced_approvals(standing)
    else:
        if not _post_comment(pr_number, repo, comment):
            print("Failed to post comment", file=sys.stderr)
            sys.exit(1)
    return True


# The one reviewer failure review_result names (AT-3487): a reviewer that
# could not run because its included quota is gone. Read only from the code
# the reviewer's own workflow step published -- base-ai-review-single.yml,
# 'Publish trusted Copilot failure code' -- forwarded per slot, and never
# from a payload's error, which is uploaded data a PR can shape. Copilot
# publishes one, and Claude, Codex and Gemini since AT-3714 (their own
# 'Publish trusted <Reviewer> failure code' steps); a reviewer absent here
# can never be listed.
QUOTA_UNAVAILABLE_CODE = "included_quota_unavailable"
# The headline segment that names them (AT-3714), matched by the
# pr-response-cycle gate's headline_roster inside the bold Result only.
QUOTA_EXEMPT_SEGMENT = "quota-exempt: "
_TRUSTED_FAILURE_ENV = {
    "copilot": "REVIEWER_FAILURE_COPILOT",
    "claude": "REVIEWER_FAILURE_CLAUDE",
    "codex": "REVIEWER_FAILURE_CODEX",
    "gemini": "REVIEWER_FAILURE_GEMINI",
}


def _quota_unavailable(available: Mapping[str, Any]) -> list[str]:
    """Configured reviewers that did not respond for want of included quota.

    A fact for the target check, not a verdict input: the verdict, the
    approval quorum and the exit code stay exactly as they were. A reviewer
    that did respond is never listed, whatever its code says.
    """
    return [
        name
        for name in REVIEWERS
        if name in _TRUSTED_FAILURE_ENV
        and name not in available
        and os.environ.get(_TRUSTED_FAILURE_ENV[name], "") == QUOTA_UNAVAILABLE_CODE
    ]


def _write_review_result(result: dict[str, Any]) -> None:
    """Export outcome facts without changing the existing aggregate exit policy."""
    output_path = os.environ.get("GITHUB_OUTPUT", "")
    if not output_path:
        return
    try:
        with open(output_path, "a", encoding="utf-8", errors="replace") as output:
            output.write(f"review_result={json.dumps(result, separators=(',', ':'))}\n")
    except OSError as error:
        # A missing result is unknown, never success, to the runner gate.
        # Still leave the existing verdict and exit behavior intact.
        print(f"::warning::Failed to write review_result: {error}", file=sys.stderr)


def _post_recorded_verdict(
    result: dict[str, Any],
    comment: str,
    verdict: str,
    *,
    comment_only: bool,
    unreviewed_majors: int,
    approve_quorum: bool = True,
    retires_approval: bool = True,
) -> None:
    result["verdict"] = verdict
    result["unreviewed_majors"] = unreviewed_majors
    posted = post_verdict(
        comment,
        verdict,
        comment_only=comment_only,
        unreviewed_majors=unreviewed_majors,
        approve_quorum=approve_quorum,
        retires_approval=retires_approval,
    )
    # A successful API call with an arbitrary body is not a verdict the
    # merge gate can identify. All normal formatters lead with this marker.
    result["posted"] = posted is True and comment.startswith(REVIEW_MARKER)


def _exit_if_verdict_blocks_merge(
    verdict: str,
    approve_quorum: bool,
    unreviewed_majors: int,
    *,
    posted: bool,
    sequential_bypass: bool,
) -> None:
    """Fail the job on a verdict that does not pass, when BLOCK_MERGE_ON_VERDICT is on.

    Called after the post, never before it: the red check's explanation is
    the verdict on the PR (AT-1975's "block visibly"). The withhold is the
    one post_verdict computed from the same three values, so the job fails
    exactly when the headline shows [!] Approved or Changes Requested -- with
    one exception: a sequential early exit is sub-quorum by design
    (``sequential_bypass``, which the sub-quorum exit already lets through),
    so its short roster is not a withhold this acts on; its majors still are.
    A post that did not land (review timed out, fallback comment failed)
    still fails -- the verdict still does not pass -- but the annotation
    then says so instead of pointing at a comment that is not there.
    """
    if not _blocks_merge_on_verdict():
        return
    quorum = approve_quorum or sequential_bypass
    if (
        verdict != "request_changes"
        and _approval_withhold(verdict, quorum, unreviewed_majors) is None
    ):
        return
    where = (
        "see the verdict comment"
        if posted
        else "the verdict was not posted to the PR; see this run's log"
    )
    print(
        "::error title=Aggregate::BLOCK_MERGE_ON_VERDICT is on and the"
        f" verdict does not pass ({verdict}"
        f"{', approval withheld' if verdict == 'approve' else ''}) --"
        f" failing the check so it blocks the merge; {where}",
        file=sys.stderr,
    )
    sys.exit(1)


def _exit_head_superseded(result: dict[str, Any], why: str) -> NoReturn:
    """End a run that does not owe the PR a verdict: post nothing, exit 1.

    Two callers: a head that has moved (_head_is_stale, AT-2092) and a run
    cancelled from outside before any reviewer produced a review
    (_cancelled_before_any_review, AT-3410). The reason is the same for both
    because the reader's question is the same -- which run speaks for this
    PR -- and in neither is it this one.
    """
    result["reason"] = "head_superseded"
    print(f"::notice title=Aggregate::{why} -- no verdict posted", file=sys.stderr)
    print(f"Final verdict: none -- {why}")
    # Not exit 0: nothing reviewed the current head, and a green required
    # check would say something had.
    #
    # This is the one path that blocks without saying so on the PR, and it
    # is an exception to AT-1975's "block visibly", not an instance of it.
    # AT-1975 posts a comment because nothing else would ever explain the
    # block. Here a comment from this run would be about a commit nobody is
    # looking at, or would say reviewers failed that were only cancelled --
    # the AT-2092 race and the AT-3410 false "all failed" are each that
    # explanation. Whatever run follows posts the verdict; under runner
    # queueing (ai-dev-pr-review-runner#22) it starts only after this run
    # ends, so for that while the PR shows the previous verdict, or none.
    #
    # The one thing this costs (AT-3410): a run cancelled by hand, on a head
    # that has not moved, with no reviewer payload, used to post "0/N all
    # failed". It now posts nothing, and nothing follows it unless someone
    # starts a run. That comment was never true -- the reviewers were
    # cancelled, not failed -- and the red check remains.
    sys.exit(1)


def _env_id(name: str, valid: Callable[[object], bool]) -> str:
    value = os.environ.get(name, "").strip()
    return value if valid(value) else ""


CARRIED_OVER_REASON = "carried_over"
CARRIED_SEGMENT = "carried over from "
_SHORT_SHA_LEN = 12


def format_carried_summary(candidate: Candidate, diff_id: str, config_id: str) -> str:
    """The approval carried to this head, in a normal approve verdict's shape.

    The bold Result is the one format_summary writes for a full-quorum
    approval -- the origin round's ``N/M reviewers`` and its quota-exempt
    segment, both from the record -- so the pr-response-cycle gate's
    headline_roster reads it as it reads any approval, followed by a
    ``carried over from <origin>`` segment that says it is not this head's
    own round. The record's names are validated reviewer names, and the
    ids are hex, so nothing a PR wrote reaches the body.
    """
    exempt = [name for name in REVIEWERS if name in candidate.quota_unavailable]
    fraction = f"{len(candidate.responded)}/{len(candidate.expected)}"
    origin = candidate.origin_head[:_SHORT_SHA_LEN]
    label = f"Approved | {fraction} reviewers"
    if exempt:
        label += f" | {QUOTA_EXEMPT_SEGMENT}{', '.join(exempt)}"
    label += f" | {CARRIED_SEGMENT}{origin}"
    reason = (
        f"{fraction} LLM responses on {origin} -- carried over, no LLM review"
        " ran on this head"
    )
    return "\n".join(
        [
            REVIEW_MARKER,
            "## [bot] Multi-LLM Review Summary",
            "",
            f"**Result: [OK] {label}** -- {reason}",
            "",
            "---",
            "",
            "This head's own diff -- `git diff <base>...<head>` from its"
            " merge-base, unfiltered -- is identical to the diff of"
            f" `{candidate.origin_head}`, whose approval the caller's"
            " carry-over record reports, and the review configuration is"
            " unchanged, so that approval is carried over to this head"
            " (AT-4820). This workflow did not check the record against the"
            " origin head's own review. No reviewer ran on this"
            " head. The origin round's findings and threads still stand;"
            " what merged into the base branch since then has not been"
            " reviewed together with this PR.",
            "",
            f"- Origin head: `{candidate.origin_head}`",
            f"- Diff id (raw diff listing object id): `{diff_id}`",
            f"- Review configuration id: `{config_id}`",
        ]
    )


def _post_carried_verdict(result: dict[str, Any]) -> None:
    """Post the approval prepare carried over, or fail without posting.

    prepare decided; this re-reads the record it decided on and holds it to
    the same facts, so a run whose inputs disagree -- or a record no full
    round could have written -- fails red instead of approving. The verdict
    is only ever a formal approval: with formal reviews off, prepare does
    not carry, and a setting changed between the two jobs fails here. The
    roster outputs are written as on every green path, with every reviewer
    missing for the carried-over reason; review_result carries the record's
    facts. The rules are carry_over.refusal's, the same prepare applied.
    """
    origin = os.environ.get("CARRIED_FROM", "").strip()
    candidate = parse_candidate(os.environ.get("CARRY_OVER_FROM", ""))
    if (
        candidate is None
        or candidate.origin_head != origin
        or refusal(
            candidate,
            reviewers=tuple(REVIEWERS),
            diff_id=result["diff_id"],
            config_id=result["config_id"],
            # Formal reviews are judged on their own below, with their own
            # message; every other rule is prepare's.
            auto_approve=True,
        )
        is not None
    ):
        print(
            "::error title=Carry-over::prepare carried an approval over, but"
            " the record does not match this run's roster, diff id or"
            " configuration id; no verdict posted (AT-4820)",
            file=sys.stderr,
        )
        sys.exit(1)
    if _is_comment_only():
        print(
            "::error title=Carry-over::formal verdict reviews are off for this"
            " run; a carried approval is never posted as a comment, and no"
            " verdict was posted (AT-4820)",
            file=sys.stderr,
        )
        sys.exit(1)
    result.update(
        reason=CARRIED_OVER_REASON,
        carried_from=candidate.origin_head,
        responded=list(candidate.responded),
        partial=list(candidate.quota_unavailable),
        quota_unavailable=list(candidate.quota_unavailable),
    )
    # The four roster outputs, as on every green path; nobody responded on
    # this head, so each reviewer is missing for the carried-over reason.
    write_reviewer_roster({}, {name: CARRIED_OVER_ROSTER_REASON for name in REVIEWERS})
    _post_recorded_verdict(
        result,
        format_carried_summary(candidate, result["diff_id"], result["config_id"]),
        "approve",
        comment_only=False,
        # Asserted by the record, not measured: it carries no major count,
        # and the AT-4820 contract has the runner write one only for a round
        # its check accepted,
        # which requires zero unreviewed majors (README, review_result).
        unreviewed_majors=0,
    )
    print(f"Final verdict: approve -- carried over from {candidate.origin_head}")


# 57 statements: the gate PLR0915 is being switched on here catches a
# function AT-2553 and AT-3023 grew, AT-3114 added the merge-block call
# (its body is _exit_if_verdict_blocks_merge), and AT-4820 the carried-path
# dispatch (its body is _post_carried_verdict). Splitting
# it belongs with a change to this module, as for format_summary above
# (AT-2420).
def _aggregate(result: dict[str, Any]) -> None:  # noqa: PLR0915
    # First, ahead of every other path: a run whose head has been superseded
    # posts nothing. The job still runs -- it has to, its name is the required
    # status context -- and it still fails, so a superseded run can never be
    # mistaken for one that reviewed the current commit.
    if _head_is_stale():
        # This check also reports on the superseded commit, which is no
        # longer the one the ruleset evaluates.
        _exit_head_superseded(
            result,
            "head superseded; the run reviewing the current commit posts the"
            " verdict for this PR",
        )

    # Checked before the size gate: when prepare fails, its size outputs are
    # empty, so the size path cannot recognise this run at all. The two are
    # mutually exclusive in practice -- every step after the size check is
    # gated on skip == 'false', so a skipping prepare succeeds.
    prepare_failure = _prepare_failure_result()
    if prepare_failure is not None:
        result["reason"] = "prepare_failed"
        comment = format_prepare_failure_summary(
            prepare_failure, os.environ.get("RUN_URL", "").strip()
        )
        # PR_NUMBER does not come from prepare -- it is the event payload on
        # pull_request and the caller's input on workflow_dispatch -- so it
        # survives a prepare failure. If it is somehow absent, post_verdict
        # exits 1 with the reason on stderr: the check is still created and
        # still red, explained only in the runner log. Worse than a comment,
        # far better than a context that never appears.
        # Zero majors is the fact here, not a placeholder: prepare failed,
        # so no reviewer ran and nothing was raised. The same holds for the
        # size-skip and policy-skip exits below.
        _post_recorded_verdict(
            result,
            comment,
            "request_changes",
            comment_only=_is_comment_only(),
            unreviewed_majors=0,
            retires_approval=False,
        )
        print(f"Final verdict: request_changes -- prepare reported {prepare_failure}")
        # No review happened at all; passing would newly permit unreviewed
        # merges, which is the opposite of what this check exists for.
        sys.exit(1)

    size_skip = _size_skip_details()
    if size_skip is not None:
        result["reason"] = "size_skipped"
        comment = format_size_skip_summary(size_skip)
        _post_recorded_verdict(
            result,
            comment,
            "request_changes",
            comment_only=_is_comment_only(),
            unreviewed_majors=0,
            retires_approval=False,
        )
        print(
            "Final verdict: request_changes -- review skipped,"
            f" {format_size_skip_reason(size_skip)}"
        )
        # Blocking is the pre-existing policy (an unreported required check
        # already made these PRs unmergeable); this only makes it visible.
        sys.exit(1)

    if os.environ.get("CARRIED_FROM", "").strip():
        _post_carried_verdict(result)
        return

    policy_skip = _policy_skip_details()
    if policy_skip is not None:
        result["reason"] = "policy_skipped"
        result["policy_skipped"] = True
        comment = format_policy_skip_summary(policy_skip)
        # A plain comment, never an approval: nothing was reviewed, and an
        # APPROVED review would attest to a review that did not happen. The
        # verdict "comment" takes post_verdict's comment-only branch on every
        # ALLOW_AUTO_APPROVE setting.
        _post_recorded_verdict(
            result,
            comment,
            "comment",
            comment_only=_is_comment_only(),
            unreviewed_majors=0,
        )
        print(
            f"Final verdict: none -- review skipped, {len(policy_skip)}"
            " policy-excluded file(s) only"
        )
        # One of the two paths that end green having reached no reviewer
        # (the other is a carried approval, AT-4820, which returns above and
        # writes its own roster), so where a gate reads these counts -- and an
        # absent output is an empty string, not a zero, to whatever comparison
        # it feeds. The three red paths above exit 1 and emit nothing: a red run
        # already blocks on its conclusion, and a roster for a round that
        # never ran would assert a coverage figure about this PR that no
        # reviewer was ever asked to produce. On a superseded head that
        # assertion would also be racing the live run's true one.
        write_reviewer_roster(
            {}, {name: POLICY_SKIP_ROSTER_REASON for name in REVIEWERS}
        )
        # Success by decision (AT-2206): the consumer's own rule says the
        # content is not review material, and a failure would block merge on
        # a repository with no ruleset to override it. A neutral conclusion
        # is not available to a job (`exit 78` was removed in 2019), and a
        # separate neutral check run would need an App token consumers may
        # lack. A repository that must not merge such a PR unreviewed needs
        # a required approving review: no review is posted on this path.
        sys.exit(0)

    reviews = load_reviews()
    # After the reviewer files are read, and so after the prepare, size and
    # policy exits above: none of those ran a reviewer, so none can carry a
    # cancel cause, and their paths stay exactly as they were (AT-3410).
    if _cancelled_before_any_review(reviews):
        _exit_head_superseded(
            result,
            "run cancelled before any reviewer produced a review"
            f" ({', '.join(_external_cancel_reviewers(reviews))} recorded"
            " external_cancel)",
        )
    conclusions = load_reviewer_conclusions()
    partial_names = _emit_partial_observability(reviews, conclusions)
    dispositioned = _read_dispositions(
        _get_available(reviews),
        os.environ.get("GITHUB_REPOSITORY", ""),
        os.environ.get("PR_NUMBER", ""),
    )
    verdict, reason, available = apply_verdict_rules(reviews, dispositioned)
    if dispositioned:
        # The rules counted only the live majors; name the rest, so the
        # reason and the body account for every major raised.
        reason += (
            f" -- plus {len(dispositioned)} major issue(s) dispositioned"
            " in an earlier round"
        )

    # Downgrade CHANGES_REQUESTED -> COMMENTED when at most one reviewer
    # produced a non-partial response. A single survivor is not enough
    # signal to block; defer to manual review.
    total = len(REVIEWERS)
    successful_count = total - len(partial_names)
    if verdict == "request_changes" and successful_count <= 1:
        print(
            "::notice::Aggregate downgraded -- only"
            f" {successful_count}/{total} reviewers responded; manual review"
            " recommended.",
            file=sys.stderr,
        )
        verdict = "comment"
        reason = (
            f"Downgraded from CHANGES_REQUESTED -- only {successful_count}/{total}"
            " reviewers responded (manual review recommended)"
        )

    comment_only = _is_comment_only()
    # Computed once so the headline and the posted event can never disagree
    # about whether the configured approval response quorum was met (AT-3164).
    approve_quorum = _has_approval_quorum(available)
    # The same contract for the other thing that withholds an approval: one
    # count, passed to the headline and to the posted event (AT-2823). A
    # major an earlier round's thread already disposes of is not in it
    # (AT-2843), nor in the verdict rules above.
    unreviewed_majors = _count_unreviewed_majors(available, dispositioned)
    result.update(
        reason="reviewed" if not partial_names else "partial_responses",
        responded=[name for name in REVIEWERS if name in available],
        partial=partial_names,
        quota_unavailable=_quota_unavailable(available),
    )

    review_mode = os.environ.get("REVIEW_MODE", _REVIEW_MODE_PARALLEL)
    # Computed before the emit, not just before the exit check below, so the
    # roster and the exit code read the same flag. A round sequential_bypass
    # lets through ends green sub-quorum by design, and the reason string is
    # the only place that can say so.
    sequential_bypass = review_mode == _REVIEW_MODE_SEQUENTIAL and _has_early_exit(
        available
    )
    # Read from the PR once (AT-2553), then rendered twice -- the roster a
    # gate reads and the headline a human reads -- so they cannot disagree.
    folded = _folded_findings(
        available,
        os.environ.get("GITHUB_REPOSITORY", ""),
        os.environ.get("PR_NUMBER", ""),
        os.environ.get("HEAD_SHA", "").strip(),
    )
    write_reviewer_roster(
        available,
        _missing_reviewer_reasons(
            reviews,
            available,
            conclusions,
            sequential_bypass=sequential_bypass,
        ),
        folded,
    )
    comment = format_summary(
        reviews,
        verdict,
        reason,
        available,
        conclusions,
        comment_only=comment_only,
        approve_quorum=approve_quorum,
        unreviewed_majors=unreviewed_majors,
        sequential_bypass=sequential_bypass,
        folded=folded,
        dispositioned=dispositioned,
        quota_unavailable=result["quota_unavailable"],
    )
    _post_recorded_verdict(
        result,
        comment,
        verdict,
        comment_only=comment_only,
        approve_quorum=approve_quorum,
        unreviewed_majors=unreviewed_majors,
    )
    print(f"Final verdict: {verdict} -- {reason}")

    if len(available) < _minimum_reviewers_for_verdict() and not sequential_bypass:
        print("ERROR: Insufficient LLM responses -- failing CI", file=sys.stderr)
        sys.exit(1)

    # After the sub-quorum exit, which already fails with the more specific
    # message.
    _exit_if_verdict_blocks_merge(
        verdict,
        approve_quorum,
        unreviewed_majors,
        posted=result["posted"],
        sequential_bypass=sequential_bypass,
    )


def main() -> None:
    # Defaults describe an interrupted/failed aggregate, not an approving
    # round. Never copy model summaries, issues or provider errors here.
    result: dict[str, Any] = {
        "version": 3,
        "target_repo": os.environ.get("GITHUB_REPOSITORY", ""),
        "pr_number": os.environ.get("PR_NUMBER", ""),
        "head_sha": os.environ.get("HEAD_SHA", ""),
        "verdict": "none",
        "reason": "aggregate_failed",
        "expected": list(REVIEWERS),
        "responded": [],
        "partial": [],
        "unreviewed_majors": 0,
        "policy_skipped": False,
        "posted": False,
        "quota_unavailable": [],
        # Version 3 (AT-4820): this head's ids as prepare computed them, and
        # the head an approval was carried from; "" when unknown or not.
        "diff_id": _env_id("DIFF_ID", is_diff_id),
        "config_id": _env_id("CONFIG_ID", is_config_id),
        "carried_from": "",
    }
    try:
        _aggregate(result)
    finally:
        _write_review_result(result)


if __name__ == "__main__":
    main()
