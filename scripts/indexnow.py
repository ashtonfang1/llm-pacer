#!/usr/bin/env python3
"""Ask IndexNow's search engines to recrawl every URL in the sitemap.

    python3 scripts/indexnow.py

Bing, Yandex, Seznam and Naver share the protocol; Google does not participate.
The key file lives at the project subdirectory rather than the host root, so
every submission carries `keyLocation` — that is what makes it verify.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE_DIR = ROOT / "site"
SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
ENDPOINTS = (
    "https://api.indexnow.org/indexnow",
    "https://www.bing.com/indexnow",
    "https://yandex.com/indexnow",
)


def main() -> int:
    key_files = [path for path in SITE_DIR.glob("*.txt") if re.fullmatch(r"[0-9a-f]{32}", path.stem)]
    if len(key_files) != 1:
        print(f"expected exactly one IndexNow key file in site/, found {len(key_files)}")
        return 1
    key_file = key_files[0]
    key = key_file.stem

    sitemap = ET.parse(SITE_DIR / "sitemap.xml")
    urls = [node.text.strip() for node in sitemap.iter(f"{SITEMAP_NS}loc")]
    host = urls[0].split("/")[2]

    payload = {
        "host": host,
        "key": key,
        "keyLocation": f"https://{host}/llm-pacer/{key_file.name}",
        "urlList": urls,
    }
    body = json.dumps(payload).encode("utf-8")

    print(f"{len(urls)} URLs, key {key}")
    for endpoint in ENDPOINTS:
        request = urllib.request.Request(
            endpoint, data=body, headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                print(f"  {response.status}  {endpoint}")
        except urllib.error.HTTPError as error:
            print(f"  {error.code}  {endpoint}  {error.read()[:120]!r}")
        except OSError as error:
            print(f"  error {endpoint}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
