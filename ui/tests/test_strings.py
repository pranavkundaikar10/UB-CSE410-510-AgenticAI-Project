"""Strings that were removed from the UI must not come back."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

UI_DIR = Path(__file__).resolve().parent.parent

REMOVED = [
    "campus network",
    "VPN",
    "checkout-v1 topology",
    "course simulation",
    "triage 0.1.0",
    "package_version",
    "chip-version",
    "run-meta",
    "Report deadline enforced in code",
    "exit code n/a",
    "n/a (replay)",
    "original gaps, capped",
    "Command and progress lines",
    "evidence items in ledger",
    "Plays a recorded trace in its original step order",
    "approved=",
    "Read-only view of the frozen source file",
    "Repeated runs at temperature 0",
    "near-identical",
    "speed-seg",
    "data-speed",
    "export-langgraph",
    "langgraph.json",
    "/api/guardrails",
]


def ui_sources() -> list[Path]:
    files = [p for p in (UI_DIR / "static").iterdir() if p.suffix in (".html", ".js", ".css")]
    files += [p for p in UI_DIR.glob("*.py")]
    files.append(UI_DIR / "README.md")
    return files


class RemovedStrings(unittest.TestCase):
    def test_not_present(self) -> None:
        for path in ui_sources():
            text = path.read_text(encoding="utf-8")
            for needle in REMOVED:
                self.assertNotIn(needle, text, f"{needle!r} still in {path.relative_to(UI_DIR)}")

    def test_kept_labels_still_present(self) -> None:
        text = (UI_DIR / "static" / "app.js").read_text() + (UI_DIR / "static" / "index.html").read_text()
        for needle in ("DRAFT: requires human review, unapproved", "Recorded run. Nothing is re-run.",
                       "Scope check", "Guard", "Validate", "Repair", ">Progress<", "evidence items collected"):
            self.assertIn(needle, text)

    def test_speed_control_is_gone(self) -> None:
        html = (UI_DIR / "static" / "index.html").read_text()
        js = (UI_DIR / "static" / "app.js").read_text()
        css = (UI_DIR / "static" / "app.css").read_text()
        for needle in ("Speed", "0.5x", "speed"):
            self.assertNotIn(needle, html)
            self.assertNotIn(needle, js)
        self.assertNotIn("seg.small", css)
        self.assertIn('id="play-btn"', html)
        self.assertIn('id="restart-btn"', html)

    def test_no_langgraph_tab(self) -> None:
        html = (UI_DIR / "static" / "index.html").read_text()
        tabs = [line for line in html.splitlines() if 'role="tab"' in line]
        self.assertEqual(len(tabs), 3)
        for name in ("Run", "Evidence", "Guardrails"):
            self.assertTrue(any(f">{name}</button>" in line for line in tabs), name)
        for path in (UI_DIR / "static" / "index.html", UI_DIR / "static" / "app.js",
                     UI_DIR / "static" / "app.css", UI_DIR / "server.py", UI_DIR / "README.md"):
            self.assertNotIn("langgraph", path.read_text().lower(), path.name)
        self.assertFalse((UI_DIR / "export_langgraph.py").exists())
        self.assertFalse((UI_DIR / "static" / "langgraph.json").exists())

    def test_guardrails_tab_shows_only_source(self) -> None:
        html = (UI_DIR / "static" / "index.html").read_text()
        panel = html.split('id="tab-guardrails"', 1)[1].split("</section>", 1)[0]
        self.assertEqual(re.findall(r"<h\d[^>]*>(.*?)</h\d>", panel), ["guardrails.py"])
        self.assertIn('id="src-view"', panel)
        self.assertIn('id="src-jumps"', panel)

    def test_no_line_count_label(self) -> None:
        pattern = re.compile(r"(·|\\u00b7)\s*(\d+|\$\{[^}]*\})\s*lines")
        for path in ui_sources():
            self.assertIsNone(pattern.search(path.read_text(encoding="utf-8")), path.name)

    def test_replay_strip_note(self) -> None:
        html = (UI_DIR / "static" / "index.html").read_text()
        self.assertIn('<p class="strip-note">Development cases, not held out.</p>', html)


if __name__ == "__main__":
    unittest.main()
