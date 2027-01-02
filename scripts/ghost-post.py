#!/usr/bin/env python3
"""Send a weekly report post (docs/weekly/<date>-post.md) to Ghost as a draft.

Creates the post, or updates it while it is still a draft. A published or
scheduled post is never changed. The slug is fixed per date, so a rerun
updates the same draft. A new draft gets a cover from docs/cover-images/,
picked by ISO week. Needs the markdown package for the HTML.

Environment: GHOST_ADMIN_URL (the site, e.g. https://blog.example.com) and
GHOST_ADMIN_KEY (the Admin API key of a custom integration, "id:secret").
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SLUG = "kernel-security-{date}"
TAGS = ["Security"]
DATE_IN_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})-post\.md$")
COVERS = Path(__file__).resolve().parent.parent / "docs" / "cover-images"
COVER_ALT = "Abstract security illustration in Armbian red"
COVER_CAPTION = "Armbian CVE"


def cover_for(date: str, covers: Path = COVERS) -> Path | None:
    """The cover of a report date: ISO week modulo the number of covers."""
    files = sorted(covers.glob("cover-*.jpg"))
    if not files:
        return None
    return files[dt.date.fromisoformat(date).isocalendar()[1] % len(files)]


class GhostError(Exception):
    pass


def token(key: str, now: int | None = None) -> str:
    """A 5-minute Admin API token: HS256 over the hex secret, key id in the header."""
    try:
        kid, secret = key.split(":", 1)
        raw = bytes.fromhex(secret)
    except ValueError as e:
        raise GhostError("GHOST_ADMIN_KEY must be 'id:secret' (hex secret)") from e
    now = int(time.time()) if now is None else now

    def b64(data: dict) -> bytes:
        return base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).rstrip(b"=")

    signing = b64({"alg": "HS256", "typ": "JWT", "kid": kid}) + b"." + b64({"iat": now, "exp": now + 300, "aud": "/admin/"})
    sig = base64.urlsafe_b64encode(hmac.new(raw, signing, hashlib.sha256).digest()).rstrip(b"=")
    return (signing + b"." + sig).decode()


EXCERPT_MAX = 300  # Ghost's limit for custom_excerpt


def short_excerpt(paragraph: str) -> str:
    """Whole sentences that fit in EXCERPT_MAX; a long first sentence ends at a word, with an ellipsis."""
    text = re.sub(r"[*_`]", "", " ".join(paragraph.split()))
    out = ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if len(out) + len(sentence) + 1 > EXCERPT_MAX:
            break
        out = f"{out} {sentence}".strip()
    if not out:
        out = text[:EXCERPT_MAX - 1].rsplit(" ", 1)[0].rstrip(",;:") + "\u2026"
    return out


def split_post(text: str) -> tuple[str, str, str]:
    """Title (the first '# ' line), the Markdown body without it, and the excerpt: the
    '<!-- excerpt: ... -->' line of weekly-report.py, else the intro's first sentences."""
    given = re.search(r"<!--\s*excerpt:\s*(.*?)\s*-->", text, flags=re.S)
    text = re.sub(r"<!--.*?-->\n?", "", text, flags=re.S)  # the markers
    lines = text.strip().splitlines()
    if not lines or not lines[0].startswith("# "):
        raise GhostError("the post must start with a '# Title' line")
    title = lines[0][2:].strip()
    body = "\n".join(lines[1:]).strip() + "\n"
    if given:
        return title, body, short_excerpt(given.group(1))
    first = next((p for p in body.split("\n\n") if p.strip() and not p.lstrip().startswith(("#", "-", "*"))), "")
    return title, body, short_excerpt(first)


def to_html(markdown_text: str) -> str:
    import markdown
    return markdown.markdown(markdown_text, extensions=["tables", "sane_lists"])


class Ghost:
    def __init__(self, url: str, key: str):
        self.api = url.rstrip("/") + "/ghost/api/admin"
        self.key = key

    def request(self, method: str, path: str, data: dict | None = None) -> dict | None:
        req = urllib.request.Request(
            self.api + path, method=method,
            data=json.dumps(data).encode() if data is not None else None,
            headers={"Authorization": f"Ghost {token(self.key)}", "Accept-Version": "v5.0",
                     "Content-Type": "application/json", "User-Agent": "armbian-cve-weekly-report"})
        try:
            with urllib.request.urlopen(req, timeout=30) as f:
                return json.load(f)
        except urllib.error.HTTPError as e:
            if e.code == 404 and method == "GET":
                return None
            detail = e.read().decode("utf-8", "replace")[:500]
            raise GhostError(f"{method} {path}: HTTP {e.code}: {detail}") from e
        except urllib.error.URLError as e:
            raise GhostError(f"{method} {path}: {e.reason}") from e

    def upload(self, image: Path) -> str:
        """Upload an image; returns its Ghost URL."""
        boundary = "----armbian" + hashlib.sha1(image.name.encode()).hexdigest()[:16]
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="purpose"\r\n\r\nimage\r\n'.encode(),
                 f'--{boundary}\r\nContent-Disposition: form-data; name="ref"\r\n\r\n{image.name}\r\n'.encode(),
                 (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{image.name}"\r\n'
                  f'Content-Type: image/jpeg\r\n\r\n').encode() + image.read_bytes() + b"\r\n",
                 f"--{boundary}--\r\n".encode()]
        req = urllib.request.Request(
            self.api + "/images/upload/", method="POST", data=b"".join(parts),
            headers={"Authorization": f"Ghost {token(self.key)}", "Accept-Version": "v5.0",
                     "Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": "armbian-cve-weekly-report"})
        try:
            with urllib.request.urlopen(req, timeout=60) as f:
                return json.load(f)["images"][0]["url"]
        except (urllib.error.URLError, KeyError, IndexError, ValueError) as e:
            raise GhostError(f"image upload failed: {e}") from e

    def upsert_draft(self, slug: str, post: dict, cover: Path | None = None) -> tuple[str, dict]:
        """Create the draft, or update it while it is a draft. Returns (what happened, post).
        The cover and its caption are set only when the draft has none: an editor's choice in Ghost stays."""
        found = self.request("GET", f"/posts/slug/{slug}/?formats=html")
        old = found["posts"][0] if found and found.get("posts") else None
        if old and old.get("status") != "draft":
            return f"kept: the post is already {old.get('status')}", old
        added = []
        if cover and not (old or {}).get("feature_image"):
            post = dict(post, feature_image=self.upload(cover), feature_image_alt=COVER_ALT)
            added.append(f"cover {cover.name}")
        if not (old or {}).get("feature_image_caption"):
            post = dict(post, feature_image_caption=COVER_CAPTION)
            added.append("caption")
        extra = f" ({', '.join(added)})" if added else ""
        if old:
            post = dict(post, updated_at=old["updated_at"])
            got = self.request("PUT", f"/posts/{old['id']}/?source=html", {"posts": [post]})
            return "updated the draft" + extra, got["posts"][0]
        got = self.request("POST", "/posts/?source=html", {"posts": [dict(post, slug=slug)]})
        return "created a draft" + extra, got["posts"][0]


def build_post(text: str, html: str | None = None) -> dict:
    title, body, excerpt = split_post(text)
    return {"title": title, "html": html if html is not None else to_html(body), "status": "draft",
            "custom_excerpt": excerpt, "tags": [{"name": t} for t in TAGS]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("post", help="docs/weekly/<date>-post.md")
    ap.add_argument("--dry-run", action="store_true", help="print the request body, send nothing")
    args = ap.parse_args(argv)

    path = Path(args.post)
    m = DATE_IN_NAME.search(path.name)
    if not m:
        print(f"ghost-post: {path}: the name must end in <date>-post.md", file=sys.stderr)
        return 1
    slug = SLUG.format(date=m.group(1))
    try:
        post = build_post(path.read_text())
        if args.dry_run:
            cover = cover_for(m.group(1))
            print(json.dumps({"slug": slug, "cover": cover.name if cover else None, **post}, indent=1))
            return 0
        url, key = os.environ.get("GHOST_ADMIN_URL"), os.environ.get("GHOST_ADMIN_KEY")
        if not url or not key:
            print("::notice::ghost-post: GHOST_ADMIN_URL or GHOST_ADMIN_KEY is not set: nothing sent")
            return 0
        what, got = Ghost(url, key).upsert_draft(slug, post, cover_for(m.group(1)))
    except GhostError as e:
        print(f"ghost-post: {e}", file=sys.stderr)
        return 1
    print(f"ghost-post: {slug}: {what}: {got.get('url', '')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
