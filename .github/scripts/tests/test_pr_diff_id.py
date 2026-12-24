"""The diff id extract_pr_diff.sh writes for carry-over (AT-4820), on real git.

Each case builds a repository, moves the base and the PR the way GitHub
would, and runs extract_pr_diff.sh as prepare does, with DIFF_ID_OUT set,
then reads the id back the way carry_over.py does. What the owner's
decision rests on is observed here rather than asserted: a base change to a
file the PR does not touch keeps the id, so the approval carries, whether the
branch is updated by a merge or a rebase; a base change anywhere in a file
the PR touches (under a mode-only change or a pure rename too), the same
edit made at another place with identical surrounding lines, a mode, a
binary blob or a trailing space changes it, so the head is reviewed. An empty diff, and a merged PR, give no id.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
from tests_support import _GIT_ENV, _commit, _git

import carry_over

SCRIPT = Path(__file__).resolve().parent.parent / "extract_pr_diff.sh"
LINES = [f"line {n}\n" for n in range(1, 41)]
CHANGED_LINE = 20


def _content(lines: list[str]) -> str:
    return "".join(lines)


def _with(index: int, text: str, lines: list[str] | None = None) -> list[str]:
    copy = list(lines or LINES)
    copy[index - 1] = text
    return copy


@dataclass
class Repo:
    upstream: Path
    work: Path
    head: str

    def branch(self, name: str, start: str) -> None:
        _git(self.upstream, "checkout", "-q", "-B", name, start)

    def move_main(self, files: dict[str, str]) -> str:
        _git(self.upstream, "checkout", "-q", "main")
        return _commit(self.upstream, "base moves", files)

    def diff_id(self, head: str, *, merged: str = "") -> str:
        _git(self.work, "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
        out = self.work.parent / "diff-id"
        out.unlink(missing_ok=True)
        env = dict(_GIT_ENV)
        env.update(
            BASE_REF="main",
            HEAD_SHA=head,
            PR_NUMBER="1",
            GITHUB_REPOSITORY="owner/repo",
            PR_MERGED="true" if merged else "false",
            MERGE_COMMIT_SHA=merged,
            DIFF_ID_OUT=str(out),
        )
        subprocess.run(
            ["bash", str(SCRIPT)],
            cwd=self.work,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        # carry_over.py's own reader: an absent or malformed file is "".
        return carry_over._read_diff_id(str(out))

    def review_diff(self, head: str) -> str:
        return _git(self.work, "diff", f"origin/main...{head}")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "main")
    _commit(upstream, "base", {"f.txt": _content(LINES)})
    _git(upstream, "checkout", "-q", "-b", "feature")
    head = _commit(
        upstream, "pr", {"f.txt": _content(_with(CHANGED_LINE, "changed 20\n"))}
    )
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(upstream), str(work))
    return Repo(upstream=upstream, work=work, head=head)


def _merge_main_into(repo: Repo, branch: str) -> str:
    _git(repo.upstream, "checkout", "-q", branch)
    _git(repo.upstream, "merge", "-q", "--no-edit", "main")
    return _git(repo.upstream, "rev-parse", "HEAD")


def _rebase_onto_main(repo: Repo, branch: str) -> str:
    _git(repo.upstream, "checkout", "-q", branch)
    _git(repo.upstream, "rebase", "-q", "main")
    return _git(repo.upstream, "rev-parse", "HEAD")


def test_an_open_pr_gets_an_id(repo: Repo) -> None:
    assert carry_over.is_diff_id(repo.diff_id(repo.head))


def test_a_base_change_elsewhere_keeps_the_id_merge_and_rebase_alike(
    repo: Repo,
) -> None:
    before = repo.diff_id(repo.head)
    repo.move_main({"other.txt": "merged from another PR\n"})
    repo.branch("merged", repo.head)
    merged = _merge_main_into(repo, "merged")
    repo.branch("rebased", repo.head)
    rebased = _rebase_onto_main(repo, "rebased")
    assert merged != rebased != repo.head
    assert repo.diff_id(merged) == before
    assert repo.diff_id(rebased) == before


def test_a_base_change_anywhere_in_a_touched_file_changes_the_id(
    repo: Repo,
) -> None:
    # Far outside the three context lines: the id covers the whole touched
    # file, so a shift alone is enough to review the head again.
    before = repo.diff_id(repo.head)
    shifted = [f"top {n}\n" for n in range(5)] + LINES
    repo.move_main({"f.txt": _content(shifted)})
    repo.branch("rebased", repo.head)
    after = repo.diff_id(_rebase_onto_main(repo, "rebased"))
    assert after
    assert after != before


def test_the_same_edit_at_another_place_changes_the_id(tmp_path: Path) -> None:
    # Two blocks whose surrounding lines are identical: with three lines of
    # context their diffs differ only in the hunk header, which a patch id
    # drops (codex, PR 337). Editing the second block instead of the first
    # must not reuse the first one's approval.
    block = ["same\n"] * 4 + ["flag = off\n"] + ["same\n"] * 4 + ["\n"]
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "main")
    _commit(upstream, "base", {"f.txt": _content(block * 2)})
    heads = []
    for index in (5, 15):
        _git(upstream, "checkout", "-q", "-B", f"edit-{index}", "main")
        lines = block * 2
        lines[index - 1] = "flag = on\n"
        heads.append(_commit(upstream, "pr", {"f.txt": _content(lines)}))
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(upstream), str(work))
    ids = [
        Repo(upstream=upstream, work=work, head=head).diff_id(head) for head in heads
    ]
    assert all(ids)
    assert ids[0] != ids[1]


def test_a_base_change_in_the_context_lines_changes_the_id(repo: Repo) -> None:
    before = repo.diff_id(repo.head)
    # Line 18 is one of the three context lines above the PR's line 20.
    repo.move_main({"f.txt": _content(_with(CHANGED_LINE - 2, "context moved\n"))})
    repo.branch("merged", repo.head)
    after = repo.diff_id(_merge_main_into(repo, "merged"))
    assert after
    assert after != before


def test_a_mode_change_changes_the_id(repo: Repo) -> None:
    before = repo.diff_id(repo.head)
    repo.branch("feature", repo.head)
    _git(repo.upstream, "update-index", "--chmod=+x", "f.txt")
    _git(repo.upstream, "commit", "-q", "-m", "mode")
    after = repo.diff_id(_git(repo.upstream, "rev-parse", "HEAD"))
    assert after
    assert after != before


@pytest.mark.parametrize("change", ["mode", "rename"])
def test_a_base_change_under_a_hunkless_change_changes_the_id(
    tmp_path: Path, change: str
) -> None:
    # A mode-only change or a pure rename has no content hunk, so no amount
    # of diff context shows the file's contents (codex, PR 337 round 5). A
    # base edit to that file must still review the head again.
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "main")
    _commit(upstream, "base", {"f.txt": _content(LINES), "keep.txt": "keep\n"})
    _git(upstream, "checkout", "-q", "-b", "feature")
    if change == "mode":
        (upstream / "f.txt").chmod(0o755)
        _git(upstream, "update-index", "--chmod=+x", "f.txt")
    else:
        _git(upstream, "mv", "f.txt", "g.txt")
    _git(upstream, "commit", "-q", "-m", change)
    head = _git(upstream, "rev-parse", "HEAD")
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(upstream), str(work))
    repo = Repo(upstream=upstream, work=work, head=head)
    before = repo.diff_id(head)
    repo.move_main({"f.txt": _content(_with(1, "base edit\n"))})
    repo.branch("merged", head)
    after = repo.diff_id(_merge_main_into(repo, "merged"))
    assert before
    assert after
    assert after != before


def test_a_binary_content_change_changes_the_id(repo: Repo) -> None:
    repo.branch("feature", repo.head)
    blob = repo.upstream / "blob.bin"
    blob.write_bytes(b"\x00\x01\x02binary one")
    _git(repo.upstream, "add", "blob.bin")
    _git(repo.upstream, "commit", "-q", "-m", "binary")
    first = repo.diff_id(_git(repo.upstream, "rev-parse", "HEAD"))
    blob.write_bytes(b"\x00\x01\x02binary two")
    _git(repo.upstream, "commit", "-q", "-am", "binary again")
    second = repo.diff_id(_git(repo.upstream, "rev-parse", "HEAD"))
    assert first
    assert second
    assert first != second


def test_a_trailing_space_changes_the_id(repo: Repo) -> None:
    before = repo.diff_id(repo.head)
    repo.branch("feature", repo.head)
    after_head = _commit(
        repo.upstream,
        "space",
        {"f.txt": _content(_with(CHANGED_LINE, "changed 20 \n"))},
    )
    after = repo.diff_id(after_head)
    assert after
    assert after != before


def test_an_empty_diff_has_no_id(repo: Repo) -> None:
    base = _git(repo.upstream, "rev-parse", "main")
    assert repo.diff_id(base) == ""


def test_a_merged_pr_has_no_id(repo: Repo) -> None:
    _git(repo.upstream, "checkout", "-q", "main")
    _git(repo.upstream, "merge", "-q", "--no-ff", "-m", "merge", "feature")
    merge = _git(repo.upstream, "rev-parse", "HEAD")
    assert repo.diff_id(repo.head, merged=merge) == ""


def _files_outside_git(root: Path) -> dict[Path, tuple[int, bytes]]:
    return {
        path: (path.stat().st_mtime_ns, path.read_bytes())
        for path in root.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(root).parts
    }


def test_no_id_is_written_unless_asked(repo: Repo, tmp_path: Path) -> None:
    # The id this head gets when asked, so the unasked run is checked for it
    # wherever it would land, not at one path the script never chose.
    expected = repo.diff_id(repo.head)
    assert expected
    (tmp_path / "diff-id").unlink()
    before = _files_outside_git(tmp_path)
    env = dict(_GIT_ENV)
    env.update(
        BASE_REF="main",
        HEAD_SHA=repo.head,
        PR_NUMBER="1",
        GITHUB_REPOSITORY="owner/repo",
    )
    subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=repo.work,
        env=env,
        capture_output=True,
        timeout=60,
        check=True,
    )
    written = {
        path: data
        for path, data in _files_outside_git(tmp_path).items()
        if before.get(path) != data
    }
    assert written  # the run itself wrote pr.diff, so the scan saw its output
    assert not [
        path for path, (_, data) in written.items() if expected.encode() in data
    ]
