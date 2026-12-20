"""Offline pack integrity tests (manifest, CSV consistency, SKILL.md, leak checks)."""
from __future__ import annotations

import csv
import glob
import json
import os
import re
import sys
import unittest
from pathlib import Path

PACK_ROOT = Path(__file__).resolve().parents[1]


class PackIntegrityTests(unittest.TestCase):
    def test_manifest_and_board_counts_match_csvs_and_jsonl(self) -> None:
        manifest = json.loads((PACK_ROOT / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "ats-job-hunter")
        self.assertEqual(manifest["platform_count"], 46)

        csv_counts: dict[str, int] = {}
        for path in sorted((PACK_ROOT / "ats").glob("*.csv")):
            with path.open(newline="", encoding="utf-8") as handle:
                csv_counts[path.stem] = sum(1 for _ in csv.DictReader(handle))

        self.assertEqual(len(csv_counts), 46)
        for entry in manifest["platforms"]:
            plat = entry["platform"]
            self.assertEqual(entry["boards"], csv_counts[plat], f"Mismatch for {plat}")
            self.assertTrue((PACK_ROOT / entry["skill"]).is_file())
            self.assertTrue((PACK_ROOT / entry["script"]).is_file())
            self.assertTrue((PACK_ROOT / entry["board_list"]).is_file())

        with (PACK_ROOT / "data" / "all_comp.csv").open(newline="", encoding="utf-8") as handle:
            all_csv_count = sum(1 for _ in csv.DictReader(handle))
        with (PACK_ROOT / "data" / "all_comp.jsonl").open(encoding="utf-8") as handle:
            all_jsonl_count = sum(1 for _ in handle)

        self.assertEqual(manifest["total_boards"], sum(csv_counts.values()))
        self.assertEqual(manifest["total_boards"], all_csv_count)
        self.assertEqual(manifest["total_boards"], all_jsonl_count)

    def test_readme_counts_match_manifest(self) -> None:
        """README.md is generated; a stale headline or table row is a release blocker."""
        manifest = json.loads((PACK_ROOT / "manifest.json").read_text(encoding="utf-8"))
        total = manifest["total_boards"]
        readme = (PACK_ROOT / "README.md").read_text(encoding="utf-8")

        self.assertIn(f"**{total:,} indexed public employer career boards", readme)
        with (PACK_ROOT / "data" / "board_signals.csv").open(newline="", encoding="utf-8-sig") as handle:
            open_boards = sum(1 for r in csv.DictReader(handle) if int((r.get("open_jobs") or "0") or 0) >= 1)
        self.assertIn(f"About **{open_boards:,}** of those boards had at least one open job", readme)
        self.assertIn("python3 -m venv .venv", readme)
        self.assertNotIn("117,137", readme)

        for entry in manifest["platforms"]:
            row = f"| {entry['display_name']} | `{entry['platform']}` | {entry['boards']:,} |"
            self.assertIn(row, readme, f"README row out of date for {entry['platform']}")

    def test_readme_documents_command_code_install(self) -> None:
        readme = (PACK_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("~/.commandcode/skills/ats-job-hunter", readme)

    def test_probes_do_not_double_encode_slugs(self) -> None:
        """Re-quoting an already-encoded slug (%20 -> %2520) produced false 404s."""
        source = (PACK_ROOT / "tools" / "validate_boards.py").read_text(encoding="utf-8")
        self.assertNotIn(
            "quote(slug, safe='')",
            source,
            "probes must use quote(unquote(slug), safe='') so pre-encoded slugs are not double-encoded",
        )

    def test_skipped_platforms_are_real_probes(self) -> None:
        """Every platform listed as intentionally skipped must exist in the probe registry."""
        if str(PACK_ROOT / "tools") not in sys.path:
            sys.path.insert(0, str(PACK_ROOT / "tools"))
        import prune_boards as pb
        import validate_boards as vb

        probes = set(vb.PROBES)
        skipped = set(pb.SKIPPED_PLATFORMS)
        self.assertTrue(skipped <= probes, f"unknown platforms in skip list: {skipped - probes}")
        # The platforms that we CAN clean must not be silently skipped.
        for cleaned in ("greenhouse", "lever", "ashby", "bamboohr", "workday", "icims",
                        "smartrecruiters", "jazzhr", "jobvite", "softgarden", "join"):
            self.assertNotIn(cleaned, skipped, f"{cleaned} should be sweepable")

    def test_license_is_canonical_apache_2(self) -> None:
        """GitHub only detects Apache-2.0 when the LICENSE text is unmodified."""
        license_text = (PACK_ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("Apache License", license_text)
        self.assertIn("Version 2.0, January 2004", license_text)
        self.assertIn("TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION", license_text)
        self.assertIn("Copyright [yyyy] [name of copyright owner]", license_text)

    def test_no_duplicate_slugs_within_a_platform(self) -> None:
        for path in sorted((PACK_ROOT / "ats").glob("*.csv")):
            with path.open(newline="", encoding="utf-8") as handle:
                slugs = [row["slug"] for row in csv.DictReader(handle)]
            duplicates = {s for s in slugs if slugs.count(s) > 1}
            self.assertEqual(duplicates, set(), f"Duplicate slugs in {path.name}")

    def test_no_double_encoded_utf8_in_board_names(self) -> None:
        mojibake = re.compile(r"[ÃÂ]\S|â€")
        for path in sorted((PACK_ROOT / "ats").glob("*.csv")):
            with path.open(newline="", encoding="utf-8") as handle:
                for line_no, row in enumerate(csv.DictReader(handle), start=2):
                    for value in row.values():
                        self.assertIsNone(
                            mojibake.search(value or ""),
                            f"Double-encoded UTF-8 in {path.name}:{line_no}: {value!r}",
                        )

    def test_icims_csv_has_one_row_per_resolved_host(self) -> None:
        from urllib.parse import urlparse

        def host_of(slug: str) -> str:
            if slug.startswith("http"):
                return (urlparse(slug).hostname or "").lower()
            if slug.startswith(("careers-", "uscareers-")) or "-careers-" in slug:
                return f"{slug}.icims.com".lower()
            return f"careers-{slug}.icims.com".lower()

        with (PACK_ROOT / "ats" / "icims.csv").open(newline="", encoding="utf-8") as handle:
            hosts = [host_of(row["slug"]) for row in csv.DictReader(handle)]
        self.assertEqual(len(hosts), len(set(hosts)), "iCIMS lists the same board more than once")
        self.assertTrue(all(host.endswith(".icims.com") for host in hosts))

    def test_workday_csv_has_no_wdn_tenants_or_raw_pipe_names(self) -> None:
        with (PACK_ROOT / "ats" / "workday.csv").open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        wdn_rows = [r for r in rows if re.match(r"^wd\d+\.", r["slug"])]
        raw_pipe = [
            r for r in rows
            if "|" in r["company_name"] and r["company_name"].lower().replace("|", ".") == r["slug"].lower()
        ]
        self.assertEqual(wdn_rows, [])
        self.assertEqual(raw_pipe, [])

    def test_skill_frontmatter_and_no_local_leaks(self) -> None:
        skill_lines = (PACK_ROOT / "SKILL.md").read_text(encoding="utf-8").splitlines()
        self.assertEqual(skill_lines[0], "---")
        self.assertEqual(skill_lines[1], "name: ats-job-hunter")
        self.assertTrue(skill_lines[2].startswith("description: "))
        self.assertEqual(skill_lines[3], "---")

        bad_patterns = [re.compile(r"/" + r"Users/"), re.compile(r"<" + r"your-username>")]
        for root, dirs, files in os.walk(PACK_ROOT):
            dirs[:] = [
                d for d in dirs
                if d not in (".git", "__pycache__", ".job_hunt", ".venv", "venv", ".commandcode", ".claude", ".codex", ".cursor", ".serena", ".agents")
            ]
            for fn in files:
                if fn.endswith((".csv", ".jsonl")) or fn == "test_pack_integrity.py":
                    continue
                fp = Path(root) / fn
                txt = fp.read_text(encoding="utf-8", errors="ignore")
                for pat in bad_patterns:
                    self.assertIsNone(pat.search(txt), f"Unexpected match {pat.pattern} in {fp}")


if __name__ == "__main__":
    unittest.main()
