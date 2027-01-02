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
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

REPO_URL = "https://github.com/armbian/cve"
WEEKLY_TAG = re.compile(r"^weekly-(\d{4}-\d{2}-\d{2})$")
MAX_CANDIDATES = 15

# Keyword groups for highlight candidates. Label -> pattern on the commit message.
KEYWORDS = [
    ("unprivileged or local user", r"\bunprivileged\b|\blocal (?:user|attacker)s?\b"),
    ("remote attacker", r"\bremote(?:ly)?\b.{0,40}\b(?:attacker|trigger|exploit)|\bremote attacker"),
    ("memory leak", r"\bmemory leak|\bleaks? memory\b|\bkmemleak\b"),
    ("use-after-free", r"\buse[- ]after[- ]free\b|\bUAF\b"),
    ("out-of-bounds access", r"\bout[- ]of[- ]bounds?\b|\bOOB\b|\boverflow"),
    ("crash", r"\bcrash|\bpanic\b|\boops\b|\bNULL pointer dereference|\bBUG:"),
]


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


def candidates(git: Git, to_sha: str, rows: list[Row]) -> list[dict]:
    try:
        cves_json = json.loads(git.show(to_sha, "cves.json"))
    except (ReportError, json.JSONDecodeError):
        cves_json = {}
    out = []
    for r in rows:
        text = "\n".join(commit_message(git, to_sha, p) for p in r.patches)
        matched = [label for label, rx in KEYWORDS if re.search(rx, text, re.I)]
        if not (r.kev or matched):
            continue
        out.append({
            "cve": r.cve,
            "title": r.patches[0].subject,
            "kev": r.kev,
            "matched": matched,
            "series": r.series,
            "needs_backport": [s for s in needs_backport(cves_json, r.cve) if s not in r.series],
            "message": text[:4000],
        })
    out.sort(key=lambda c: (not c["kev"], -len(c["matched"]), c["cve"]))
    return out[:MAX_CANDIDATES]


def build(repo: Path, from_ref: str | None, to_ref: str | None) -> Report:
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
        return Report(from_ref, to_ref, from_sha, to_sha, ref_date(git, from_ref, from_sha),
                      ref_date(git, to_ref, to_sha), ordered, per_series, series, left_out,
                      candidates(git, to_sha, ordered))
    finally:
        git.close()


# ----------------------------------------------------------------------- render


def esc(text: str) -> str:
    """Markdown-safe inline text: no HTML, links, tables, emphasis or mentions."""
    text = html.escape(" ".join(str(text).split()), quote=False)
    text = re.sub(r"([\\`*_\[\]|~#])", r"\\\1", text)
    return text.replace("@", "@\u200b")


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
            out.append(f"| {r.cve} | {subjects} | {kernel_cell(rep, r)} | {long_date(r.added)} |")
    else:
        out.append("No new fixes.")
    return "\n".join(out) + "\n"


# scripts/weekly-highlights.py replaces the text between these markers with the AI picks,
# and the line with AI_NOTE with who chose them.
AI_START, AI_END, AI_NOTE = "<!-- ai-highlights -->", "<!-- /ai-highlights -->", "<!-- ai-note -->"
HIGHLIGHTS = 5


def fallback_highlights(rep: Report) -> list[str]:
    """The top keyword candidates: the highlights when the AI step does not run."""
    picks = rep.candidates[:HIGHLIGHTS] or [
        {"cve": r.cve, "title": r.patches[0].subject, "series": r.series} for r in rep.rows[:HIGHLIGHTS]]
    return [f"- **{c['cve']}**: {esc(c['title']).rstrip('.')} (kernel {', '.join(c['series'])})." for c in picks]


def render_post(rep: Report, list_path: str) -> str:
    per = [f"{rep.per_series[s]} for kernel {s}" for s in rep.series if rep.per_series.get(s)]
    overlap = " Some fixes apply to more than one kernel." if sum(rep.per_series.values()) > rep.total else ""
    full = f"{REPO_URL}/blob/main/{list_path}"
    post = [
        f"# {rep.total} kernel security fixes this week", "",
        f"Between {long_date(rep.from_date)} and {long_date(rep.to_date)}, Armbian added "
        f"{rep.total} kernel security fixes: {' and '.join(per) if per else 'none'}.{overlap}", "",
        "**What you need to do:** install your updates as usual.", "",
        "## Worth knowing about", "",
        AI_START, *fallback_highlights(rep), AI_END, "",
        "## When the fixes arrive", "",
        "Stable kernels get them with the stable build every Monday. Beta kernels get them with the next "
        "beta build. Vendor kernels are not covered yet.", "",
        "These fixes are for the Linux kernel only. Updates for the rest of the system come from Debian and Ubuntu.", "",
        f"The full list: {full}", "",
        "Thank you to the Linux kernel community, who write, review and backport these fixes.",
    ]
    body = [
        f"Weekly kernel security report: {long_date(rep.from_date)} to {long_date(rep.to_date)}.", "",
        f"- List: `{list_path}`. {totals(rep)}",
        f"- Compared `{rep.from_ref}` ({rep.from_sha[:12]}) and `{rep.to_ref}` ({rep.to_sha[:12]}).",
    ]
    if rep.left_out:
        body.append(f"- Left out: {', '.join(rep.left_out)}. No Armbian config builds "
                    f"{'this series' if len(rep.left_out) == 1 else 'these series'} from the stable tree.")
    body.append(f"- Highlights: the {HIGHLIGHTS} top keyword matches; the AI step did not run. {AI_NOTE}")
    body += ["", "Do not merge without review. Nothing is published automatically.", "",
             "## Draft blog post", "",
             "Check the draft, then paste it into Ghost.", "", "---", "",
             *post, "", "---", "",
             "## Highlight candidates", "",
             f"The highlights above are chosen from these fixes. Keyword matches, not a severity rating. "
             f"KEV-listed (known exploited) fixes come first.", ""]
    if not rep.candidates:
        body.append("No fix matched the keywords.")
    for c in rep.candidates:
        line = (f"- **{c['cve']}**{' (KEV: known exploited)' if c['kev'] else ''}: {esc(c['title']).rstrip('.')}. "
                f"Matched: {', '.join(c['matched']) or 'none'}. Fixed in: {', '.join(c['series'])}.")
        if c["needs_backport"]:
            line += f" Still needs a backport: {', '.join(c['needs_backport'])}."
        body.append(line)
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
    ap.add_argument("--post", help="the pull request body: draft post and highlight candidates")
    ap.add_argument("--candidates", help="the highlight candidates as JSON, for the AI draft")
    ap.add_argument("--repo", default=".", help="armbian/cve checkout with full history and tags")
    args = ap.parse_args(argv)
    try:
        rep = build(Path(args.repo), args.from_ref, args.to_ref)
    except ReportError as e:
        print(f"weekly-report: {e}", file=sys.stderr)
        return 1
    list_path = f"docs/weekly/{rep.to_date.isoformat()}.md"
    texts = {args.output: render_list(rep), args.post: render_post(rep, list_path),
             args.candidates: json.dumps(rep.candidates, indent=1) + "\n"}
    for path, text in texts.items():
        if path:
            write(path, text)
    print(json.dumps({"date": rep.to_date.isoformat(), "list": list_path, "total": rep.total,
                      "per_series": rep.per_series, "left_out": rep.left_out,
                      "from": rep.from_ref, "to": rep.to_ref}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
