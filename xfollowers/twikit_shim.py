"""Runtime patches for twikit 2.3.3 against current x.com.

X changed three things upstream (twikit is unmaintained since 2025):
1. The homepage no longer exposes the `ondemand.s` bundle twikit scrapes to
   compute X-Client-Transaction-Id -> we send a random one (accepted by X).
2. The legacy v1.1 account/settings endpoint is gone -> never call client.user();
   resolve our own user via the `twid` cookie or UserByScreenName instead.
3. User `legacy` objects dropped fields (e.g. withheld_in_countries) -> prefill
   missing keys before twikit parses them.

We also stash the raw payload on each User as `_raw`, because twikit discards it
and the relationship flags we need (`following`, `followed_by`) live only there.
"""
from __future__ import annotations

import base64
import inspect
import os
import re

_applied = False


def apply() -> None:
    global _applied
    if _applied:
        return
    _applied = True

    import bs4
    from twikit.x_client_transaction.transaction import ClientTransaction

    async def _noop_init(self, session, headers):
        self.home_page_response = bs4.BeautifulSoup("<html></html>", "html.parser")
        self.DEFAULT_ROW_INDEX = 0
        self.DEFAULT_KEY_BYTES_INDICES = []
        self.key = ""
        self.key_bytes = []
        self.animation_key = ""

    def _random_tid(self, method, path):
        return base64.b64encode(os.urandom(27)).decode()

    ClientTransaction.init = _noop_init
    ClientTransaction.generate_transaction_id = _random_tid

    from twikit import user as user_mod

    keys = set(re.findall(r"legacy\['([^']+)'\]",
                          inspect.getsource(user_mod.User.__init__)))
    orig_init = user_mod.User.__init__

    def tolerant_init(self, client, data):
        legacy = data.get("legacy") if isinstance(data, dict) else None
        if isinstance(legacy, dict):
            for k in keys:
                legacy.setdefault(k, None)
            entities = legacy.get("entities")
            if isinstance(entities, dict):
                desc = entities.setdefault("description", {})
                if isinstance(desc, dict):
                    desc.setdefault("urls", [])
        orig_init(self, client, data)
        # twikit throws `data` away; keep it so callers can read relationship flags.
        self._raw = data

    user_mod.User.__init__ = tolerant_init
