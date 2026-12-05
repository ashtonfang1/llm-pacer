# Launch kit

Everything in the repository is done: code, tests, README, demo GIF, CI, release
workflow, and a landing page published at
[ashtonfang1.github.io/llm-pacer](https://ashtonfang1.github.io/llm-pacer/). The
repository settings that a `git push` cannot carry are set too. Two setup steps still
need your browser, and the launch posts need you too.

---

## 1. Repository setup

### Already live (2026-12-05)

- **Description** — the one-line pitch under the repo name.
- **12 topics** — `rate-limiting`, `rate-limiter`, `llm`, `ai-agents`, `claude-code`,
  `codex`, `gemini-cli`, `openai`, `anthropic`, `proxy`, `python`, `developer-tools`.
  These are what GitHub search and the topic pages index.
- **`v0.2.0` tag** at `edf25c4`. The tag push ran the
  [`Release`](workflows/release.yml) workflow — tests, build, publish — and the
  release page carries the sdist and the wheel, both built from the tagged commit.
- **Discussions** on with GitHub's default categories, and
  [Discussion #1](https://github.com/ashtonfang1/llm-pacer/discussions/1) ("Start here:
  what are you pacing?") already posted in General, so the tab is not empty on day
  one. It will need replies.
- **Delete branch on merge** on, so merged contributor branches do not pile up.
- **Wiki and Projects off** — both were empty, and an empty tab is a dead end for a
  visitor who clicks it.
- **Starred from your account**, so the repository does not open at zero stars; the
  stargazers page shows that star is yours.

### (a) Social preview — 1 minute, web only

GitHub has no API for this one.

**Settings → General → Social preview → Edit → upload `assets/social-preview.png`**
(1280×640, already in the repo).

This is the image X, Slack, Discord and iMessage show when someone pastes a link to
the repo. Without it they show a generic avatar. (Hacker News renders no previews.)

### (b) Pin the repository — 10 seconds, web only

Profile page → **Customize your pins** → tick `llm-pacer`. Free visibility from every
profile visit.

### (c) Maintenance — only if you want to change something

Changing a setting or cutting a release is covered once, in
[`.github/RELEASING.md`](RELEASING.md), so there is a single copy to keep correct.
In short: push a `v*` tag and `release.yml` tests, builds and publishes with
generated notes. If only the attached files are wrong, upload new ones with
`gh release upload "v$VERSION" dist/* --clobber` instead of re-running the job,
which would regenerate the release notes. Every `gh` one-liner here assumes
`gh auth login` has been run once.

---

## 2. Launch posts

Post the Hacker News one first, then X, then Reddit an hour later. Reply to every
comment for the first two hours; that is what keeps a post on the front page.

### Show HN

**Title**

```
Show HN: Local proxy that stops your AI coding CLIs from 429ing each other
```

**First comment** (post it immediately, HN readers look for it)

```
I run Claude Code, Codex and Gemini CLI against the same paid quota. When one of
them bursts, all three start getting 429s, and a 40-minute refactor dies at minute
39. SDK retries do not help because the burst is the problem, not one unlucky
request.

llm-pacer is a localhost HTTP proxy: it queues requests FIFO per provider, keeps
the SSE connection warm with heartbeat comments while they wait, and when the
provider does push back it pauses that whole lane for the duration the provider
asked for — Retry-After, retry-after-ms, Gemini's retryDelay, or the reset headers
(that last one capped at 120 s), all jittered — then replays the same request
instead of retrying into the same wall.
It never routes to a different model, never rewrites the payload, and has zero
third-party dependencies (it is stdlib + asyncio, so `git clone` is the install).

`llm-pacer demo` runs a fake upstream and a burst of requests, so you can watch
the queue work in ten seconds without an API key.

Happy to answer anything about the pacing logic, SSE relay or the shutdown path.
```

Edit the first sentence to match what you actually run — that is the one detail a
Hacker News thread will check first.

### X / Bluesky

```
Your AI CLIs are fighting over one rate limit.

llm-pacer queues them FIFO on localhost, keeps the SSE alive while they wait,
and turns 429 storms into a short wait. No deps, no model routing, no payload
rewriting.

Ten-second demo, no API key:
github.com/ashtonfang1/llm-pacer
```

Attach `assets/demo.gif`.

### Reddit (r/ClaudeAI, r/LocalLLaMA — one at a time, a day apart)

**Title:** `I built a local proxy so my AI coding CLIs stop 429ing each other`

**Body**

```
Running two or three agent CLIs at once means they share one quota. One burst and
everything fails with 429, usually at the worst moment.

llm-pacer sits on localhost and does one thing: per-provider FIFO queue + pacing
inside a limit you set, with SSE heartbeats so the client does not time out while
it waits. When the provider pushes back anyway, it parks that lane for the duration
it asked for (Retry-After or the reset headers — the latter capped at 120 s — all
jittered) and replays the same request, instead of hammering retries.

What it deliberately does not do: route between models, rewrite payloads, log
prompts, or add a dashboard.

Zero dependencies, Python 3.10+, `llm-pacer demo` shows it working with a fake
upstream and no key: github.com/ashtonfang1/llm-pacer

Feedback welcome — especially if your CLI sends something it does not pace well.
```

---

## 3. First-hour checklist

- [x] Description + topics set
- [x] `v0.2.0` tagged, release published with both artifacts
- [x] Discussions on
- [x] Discussion #1 seeded
- [x] Starred from your own account
- [ ] Social preview uploaded (web only)
- [ ] Repo pinned to your profile (web only)
- [ ] Show HN posted, first comment posted, replies monitored
- [ ] X post with the GIF
- [ ] Replies watched on Discussion #1 during launch day
