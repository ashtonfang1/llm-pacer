# Security policy

## What llm-pacer is

A local proxy that holds your own API keys and forwards your own traffic to the
provider you configured. It has no accounts, no telemetry, no analytics and no
outbound calls other than the request you asked it to forward.

## Threat model

- **Default binding is `127.0.0.1`.** That is the intended deployment. Anything that
  can reach the port can spend your API quota and use the proxy as a forward proxy, so
  only bind `0.0.0.0` behind something that authenticates and isolates you (the
  Docker image binds `0.0.0.0` inside the container; publish it to loopback, as the
  README does: `-p 127.0.0.1:8787:8787`).
- **Dynamic upstreams are opt-in-ish, not authenticated.** The URL-in-path
  (`/https://host/...`), `X-Pacer-Upstream`, WebSocket and `HTTP CONNECT` routes let
  clients choose the destination. They exist so any CLI works without config. If that
  is not what you want, disable them:

  ```json
  { "allow_dynamic_upstreams": false, "allow_connect_tunnel": false }
  ```

  or `PACER_ALLOW_DYNAMIC_UPSTREAMS=false`, `PACER_ALLOW_CONNECT_TUNNEL=false`.
- **Cloud metadata endpoints are blocked** (`169.254.169.254`, `metadata.google.internal`,
  link-local, multicast and unspecified addresses) for both dynamic upstreams and
  `CONNECT` targets, to stop an SSRF from turning into credential theft.
- **TLS is not intercepted.** `CONNECT` tunnels relay encrypted bytes; the proxy cannot
  see or pace tokens inside them.

## Reporting

Please use GitHub's private vulnerability reporting
(**Security → Report a vulnerability**) rather than a public issue. Include a minimal
repro and the version (`llm-pacer --version`). You will get a response as soon as
possible; please allow time before disclosing publicly.

In scope: SSRF guard bypasses, header/credential leaks across lanes or to the wrong
upstream, queue or quota bypasses, request smuggling in the HTTP/1.1 parser, crashes
that leak memory or hang the server.

Out of scope: the proxy doing what you configured it to do (forwarding to an upstream
you named), rate limits imposed by providers, and anything that requires the attacker
to already control your local process.
