# AGENTS.md

## Tracker

LENS work is tracked in Jira project `AT`, with the `[LENS]` summary prefix
and the `lens` label. Commits carry the key: `type(AT-<n>): ...`.

This repo is public, so outside reports may arrive as GitHub issues. Each one
is triaged into an AT ticket, and the issue is closed with a comment pointing
at that ticket. Work is not tracked on the issue: it is not assigned, labelled
for progress, or used for status.

Why: the owner's decision of 2026-11-11. Nine issues opened in 2026-06/07
(#32-#39, #63) stayed open for months after their work had been done under AT
keys; they were groomed and closed that day.

## Fleet Management Doctrine (AT-1270)

This repo owns reviewer infrastructure AND consumer fleet management for the tracked consumers.

### Rulesets are code
GitHub Rulesets for the tracked consumers are stored in the repository secret `RULESET_CONFIG` of this repo, shape `{"<repo>": {"id": <int>, "ruleset": {<body>}}, ...}`. A secret (not a variable) is used so Actions masks the value wherever a workflow would otherwise echo it. `ruleset-sync.yml` / `ruleset-audit.yml` read the secret and report progress by index only.

- **Never edit rulesets via the GitHub UI.** The UI has a footgun: required status checks added as "Any source" (integration_id=null) silently never match check_runs, leaving PRs permanently BLOCKED. See AT-1270.
- To change a ruleset: edit the `RULESET_CONFIG` repository secret, then run `ruleset-sync.yml` manually (workflow_dispatch). A secret change fires no event, so the sync is not automatic.
- **The secret is write-only.** Unlike the old org variable it cannot be read back (`gh api ... --jq .value` returns metadata, not the value), so every edit is a full-value rewrite starting from the operator-held canonical copy of the JSON.
- Write it back from stdin: `gh secret set RULESET_CONFIG -R <this repo> < config.json`. Pass the value explicitly - `gh secret set` does not read a same-named env var.
- No canonical copy at hand? One consumer's stored body can be rebuilt from its live ruleset with `gh api repos/<org>/<repo>/rulesets/<id> | jq -S '{name,target,enforcement,conditions,rules,bypass_actors}'` - the exact projection `ruleset-audit.yml` compares. Once the consumer list is known, the full value can be rebuilt the same way, consumer by consumer (`gh api repos/<org>/<repo>/rulesets` lists a repo's ruleset IDs). The consumer list itself is NOT recoverable this way, so keep a copy of it outside the secret.
- Drift detection runs nightly via `ruleset-audit.yml`. Live vs stored divergence fails the workflow (only generic schema key paths are logged in the public repo; investigate privately).
- A deliberate ruleset change updates the secret in the same motion. `ruleset-audit.yml` was red every night from 2026-12-10 to 2026-12-24 because the secret was not updated after deliberate ruleset changes.
- New tracked repo: add a `<repo>: {id, ruleset}` entry to `RULESET_CONFIG` (full-value rewrite, as above). No workflow code change needed.

### What the public tree exposes (AT-1956)
This repo is PUBLIC. Ruleset IDs, ruleset bodies, and the tracked-consumer list must never live in the tree or be printed to Actions logs -- that part holds today. Consumer repo names are a different matter: `MIGRATION.md`, `AUDIT.md`, `examples/consumer-thin-trigger.yml`, and both READMEs name consumers, and have since `80d73cb` (2026-06-02), so the names are already permanent in public history. They stay. These are per-consumer onboarding documents, a tree scrub would leave history untouched, and rewriting history would break the SHA pins consumers hold. The required check context (`AI Code Review`) is public by design too, since consumers must match it. The protection that actually holds is the mapping, not the names: this tree does not reveal which repos are ruleset-tracked, nor any ruleset ID or rule body. Do not restore a broader claim than the tree keeps -- a doctrine that promises more coverage than it has is exactly what let AT-1944 run on a false assurance.

### Daily consumer health
`consumer-health.yml` runs daily (00:00 UTC) checking the tracked consumers:
- recent review-workflow runs (check 1): flags 2 or more infrastructure
  failures in the consumer's last 3 runs. A failed run is classified by
  `.github/scripts/review_run_health.py`, the same rule as the runner check
  below (AT-3393): a blocked verdict is not counted, since
  `BLOCK_MERGE_ON_VERDICT` fails a review that worked, and a superseded run
  is left out (AT-4857, below). A consumer's thin
  trigger calls the orchestrator through `uses:`, so its aggregate job has
  the same caller-prefixed name and no finish job (measured on every tracked
  consumer's failed runs, 2026-11-10). A run listing, jobs or annotations
  that cannot be fetched leave the entry "not evaluated", never OK; run ids
  are not printed.
- reusable workflow pin freshness: a SHA pin is resolved back to its release
  tag (`.github/scripts/pin_freshness.py`), and a version or SHA pin must name
  the latest release or the one MINOR before it. A floating `v1` is resolved to
  the commit it points at and held to the latest release exactly: nobody bumps
  it by hand, so any lag means the tag move did not run (AT-2088; rationale in
  the module docstring). A commit that matches no release is flagged too. The
  base repo's own entry is skipped here -- self-review.yml calls the
  orchestrator by local path, so it has no pin.
- org/repo-level secret accessibility, Actions and Dependabot (Dependabot is
  reported, not flagged)
- Dependabot PR status
- reviewer prompt availability and base guidance (AT-3159): each consumer's
  `.github/prompts/` pair (this repo: `examples/prompts/`) and the runner's
  `default-prompts/` remain repository-specific and are read together.
  Consumers owe no copied SHA Pins or congruence rules: both live in the
  actual base reviewer instructions and travel through the consumer's review
  pin or the runner's review pin, checked for freshness. A source merge alone
  does not publish or deploy them; MINOR publication and compatible pin
  adoption precede stale-copy removal (MIGRATION.md). Freshness tolerance alone does not prove
  adoption of the particular release.
  Declared prompt paths must be plain relative paths; expressions, `..`, and
  queries are not requested and have their own notice. Absent prompts flag
  (a runner target excepted, below);
  failed fetches are not evaluated. The positive control fetches this commit's
  actual Codex base instructions through the same fetch/matcher path and
  requires the full shared rules in `.github/scripts/prompt_guidance.py`.
  Missing rules fail the run; an unreadable control skips only prompt checks.
  Tests hold all three rendered reviewers and the executed Claude shell/local
  mirror to the exact canonical blocks and reject omitted rules. Results go
  to the summary by entry index; runner flags raise their own error. Runner
  targets outside ignite-corp remain outside the fleet App's reach.
- runner review run health (AT-3383): the runner's recent completed
  `review.yml` runs, cancelled/skipped/stale excluded, judged by
  `.github/scripts/review_run_health.py`. A superseded run is excluded too
  (AT-4857): its only failed job is the aggregate at its verdict step, with
  the notice `aggregate_reviews.py` `_exit_head_superseded` writes when the
  head moved or a cancel stopped every reviewer -- no verdict posted, exit 1,
  by design. It did not review the current head, so it is no outage and no
  pass; older runs fill the sample in its place, fetched round by round only
  as far as the superseded runs already read push it, so an outage costs no
  more fetches than before. The notice beside any other failed job does not
  exclude the run. A failed run whose only failures
  are the aggregate's verdict step and the finish job's completion step, and
  whose verdict step carries the annotation `aggregate_reviews.py` writes for
  a blocked verdict it posted, is a blocked verdict, not an outage, and is not
  counted; every other failed run is an infrastructure failure, including the
  same step failing to post. An empty window is reported as nothing to judge,
  not as a pass. It flags on a streak of the newest
  infrastructure failures or on their share of the sample, and names the
  most common failed job and step. The window, sample size and thresholds,
  with the measured history behind them, are the module's constants.
  Consumer check 1 above would not have caught AT-3353: the runner is not a
  consumer. Run titles name the target and are dropped by the fetch's `--jq`
  projection; run ids are not printed. A fetch that fails is "not
  evaluated"; a flag raises the runner's error.
- runner targets (AT-3980): the runner's `.github/review-targets.txt` is
  read once per run and parsed by `.github/scripts/runner_targets.py`, which
  applies the runner allowlist job's rules; its test table was run through
  the runner's own step when written, and a change to the runner's rules
  needs the module changed with it. A consumer entry with no review
  workflow is looked up there. A
  runner target skips checks 1-3, since the runner entry judges the pin and
  runs that review it, and still gets checks 4-6; check 6 reads the prompt
  directory its record names, and a missing file there reads as the runner
  default (the runner passes `default_prompts_path`), not a flag. Not a
  target: flagged as before. An entry with a workflow that is also a target
  is checked as a direct caller, with a notice (mid-migration, MIGRATION.md).
  A list that is absent (HTTP 404) or malformed makes the runner refuse every
  dispatch, so it flags the runner entry, and leaves workflow-less entries
  not evaluated; any other fetch failure leaves them and the runner's list
  row not evaluated. The list is not a secret, so Actions does not mask it:
  no record or name from it is printed, only entry indexes.

The `health` job of `consumer-health.yml` authenticates as the fleet-admin App
below, not as the review-pipeline App.

### Authentication: two Apps, not one (AT-2537)
Two GitHub Apps are live in this repo and they are not interchangeable. Choose
by what the job has to do, not by whichever credential name you saw first: a
job that administers the fleet and a job that speaks on a pull request need
different Apps, and swapping one for the other fails for reasons that look
like something else. A third App, the review relay's dispatcher, is used by
no workflow here; it is recorded last so the reviewer App is not mistaken
for the relay's credential.

**Fleet administration -- `ignite-actions-token-app` (app_id=1582952).**
- Used by `ruleset-sync.yml`, `ruleset-audit.yml`, and the `health` job of
  `consumer-health.yml`.
- Credentials: org secrets `IGNITE_ACTIONS_TOKEN_APP_ID` /
  `IGNITE_ACTIONS_TOKEN_APP_PRIVATE_KEY` (visibility=selected, with this repo
  on the selected list).
- Installed on **ignite-corp only**: measured 2026-10-16,
  `gh api orgs/ignite-pilot-org/installations` does not list it, so no token
  minted from it reaches a pilot consumer, with any permission. That is an
  observation and negatives go stale silently -- re-read that call before
  building on the absence.
- Each mint uses at most 500 repositories: the `RULESET_CONFIG` keys plus
  any fixed dependencies listed in that workflow's `additional-repositories`
  input to `.github/actions/fleet-token-repositories`. Add new cross-repo
  dependencies there so the token can reach them.
- Permissions this doctrine relies on, mapped against GitHub's
  permissions-required-for-github-apps reference rather than guessed from the
  endpoint name: `administration: write` (PUT in `ruleset-sync.yml` and GET
  with `bypass_actors` in `ruleset-audit.yml`, which GitHub returns only to
  callers with write access to the ruleset), `metadata: read` (implicit when
  minting an installation token, used for this repo's release tag list),
  `contents: read` (consumer workflow files, read
  by both `ruleset-audit.yml` and the health check, and the consumer and
  runner review prompts the health check matches), `actions: read` (consumer
  runs, and the runner's review runs, and the failed ones' jobs -- the
  installation covers all ignite-corp repositories, measured 2026-11-10),
  `secrets: read` / `organization_secrets: read` /
  `dependabot_secrets: read` / `organization_dependabot_secrets: read`
  (secret accessibility, repository- and org-level for each scope; the
  org-level Dependabot grant was added 2026-10-27 under AT-2888 -- re-read
  `gh api orgs/ignite-corp/installations` before building on it -- and a
  health run that gets HTTP 403 there names the permission in a notice
  rather than reading the secret as absent),
  `pull_requests: read` (Dependabot PR status, via a REST call; the
  reviewer-error streak uses GraphQL, which the reference does not map, so this
  entry rests on the REST call alone), `checks: read` (the runner's and
  consumers' aggregate job annotations, which tell a blocked verdict from a failed
  post; measured 2026-11-10 the grant is `checks: write`, which includes
  read). The live installation
  grant is broader than this list; if a decision turns on whether some
  permission is present, read `gh api orgs/ignite-corp/installations` instead
  of this file.

**Review pipeline -- `ignite-ai-review-approver` (app_id=4196135).**
- Used by `base-ai-review-aggregate.yml` for PR reviews, and by the Claude
  and Codex auth-control steps in `base-ai-review-single.yml` plus
  `reviewer-quota-check.yml` (AT-3851) for ignite-corp auth org variables.
- Org var `REVIEWER_APP_ID` (visibility=all) identifies the App; org secret
  `REVIEWER_APP_PRIVATE_KEY` (visibility=selected, including this repo) supplies
  its key. The orchestrator accepts an
  optional `AUTH_APP_PRIVATE_KEY` alias for auth control, preferring it over
  the reviewer key and forwarding it only to Claude/Codex jobs in both modes.
  Prepare and aggregate receive only the reviewer key, preserving target
  reporting and approval behavior. A same-repository caller can map its
  existing key to the auth alias alone without enabling App approval.
- Auth-control installation tokens are scoped to the `ai-dev-pr-review`
  repository, while the organization-variable permission remains org-wide.
  Raw keys are action inputs, not reviewer model environment variables.
- Every mint of this App names its permissions, so a permission added to the
  App does not reach a token unasked (AT-3394): the auth-control mints
  request `organization_actions_variables: write` alone, and the aggregate's
  approval mint `contents: read` and `pull_requests: write`, as the target
  mints do. `test_app_token_mint_permissions.py` fails a mint that names
  none, or whose create-github-app-token pin is not on its list of releases
  confirmed to apply those inputs (v1.12.0 ignores them); a pin bump re-reads
  the release's `dist/main.cjs` and extends that list. This narrows the
  tokens the workflows mint, not what the key can mint.
- Installed on **both ignite-corp and ignite-pilot-org**. This bullet gives the
  permissions the cross-org question turns on, not the full grant: it holds
  `pull_requests: write` on each, so it is the only one of the two that can act
  cross-org, and `organization_actions_variables: write`, which is what
  `switch_claude_auth.py` uses to set and delete the ignite-corp
  `CLAUDE_FORCE_API`, `CLAUDE_FORCE_API_UNTIL` and
  `CLAUDE_OAUTH_PRIMARY_UNTIL` (AT-4839) org vars.
- Measured 2026-11-17 (`gh api apps/ignite-ai-review-approver`, and
  `gh api orgs/ignite-corp/installations` and
  `gh api orgs/ignite-pilot-org/installations` selecting app_id 4196135), the
  App and both installations grant the same five: `checks: write`,
  `contents: write`, `metadata: read`,
  `organization_actions_variables: write`, `pull_requests: write`. Neither
  `actions` nor `actions_variables` is granted: the owner removed both on
  2026-11-17 (AT-3394 (b)), once the review relay had moved to the
  dispatcher App below. The 2026-11-11 reading that listed them no longer
  holds. The search for callers that needed them covered the workflows of
  this repo, the runner and ai-dev-infra-common only, and found the relay
  alone; consumer repositories were not searched (AT-3394). On 2026-11-17
  no mint in this repo named `permission-actions` or
  `permission-actions-variables`; `test_app_token_mint_permissions.py`
  makes each reviewer-App mint name its permissions, but does not forbid
  those two.
- Treat the two measurement bullets above as observations, not design
  guarantees: grants change without a commit here, and a negative goes
  stale silently, so re-read `gh api orgs/ignite-corp/installations` and
  `gh api orgs/ignite-pilot-org/installations` before building on them.

**Review relay -- `ignite-ai-review-dispatcher` (app_id=5784536), not used
by any workflow here.**
- The review relay in ai-dev-infra-common (`lambda/review-relay/handler.py`)
  mints with this App since ai-dev-infra-common#1174 (`752f64fd`,
  2026-11-17), for the runner repository alone: `actions: write` and
  `contents: read`, and `actions_variables: read` in a mint of its own.
  Observed on the runner's `review.yml` runs on 2026-11-17: the first run
  after the cut-over, 44057490651, carries the actor
  `ignite-ai-review-dispatcher[bot]`, and the runs before it, through
  44056904218, carry `ignite-ai-review-approver[bot]`.
- Measured 2026-11-17 (`gh api apps/ignite-ai-review-dispatcher` and
  `gh api orgs/ignite-corp/installations`), the App and its installation
  grant `actions: write`, `actions_variables: read`, `contents: read`,
  `metadata: read`, with `repository_selection: selected`, and is installed
  on **ignite-corp only**: `gh api orgs/ignite-pilot-org/installations` does
  not list it. That is an observation, and a negative goes stale silently.
- Not measured: the selected repository is `ai-dev-pr-review-runner` alone,
  as the owner reports configuring it. The installation listing does not
  show the list, and reading it needs an installation token.

The two Apps used by workflows here mint short-lived tokens via
`actions/create-github-app-token` (pinned per workflow); the dispatcher App
mints from the relay Lambda in ai-dev-infra-common. No PAT to manage / rotate.
