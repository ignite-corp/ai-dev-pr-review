"""The aggregate's carried-approval path and review_result version 3 (AT-4820).

When prepare carried an approval over, no reviewer ran: the aggregate posts
the approval again on this head, in a normal approval's headline shape, and
reports reason ``carried_over`` with the record's facts. A record that does
not match the run's roster or ids, or formal reviews that are off, fails
the job without posting anything. Every path reports version 3, with this
head's ids.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

import aggregate_reviews as aggregate

ORIGIN = "1" * 40
DIFF = "2" * 40
CONFIG = "3" * 64
HEAD = "a" * 40


def record(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "version": 1,
        "origin_head": ORIGIN,
        "diff_id": DIFF,
        "config_id": CONFIG,
        "expected": list(aggregate.REVIEWERS),
        "responded": list(aggregate.REVIEWERS),
        "quota_unavailable": [],
    }
    value.update(overrides)
    return value


@pytest.fixture
def posted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", "")
    monkeypatch.setenv("GITHUB_REPOSITORY", "target/repository")
    monkeypatch.setenv("PR_NUMBER", "42")
    monkeypatch.setenv("HEAD_SHA", HEAD)
    monkeypatch.setenv("PREPARE_RESULT", "success")
    monkeypatch.setenv("SIZE_SKIPPED", "false")
    monkeypatch.setenv("POLICY_SKIPPED", "false")
    monkeypatch.setenv("REVIEW_MODE", "parallel")
    monkeypatch.setenv("ALLOW_AUTO_APPROVE", "true")
    monkeypatch.setenv("CARRIED_FROM", ORIGIN)
    monkeypatch.setenv("CARRY_OVER_FROM", json.dumps(record()))
    monkeypatch.setenv("DIFF_ID", DIFF)
    monkeypatch.setenv("CONFIG_ID", CONFIG)
    calls: list[dict[str, Any]] = []

    def post(comment: str, verdict: str, **kwargs: Any) -> bool:
        calls.append({"comment": comment, "verdict": verdict, **kwargs})
        return True

    monkeypatch.setattr(aggregate, "_head_is_stale", lambda: False)
    monkeypatch.setattr(aggregate, "post_verdict", post)
    monkeypatch.setattr(
        aggregate,
        "load_reviews",
        lambda: pytest.fail("a carried head reads no reviewer payload"),
    )
    monkeypatch.setattr(
        aggregate.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("unexpected external call"),
    )
    return calls


def read_outputs(path: Path) -> dict[str, str]:
    lines = path.read_text().splitlines() if path.exists() else []
    return dict(line.split("=", 1) for line in lines if "=" in line)


def read_result(tmp_path: Path) -> dict[str, Any]:
    return json.loads(read_outputs(tmp_path / "outputs")["review_result"])


def headline(comment: str) -> str:
    return next(line for line in comment.splitlines() if line.startswith("**Result:"))


def test_a_carried_head_posts_one_formal_approval(
    posted: list[dict[str, Any]], tmp_path: Path
) -> None:
    aggregate.main()
    assert len(posted) == 1
    call = posted[0]
    assert call["verdict"] == "approve"
    assert call["comment_only"] is False
    assert call["unreviewed_majors"] == 0
    assert call["comment"].startswith(aggregate.REVIEW_MARKER)
    n = len(aggregate.REVIEWERS)
    assert headline(call["comment"]) == (
        f"**Result: [OK] Approved | {n}/{n} reviewers | carried over from"
        f" {ORIGIN[:12]}** -- {n}/{n} LLM responses on {ORIGIN[:12]} -- carried"
        " over, no LLM review ran on this head"
    )
    for fact in (
        ORIGIN,
        DIFF,
        CONFIG,
        "No reviewer ran on this head",
        "did not check the record against the origin head's own review",
    ):
        assert fact in call["comment"]
    # The roster is emitted as on every green path: nobody responded here.
    outputs = read_outputs(tmp_path / "outputs")
    assert outputs["reviewers_responded_count"] == "0"
    assert outputs["folded_findings_count"] == "0"
    assert json.loads(outputs["reviewer_roster"])["missing"] == dict.fromkeys(
        aggregate.REVIEWERS, "skipped (carried over)"
    )


def test_the_carried_result_is_version_3_with_the_records_facts(
    posted: list[dict[str, Any]], tmp_path: Path
) -> None:
    aggregate.main()
    assert read_result(tmp_path) == {
        "version": 3,
        "target_repo": "target/repository",
        "pr_number": "42",
        "head_sha": HEAD,
        "verdict": "approve",
        "reason": "carried_over",
        "expected": list(aggregate.REVIEWERS),
        "responded": list(aggregate.REVIEWERS),
        "partial": [],
        "unreviewed_majors": 0,
        "policy_skipped": False,
        "posted": True,
        "quota_unavailable": [],
        "diff_id": DIFF,
        "config_id": CONFIG,
        "carried_from": ORIGIN,
    }


def test_a_quota_exempt_origin_keeps_its_fraction_and_segment(
    posted: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    roster = ["claude", "codex", "gemini", "copilot"]
    monkeypatch.setattr(aggregate, "REVIEWERS", {name: "" for name in roster})
    monkeypatch.setenv(
        "CARRY_OVER_FROM",
        json.dumps(
            record(
                expected=roster,
                responded=roster[:3],
                quota_unavailable=["copilot"],
            )
        ),
    )
    aggregate.main()
    assert headline(posted[0]["comment"]).startswith(
        "**Result: [OK] Approved | 3/4 reviewers | quota-exempt: copilot"
        f" | carried over from {ORIGIN[:12]}** -- 3/4 LLM responses"
    )
    result = read_result(tmp_path)
    assert result["responded"] == roster[:3]
    assert result["quota_unavailable"] == ["copilot"]
    assert result["partial"] == ["copilot"]


@pytest.mark.parametrize(
    "change",
    [
        {"CARRIED_FROM": "4" * 40},
        {"DIFF_ID": "5" * 40},
        {"DIFF_ID": ""},
        {"CONFIG_ID": "6" * 64},
        {"CARRY_OVER_FROM": "not json"},
        {"CARRY_OVER_FROM": json.dumps(record(expected=["claude", "codex"]))},
    ],
    ids=["origin", "diff-id", "no-diff-id", "config-id", "malformed", "roster"],
)
def test_a_record_that_disagrees_with_the_run_posts_nothing(
    posted: list[dict[str, Any]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, str],
) -> None:
    for key, value in change.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit) as exc:
        aggregate.main()
    assert exc.value.code == 1
    assert posted == []
    result = read_result(tmp_path)
    assert result["reason"] == "aggregate_failed"
    assert result["posted"] is False
    assert result["carried_from"] == ""


def test_formal_reviews_off_posts_nothing(
    posted: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALLOW_AUTO_APPROVE", "false")
    with pytest.raises(SystemExit) as exc:
        aggregate.main()
    assert exc.value.code == 1
    assert posted == []
    assert read_result(tmp_path)["verdict"] == "none"


def test_a_superseded_head_still_posts_nothing(
    posted: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(aggregate, "_head_is_stale", lambda: True)
    with pytest.raises(SystemExit):
        aggregate.main()
    assert posted == []
    assert read_result(tmp_path)["reason"] == "head_superseded"


@pytest.mark.parametrize(
    ("diff_id", "config_id", "expected"),
    [
        (DIFF, CONFIG, (DIFF, CONFIG)),
        ("", "", ("", "")),
        ("G" * 40, "3" * 63, ("", "")),
        (DIFF + "\nx=y", CONFIG, ("", CONFIG)),
    ],
    ids=["known", "unknown", "malformed", "injected"],
)
def test_every_path_reports_this_heads_ids(
    posted: list[dict[str, Any]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diff_id: str,
    config_id: str,
    expected: tuple[str, str],
) -> None:
    # The size-skip path: an early exit, not the carried one.
    monkeypatch.delenv("CARRIED_FROM")
    monkeypatch.setenv("SIZE_SKIPPED", "true")
    monkeypatch.setenv("SIZE_TOTAL", "3001")
    monkeypatch.setenv("SIZE_LIMIT", "3000")
    monkeypatch.setenv("DIFF_ID", diff_id)
    monkeypatch.setenv("CONFIG_ID", config_id)
    with pytest.raises(SystemExit):
        aggregate.main()
    result = read_result(tmp_path)
    assert result["version"] == 3
    assert (result["diff_id"], result["config_id"]) == expected
    assert result["carried_from"] == ""


def test_the_carried_headline_is_one_the_merge_gate_reads() -> None:
    """The gate's Result regex, as headline_roster in SKILL.md spells it.

    gate_headline_drill.sh runs the real function on this shape; this pins
    the producer side to it.
    """
    candidate = aggregate.parse_candidate(
        json.dumps(
            record(
                expected=["claude", "codex", "gemini", "copilot"],
                responded=["claude", "codex", "gemini"],
                quota_unavailable=["copilot"],
            )
        )
    )
    assert candidate is not None
    line = headline(aggregate.format_carried_summary(candidate, DIFF, CONFIG))
    result_re = re.compile(
        r"^\*\*Result: \[(OK|!)\] Approved( with ([0-9]+) unreviewed major"
        r" issue\(s\))?( \|[^*]*)?\*\* -- "
    )
    assert result_re.match(line)
    assert re.search(r"([0-9]+)/([0-9]+) LLM responses", line)
