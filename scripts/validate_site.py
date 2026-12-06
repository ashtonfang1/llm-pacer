#!/usr/bin/env python3
"""Check the assembled Pages site before it is published.

    python3 scripts/validate_site.py _site

Everything here is what a crawler sees: one h1, a title and description short
enough to be used verbatim, a canonical that matches the page's own URL, social
metadata, structured data that parses, a sitemap listing exactly the indexable
pages, and internal links that resolve to a file and an anchor that exist.
"""

from __future__ import annotations

import json
import pathlib
import re
import sys
import xml.etree.ElementTree as ET
from html import unescape
from urllib.parse import urlsplit

SITE = "https://ashtonfang1.github.io/llm-pacer/"
SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
SITEMAP_URL = SITE + "sitemap.xml"
KEY_FILE = re.compile(r"[0-9a-f]{32}")


def fail(message: str) -> None:
    raise SystemExit(message)


def clean(value: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", "", value))).strip()


def grab(pattern: str, html: str, label: str, page: str) -> str:
    found = re.search(pattern, html, re.S)
    if not found:
        fail(f"{page}: missing {label}")
    return found.group(1).strip()


def check_links(root: pathlib.Path, page: pathlib.Path, html: str, rel: str) -> int:
    """Every internal link must point at a shipped file, and at a real anchor."""
    checked = 0
    hrefs = re.findall(r'<(?:a|link)\b[^>]*\bhref="([^"]+)"', html, re.S)
    hrefs += re.findall(r'<(?:script|img)\b[^>]*\bsrc="([^"]+)"', html, re.S)
    for href in hrefs:
        parts = urlsplit(unescape(href))
        if parts.scheme or parts.netloc:
            continue  # external, mailto:, data:
        if not parts.path:
            target, anchor = page, parts.fragment
        elif parts.path.startswith("/"):
            if not parts.path.startswith("/llm-pacer/"):
                fail(f"{rel}: link escapes the site without a full URL: {href}")
            target = root / parts.path[len("/llm-pacer/"):]
            anchor = parts.fragment
        else:
            target = page.parent / parts.path
            anchor = parts.fragment

        target = target.resolve()
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            fail(f"{rel}: link goes nowhere: {href}")
        checked += 1

        if anchor:
            if f'id="{anchor}"' not in target.read_text(encoding="utf-8"):
                fail(f"{rel}: link points at a missing anchor: {href}")
    return checked


def main() -> None:
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "_site")
    pages = sorted(root.rglob("*.html"))
    if not pages:
        fail("no HTML pages were assembled")

    indexed: list[str] = []
    links = 0

    for page in pages:
        rel = page.relative_to(root).as_posix()
        html = page.read_text(encoding="utf-8")

        if html.count("<h1") != 1:
            fail(f"{rel}: must have exactly one h1")
        if not re.search(r'<html[^>]*\blang="[a-z]{2}', html):
            fail(f"{rel}: the html element needs a lang attribute")

        graphs = [json.loads(block) for block in re.findall(
            r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]
        for graph in graphs:
            for node in graph.get("@graph", [graph]):
                if not node.get("@type"):
                    fail(f"{rel}: a JSON-LD node has no @type")

        links += check_links(root, page, html, rel)

        if rel == "404.html":
            if 'name="robots" content="noindex"' not in html:
                fail("404.html must stay noindex")
            continue

        title = clean(grab(r"<title>(.*?)</title>", html, "a title", rel))
        if len(title) > 70:
            fail(f"{rel}: title is {len(title)} characters")
        description = grab(r'<meta name="description" content="([^"]+)"', html, "a meta description", rel)
        if len(description) > 165:
            fail(f"{rel}: meta description is {len(description)} characters")

        canonical = grab(r'<link rel="canonical" href="([^"]+)"', html, "a canonical link", rel)
        expected = SITE if rel == "index.html" else SITE + rel
        if canonical != expected:
            fail(f"{rel}: canonical is {canonical}, expected {expected}")

        for name in ("og:type", "og:title", "og:url", "og:image"):
            if f'property="{name}"' not in html:
                fail(f"{rel}: missing {name}")
        if 'name="twitter:card"' not in html:
            fail(f"{rel}: missing twitter:card")

        if rel.startswith("guides/"):
            articles = [node for graph in graphs for node in graph.get("@graph", [])
                        if node.get("@type") == "TechArticle"]
            if not articles or not articles[0].get("headline"):
                fail(f"{rel}: needs a TechArticle with a headline")

        indexed.append(canonical)

    # The FAQ must read exactly as the FAQPage markup claims it does.
    home = (root / "index.html").read_text(encoding="utf-8")
    visible = []
    for details in re.findall(r"<details>(.*?)</details>", home, re.S):
        question = re.search(r"<summary>(.*?)</summary>", details, re.S)
        answer = re.search(r"<p>(.*?)</p>", details, re.S)
        if not question or not answer:
            fail("FAQ entry is missing a question or answer")
        visible.append((clean(question.group(1)), clean(answer.group(1))))

    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', home, re.S)
    if not blocks:
        fail("index.html has no JSON-LD")
    faq_nodes = [node for node in json.loads(blocks[0])["@graph"] if node.get("@type") == "FAQPage"]
    if not faq_nodes:
        fail("index.html JSON-LD has no FAQPage")
    schema_pairs = [(item["name"], item["acceptedAnswer"]["text"]) for item in faq_nodes[0]["mainEntity"]]
    if visible != schema_pairs:
        fail("FAQ JSON-LD does not match the visible FAQ")

    # Every indexable page must be in the sitemap, and every sitemap entry must
    # resolve to a file that is actually shipped.
    locs = [node.text.strip() for node in
            ET.parse(root / "sitemap.xml").iter(f"{SITEMAP_NS}loc")]
    if sorted(locs) != sorted(indexed):
        missing = sorted(set(indexed) - set(locs))
        stale = sorted(set(locs) - set(indexed))
        fail(f"sitemap mismatch: missing {missing}, stale {stale}")
    for loc in locs:
        rel = loc[len(SITE):] or "index.html"
        if not (root / rel).is_file():
            fail(f"sitemap lists a file that is not shipped: {loc}")

    robots = (root / "robots.txt").read_text(encoding="utf-8")
    if f"Sitemap: {SITEMAP_URL}" not in robots:
        fail("robots.txt does not point at the sitemap")

    llms = (root / "llms.txt").read_text(encoding="utf-8")
    for loc in locs:
        if "/guides/" in loc and loc not in llms:
            fail(f"llms.txt does not mention {loc}")

    # An IndexNow key file must contain its own name as the key.
    for key_file in root.glob("*.txt"):
        if KEY_FILE.fullmatch(key_file.stem):
            if key_file.read_text(encoding="utf-8").strip() != key_file.stem:
                fail(f"{key_file.name}: the key file must contain only its key")

    print(f"site valid: {len(indexed)} indexable pages, {links} internal links")


if __name__ == "__main__":
    main()
