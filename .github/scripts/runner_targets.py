#!/usr/bin/env python3
"""Read the LENS runner's target list the way the runner reads it (AT-3980).

consumer-health.yml must tell a repository the runner reviews -- one with no
review workflow of its own, on purpose -- from one that lost its workflow.
The runner decides which repositories it reviews from
``.github/review-targets.txt``, in the ``allowlist`` job of its
``review.yml`` (lines 54-126, identical at runner b9a01a5 and ee3736c). This
module applies the same rules, so consumer-health agrees with the runner
about what is a target:

- a record is ``owner/name prompt-directory`` or ``owner/* prompt-directory``;
  text from the first ``#`` on is a comment, blank lines are skipped, and
  fields are separated by spaces or tabs;
- the prompt directory is ``.github/prompts`` or ``.prompts``;
- any record that is not exactly that -- a third field, a wildcard owner, a
  repository-name pattern, a dot-only name, another directory -- refuses the
  whole file, because the runner then refuses every dispatch;
- names compare case-insensitively, the first exact record wins, and an
  exact record beats an owner wildcard regardless of line order.

It answers one question only: is this repository a target, and if so, which
prompt directory does its record name. Nothing it prints names a repository
or a record: the list lives in a private repository and consumer-health's
logs are public.

usage: runner_targets.py --targets FILE [--repo OWNER/NAME]

Without ``--repo`` it validates the file. With it, it prints the prompt
directory when the repository is a target and ``-`` when it is not. Exit 0
on an answer, 3 when the file is malformed, and anything else (argparse's 2,
CPython's 1 on a crash) when no answer was reached -- a check not performed,
never a verdict.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

EXIT_ANSWERED = 0
EXIT_MALFORMED = 3
NOT_A_TARGET = "-"

PROMPT_DIRECTORIES = (".github/prompts", ".prompts")
WILDCARD_NAME = "*"
_RECORD = re.compile(r"[A-Za-z0-9-]+/(\*|[A-Za-z0-9._-]+)")
# bash `read` splits on IFS, whose default is space, tab and newline; a
# carriage return is not in it and stays part of the field.
_FIELD_SEPARATOR = re.compile(r"[ \t]+")


class MalformedTargetsError(ValueError):
    """The file holds a record the runner refuses, so it reviews nothing."""


@dataclass(frozen=True)
class Record:
    owner: str
    name: str
    directory: str


def parse(text: str) -> list[Record]:
    """Every record in ``text``, in order; MalformedTargetsError on any bad one."""
    records: list[Record] = []
    for raw in text.split("\n"):
        fields = [f for f in _FIELD_SEPARATOR.split(raw.partition("#")[0]) if f]
        if not fields:
            continue
        repository = fields[0]
        directory = fields[1] if len(fields) > 1 else ""
        owner, _, name = repository.partition("/")
        if (
            # The runner's own wildcard-owner refusal, kept beside the record
            # pattern it overlaps so the two rules read as the runner's do.
            "*" in owner
            or not _RECORD.fullmatch(repository)
            or name in (".", "..")
            or len(fields) > 2
            or directory not in PROMPT_DIRECTORIES
        ):
            raise MalformedTargetsError("malformed record")
        records.append(Record(owner, name, directory))
    return records


def prompt_directory(records: Sequence[Record], repo: str) -> str | None:
    """The prompt directory for ``repo`` (owner/name), or None if not a target."""
    owner, _, name = repo.lower().partition("/")
    wildcard: str | None = None
    for record in records:
        if record.owner.lower() != owner:
            continue
        if record.name.lower() == name:
            return record.directory
        if record.name == WILDCARD_NAME and wildcard is None:
            wildcard = record.directory
    return wildcard


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--targets", required=True, type=Path)
    parser.add_argument("--repo", help="owner/name to look up")
    args = parser.parse_args(argv)
    text = args.targets.read_bytes().decode("utf-8", errors="surrogateescape")
    try:
        records = parse(text)
    except MalformedTargetsError:
        print("runner target list has a malformed record", file=sys.stderr)
        return EXIT_MALFORMED
    if args.repo is not None:
        print(prompt_directory(records, args.repo) or NOT_A_TARGET)
    return EXIT_ANSWERED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
