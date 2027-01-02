"""Tests of scripts/weekly-report.py on small synthetic armbian/cve histories.

Each test builds a repository with patches/<series>/fasttrack.json, the patch files
and built-files/index.json, tags two points, and checks what the report calls new.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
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
        row = next(line for line in text.splitlines() if line.startswith("| [CVE-1]"))
        self.assertEqual(row.count(" | "), 3)  # the subject's | does not add a column
        self.assertNotIn("<b>", row)
        self.assertNotIn("[z](", row)
        self.assertNotIn("@someone", row)


    def test_post_excerpt_is_short_and_factual(self):
        self.repo.commit(T0, {"6.12": [], "6.18": []}, tag="weekly-2027-01-01")
        self.repo.commit(T0 + DAY, {"6.12": [fix(1, ["CVE-1"])], "6.18": [fix(1, ["CVE-1"]), fix(2, ["CVE-2"])]},
                         tag="weekly-2027-01-08")
        rep = self.report()
        self.assertEqual(wr.excerpt(rep), "2 kernel security fixes, January 1\u20138, 2027: 1 for kernel 6.12 and 2 for kernel 6.18.")
        self.assertIn(f"<!-- excerpt: {wr.excerpt(rep)} -->", wr.render_post_md(rep, "docs/weekly/2027-01-08.md"))
        self.assertEqual(wr.date_range(dt.date(2026, 12, 28), dt.date(2027, 1, 4)), "December 28, 2026 \u2013 January 4, 2027")
        self.assertEqual(wr.date_range(dt.date(2026, 11, 30), dt.date(2026, 12, 7)), "November 30 \u2013 December 7, 2026")

    def test_post_has_highlights_without_the_ai_step(self):
        self.repo.commit(T0, {"6.18": []}, tag="weekly-2027-01-01")
        fixes = [fix(n, [f"CVE-{n}"], subject=f"fix a use-after-free {n}") for n in range(1, 8)]
        self.repo.commit(T0 + DAY, {"6.18": fixes}, tag="weekly-2027-01-08")
        body = wr.render_post(self.report(), "docs/weekly/2027-01-08.md")
        block = body.split(wr.AI_START)[1].split(wr.AI_END)[0]
        self.assertEqual(len([line for line in block.splitlines() if line.startswith("- **[CVE-")]), 5)
        self.assertNotIn("TODO", body)
        self.assertIn(wr.AI_NOTE, body)


    def test_rank_kev_then_cvss_then_commit_estimate(self):
        self.repo.commit(T0, {"6.18": []}, tag="weekly-2027-01-01")
        fixes = [fix(1, ["CVE-1"], subject="fix a typo"),
                 fix(2, ["CVE-2"], subject="net: fix use-after-free a remote attacker can trigger"),
                 fix(3, ["CVE-3"], subject="fix a memory leak"),
                 fix(4, ["CVE-4"], subject="fix a crash")]
        self.repo.commit(T0 + DAY, {"6.18": fixes}, tag="weekly-2027-01-08")
        scores = {"CVE-1": {"kev": True, "percentile": 0.1},
                  "CVE-3": {"cvss": 9.8, "vector": "CVSS:3.1/AV:N", "epss": 0.5, "percentile": 0.99},
                  "CVE-4": {"epss": 0.001, "percentile": 0.05}}
        rep = wr.build(self.repo.path, "weekly-2027-01-01", "weekly-2027-01-08", scores=scores)
        ranked = [c["cve"] for c in rep.candidates]
        # KEV beats all; CVSS 9.8 beats the estimate 9.0 (remote + memory corruption); crash 5.0 beats none 3.0
        self.assertEqual(ranked, ["CVE-1", "CVE-3", "CVE-2", "CVE-4"])
        c2 = next(c for c in rep.candidates if c["cve"] == "CVE-2")
        self.assertEqual((c2["attack"], c2["impact"], c2["estimate"]), ("remote", "memory corruption", 9.0))
        block = wr.render_post(rep, "docs/weekly/2027-01-08.md").split(wr.AI_START)[1].split(wr.AI_END)[0]
        self.assertEqual([line.split("[")[1].split("]")[0] for line in block.splitlines() if line.startswith("- **")],
                         ["CVE-1", "CVE-3", "CVE-2", "CVE-4"])

    def test_fetch_scores_reads_epss_vulnrichment_and_nvd(self):
        def fake(url, timeout=30):
            if url.startswith(wr.EPSS_URL):
                return {"data": [{"cve": "CVE-2027-1001", "epss": "0.2", "percentile": "0.9"}]}
            if "vulnrichment" in url:
                if "CVE-2027-1001" not in url:
                    raise OSError("404")
                return {"containers": {"adp": [{"metrics": [
                    {"cvssV3_1": {"baseScore": 7.8, "vectorString": "CVSS:3.1/AV:L/PR:L"}},
                    {"other": {"type": "ssvc", "content": {"options": [{"Exploitation": "active"}]}}}]}]}}
            return {"vulnerabilities": [{"cve": {"metrics": {"cvssMetricV31": [
                {"cvssData": {"baseScore": 5.5, "vectorString": "CVSS:3.1/AV:L"}}]}}}]}
        with unittest.mock.patch.object(wr, "_get_json", fake), unittest.mock.patch.object(wr, "NVD_PAUSE", 0):
            got = wr.fetch_scores(["CVE-2027-1001", "CVE-2027-1002"], log=lambda m: None)
        self.assertEqual(got["CVE-2027-1001"], {"epss": 0.2, "percentile": 0.9, "cvss": 7.8,
                                                "vector": "CVSS:3.1/AV:L/PR:L", "kev": True})
        self.assertEqual(got["CVE-2027-1002"], {"cvss": 5.5, "vector": "CVSS:3.1/AV:L"})

    def test_fetch_failures_do_not_stop_the_report(self):
        def down(url, timeout=30):
            raise OSError("503")
        with unittest.mock.patch.object(wr, "_get_json", down), unittest.mock.patch.object(wr, "NVD_PAUSE", 0):
            got = wr.fetch_scores(["CVE-2027-1"], log=lambda m: None)
        self.assertEqual(got, {"CVE-2027-1": {}})


_hspec = importlib.util.spec_from_file_location("weekly_highlights", SCRIPT.parent / "weekly-highlights.py")
wh = importlib.util.module_from_spec(_hspec)
sys.modules["weekly_highlights"] = wh
_hspec.loader.exec_module(wh)


class HighlightsTest(unittest.TestCase):
    FACTS = {"total": 12, "start": "January 1, 2027", "end": "January 8, 2027",
             "per_series": {"6.12": 10, "6.18": 4}, "overlap": True}
    CANDIDATES = [{"cve": f"CVE-{n}"} for n in range(1, 8)]
    BODY = ("- Post: fixed. <!-- ai-note -->\n\n<!-- ai-intro -->\n# Old title\n\nOld intro.\n<!-- /ai-intro -->\n\n"
            "<!-- ai-highlights -->\n- **CVE-1**: old\n<!-- /ai-highlights -->\n\nRest.\n")
    GOOD = {"title": "A calm week: 12 kernel fixes",
            "intro": "Between January 1, 2027 and January 8, 2027 your kernel got 12 fixes: 10 for 6.12 and 4 for 6.18.",
            "highlights": [{"cve": f"CVE-{n}", "text": f"<b>pick</b> {n} @someone"} for n in (7, 6, 5, 4, 3, 99)]}

    def test_checked_ai_text_replaces_the_fixed_text(self):
        intro, highlights = wh.validate(self.GOOD, self.FACTS, self.CANDIDATES)
        out = wh.apply(self.BODY, intro, highlights, "claude-test")
        self.assertIn("# A calm week: 12 kernel fixes", out)
        self.assertNotIn("Old intro", out)
        self.assertIn("- **[CVE-7](https://www.cve.org/CVERecord?id=CVE-7)**: pick 7 @\u200bsomeone", out)
        self.assertNotIn("CVE-99", out)  # not a candidate
        self.assertEqual(len(highlights), 5)
        self.assertIn("- Post: title and intro and the 5 highlights written by claude-test.", out)
        self.assertTrue(out.endswith("<!-- /ai-highlights -->\n\nRest.\n"))

    def test_intro_with_a_wrong_count_keeps_the_fixed_wording(self):
        bad = dict(self.GOOD, intro="Between January 1, 2027 and January 8, 2027 your kernel got 12 fixes.")
        intro, highlights = wh.validate(bad, self.FACTS, self.CANDIDATES)
        self.assertIsNone(intro)
        out = wh.apply(self.BODY, intro, highlights, "m")
        self.assertIn("Old intro.", out)
        self.assertIn("- Post: the 5 highlights written by m.", out)

    def test_too_few_known_cves_keeps_the_ranked_list(self):
        bad = dict(self.GOOD, highlights=[{"cve": "CVE-99", "text": "x"}, {"cve": "CVE-1", "text": "y"}])
        _, highlights = wh.validate(bad, self.FACTS, self.CANDIDATES)
        self.assertIsNone(highlights)

    def test_missing_markers_raise(self):
        with self.assertRaises(ValueError):
            wh.apply("no markers", ["# t"], None, "m")


_gspec = importlib.util.spec_from_file_location("ghost_post", SCRIPT.parent / "ghost-post.py")
gp = importlib.util.module_from_spec(_gspec)
sys.modules["ghost_post"] = gp
_gspec.loader.exec_module(gp)


class GhostPostTest(unittest.TestCase):
    POST = ("<!-- ai-intro -->\n# A calm week: 12 fixes\n\nBetween January 1 and January 8, 12 fixes arrived.\n"
            "<!-- /ai-intro -->\n\n**What you need to do:** update.\n\n## Worth knowing about\n\n"
            "<!-- ai-highlights -->\n- **CVE-1**: a fix.\n<!-- /ai-highlights -->\n")

    def test_excerpt_line_is_used_and_long_intros_end_at_a_sentence(self):
        _, body, excerpt = gp.split_post("<!-- excerpt: 12 kernel security fixes, January 1\u20138, 2027. -->\n" + self.POST)
        self.assertEqual(excerpt, "12 kernel security fixes, January 1\u20138, 2027.")
        self.assertNotIn("excerpt:", body)
        long = "First sentence here. " + "word " * 80 + "end. Third sentence."
        self.assertEqual(gp.short_excerpt(long), "First sentence here.")
        one = gp.short_excerpt("word " * 100)
        self.assertLessEqual(len(one), 300)
        self.assertTrue(one.endswith("word\u2026"))

    def test_token_is_a_signed_admin_jwt(self):
        import base64, hashlib, hmac
        tok = gp.token("abc:00ff", now=1000)
        head, payload, sig = tok.split(".")
        pad = lambda x: x + "=" * (-len(x) % 4)
        self.assertEqual(json.loads(base64.urlsafe_b64decode(pad(head))), {"alg": "HS256", "typ": "JWT", "kid": "abc"})
        self.assertEqual(json.loads(base64.urlsafe_b64decode(pad(payload))), {"iat": 1000, "exp": 1300, "aud": "/admin/"})
        want = hmac.new(bytes.fromhex("00ff"), f"{head}.{payload}".encode(), hashlib.sha256).digest()
        self.assertEqual(base64.urlsafe_b64decode(pad(sig)), want)
        with self.assertRaises(gp.GhostError):
            gp.token("no-colon")

    def test_split_post_takes_the_title_and_drops_the_markers(self):
        title, body, excerpt = gp.split_post(self.POST)
        self.assertEqual(title, "A calm week: 12 fixes")
        self.assertNotIn("<!--", body)
        self.assertNotIn("# A calm week", body)
        self.assertEqual(excerpt, "Between January 1 and January 8, 12 fixes arrived.")

    def _ghost(self, existing):
        calls = []
        g = gp.Ghost("https://blog.example", "abc:00ff")
        def req(method, path, data=None):
            calls.append((method, path, data))
            if method == "GET":
                return {"posts": [existing]} if existing else None
            return {"posts": [dict((data or {}).get("posts", [{}])[0], id="p1", url="https://blog.example/x/")]}
        g.request = req
        return g, calls

    def test_creates_a_draft_with_a_fixed_slug(self):
        g, calls = self._ghost(None)
        what, _ = g.upsert_draft("kernel-security-2027-01-08", gp.build_post(self.POST, html="<p>x</p>"))
        self.assertEqual(what, "created a draft (caption)")
        method, path, data = calls[-1]
        self.assertEqual((method, path), ("POST", "/posts/?source=html"))
        self.assertEqual(data["posts"][0]["status"], "draft")
        self.assertEqual(data["posts"][0]["slug"], "kernel-security-2027-01-08")

    def test_updates_a_draft_but_never_a_published_post(self):
        g, calls = self._ghost({"id": "p1", "status": "draft", "updated_at": "T"})
        what, _ = g.upsert_draft("s", gp.build_post(self.POST, html="<p>x</p>"))
        self.assertEqual(what, "updated the draft (caption)")
        self.assertEqual(calls[-1][:2], ("PUT", "/posts/p1/?source=html"))
        self.assertEqual(calls[-1][2]["posts"][0]["updated_at"], "T")
        g, calls = self._ghost({"id": "p1", "status": "published", "updated_at": "T"})
        what, _ = g.upsert_draft("s", gp.build_post(self.POST, html="<p>x</p>"))
        self.assertEqual(what, "kept: the post is already published")
        self.assertEqual([c[0] for c in calls], ["GET"])

    def test_cover_is_picked_by_iso_week(self):
        with tempfile.TemporaryDirectory() as d:
            for n in range(1, 4):
                (Path(d) / f"cover-{n:02d}.jpg").write_bytes(b"x")
            week = dt.date(2027, 1, 4).isocalendar()[1]  # ISO week 1
            self.assertEqual(gp.cover_for("2027-01-04", Path(d)).name, f"cover-{week % 3 + 1:02d}.jpg")
            self.assertNotEqual(gp.cover_for("2027-01-04", Path(d)), gp.cover_for("2027-01-11", Path(d)))
            self.assertIsNone(gp.cover_for("2027-01-04", Path(d) / "none"))

    def test_cover_is_uploaded_only_when_the_draft_has_none(self):
        g, calls = self._ghost(None)
        g.upload = lambda path: calls.append(("UPLOAD", path.name, None)) or "https://blog.example/c.jpg"
        g.upsert_draft("s", gp.build_post(self.POST, html="<p>x</p>"), Path("cover-03.jpg"))
        self.assertIn(("UPLOAD", "cover-03.jpg", None), calls)
        self.assertEqual(calls[-1][2]["posts"][0]["feature_image"], "https://blog.example/c.jpg")
        self.assertEqual(calls[-1][2]["posts"][0]["feature_image_caption"], "Armbian CVE")
        g, calls = self._ghost({"id": "p1", "status": "draft", "updated_at": "T", "feature_image": "https://chosen",
                                "feature_image_caption": "An editor's caption"})
        g.upload = lambda path: calls.append(("UPLOAD", path.name, None)) or "x"
        g.upsert_draft("s", gp.build_post(self.POST, html="<p>x</p>"), Path("cover-03.jpg"))
        self.assertNotIn("UPLOAD", [c[0] for c in calls])
        self.assertNotIn("feature_image", calls[-1][2]["posts"][0])
        self.assertNotIn("feature_image_caption", calls[-1][2]["posts"][0])

    def test_without_secrets_nothing_is_sent(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "2027-01-08-post.md"
            f.write_text(self.POST)
            with unittest.mock.patch.dict(os.environ, {}, clear=True), \
                 unittest.mock.patch.object(gp, "to_html", lambda t: "<p>x</p>"):
                self.assertEqual(gp.main([str(f)]), 0)


if __name__ == "__main__":
    unittest.main()
