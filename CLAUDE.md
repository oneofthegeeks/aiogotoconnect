# aiogotoconnect

Live: v0.6.0 (2026-12-02) — login hook (`create_goto_sms(allow_login=...)` decides which GoTo accounts may connect), setup page from goto-sms v0.4.0; `aiogotoconnect.sms` (goto-sms for Python: setup page, send, inbound, opt-outs) and calls to the sending number as events (`watch_calls=True`, `on("call")`); 0.4.0 was never published alone. Messaging and voice unchanged since 0.3.2.

## What This Is
Async Python client for GoTo Connect: SMS via Messaging v2 and outbound TTS voice calls via SIP. Consumed by the ha-goto Home Assistant integration.

## Stack
Python >=3.12, aiohttp, audioop-lts on 3.13+, pure-asyncio SIP + RTP, pytest (pytest-asyncio, auto mode). `aiogotoconnect.sms` (0.4.0; call events 0.5.0; `allow_login` 0.6.0): framework-free ASGI app, optional `[sms]` extra (`cryptography>=41`), stdlib sqlite3; ruff + mypy --strict scoped to `src/aiogotoconnect/sms`; e2e uses uvicorn + pytest-playwright.

## Local Development
```bash
git clone git@github.com:oneofthegeeks/aiogotoconnect.git && cd aiogotoconnect
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest -v -W error
```

## Testing
pytest: `.venv/bin/python -m pytest -W error`. All protocol tests run against a fake GoTo SIP server in `tests/sip/fake_goto.py` (UDP, or TLS with an ssl_context) - no network. Live check: `examples/make_call.py`.

SMS package: unit tests in `tests/sms/` (aiohttp fake GoTo in `tests/sms/fake_goto.py`, httpx ASGI transport); `docs/conformance.md` maps C1-C37 to test names, so keep it in sync when renaming tests. Browser e2e: `.venv/bin/python -m pytest e2e` (needs `playwright install chromium`). Lint/types: `.venv/bin/ruff check src/aiogotoconnect/sms tests/sms && .venv/bin/ruff format --check src/aiogotoconnect/sms tests/sms && .venv/bin/mypy (scoped; the older modules are not linted)`.

## Deployment
Tag `vX.Y.Z` (admin-only via tag ruleset) -> GitHub Actions `publish.yml` -> the `pypi` environment PAUSES for the maintainer's manual approval in the Actions UI -> PyPI trusted publishing. Main is PR-only (required checks: test 3.12 + 3.13); work lands via PRs the maintainer merges. No Docker - it's a library.
Secrets (SIP device + OAuth client for live smoke tests): Infisical `home` project, folder `/aiogotoconnect` (prod); pulled ad hoc, nothing is rendered.

## Key Files
`src/aiogotoconnect/`: `auth.py` (GoToOAuth, TokenProvider), `messaging.py` (GoToMessaging), `exceptions.py`, `sip/messages.py` (builders, digest), `sip/transport.py` (UDP/TLS), `sip/audio.py` (WAV -> G.711/G.722 payload), `sip/g722.py` (pure-Python G.722 encoder; decoder is test-only), `sip/rtp.py` (RtpSender), `sip/call.py` (GoToVoice, CallResult).

`src/aiogotoconnect/sms/` (one module per goto-sms Node file): `client.py` (`create_goto_sms`, `GoToSms` lifecycle), `core.py` (resolved options, `AuthorizeRequest`), `oauth.py`, `login_gate.py` (the `allow_login` hook), `directory.py`, `send.py`, `optouts.py`, `log.py`, `secrets.py` (AES-GCM), `inbound/` (`webhook.py`, `poller.py`, `processor.py`, `keywords.py`, `calls.py` = `watch_calls` / `on("call")`, Node has it since goto-sms 0.3.0), `server/` (`handlers.py` framework-free, `asgi.py` adapter, `status.py`), `store/` (file, memory, sqlite, `conformance.py` shared store tests), `setup/` (vendored page + `SETUP_UI_VERSION`), `testing.py`. Also `docs/conformance.md`, `examples/fastapi-app/`, `e2e/`, `scripts/update-setup-page.sh`.

## Gotchas
- GoTo challenges with 407 (Proxy-Authenticate), not 401; 401 is handled too.
- The From user must be the SIP username, never the local IP.
- REGISTER and INVITE use distinct Call-IDs; the digest nonce is bound per method.
- `call_and_play(codecs=("g722", "pcma"))` is the default offer (one m= line, plus telephone-event/101); PCMU is opt-in via `codecs=("pcmu",)`. The preferred codec is pre-encoded while ringing (re-encoded only if the answer differs), and 0.3 s of trailing silence keeps the BYE from clipping the last word.
- G.722 rtpmap is `G722/8000` (RFC 3551 quirk: RTP clock is 8 kHz though sampling is 16 kHz), so `sip/rtp.py` is unchanged: 160 bytes / 160 ticks per 20 ms frame.
- `publish.yml` runs `pytest -W error` (CI does not): any new startup warning blocks a release. `asyncio_default_fixture_loop_scope` is set for that reason (v0.3.2's first publish died on it).
- `audioop` deprecation warning is suppressed at import on 3.12 (audioop-lts on 3.13+).
- REGISTER happens per call (no persistent registration).
- TLS defaults to verified system CAs; tests inject a self-signed context via `ssl_context`.
- SMS: `aiogotoconnect.sms` must not import `cryptography` at import time (optional extra); `create_goto_sms` checks for it. Its `GoToApiError` is not re-exported at the top level (name clash with `aiogotoconnect.GoToApiError`).
- SMS setup page is vendored (byte-for-byte) from a goto-sms release (now v0.4.0, with the refused-login copy): update with `scripts/update-setup-page.sh vX.Y.Z`, never hand-edit `sms/setup/`.
- Calls (`inbound/calls.py`, 0.5.0): the call-reports API is partly documented; its observed shape is in that module's docstring and in `docs/superpowers/specs/2026-11-18-call-events-design.md`. A refusal (scope `cr.v1.read` missing) backs off to hourly and must never mark the login expired. Not in Node or the shared contract yet: add the `calls` status key to `contract/http.md` when Node lands.
- `GOTO_SMS_ENV=production` refuses `log_only` at construction and `allow_unauthenticated_setup` without `authorize` (checked at `asgi_app()`). Node behaviour wins when this port and Node disagree.
- `allow_login` (`login_gate.py`, 0.6.0; Node `allowLogin` since goto-sms 0.4.0): fail closed, only a literal `True` allows; no timeout on the hook itself (the identity lookup has 10 s); runs before a login/seed is stored and once in `start()`, never on refresh. Decide by `user_id`, check `emails` not `email`. Never log the id or addresses; an exception is logged at DEBUG by name. Error code `login_refused`; the wipe warning text is fixed (see conformance C32-C37).
