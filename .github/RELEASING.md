# Releasing

Maintainer runbook. The [`Release`](workflows/release.yml) workflow runs the test
suite, builds the sdist and wheel, and attaches both to a GitHub release whenever a
`v*` tag is pushed.

## Repository metadata

Set on 2026-12-05: description, 12 topics, Discussions on, Wiki and Projects off,
and `delete_branch_on_merge`. These live in the repository settings rather than the
tree, so a fresh clone does not carry them. If `gh` is not authenticated yet, run
`gh auth login` first. To re-apply or change them:

```bash
gh repo edit ashtonfang1/llm-pacer \
  --description "Zero-dependency local rate-limit proxy for AI CLIs (Claude Code, Codex, Gemini CLI): strict FIFO queue, SSE keep-alives, no 429 storms." \
  --add-topic rate-limiting,rate-limiter,llm,ai-agents,claude-code,codex,gemini-cli,openai,anthropic,proxy,python,developer-tools \
  --enable-discussions \
  --enable-wiki=false \
  --enable-projects=false \
  --delete-branch-on-merge
```

`--<flag>=false` is how `gh repo edit` turns a feature off.

Still web-only (no API): **Settings → General → Social preview** and upload
`assets/social-preview.png`, and pinning the repository on the profile page.

## Cut a release

```bash
VERSION=0.2.1                               # the next version

git tag -a "v$VERSION" -m "llm-pacer v$VERSION"
git push origin "v$VERSION"                 # triggers .github/workflows/release.yml
```

Check that the workflow turned green and that the release page lists
`llm_pacer-<version>.tar.gz` and `llm_pacer-<version>-py3-none-any.whl`.

### If the release job fails or the assets are wrong

The workflow builds from the pushed tag, and its publish step regenerates the release
notes, so **do not re-run the job to repair files**: a re-run rewrites the release
body, and `v0.2.0`'s is hand-written. Repair only the attachments:

```bash
python -m pip install --upgrade build
python -m build
gh release upload "v$VERSION" dist/* --clobber
gh release view "v$VERSION" --json assets --jq '.assets[].name'
```

For a broken build, cut a new tag (for example `v0.2.1`) rather than moving a
published tag: the tagged commit is what the assets were built from.

## PyPI (optional, one-time setup required)

Being on PyPI is what makes `pipx install llm-pacer` work, and it is the difference
between "clone this" and "install this". It needs an account and a trusted publisher,
so it cannot be automated from a clean checkout:

1. Create the project on PyPI and add a **trusted publisher** for
   `ashtonfang1/llm-pacer`, workflow `release.yml`, environment `pypi`.
2. Add a publish job to `release.yml`:

   ```yaml
   publish:
     needs: release
     runs-on: ubuntu-latest
     environment: pypi
     permissions:
       id-token: write
     steps:
       - uses: actions/checkout@v4
       - uses: actions/setup-python@v5
         with: { python-version: "3.12" }
       - run: python -m pip install --upgrade build && python -m build
       - uses: pypa/gh-action-pypi-publish@release/v1
   ```

3. Add the install line to the README only after the first successful publish.

Until then, `pipx install git+https://github.com/ashtonfang1/llm-pacer` is the
supported install path and is verified by the README quick start.
