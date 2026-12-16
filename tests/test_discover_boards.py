"""Offline tests for tools/discover_boards.py."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

PACK_ROOT = Path(__file__).resolve().parents[1]
if str(PACK_ROOT) not in sys.path:
    sys.path.insert(0, str(PACK_ROOT))
if str(PACK_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(PACK_ROOT / "tools"))

import discover_boards  # noqa: E402


class DiscoverBoardsTests(unittest.TestCase):
    def test_is_clean_candidate_filters_junk_dupes_and_icims_hosts(self) -> None:
        slugs_lower = {
            "greenhouse": {"stripe"},
            "workday": {"nvidia.wd5.nvidiaexternalcareersite"},
            "icims": {"acme"},
            "bamboohr": {"existingco"},
        }
        icims_hosts = {"careers-acme.icims.com"}

        # Duplicate / existing
        self.assertIsNone(discover_boards.is_clean_candidate("greenhouse", "Stripe", slugs_lower, icims_hosts))
        self.assertIsNone(discover_boards.is_clean_candidate("icims", "careers-acme", slugs_lower, icims_hosts))

        # Junk / random / spam / bad tokens
        self.assertIsNone(discover_boards.is_clean_candidate("greenhouse", "18c78c4427514cebaa7039bbf8a8c249", slugs_lower, icims_hosts))
        self.assertIsNone(discover_boards.is_clean_candidate("greenhouse", "103644278", slugs_lower, icims_hosts))
        self.assertIsNone(discover_boards.is_clean_candidate("greenhouse", "test-board", slugs_lower, icims_hosts))
        self.assertIsNone(discover_boards.is_clean_candidate("ashby", "demo.appfolio.workday.sandbox", slugs_lower, icims_hosts))
        self.assertIsNone(discover_boards.is_clean_candidate("rippling", "dunder-mifflin1234", slugs_lower, icims_hosts))
        self.assertIsNone(discover_boards.is_clean_candidate("bamboohr", "www", slugs_lower, icims_hosts))
        self.assertIsNone(discover_boards.is_clean_candidate("icims", "-careers-harrowcouncil", slugs_lower, icims_hosts))

        # Workday normalization & wdN tenant rejection
        self.assertIsNone(discover_boards.is_clean_candidate("workday", "wd5|bad|site", slugs_lower, icims_hosts))
        self.assertEqual(
            discover_boards.is_clean_candidate("workday", "8x8inc|wd5|8x8_external_careers", slugs_lower, icims_hosts),
            "8x8inc.wd5.8x8_external_careers",
        )

        # Valid net-new candidate
        self.assertEqual(
            discover_boards.is_clean_candidate("greenhouse", "Linear", slugs_lower, icims_hosts),
            "Linear",
        )


if __name__ == "__main__":
    unittest.main()
