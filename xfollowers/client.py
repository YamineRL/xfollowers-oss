from __future__ import annotations

import asyncio
import json
import warnings
from pathlib import Path
from urllib.parse import unquote
from typing import Awaitable, Callable

from . import twikit_shim

twikit_shim.apply()

from twikit import Client  # noqa: E402
from twikit import errors as xerrors  # noqa: E402

ProgressCb = Callable[[int, int], Awaitable[None] | None]
BatchCb = Callable[[list[dict]], Awaitable[None] | None]


class IncompleteFetch(RuntimeError):
    """Raised when the follower list could not be walked to the end.

    Carries whatever was retrieved so the caller can still store profile data,
    while knowing it must NOT treat missing accounts as unfollowers.
    """

    def __init__(self, message: str, users: list[dict]):
        super().__init__(message)
        self.users = users


def _is_terminal_cursor(cursor: str | None) -> bool:
    """X signals the end of a friendship list with an empty or `0|...` cursor."""
    if not cursor:
        return True
    return cursor == "0" or cursor.startswith("0|")


def _relationship(u) -> bool:
    """Whether *you* follow this account back.

    twikit drops the raw payload, so `twikit_shim` stashes it as `_raw`; the
    flag lives in `legacy.following`. Missing means "unknown" -> False.
    """
    raw = getattr(u, "_raw", None)
    if not isinstance(raw, dict):
        return False
    legacy = raw.get("legacy")
    if not isinstance(legacy, dict):
        return False
    return bool(legacy.get("following"))


def _user_dict(u) -> dict:
    return {
        "id": str(u.id),
        "screen_name": u.screen_name or "",
        "name": u.name or "",
        "description": u.description or "",
        "followers_count": getattr(u, "followers_count", 0) or 0,
        "following_count": getattr(u, "following_count", 0) or 0,
        "you_follow": _relationship(u),
    }


class XClient:
    def __init__(self, cookies_path: str | Path, demo: bool = False,
                 screen_name: str = "", user_agent: str = ""):
        self.cookies_path = Path(cookies_path)
        self.demo = demo
        self.screen_name = screen_name.lstrip("@")
        self.user_agent = user_agent
        self._client: Client | None = None

    # ------------------------------------------------------------------ session
    def _ensure(self) -> Client:
        if self.demo:
            raise RuntimeError("not available in demo mode")
        if self._client is None:
            if not self.cookies_path.exists():
                raise RuntimeError("cookies.json not found — run `xfollowers setup` first")
            # Match the browser the cookies came from; a mismatched UA is one
            # of the things that gets the session bounced by Cloudflare.
            kwargs = {"user_agent": self.user_agent} if self.user_agent else {}
            client = Client("en-US", timeout=30, **kwargs)
            client.load_cookies(str(self.cookies_path))
            self._client = client
        return self._client

    @staticmethod
    def save_cookies(path: str | Path, auth_token: str, ct0: str,
                     twid: str = "") -> None:
        data = {"auth_token": auth_token, "ct0": ct0}
        if twid:
            data["twid"] = twid
        Path(path).write_text(json.dumps(data), encoding="utf-8")
        Path(path).chmod(0o600)

    def _twid_user_id(self) -> str | None:
        try:
            data = json.loads(self.cookies_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        # X stores this URL-encoded, and browsers may keep the quotes:
        # `"u%3D1234567890"` -> `u=1234567890` -> `1234567890`.
        raw = unquote(data.get("twid", "")).strip().strip('"').strip()
        if raw.lower().startswith("u="):
            raw = raw[2:].strip()
        return raw if raw.isdigit() else None

    async def whoami(self) -> dict:
        if self.demo:
            return {"id": "1", "screen_name": "demo_you", "name": "Demo You",
                    "followers_count": 0, "following_count": 0}
        client = self._ensure()
        uid = self._twid_user_id()
        if uid:
            user = await client.get_user_by_id(uid)
        elif self.screen_name:
            user = await client.get_user_by_screen_name(self.screen_name)
        else:
            raise RuntimeError(
                "cannot identify your account — re-run `xfollowers setup` and enter "
                "your @handle, or run `xfollowers setup --browser`"
            )
        return _user_dict(user)

    # ------------------------------------------------------------------ actions
    async def unfollow(self, user_id: str) -> None:
        if self.demo:
            await asyncio.sleep(0.2)
            return
        await self._ensure().unfollow_user(user_id)

    async def block(self, user_id: str) -> None:
        if self.demo:
            await asyncio.sleep(0.2)
            return
        await self._ensure().block_user(user_id)

    async def remove_follower(self, user_id: str) -> None:
        """Soft-block: block then immediately unblock.

        X drops their follow when you block, and unblocking does not restore it,
        so they stop following you without ever being told or staying blocked.
        """
        if self.demo:
            await asyncio.sleep(0.2)
            return
        client = self._ensure()
        await client.block_user(user_id)
        await asyncio.sleep(2.0)
        await client.unblock_user(user_id)

    # ------------------------------------------------------------------- fetch
    async def fetch_followers(self, progress: ProgressCb | None = None,
                              on_batch: BatchCb | None = None) -> list[dict]:
        """Walk your full follower list.

        Raises IncompleteFetch (carrying the partial result) if X cuts us off,
        so the caller never mistakes an unreached page for a lost follower.
        """
        if self.demo:
            return []
        client = self._ensure()
        me = await self.whoami()
        try:
            result = await client.get_user_followers(me["id"], count=100)
        except xerrors.BadRequest:
            result = await client.get_user_followers(me["id"], count=20)

        users: list[dict] = []
        seen: set[str] = set()
        filtered = False
        while True:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                batch = [d for d in (_user_dict(u) for u in result)
                         if d["id"] not in seen]
            # twikit warns when X's "Quality Filter" hides part of the list.
            # Those accounts are invisible to us, not gone -- never call it a loss.
            if any("Quality Filter" in str(w.message) for w in caught):
                filtered = True

            for d in batch:
                seen.add(d["id"])
            if batch:
                users.extend(batch)
                if on_batch:
                    out = on_batch(batch)
                    if asyncio.iscoroutine(out):
                        await out
                if progress:
                    out = progress(len(users), len(batch))
                    if asyncio.iscoroutine(out):
                        await out

            cursor = result.next_cursor
            if _is_terminal_cursor(cursor):
                break
            await asyncio.sleep(1.5)
            try:
                nxt = await result.next()
            except Exception as exc:
                raise IncompleteFetch(
                    f"follower list stopped early after {len(users)} accounts: {exc}",
                    users,
                ) from exc
            if len(nxt) == 0 and nxt.next_cursor == cursor:
                break  # X is handing back the same page: we are done
            result = nxt

        if filtered:
            raise IncompleteFetch(
                "X's Quality Filter hid part of your follower list — turn it off in "
                "Settings → Notifications → Filters and re-sync",
                users,
            )
        return users

def is_rate_limit_error(exc: BaseException) -> bool:
    if isinstance(exc, (xerrors.TooManyRequests, xerrors.AccountLocked)):
        return True
    msg = str(exc).lower()
    return isinstance(exc, xerrors.BadRequest) and (
        "rate limit" in msg or "unable to" in msg or "too many" in msg
    )


def is_auth_error(exc: BaseException) -> bool:
    return isinstance(exc, xerrors.Unauthorized)
