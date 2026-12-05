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
  --enable-discussions
```

Wiki and Projects are toggled under **Settings → Features**, not by `gh repo edit`.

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

### Attaching assets to a release that already exists

A tag or release created through the API or the web does **not** fire the `push`
event, so `release.yml` never runs. [`Release assets`](workflows/release-assets.yml)
rebuilds the artifacts from the tagged source and attaches them, which is also the
repair path if an upload half-failed:

```bash
gh workflow run release-assets.yml -f tag=v0.2.0
gh run list --workflow release-assets.yml --limit 1
gh release view v0.2.0 --json assets --jq '.assets[].name'
```

It checks out the tag rather than the default branch, so the files always match the
released commit even when `main` has moved on.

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
