# Portable C code-quality dashboard

Copy this collector and workflow into another Git repository to generate the
same Markdown dashboard, seven SVG charts, two-year daily history, flag-review
inventory and file-change rankings. Python 3.10+ and Git are the only local
dependencies. No package installation, build, PAT or chart service is required.

This is a **C-source** analyzer for similar C/RDK components, not a general
multi-language analyzer. Source must be UTF-8 (including plain ASCII).
Headers are always excluded. The source paths,
excluded directories/files, project title, Git history and approvals are local
to each destination repository.

## Copy and initialize

Use an existing **full-history checkout** of the destination repository.
Keep the directory layout below; it is the shared interface between the
collector, Markdown links and workflow.

From the repository containing this toolkit, copy only these code/documentation
files. Replace `TARGET` with your destination checkout:

```sh
TARGET=/absolute/path/to/another-component
mkdir -p "$TARGET/tools/code_quality" "$TARGET/.github/workflows" "$TARGET/docs/code-quality"
cp tools/code_quality/collect.py tools/code_quality/charts.py \
  tools/code_quality/test_collect.py tools/code_quality/README.md "$TARGET/tools/code_quality/"
cp .github/workflows/code-quality.yml "$TARGET/.github/workflows/"
cp docs/code-quality/methodology.md "$TARGET/docs/code-quality/"

python3 "$TARGET/tools/code_quality/collect.py" --repo "$TARGET" --init
```

**Do not copy** the source repository's `config.json`, `flags.json`, generated
JSON/SVG files or generated dashboard README. Initialization creates a new
configuration named after the destination directory and an empty approval
registry. It refuses to overwrite existing configuration, approvals or report
data. For upgrades to an already integrated repository, copy only the Python
code, workflow and documentation and **do not run `--init` again**.

The default initialization scans tracked `.c` files anywhere in the repository,
excluding directories named `test`, `tests`, `vendor`, `third_party`, `build`,
and `generated`. Review these defaults before collecting.

## Configure the destination

Edit `tools/code_quality/config.json`, for example:

```json
{
  "schema_version": 1,
  "project_name": "My network component",
  "source_roots": ["src", "daemon"],
  "exclude_dirs": ["test", "tests", "vendor", "generated"],
  "exclude_paths": ["src/legacy/generated_model.c", "daemon/fixtures"]
}
```

- `source_roots`: repository-relative directories or files; `"."` means the
  whole repository. Multiple roots support monorepos and historical directory
  moves. Include both old and new paths to measure both periods.
- `exclude_dirs`: directory **names**, excluded at any depth.
- `exclude_paths`: repository-relative file paths or directory prefixes.
- Paths are literal, case-sensitive POSIX paths, **not globs**. Spaces are
  supported; absolute paths and `..` are rejected.
- These rules apply to current source, every historical snapshot, and churn.
  Changing scope rebuilds history under the new rules.
- A scope with no eligible C files at the report date fails explicitly rather
  than publishing a misleading empty dashboard.

The source repository's checked-in configuration is intentionally specific to
its component. The Python code and workflow contain no source-directory,
repository-owner, project-name, or default-branch requirement.

## Backfill, test and integrate

From the **destination repository root**, after configuring the scope:

```sh
python3 -m unittest discover -s tools/code_quality -p 'test_*.py' -v
python3 tools/code_quality/collect.py
```

The second command initially reconstructs up to **730 consecutive daily
snapshots** from committed Git objects. A repository younger than two years
has data from its first commit only. Later runs use the same command to append
missing dates and refresh today. Uncommitted product-source edits are not
measured.

Commit the copied code/workflow/documentation, your configuration/registry,
and the generated `docs/code-quality/` files to the destination's **default
branch**. Add a link to your root README:

```markdown
[Code-quality dashboard](docs/code-quality/README.md)

[![Source composition](docs/code-quality/composition.svg)](docs/code-quality/README.md)
```

Assign the configuration and registry to **your own owner/team** in your
repository's `.github/CODEOWNERS`, and enable required code-owner review if
approval enforcement is needed. Do not copy the source repository's owners.
Newly discovered flags remain pending; acceptance requires owner confirmation.

Registry and history outputs record the first-parent root commit. Reusing data
from an unrelated Git history fails explicitly. This is an accidental-mixing
guard, not authentication: forks sharing that history are related, and legacy
unbound data receives its binding on the first upgrade run. Do not transfer
another component's approvals even if flag names happen to match.

## Automatic and manual runs

The copied workflow:

- Runs daily at **04:23 UTC**.
- Tests and publishes on pushes to the repository's **actual default branch**,
  whether it is `main`, `master`, `develop`, or another name.
- Offers **Actions -> Daily code quality -> Run workflow**. Select the default
  branch to publish the same report and charts on demand. Manual runs on other
  branches run tests only.
- Runs read-only tests for pull requests changing the toolkit/workflow.
- Commits updates with the destination repository's `GITHUB_TOKEN`, using
  `contents: write`, and uploads the report/configuration as a 90-day artifact.

No repository name or branch needs replacing inside the workflow. Push events
have no hardcoded source-path filter because each repository configures its own
scope. Non-default-branch pushes are skipped. Bot report pushes use
`GITHUB_TOKEN`, so they do not recursively trigger this workflow.

Enable Actions in the destination repository if necessary. Organization policy
must permit the official pinned actions, and branch rules must allow the bot's
report commits. A rejected push fails visibly; the artifact remains available.
GitHub can delay scheduled runs or disable schedules in inactive public
repositories. The workflow never synchronizes code with an upstream repository.

[Full counting rules and limitations](../../docs/code-quality/methodology.md)
