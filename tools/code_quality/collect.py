#!/usr/bin/env python3
"""Collect reproducible, source-only conditional-compilation and churn metrics."""

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
from urllib.parse import quote

from charts import churn_bars, composition, monthly_changes, trend


SCHEMA = 1
CATEGORIES = (
    "generic_feature", "product_prd", "customer", "platform", "toolchain",
    "test_debug", "unreviewed", "mixed",
)
PENDING = {
    "status": "pending", "category": "unreviewed", "owner": "",
    "approved_on": "", "reason": "",
}
LITERALS_COMMENTS = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|/\*.*?\*/|//[^\n]*',
    re.DOTALL,
)
TOKENS = re.compile(r'\b(?:0[xX][0-9a-fA-F]+|\d[\w.]*|[A-Za-z_]\w*)\b')
IDENTIFIER = re.compile(r"[A-Za-z_]\w*\Z", re.ASCII)
DIRECTIVE = re.compile(r"^\s*#\s*(\w+)(.*)$")
CONFIG_KEYS = {"schema_version", "project_name", "source_roots", "exclude_dirs", "exclude_paths"}


def git(repo, *args):
    return subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(repo), *args], check=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ).stdout


def load_config(path):
    if not path.exists():
        raise ValueError(f"Missing {path}; run collect.py --init for this repository first")
    config = json.loads(path.read_text())
    if not isinstance(config, dict) or set(config) != CONFIG_KEYS or config["schema_version"] != SCHEMA:
        raise ValueError("Invalid configuration keys or schema; see tools/code_quality/README.md")
    name = config["project_name"]
    if not isinstance(name, str) or not name.strip() or any(ord(char) < 32 for char in name):
        raise ValueError("project_name must be a nonempty, single-line string")
    for key in ("source_roots", "exclude_dirs", "exclude_paths"):
        values = config[key]
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ValueError(f"{key} must be a list of relative paths or directory names")
        for value in values:
            path_value = PurePosixPath(value)
            if (
                not value or path_value.is_absolute() or ".." in path_value.parts
                or path_value.as_posix() != value or "\\" in value
                or any(ord(char) < 32 for char in value)
                or (key == "exclude_dirs" and ("/" in value or value == "."))
            ):
                raise ValueError(f"Invalid {key} entry: {value!r}; use normalized repository-relative POSIX paths")
    if not config["source_roots"]:
        raise ValueError("source_roots must contain at least one path (use '.' for the repository root)")
    return config


def initialize(repo):
    config_path = repo / "tools/code_quality/config.json"
    registry_path = repo / "tools/code_quality/flags.json"
    output = repo / "docs/code-quality"
    existing = [
        path for path in [
            config_path, registry_path, output / "README.md", output / "history.json",
            output / "latest.json", *output.glob("*.svg"),
        ] if path.exists()
    ]
    if existing:
        raise ValueError(
            "Initialization refuses to overwrite existing configuration, approvals or report data: "
            + ", ".join(str(path) for path in existing)
            + ". For a new repository, copy only code, workflow and documentation."
        )
    config_path.parent.mkdir(parents=True, exist_ok=True)
    write_json(config_path, {
        "schema_version": SCHEMA, "project_name": repo.name, "source_roots": ["."],
        "exclude_dirs": ["test", "tests", "vendor", "third_party", "build", "generated"],
        "exclude_paths": [],
    })
    write_json(registry_path, {"schema_version": SCHEMA, "flags": {}})
    print(
        f"Initialized {config_path} and an empty flag registry. "
        "Review the source roots/exclusions, then run collect.py without --init to backfill history."
    )


def in_path(path, root):
    return root == "." or path == root or path.startswith(root + "/")


def eligible(path, config):
    parts = Path(path).parts
    return (
        path.endswith(".c") and any(in_path(path, root) for root in config["source_roots"])
        and not set(config["exclude_dirs"]) & set(parts[:-1])
        and not any(in_path(path, excluded) for excluded in config["exclude_paths"])
    )


def strip_comments(text):
    def replace(match):
        token = match.group()
        if token.startswith(("//", "/*")):
            return "".join("\n" if char == "\n" else " " for char in token)
        return token
    return LITERALS_COMMENTS.sub(replace, text)


def symbols(expression):
    expression = LITERALS_COMMENTS.sub(" ", expression)
    return {
        token for token in TOKENS.findall(expression)
        if IDENTIFIER.fullmatch(token) and token != "defined"
    }


def scan(text):
    """Count logical SLOC, retaining physical line numbers for flag references."""
    # Translation-phase splicing precedes comment removal, including // comments.
    logical = []
    line_numbers = []
    buffer = ""
    start = 1
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        if not buffer:
            start = number
        if line.endswith("\\\n") or line.endswith("\\\r\n"):
            buffer += line.rstrip("\r\n")[:-1]
        else:
            logical.append(buffer + line)
            line_numbers.append(start)
            buffer = ""
    if buffer:
        logical.append(buffer)
        line_numbers.append(start)
    cleaned = strip_comments("".join(logical)).splitlines()
    contexts = Counter()
    uses = Counter()
    locations = {}
    stack = []
    maximum = 0
    for number, line in zip(line_numbers, cleaned):
        match = DIRECTIVE.match(line)
        if match:
            kind, expression = match.groups()
            if kind in {"if", "ifdef", "ifndef", "elif"}:
                names = symbols(expression)
                if kind in {"ifdef", "ifndef"} and len(names) != 1:
                    raise ValueError(f"Invalid #{kind} at line {number}")
                uses.update(names)
                for name in names:
                    locations.setdefault(name, []).append(number)
                if kind == "elif":
                    if not stack or stack[-1]["else"]:
                        raise ValueError(f"Unmatched #elif at line {number}")
                    # Later alternatives depend on all previous tests being false.
                    stack[-1]["names"].update(names)
                else:
                    stack.append({"names": set(names), "else": False})
                    maximum = max(maximum, len(stack))
            elif kind == "else":
                if not stack or stack[-1]["else"]:
                    raise ValueError(f"Unmatched #else at line {number}")
                stack[-1]["else"] = True
            elif kind == "endif":
                if not stack:
                    raise ValueError(f"Unmatched #endif at line {number}")
                stack.pop()
            continue
        if line.strip():
            names = frozenset().union(*(frame["names"] for frame in stack))
            contexts[(bool(stack), names)] += 1
    if stack:
        raise ValueError("Unclosed preprocessor conditional")
    return {
        "contexts": contexts, "uses": uses, "locations": locations,
        "max_depth": maximum,
    }


def load_registry(path):
    registry = json.loads(path.read_text())
    if registry.get("schema_version") != SCHEMA or not isinstance(registry.get("flags"), dict):
        raise ValueError("Unsupported flag registry schema")
    for name, entry in registry["flags"].items():
        if not IDENTIFIER.fullmatch(name) or set(entry) != set(PENDING):
            raise ValueError(f"Invalid registry entry: {name}")
        if not all(isinstance(value, str) for value in entry.values()):
            raise ValueError(f"Registry values must be strings: {name}")
        if entry["status"] == "pending":
            if entry != PENDING:
                raise ValueError(f"Pending flag must remain unreviewed: {name}")
        elif entry["status"] in {"accepted", "excluded", "deprecated"}:
            if entry["category"] not in CATEGORIES[:-2]:
                raise ValueError(f"Owner must classify reviewed flag: {name}")
            if not entry["owner"].strip() or not entry["reason"].strip():
                raise ValueError(f"Owner and rationale required: {name}")
            if date.fromisoformat(entry["approved_on"]) > datetime.now(timezone.utc).date():
                raise ValueError(f"Future approval date: {name}")
        else:
            raise ValueError(f"Invalid flag status: {name}")
    return registry


def summarize(parsed, registry):
    flags = registry["flags"]
    excluded = {name for name, entry in flags.items() if entry["status"] == "excluded"}
    metrics = {
        "total_loc": 0, "generic_loc": 0, "flag_loc": 0,
        "other_conditional_loc": 0, "max_depth": parsed["max_depth"],
        "category_loc": dict.fromkeys(CATEGORIES, 0),
    }
    controlled = Counter()
    for (conditional, names), count in parsed["contexts"].items():
        metrics["total_loc"] += count
        active = names - excluded
        if not conditional:
            metrics["generic_loc"] += count
        elif not active:
            metrics["other_conditional_loc"] += count
        else:
            metrics["flag_loc"] += count
            controlled.update({name: count for name in active})
            categories = {flags.get(name, PENDING)["category"] for name in active}
            category = (
                "unreviewed" if "unreviewed" in categories
                else next(iter(categories)) if len(categories) == 1 else "mixed"
            )
            metrics["category_loc"][category] += count
    metrics["flags"] = {
        name: count for name, count in sorted(parsed["uses"].items())
        if name not in excluded
    }
    metrics["flag_uses"] = sum(metrics["flags"].values())
    metrics["unique_flags"] = len(metrics["flags"])
    for key in ("generic", "flag", "other_conditional"):
        metrics[f"{key}_pct"] = round(
            100 * metrics[f"{key}_loc"] / metrics["total_loc"], 2,
        ) if metrics["total_loc"] else 0.0
    return metrics, controlled


class Collector:
    def __init__(self, repo, registry, config):
        self.repo = repo
        self.registry = registry
        self.config = config
        self.blobs = {}
        self.snapshots = {}

    def snapshot(self, commit):
        records = git(self.repo, "ls-tree", "-r", "-z", commit, "--", *self.config["source_roots"]).split(b"\0")
        files = []
        for record in filter(None, records):
            info, raw_path = record.split(b"\t", 1)
            mode, kind, blob = info.decode().split()
            path = raw_path.decode()
            if eligible(path, self.config) and kind == "blob" and mode in {"100644", "100755"}:
                files.append((path, blob))
        key = tuple(files)
        if key in self.snapshots:
            return self.snapshots[key]
        combined = {"contexts": Counter(), "uses": Counter(), "max_depth": 0}
        file_metrics = []
        flag_details = {}
        for path, blob in files:
            if blob not in self.blobs:
                try:
                    self.blobs[blob] = scan(git(self.repo, "cat-file", "blob", blob).decode("utf-8"))
                except (ValueError, UnicodeError) as error:
                    raise ValueError(f"{commit}:{path}: {error}") from error
            parsed = self.blobs[blob]
            metrics, controlled = summarize(parsed, self.registry)
            file_metrics.append({"path": path, **metrics})
            combined["contexts"].update(parsed["contexts"])
            combined["uses"].update(parsed["uses"])
            combined["max_depth"] = max(combined["max_depth"], parsed["max_depth"])
            for name, uses in parsed["uses"].items():
                detail = flag_details.setdefault(name, {
                    "uses": 0, "controlled_loc": 0, "files": [],
                    "locations": [],
                })
                detail["uses"] += uses
                detail["controlled_loc"] += controlled[name]
                detail["files"].append(path)
                detail["locations"].extend(
                    {"path": path, "line": line} for line in parsed["locations"][name]
                )
        metrics, _ = summarize(combined, self.registry)
        result = {
            "metrics": {**metrics, "file_count": len(files)},
            "files": file_metrics, "flags": flag_details,
        }
        self.snapshots[key] = result
        return result


def ancestry(repo, ref):
    records = []
    effective = 0
    for line in git(repo, "rev-list", "--first-parent", "--reverse", "--timestamp", ref).decode().splitlines():
        timestamp, commit = line.split()
        # A backdated child cannot precede its first-parent ancestor.
        effective = max(effective, int(timestamp))
        records.append((effective, commit))
    return records


def daily_commits(records, start, until):
    index = 0
    commit = None
    day = start
    while day <= until:
        cutoff = int(datetime.combine(
            day + timedelta(days=1), datetime.min.time(), timezone.utc,
        ).timestamp())
        while index < len(records) and records[index][0] < cutoff:
            commit = records[index][1]
            index += 1
        if commit is not None:
            yield day.isoformat(), commit
        day += timedelta(days=1)


def churn(repo, records, until, paths, config):
    stats = {
        path: {"commits_30d": 0, "commits_90d": 0, "commits_365d": 0,
               "added_365d": 0, "deleted_365d": 0, "last_changed": None}
        for path in paths
    }
    previous = None
    for timestamp, commit in records:
        day = datetime.fromtimestamp(timestamp, timezone.utc).date()
        age = (until - day).days
        if 0 <= age < 365:
            args = (
                ["diff", "--numstat", "-z", "--no-renames", previous, commit]
                if previous else
                ["diff-tree", "--root", "--no-commit-id", "-r", "--numstat", "-z", "--no-renames", commit]
            )
            for record in filter(None, git(repo, *args, "--", *config["source_roots"]).split(b"\0")):
                added, deleted, raw_path = record.decode().split("\t", 2)
                if raw_path not in stats:
                    continue
                if added == "-" or deleted == "-":
                    raise ValueError(f"Binary production source in history: {raw_path}")
                item = stats[raw_path]
                for window in (30, 90, 365):
                    if age < window:
                        item[f"commits_{window}d"] += 1
                item["added_365d"] += int(added)
                item["deleted_365d"] += int(deleted)
                item["last_changed"] = day.isoformat()
        previous = commit
    return stats


def fingerprint(registry, config):
    # New pending inventory entries do not alter the measurement policy.
    policy = {name: entry for name, entry in registry["flags"].items() if entry != PENDING}
    scope = {key: config[key] for key in ("source_roots", "exclude_dirs", "exclude_paths")}
    return hashlib.sha256(
        Path(__file__).read_bytes() + json.dumps({"flags": policy, "scope": scope}, sort_keys=True).encode(),
    ).hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ").replace("<", "&lt;").replace(">", "&gt;")


def table(headers, rows):
    return "\n".join([
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
        *("| " + " | ".join(cell(value) for value in row) + " |" for row in rows),
    ])


def file_link(path):
    name = Path(path).name.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    return f"[{name}](../../{quote(path, safe='/')})"


def report(latest, history, output):
    metrics = latest["metrics"]
    flags = latest["flags"]
    files = latest["files"]
    active = {name: entry for name, entry in flags.items() if entry["uses"] and entry["status"] != "excluded"}
    pending = sum(entry["status"] == "pending" for entry in active.values())
    accepted = sum(entry["status"] == "accepted" for entry in active.values())
    first, last = history["days"][0], history["days"][-1]
    changes = [
        (previous, row) for previous, row in zip(history["days"], history["days"][1:])
        if previous["flag_uses"] != row["flag_uses"]
    ]
    recent = history["days"][-365:]
    recent_changes = sum(before["flag_uses"] != after["flag_uses"] for before, after in zip(recent, recent[1:]))
    monthly = {}
    for row in history["days"]:
        monthly[row["date"][:7]] = row
    samples = {row["date"]: row for row in [first, *monthly.values(), last]}
    high = sorted(files, key=lambda row: (-row["churn"]["commits_365d"], row["path"]))[:10]
    low = sorted(files, key=lambda row: (row["churn"]["commits_365d"], row["path"]))[:10]
    tangled = sorted(files, key=lambda row: (-row["max_depth"], -row["flag_pct"], row["path"]))[:10]
    quiet = sum(row["churn"]["commits_365d"] == 0 for row in files)
    lines = [
        f"# {cell(latest['project_name'])} code-quality dashboard", "",
        f"**As of {latest['date']} (UTC)** | source commit `{latest['commit']}`", "",
        "Generated by [the collector](../../tools/code_quality/collect.py). "
        "Daily measurements, not a quality score or a compiled-build coverage claim.", "",
        "[Counting rules and owner approval](methodology.md) | "
        "[Repository configuration](../../tools/code_quality/config.json) | "
        "[Flag registry](../../tools/code_quality/flags.json) | "
        "[Daily data](history.json) | [Detailed current data](latest.json)", "",
        "## At a glance", "",
        "[![Source composition and owner review doughnut charts](composition.svg)](composition.svg)", "",
        "> Click any chart to open the full-size SVG. Charts render directly in GitHub Markdown; "
        "no GitHub Pages site, JavaScript or external chart service is needed.", "",
        "<details><summary>Exact current metrics and counting definitions</summary>", "",
        table(["Metric", "Value"], [
            ("In-scope production C files (headers excluded)", metrics["file_count"]),
            ("Nonblank, noncomment logical source lines", metrics["total_loc"]),
            ("Generic / unconditional lines", f"{metrics['generic_loc']} ({metrics['generic_pct']}%)"),
            ("Named-flag-controlled lines", f"{metrics['flag_loc']} ({metrics['flag_pct']}%)"),
            ("Other conditional lines (constants / excluded symbols)", f"{metrics['other_conditional_loc']} ({metrics['other_conditional_pct']}%)"),
            ("Flag uses / unique flag candidates", f"{metrics['flag_uses']} / {metrics['unique_flags']}"),
            ("Owner-accepted / pending active flags", f"{accepted} / {pending}"),
            ("Maximum conditional nesting", metrics["max_depth"]),
        ]), "",
        "**Generic means outside every preprocessor conditional**, not product-independent semantics. "
        "Both branches count as source; directives do not. A generic-feature flag still controls conditional code. "
        "Candidates include compiler and local macros until an owner explicitly classifies or excludes them.", "",
        "The repository configuration selects source roots and exclusions. These same scope rules "
        "apply to current metrics, every historical snapshot, and file-change rankings.", "",
        "</details>", "",
        "### Owner-confirmed classification", "",
        "Product/PRD and customer categories are **unknown until reviewed**, not inferred from flag names. "
        "A zero below with pending flags does not establish absence.", "",
        table(["Controlling category", "Lines", "% of all source"], [
            (category, count, round(100 * count / metrics["total_loc"], 2) if metrics["total_loc"] else 0)
            for category, count in metrics["category_loc"].items()
        ]), "",
        "Category buckets are disjoint: any pending controller makes a line unreviewed; "
        "otherwise multiple confirmed categories make it mixed.", "",
        "## Two-year daily history", "",
        f"{len(history['days'])} daily snapshots, {first['date']} through {last['date']}. "
        f"Flag uses: **{first['flag_uses']} -> {last['flag_uses']}**; "
        f"unique candidates: **{first['unique_flags']} -> {last['unique_flags']}**.", "",
        "**How this was collected:** no weekly checkouts. The script reads Git objects "
        "(`rev-list`, `ls-tree`, `cat-file`) for the last first-parent commit on each UTC day. "
        f"These {len(history['days'])} dates select {len({row['commit'] for row in history['days']})} distinct "
        "Git revisions; identical source blobs are parsed once per run. Days without changes carry "
        "the same values forward. Today's snapshot is provisional.", "",
        "**Why the old graph looked flat:** its zero-based y-axis compressed small changes, and "
        "three plots shared one small image. These plots are separate 1600 x 900 SVGs with "
        "explicitly labeled, zoomed y-axes. Flat stretches still mean unchanged measurements, not missing samples.", "",
        "### Build-flag use count", "",
        "[![Two-year daily flag usage with a zoomed y-axis](history.svg)](history.svg)", "",
        f"The total changed on **{len(changes)} days** across this history. In the latest "
        f"{len(recent)} snapshots, it ranged from **{min(row['flag_uses'] for row in recent)} "
        f"to {max(row['flag_uses'] for row in recent)}**, changing on **{recent_changes} days**.", "",
        "<details><summary>Zoom further: last 365 daily snapshots</summary>", "",
        "[![Last 365 snapshots of flag usage](recent-usage.svg)](recent-usage.svg)", "",
        "</details>", "",
        "### Unique flag candidates", "",
        "[![Two-year unique flag count with a zoomed y-axis](unique-flags.svg)](unique-flags.svg)", "",
        "### Generic / unconditional source share", "",
        "[![Two-year generic code percentage with a zoomed y-axis](source-share.svg)](source-share.svg)", "",
        "### When the total moved", "",
        "[![Monthly positive and negative daily net flag changes](monthly-changes.svg)](monthly-changes.svg)", "",
        "Largest daily net changes (not gross edits; multiple changes in one day can cancel out):", "",
        table(["Date", "Before", "After", "Uses delta", "Unique delta", "Selected commit"], [
            (row["date"], previous["flag_uses"], row["flag_uses"],
             f"{row['flag_uses'] - previous['flag_uses']:+d}",
             f"{row['unique_flags'] - previous['unique_flags']:+d}", f"`{row['commit'][:12]}`")
            for previous, row in sorted(changes, key=lambda pair: (-abs(pair[1]["flag_uses"] - pair[0]["flag_uses"]), pair[1]["date"]))[:10]
        ]), "",
        "<details><summary>Month-end values and accessible tabular history</summary>", "",
        "Month-end samples (plus first/latest day); the JSON contains every day and per-flag use counts.", "",
        table(["Date", "Uses", "Unique", "Generic %", "Flag-controlled %", "Other %"], [
            (row["date"], row["flag_uses"], row["unique_flags"], row["generic_pct"],
             row["flag_pct"], row["other_conditional_pct"])
            for row in sorted(samples.values(), key=lambda row: row["date"])
        ]), "", "</details>", "",
        "## Change frequency", "",
        "First-parent integration commits touching **current production C paths**, including zero-change files. "
        "30/90/365-day windows end on the report date. Renames are deletion/addition, not identity tracking. "
        "High churn is a review signal; low churn is not proof of quality.", "",
        "[![Most frequently changed production files](churn.svg)](churn.svg)", "",
    ]
    for title, selected in [("Most frequently changed", high), ("Least frequently changed", low)]:
        lines += [
            f"### {title}", "",
            table(["File", "30d", "90d", "365d", "+ / - lines (365d)", "Flag-controlled %"], [
                (file_link(row["path"]), row["churn"]["commits_30d"], row["churn"]["commits_90d"],
                 row["churn"]["commits_365d"],
                 f"{row['churn']['added_365d']} / {row['churn']['deleted_365d']}", row["flag_pct"])
                for row in selected
            ]), "",
        ]
    lines += [
        f"**{quiet} of {len(files)} current files had no changes in the last 365 days.**", "",
        "### Conditional-complexity review targets", "",
        table(["File", "Max nesting", "Flag-controlled %", "Unique flags", "365d changes"], [
            (file_link(row["path"]), row["max_depth"], row["flag_pct"], row["unique_flags"],
             row["churn"]["commits_365d"]) for row in tangled
        ]), "",
        "## Flag inventory and acceptance", "",
        "<details><summary>Expand all flags, source references and owner-review status</summary>", "",
        "Uses count a symbol once per `#if` / `#ifdef` / `#ifndef` / `#elif` directive. "
        "Controlled lines include enclosing and earlier alternative-branch conditions and **overlap between flags**. "
        "Zero-use entries retain historical discoveries/approvals; excluded entries are not in headline flag counts. "
        "All source locations and owner rationales are available in the detailed JSON.", "",
        table(["Flag (first reference)", "Uses", "Files", "Controlled lines", "Status", "Category", "Owner / approval"], [
            (
                f"[`{name}`](../../{quote(entry['locations'][0]['path'], safe='/')}#L{entry['locations'][0]['line']})"
                if entry["locations"] else f"`{name}`",
                entry["uses"], len(entry["files"]), entry["controlled_loc"], entry["status"],
                entry["category"], f"{entry['owner']} {entry['approved_on']}".strip() or "Pending",
            )
            for name, entry in sorted(flags.items(), key=lambda item: (-item[1]["uses"], item[0]))
        ]), "", "</details>", "",
        "## What to improve or measure next", "",
        f"1. **Resolve the {pending} pending active flag classifications.** Owners should identify supported "
        "product/PRD and customer requirements, record a rationale, and explicitly exclude non-build symbols. "
        "Do not auto-approve by naming convention.",
        "2. **Prioritize files combining churn and conditional complexity.** Use the two rankings above "
        "to select focused refactoring and regression tests; neither metric alone justifies removal.",
        "3. **Add a supported-build matrix and coverage per configuration.** Measure which conditional "
        "branches actually compile and execute, plus compiler-warning and sanitizer trends. Static source "
        "share cannot establish shipped-code share or test coverage.",
        "4. **Track static-analysis findings by severity and age.** Reuse existing analysis jobs "
        "(for example Coverity or CodeQL); show new/fixed findings rather than treating scan counts as quality.",
        "5. **Measure function complexity, duplication and size.** Combine those results with churn "
        "to rank maintainability work. Conditional nesting here is not cyclomatic complexity.",
        f"6. **Review dormant code deliberately.** {quiet} current files have zero yearly changes. "
        "Confirm their supported products and tests before declaring them stable or obsolete; consider "
        "flag last-use/removal dates and dependency freshness as follow-up metrics.", "",
        "The collector does not run builds, scan headers, evaluate macro expressions, or modify product code. "
        "Historical classification uses the current owner policy, not an assertion that approval existed in the past.", "",
    ]
    (output / "README.md").write_text("\n".join(lines))
    composition(metrics, Counter(entry["status"] for entry in active.values()), output / "composition.svg")
    trend(history["days"], "flag_uses", "Build-flag usage | two-year daily history", "#2563eb", output / "history.svg")
    trend(recent, "flag_uses", "Build-flag usage | last 365 snapshots", "#0891b2", output / "recent-usage.svg")
    trend(history["days"], "unique_flags", "Unique flag candidates | daily history", "#7c3aed", output / "unique-flags.svg")
    trend(history["days"], "generic_pct", "Generic / unconditional code share", "#0d9488", output / "source-share.svg", percentage=True)
    monthly_changes(history["days"], output / "monthly-changes.svg")
    churn_bars(files, output / "churn.svg")


def collect(repo, ref, registry_path, output, until):
    if git(repo, "rev-parse", "--is-shallow-repository").decode().strip() == "true":
        raise ValueError("Full history required; run git fetch --unshallow or use fetch-depth: 0")
    config = load_config(repo / "tools/code_quality/config.json")
    registry = load_registry(registry_path)
    policy = fingerprint(registry, config)
    records = ancestry(repo, ref)
    repository_root = records[0][1]
    if registry.get("repository_root", repository_root) != repository_root:
        raise ValueError("Flag registry belongs to a different Git history; initialize a fresh registry for this repository")
    requested_start = until - timedelta(days=729)
    existing = {}
    history_path = output / "history.json"
    if history_path.exists():
        saved = json.loads(history_path.read_text())
        if saved.get("schema_version") != SCHEMA:
            raise ValueError("Unsupported history schema; migrate or explicitly regenerate the data")
        if saved.get("repository_root", repository_root) != repository_root:
            raise ValueError("Report belongs to a different Git history; do not copy another repository's generated data")
        if date.fromisoformat(saved["days"][-1]["date"]) > until:
            raise ValueError("Refusing to truncate history with an earlier --until date")
        requested_start = min(requested_start, date.fromisoformat(saved["requested_start"]))
        if saved["policy_fingerprint"] == policy:
            existing = {row["date"]: row for row in saved["days"]}
    collector = Collector(repo, registry, config)
    selected = list(daily_commits(records, requested_start, until))
    if not selected:
        raise ValueError("No commits available on or before report date")
    current = collector.snapshot(selected[-1][1])
    if not current["files"]:
        raise ValueError("No eligible C files at the report date; check source_roots and exclusions in tools/code_quality/config.json")
    days = []
    for day, commit in selected:
        old = existing.get(day)
        if old and old["commit"] == commit:
            row = old
        else:
            row = {"date": day, "commit": commit, **collector.snapshot(commit)["metrics"]}
        days.append(row)
    discovered = set(current["flags"])
    for row in days:
        discovered.update(row["flags"])
    for name in sorted(discovered):
        registry["flags"].setdefault(name, dict(PENDING))
    stats = churn(repo, records, until, [item["path"] for item in current["files"]], config)
    registry["repository_root"] = repository_root
    latest = {
        "schema_version": SCHEMA, "date": until.isoformat(),
        "project_name": config["project_name"], "configuration": config,
        "repository_root": repository_root,
        "commit": days[-1]["commit"], "metrics": current["metrics"],
        "files": [{**item, "churn": stats[item["path"]]} for item in current["files"]],
        "flags": {
            name: {
                **entry,
                **current["flags"].get(name, {
                    "uses": 0, "controlled_loc": 0, "files": [], "locations": [],
                }),
            }
            for name, entry in sorted(registry["flags"].items())
        },
    }
    history = {
        "schema_version": SCHEMA, "policy_fingerprint": policy,
        "repository_root": repository_root,
        "requested_start": requested_start.isoformat(), "days": days,
    }
    output.mkdir(parents=True, exist_ok=True)
    write_json(registry_path, registry)
    write_json(history_path, history)
    write_json(output / "latest.json", latest)
    report(latest, history, output)
    print(
        f"{len(days)} daily snapshots; {len(collector.blobs)} source blobs scanned; "
        f"{latest['metrics']['flag_uses']} uses / {latest['metrics']['unique_flags']} unique candidates; "
        f"{latest['metrics']['generic_pct']}% generic"
    )
    return latest, history


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--until", type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    parser.add_argument("--init", action="store_true", help="Create repository configuration and an empty flag registry without overwriting existing data")
    args = parser.parse_args()
    try:
        args.repo = args.repo.resolve()
        top_level = Path(git(args.repo, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        if top_level != args.repo:
            raise ValueError("--repo must point to the Git repository root")
        if args.init:
            initialize(args.repo)
            return
        collect(
            args.repo, args.ref, args.repo / "tools/code_quality/flags.json",
            args.repo / "docs/code-quality", args.until,
        )
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        detail = error.stderr.decode(errors="replace") if isinstance(error, subprocess.CalledProcessError) else str(error)
        parser.exit(1, f"Code-quality collection failed: {detail}\n")


if __name__ == "__main__":
    main()
