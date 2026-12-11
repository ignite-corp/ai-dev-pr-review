"""Hold the three fleet mints to dedicated scopes without live credentials."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

GITHUB_DIR = Path(__file__).resolve().parents[2]
ACTION_NAME = "./.github/actions/fleet-token-repositories"
ACTION = GITHUB_DIR / "actions/fleet-token-repositories/action.yml"
SCOPED_REPOS = "${{ steps.app-repositories.outputs.repositories }}"
RULESET_SECRET = "${{ secrets.RULESET_CONFIG }}"
requires_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")


def run_scope(
    tmp_path: Path, config: str, extras: str = ""
) -> tuple[subprocess.CompletedProcess[str], str]:
    output = tmp_path / "github-output"
    action = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    run = action["runs"]["steps"][0]["run"]
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", run],
        env={
            **os.environ,
            "RULESET_CONFIG": config,
            "ADDITIONAL_REPOSITORIES": extras,
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result, output.read_text(encoding="utf-8") if output.exists() else ""


@requires_jq
def test_scope_masks_names_and_joined_output_without_printing_config(tmp_path: Path):
    config = json.dumps({"tracked-two": {"ruleset": "body-marker"}, "tracked-one": {}})
    result, output = run_scope(tmp_path, config)

    assert result.returncode == 0, result.stderr
    assert output == "repositories=tracked-one,tracked-two\n"
    assert result.stdout.splitlines() == [
        "::add-mask::tracked-one",
        "::add-mask::tracked-two",
        "::add-mask::tracked-one,tracked-two",
    ]
    assert "body-marker" not in result.stderr


@requires_jq
def test_scope_includes_dependencies_without_duplicate_repositories(tmp_path: Path):
    result, output = run_scope(
        tmp_path, '{"Consumer":{},"base":{}}', "Base,private-runner"
    )

    assert result.returncode == 0, result.stderr
    assert output == "repositories=base,consumer,private-runner\n"
    assert result.stdout.splitlines() == [
        "::add-mask::Consumer",
        "::add-mask::base",
        "::add-mask::consumer",
        "::add-mask::base,consumer,private-runner",
    ]


@requires_jq
@pytest.mark.parametrize(
    ("config", "extras"),
    [
        ("", ""),
        ("body-marker", ""),
        ("{}", "base"),
        ("[]", ""),
        ('{"ok":{}} {"also-valid":{}}', ""),
        ('{"ok":{},"org/body-marker":{}}', ""),
        ('{"body-marker,other":{}}', ""),
        ('{"body-marker\\n":{}}', ""),
        ('{"..":{}}', ""),
        ('{"ok":{}}', "org/body-marker"),
        (json.dumps({f"repo-{i}": {} for i in range(500)}), "runner"),
    ],
)
def test_invalid_scope_never_emits_a_token_input(
    tmp_path: Path, config: str, extras: str
):
    result, output = run_scope(tmp_path, config, extras)

    assert result.returncode != 0
    assert output == ""
    assert result.stdout == (
        "::error::Cannot derive a valid fleet token scope from RULESET_CONFIG "
        "and additional-repositories\n"
    )
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("workflow", "job", "permissions", "extras"),
    [
        ("ruleset-sync", "sync", {"permission-administration": "write"}, None),
        (
            "ruleset-audit",
            "audit",
            {"permission-administration": "write", "permission-contents": "read"},
            None,
        ),
        (
            "consumer-health",
            "health",
            {
                "permission-actions": "read",
                "permission-checks": "read",
                "permission-contents": "read",
                "permission-dependabot-secrets": "read",
                "permission-organization-dependabot-secrets": "read",
                "permission-organization-secrets": "read",
                "permission-pull-requests": "read",
                "permission-secrets": "read",
            },
            "ai-dev-pr-review,ai-dev-pr-review-runner",
        ),
    ],
)
def test_mint_uses_only_job_specific_repositories_and_permissions(
    workflow: str, job: str, permissions: dict[str, str], extras: str | None
):
    path = GITHUB_DIR / "workflows" / f"{workflow}.yml"
    steps = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"][job]["steps"]
    checkout = next(
        i for i, step in enumerate(steps) if "actions/checkout@" in step.get("uses", "")
    )
    scope = next(
        i for i, step in enumerate(steps) if step.get("id") == "app-repositories"
    )
    mint = next(i for i, step in enumerate(steps) if step.get("id") == "app-token")

    assert checkout < scope < mint
    assert steps[scope]["uses"] == ACTION_NAME
    assert steps[scope]["env"]["RULESET_CONFIG"] == RULESET_SECRET
    assert steps[scope].get("with", {}).get("additional-repositories") == extras
    assert steps[mint]["with"]["owner"] == "ignite-corp"
    assert steps[mint]["with"]["repositories"] == SCOPED_REPOS
    assert {
        key: value
        for key, value in steps[mint]["with"].items()
        if key.startswith("permission-")
    } == permissions
