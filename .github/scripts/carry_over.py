#!/usr/bin/env python3
"""Carry an approval to a head whose own diff is unchanged (AT-4820).

A repository that requires its branch to be up to date makes every open PR
fall behind when another one merges, and the update-branch that follows
produces a new head the AI review then reviews again, although the PR's own
change is byte for byte what was approved. The owner chose (2026-12-24) to
carry the approval over in exactly that case, knowing that the combination
with whatever merged in between is then not reviewed by an LLM.

prepare runs this script on every reviewed head and publishes two ids:

- ``diff_id``: the git object id of the PR's raw diff listing
  (``--raw -z --no-renames --no-abbrev``) over the same
  ``origin/<base>...<head>`` range extract_pr_diff.sh builds for the
  reviewers, before lens-ignore filtering: every touched path with its old
  and new mode and blob. Equal ids mean every touched file has the same
  path, mode and content before and after, so a base change to a file the
  PR touches changes it, while one to other files does not. A patch id
  would not do: it drops hunk headers, and a mode-only change or a pure
  rename has no content hunk. extract_pr_diff.sh writes it
  (``DIFF_ID_OUT``) so there is one construction of the review range, not
  two.
- ``config_id``: the sha256 of the review configuration the reviewers ran
  under -- the scripts checkout's commit (a reusable workflow cannot see its
  own SHA, so the pinned checkout stands in for the release), the ordered
  roster, both prompt files as fed to the reviewers, the lens-ignore
  rules prepare applied, and the verdict-policy settings the aggregate
  applies (``VERDICT_POLICY_KEYS``), so a tightened threshold reviews again.
  The reviewer model settings (``vars.*_MODEL``) are not in it: a model
  change alters who reads a diff, not the rules a verdict is decided by, and
  does not by itself review an unchanged diff again.

Either is empty when it cannot be computed; that never fails prepare.

A caller may pass a record of an earlier head's approval as
``carry_over_from``; the LENS runner is the one caller written to do so, and
where the record comes from is the caller's to vouch for -- this repository
does not check it against the origin head's own review. The
approval is carried, and ``carried_from`` names the head it came from, only
when the record has exactly the shape below, names the configured roster in
order, met the approval response quorum, and both ids are known and equal to
this head's, and formal verdict reviews are allowed for this call. Anything
else reviews the head in full, as before. The record:

    {"version":1,"origin_head":"<40 hex>","diff_id":"<40 hex>",
     "config_id":"<64 hex>","expected":[...],"responded":[...],
     "quota_unavailable":[...]}

Env: CARRY_OVER_FROM, REVIEWERS (the validated ordered roster),
     ALLOW_AUTO_APPROVE (effective for this call), DIFF_ID_FILE,
     SCRIPTS_CHECKOUT (default ``.ai-dev-pr-review``), SYSTEM_PROMPT_FILE,
     CHECKLIST_FILE, LENS_IGNORE_PATH (default ``.github/lens-ignore``),
     the ``VERDICT_POLICY_KEYS`` as the aggregate resolves them,
     GITHUB_OUTPUT (appended to when set).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from reviewer_roster import SUPPORTED_REVIEWERS, parse_reviewers

RECORD_VERSION = 1
CONFIG_SCHEMA = 1
RECORD_KEYS = frozenset(
    {
        "version",
        "origin_head",
        "diff_id",
        "config_id",
        "expected",
        "responded",
        "quota_unavailable",
    }
)
DEFAULT_SCRIPTS_CHECKOUT = ".ai-dev-pr-review"
DEFAULT_LENS_IGNORE_PATH = ".github/lens-ignore"
# The aggregate's env that decides a verdict from the same payloads; prepare
# passes each with the aggregate's own expression (test_carry_over pins both).
VERDICT_POLICY_KEYS = (
    "CRITICAL_THRESHOLD",
    "DEPENDABOT_CRITICAL_THRESHOLD",
    "MAJOR_CONSENSUS_OVERLAP",
    "DEPENDABOT_MAJOR_CONSENSUS_OVERLAP",
    "MAJOR_CONSENSUS_MIN",
    "JACCARD_THRESHOLD",
)
_SHA1_HEX = re.compile(r"[0-9a-f]{40}")
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_GIT_TIMEOUT_SEC = 60


@dataclass(frozen=True)
class Candidate:
    """A carry-over record whose shape has been checked, nothing more."""

    origin_head: str
    diff_id: str
    config_id: str
    expected: tuple[str, ...]
    responded: tuple[str, ...]
    quota_unavailable: tuple[str, ...]


def is_diff_id(value: object) -> bool:
    return isinstance(value, str) and _SHA1_HEX.fullmatch(value) is not None


def is_config_id(value: object) -> bool:
    return isinstance(value, str) and _SHA256_HEX.fullmatch(value) is not None


def minimum_responses(expected: int) -> int:
    """ceil(N/2) usable responses of N configured reviewers (AT-3164)."""
    return (expected + 1) // 2


def approval_quorum(expected: int, responded: int) -> bool:
    """ceil(N/2)+1 responses of N configured reviewers, N at least 3 (AT-3164).

    The one home of both rules: aggregate_reviews.py's
    _minimum_reviewers_for_verdict and _has_approval_quorum call these, and a
    carried record is held to this one here.
    """
    return expected >= 3 and responded >= minimum_responses(expected) + 1


def _names(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list):
        return None
    names = cast(list[object], value)
    if not all(isinstance(name, str) and name in SUPPORTED_REVIEWERS for name in names):
        return None
    if len(set(names)) != len(names):
        return None
    return tuple(cast(list[str], names))


def parse_candidate(text: str) -> Candidate | None:
    """The record, or None for anything that is not exactly its shape."""
    try:
        value: object = json.loads(text)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    record = cast(dict[str, object], value)
    if frozenset(record) != RECORD_KEYS:
        return None
    version = record["version"]
    # type() rather than isinstance: True is an int too.
    if type(version) is not int or version != RECORD_VERSION:
        return None
    origin_head = record["origin_head"]
    diff_id = record["diff_id"]
    config_id = record["config_id"]
    if not (
        is_diff_id(origin_head) and is_diff_id(diff_id) and is_config_id(config_id)
    ):
        return None
    expected = _names(record["expected"])
    responded = _names(record["responded"])
    quota_unavailable = _names(record["quota_unavailable"])
    if expected is None or responded is None or quota_unavailable is None:
        return None
    if not expected or not set(responded) | set(quota_unavailable) <= set(expected):
        return None
    if set(responded) & set(quota_unavailable):
        return None
    return Candidate(
        origin_head=cast(str, origin_head),
        diff_id=cast(str, diff_id),
        config_id=cast(str, config_id),
        expected=expected,
        responded=responded,
        quota_unavailable=quota_unavailable,
    )


def config_id(
    *,
    scripts_commit: str,
    reviewers: tuple[str, ...],
    system_prompt: bytes,
    checklist: bytes,
    lens_ignore: bytes,
    verdict_policy: dict[str, str],
) -> str:
    """sha256 of the canonical JSON of what the reviewers ran under."""
    document = {
        "schema": CONFIG_SCHEMA,
        "scripts_commit": scripts_commit,
        "reviewers": list(reviewers),
        "system_prompt_sha256": hashlib.sha256(system_prompt).hexdigest(),
        "checklist_sha256": hashlib.sha256(checklist).hexdigest(),
        "lens_ignore_sha256": hashlib.sha256(lens_ignore).hexdigest(),
        "verdict_policy": verdict_policy,
    }
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def refusal(
    candidate: Candidate | None,
    *,
    reviewers: tuple[str, ...],
    diff_id: str,
    config_id: str,
    auto_approve: bool,
) -> str | None:
    """Why the candidate is not carried; None when it is."""
    if candidate is None:
        return "carry_over_from is not a well-formed carry-over record"
    if candidate.expected != reviewers:
        return "the configured reviewer roster differs from the record's"
    if not approval_quorum(len(candidate.expected), len(candidate.responded)):
        return "the record's responses are under the approval response quorum"
    if not diff_id:
        return "this head's diff id could not be computed"
    if not config_id:
        return "this head's review configuration id could not be computed"
    if diff_id != candidate.diff_id:
        return "this head's own diff differs from the approved head's"
    if config_id != candidate.config_id:
        return (
            "the review configuration changed (scripts release, reviewers,"
            " prompts, lens-ignore or verdict policy)"
        )
    if not auto_approve:
        return "formal verdict reviews are disabled for this call"
    return None


def _read_diff_id(path: str) -> str:
    if not path:
        return ""
    try:
        value = Path(path).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""
    return value if is_diff_id(value) else ""


def _scripts_commit(checkout: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", checkout, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    value = result.stdout.strip()
    return value if result.returncode == 0 and is_diff_id(value) else ""


def _current_config_id(env: dict[str, str], reviewers: tuple[str, ...]) -> str:
    commit = _scripts_commit(env.get("SCRIPTS_CHECKOUT", DEFAULT_SCRIPTS_CHECKOUT))
    system_path = env.get("SYSTEM_PROMPT_FILE", "")
    checklist_path = env.get("CHECKLIST_FILE", "")
    if not commit or not system_path or not checklist_path:
        return ""
    # Read as filter_pr_diff.py reads it: absent is no rules, and hashes as "".
    rules = Path(env.get("LENS_IGNORE_PATH", DEFAULT_LENS_IGNORE_PATH))
    try:
        return config_id(
            scripts_commit=commit,
            reviewers=reviewers,
            system_prompt=Path(system_path).read_bytes(),
            checklist=Path(checklist_path).read_bytes(),
            lens_ignore=rules.read_bytes() if rules.is_file() else b"",
            verdict_policy={key: env.get(key, "") for key in VERDICT_POLICY_KEYS},
        )
    except OSError:
        return ""


def evaluate(env: dict[str, str]) -> dict[str, str]:
    """The three prepare outputs, printing why a candidate was not carried."""
    try:
        reviewers = parse_reviewers(env.get("REVIEWERS"))
    except ValueError:
        reviewers = ()
    diff_id = _read_diff_id(env.get("DIFF_ID_FILE", ""))
    current = _current_config_id(env, reviewers) if reviewers else ""
    outputs = {"diff_id": diff_id, "config_id": current, "carried_from": ""}
    raw = env.get("CARRY_OVER_FROM", "")
    if not raw.strip():
        return outputs
    candidate = parse_candidate(raw)
    why = refusal(
        candidate,
        reviewers=reviewers,
        diff_id=diff_id,
        config_id=current,
        auto_approve=env.get("ALLOW_AUTO_APPROVE", "false").lower() == "true",
    )
    if why is not None or candidate is None:
        print(f"::notice title=Carry-over::not carried, full review: {why}")
        return outputs
    outputs["carried_from"] = candidate.origin_head
    print(
        "::notice title=Carry-over::approval of"
        f" {candidate.origin_head} carried over: this head's own diff is"
        f" identical (diff id {diff_id}); no reviewer runs on this head"
    )
    return outputs


def main() -> None:
    outputs = evaluate(dict(os.environ))
    output_path = os.environ.get("GITHUB_OUTPUT", "")
    if output_path:
        # Every value is a validated hex id or empty, so one line each.
        with open(output_path, "a", encoding="utf-8") as fh:
            for key, value in outputs.items():
                fh.write(f"{key}={value}\n")


if __name__ == "__main__":
    main()
