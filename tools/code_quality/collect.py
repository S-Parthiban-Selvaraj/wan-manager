#!/usr/bin/env python3
"""Collect reproducible, source-only conditional-compilation and churn metrics."""

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import hashlib
import html
import json
from pathlib import Path
import re
import subprocess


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


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ).stdout


def eligible(path):
    parts = Path(path).parts
    return (
        path.startswith("source/") and path.endswith(".c")
        and not {"test", "tests"} & set(parts)
        and path != "source/WanManager/dm_pack_datamodel.c"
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
    def __init__(self, repo, registry):
        self.repo = repo
        self.registry = registry
        self.blobs = {}
        self.snapshots = {}

    def snapshot(self, commit):
        records = git(self.repo, "ls-tree", "-r", "-z", commit, "--", "source").split(b"\0")
        files = []
        for record in filter(None, records):
            info, raw_path = record.split(b"\t", 1)
            mode, kind, blob = info.decode().split()
            path = raw_path.decode()
            if eligible(path) and kind == "blob" and mode in {"100644", "100755"}:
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


def churn(repo, records, until, paths):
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
            for record in filter(None, git(repo, *args, "--", "source").split(b"\0")):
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


def fingerprint(registry):
    # New pending inventory entries do not alter the measurement policy.
    policy = {name: entry for name, entry in registry["flags"].items() if entry != PENDING}
    return hashlib.sha256(
        Path(__file__).read_bytes() + json.dumps(policy, sort_keys=True).encode(),
    ).hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def chart(rows, path):
    panels = (
        ("Flag uses (distinct symbol per conditional directive)", [("flag_uses", "#0969da")]),
        ("Unique conditional flag candidates", [("unique_flags", "#8250df")]),
        ("Source share (%)", [("generic_pct", "#1a7f37"), ("flag_pct", "#bc4c00"),
                              ("other_conditional_pct", "#57606a")]),
    )
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="960" height="720" viewBox="0 0 960 720" role="img">',
        '<title>Daily source conditional-compilation history</title>',
        '<desc>Three independently scaled charts. Tabular values are in the Markdown report and history.json.</desc>',
        '<rect width="960" height="720" fill="#fff"/>',
        '<g font-family="sans-serif" font-size="13" fill="#24292f">',
    ]
    for index, (title, series) in enumerate(panels):
        top = 35 + index * 235
        maximum = 100 if index == 2 else max(1, max(row[key] for row in rows for key, _ in series))
        svg.append(f'<text x="65" y="{top}">{html.escape(title)}</text>')
        for tick in range(5):
            y = top + 25 + 140 * tick / 4
            value = maximum * (1 - tick / 4)
            svg.extend([
                f'<path d="M65 {y} H925" stroke="#d8dee4"/>',
                f'<text x="5" y="{y + 4}">{value:.1f}</text>',
            ])
        for key, color in series:
            points = " ".join(
                f"{65 + 860 * i / max(1, len(rows) - 1):.2f},{top + 165 - 140 * row[key] / maximum:.2f}"
                for i, row in enumerate(rows)
            )
            svg.append(f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="2"/>')
        for i in sorted({0, len(rows) // 4, len(rows) // 2, 3 * len(rows) // 4, len(rows) - 1}):
            x = 65 + 860 * i / max(1, len(rows) - 1)
            anchor = "start" if i == 0 else "end" if i == len(rows) - 1 else "middle"
            svg.append(f'<text x="{x}" y="{top + 185}" text-anchor="{anchor}">{rows[i]["date"]}</text>')
        for i, (key, color) in enumerate(series):
            svg.append(f'<text x="{65 + i * 280}" y="{top + 205}" fill="{color}">{key}</text>')
    path.write_text("\n".join(svg + ["</g></svg>\n"]))


def cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ").replace("<", "&lt;").replace(">", "&gt;")


def table(headers, rows):
    return "\n".join([
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
        *("| " + " | ".join(cell(value) for value in row) + " |" for row in rows),
    ])


def file_link(path):
    return f"[{Path(path).name}](../../{path})"


def report(latest, history, output):
    metrics = latest["metrics"]
    flags = latest["flags"]
    files = latest["files"]
    active = {name: entry for name, entry in flags.items() if entry["uses"] and entry["status"] != "excluded"}
    pending = sum(entry["status"] == "pending" for entry in active.values())
    accepted = sum(entry["status"] == "accepted" for entry in active.values())
    first, last = history["days"][0], history["days"][-1]
    monthly = {}
    for row in history["days"]:
        monthly[row["date"][:7]] = row
    samples = {row["date"]: row for row in [first, *monthly.values(), last]}
    high = sorted(files, key=lambda row: (-row["churn"]["commits_365d"], row["path"]))[:10]
    low = sorted(files, key=lambda row: (row["churn"]["commits_365d"], row["path"]))[:10]
    tangled = sorted(files, key=lambda row: (-row["max_depth"], -row["flag_pct"], row["path"]))[:10]
    quiet = sum(row["churn"]["commits_365d"] == 0 for row in files)
    lines = [
        "# WAN Manager code-quality dashboard", "",
        f"**As of {latest['date']} (UTC)** | source commit `{latest['commit']}`", "",
        "Generated by [the collector](../../tools/code_quality/collect.py). "
        "Daily measurements, not a quality score or a compiled-build coverage claim.", "",
        "[Counting rules and owner approval](methodology.md) | "
        "[Flag registry](../../tools/code_quality/flags.json) | "
        "[Daily data](history.json) | [Detailed current data](latest.json)", "",
        "## Current source composition", "",
        table(["Metric", "Value"], [
            ("Production C files (headers/tests excluded)", metrics["file_count"]),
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
        "### Owner-confirmed classification", "",
        "Product/PRD and customer categories are **unknown until reviewed**, not inferred from flag names. "
        "A zero below with pending flags does not establish absence.", "",
        table(["Controlling category", "Lines", "% of all source"], [
            (category, count, round(100 * count / metrics["total_loc"], 2) if metrics["total_loc"] else 0)
            for category, count in metrics["category_loc"].items()
        ]), "",
        "Category buckets are disjoint: any pending controller makes a line unreviewed; "
        "otherwise multiple confirmed categories make it mixed.", "",
        "## Daily timeline", "",
        f"{len(history['days'])} daily snapshots, {first['date']} through {last['date']}. "
        f"Flag uses: **{first['flag_uses']} -> {last['flag_uses']}**; "
        f"unique candidates: **{first['unique_flags']} -> {last['unique_flags']}**.", "",
        "![Daily flag-use, unique-flag and source-share timelines](history.svg)", "",
        "Month-end samples (plus first/latest day); the JSON contains every day and per-flag use counts.", "",
        table(["Date", "Uses", "Unique", "Generic %", "Flag-controlled %", "Other %"], [
            (row["date"], row["flag_uses"], row["unique_flags"], row["generic_pct"],
             row["flag_pct"], row["other_conditional_pct"])
            for row in sorted(samples.values(), key=lambda row: row["date"])
        ]), "",
        "## Change frequency", "",
        "First-parent integration commits touching **current production C paths**, including zero-change files. "
        "30/90/365-day windows end on the report date. Renames are deletion/addition, not identity tracking. "
        "High churn is a review signal; low churn is not proof of quality.", "",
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
        "Uses count a symbol once per `#if` / `#ifdef` / `#ifndef` / `#elif` directive. "
        "Controlled lines include enclosing and earlier alternative-branch conditions and **overlap between flags**. "
        "Zero-use entries retain historical discoveries/approvals; excluded entries are not in headline flag counts. "
        "All source locations and owner rationales are available in the detailed JSON.", "",
        table(["Flag (first reference)", "Uses", "Files", "Controlled lines", "Status", "Category", "Owner / approval"], [
            (
                f"[`{name}`](../../{entry['locations'][0]['path']}#L{entry['locations'][0]['line']})"
                if entry["locations"] else f"`{name}`",
                entry["uses"], len(entry["files"]), entry["controlled_loc"], entry["status"],
                entry["category"], f"{entry['owner']} {entry['approved_on']}".strip() or "Pending",
            )
            for name, entry in sorted(flags.items(), key=lambda item: (-item[1]["uses"], item[0]))
        ]), "",
        "## What to improve or measure next", "",
        f"1. **Resolve the {pending} pending active flag classifications.** Owners should identify supported "
        "product/PRD and customer requirements, record a rationale, and explicitly exclude non-build symbols. "
        "Do not auto-approve by naming convention.",
        "2. **Prioritize files combining churn and conditional complexity.** Use the two rankings above "
        "to select focused refactoring and regression tests; neither metric alone justifies removal.",
        "3. **Add a supported-build matrix and coverage per configuration.** Measure which conditional "
        "branches actually compile and execute, plus compiler-warning and sanitizer trends. Static source "
        "share cannot establish shipped-code share or test coverage.",
        "4. **Track static-analysis findings by severity and age.** Reuse native-build/Coverity results "
        "and add CodeQL results if available; show new/fixed findings rather than treating scan counts as quality.",
        "5. **Measure function complexity, duplication and size.** Combine those results with churn "
        "to rank maintainability work. Conditional nesting here is not cyclomatic complexity.",
        f"6. **Review dormant code deliberately.** {quiet} current files have zero yearly changes. "
        "Confirm their supported products and tests before declaring them stable or obsolete; consider "
        "flag last-use/removal dates and dependency freshness as follow-up metrics.", "",
        "The collector does not run builds, scan headers, evaluate macro expressions, or modify product code. "
        "Historical classification uses the current owner policy, not an assertion that approval existed in the past.", "",
    ]
    (output / "README.md").write_text("\n".join(lines))
    chart(history["days"], output / "history.svg")


def collect(repo, ref, registry_path, output, until):
    if git(repo, "rev-parse", "--is-shallow-repository").decode().strip() == "true":
        raise ValueError("Full history required; run git fetch --unshallow or use fetch-depth: 0")
    registry = load_registry(registry_path)
    policy = fingerprint(registry)
    records = ancestry(repo, ref)
    requested_start = until - timedelta(days=364)
    existing = {}
    history_path = output / "history.json"
    if history_path.exists():
        saved = json.loads(history_path.read_text())
        if saved.get("schema_version") != SCHEMA:
            raise ValueError("Unsupported history schema; migrate or explicitly regenerate the data")
        if date.fromisoformat(saved["days"][-1]["date"]) > until:
            raise ValueError("Refusing to truncate history with an earlier --until date")
        requested_start = date.fromisoformat(saved["requested_start"])
        if saved["policy_fingerprint"] == policy:
            existing = {row["date"]: row for row in saved["days"]}
    collector = Collector(repo, registry)
    days = []
    for day, commit in daily_commits(records, requested_start, until):
        old = existing.get(day)
        if old and old["commit"] == commit:
            row = old
        else:
            row = {"date": day, "commit": commit, **collector.snapshot(commit)["metrics"]}
        days.append(row)
    if not days:
        raise ValueError("No commits available on or before report date")
    current = collector.snapshot(days[-1]["commit"])
    discovered = set(current["flags"])
    for row in days:
        discovered.update(row["flags"])
    for name in sorted(discovered):
        registry["flags"].setdefault(name, dict(PENDING))
    stats = churn(repo, records, until, [item["path"] for item in current["files"]])
    latest = {
        "schema_version": SCHEMA, "date": until.isoformat(),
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
    args = parser.parse_args()
    try:
        collect(
            args.repo, args.ref, args.repo / "tools/code_quality/flags.json",
            args.repo / "docs/code-quality", args.until,
        )
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        detail = error.stderr.decode(errors="replace") if isinstance(error, subprocess.CalledProcessError) else str(error)
        parser.exit(1, f"Code-quality collection failed: {detail}\n")


if __name__ == "__main__":
    main()
