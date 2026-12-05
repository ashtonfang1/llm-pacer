# Releasing

Maintainer runbook. The [`Release`](workflows/release.yml) workflow runs the test
suite, builds the sdist and wheel, and attaches both to a GitHub release whenever a
`v*` tag is pushed.

## Repository metadata (one-time)

These are not stored in the repo, so they are the steps a fresh clone cannot do:

```bash
gh repo edit ashtonfang1/llm-pacer \
  --description "Patient FIFO rate-limit queue + SSE heartbeats for Gemini CLI, Claude Code, Codex and any OpenAI-compatible CLI. Zero dependencies, zero model fallbacks." \
  --homepage "https://github.com/ashtonfang1/llm-pacer" \
  --add-topic llm,rate-limiting,proxy,gemini-cli,claude-code,codex,aider,openai,anthropic,openrouter,groq,ollama,python,asyncio,sse
```

Then **Settings → General → Social preview** and upload `assets/social-preview.png`.
Optionally enable **Discussions** and pin the repository on the profile.

## Cut a release

```bash
git tag -a v0.2.0 -m "llm-pacer v0.2.0"
git push origin v0.2.0        # triggers .github/workflows/release.yml
```

Check that the workflow turned green and that the release page lists
`llm_pacer-<version>.tar.gz` and `llm_pacer-<version>-py3-none-any.whl`.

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
