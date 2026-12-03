"""allow_login: a host can refuse a GoTo login before its tokens are stored (port of
packages/node/test/login-gate.test.ts, plus Python's cancellation and hostile-token cases)."""

import asyncio
import contextlib
import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, cast

import aiohttp
import pytest

from aiogotoconnect.sms import (
    AllowLogin,
    GoToLogin,
    GoToSms,
    GoToSmsError,
    Json,
    LoginExpiredError,
    LoginRefusedError,
    MemoryStore,
    TemporaryError,
    create_goto_sms,
    token_user_id,
)
from aiogotoconnect.sms.login_gate import LoginGate
from aiogotoconnect.sms.server.handlers import HttpRequest, create_handlers

from .fake_goto import FakeGoTo, jwt_of
from .helpers import FROM, LOGGER, PEER, connected_sms, recorder, state_of

T = "default"  # create_goto_sms's default tenant
USER = "user-1"
BLOCKED = "blocked-1"
EMAIL = "someone@example.com"
ME = "/identity/v1/Users/me"
WIPED = "goto-sms: removed the stored GoTo login: the hook refused this account"
NOT_ALLOWED = "The GOTO_REFRESH_TOKEN account isn't allowed for this app"
KEPT_CHANGING = "The stored GoTo login kept changing while it was being checked"
HOUR_MS = 3600_000

Start = Callable[..., Awaitable[GoToSms]]


@pytest.fixture
async def made() -> AsyncIterator[list[GoToSms]]:
    """Instances to close after the test, last made first."""
    instances: list[GoToSms] = []
    yield instances
    while instances:
        await instances.pop().close()


@pytest.fixture
def fake(fake_goto: FakeGoTo) -> FakeGoTo:
    fake_goto.tokens.sub = USER
    fake_goto.me = {"userName": "Someone@Example.com", "emails": [{"value": "b@example.org"}]}
    return fake_goto


@pytest.fixture
def start(fake: FakeGoTo, made: list[GoToSms]) -> Start:
    """A started, not yet connected instance; client credentials come from options."""

    async def run(**opts: Any) -> GoToSms:
        creds = {"client_id": "cid", "client_secret": "csecret"}
        sms = await connected_sms(fake, connect=False, **{**creds, **opts})
        made.append(sms)
        return sms

    return run


@pytest.fixture
def starting(fake: FakeGoTo, made: list[GoToSms]) -> Callable[..., GoToSms]:
    """create_goto_sms without starting it, for tests of startup itself."""

    def make(**opts: Any) -> GoToSms:
        defaults: dict[str, Any] = {
            "encryption_key": "test-key",
            "public_url": "https://app.example",
            "env": {},
            "logger": LOGGER,
            "auth_base_url": fake.url,
            "api_base_url": fake.url,
            "client_id": "cid",
            "client_secret": "csecret",
        }
        sms = create_goto_sms(**{**defaults, **opts})
        made.append(sms)
        return sms

    return make


@pytest.fixture
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as s:
        yield s


class Hook:
    """An async hook that waits for `release`, then answers `answer`."""

    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.calls = 0
        self.asked = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, login: GoToLogin) -> bool:
        self.calls += 1
        self.asked.set()
        await self.release.wait()
        return self.answer

    async def wait_asked(self) -> None:
        await asyncio.wait_for(self.asked.wait(), 5)


@pytest.fixture
async def hook(made: list[GoToSms]) -> AsyncIterator[Hook]:
    """Released before the instances close, so a failing test never waits on it."""
    h = Hook()
    yield h
    h.release.set()


def recording(seen: list[GoToLogin], answer: bool = True) -> AllowLogin:
    def allow(login: GoToLogin) -> bool:
        seen.append(login)
        return answer

    return allow


def not_blocked(login: GoToLogin) -> bool:
    return login.user_id != BLOCKED


def refuse(_login: GoToLogin) -> bool:
    return False


async def new_state(sms: GoToSms) -> str:
    return state_of(await sms.core.auth.start_connect())


async def connect(sms: GoToSms) -> None:
    await sms.core.auth.finish_connect("code-ok", await new_state(sms))


async def store_with_login(
    start: Start, now: Callable[[], float] | None = None, store: MemoryStore | None = None
) -> MemoryStore:
    """A store that already holds a login for the account `fake.tokens.sub` names."""
    store = store or MemoryStore(now)
    sms = await start(store=store, **({"now": now} if now else {}))
    await connect(sms)
    await sms.close()
    return store


def identity_calls(fake: FakeGoTo) -> int:
    return sum(r.path.startswith(ME) for r in fake.requests)


def token_calls(fake: FakeGoTo) -> int:
    return sum(r.path == "/oauth/token" for r in fake.requests)


async def access_of(sms: GoToSms, store: MemoryStore) -> str:
    tokens = cast(dict[str, str], await store.get(T, "tokens"))
    return sms.core.box.open(tokens["access"])


def sha256hex(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def warnings_of(records: list[logging.LogRecord]) -> list[str]:
    return [r.getMessage() for r in records if r.levelno == logging.WARNING]


async def until(what: str, ok: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not ok():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.005)


def assert_not_ready(sms: GoToSms) -> None:
    with pytest.raises(GoToSmsError) as e:
        _ = sms.core
    assert e.value.code == "not_ready"


async def cancel_start(sms: GoToSms, caller: "asyncio.Task[None]") -> None:
    assert sms._start_task is not None
    sms._start_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller


# --- C32: connect ---


async def test_c32_a_refused_login_stores_nothing_and_leaves_the_existing_login_alone(
    fake: FakeGoTo, start: Start
) -> None:
    store = await store_with_login(start)
    before = await store.get(T, "tokens")
    await store.set(T, "login_expired", True)
    fake.tokens.sub = BLOCKED
    gated = await start(store=store, allow_login=not_blocked)
    with pytest.raises(LoginRefusedError) as e:
        await connect(gated)
    assert e.value.code == "login_refused"
    assert await store.get(T, "tokens") == before
    assert await store.get(T, "login_expired") is True, "the expired flag is untouched"

    empty = MemoryStore()
    fresh = await start(store=empty, allow_login=not_blocked)
    with pytest.raises(LoginRefusedError):
        await connect(fresh)
    assert await empty.get(T, "tokens") is None

    # The same instance accepts an allowed account.
    fake.tokens.sub = USER
    await connect(fresh)
    assert (await fresh.status())["connected"] is True


async def test_c32_the_callback_redirects_with_login_refused(fake: FakeGoTo, start: Start) -> None:
    fake.tokens.sub = BLOCKED
    sms = await start(allow_login=refuse, authorize=lambda _r: True)
    handle = create_handlers(sms.core, "<!doctype html>")
    r = await handle(
        HttpRequest(
            method="GET",
            path="/callback",
            query={"code": "code-ok", "state": await new_state(sms)},
            headers={"host": "app.example"},
            cookies={},
            body=None,
        )
    )
    assert r.status == 302
    assert r.redirect == "./?error=login_refused"


# --- C33: seed ---


async def test_c33_a_refused_seed_stores_nothing_and_is_not_retried(
    fake: FakeGoTo, start: Start
) -> None:
    fake.tokens.sub = BLOCKED
    store = MemoryStore()
    sms = await start(store=store, refresh_token="refresh-1", allow_login=not_blocked)
    for _ in range(2):
        with pytest.raises(LoginExpiredError) as e:
            await sms.core.auth.get_access_token()
        assert str(e.value) == NOT_ALLOWED
    assert token_calls(fake) == 1
    assert await store.get(T, "tokens") is None
    assert await store.get(T, "login_expired") is None


async def test_c33_a_refused_seed_keeps_the_existing_login(fake: FakeGoTo, start: Start) -> None:
    store = MemoryStore()
    first = await start(store=store, refresh_token="refresh-1")
    working = await first.core.auth.get_access_token()
    await first.close()

    fake.tokens.refresh = "refresh-2"
    fake.tokens.sub = BLOCKED
    logger, records = recorder()
    sms = await start(
        store=store, refresh_token="refresh-2", allow_login=not_blocked, logger=logger
    )
    before = cast(dict[str, Json], await store.get(T, "tokens"))
    calls = token_calls(fake)
    assert await sms.core.auth.get_access_token() == working
    assert await sms.core.auth.get_access_token() == working
    assert token_calls(fake) == calls + 1, "the refused seed is exchanged once"
    assert await store.get(T, "tokens") == {**before, "seedHash": sha256hex("refresh-2")}
    assert warnings_of(records) == [
        "GOTO_REFRESH_TOKEN changed but its account isn't allowed; keeping the existing login"
    ]


# --- C34: startup ---


async def test_c34_a_stored_login_the_hook_refuses_is_removed_at_start(
    fake: FakeGoTo, start: Start, made: list[GoToSms]
) -> None:
    fake.tokens.sub = BLOCKED
    store = await store_with_login(start)
    await store.set(T, "login_expired", True)
    logger, records = recorder()
    seen: list[GoToLogin] = []
    # No client credentials: the check must not need them.
    sms = await connected_sms(
        fake, connect=False, store=store, logger=logger, allow_login=recording(seen, False)
    )
    made.append(sms)
    assert seen == [GoToLogin(BLOCKED, EMAIL, (EMAIL, "b@example.org"))]
    assert await store.list(T, "tokens") == []
    assert await store.get(T, "login_expired") is None
    assert warnings_of(records) == [WIPED]


async def test_c34_a_stored_login_with_unknown_fields_is_removed_too(
    fake: FakeGoTo, start: Start
) -> None:
    fake.tokens.sub = BLOCKED
    store = await store_with_login(start)
    tokens = cast(dict[str, Json], await store.get(T, "tokens"))
    await store.set(T, "tokens", {**tokens, "later": 1})
    await start(store=store, allow_login=not_blocked)
    assert await store.list(T, "tokens") == []


async def test_c34_a_stored_login_the_hook_allows_is_kept(start: Start) -> None:
    store = await store_with_login(start)
    before = await store.get(T, "tokens")
    sms = await start(store=store, allow_login=not_blocked)
    assert await store.get(T, "tokens") == before
    assert (await sms.status())["connected"] is True


async def test_c34_an_expired_stored_login_is_judged_by_user_id_without_a_request(
    fake: FakeGoTo, start: Start
) -> None:
    clock = [1_000_000_000.0]

    def now() -> float:
        return clock[0]

    store = await store_with_login(start, now)
    clock[0] += HOUR_MS
    seen: list[GoToLogin] = []
    await start(store=store, now=now, allow_login=recording(seen))
    assert seen == [GoToLogin(USER, None, ())]
    assert identity_calls(fake) == 0
    assert await store.get(T, "tokens") is not None


async def test_c34_an_unreadable_stored_login_is_kept_and_the_hook_is_not_called(
    fake: FakeGoTo, start: Start
) -> None:
    fake.tokens.sub = BLOCKED
    store = await store_with_login(start)
    before = await store.get(T, "tokens")
    seen: list[GoToLogin] = []
    await start(store=store, encryption_key="another-key", allow_login=recording(seen, False))
    assert seen == []
    assert await store.get(T, "tokens") == before


async def test_a_login_written_while_the_stored_one_is_judged_is_judged_on_its_own(
    fake: FakeGoTo, start: Start
) -> None:
    good = await (await store_with_login(start)).get(T, "tokens")
    fake.tokens.sub = BLOCKED
    store = await store_with_login(start)
    logger, records = recorder()
    seen: list[str | None] = []

    async def allow(login: GoToLogin) -> bool:
        seen.append(login.user_id)
        # Another process replaces the refused login before this one can remove it.
        if login.user_id == BLOCKED:
            await store.set(T, "tokens", good)
        return login.user_id != BLOCKED

    await start(store=store, logger=logger, allow_login=allow)
    assert seen == [BLOCKED, USER]
    assert await store.get(T, "tokens") == good
    assert WIPED not in warnings_of(records)


async def test_c34_nothing_but_the_identity_lookup_is_asked_of_goto_before_the_hook_settles(
    fake: FakeGoTo, start: Start, starting: Callable[..., GoToSms], hook: Hook
) -> None:
    store = await store_with_login(start)
    await store.set(T, "inbound:mode", "polling")
    fake.inbound.append(
        {
            "id": "m1",
            "from": PEER,
            "to": FROM,
            "body": "hi",
            "timestamp": datetime.now(UTC).isoformat(),
        }
    )
    fake.requests.clear()
    sms = starting(store=store, poll_interval=0.02, from_number=FROM, allow_login=hook)
    ready = asyncio.create_task(sms.start())
    await hook.wait_asked()
    await asyncio.sleep(0.1)  # time for several polls, had polling started
    assert {r.path for r in fake.requests} == {ME}, "only the lookup before the hook settles"
    hook.release.set()
    await ready
    await until(
        "polling to start", lambda: any(r.path.startswith("/messaging/") for r in fake.requests)
    )


async def test_sms_core_is_not_available_until_the_stored_login_is_judged(
    start: Start, starting: Callable[..., GoToSms], hook: Hook
) -> None:
    store = await store_with_login(start)
    sms = starting(store=store, allow_login=hook)
    ready = asyncio.create_task(sms.start())
    await hook.wait_asked()
    assert_not_ready(sms)
    hook.release.set()
    await ready
    assert await sms.core.auth.get_access_token() == await access_of(sms, store)


async def test_a_failed_login_check_leaves_core_unavailable_and_close_releases_the_lock(
    start: Start, starting: Callable[..., GoToSms]
) -> None:
    class BrokenStore(MemoryStore):
        broken = False

        async def get(self, tenant: str, key: str) -> Json:
            if self.broken and key == "tokens":
                raise OSError("disk error")
            return await super().get(tenant, key)

    store = BrokenStore()
    await store_with_login(start, store=store)
    store.broken = True
    sms = starting(store=store, allow_login=lambda _login: True)
    with pytest.raises(OSError, match="disk error"):
        await sms.start()
    assert_not_ready(sms)
    assert await store.get(T, "process-lock") is not None, "the lock was claimed"
    await sms.close()
    assert await store.get(T, "process-lock") is None


async def test_the_login_check_gives_up_after_three_lost_compares_and_startup_fails(
    fake: FakeGoTo, start: Start, starting: Callable[..., GoToSms]
) -> None:
    class LosingStore(MemoryStore):
        losing = False

        async def compare_and_set(self, tenant: str, key: str, expected: Json, next: Json) -> bool:
            if self.losing and key == "tokens":
                return False
            return await super().compare_and_set(tenant, key, expected, next)

    fake.tokens.sub = BLOCKED
    store = LosingStore()
    await store_with_login(start, store=store)
    store.losing = True
    before = await store.get(T, "tokens")
    asked = 0

    def allow(_login: GoToLogin) -> bool:
        nonlocal asked
        asked += 1
        # Past the cap the hook allows, so a missing cap fails the test instead of hanging it.
        return asked > 10

    sms = starting(store=store, allow_login=allow)
    with pytest.raises(TemporaryError) as e:
        await sms.start()
    assert str(e.value) == KEPT_CHANGING
    assert asked == 3
    assert await store.get(T, "tokens") == before
    assert_not_ready(sms)
    calls = len(fake.requests)
    with pytest.raises(TemporaryError):
        await sms.send(PEER, "hi")
    with pytest.raises(TemporaryError):
        await sms.access_token()
    assert len(fake.requests) == calls, "the login is not used"


# --- C35: fail closed ---


async def _rejects(_login: GoToLogin) -> bool:
    raise ValueError("no")


def _throws(_login: GoToLogin) -> bool:
    raise ValueError("no")


async def _one(_login: GoToLogin) -> Any:
    return 1


async def _yes(_login: GoToLogin) -> bool:
    return True


@pytest.mark.parametrize(
    ("allow", "expected"),
    [
        (_throws, False),
        (_rejects, False),
        (lambda _l: 1, False),
        (lambda _l: "yes", False),
        (lambda _l: None, False),
        (_one, False),
        (refuse, False),
        (lambda _l: True, True),
        (_yes, True),
    ],
    ids=["raises", "rejects", "1", "yes", "None", "resolves-1", "False", "True", "resolves-True"],
)
async def test_c35_a_throwing_rejecting_or_non_boolean_hook_refuses(
    fake: FakeGoTo, session: aiohttp.ClientSession, allow: Any, expected: bool
) -> None:
    gate = LoginGate(allow, session, fake.url, LOGGER)
    assert await gate.allows(jwt_of('{"sub":"user-1"}')) is expected


# --- C36, C37 ---


async def test_c36_no_hook_makes_no_identity_request(fake: FakeGoTo, start: Start) -> None:
    store = await store_with_login(start)  # connect
    again = await start(store=store)  # start with a stored login
    await again.core.auth.get_access_token()
    seeded = await start(refresh_token="refresh-1")  # seed
    await seeded.core.auth.get_access_token()
    assert identity_calls(fake) == 0


async def test_c37_user_id_and_email_never_reach_info_logs_or_status(
    fake: FakeGoTo, start: Start
) -> None:
    fake.tokens.sub = BLOCKED
    store = await store_with_login(start)
    logger, records = recorder()

    def allow(login: GoToLogin) -> bool:
        raise ValueError(f"{login.email} {login.user_id}")

    wiped = await start(store=store, logger=logger, allow_login=allow)
    assert await store.get(T, "tokens") is None
    with pytest.raises(LoginRefusedError):
        await connect(wiped)
    seeded = await start(refresh_token="refresh-1", logger=logger, allow_login=allow)
    with pytest.raises(LoginExpiredError):
        await seeded.core.auth.get_access_token()

    assert WIPED in warnings_of(records)
    assert any(r.levelno == logging.DEBUG and "ValueError" in r.getMessage() for r in records), (
        "the hook error is logged by name"
    )
    for r in records:
        text = logging.Formatter().format(r).lower()  # with any traceback
        assert EMAIL not in text
        assert BLOCKED not in text
    for sms in (wiped, seeded):
        text = json.dumps(await sms.status()).lower()
        assert EMAIL not in text
        assert BLOCKED not in text


# --- the hook's input ---


async def test_the_hook_is_not_called_on_refresh(start: Start) -> None:
    clock = [1_000_000_000.0]
    seen: list[GoToLogin] = []
    sms = await start(now=lambda: clock[0], allow_login=recording(seen))
    await connect(sms)
    assert len(seen) == 1
    first = await sms.core.auth.get_access_token()
    clock[0] += HOUR_MS
    assert await sms.core.auth.get_access_token() != first
    await sms.core.auth.force_refresh()
    assert len(seen) == 1


async def test_the_hook_gets_lower_cased_deduped_emails(fake: FakeGoTo, start: Start) -> None:
    fake.me = {
        "userName": "Someone@Example.com",
        "emails": [{"value": "someone@example.com"}, {"value": "b@example.org"}, {}, None],
    }
    store = MemoryStore()
    seen: list[GoToLogin] = []
    sms = await start(store=store, allow_login=recording(seen))
    await connect(sms)
    assert seen == [GoToLogin(USER, EMAIL, (EMAIL, "b@example.org"))]
    # Asked with the login's own new token.
    req = next(r for r in fake.requests if r.path == ME)
    assert req.method == "GET"
    assert req.headers["authorization"] == f"Bearer {await access_of(sms, store)}"


async def test_an_empty_user_name_or_address_counts_as_absent(fake: FakeGoTo, start: Start) -> None:
    fake.me = {"userName": "", "emails": [{"value": ""}, {"value": "B@Example.org"}]}
    seen: list[GoToLogin] = []
    await connect(await start(allow_login=recording(seen)))
    assert seen == [GoToLogin(USER, None, ("b@example.org",))]


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (403, {"userName": EMAIL}),
        (500, None),
        (200, "not json"),
        (200, "[" * 100_000),
        (200, [{"userName": EMAIL}]),
        (200, {"userName": 7, "emails": "x"}),
        (304, None),
        (None, None),
    ],
    ids=["403", "500", "non-json", "deep", "array", "odd-shapes", "304", "hang"],
)
async def test_identity_failures_leave_the_email_unknown_and_still_call_the_hook(
    fake: FakeGoTo, session: aiohttp.ClientSession, status: int | None, body: Any
) -> None:
    access = jwt_of('{"sub":"user-1"}')
    fake.tokens.valid.add(access)
    seen: list[GoToLogin] = []
    if status is None:
        fake.hang_next("GET", ME)
    else:
        fake.fail_next("GET", ME, status, body)
    timeout_s = 0.05 if status is None else 10.0
    gate = LoginGate(recording(seen), session, fake.url, LOGGER, timeout_s=timeout_s)
    assert await gate.allows(access) is True
    assert seen == [GoToLogin(USER, None, ())]
    assert identity_calls(fake) == 1


async def test_lookup_false_makes_no_request(
    fake: FakeGoTo, session: aiohttp.ClientSession
) -> None:
    seen: list[GoToLogin] = []
    gate = LoginGate(recording(seen), session, fake.url, LOGGER)
    assert await gate.allows("opaque", lookup=False) is True
    assert seen == [GoToLogin(None, None, ())]
    assert fake.requests == []


def test_token_user_id() -> None:
    assert token_user_id(jwt_of('{"sub":"user-1"}')) == "user-1"
    for payload in ('{"sub":12345678901234567890}', '{"sub":""}', "{}", "null", "[]", "7"):
        assert token_user_id(jwt_of(payload)) is None, payload
    for token in ("not-a-jwt", "a.b.c", "", "..", "a.b", "a.b.c.d"):
        assert token_user_id(token) is None, token


def test_token_user_id_never_raises_on_hostile_input() -> None:
    huge = "1" * 10_000  # beyond int()'s digit limit
    assert token_user_id(jwt_of("[" * 100_000)) is None
    assert token_user_id(jwt_of('{"sub":' + huge + "}")) is None
    assert token_user_id(jwt_of('{"sub":"user-1","x":NaN}')) is None
    for token in ("é.é.é", "a.\ud800.c", "a.\x00.c", "a.!!!!.c"):
        assert token_user_id(token) is None
    # As in Node, these parse: an odd value elsewhere doesn't hide the user.
    assert token_user_id(jwt_of('{"sub":"user-1","n":' + huge + "}")) == "user-1"
    bad_utf8 = "a.eyJzdWIiOiJ1c2VyLTEiLCJ4Ijoi_yJ9.c"  # {"sub":"user-1","x":"\xff"}
    assert token_user_id(bad_utf8) == "user-1"


def test_allow_login_that_is_not_callable_raises() -> None:
    for bad in (False, True, "", 0, {}):
        with pytest.raises(TypeError, match=r"^goto-sms: allow_login must be callable$"):
            create_goto_sms(store=MemoryStore(), logger=False, allow_login=cast(Any, bad))
    create_goto_sms(store=MemoryStore(), logger=False, allow_login=None)


# --- cancellation (Python only) ---


async def test_cancelling_the_hook_is_not_a_refusal(
    start: Start, starting: Callable[..., GoToSms], hook: Hook
) -> None:
    store = await store_with_login(start)
    before = await store.get(T, "tokens")
    logger, records = recorder()
    sms = starting(store=store, allow_login=hook, logger=logger)
    caller = asyncio.create_task(sms.start())
    await hook.wait_asked()
    await cancel_start(sms, caller)
    assert await store.get(T, "tokens") == before
    assert warnings_of(records) == []
    assert_not_ready(sms)

    # Not cached: the next start asks the hook again.
    hook.release.set()
    await sms.start()
    assert hook.calls == 2
    assert (await sms.status())["connected"] is True


async def test_a_start_cancelled_during_the_hook_still_releases_the_lock_on_close(
    start: Start, starting: Callable[..., GoToSms], hook: Hook
) -> None:
    store = await store_with_login(start)
    sms = starting(store=store, allow_login=hook)
    caller = asyncio.create_task(sms.start())
    await hook.wait_asked()
    await cancel_start(sms, caller)
    assert await store.get(T, "process-lock") is not None
    await sms.close()
    assert await store.get(T, "process-lock") is None


async def test_a_rebuilt_start_hides_the_core_of_the_cancelled_one(
    start: Start, starting: Callable[..., GoToSms], hook: Hook
) -> None:
    class SlowStore(MemoryStore):
        slow = False
        reached = asyncio.Event()

        async def get(self, tenant: str, key: str) -> Json:
            # Read after the login check passed, before start() is done.
            if self.slow and key == "inbound:mode":
                self.reached.set()
                await asyncio.Event().wait()
            return await super().get(tenant, key)

    store = SlowStore()
    await store_with_login(start, store=store)
    store.slow = True
    hook.release.set()
    sms = starting(store=store, allow_login=hook)
    caller = asyncio.create_task(sms.start())
    await asyncio.wait_for(store.reached.wait(), 5)
    await cancel_start(sms, caller)

    store.slow = False
    hook.release.clear()
    hook.asked.clear()
    again = asyncio.create_task(sms.start())
    await hook.wait_asked()
    assert_not_ready(sms)
    hook.release.set()
    await again
    assert (await sms.status())["connected"] is True


async def test_a_cancelled_connect_stores_nothing(start: Start, hook: Hook) -> None:
    store = MemoryStore()
    sms = await start(store=store, allow_login=hook)
    task = asyncio.create_task(connect(sms))
    await hook.wait_asked()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await store.get(T, "tokens") is None


async def test_a_cancelled_seed_check_is_not_remembered_as_refused(
    start: Start, hook: Hook
) -> None:
    sms = await start(refresh_token="refresh-1", allow_login=hook)
    caller = asyncio.create_task(sms.core.auth.get_access_token())
    await hook.wait_asked()
    flight = sms.core.auth._in_flight
    assert flight is not None
    flight.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await caller
    hook.release.set()
    assert isinstance(await sms.core.auth.get_access_token(), str)
