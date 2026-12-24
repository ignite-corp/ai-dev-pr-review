# Claude Auth & Review Operations Runbook

Durable, reusable operating lessons for the AI review fleet. Keep tight.

## Auth model - the SSOT composite

The Claude review step lives in one shared composite action,
`.github/actions/claude-review`, consumed by `base-ai-review-single.yml`. It is
the single source of truth for:

- **OAuth-preferred auth ternary** - the composite passes
  `anthropic_api_key: ${{ inputs.claude_code_oauth_token == '' && inputs.anthropic_api_key || '' }}`.
  When an OAuth token is present, an empty API key is passed (subscription is
  used); when absent, the API key is the fallback.
- **claude-code-action SHA pin** - a full-length commit SHA (currently
  `d535f517...` = v1.0.266), not a floating tag. Its lockfiles select Agent SDK
  0.3.316 and its default installer selects CLI 2.1.316; verify the installed
  pair when comparing runtime behavior.
- **Model wiring** - `--model ${{ inputs.model }}`.
- **`api_timeout_ms` (default 600000)** - applied to BOTH `API_TIMEOUT_MS` (the
  per-request cap) and `CLAUDE_STREAM_IDLE_TIMEOUT_MS`. The CLI's byte-level
  stream-idle watchdog defaults to **180 s on direct Anthropic API
  connections** and aborts slow billed-API reviews; 600000 matches the
  **default** of the caller step's cap (`claude-timeout-minutes`, default 10,
  a `workflow_call` input since AT-2876). It is a per-request and stream-idle
  cap, not a total budget, so it does not move when a caller raises the step
  cap -- this repo's own `self-review.yml` passes 20 and keeps 600000.
  (AT-1499 auth ternary + composite; AT-1601 timeout; AT-2876 step cap input.)

## API <-> subscription toggle (per repo)

The org `CLAUDE_CODE_OAUTH_TOKEN` variable has **private** visibility.

- **Put a repo on the billed API**: set an **EMPTY** repo-level
  `CLAUDE_CODE_OAUTH_TOKEN`. Repo-level overrides org -> empty -> the composite
  ternary falls back to `ANTHROPIC_API_KEY`.
- **Restore subscription**: delete the empty repo-level variable so the org
  value applies again.
- **Requirements for the API path to work**: the repo must be in the
  `ANTHROPIC_API_KEY` selected list AND the key must be ENABLED at the
  Anthropic console.
- **CLI precedence trap**: `ANTHROPIC_API_KEY` outranks the OAuth token in the
  CLI. Passing BOTH credentials silently bills the API. That is exactly why the
  composite passes the ternary (one or the other), never both.

## Same-run API retry and exclusion (AT-3714)

The org-var switch below reaches only the next review. On
ai-dev-infra-common#1237 (run 45408958654, 2026-11-24) the OAuth attempt hit
its usage limit, the switch set `CLAUDE_FORCE_API` a second later, and the
round still ended 2/3. So the `claude-review` composite now follows the
quota chain inside the run, subscription, then API key, then exclusion:

- When the OAuth attempt fails and `switch_claude_auth.py classify oauth`
  finds the usage-limit signature on its execution log, the composite runs
  the same pinned action once more with `ANTHROPIC_API_KEY` alone. The
  OAuth log is copied out first, because the retry overwrites the action's
  log, and the org-var switch scans that copy. The original is then removed,
  so a retry that writes no log of its own leaves nothing at that path.
- The attempt that used the key is classified by `classify api`, on that
  attempt's own log only, never the OAuth one. It counts
  as out of quota only on an error text starting with a prefix in
  `API_LIMIT_ERROR_PREFIXES`, together with the structured limit signal.
  That list is empty: no API-key exhaustion has been measured in this
  fleet, so an API attempt that fails stays a failure (owner's decision,
  2026-11-25 KST, recorded on AT-3714). Add a prefix only from a measured run.
- The composite's `failure_code` is `included_quota_unavailable` when the
  subscription ran out with no API key to retry on, or when the key ran out
  too. The caller publishes it as `claude_failure`, and the aggregate lists
  Claude in `review_result.quota_unavailable` and in the headline's
  `quota-exempt` segment. The round then passes on the approval quorum,
  ceil(N/2)+1 of N >= 3, as Copilot's does. Any other failure stays a
  failure.
- The retry runs inside the caller's one Claude step cap
  (`claude-timeout-minutes`, default 10). The OAuth limit failure measured
  on #1237 took 455 ms, so the retry keeps nearly the whole cap. A retry cut
  by the cap is a failure, never an exemption: `api-limit` carries no status
  function, so a cut skips it and `API_LIMITED` stays empty; a retry ran only
  because a key exists, so `OAUTH_LIMITED` alone never yields the code; and
  a retry that ends in failure is excluded only on a measured API limit, of
  which there are none. Whether the `always()` `failure-code` step itself
  runs after a cut has not been measured, and nothing here depends on it.
  The publish step's `STEP_OUTCOME` check is defence in depth, not the
  safeguard: the caller's step can report success on a cut (run
  38819148513).

## Usage-limit auto switch (org vars)

On a subscription usage limit, `switch_claude_auth.py detect-and-switch` (the
post-step of the Claude review) sets the ignite-corp org vars
`CLAUDE_FORCE_API=true` and `CLAUDE_FORCE_API_UNTIL=<reset epoch>`. Since
AT-3439 these follow the Codex rules (`codex_review_auth.py`):

- **Earliest reset wins**: an existing future `CLAUDE_FORCE_API_UNTIL`
  combines as `min(existing, new)`; an expired one, or one that is not an
  epoch, is replaced. A hand-set far value therefore gives way to the first
  detected reset. An epoch is 1-18 ASCII digits after surrounding
  whitespace; the review step and the script use that one definition.
- **Expiry is authoritative at review start**: `Resolve Claude auth path` in
  `base-ai-review-single.yml` passes `force_api=false` once
  `CLAUDE_FORCE_API_UNTIL` has passed (or is not an epoch), so the first
  review after the reset uses OAuth without waiting for the hourly
  restore.
- **Manual pin**: `CLAUDE_FORCE_API=true` with no `CLAUDE_FORCE_API_UNTIL`
  keeps forcing the API path, and the restore leaves it alone. Delete the var to
  undo it. The automation does not leave this state behind: detection leaves
  `CLAUDE_FORCE_API` unchanged when it cannot write `CLAUDE_FORCE_API_UNTIL`,
  and the restore clears a flag a detection re-set while it was deleting.
- **Restore re-reads**: the restore re-reads `CLAUDE_FORCE_API_UNTIL` before
  each delete and stops if a review renewed the window in the meantime,
  putting `CLAUDE_FORCE_API` back when the renewed window is in the future.
- **Far value is cleared** (AT-3469): no Claude limit window is longer than
  7 days, so detection never writes a reset further out than that. The
  hourly restore treats a `CLAUDE_FORCE_API_UNTIL` more than 7 days ahead
  (exactly 7 days is still kept) like one that is not an epoch: it logs a
  warning and deletes both vars, through the same re-read. A deliberate
  long pin is the manual pin above, `CLAUDE_FORCE_API=true` with no
  `CLAUDE_FORCE_API_UNTIL`, never a far UNTIL.
- **The hourly restore and early restore on a reset** (AT-3851):
  `reviewer-quota-check.yml`, a reusable workflow that the runner's
  `quota-check.yml` (ai-dev-pr-review-runner#34, merged as `b9a01a5` on
  2026-11-30, pinning v1.31.0) calls hourly, is the only restore; it
  replaced the `claude-auth-restore.yml` cron. A window that has passed is restored
  without a probe. While a window is open it sends one minimal request on
  `CLAUDE_CODE_OAUTH_TOKEN` and restores at once when it succeeds, through
  the same re-reads. A failed probe changes nothing, and a manual pin is not
  probed. `reviewer_quota_check.py` is the rule's home.

## OAuth token 2 (AT-4839)

A caller that passes the optional secret `CLAUDE_CODE_OAUTH_TOKEN_2` (token
2) gets one more link in the chain: token 1, then token 2, then the API key.
Tokens are named by number only, in logs and here. Token 2 helps only if it
comes from a different subscription; two tokens of one subscription share
its limit. A caller that does not pass it gets exactly the chain above:
`test_claude_token_2_chain.py` walks the composite against v1.32.0's for
every scenario with token 2 empty.

- **In the run**: when token 1's attempt hits its usage limit
  (`classify oauth`), the composite runs the same pinned action on token 2
  alone. Token 2's attempt is classified by `classify oauth2`, which never
  prints error text either. If token 2's attempt fails for any reason, the
  API key attempt runs, as it would have with no token 2. All attempts
  share the caller's one Claude step cap, so that holds in full only when
  token 2 fails fast (a limit or an expired token); a slow failure of
  another kind leaves the API retry less of the cap. The exclusion
  code follows the last OAuth attempt: token 2 out of quota with no API
  key is `included_quota_unavailable`; token 2 failing some other way is a
  failure.
- **For the next reviews**: a token 1 limit in a review that had token 2
  writes only `CLAUDE_OAUTH_PRIMARY_UNTIL=<token 1's reset>`, by the same
  earliest-reset-wins rule. While it is a future epoch, `Resolve Claude auth
  path` starts reviews that have token 2 on token 2 (`start_on_token_2`),
  skipping the failing token 1 attempt. A review that started on token 2
  and fails goes to the API key, never back to token 1.
- **Writing `CLAUDE_FORCE_API`**: with token 2, a review writes the pair
  only when token 2's attempt hit its limit too, with
  `CLAUDE_FORCE_API_UNTIL` the earlier of the two resets (token 1's from its
  log, or from `CLAUDE_OAUTH_PRIMARY_UNTIL` when the review started on token
  2). A review that started on token 2 and finds that value passed or gone
  writes nothing. Either a `CLAUDE_FORCE_API` window is why it started on
  token 2 (below), and that window is left as it is, or token 1 is due
  again and the next review starts on it.
  A caller that passes token 2 without token 1 is treated as having no
  token 2. Everything else in the section above is unchanged.
- **Reading `CLAUDE_FORCE_API`**: the org variables are shared, and a
  caller without token 2 writes the window on token 1's limit alone. So
  for a caller with token 2, a window with a future epoch
  `CLAUDE_FORCE_API_UNTIL` means token 1 is out, not that every review goes
  to the API key. `Resolve Claude auth path` resolves `force_api=false` and
  `start_on_token_2=true`, and the API key still follows in the same run if
  token 2 fails. With both tokens out, each such review costs one short
  failing token 2 attempt. The manual pin (no `CLAUDE_FORCE_API_UNTIL`)
  still sends it straight to the API key. An UNTIL that has passed or is
  not an epoch counts as no window, as before, so
  `CLAUDE_OAUTH_PRIMARY_UNTIL` alone decides. A caller without token 2
  resolves exactly as before.
- **Hourly check**: while the `CLAUDE_FORCE_API` window is open, the quota
  check probes token 1 only. The window records token 1 as out, so only
  token 1's probe restores it, and token 1 succeeding also deletes
  `CLAUDE_OAUTH_PRIMARY_UNTIL` if it still holds the value the probe job
  read; a value a review wrote after the probe is judged by its own epoch. A token 2 success or limit neither clears
  nor moves the window. While only
  `CLAUDE_OAUTH_PRIMARY_UNTIL` is open nothing is probed: reviews run on
  token 2, which bills nothing, and a probe spends quota. A
  `CLAUDE_OAUTH_PRIMARY_UNTIL` that has passed, is not an epoch, or is more
  than 7 days ahead is deleted, after a re-read. The summary carries a
  `Claude token 1` row for `CLAUDE_OAUTH_PRIMARY_UNTIL` when there is
  something to report. Token 2 is probed only by `probe_all`, which adds a
  `Claude token 2` row; that is how to check it is alive.
- **Order of rollout**: a caller that passes a secret its pinned release
  does not declare makes its own workflow invalid, so a caller passes token
  2 only after it pins a release that declares it.
- **Undo**: remove the caller's access to token 2 (or the one line passing
  it). An empty token 2 is ignored, and a stale `CLAUDE_OAUTH_PRIMARY_UNTIL`
  with it; the hourly check deletes it once it has passed.

Which release carries each part: the review-start check is inline in
`base-ai-review-single.yml` and the detection runs from the pinned scripts
checkout, so both reach consumers with the release that carries them. The
restore runs from the scripts pinned in `reviewer-quota-check.yml`, so a
change to the restore re-read or the far-value clearing applies with a
release and the runner's pin bump.

## Model selection

- `vars.CLAUDE_MODEL` resolves in the **CALLER** repo and its org
  (reusable-workflow context), NOT the base repo.
- **ignite-corp** sets one org var (visibility all) that covers all its
  consumers. **ignite-pilot-org has no org-level `CLAUDE_MODEL` or
  `CODEX_MODEL`** -> a pilot repo that calls the orchestrator from its own
  thin trigger needs its own repo-level `CLAUDE_MODEL` AND `CODEX_MODEL`, else
  it falls through to the workflow's hard-coded default. A repo reviewed by
  the runner (`ignite-corp/ai-dev-pr-review-runner`) does not: the runner is
  the caller, so the variables resolve there and in `ignite-corp`.
  The defaults, the onboarding commands, and the AT-2202 cost incident are
  under "Op hazard - pilot consumer onboarding must set CODEX_MODEL and
  CLAUDE_MODEL repo vars" below.
- **Avoid `gemini-2.5-flash-lite` for review** - it confabulates (fabricated 59
  "not English" flags on English text). Use `gemini-4-hydrogen`, the workflow
  default since AT-3591 (`gemini-2.5-pro` is deprecated and reroutes to a
  flash model from 2026-12-01).
- **What actually ran** (AT-3591): the verdict comment has a `Model:` line
  under the heading of each reviewer that returned a payload, and each
  `review-<reviewer>.json` artifact has `actual_models`. The values are read
  from what the CLI or API recorded, never from the reviewer's own text. For Claude it is the `modelUsage` keys
  of the execution file's `result` message. For Codex it is `threads.model`
  in `~/.codex/state_<n>.sqlite`, for the thread the `thread.started` event
  names. For Gemini it is the response's `model_version`, and for Copilot the
  SDK's usage events. A value that cannot be read shows as `unknown`. The
  local review driver does not record the field, so its comment shows
  `unknown` for Claude and Codex. The model is not in `review_result`: the
  runner's `check_lifecycle.py` rejects a version 2 result with any extra
  field.
- **Running on the CLI's default model.** The Claude and Codex CLIs pick a
  default model when they get no `--model`. Using that default needs a code
  change today. Each variable falls back to a literal
  (`vars.CLAUDE_MODEL || 'claude-sonnet-4-6'`), so an empty variable still
  names a model. The Claude composite and `codex exec` always pass `--model`.
  The risk: the model then changes whenever the `claude-code-action` or
  `@openai/codex` pin is bumped, with no variable change to review. Cost
  changes with it, unnoticed until the bill arrives, which is the AT-2202
  pattern below. The Gemini API has no default: every call names a model or
  an alias such as `gemini-flash-latest`. Copilot already runs on `auto`
  (`review_copilot.py`).

## Release & pin discipline

- Releases are **manual**: cut `vX.Y.Z` on the merge commit; `move-major-tag`
  floats `v1` to it. Merged base changes stay inert for consumers until release
  + pin bump, so accumulating on main is safe.
- **Release gate - before moving `v1`, confirm the base `approve_quorum`
  separation (AT-2124) has landed. The gate is not the whole mitigation: the
  base path is already exposed and reaches consumers with no release at all.**
  `approve_quorum` reuses the verdict-gate availability count
  (`aggregate_reviews.py:1127`, against `MIN_REVIEWERS_FOR_VERDICT = 2` at line
  59), so **2 of 3** reviewers satisfies it and auto-approve fires on a
  **degraded reviewer set** - a formal `APPROVED` review from the reviewer App
  on a PR that a configured reviewer never ran against. A green check is
  passive - it says nothing is stopping you. A formal `APPROVED` review is an
  affirmative, attributable claim that the code was reviewed; on that PR it is
  a false attestation.
  - **What the release gate covers.** (Written while the pilot wrapper was
    live; it is retired (AT-3036) and pilot repos are reviewed by the runner.)
    Pilot consumers track `wrapper.yml@v1`,
    and `v1` floats to release tags rather than to `main`, so merging changes
    nothing for them - they begin running the new behaviour when the float
    moves. Wrapper PR #28 (AT-2114, merged) stops one reviewer's auth failure
    from skipping the other reviewers, so a codex outage on the wrapper path
    leaves **2** reviewers available instead of 1.
  - **What it does not cover - AT-2124 is urgent independently of release
    timing.** Base already runs the three reviewers as independent parallel
    jobs (`review-gemini-p`, `review-codex-p`, `review-claude-p` in
    `base-ai-review-orchestrator.yml`, each `needs: prepare` and nothing else),
    and in sequential mode `review-gemini-s` runs even when codex fails. Either
    way one reviewer dropping out already leaves 2 available, quorum is already
    satisfied, and approval on a degraded set is **current base behaviour** -
    AT-2114 extends an existing base defect to the wrapper path, it does not
    create it. ignite-corp consumers call the orchestrator directly and inherit
    `ALLOW_AUTO_APPROVE=true` from the org unless a repo-level variable
    overrides it, so no release ever has to happen for them to be exposed and a
    release-time gate never reaches them. Do not read "release precondition" as
    "there is time".
  - Not hypothetical. Across the seven ignite-corp consumers, 2026-07-02 ->
    2026-09-02, the reviewer App posted 1150 `APPROVED` reviews, **229 (19.9%)
    of them at `2/3 LLM responses`**, and **102 merged PRs** carry such an
    approval as the last-standing approving review with no human approving
    review at all. Most recent: `ai-dev-infra-common#743`, approved
    2026-08-24T02:37:21Z at `2/3 LLM responses` and merged two minutes later.
  - Pilot exposure at the float when this was written was **six repos**:
    `aws-simple-deploy`, `ig-config-manager`, `mg_wrap`, `wesource`,
    `wesource-be`, `wesource-fe`, each with `ALLOW_AUTO_APPROVE=true` AND
    `REVIEWER_APP_ID` set AND on `wrapper.yml@v1`. That path is gone: the
    pilot repos deleted their `ai-review.yml` under AT-3036 (the ticket's
    2026-10-27 sweep of the non-archived org repos found no workflow calling
    the wrapper or this repo's workflows), so nothing is left on
    `wrapper.yml@v1` to re-measure.
  - **Under the runner, exposure is no longer a per-repo opt-in.** A repo
    reviewed by the runner takes `ALLOW_AUTO_APPROVE` from the runner, which
    is the caller (see "Model selection" above for where `vars.*` resolve), so
    the pilot repo's own variables do not count. Measured 2026-10-27: the
    runner holds no repo-level `ALLOW_AUTO_APPROVE` (its only repo variable is
    `CLAUDE_ALLOWED_BOTS`), so it inherits the ignite-corp org value, and the
    reviewer App did post a formal `APPROVED` on a runner-reviewed pilot PR
    (`ignite-pilot-org/aws-simple-deploy#59`, 2026-10-22). Exposure is
    therefore every repo the runner may review: its allowlist (see the runner
    README, Targets) intersected with the reviewer App's installations. To
    re-measure the runner's own override:
    `gh api repos/ignite-corp/ai-dev-pr-review-runner/actions/variables`.
    Repo-level Actions variables read with a plain `repo` scope; only
    *org*-level variables need `admin:org`.
- There is no base <-> wrapper release lockstep any more: the pilot wrapper is
  retired (AT-3036), so a base change is not ported anywhere and no wrapper
  release is cut. See `docs/pilot-usage.md`.
- **Pin-bump rule** - `single.yml`, `prepare.yml`, `aggregate.yml` each run
  different scripts from their own pinned checkout. Bump only the pin(s) serving
  the changed script:
  - `threads.jq` -> prepare
  - `aggregate_reviews.py` -> aggregate
  - `post_inline_comments.py` / `review_gemini.py` / `review_prompt.md` /
    composite action -> single
- The pinned tag will not exist until the release is cut, so **cut the release
  immediately after the pin-bump merge**. Until it exists, `self-review.yml`'s
  `guard` job skips the pin-bump PR's own review (with a `::notice::` naming
  the pin) instead of failing on the missing ref. The skip happens inside the
  reusable workflows, so the aggregate job still runs and passes, with the
  reason as its summary (AT-3119). Confirm on the first pin-bump PR after
  AT-3119 that `review / aggregate / Aggregate & Verdict` is attached to the
  PR head; only a real run shows that.

### Release PR: merge without a verdict, review after the tag (AT-2542)

A release PR cannot get its own verdict before merge: the pins it bumps name a
tag that only exists once the PR has merged. Decided 2026-10-27: no pre-merge
verdict path is built for it. Instead:

- **Eligible PRs.** A PR qualifies only when its diff is limited to the `ref:`
  pins of the script checkouts and the version notes (version references in
  docs and release notes). Anything else in the diff - a script, a workflow
  step, a prompt - is an ordinary PR and goes through the normal review first.
- **Merge gate.** An eligible release PR merges on `test` + `guard` alone.
  Those two are this repository's own required checks on `main` (ruleset,
  measured 2026-10-27); the `Aggregate & Verdict` gate under "Required check"
  below is the consumers' gate, and here `guard` skips the release PR's
  review (the aggregate check still reports and passes, AT-3119).
- **Required step after tagging.** Publish the tag right after the merge, then
  dispatch self-review at the release PR. This is a required step of the
  release, not an optional follow-up; the release is not done until the run
  has posted its verdict:

  ```bash
  RELEASE_PR=123  # the merged release PR
  gh workflow run self-review.yml --ref main -f pr_number="$RELEASE_PR"
  ```

  Script changes are exercised by no PR check until they ship in a tag (see
  the `self-review.yml` header), so this one run both reviews the release PR
  and verifies the new scripts actually run. Confirm the checked-out ref in
  the aggregate job log.
- **If the verdict finds something**, fix it in a follow-up PR and ship it in
  the next release. Never re-tag: consumers pin release SHAs and `v1` has
  already floated to the tag, so moving it rewrites what they run without a
  release of its own.

## Standalone workflows = SSOT, not drift

Consumer standalone Claude workflows must consume the base composite via a
`@v1` checkout (not a local `anthropics/claude-code-action` copy). The one
documented exception is the **`@claude`-mention comment-trigger flow**: the
composite requires a `prompt` input, so that flow stays inline but must mirror
the fleet SHA pin + auth ternary + timeout env. (AT-1602.)

## Required check

- The merge gate is the pipeline's
  `review / aggregate / Aggregate & Verdict` check.
- Register it via the ruleset's **Suggestions** (source: GitHub Actions), NEVER
  a hand-typed "Any source" context - a hand-typed context sits in permanent
  **Waiting** and never satisfies (AT-1270).
- GitHub occasionally adds default fields to the ruleset API (e.g.
  `dismissal_restriction`) which trips byte-exact audits. Re-sync
  `RULESET_CONFIG` when the audit flags such drift.

## GHA expression pitfall - `A && '' || B` cannot yield empty

The `${{ X && A || B }}` ternary idiom **breaks whenever the value you want to
select (A) is falsy in GHA** (empty string, `'0'`, `'false'`, `0`). GHA
evaluates left-to-right: when `A` is falsy, `X && A` is falsy, so `|| B` falls
through to the right operand and you get `B` instead of `A`.

Real defect (AT-1606, v1.1.4 -> v1.1.5): to blank the OAuth token when forcing
the billed API, the composite used

```yaml
claude_code_oauth_token: ${{ inputs.force_api == 'true' && '' || inputs.claude_code_oauth_token }}
```

This could NEVER blank the token. With `force_api == 'true'`, the expression is
`true && '' || oauth` -> `'' || oauth` -> `oauth`, because the empty string is
falsy so `||` falls through. So `force_api=true` returned the non-empty OAuth
token. A runtime dry-run confirmed the inner `claude-code-action` received
`claude_code_oauth_token: "***"` (present), not empty.

Fix - **invert the condition so the empty/falsy result lands on the `|| ''`
side**:

```yaml
claude_code_oauth_token: ${{ inputs.force_api != 'true' && inputs.claude_code_oauth_token || '' }}
```

Truth table: `force_api == 'true'` -> `false && oauth` = false -> `false || ''`
= `''` (blanked); otherwise the OAuth token passes through.

- To select an empty/falsy value on a condition, restructure so the falsy
  result is the `|| ''` default (invert the condition), or drop the idiom.
- The auth line `${{ ... && api || '' }}` is safe ONLY because `api` is
  non-empty when selected - the same bug would bite if that operand could ever
  be empty.
- **Meta-lesson**: workflow expression changes that gate credentials/behavior
  must be verified by a **runtime dry-run**, not by reading the truth table - a
  hand-derived table missed this defect (the author "verified" it on paper).
  Dry-run method: set the gate var briefly, dispatch a real review, grep the
  INNER action's resolved inputs in the job log for the credential value
  (masked `"***"` = present, `""` = blank), then delete the var.

## Op hazard - release-op hygiene

Complements the merge-then-delete hazard below.

- Pin-bump / release-prep edits are **code changes** - delegate them to a
  teammate / worktree; don't edit them from the coordinating context.
- Commit messages must carry **NO AI attribution** - no `Co-Authored-By`, no
  `Generated with`. If a tooling default injects one, `git commit --amend` to
  strip it before the PR is reviewed.

## Op hazard - merge then delete, never chained

NEVER chain `gh pr merge && gh api ...delete-branch`. A piped merge
(`gh pr merge ... | head && ...`) masks the merge's non-zero exit, so `&&`
proceeds to delete the head branch of an UNMERGED PR, which auto-CLOSES it.

Correct sequence:
1. Run `gh pr merge --merge` ALONE.
2. Confirm the PR is `MERGED` (check exit / `state==MERGED`).
3. Only then delete the branch (usually already auto-deleted; verify with a 404
   rather than blindly deleting).

Recovery if it happens: restore the ref at `headRefOid`
(`gh api --method POST repos/O/R/git/refs -f ref=refs/heads/<b> -f sha=$HEAD`)
then `gh pr reopen N` - reviews/approvals on that SHA are preserved.

## Op hazard - probe repositories are one-way

The session tokens have no `delete_repo` scope, so `gh repo delete` returns
403. A repository a session creates, no session can remove: creation is
irreversible from where it was done, and leftovers accumulate in
`ignite-pilot-org` not because nobody would clean them but because nobody with
a token can. Two `fsb-*` scratch repos from the 2026-08-24 onboarding round
(AT-2113) are still there for that reason, and a `*-repro-*` probe repo for an
AT-2125 measurement hit the same wall on 2026-09-02. (AT-2127.)

**Convention: never create a repository for a probe.** Probe against things
that already have an exit path:

- an existing repository - a throwaway branch on an existing scratch repo, or
  a branch plus PR that can be closed and deleted afterwards (the AT-2092
  observation finished at branch/PR level);
- a manual dispatch instead of a synthetic event - the thin trigger in the
  consumer (`ai-review.yml`; `self-review.yml` here) owns `workflow_dispatch`
  and forwards `pr_number` to the reusable orchestrator, which is
  `workflow_call` only, so a review
  can be run against an existing PR at a chosen ref without creating anything
  (README, "Input contract reference");
- the runtime dry-run under "GHA expression pitfall" above: set a gate
  variable briefly, dispatch a real review, read the resolved inputs from the
  job log, delete the variable.

**The general lesson: verify the exit path BEFORE the action whenever the
safety argument rests on it.** The approved plan for the AT-2125 probe read
"the throwaway keys can stay throwaway; the repo is deleted at the end". The
second clause was false, and the whole safety argument stood on it. Only one
repo was stranded, and none holding a live provider key set, because the
implementer ran the delete probe before minting any credential - tested the
plan's exit condition first and found it closed. Create-then-delete would have
left a repository with a key set in it permanently. The order decided the
outcome.

Options not taken (AT-2127):

- Acquire `delete_repo` scope - rejected: it deletes any repository in the
  org, an org-wide destructive scope on a shared token for a cleanup
  convenience.
- A periodic cleanup pass over `*-repro-*` / `*-smoke-*` names - not adopted:
  with the convention above nothing new accumulates, and deleting anything
  would need the scope above anyway.

The two existing `fsb-*` repos are not deleted on name or age alone. They
belong to another operator's onboarding work; a human confirms they are dead
before anything is removed.

## Op hazard - pilot consumer onboarding must set CODEX_MODEL and CLAUDE_MODEL repo vars

This applies to a pilot repo that calls the orchestrator from its own thin
trigger. Since AT-3036 none does: pilot repos are enrolled in the runner
instead, and a repo reviewed by the runner takes its model variables from the
runner, which is the caller (see "Model selection" above). The rest of this
section stands for a repo that takes the thin-trigger path again.

`ignite-pilot-org` has no org-level `CODEX_MODEL` or `CLAUDE_MODEL`: its org
variable list holds only `PR_SIZE_LIMIT` and `REVIEW_MODE` (measured
2026-09-07; what the org lacks outright is org-level secrets, not variables).
Reading that list needs `admin:org`, so a 403 there is not evidence a var is
absent. A pilot consumer missing a model variable therefore inherits nothing -
it falls through to the hard-coded default in the workflow:
`vars.CODEX_MODEL || 'gpt-5.6-luna'` and `vars.CLAUDE_MODEL || 'claude-sonnet-4-6'`
in both base and wrapper v1.8.0 (the Claude value is also the `model` input
default of the `claude-review` composite). The fallthrough is silent - `vars.X || default` logs nothing - and
the default is whatever the workflow author pinned at release time, not
necessarily the model the fleet is meant to run on.

Incident (AT-2202, 2026-09-07): five pilot consumers had no `CODEX_MODEL` set
and fell through to the default of the time, `gpt-5.5`, roughly 20x the OpenAI
spend per run of the intended model.

Onboarding step, per repo, before the first review runs:

```bash
gh variable set CODEX_MODEL --repo ignite-pilot-org/<repo> --body <model>
gh variable set CLAUDE_MODEL --repo ignite-pilot-org/<repo> --body <model>
```

Verify:

```bash
gh api --paginate --slurp "repos/ignite-pilot-org/<repo>/actions/variables" \
  | jq '{total: .[0].total_count, names: [.[].variables[].name]}'
```

`names` must contain both variables, and its length must equal `total`.
`--paginate` matters: the endpoint pages at 10 by default and caps `per_page`
at 30, so a plain call on a repo with more variables than that hides a missing
one behind a truncated list. `--slurp` folds the pages into one array so the
count comes from the same response as the names.
Where `vars.*` resolve (caller repo and its org, never the base repo) is under
"Model selection" above.

## Op hazard - consumer onboarding must add the required prompt files

`base-ai-review-prepare.yml`'s `Extract diff and context` step reads
`code-review-system-prompt-path` / `code-review-checklist-path` (default
`.github/prompts/code-review-system.md` / `.github/prompts/code-review-checklist.md`
in the consumer repo) from the base branch, falling back to the PR head copy
with a warning when the base lacks it -- on a same-repository run only. A
cross-repository run never reads the PR head (AT-3032); there the fallback is
the caller's `default_prompts_path`. The orchestrator's own defaults are the
same two paths and it forwards whatever the caller passes straight through, so
a consumer that never sets these inputs still needs the files at the default
paths, not just a consumer that customizes them. When a file exists on NONE
of the sources the run reads -- the base branch and the PR head on a
same-repository run, the base branch and the caller default on a
cross-repository run -- the step fails outright with `Missing review prompt`
(or `Missing default review prompt` when the caller default lacks it), and no
review runs.

Onboarding step, per repo, before the first review runs: copy
`examples/prompts/code-review-system.md` and
`examples/prompts/code-review-checklist.md` from this repo into the consumer's
`.github/prompts/`, edit them for the repo, and commit to the base branch (see
[Overriding prompts per consumer repo](../../README.md#overriding-prompts-per-consumer-repo)).
`hyuk-hur/dev-dotfiles` carries both files at the default paths as a working
example.
