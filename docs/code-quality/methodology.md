# Code-quality reporting

[Dashboard](README.md) | [Collector](../../tools/code_quality/collect.py) |
[Approval registry](../../tools/code_quality/flags.json)

## Reusing in another repository

Follow the [copy-and-initialize guide](../../tools/code_quality/README.md).
Copy code, workflow and documentation only, then run `collect.py --init` in the
destination. Do not copy another component's measurements or approval registry.
The [repository configuration](../../tools/code_quality/config.json) controls
the project name, source roots, excluded directory names and excluded paths.
The supported language remains C (`.c`), with headers always excluded.

## Running and scheduling

Python 3.10+ and Git are the only dependencies. From the repository root:

```sh
python3 -m unittest discover -s tools/code_quality -p 'test_*.py' -v
python3 tools/code_quality/collect.py
```

The first run backfills **730 daily UTC snapshots (two years)** ending today, using the
first-parent history of `HEAD`. It needs full history, including the baseline
commit preceding the first day (`fetch-depth: 0` in Actions). A new repository
has data only from its first commit; no earlier measurements are invented.
`--ref` selects another history and `--until YYYY-MM-DD` selects an as-of date.
Collection reads committed Git blobs, never uncommitted product-source edits.

Existing one-year reports are automatically extended backward to the two-year
baseline without discarding their data. Later runs preserve the initial start
date (or extend it backward when necessary), fill missing days, and refresh the
current day. Unchanged commit/policy snapshots are reused, and identical source
blobs are parsed once per run. The same command handles backfill and daily
updates. There is no expiring Actions cache dependency. Changes to the collector
or source-scope configuration or reviewed registry policy recompute the historical series for consistent
definitions; history uses today's classifications, not past approval claims.
An earlier `--until` cannot silently truncate existing data.

Each day selects the last first-parent commit before the following midnight UTC.
Today's value is provisional until the day ends. Committer timestamps are
clamped to the latest ancestor timestamp for backdated commits. This reconstructs
integration history, not the time a commit was pushed to GitHub; there is no
reliable historical push-time record in Git. Multiple commits in a day are
represented by their final state. Rewritten history is reconciled against the
current first-parent chain. `history.json` records the exact source commit for
each day. Replacing the first-parent root is rejected as a different history,
preventing accidental reuse of another component's measurements or approvals.

There are **no weekly checkouts**: `git rev-list` enumerates first-parent history,
`git ls-tree` lists source blobs for a selected revision, and `git cat-file`
reads those blobs directly. The working tree is never switched between old
versions. The report shows how many daily dates and distinct selected revisions
were measured; these are different counts. Multiple days can select the same
revision, and multiple revisions can contain identical production source.

## Reading the visual dashboard

The root README and dashboard embed self-contained SVGs that GitHub renders
directly. No Pages hosting or chart service is used. Click a chart to open it at
full resolution. Tables and JSON provide the exact accessible values.

- Trend plots are separate **1600 x 900** images instead of three small panels.
  Their y-axes are deliberately zoomed to the observed range with padding and
  explicitly labeled as **not necessarily zero-based**. Read the tick labels,
  start/latest/net-change cards, and observed range rather than comparing the
  apparent slope between charts with different scales.
- Daily step lines do not smooth or interpolate changes. Dots identify changed
  days and endpoints. Real unchanged periods stay flat, including an entirely
  constant series. A separate last-365-snapshot detail helps inspect recent moves.
- Doughnut/pie segments show non-overlapping source-line buckets and current
  owner-review statuses. A fully pending ring does not imply accepted flags or
  confirmed product/customer classifications. Zero/empty categories remain in
  the legends.
- Monthly bars sum positive and negative **daily net** changes separately,
  without treating the initial baseline as an addition. They are not gross
  additions/removals: same-day changes can cancel. Largest-change rows show the
  selected source commit so the movement can be investigated.
- File-change bars start at zero and retain the **365-day churn window**;
  extending the source history does not silently change the churn definition.
  Colors distinguish series/files, not a good/bad quality score.

## GitHub automation

[The workflow](../../.github/workflows/code-quality.yml) runs daily at **04:23 UTC**,
on pushes to the repository's actual default branch, and manually with
`workflow_dispatch`. It tests the
collector before publishing. PRs touching the collector or workflow run tests
with a read-only token, not the write-enabled publishing job. Daily updates
commit only report data and newly discovered pending flags; no product code is
changed. Workflow artifacts include the configuration and are retained for 90 days.
Use **Actions -> Daily code quality -> Run workflow** and select the default
branch for an on-demand update. Other-branch manual runs test but do not publish.

No GitHub Pages configuration, PAT, third-party service, or RDK build credentials
are required. The publishing job requests `contents: write` for `GITHUB_TOKEN`.
Branch protection must permit the bot's report commits; otherwise the push
fails visibly and the artifact remains available. A concurrent source push can
also reject publication; rerun the workflow rather than force-pushing.

GitHub schedules run only from the default branch, can be delayed, and on public
repositories may be disabled after 60 days of inactivity. Fork workflows may
initially require enabling in the Actions tab. Check the workflow status and
report date rather than treating the cron expression as a freshness guarantee.
This job measures its checkout; it does **not** synchronize it with upstream.

## Counting contract

- Include tracked regular production `.c` files under the configured source
  roots. Roots and excluded paths are literal repository-relative paths, not
  globs. Multiple roots can cover older source locations as well as current ones.
- Exclude **all headers**, submodules, configured directory names and configured
  file/directory paths. Review the local configuration for the exact scope.
- This is a source inventory, including tracked legacy implementations, not the
  files selected by one Makefile or Yocto product configuration.
- Strip C comments while preserving strings/character literals, and splice
  backslash continuations before analysis. Count nonblank, noncomment **logical
  source lines**, excluding every preprocessor directive and its continuations.
  A continued code statement counts as one logical line. Physical line numbers
  are retained for flag-reference links.
- A flag use is one distinct identifier in a `#if`, `#ifdef`, `#ifndef`, or
  `#elif` expression. Repeating a symbol within that expression counts once.
  `defined`, numeric constants, comments and literals are not flag names.
  `#else`, `#define`, build-system `-D` declarations and header uses do not add
  uses. Compiler and source-local macro names remain candidates pending review.
- **Generic** lines have no enclosing conditional. **Flag-controlled** lines
  have at least one non-excluded named controlling symbol. **Other conditional**
  lines have only constants or excluded symbols controlling them. These three
  line buckets partition all counted source; percentages may differ from 100
  by rounding (empty source has zero percentages).
- Count both sides of conditionals without evaluating expressions. An `#else`
  is just as configuration-dependent as its `#if`. An `#elif B` after `#if A`
  depends on both A and B; its following `#else` does too. Nested parents also
  control inner lines. A constant `#if 0` is not falsely labeled generic, but
  its inactive lines remain in this static source inventory.
- For category shares, any pending controlling flag makes a line `unreviewed`.
  Otherwise one confirmed category receives it, or `mixed` receives it when
  several categories control it. `generic_feature` means a shared feature flag,
  not unconditional source. Per-flag controlled-line counts overlap and must
  not be added to obtain a total.
- This is lexical C preprocessor analysis, not a compiler: it does not resolve
  macro aliases, expand function macros, parse external header definitions,
  evaluate satisfiability, or prove runtime behavior. Conditional-expression
  identifiers are candidates, not proof of build-system inputs.
- Unbalanced directives, invalid configuration/approval records, a current scope
  with no eligible C files, unrelated-history data, shallow history, Git errors
  and corrupt JSON fail collection explicitly rather than publishing zero data.

## Owner-confirmed flag registry

Discovery only adds `pending` entries, including flags seen in the initial
historical backfill but now absent. Existing entries are never automatically
approved, reclassified or removed. No flags are initially assumed accepted.
The generated inventory links the current uses for owner investigation.

To confirm a flag, change its entry in `tools/code_quality/flags.json`:

```json
{
  "status": "accepted",
  "category": "product_prd",
  "owner": "@responsible-owner",
  "approved_on": "2026-12-31",
  "reason": "Supported product requirement; link to the owner's confirmation or PR."
}
```

Allowed reviewed categories: `generic_feature`, `product_prd`, `customer`,
`platform`, `toolchain`, `test_debug`. Do not infer customer intent from a vendor
or product name. Reviewed statuses:

- `accepted`: owner confirms this supported flag and classification.
- `deprecated`: owner confirms retirement intent; still counted while used.
- `excluded`: owner confirms this is not a build flag (for example a compiler
  intrinsic or local constant); omitted from headline flag counts.

Every reviewed entry requires category, owner, ISO approval date (not in the
future), and a reason. A pending entry must retain the empty metadata produced
by discovery. An owner string/date alone is **not authenticated approval**:
include the confirmation/PR link in the rationale and obtain the designated
owner's review. Assign the registry and configuration to this repository's owners
in `.github/CODEOWNERS`. Enable required code-owner review in branch
protection if approval must be enforced; the collector validates metadata, not
GitHub review identities. Automated pending additions never imply approval.

## Churn and interpretation

For each current eligible file, count first-parent integration commits touching
its path in inclusive 30-, 90-, and 365-date windows ending on the report date.
Diff merge commits against their first parent so merged changes count once.
Include additions and deletions, and include zero-change files in low-frequency
rankings. Added/deleted line counts are raw Git diff lines, not logical SLOC.
Renames are intentionally treated as deletion/addition; previous names are not
followed. Deleted files are absent from current-file rankings but still affect
historical source measurements. Last-change dates in the JSON cover the yearly
window; null means no change in that window, not never changed.

The dashboard adds conditional nesting, file-level conditional percentages,
flag fan-out and review status. Recommendations distinguish these measured
signals from future work: build-matrix coverage, compiler/sanitizer findings,
static-analysis severity/age, function complexity, duplication, and dependency
freshness. Neither churn nor generic-source percentage is a stand-alone quality
score, and zero confirmed customer/product lines is not evidence of absence
while classification remains pending.
