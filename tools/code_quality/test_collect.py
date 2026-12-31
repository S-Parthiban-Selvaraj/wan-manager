from datetime import date
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

from charts import churn_bars, composition, monthly_changes, trend, trend_bounds
from collect import PENDING, collect, load_registry, scan, summarize


def registry(**entries):
    return {"schema_version": 1, "flags": entries}


def reviewed(category="product_prd", status="accepted"):
    return {
        "status": status, "category": category, "owner": "@owner",
        "approved_on": "2020-01-01", "reason": "Owner confirmation in review.",
    }


class SourceTests(unittest.TestCase):
    def test_nested_alternatives_are_disjoint_but_per_flag_counts_overlap(self):
        parsed = scan(
            "int generic;\n"
            "#if defined(A) || defined(A)\n"
            "int first;\n"
            "#elif defined(B)\n"
            "int second;\n"
            "#ifdef C\n"
            "int nested;\n"
            "#endif\n"
            "#else\n"
            "int fallback;\n"
            "#endif\n"
            "#if 0\n"
            "int disabled;\n"
            "#endif\n"
        )
        metrics, controlled = summarize(parsed, registry(
            A=reviewed(), B=reviewed("customer"), C=dict(PENDING),
        ))
        self.assertEqual(metrics["total_loc"], 6)
        self.assertEqual(
            (metrics["generic_loc"], metrics["flag_loc"], metrics["other_conditional_loc"]),
            (1, 4, 1),
        )
        self.assertEqual(metrics["flags"], {"A": 1, "B": 1, "C": 1})
        self.assertEqual(dict(controlled), {"A": 4, "B": 3, "C": 1})
        self.assertEqual(metrics["category_loc"]["product_prd"], 1)
        self.assertEqual(metrics["category_loc"]["mixed"], 2)
        self.assertEqual(metrics["category_loc"]["unreviewed"], 1)
        self.assertEqual(metrics["max_depth"], 2)

    def test_comments_literals_numbers_and_continuations(self):
        parsed = scan(
            "/* #if FALSE_FLAG\ncontinued comment */\n"
            'char *url = "https://host/*not-comment*/";\n'
            "// ignored continuation \\\n#ifdef ALSO_FALSE\n"
            "#if defined(A) && \\\n"
            "    A > 0xAB && 10UL /* NOT_A_FLAG */\n"
            "int x = \\\n1;\n"
            "#endif\n"
            '#if B == \'x\' // STRING_NOT_A_FLAG\n'
            "char quote = '\\'';\n"
            "#endif\n"
        )
        metrics, _ = summarize(parsed, registry())
        self.assertEqual(metrics["flags"], {"A": 1, "B": 1})
        self.assertEqual(metrics["total_loc"], 3)
        self.assertEqual(metrics["generic_loc"], 1)
        self.assertEqual(parsed["locations"], {"A": [6], "B": [11]})

    def test_excluded_symbols_do_not_turn_conditional_code_generic(self):
        parsed = scan("#ifdef COMPILER\nint x;\n#else\nint y;\n#endif\n")
        metrics, _ = summarize(parsed, registry(
            COMPILER=reviewed("toolchain", "excluded"),
        ))
        self.assertEqual(metrics["generic_loc"], 0)
        self.assertEqual(metrics["other_conditional_loc"], 2)
        self.assertEqual(metrics["flag_uses"], 0)

    def test_unbalanced_and_invalid_directives_fail(self):
        for source in ("#endif\n", "#if A\nx;\n", "#elif A\n", "#else\n",
                       "#if A\n#else\n#else\n#endif\n",
                       "#if A\n#else\n#elif B\n#endif\n", "#ifdef\n#endif\n"):
            with self.subTest(source=source), self.assertRaises(ValueError):
                scan(source)

    def test_approval_metadata_is_required(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "flags.json"
            for entry in (
                {**reviewed(), "owner": ""},
                {**reviewed(), "approved_on": ""},
                {**reviewed(), "approved_on": "9999-01-01"},
                {**reviewed(), "reason": ""},
                {**reviewed(), "category": "unreviewed"},
                {**PENDING, "category": "product_prd"},
            ):
                path.write_text(json.dumps(registry(A=entry)))
                with self.subTest(entry=entry), self.assertRaises(ValueError):
                    load_registry(path)
            path.write_text(json.dumps(registry(A=reviewed())))
            self.assertEqual(load_registry(path)["flags"]["A"]["status"], "accepted")


class ChartTests(unittest.TestCase):
    def test_zoom_reveals_small_changes_without_interpolation(self):
        lower, upper, _ = trend_bounds([679, 725])
        self.assertGreater(lower, 0)
        self.assertLessEqual(lower, 679)
        self.assertGreaterEqual(upper, 725)
        self.assertLess(upper - lower, 100)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trend.svg"
            rows = [
                {"date": "2026-01-01", "flag_uses": 680},
                {"date": "2026-01-02", "flag_uses": 680},
                {"date": "2026-01-03", "flag_uses": 725},
            ]
            trend(rows, "flag_uses", "Flags & changes", "#2563eb", path)
            root = ET.parse(path).getroot()
            self.assertGreaterEqual(int(root.get("width")), 1600)
            self.assertGreaterEqual(int(root.get("height")), 900)
            namespace = {"s": "http://www.w3.org/2000/svg"}
            line = root.find(".//s:path[@stroke='#2563eb']", namespace)
            self.assertIn("H", line.get("d"))
            self.assertIn("V", line.get("d"))
            self.assertNotIn("L", line.get("d"))
            self.assertEqual(len(root.findall(".//s:circle", namespace)), 2)
            labels = " ".join(root.itertext())
            self.assertIn("ZOOMED Y-AXIS", labels)
            self.assertIn("1 days with a change", labels)
            self.assertIn("+45 uses", labels)

    def test_constant_boundary_and_single_day_series(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "single.svg"
            for value in (0, 100):
                lower, upper, _ = trend_bounds([value, value], percentage=True)
                self.assertLess(lower, upper)
                self.assertLessEqual(lower, value)
                self.assertGreaterEqual(upper, value)
                self.assertGreaterEqual(lower, 0)
                self.assertLessEqual(upper, 100)
                trend([{"date": "2026-01-01", "generic_pct": value}],
                      "generic_pct", "Generic", "#0d9488", path, percentage=True)
                ET.parse(path)
                self.assertNotIn("nan", path.read_text().lower())

    def test_empty_and_fully_pending_pies_and_empty_churn(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pie.svg"
            metrics = {"generic_loc": 0, "flag_loc": 0, "other_conditional_loc": 0}
            for pending in (0, 5):
                composition(metrics, {"pending": pending, "accepted": 0, "deprecated": 0}, path)
                labels = " ".join(ET.parse(path).getroot().itertext())
                self.assertIn("NO DATA", labels)
                self.assertIn("0 / 0.00%", labels)
                if pending:
                    self.assertIn("5 / 100.00%", labels)
            churn_bars([], path)
            ET.parse(path)

    def test_monthly_bars_do_not_count_baseline_and_preserve_both_directions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "changes.svg"
            monthly_changes([
                {"date": "2026-01-01", "flag_uses": 800},
                {"date": "2026-01-02", "flag_uses": 810},
                {"date": "2026-01-03", "flag_uses": 805},
            ], path)
            labels = " ".join(ET.parse(path).getroot().itertext())
            self.assertIn("2026-01: +10", labels)
            self.assertIn("2026-01: -5", labels)
            self.assertNotIn("+800", labels)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.run_git("init", "-b", "main")
        self.run_git("config", "user.name", "Quality Test")
        self.run_git("config", "user.email", "quality-test@example.invalid")
        self.registry_path = self.repo / "flags.json"
        self.registry_path.write_text(json.dumps(registry()))
        self.output = self.repo / "report"

    def run_git(self, *args, day=None):
        env = os.environ.copy()
        if day:
            env.update(GIT_AUTHOR_DATE=f"{day}T12:00:00+00:00",
                       GIT_COMMITTER_DATE=f"{day}T12:00:00+00:00")
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], env=env, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ).stdout.decode().strip()

    def put(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, day):
        self.run_git("add", "source")
        self.run_git("commit", "-m", f"Source on {day}", day=day)
        return self.run_git("rev-parse", "HEAD")

    def collect(self, day="2026-12-31"):
        return collect(self.repo, "HEAD", self.registry_path, self.output, date.fromisoformat(day))

    def test_backfill_exclusions_churn_incremental_and_policy_rebuild(self):
        self.put("source/main.c", "int base;\n#ifdef A\nint a;\n#else\nint b;\n#endif\n")
        self.put("source/quiet.c", "int quiet;\n")
        self.put("source/ignored.h", "#ifndef HEADER_GUARD\n#define HEADER_GUARD\n#ifdef HEADER_FLAG\nint h;\n#endif\n#endif\n")
        self.put("source/test/test.c", "#ifdef TEST_FLAG\nint test;\n#endif\n")
        self.put("source/WanManager/dm_pack_datamodel.c", "#ifdef GENERATED_FLAG\nint x;\n#endif\n")
        baseline = self.commit("2024-12-01")
        self.put("source/main.c", "int base;\n#ifdef B\nint b;\n#endif\n")
        changed = self.commit("2026-01-02")
        latest, history = self.collect()
        self.assertEqual(len(history["days"]), 730)
        self.assertEqual(history["days"][0]["date"], "2025-01-01")
        self.assertEqual(history["days"][0]["commit"], baseline)
        self.assertEqual(history["days"][366]["commit"], changed)
        self.assertEqual(latest["metrics"]["flags"], {"B": 1})
        self.assertEqual(latest["metrics"]["total_loc"], 3)
        self.assertEqual(set(latest["flags"]), {"A", "B"})
        files = {row["path"]: row for row in latest["files"]}
        self.assertEqual(files["source/main.c"]["churn"]["commits_365d"], 1)
        self.assertEqual(files["source/quiet.c"]["churn"]["commits_365d"], 0)
        self.assertEqual(files["source/main.c"]["churn"]["commits_30d"], 0)
        before = {path.name: path.read_bytes() for path in self.output.iterdir()}
        self.collect()
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.output.iterdir()})

        # Simulate the previous one-year data format without discarding its rows.
        year_rows = history["days"][-365:]
        legacy = {**history, "requested_start": "2026-01-01", "days": year_rows}
        (self.output / "history.json").write_text(json.dumps(legacy))
        _, extended = self.collect()
        self.assertEqual(len(extended["days"]), 730)
        self.assertEqual(extended["days"][-365:], year_rows)
        self.assertEqual(extended["days"][0]["commit"], baseline)

        self.put("source/main.c", "#ifdef C\nint c;\n#endif\n")
        self.commit("2027-01-01")
        latest, history = self.collect("2027-01-02")
        self.assertEqual(len(history["days"]), 732)
        self.assertEqual(history["days"][0]["commit"], baseline)
        self.assertEqual(history["days"][-2]["flags"], {"C": 1})
        self.assertEqual(history["days"][-1]["flags"], {"C": 1})
        self.assertEqual(latest["files"][0]["churn"]["commits_30d"], 1)

        entries = json.loads(self.registry_path.read_text())
        entries["flags"]["A"] = reviewed()
        self.registry_path.write_text(json.dumps(entries))
        _, history = self.collect("2027-01-02")
        self.assertEqual(history["days"][0]["category_loc"]["product_prd"], 2)
        self.assertEqual(history["days"][0]["category_loc"]["unreviewed"], 0)
        self.assertEqual(json.loads(self.registry_path.read_text())["flags"]["A"], reviewed())
        with self.assertRaisesRegex(ValueError, "truncate"):
            self.collect()

    def test_merges_count_once_and_backdated_child_follows_parent(self):
        self.put("source/main.c", "int initial;\n")
        self.commit("2025-12-01")
        self.run_git("checkout", "-b", "feature")
        self.put("source/main.c", "#ifdef BRANCH\nint changed;\n#endif\n")
        branch = self.commit("2026-01-01")
        self.run_git("checkout", "main")
        self.run_git("merge", "--no-ff", "feature", "-m", "Integrate", day="2026-02-01")
        self.put("source/quiet.c", "int quiet;\n")
        backdated = self.commit("2026-01-15")
        latest, history = self.collect("2026-02-02")
        by_day = {row["date"]: row for row in history["days"]}
        self.assertNotEqual(by_day["2026-01-31"]["commit"], branch)
        self.assertEqual(by_day["2026-02-01"]["commit"], backdated)
        self.assertEqual(latest["files"][0]["churn"]["commits_30d"], 1)

    def test_shallow_checkout_is_rejected(self):
        self.put("source/main.c", "int base;\n")
        self.commit("2025-12-01")
        self.put("source/main.c", "int changed;\n")
        self.commit("2026-01-01")
        with tempfile.TemporaryDirectory() as directory:
            shallow = Path(directory) / "shallow"
            subprocess.run(
                ["git", "clone", "--depth=1", self.repo.as_uri(), str(shallow)],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            with self.assertRaisesRegex(ValueError, "Full history"):
                collect(shallow, "HEAD", self.registry_path, self.output, date(2026, 1, 2))


if __name__ == "__main__":
    unittest.main()
