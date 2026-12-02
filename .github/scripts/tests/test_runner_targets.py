"""runner_targets.py answers what the runner's allowlist job answers (AT-3980).

CASES is one input table: a target list, the repository asked about, and
what the runner's ``review.yml`` allowlist step does with that pair -- reviews
it with a prompt directory, refuses it as not listed (None), or refuses every
dispatch because the list is malformed (MALFORMED). The rows were run
through the runner's own bash step (runner b9a01a5, lines 54-126) when they
were written; the runner is private, so the step is not copied here.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from runner_targets import (
    EXIT_ANSWERED,
    EXIT_MALFORMED,
    NOT_A_TARGET,
    MalformedTargetsError,
    parse,
    prompt_directory,
)

SCRIPT = Path(__file__).resolve().parents[1] / "runner_targets.py"
MALFORMED = object()

CASES: list[tuple[str, str, str, object]] = [
    ("exact", "acme/app .github/prompts\n", "acme/app", ".github/prompts"),
    ("wildcard", "acme/* .github/prompts\n", "acme/app", ".github/prompts"),
    ("other-owner", "acme/* .github/prompts\n", "other/app", None),
    ("other-name", "acme/app .github/prompts\n", "acme/other", None),
    ("empty-file", "", "acme/app", None),
    (
        "exact-beats-earlier-wildcard",
        "acme/* .github/prompts\nacme/app .prompts\n",
        "acme/app",
        ".prompts",
    ),
    (
        "first-exact-wins",
        "acme/app .prompts\nacme/app .github/prompts\n",
        "acme/app",
        ".prompts",
    ),
    (
        "first-wildcard-wins",
        "acme/* .prompts\nacme/* .github/prompts\n",
        "acme/app",
        ".prompts",
    ),
    ("case-insensitive", "ACME/App .github/prompts\n", "acme/APP", ".github/prompts"),
    ("case-wildcard", "Acme/* .prompts\n", "acme/app", ".prompts"),
    (
        "comments-and-blanks",
        "# header\n\n   \n\tacme/app .prompts  # trailing\n",
        "acme/app",
        ".prompts",
    ),
    ("tabs", "acme/app\t.prompts\n", "acme/app", ".prompts"),
    ("no-final-newline", "acme/app .prompts", "acme/app", ".prompts"),
    ("third-field", "acme/app .prompts extra\n", "acme/app", MALFORMED),
    ("missing-directory", "acme/app\n", "acme/app", MALFORMED),
    ("other-directory", "acme/app prompts\n", "acme/app", MALFORMED),
    ("absolute-directory", "acme/app /.github/prompts\n", "acme/app", MALFORMED),
    ("wildcard-owner", "*/* .prompts\n", "acme/app", MALFORMED),
    ("bare-star", "* .prompts\n", "acme/app", MALFORMED),
    ("name-pattern", "acme/app-* .prompts\n", "acme/app-x", MALFORMED),
    ("no-slash", "acme .prompts\n", "acme/app", MALFORMED),
    ("dot-name", "acme/. .prompts\n", "acme/app", MALFORMED),
    ("dotdot-name", "acme/.. .prompts\n", "acme/app", MALFORMED),
    ("nested-path", "acme/app/x .prompts\n", "acme/app", MALFORMED),
    ("carriage-return", "acme/app .prompts\r\n", "acme/app", MALFORMED),
    (
        "bad-record-after-match",
        "acme/app .prompts\nbad record here\n",
        "acme/app",
        MALFORMED,
    ),
    (
        "bad-record-for-other-owner",
        "acme/app .prompts\nother/x elsewhere\n",
        "acme/app",
        MALFORMED,
    ),
]


@pytest.mark.parametrize(
    ("text", "repo", "expected"),
    [case[1:] for case in CASES],
    ids=[case[0] for case in CASES],
)
def test_matches_the_runner_allowlist(text: str, repo: str, expected: object) -> None:
    if expected is MALFORMED:
        with pytest.raises(MalformedTargetsError):
            parse(text)
    else:
        assert prompt_directory(parse(text), repo) == expected


def _run(tmp_path: Path, text: str, *args: str) -> subprocess.CompletedProcess[str]:
    targets = tmp_path / "review-targets.txt"
    targets.write_text(text, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--targets", str(targets), *args],
        capture_output=True,
        text=True,
        check=False,
    )


class TestCli:
    def test_a_target_prints_its_prompt_directory(self, tmp_path: Path) -> None:
        result = _run(tmp_path, "acme/* .prompts\n", "--repo", "acme/app")
        assert result.returncode == EXIT_ANSWERED
        assert result.stdout == ".prompts\n"

    def test_a_non_target_prints_the_placeholder(self, tmp_path: Path) -> None:
        result = _run(tmp_path, "acme/* .prompts\n", "--repo", "other/app")
        assert result.returncode == EXIT_ANSWERED
        assert result.stdout == f"{NOT_A_TARGET}\n"

    def test_validation_alone_prints_nothing(self, tmp_path: Path) -> None:
        result = _run(tmp_path, "acme/* .prompts\n")
        assert result.returncode == EXIT_ANSWERED
        assert result.stdout == ""

    def test_a_malformed_file_names_no_record(self, tmp_path: Path) -> None:
        secret_name = "private-owner/secret-repo-name"
        result = _run(tmp_path, f"{secret_name} nowhere\n", "--repo", "private-owner/x")
        assert result.returncode == EXIT_MALFORMED
        assert result.stdout == ""
        assert "secret-repo-name" not in result.stderr
        assert "private-owner" not in result.stderr

    def test_undecodable_bytes_are_malformed_not_a_crash(self, tmp_path: Path) -> None:
        targets = tmp_path / "review-targets.txt"
        targets.write_bytes(b"acme/\xff .prompts\n")
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--targets", str(targets)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == EXIT_MALFORMED

    def test_an_unreadable_file_is_no_answer(self, tmp_path: Path) -> None:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--targets", str(tmp_path / "absent")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode not in (EXIT_ANSWERED, EXIT_MALFORMED)
