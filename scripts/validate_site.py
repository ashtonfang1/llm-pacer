#!/usr/bin/env python3
"""Check the assembled Pages site before it is published.

    python3 scripts/validate_site.py _site            # offline, as CI runs it
    python3 scripts/validate_site.py _site --external # also fetch outbound links

Everything here is what a crawler sees: one h1, a title and description short
enough to be used verbatim, a canonical that matches the page's own URL, social
metadata whose values are right rather than merely present, structured data that
parses, a sitemap listing exactly the indexable pages, and internal links that
resolve to a file and an anchor that exist.

`--external` adds a network check of every outbound link. It is off in CI on
purpose: a provider's docs page having a bad day should not fail a deploy.
"""

from __future__ import annotations

import datetime
import json
import pathlib
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from html import unescape
from urllib.parse import urlsplit

SITE = "https://ashtonfang1.github.io/llm-pacer/"
HOST = "ashtonfang1.github.io"
PATH_PREFIX = "/llm-pacer/"
SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
SITEMAP_URL = SITE + "sitemap.xml"
KEY_FILE = re.compile(r"[0-9a-f]{32}")
# Public by design: this is the token Google Search Console issued for the
# URL-prefix property. It must match the live <head> exactly.
GOOGLE_SITE_VERIFICATION = "-rHkaQ_6-rllv4gzJpXIdemT96NZ0yj3-zjKO67F17Q"
LINK_ATTR = re.compile(r"""\b(?:href|src)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


def fail(message: str) -> None:
    raise SystemExit(message)


def clean(value: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", "", value))).strip()


def grab(pattern: str, html: str, label: str, page: str) -> str:
    found = re.search(pattern, html, re.S)
    if not found:
        fail(f"{page}: missing {label}")
    return found.group(1).strip()


def meta_content(html: str, attribute: str, value: str) -> str | None:
    """The content of the meta tag with that attribute value, whatever its order."""
    for tag in re.findall(r"<meta\b[^>]*>", html):
        if f'{attribute}="{value}"' in tag:
            found = re.search(r'content="([^"]*)"', tag)
            return found.group(1) if found else ""
    return None


def check_links(root: pathlib.Path, page: pathlib.Path, html: str, rel: str,
                external: set[str]) -> int:
    """Every internal link must point at a shipped file and a real anchor."""
    checked = 0
    for double, single in LINK_ATTR.findall(html):
        href = unescape(double or single)
        parts = urlsplit(href)
        if parts.scheme and parts.scheme not in ("http", "https"):
            continue
        if parts.netloc and parts.netloc != HOST:
            external.add(href)
            continue

        if parts.path.rstrip("/") == PATH_PREFIX.rstrip("/"):
            target = root  # GitHub redirects the bare path to the slash form
        elif parts.path.startswith(PATH_PREFIX):
            target = root / parts.path[len(PATH_PREFIX):]
        elif parts.path.startswith("/"):
            fail(f"{rel}: absolute path that this site does not serve: {href}")
        elif parts.path:
            target = page.parent / parts.path
        else:
            target = page

        target = target.resolve()
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            fail(f"{rel}: link goes nowhere: {href}")
        checked += 1

        if parts.fragment and f'id="{parts.fragment}"' not in target.read_text(encoding="utf-8"):
            fail(f"{rel}: link points at a missing anchor: {href}")
    return checked


def check_external(links: set[str]) -> None:
    broken = []
    for href in sorted(links):
        request = urllib.request.Request(href, method="GET", headers={"User-Agent": "llm-pacer-site-check"})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                if response.status >= 400:
                    broken.append(f"{href} -> {response.status}")
        except urllib.error.HTTPError as error:
            broken.append(f"{href} -> {error.code}")
        except OSError as error:
            broken.append(f"{href} -> {error}")
    if broken:
        fail("outbound links problem:\n  " + "\n  ".join(broken))
    print(f"outbound links ok: {len(links)}")


def main() -> None:
    args = [arg for arg in sys.argv[1:] if not arg.startswith("--")]
    root = pathlib.Path(args[0] if args else "_site")
    check_external_links = "--external" in sys.argv

    pages = sorted(root.rglob("*.html"))
    if not pages:
        fail("no HTML pages were assembled")

    indexed: list[str] = []
    titles: dict[str, str] = {}
    descriptions: dict[str, str] = {}
    links = 0
    external: set[str] = set()

    for page in pages:
        rel = page.relative_to(root).as_posix()
        html = page.read_text(encoding="utf-8")

        if html.count("<h1") != 1:
            fail(f"{rel}: must have exactly one h1")
        h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S)
        if not h1 or not clean(h1.group(1)):
            fail(f"{rel}: the h1 is empty")
        if not re.search(r'<html[^>]*\blang="[a-z]{2}', html):
            fail(f"{rel}: the html element needs a lang attribute")
        for tag in re.findall(r"<img\b[^>]*>", html):
            if not re.search(r"""\salt\s*=\s*("[^"]*"|'[^']*')""", tag):
                fail(f"{rel}: an image has no alt text: {tag[:80]}")

        graphs = [json.loads(block) for block in re.findall(
            r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]
        for graph in graphs:
            for node in graph.get("@graph", [graph]):
                if not node.get("@type"):
                    fail(f"{rel}: a JSON-LD node has no @type")
                url = node.get("url")
                if isinstance(url, str) and url not in (SITE, SITE + rel):
                    fail(f"{rel}: JSON-LD url is {url!r}, expected this page's own URL")

        links += check_links(root, page, html, rel, external)

        if rel == "404.html":
            if 'name="robots" content="noindex"' not in html:
                fail("404.html must stay noindex")
            continue

        if re.search(r'name="robots"[^>]*content="[^"]*noindex', html):
            fail(f"{rel}: an indexable page must not be noindex")

        title = clean(grab(r"<title>(.*?)</title>", html, "a title", rel))
        if not 15 <= len(title) <= 70:
            fail(f"{rel}: title is {len(title)} characters")
        if len(set(title.lower().split())) < 3:
            fail(f"{rel}: title is not a sentence: {title!r}")
        if title in titles:
            fail(f"{rel}: title is the same as {titles[title]}")
        titles[title] = rel

        description = grab(r'<meta name="description" content="([^"]+)"', html, "a meta description", rel)
        if not 50 <= len(description) <= 165:
            fail(f"{rel}: meta description is {len(description)} characters")
        if len(set(description.lower().split())) < 6:
            fail(f"{rel}: meta description is not a sentence: {description!r}")
        if description in descriptions:
            fail(f"{rel}: meta description is the same as {descriptions[description]}")
        descriptions[description] = rel

        canonical = grab(r'<link rel="canonical" href="([^"]+)"', html, "a canonical link", rel)
        expected = SITE if rel == "index.html" else SITE + rel
        if canonical != expected:
            fail(f"{rel}: canonical is {canonical}, expected {expected}")

        wanted_type = "article" if rel.startswith("guides/") else "website"
        for name, value in (("og:type", wanted_type), ("og:url", canonical),
                            ("twitter:card", "summary_large_image")):
            attribute = "name" if name.startswith("twitter:") else "property"
            actual = meta_content(html, attribute, name)
            if actual is None:
                fail(f"{rel}: missing {name}")
            if actual != value:
                fail(f"{rel}: {name} is {actual!r}, expected {value!r}")
        if not meta_content(html, "property", "og:title"):
            fail(f"{rel}: missing or empty og:title")
        image = meta_content(html, "property", "og:image") or ""
        if not image.startswith(SITE):
            fail(f"{rel}: og:image must be an absolute URL on this site: {image!r}")
        if not (root / image[len(SITE):]).is_file():
            fail(f"{rel}: og:image points at a file that is not shipped: {image}")

        if rel.startswith("guides/"):
            articles = [node for graph in graphs for node in graph.get("@graph", [])
                        if node.get("@type") == "TechArticle"]
            if not articles or not articles[0].get("headline"):
                fail(f"{rel}: needs a TechArticle with a headline")

        indexed.append(canonical)

    # The landing page's head carries this site's only proof of ownership for
    # Google Search Console, so a tidy-up of the head must not silently drop it.
    # Google reads the tag only inside <head>, and a wrong token fails its
    # "Meta tag not found" check, so both the place and the value are enforced.
    home = (root / "index.html").read_text(encoding="utf-8")
    head = home.split("</head>", 1)[0]
    token = meta_content(head, "name", "google-site-verification")
    if token != GOOGLE_SITE_VERIFICATION:
        fail("index.html: <head> needs meta google-site-verification "
             f"{GOOGLE_SITE_VERIFICATION!r}, found {token!r}")

    # The FAQ must read exactly as the FAQPage markup claims it does.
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
    sitemap = ET.parse(root / "sitemap.xml")
    for entry in sitemap.iter(f"{SITEMAP_NS}url"):
        lastmod = entry.findtext(f"{SITEMAP_NS}lastmod") or ""
        try:
            datetime.date.fromisoformat(lastmod)
        except ValueError:
            fail(f"sitemap.xml: lastmod {lastmod!r} is not a YYYY-MM-DD date")
    locs = [node.text.strip() for node in sitemap.iter(f"{SITEMAP_NS}loc")]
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

    if check_external_links:
        check_external(external)

    print(f"site valid: {len(indexed)} indexable pages, {links} internal links")


if __name__ == "__main__":
    main()
