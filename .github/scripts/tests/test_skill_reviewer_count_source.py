"""Step 8 names where the reviewer count is configured, not a count (AT-3840).

The skill's step 8 used to say the count came from "the runner's selected
orchestrator" and that Claude, Codex and Gemini were "three reviewers". The
runner reads its roster from its repository variable ``REVIEWERS``, which
held four reviewers on 2026-12-02, and a direct caller reads its
``reviewers`` input. The value changes without a commit here, so the step
names the source and no number.
"""

from __future__ import annotations

from tests_support import SKILL

_STEP_8 = "**Know the review name and distinct reviewer count"


def _step_8() -> str:
    lines = [
        ln
        for ln in SKILL.read_text(encoding="utf-8").splitlines()
        if ln.startswith(_STEP_8)
    ]
    assert len(lines) == 1, lines
    return lines[0]


def test_step_8_names_the_reviewer_count_sources() -> None:
    """The runner variable and the direct caller's input are both named."""
    line = _step_8()
    assert "`REVIEWERS`" in line
    assert "`reviewers` input" in line


def test_step_8_states_no_reviewer_count() -> None:
    """No fixed roster size, and not the orchestrator as the runner's source."""
    line = _step_8()
    assert "three reviewers" not in line
    assert "the runner's selected orchestrator" not in line
