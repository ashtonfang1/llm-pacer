# Search and discovery

The site lives at <https://ashtonfang1.github.io/llm-pacer/>. This note records what
the repository does for search engines, what still needs a browser and an account,
and where to change things when the site moves to its own domain.

## What the repository already does

| Piece | File | Purpose |
| :--- | :--- | :--- |
| Sitemap | `site/sitemap.xml` | Every indexable page. Validation fails if it and the shipped pages ever disagree. |
| Robots | `site/robots.txt` | `Allow: /` plus the sitemap line. |
| AI summary | `site/llms.txt` | Short, link-rich summary for AI crawlers; validation requires every guide to appear in it. |
| Structured data | `site/index.html`, `site/guides/*.html` | `WebSite`, `SoftwareApplication` and `FAQPage` on the landing page; `TechArticle` and `BreadcrumbList` on each guide. |
| Social cards | `og:*` and `twitter:*` in each page's head | 1280×640 preview at `assets/social-preview.png`. |
| IndexNow key | `site/<32 hex>.txt` | Proves ownership for Bing and Yandex submissions. It lives in the project subdirectory, so every submission must send `keyLocation`. |
| Search Console | `site/index.html` | The HTML-tag verification token for the URL-prefix property. |
| Validation | `scripts/validate_site.py` | Run by the Pages workflow before every deploy: one non-empty `h1`, title and description lengths and uniqueness, no `noindex` on an indexable page, canonical and social metadata values, an `og:image` that is actually shipped, image alt text, JSON-LD that parses and points at this site, visible-FAQ/schema parity, sitemap coverage and real dates, every internal link and anchor, the IndexNow key file, and the Search Console token in the landing page's `<head>`. `--external` also fetches outbound links. |

`make check-site` runs the same validation locally.

## Before you publish a change

```sh
make check-site
```

After the deploy has finished, and only then, tell the search engines about the new
URLs. The script reads them from the sitemap, so there is no second list to maintain:

```sh
python3 scripts/indexnow.py
```

Bing, Yandex, Seznam and Naver share the IndexNow protocol. Google does not.

## The parts that need your account

### 1. Google Search Console

This is the step that gates indexing, and it cannot be automated from a repository.

Google ignores IndexNow, and it will not read `robots.txt` from a project
subdirectory: `https://ashtonfang1.github.io/robots.txt` belongs to the user site,
which does not exist, so the sitemap has to be submitted by hand once.

1. Open <https://search.google.com/search-console> and add a **URL prefix** property
   for `https://ashtonfang1.github.io/llm-pacer/`. The HTML-tag method below cannot
   verify a **Domain** property — that one needs a DNS record — so URL prefix is the
   only workable kind for this GitHub Pages address.
2. Choose the **HTML tag** verification method. The tag is already in the head of
   `site/index.html` and the live page ships it: press **Verify**. Verification checks
   the deployed page, not the repository, so it only works after the deploy that
   carries the tag has finished. The tag is public and safe to commit; if Search
   Console ever shows a new token, replace the `content` value there and
   `GOOGLE_SITE_VERIFICATION` in `scripts/validate_site.py`. The validator fails the
   build if the tag leaves `<head>` or the two values disagree.
3. **Submit the sitemap.** Open **Indexing → Sitemaps**. The "Add a new sitemap"
   box already shows the property URL as its grey prefix; type `sitemap.xml` with no
   leading slash and press **Submit**, so the prefix supplies the path. That matters
   here: the host root has no sitemap (`https://ashtonfang1.github.io/sitemap.xml`
   returns 404), so the no-slash form is the one that cannot be read as a root path.
   The report shows only the latest request. If the submission registered, `Submitted`
   moves to today at once; `Type` then changes from `Unknown` to `Sitemap`, `Last read`
   fills in and `Discovered pages` reads `4` once Google has read the file, which can
   take hours to days. **Success** means fetched and read, not indexed; **Couldn't
   fetch** means Google got no usable file, which can happen even when the file is valid
   (host load, transient errors). Check the file yourself before resubmitting, and
   check back in 24–48 hours rather than pressing Submit daily:

   ```sh
   curl -sS -D - -o /dev/null https://ashtonfang1.github.io/llm-pacer/sitemap.xml
   ```

   `HTTP/2 200` with `content-type: application/xml` (the current state) means the
   file is fine; submit `sitemap.xml` again to record a new request. If `Submitted`
   still does not change, or the box refuses the duplicate, open the row, use the ⋮
   menu on its own details page (**Remove sitemap**) and add it again. Open the row for
   the specific reason when a fetch fails. The host-root `robots.txt` returns 404,
   which does not block a sitemap.
4. **Request indexing for the four URLs.** Open **URL inspection**, paste one URL into
   the box at the top and press Enter. The four are:

   ```text
   https://ashtonfang1.github.io/llm-pacer/
   https://ashtonfang1.github.io/llm-pacer/guides/claude-code-429.html
   https://ashtonfang1.github.io/llm-pacer/guides/openai-429.html
   https://ashtonfang1.github.io/llm-pacer/guides/gemini-429.html
   ```

   The report reads "URL is on Google" when the page is already indexed; there is then
   no Request indexing button, so skip it. Otherwise it reads "URL is not on Google":
   click **Test live URL** and wait for the live test to report `URL is available to
   Google`, `Crawl allowed?` yes and `Page fetch` successful, then click **Request
   indexing** and wait for the "Indexing requested" confirmation. This works even while
   the sitemap still says *Couldn't fetch*. The quota is small and unpublished; if
   the button is unavailable or you see the daily-limit message, try that URL again
   the next day. A request is a priority hint, not a guarantee. **Indexing → Pages**
   is where the outcome appears.

### 2. Bing Webmaster Tools (optional)

IndexNow already tells Bing about new URLs without an account. An account adds the
crawl reports; importing from Search Console is the quickest route.

### 3. A custom domain, when there is one

As a bare name, `llm-pacer` is already taken by an unrelated npm package and a DEV
article about it, so this site competes for its own brand. A domain such as
`llm-pacer.dev` removes that collision and gives the host root a real `robots.txt`.

To move:

1. Add the domain under **Settings → Pages → Custom domain**. Do not add a `CNAME`
   file: this repository publishes through a custom Actions workflow, and GitHub
   ignores any `CNAME` in that artifact — the domain lives in the Pages settings,
   not in the repository.
2. Replace the origin everywhere it is written down:

   ```sh
   grep -rn 'ashtonfang1.github.io/llm-pacer\|/llm-pacer/' site scripts docs README.md
   ```

   That finds the five pages (`canonical`, `og:url`, `og:image`, `twitter:image` and
   the JSON-LD `@id`s), `sitemap.xml`, `robots.txt`, `llms.txt`, the guide links,
   `site/404.html`, the two links in `README.md`, the `SITE` and `PATH_PREFIX`
   constants in `scripts/validate_site.py`, and the path prefix `scripts/indexnow.py`
   uses for `keyLocation`.
3. Deploy, verify the new origin in Search Console (the old property does not cover
   it: a URL-prefix property on the new origin can reuse this same HTML tag, while a
   Domain property needs a DNS record), submit its sitemap, and run
   `python3 scripts/indexnow.py`.

## What nothing in this repository can do

Ranking is not a file you can commit. It needs the pages to be indexed (above), time,
and links from other sites that chose to point here. No change in this repo
guarantees a position for any query, and the site should never claim one.
