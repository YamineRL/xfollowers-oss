from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Awaitable, Callable

from . import twikit_shim

twikit_shim.apply()

from twikit import Client  # noqa: E402
from twikit import errors as xerrors  # noqa: E402

ProgressCb = Callable[[int, int], Awaitable[None] | None]
BatchCb = Callable[[list[dict]], Awaitable[None] | None]


def _user_dict(u) -> dict:
    return {
        "id": str(u.id),
        "screen_name": u.screen_name or "",
        "name": u.name or "",
        "description": u.description or "",
        "followers_count": getattr(u, "followers_count", 0) or 0,
        "following_count": getattr(u, "following_count", 0) or 0,
    }


class XClient:
    def __init__(self, cookies_path: str | Path, demo: bool = False,
                 screen_name: str = ""):
        self.cookies_path = Path(cookies_path)
        self.demo = demo
        self.screen_name = screen_name.lstrip("@")
        self._client: Client | None = None

    # ------------------------------------------------------------------ session
    def _ensure(self) -> Client:
        if self.demo:
            raise RuntimeError("not available in demo mode")
        if self._client is None:
            if not self.cookies_path.exists():
                raise RuntimeError("cookies.json not found — run `xfollow setup` first")
            client = Client("en-US", timeout=30)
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
        twid = data.get("twid", "")
        m = twid.replace("u=", "").strip()
        return m if m.isdigit() else None

    async def whoami(self) -> dict:
        if self.demo:
            return {"id": "1", "screen_name": "demo_you", "name": "Demo You"}
        client = self._ensure()
        uid = self._twid_user_id()
        if uid:
            user = await client.get_user_by_id(uid)
        elif self.screen_name:
            user = await client.get_user_by_screen_name(self.screen_name)
        else:
            raise RuntimeError(
                "cannot identify your account — re-run `xfollow setup` and enter "
                "your @handle, or run `xfollow setup --browser`"
            )
        return _user_dict(user)

    # ------------------------------------------------------------------ actions
    async def unfollow(self, user_id: str) -> None:
        if self.demo:
            await asyncio.sleep(0.2)
            return
        await self._ensure().unfollow_user(user_id)

    async def fetch_following(self, progress: ProgressCb | None = None,
                              on_batch: BatchCb | None = None) -> list[dict]:
        if self.demo:
            return []
        client = self._ensure()
        me = await self.whoami()
        try:
            result = await client.get_user_following(me["id"], count=100)
        except xerrors.BadRequest:
            result = await client.get_user_following(me["id"], count=20)
        users: list[dict] = []
        while not result.empty():
            batch = [_user_dict(u) for u in result]
            users.extend(batch)
            if on_batch:
                out = on_batch(batch)
                if asyncio.iscoroutine(out):
                    await out
            if progress:
                out = progress(len(users), len(batch))
                if asyncio.iscoroutine(out):
                    await out
            await asyncio.sleep(1.5)
            result = await result.next()
        return users


def is_rate_limit_error(exc: BaseException) -> bool:
    if isinstance(exc, (xerrors.TooManyRequests, xerrors.AccountLocked)):
        return True
    msg = str(exc).lower()
    return isinstance(exc, xerrors.BadRequest) and (
        "rate limit" in msg or "unable to unfollow" in msg or "too many" in msg
    )


def is_auth_error(exc: BaseException) -> bool:
    return isinstance(exc, xerrors.Unauthorized)
