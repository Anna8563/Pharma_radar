"""Check that references in the notes do not become approval events."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import mock_open, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "trial_discovery"))
from pmda_events import build_matcher, match_events, read_approval_rows


class PmdaEventsTest(unittest.TestCase):
    def test_matches_only_brand_and_ingredient_in_each_row(self):
        table = [
            ["Approval Date", "Brand Name", "Active Ingredient", "Notes"],
            ["May 19, 2025", "Otherbrand", "Otherdrug", "Used with Radarexib"],
            ["May 20, 2025", "Testbrand", "Radarexib", ""],
        ]
        page = SimpleNamespace(extract_tables=lambda: [table])
        pdf = mock_open()
        pdf.return_value.__enter__.return_value.pages = [page]
        with patch("pdfplumber.open", pdf):
            rows = read_approval_rows("fixture.pdf")

        matcher, aliases = build_matcher([("Radarexib", ["radarexib"])])
        events = match_events(rows, matcher, aliases, "2025-01-01")
        self.assertEqual(events, [
            ("2025-05-20", "radarexib", "Radarexib", "Radarexib | Testbrand"),
        ])
