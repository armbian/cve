"""Tests of scripts/weekly-report.py on small synthetic armbian/cve histories.

Each test builds a repository with patches/<series>/fasttrack.json, the patch files
and built-files/index.json, tags two points, and checks what the report calls new.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "weekly-report.py"
_spec = importlib.util.spec_from_file_location("weekly_report", SCRIPT)
wr = importlib.util.module_from_spec(_spec)
sys.modules["weekly_report"] = wr
_spec.loader.exec_module(wr)

DAY = 86400
T0 = 1798761600  # 2027-01-01 00:00 UTC

STABLE = {"lists": {"6.12--linux-a--arm64": {"tree": ""}, "6.18--linux-b--arm64": {"tree": ""}}}


def up(n: int) -> str:
    return f"{n:040x}"


def fix(n: int, cves, filename: str | None = None, subject: str | None = None) -> dict:
    return {"upstream": up(n), "cves": list(cves), "kev": False, "verdict": "accepted",
            "subject": subject or f"fix {n}", "filename": filename or f"{n:04d}-fix.patch"}


class Repo:
    def __init__(self, path: Path):
        self.path = path
        self.run("init", "-q", "-b", "main")

    def run(self, *args, when: int | None = None) -> str:
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        if when is not None:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{when} +0000"
        return subprocess.run(["git", *args], cwd=self.path, env=env, check=True,
                              capture_output=True, text=True).stdout

    def commit(self, when: int, sets: dict[str, list[dict]], index: dict | None = None, tag: str | None = None):
        """Replace patches/ with the given sets and commit at a fixed time."""
        patches = self.path / "patches"
        if patches.exists():
            self.run("rm", "-rq", "patches")
        for series, fixes in sets.items():
            d = patches / series
            d.mkdir(parents=True, exist_ok=True)
            (d / "fasttrack.json").write_text(json.dumps({"series": series, "patches": fixes}))
            for f in fixes:
                (d / f["filename"]).write_text(f"From {f['upstream']}\nSubject: {f['subject']}\n\n"
                                               f"{f['subject']} body.\n---\n")
        bf = self.path / "built-files"
        bf.mkdir(exist_ok=True)
        (bf / "index.json").write_text(json.dumps(index or STABLE))
        self.run("add", "-A")
        self.run("commit", "-q", "--allow-empty", "-m", f"state at {when}", when=when)
        if tag:
            self.run("tag", tag)


class WeeklyReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Repo(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def report(self, frm="weekly-2027-01-01", to="weekly-2027-01-08"):
        return wr.build(self.repo.path, frm, to)

    def test_renumbered_patch_is_not_new(self):
        self.repo.commit(T0, {"6.18": [fix(1, ["CVE-1"], "0001-fix.patch")]}, tag="weekly-2027-01-01")
        self.repo.commit(T0 + 2 * DAY, {"6.18": [fix(2, ["CVE-2"], "0001-fix.patch"),
                                                  fix(1, ["CVE-1"], "0002-fix.patch")]}, tag="weekly-2027-01-08")
        rep = self.report()
        self.assertEqual([r.cve for r in rep.rows], ["CVE-2"])

    def test_fix_that_left_and_came_back_is_not_new(self):
        self.repo.commit(T0 - 3 * DAY, {"6.18": [fix(1, ["CVE-1"])]})
        self.repo.commit(T0, {"6.18": []}, tag="weekly-2027-01-01")
        self.repo.commit(T0 + 2 * DAY, {"6.18": [fix(1, ["CVE-1"])]}, tag="weekly-2027-01-08")
        self.assertEqual(self.report().total, 0)

    def test_cve_in_two_series_counts_once(self):
        self.repo.commit(T0, {"6.12": [], "6.18": []}, tag="weekly-2027-01-01")
        self.repo.commit(T0 + DAY, {"6.12": [fix(1, ["CVE-1"])], "6.18": [fix(1, ["CVE-1"])]},
                         tag="weekly-2027-01-08")
        rep = self.report()
        self.assertEqual(rep.total, 1)
        self.assertEqual(rep.per_series, {"6.12": 1, "6.18": 1})
        self.assertEqual(rep.rows[0].series, ["6.12", "6.18"])

    def test_cve_with_two_patches_gets_the_later_date_and_both_links(self):
        self.repo.commit(T0, {"6.18": []}, tag="weekly-2027-01-01")
        self.repo.commit(T0 + DAY, {"6.18": [fix(1, ["CVE-1"], "0001-a.patch")]})
        self.repo.commit(T0 + 3 * DAY, {"6.18": [fix(1, ["CVE-1"], "0001-a.patch"),
                                                  fix(2, ["CVE-1"], "0002-b.patch")]}, tag="weekly-2027-01-08")
        rep = self.report()
        self.assertEqual(rep.rows[0].added, T0 + 3 * DAY)
        text = wr.render_list(rep)
        self.assertIn("January 4, 2027", text)
        for name in ("0001-a.patch", "0002-b.patch"):
            self.assertIn(f"/blob/{rep.to_sha}/patches/6.18/{name}", text)
        self.assertNotIn("/blob/main/", text)

    def test_series_built_only_by_vendor_kernels_is_left_out(self):
        index = {"lists": {"6.1--linux-rk35xx-vendor--arm64": {"tree": "github.com/armbian/linux-rockchip"},
                           "6.18--linux-b--arm64": {"tree": ""}}}
        self.repo.commit(T0, {"6.1": [], "6.18": []}, index, tag="weekly-2027-01-01")
        self.repo.commit(T0 + DAY, {"6.1": [fix(1, ["CVE-1"])], "6.18": [fix(2, ["CVE-2"])]}, index,
                         tag="weekly-2027-01-08")
        rep = self.report()
        self.assertEqual([r.cve for r in rep.rows], ["CVE-2"])
        self.assertEqual(rep.left_out, ["6.1"])
        self.assertIn("Left out: 6.1", wr.render_post(rep, "docs/weekly/2027-01-08.md"))

    def test_missing_tag_gives_a_clear_error_and_writes_nothing(self):
        self.repo.commit(T0, {"6.18": []}, tag="weekly-2027-01-01")
        with self.assertRaisesRegex(wr.ReportError, "ref not found: weekly-2027-01-08"):
            self.report()
        out = Path(self.tmp.name) / "out.md"
        rc = wr.main(["--repo", self.tmp.name, "--from", "weekly-2027-01-01",
                      "--to", "weekly-2027-01-08", "--output", str(out)])
        self.assertEqual(rc, 1)
        self.assertFalse(out.exists())

    def test_default_refs_are_the_two_newest_weekly_tags(self):
        self.repo.commit(T0 - 7 * DAY, {"6.18": []}, tag="weekly-2026-12-25")
        self.repo.commit(T0, {"6.18": [fix(1, ["CVE-1"])]}, tag="weekly-2027-01-01")
        self.repo.commit(T0 + DAY, {"6.18": [fix(1, ["CVE-1"]), fix(2, ["CVE-2"])]}, tag="weekly-2027-01-08")
        rep = wr.build(self.repo.path, None, None)
        self.assertEqual((rep.from_ref, rep.to_ref), ("weekly-2027-01-01", "weekly-2027-01-08"))
        self.assertEqual([r.cve for r in rep.rows], ["CVE-2"])

    def test_commit_text_is_escaped(self):
        self.repo.commit(T0, {"6.18": []}, tag="weekly-2027-01-01")
        self.repo.commit(T0 + DAY, {"6.18": [fix(1, ["CVE-1"], subject="x | <b>y</b> [z](http://e) @someone")]},
                         tag="weekly-2027-01-08")
        text = wr.render_list(self.report())
        row = next(line for line in text.splitlines() if line.startswith("| CVE-1"))
        self.assertEqual(row.count(" | "), 3)  # the subject's | does not add a column
        self.assertNotIn("<b>", row)
        self.assertNotIn("[z](", row)
        self.assertNotIn("@someone", row)


    def test_post_has_highlights_without_the_ai_step(self):
        self.repo.commit(T0, {"6.18": []}, tag="weekly-2027-01-01")
        fixes = [fix(n, [f"CVE-{n}"], subject=f"fix a use-after-free {n}") for n in range(1, 8)]
        self.repo.commit(T0 + DAY, {"6.18": fixes}, tag="weekly-2027-01-08")
        body = wr.render_post(self.report(), "docs/weekly/2027-01-08.md")
        block = body.split(wr.AI_START)[1].split(wr.AI_END)[0]
        self.assertEqual(len([line for line in block.splitlines() if line.startswith("- **CVE-")]), 5)
        self.assertNotIn("TODO", body)
        self.assertIn(wr.AI_NOTE, body)


_hspec = importlib.util.spec_from_file_location("weekly_highlights", SCRIPT.parent / "weekly-highlights.py")
wh = importlib.util.module_from_spec(_hspec)
sys.modules["weekly_highlights"] = wh
_hspec.loader.exec_module(wh)


class HighlightsTest(unittest.TestCase):
    BODY = ("- Highlights: fallback. <!-- ai-note -->\n\n# Post\n\n<!-- ai-highlights -->\n- **CVE-1**: old\n"
            "<!-- /ai-highlights -->\n\nRest.\n")

    def test_ai_picks_replace_the_fallback_and_the_note(self):
        out = wh.apply(self.BODY, "- **CVE-9**: <b>new</b> pick @someone", "claude-test")
        self.assertNotIn("CVE-1", out)
        self.assertIn("- **CVE-9**: new pick @\u200bsomeone", out)
        self.assertIn("- Highlights: chosen and written by claude-test.", out)
        self.assertTrue(out.endswith("<!-- /ai-highlights -->\n\nRest.\n"))

    def test_missing_markers_raise(self):
        with self.assertRaises(ValueError):
            wh.apply("no markers", "- x", "m")


if __name__ == "__main__":
    unittest.main()
