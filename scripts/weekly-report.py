#!/usr/bin/env python3
"""Weekly report: the kernel security fixes that are new between two refs.

Writes the full list (docs/weekly/<date>.md) and the pull request body: a draft
blog post for a person to edit, and highlight candidates for the reviewer.

A fix is (series, upstream commit), never a filename: files are renumbered when
the patch set is made again. A CVE is new for a series when it is in the series
at --to, not at --from, and none of its upstream commits was ever in that series
at or before --from. Standard library and git only.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

REPO_URL = "https://github.com/armbian/cve"
CVE_URL = "https://www.cve.org/CVERecord?id={cve}"
WEEKLY_TAG = re.compile(r"^weekly-(\d{4}-\d{2}-\d{2})$")
MAX_CANDIDATES = 25  # ranked fixes the AI chooses from

# Commit-text classes: the estimate when a CVE has no CVSS score yet. The first match wins.
# Attack: how the bug is reached. Impact: what it does. Label, pattern, points.
ATTACK = [
    ("remote", r"\bremote(?:ly)?\b.{0,40}\b(?:attacker|trigger|exploit|peer|packet)|\bremote attacker"
               r"|\bmalicious (?:peer|server|client|packet|frame)|\bcrafted (?:packet|frame)", 2.0),
    ("local unprivileged", r"\bunprivileged\b|\blocal (?:user|attacker)s?\b|\buser namespace|\bany user\b", 1.0),
]
IMPACT = [
    ("memory corruption", r"\buse[- ]after[- ]free\b|\bUAF\b|\bout[- ]of[- ]bounds? (?:write|access)|\bOOB write"
                          r"|\bdouble[- ]free\b|\bheap overflow|\bbuffer overflow|\btype confusion"
                          r"|\bprivilege escalation|\bgain root\b", 7.0),
    ("information leak", r"\binfo(?:rmation)?[- ]?leak|\bleaks? (?:kernel|uninitiali[sz]ed|stack)"
                         r"|\buninitiali[sz]ed (?:memory|data|value)|\bout[- ]of[- ]bounds? read|\bOOB read", 5.0),
    ("crash", r"\bcrash|\bpanic\b|\boops\b|\bNULL pointer dereference|\bBUG:|\bdeadlock|\bhang\b"
              r"|\bout[- ]of[- ]bounds?\b|\boverflow", 5.0),
    ("memory leak", r"\bmemory leak|\bleaks? memory\b|\bkmemleak\b|\brefcount leak", 3.5),
]
NO_IMPACT = 3.0
KEV_POINTS = 100.0

EPSS_URL = "https://api.first.org/data/v1/epss?cve="
VULNRICHMENT_URL = "https://raw.githubusercontent.com/cisagov/vulnrichment/develop/{year}/{bucket}xxx/{cve}.json"
NVD_URL = "https://services.nvd.nist.gov/rest/json/cves/2.0?cveId="
NVD_MAX = 30          # unauthenticated NVD allows 5 requests per 30 s: cap the time spent
NVD_PAUSE = 6.5


class ReportError(Exception):
    """A clear, user-facing failure. Nothing is written."""


# --------------------------------------------------------------------------- git


class Git:
    def __init__(self, repo: Path):
        self.repo = repo
        self._batch = None
        self._blobs: dict[str, bytes] = {}

    def run(self, *args: str) -> str:
        r = subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True)
        if r.returncode:
            raise ReportError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
        return r.stdout

    def commit(self, ref: str) -> str:
        r = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                           cwd=self.repo, capture_output=True, text=True)
        if r.returncode or not r.stdout.strip():
            raise ReportError(f"ref not found: {ref} (fetch the tags: git fetch --tags)")
        return r.stdout.strip()

    def blob(self, sha: str) -> bytes:
        """Read one object through a long-running 'git cat-file --batch'."""
        if sha in self._blobs:
            return self._blobs[sha]
        if self._batch is None:
            self._batch = subprocess.Popen(["git", "cat-file", "--batch"], cwd=self.repo,
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self._batch.stdin.write(sha.encode() + b"\n")
        self._batch.stdin.flush()
        header = self._batch.stdout.readline().split()
        if len(header) < 3 or header[1] == b"missing":
            raise ReportError(f"git object missing: {sha}")
        data = self._batch.stdout.read(int(header[2]))
        self._batch.stdout.read(1)  # trailing newline
        self._blobs[sha] = data
        return data

    def tree(self, commit: str, path: str) -> dict[str, str]:
        """Path -> blob id for every file under path at commit."""
        out = {}
        for line in self.run("ls-tree", "-r", commit, "--", path).splitlines():
            meta, name = line.split("\t", 1)
            kind, sha = meta.split()[1:3]
            if kind == "blob":
                out[name] = sha
        return out

    def show(self, commit: str, path: str) -> bytes:
        sha = self.tree(commit, path).get(path)
        if not sha:
            raise ReportError(f"file missing at {commit[:12]}: {path}")
        return self.blob(sha)

    def close(self):
        if self._batch:
            self._batch.stdin.close()
            self._batch.wait()
            self._batch.stdout.close()
            self._batch = None


# ------------------------------------------------------------------------- model


@dataclass
class Patch:
    series: str
    upstream: str
    filename: str
    subject: str
    cves: list[str]
    kev: bool
    added: int = 0  # unix time the fix first appeared in git history


@dataclass
class Row:
    cve: str
    patches: list[Patch] = field(default_factory=list)

    @property
    def added(self) -> int:
        return max(p.added for p in self.patches)

    @property
    def series(self) -> list[str]:
        return sorted({p.series for p in self.patches}, key=series_key)

    @property
    def kev(self) -> bool:
        return any(p.kev for p in self.patches)


@dataclass
class Report:
    from_ref: str
    to_ref: str
    from_sha: str
    to_sha: str
    from_date: dt.date
    to_date: dt.date
    rows: list[Row]
    per_series: dict[str, int]
    series: list[str]           # reported series
    left_out: list[str]         # series with patches but no stable-tree config
    candidates: list[dict]

    @property
    def total(self) -> int:
        return len(self.rows)


def series_key(s: str):
    return [int(x) for x in s.split(".") if x.isdigit()]


def entries(data: bytes) -> list[dict]:
    d = json.loads(data)
    return d.get("patches", []) if isinstance(d, dict) else d


def in_set(e: dict) -> bool:
    return bool(e.get("filename"))


def fixes_at(git: Git, commit: str) -> dict[str, dict[str, dict]]:
    """Series -> upstream -> entry, for every patches/<series>/fasttrack.json at commit."""
    out: dict[str, dict[str, dict]] = {}
    for path, sha in git.tree(commit, "patches").items():
        parts = path.split("/")
        if len(parts) == 3 and parts[2] == "fasttrack.json":
            out[parts[1]] = {e["upstream"]: e for e in entries(git.blob(sha)) if in_set(e) and e.get("upstream")}
    return out


def ref_date(git: Git, ref: str, sha: str) -> dt.date:
    """The weekly tag's own date, else the commit date (UTC)."""
    m = WEEKLY_TAG.match(ref)
    if m:
        return dt.date.fromisoformat(m.group(1))
    ts = int(git.run("show", "-s", "--format=%ct", sha).strip())
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).date()


def newest_weekly_tags(git: Git) -> tuple[str, str]:
    tags = sorted((t for t in git.run("tag", "-l", "weekly-*").split() if WEEKLY_TAG.match(t)))
    if len(tags) < 2:
        raise ReportError(f"need two weekly-YYYY-MM-DD tags, found {len(tags)} (fetch the tags: git fetch --tags)")
    return tags[-2], tags[-1]


def stable_series(git: Git, commit: str) -> set[str]:
    """Series that at least one Armbian config builds from the stable tree (empty 'tree')."""
    try:
        index = json.loads(git.show(commit, "built-files/index.json"))
    except json.JSONDecodeError as e:
        raise ReportError(f"built-files/index.json is not valid JSON: {e}") from e
    lists = index.get("lists")
    if not isinstance(lists, dict) or not lists:
        raise ReportError("built-files/index.json has no 'lists'")
    return {name.split("--")[0] for name, v in lists.items() if not v.get("tree")}


def history(git: Git, to_sha: str, from_sha: str):
    """First appearance of each (series, upstream), and which were ever in a series at or before from."""
    log = git.run("log", "--format=%H %ct", to_sha, "--", "patches/*/fasttrack.json").split("\n")
    before = set(git.run("rev-list", from_sha).split())
    first: dict[tuple[str, str], int] = {}
    ever_before: set[tuple[str, str]] = set()
    for line in filter(None, log):
        sha, ts = line.split()
        for series, fixes in fixes_at(git, sha).items():
            for up in fixes:
                key = (series, up)
                first[key] = min(first.get(key, int(ts)), int(ts))
                if sha in before:
                    ever_before.add(key)
    return first, ever_before


# ------------------------------------------------------------------------ report


def commit_message(git: Git, to_sha: str, p: Patch) -> str:
    """The commit message body of a patch file. Untrusted text: only matched, never run."""
    try:
        text = git.show(to_sha, f"patches/{p.series}/{p.filename}").decode("utf-8", "replace")
    except ReportError:
        return ""
    head, _, rest = text.partition("\n\n")
    body = rest.split("\n---\n", 1)[0]
    return f"{p.subject}\n{body}"


def needs_backport(cves_json: dict, cve: str) -> list[str]:
    out = []
    for series, items in (cves_json.get(cve) or {}).items():
        if any((i or {}).get("status") == "needs-backport" for i in items or []):
            out.append(series)
    return sorted(out, key=series_key)


def classify(text: str, classes) -> tuple[str, float]:
    for label, rx, points in classes:
        if re.search(rx, text, re.I):
            return label, points
    return "", 0.0


def rank(kev: bool, score: dict, text: str) -> dict:
    """Criticality: KEV first, then CVSS (or the commit-text estimate without one), plus EPSS."""
    attack, attack_pts = classify(text, ATTACK)
    impact, impact_pts = classify(text, IMPACT)
    estimate = min((impact_pts or NO_IMPACT) + attack_pts, 10.0)
    cvss = score.get("cvss")
    base = cvss if cvss is not None else estimate
    pct = score.get("percentile") or 0.0
    return {"attack": attack, "impact": impact, "estimate": estimate,
            "rank": round((KEV_POINTS if kev else 0.0) + base + 2.0 * pct, 3)}


def candidates(git: Git, to_sha: str, rows: list[Row], scores: dict) -> list[dict]:
    """Every new CVE, ranked by criticality; the top MAX_CANDIDATES go to the report."""
    try:
        cves_json = json.loads(git.show(to_sha, "cves.json"))
    except (ReportError, json.JSONDecodeError):
        cves_json = {}
    out = []
    for r in rows:
        text = "\n".join(commit_message(git, to_sha, p) for p in r.patches)
        score = scores.get(r.cve, {})
        kev = r.kev or bool(score.get("kev"))
        out.append({
            "cve": r.cve,
            "title": r.patches[0].subject,
            "kev": kev,
            **{k: score.get(k) for k in ("cvss", "vector", "epss", "percentile")},
            **rank(kev, score, text),
            "series": r.series,
            "needs_backport": [s for s in needs_backport(cves_json, r.cve) if s not in r.series],
            "message": text[:4000],
        })
    out.sort(key=lambda c: (-c["rank"], c["cve"]))
    return out[:MAX_CANDIDATES]


# ----------------------------------------------------------------------- scores


def _get_json(url: str, timeout: int = 30):
    req = urllib.request.Request(url, headers={"User-Agent": "armbian-cve-weekly-report"})
    with urllib.request.urlopen(req, timeout=timeout) as f:
        return json.load(f)


def _cvss_from(metrics) -> dict:
    """The newest CVSS: CVE JSON 5 ADP metrics (a list) or NVD metrics (a dict)."""
    found = []
    if isinstance(metrics, list):
        for key in ("cvssV4_0", "cvssV3_1", "cvssV3_0"):
            found += [m[key] for m in metrics if isinstance(m, dict) and isinstance(m.get(key), dict)]
    elif isinstance(metrics, dict):
        for key in ("cvssMetricV40", "cvssMetricV31", "cvssMetricV30"):
            found += [m.get("cvssData") or {} for m in metrics.get(key, [])]
    for d in found:
        if d.get("baseScore") is not None:
            return {"cvss": float(d["baseScore"]), "vector": d.get("vectorString", "")}
    return {}


def fetch_scores(cves: list[str], log=print) -> dict:
    """EPSS for every CVE, CVSS from CISA Vulnrichment, then NVD. Best effort: a failure logs and skips."""
    scores: dict[str, dict] = {c: {} for c in cves}
    for i in range(0, len(cves), 100):
        batch = cves[i:i + 100]
        try:
            for d in _get_json(EPSS_URL + ",".join(batch)).get("data", []):
                if d.get("cve") in scores:
                    scores[d["cve"]].update(epss=float(d["epss"]), percentile=float(d["percentile"]))
        except (OSError, ValueError) as e:
            log(f"weekly-report: EPSS not available: {e}")

    def vulnrichment(cve):
        year, num = cve.split("-")[1:3]
        try:
            j = _get_json(VULNRICHMENT_URL.format(year=year, bucket=int(num) // 1000, cve=cve), timeout=20)
        except (OSError, ValueError):
            return cve, {}
        out = {}
        for adp in j.get("containers", {}).get("adp", []):
            if "cvss" not in out:
                out.update(_cvss_from(adp.get("metrics", [])))
            for m in adp.get("metrics", []):
                opts = (m.get("other") or {}).get("content", {}).get("options", [])
                if any((o or {}).get("Exploitation") == "active" for o in opts):
                    out["kev"] = True
        return cve, out

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for cve, got in pool.map(vulnrichment, cves):
            scores[cve].update(got)

    missing = [c for c in cves if "cvss" not in scores[c]]
    for n, cve in enumerate(missing[:NVD_MAX]):
        if n:
            time.sleep(NVD_PAUSE)
        try:
            vulns = _get_json(NVD_URL + cve).get("vulnerabilities", [])
        except (OSError, ValueError) as e:
            log(f"weekly-report: NVD not available, stopped after {n} lookups: {e}")
            break
        if vulns:
            scores[cve].update(_cvss_from(vulns[0].get("cve", {}).get("metrics", {})))
    have = sum(1 for s in scores.values() if "cvss" in s)
    log(f"weekly-report: scores: EPSS {sum(1 for s in scores.values() if 'epss' in s)}/{len(cves)}, "
        f"CVSS {have}/{len(cves)}")
    return scores


def build(repo: Path, from_ref: str | None, to_ref: str | None, scores: dict | None = None,
          fetch: bool = False) -> Report:
    git = Git(repo)
    try:
        if not from_ref or not to_ref:
            dflt_from, dflt_to = newest_weekly_tags(git)
            from_ref, to_ref = from_ref or dflt_from, to_ref or dflt_to
        from_sha, to_sha = git.commit(from_ref), git.commit(to_ref)

        at_to = fixes_at(git, to_sha)
        if not at_to:
            raise ReportError(f"no patches/<series>/fasttrack.json at {to_ref}")
        at_from = fixes_at(git, from_sha)
        stable = stable_series(git, to_sha)
        series = sorted((s for s in at_to if s in stable), key=series_key)
        left_out = sorted((s for s in at_to if s not in stable), key=series_key)

        first, ever_before = history(git, to_sha, from_sha)

        rows: dict[str, Row] = {}
        per_series: dict[str, int] = {}
        for s in series:
            old_cves = {c for e in at_from.get(s, {}).values() for c in e.get("cves", [])}
            by_cve: dict[str, list[Patch]] = {}
            for up, e in at_to[s].items():
                p = Patch(s, up, e["filename"], e.get("subject", ""), list(e.get("cves", [])),
                          bool(e.get("kev")), first.get((s, up), 0))
                for c in p.cves:
                    by_cve.setdefault(c, []).append(p)
            for cve, patches in by_cve.items():
                if cve in old_cves or any((s, p.upstream) in ever_before for p in patches):
                    continue
                per_series[s] = per_series.get(s, 0) + 1
                rows.setdefault(cve, Row(cve)).patches.extend(patches)

        ordered = sorted(rows.values(), key=lambda r: (r.added, r.cve), reverse=True)
        if scores is None:
            scores = fetch_scores([r.cve for r in ordered], log=lambda m: print(m, file=sys.stderr)) if fetch else {}
        return Report(from_ref, to_ref, from_sha, to_sha, ref_date(git, from_ref, from_sha),
                      ref_date(git, to_ref, to_sha), ordered, per_series, series, left_out,
                      candidates(git, to_sha, ordered, scores))
    finally:
        git.close()


# ----------------------------------------------------------------------- render


def esc(text: str) -> str:
    """Markdown-safe inline text: no HTML, links, tables, emphasis or mentions."""
    text = html.escape(" ".join(str(text).split()), quote=False)
    text = re.sub(r"([\\`*_\[\]|~#])", r"\\\1", text)
    return text.replace("@", "@\u200b")


def cve_link(cve: str) -> str:
    return f"[{cve}]({CVE_URL.format(cve=cve)})"


def long_date(d) -> str:
    if isinstance(d, (int, float)):
        d = dt.datetime.fromtimestamp(d, dt.timezone.utc).date()
    return f"{d:%B} {d.day}, {d.year}"


def patch_url(rep: Report, p: Patch) -> str:
    return f"{REPO_URL}/blob/{rep.to_sha}/patches/{p.series}/{p.filename}"


def totals(rep: Report) -> str:
    parts = [f"{rep.per_series[s]} in {s}" for s in rep.series if rep.per_series.get(s)]
    return f"{rep.total} CVEs fixed" + (f": {', '.join(parts)}." if parts else ".")


def kernel_cell(rep: Report, row: Row) -> str:
    cells = []
    for s in row.series:
        ps = sorted((p for p in row.patches if p.series == s), key=lambda p: p.filename)
        if len(ps) == 1:
            cells.append(f"[{s}]({patch_url(rep, ps[0])})")
        else:
            cells.append(s + " " + " ".join(f"[{i}]({patch_url(rep, p)})" for i, p in enumerate(ps, 1)))
    return "<br>".join(cells)


def render_list(rep: Report) -> str:
    out = [f"# Kernel security fixes, {long_date(rep.from_date)} to {long_date(rep.to_date)}", "",
           totals(rep), "",
           f"Compared: [`{rep.from_ref}`]({REPO_URL}/tree/{rep.from_sha}) and "
           f"[`{rep.to_ref}`]({REPO_URL}/tree/{rep.to_sha}).", ""]
    if rep.rows:
        out += ["| CVE | Fix | Kernel | Added |", "|---|---|---|---|"]
        for r in rep.rows:
            subjects = "; ".join(dict.fromkeys(esc(p.subject) for p in r.patches))
            out.append(f"| {cve_link(r.cve)} | {subjects} | {kernel_cell(rep, r)} | {long_date(r.added)} |")
    else:
        out.append("No new fixes.")
    return "\n".join(out) + "\n"


# scripts/weekly-highlights.py replaces the text between these markers with the AI text
# (title and intro, highlights), and the line with AI_NOTE with who wrote them.
AI_START, AI_END, AI_NOTE = "<!-- ai-highlights -->", "<!-- /ai-highlights -->", "<!-- ai-note -->"
INTRO_START, INTRO_END = "<!-- ai-intro -->", "<!-- /ai-intro -->"
HIGHLIGHTS = 5

# Title and intro when the AI step does not run. The ISO week picks one, so the post changes every week.
INTROS = [
    ("{total} kernel security fixes this week",
     "Another week, another round of kernel fixes. Between {start} and {end}, {total} security fixes "
     "arrived in Armbian kernels: {per}."),
    ("This week in kernel security: {total} fixes",
     "Your Armbian kernel got {total} security fixes between {start} and {end}: {per}."),
    ("{total} fixes to keep your kernel safe",
     "The Linux kernel community kept busy. From {start} to {end}, Armbian picked up {total} of their "
     "security fixes: {per}."),
    ("Kernel update: {total} security fixes",
     "Good news for your board: {total} kernel security fixes landed between {start} and {end}: {per}."),
    ("{total} security fixes for your Armbian kernel",
     "Here is this week's kernel security round-up. Between {start} and {end}, Armbian added {total} "
     "fixes: {per}."),
]


def fallback_highlights(rep: Report) -> list[str]:
    """The top keyword candidates: the highlights when the AI step does not run."""
    picks = rep.candidates[:HIGHLIGHTS] or [
        {"cve": r.cve, "title": r.patches[0].subject, "series": r.series} for r in rep.rows[:HIGHLIGHTS]]
    return [f"- **{cve_link(c['cve'])}**: {esc(c['title']).rstrip('.')} (kernel {', '.join(c['series'])})." for c in picks]


def date_range(a: dt.date, b: dt.date) -> str:
    """December 21–28, 2026 / December 28, 2026 – January 4, 2027 / November 30 – December 7, 2026."""
    if (a.year, a.month) == (b.year, b.month):
        return f"{a:%B} {a.day}–{b.day}, {b.year}"
    if a.year == b.year:
        return f"{a:%B} {a.day} – {b:%B} {b.day}, {b.year}"
    return f"{long_date(a)} – {long_date(b)}"


def excerpt(rep: Report) -> str:
    """The short subtitle of the Ghost post: facts only, always under Ghost's 300 characters."""
    per = [f"{rep.per_series[s]} for kernel {s}" for s in rep.series if rep.per_series.get(s)]
    text = f"{rep.total} kernel security fixes, {date_range(rep.from_date, rep.to_date)}"
    return (f"{text}: {' and '.join(per)}." if per else f"{text}.")[:300]


def facts(rep: Report) -> dict:
    """The numbers and dates every title and intro must state."""
    per = [f"{rep.per_series[s]} for kernel {s}" for s in rep.series if rep.per_series.get(s)]
    overlap = sum(rep.per_series.values()) > rep.total
    return {"total": rep.total, "start": long_date(rep.from_date), "end": long_date(rep.to_date),
            "per_series": {s: rep.per_series[s] for s in rep.series if rep.per_series.get(s)},
            "per": " and ".join(per) + (" (some fixes are in both)" if overlap and len(per) == 2 else
                                        " (some fixes are in more than one)" if overlap else "") if per else "none",
            "overlap": overlap}


def fallback_intro(rep: Report) -> list[str]:
    title, text = INTROS[rep.to_date.isocalendar()[1] % len(INTROS)]
    f = facts(rep)
    return [f"# {title.format(**f)}", "", text.format(**f)]


def post_path(list_path: str) -> str:
    return list_path[:-len(".md")] + "-post.md"


def render_post_md(rep: Report, list_path: str) -> str:
    """The blog post. The merged file becomes the Ghost draft (scripts/ghost-post.py)."""
    full = f"{REPO_URL}/blob/main/{list_path}"
    post = [
        f"<!-- excerpt: {excerpt(rep)} -->",
        INTRO_START, *fallback_intro(rep), INTRO_END, "",
        "**What you need to do:** install your updates as usual, with `armbian-upgrade`, the Update Manager, "
        "or automatic updates.", "",
        "## Worth knowing about", "",
        AI_START, *fallback_highlights(rep), AI_END, "",
        "## When the fixes arrive", "",
        "Stable kernels get these fixes with the stable build **every Monday**, and beta kernels with the next "
        "beta build. Vendor kernels are not covered yet. The fixes cover the Linux kernel only: updates for the rest of the system come from Debian "
        "and Ubuntu. Thank you to the Linux kernel community, who write, review and backport these fixes.", "",
        f"See [the full list of fixes]({full}).",
    ]
    return "\n".join(post) + "\n"


def render_post(rep: Report, list_path: str) -> str:
    """The pull request body: the facts of the report and a copy of the post."""
    body = [
        f"Weekly kernel security report: {long_date(rep.from_date)} to {long_date(rep.to_date)}.", "",
        f"- List: `{list_path}`. {totals(rep)}",
        f"- Compared `{rep.from_ref}` ({rep.from_sha[:12]}) and `{rep.to_ref}` ({rep.to_sha[:12]}).",
    ]
    if rep.left_out:
        body.append(f"- Left out: {', '.join(rep.left_out)}. No Armbian config builds "
                    f"{'this series' if len(rep.left_out) == 1 else 'these series'} from the stable tree.")
    body.append(f"- Post: fixed wording and the {HIGHLIGHTS} top-ranked fixes; the AI step did not run. {AI_NOTE}")
    body += ["", f"Review and edit the post in `{post_path(list_path)}`. After the merge, it becomes a **draft** "
             "in Ghost: someone still publishes it there. Nothing is published automatically.", "",
             "## Blog post", "", "---", "",
             render_post_md(rep, list_path).rstrip("\n"), "", "---"]
    return "\n".join(body) + "\n"


def write(path: str, text: str):
    """Write through a temporary file and a rename: a failed run leaves no partial file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, target)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--from", dest="from_ref", help="older ref (default: second-newest weekly tag)")
    ap.add_argument("--to", dest="to_ref", help="newer ref (default: newest weekly tag)")
    ap.add_argument("--output", help="the full list (Markdown)")
    ap.add_argument("--post", help="the pull request body")
    ap.add_argument("--post-md", help="the blog post (docs/weekly/<date>-post.md)")
    ap.add_argument("--candidates", help="the highlight candidates as JSON, for the AI draft")
    ap.add_argument("--repo", default=".", help="armbian/cve checkout with full history and tags")
    ap.add_argument("--fetch-scores", action="store_true",
                    help="rank by EPSS and CVSS from the network (FIRST, CISA Vulnrichment, NVD)")
    args = ap.parse_args(argv)
    try:
        rep = build(Path(args.repo), args.from_ref, args.to_ref, fetch=args.fetch_scores)
    except ReportError as e:
        print(f"weekly-report: {e}", file=sys.stderr)
        return 1
    list_path = f"docs/weekly/{rep.to_date.isoformat()}.md"
    texts = {args.output: render_list(rep), args.post: render_post(rep, list_path),
             args.post_md: render_post_md(rep, list_path),
             args.candidates: json.dumps({"facts": facts(rep), "candidates": rep.candidates}, indent=1) + "\n"}
    for path, text in texts.items():
        if path:
            write(path, text)
    print(json.dumps({"date": rep.to_date.isoformat(), "list": list_path, "post": post_path(list_path),
                      "total": rep.total,
                      "per_series": rep.per_series, "left_out": rep.left_out,
                      "from": rep.from_ref, "to": rep.to_ref}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
