"""The host's `allow_login` hook: whose GoTo login is this, and may this app use it? (Port of Node
login-gate.ts.)"""

import base64
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import aiohttp

from aiogotoconnect.sms.errors import GoToApiError
from aiogotoconnect.sms.http import error_name

DEFAULT_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class GoToLogin:
    """The GoTo account behind a login, as far as it is known."""

    # GoTo's user id; None when the access token doesn't carry one.
    user_id: str | None
    # Lower-cased; None when GoTo didn't say (usually the case at startup).
    email: str | None
    # Every address GoTo gave, lower-cased, `email` first; empty when unknown.
    emails: tuple[str, ...] = ()


# Only a literal True allows the login; any other value or an exception refuses it.
AllowLogin = Callable[[GoToLogin], bool | Awaitable[bool]]


def _reject_constant(_name: str) -> Any:
    # JSON.parse rejects NaN/Infinity; Python's json accepts them unless told otherwise.
    raise ValueError("non-standard JSON constant")


def _parse_object(text: str) -> dict[str, Any]:
    """The JSON object in `text`, {} for any other JSON value. Integers are read as floats, as in
    JS: int() refuses a very long one, and no number here matters."""
    body = json.loads(text, parse_int=float, parse_constant=_reject_constant)
    return body if isinstance(body, dict) else {}


def token_user_id(access_token: str) -> str | None:
    """The `sub` of a JWT access token (unverified: it came straight from GoTo), or None. Only a
    non-empty string counts. Never raises."""
    parts = access_token.split(".")
    if len(parts) != 3:
        return None
    try:
        # Excess padding is ignored. Bad UTF-8 is replaced, as in Node.
        payload = base64.urlsafe_b64decode(parts[1] + "==").decode("utf-8", errors="replace")
        sub = _parse_object(payload).get("sub")
    except Exception:  # noqa: BLE001 - not base64, not JSON, RecursionError (deep nesting), ...
        return None
    return sub if isinstance(sub, str) and sub != "" else None


class LoginGate:
    def __init__(
        self,
        allow: AllowLogin,
        session: aiohttp.ClientSession,
        api_base_url: str,
        logger: logging.Logger,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self._allow = allow
        self._session = session
        self._api_base_url = api_base_url
        self._logger = logger
        # For the identity request; the hook itself has no timeout.
        self._timeout_s = timeout_s

    async def allows(self, access_token: str, *, lookup: bool = True) -> bool:
        """Whether the hook allows the account behind this access token. Raises nothing but a
        cancellation, which is not a refusal. `lookup=False` skips the identity request, so the
        hook gets the user id only."""
        email, emails = await self._emails(access_token) if lookup else (None, ())
        try:
            answer: object = self._allow(GoToLogin(token_user_id(access_token), email, emails))
            if inspect.isawaitable(answer):
                answer = await answer
            return answer is True
        except Exception as err:  # noqa: BLE001 - a failing hook refuses
            # By name only: the message may hold the email.
            self._logger.debug("goto-sms: the allow_login hook failed (%s)", error_name(err))
            return False

    async def _emails(self, access_token: str) -> tuple[str | None, tuple[str, ...]]:
        """Asked directly, not through the store-backed http: this login isn't stored yet."""
        try:
            async with self._session.get(
                f"{self._api_base_url}/identity/v1/Users/me",
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                # The total timeout also covers reading the body.
                timeout=aiohttp.ClientTimeout(total=self._timeout_s),
            ) as res:
                if not 200 <= res.status < 300:
                    raise GoToApiError(res.status, "")
                me = _parse_object(await res.text(errors="replace"))
        except Exception as err:  # noqa: BLE001 - whatever failed, the address is unknown
            self._logger.debug("goto-sms: could not look up the GoTo account (%s)", error_name(err))
            return None, ()
        name = me.get("userName")
        email = name.lower() if isinstance(name, str) and name != "" else None
        raw = me.get("emails")
        others = raw if isinstance(raw, list) else []
        values = [email, *(e.get("value") for e in others if isinstance(e, dict))]
        found = [v.lower() for v in values if isinstance(v, str) and v != ""]
        return email, tuple(dict.fromkeys(found))


__all__ = ["AllowLogin", "GoToLogin", "LoginGate", "token_user_id"]
