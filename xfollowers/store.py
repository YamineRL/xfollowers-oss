from __future__ import annotations

import random
import sqlite3
from datetime import date, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS followers (
    id TEXT PRIMARY KEY,
    screen_name TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    followers_count INTEGER NOT NULL DEFAULT 0,
    following_count INTEGER NOT NULL DEFAULT 0,
    you_follow INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'active',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    last_sync_id INTEGER NOT NULL DEFAULT 0,
    lost_at TEXT,
    times_lost INTEGER NOT NULL DEFAULT 0,
    action TEXT NOT NULL DEFAULT 'none',
    action_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_followers_state ON followers(state);
CREATE INDEX IF NOT EXISTS idx_followers_action ON followers(action);
CREATE INDEX IF NOT EXISTS idx_followers_screen_name ON followers(screen_name);

CREATE TABLE IF NOT EXISTS syncs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    total INTEGER NOT NULL DEFAULT 0,
    gained INTEGER NOT NULL DEFAULT 0,
    lost INTEGER NOT NULL DEFAULT 0,
    complete INTEGER NOT NULL DEFAULT 0,
    reconciled INTEGER NOT NULL DEFAULT 0,
    snapshot TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sync_id INTEGER NOT NULL,
    user_id TEXT NOT NULL,
    screen_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind);
CREATE INDEX IF NOT EXISTS idx_events_sync ON events(sync_id);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily (
    date TEXT PRIMARY KEY,
    actions INTEGER NOT NULL DEFAULT 0
);
"""

# Terminal action states are what we already did; `queue_*` are what the run loop
# will do next. `none` means "just tracking them".
QUEUED_ACTIONS = ("queue_unfollow", "queue_block", "queue_remove")
DONE_ACTIONS = ("unfollowed", "blocked", "removed")
VALID_ACTIONS = ("none", *QUEUED_ACTIONS, *DONE_ACTIONS, "error")
ACTION_VERB = {
    "queue_unfollow": "unfollow",
    "queue_block": "block",
    "queue_remove": "remove",
}
STATES = ("active", "lost")

DEFAULT_SETTINGS = {
    "daily_cap": "100",
    "min_delay": "15",
    "max_delay": "45",
    "screen_name": "",
    "user_agent": "",
    # Refuse to record a mass "unfollowed you" event when a sync returns far
    # fewer followers than we already know about -- that is almost always a
    # truncated fetch or X's quality filter, not thousands of real unfollows.
    "max_loss_ratio": "0.25",
}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------ settings
    def settings(self) -> dict[str, str]:
        out = dict(DEFAULT_SETTINGS)
        for row in self.conn.execute("SELECT key, value FROM settings"):
            out[row["key"]] = row["value"]
        return out

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else DEFAULT_SETTINGS.get(key, default)

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    def delays(self) -> tuple[float, float]:
        s = self.settings()
        try:
            lo = float(s["min_delay"])
            hi = float(s["max_delay"])
        except ValueError:
            lo, hi = 15.0, 45.0
        if lo > hi:
            lo, hi = hi, lo
        return max(lo, 1.0), max(hi, 1.0)

    def random_delay(self) -> float:
        lo, hi = self.delays()
        return random.uniform(lo, hi)

    @property
    def daily_cap(self) -> int:
        try:
            return max(1, int(self.get_setting("daily_cap", "100")))
        except ValueError:
            return 100

    @property
    def max_loss_ratio(self) -> float:
        try:
            return min(1.0, max(0.0, float(self.get_setting("max_loss_ratio", "0.25"))))
        except ValueError:
            return 0.25

    # --------------------------------------------------------------------- sync
    def begin_sync(self) -> int:
        cur = self.conn.execute(
            "INSERT INTO syncs (started_at) VALUES (?)", (_now(),)
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_sync(self, sync_id: int, *, total: int, gained: int, lost: int,
                    complete: bool, reconciled: bool, snapshot: str = "",
                    note: str = "") -> None:
        self.conn.execute(
            "UPDATE syncs SET finished_at = ?, total = ?, gained = ?, lost = ?, "
            "complete = ?, reconciled = ?, snapshot = ?, note = ? WHERE id = ?",
            (_now(), total, gained, lost, int(complete), int(reconciled),
             snapshot, note, sync_id),
        )
        self.conn.commit()

    def last_sync(self) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM syncs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def recent_syncs(self, limit: int = 20) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM syncs WHERE finished_at IS NOT NULL "
            "ORDER BY id DESC LIMIT ?", (limit,)
        )]

    def _add_event(self, sync_id: int, user: dict, kind: str) -> None:
        self.conn.execute(
            "INSERT INTO events (sync_id, user_id, screen_name, kind, at) "
            "VALUES (?, ?, ?, ?, ?)",
            (sync_id, user["id"], user["screen_name"], kind, _now()),
        )

    def events(self, kind: str | None = None, limit: int = 500) -> list[dict]:
        sql = "SELECT * FROM events"
        args: list = []
        if kind:
            sql += " WHERE kind = ?"
            args.append(kind)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self.conn.execute(sql, args)]

    # ---------------------------------------------------------------- followers
    def ids_by_screen_name(self) -> dict[str, str]:
        rows = self.conn.execute("SELECT screen_name, id FROM followers").fetchall()
        return {r["screen_name"].lower(): r["id"] for r in rows}

    def merge_ids(self, users: list[dict]) -> None:
        """Reuse existing row ids for known handles (pilot mode keys rows by handle)."""
        existing = self.ids_by_screen_name()
        for u in users:
            known = existing.get(u["screen_name"].lower())
            if known:
                u["id"] = known

    def upsert_followers(self, users: list[dict],
                         sync_id: int) -> tuple[list[dict], list[dict]]:
        """Insert/refresh a batch. Returns (gained, regained) as stored rows."""
        now = _now()
        gained: list[dict] = []
        regained: list[dict] = []
        for u in users:
            prev = self.conn.execute(
                "SELECT state FROM followers WHERE id = ?", (u["id"],)
            ).fetchone()
            self.conn.execute(
                """
                INSERT INTO followers (id, screen_name, name, description,
                                       followers_count, following_count, you_follow,
                                       state, first_seen, last_seen, last_sync_id)
                VALUES (:id, :screen_name, :name, :description,
                        :followers_count, :following_count, :you_follow,
                        'active', :now, :now, :sync_id)
                ON CONFLICT(id) DO UPDATE SET
                    screen_name = excluded.screen_name,
                    name = excluded.name,
                    description = excluded.description,
                    followers_count = excluded.followers_count,
                    following_count = excluded.following_count,
                    you_follow = excluded.you_follow,
                    state = 'active',
                    last_seen = excluded.last_seen,
                    last_sync_id = excluded.last_sync_id
                """,
                {
                    "id": u["id"],
                    "screen_name": u["screen_name"],
                    "name": u.get("name", ""),
                    "description": u.get("description", "") or "",
                    "followers_count": u.get("followers_count", 0) or 0,
                    "following_count": u.get("following_count", 0) or 0,
                    "you_follow": int(bool(u.get("you_follow", False))),
                    "now": now,
                    "sync_id": sync_id,
                },
            )
            if prev is None:
                self._add_event(sync_id, u, "gained")
                gained.append(u["id"])
            elif prev["state"] == "lost":
                self._add_event(sync_id, u, "regained")
                regained.append(u["id"])
        self.conn.commit()
        return ([self.get_follower(i) for i in gained],
                [self.get_follower(i) for i in regained])

    def active_count(self) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) n FROM followers WHERE state = 'active'"
        ).fetchone()["n"]

    def reconcile(self, sync_id: int) -> list[dict]:
        """Flip anyone we did not see in this sync to `lost`. Returns those rows.

        Callers MUST only run this after a fetch that completed -- a truncated
        fetch would otherwise report everyone it never reached as an unfollower.
        """
        rows = [dict(r) for r in self.conn.execute(
            "SELECT * FROM followers WHERE state = 'active' AND last_sync_id != ?",
            (sync_id,),
        )]
        now = _now()
        for r in rows:
            self.conn.execute(
                "UPDATE followers SET state = 'lost', lost_at = ?, "
                "times_lost = times_lost + 1 WHERE id = ?",
                (now, r["id"]),
            )
            self._add_event(sync_id, r, "lost")
        self.conn.commit()
        return rows

    def would_lose(self, sync_id: int) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) n FROM followers WHERE state = 'active' AND last_sync_id != ?",
            (sync_id,),
        ).fetchone()["n"]

    def get_followers(self, state: str | None = None, search: str = "",
                      action: str | None = None, mutual: bool | None = None,
                      order: str = "recent") -> list[dict]:
        sql = "SELECT * FROM followers"
        where: list[str] = []
        args: list = []
        if state:
            where.append("state = ?")
            args.append(state)
        if action == "queued":
            where.append(f"action IN ({','.join('?' * len(QUEUED_ACTIONS))})")
            args.extend(QUEUED_ACTIONS)
        elif action == "done":
            where.append(f"action IN ({','.join('?' * len(DONE_ACTIONS))})")
            args.extend(DONE_ACTIONS)
        elif action:
            where.append("action = ?")
            args.append(action)
        if mutual is not None:
            where.append("you_follow = ?")
            args.append(int(mutual))
        if search:
            where.append("(screen_name LIKE ? OR name LIKE ? OR description LIKE ?)")
            like = f"%{search}%"
            args.extend([like, like, like])
        if where:
            sql += " WHERE " + " AND ".join(where)
        orders = {
            "recent": " ORDER BY COALESCE(lost_at, first_seen) DESC, rowid DESC",
            "oldest": " ORDER BY first_seen ASC, rowid ASC",
            "followers": " ORDER BY followers_count DESC",
            "handle": " ORDER BY LOWER(screen_name) ASC",
        }
        sql += orders.get(order, orders["recent"])
        return [dict(r) for r in self.conn.execute(sql, args)]

    def get_follower(self, user_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM followers WHERE id = ?", (user_id,)
        ).fetchone()
        return dict(row) if row else None

    def gained_in(self, sync_id: int) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT f.* FROM followers f JOIN events e ON e.user_id = f.id "
            "WHERE e.sync_id = ? AND e.kind IN ('gained', 'regained') "
            "ORDER BY f.rowid DESC",
            (sync_id,),
        )]

    def lost_in(self, sync_id: int) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT f.* FROM followers f JOIN events e ON e.user_id = f.id "
            "WHERE e.sync_id = ? AND e.kind = 'lost' ORDER BY f.rowid DESC",
            (sync_id,),
        )]

    def set_action(self, user_id: str, action: str) -> None:
        assert action in VALID_ACTIONS
        self.conn.execute(
            "UPDATE followers SET action = ?, action_at = ? WHERE id = ?",
            (action, _now(), user_id),
        )
        self.conn.commit()

    def next_queued(self) -> dict | None:
        row = self.conn.execute(
            f"SELECT * FROM followers WHERE action IN "
            f"({','.join('?' * len(QUEUED_ACTIONS))}) ORDER BY action_at LIMIT 1",
            QUEUED_ACTIONS,
        ).fetchone()
        return dict(row) if row else None

    def queued_count(self) -> int:
        return self.conn.execute(
            f"SELECT COUNT(*) n FROM followers WHERE action IN "
            f"({','.join('?' * len(QUEUED_ACTIONS))})",
            QUEUED_ACTIONS,
        ).fetchone()["n"]

    # --------------------------------------------------------------------- stats
    def stats(self) -> dict[str, int]:
        out = {
            "active": self.active_count(),
            "lost": self.conn.execute(
                "SELECT COUNT(*) n FROM followers WHERE state = 'lost'"
            ).fetchone()["n"],
            "mutual": self.conn.execute(
                "SELECT COUNT(*) n FROM followers WHERE state = 'active' AND you_follow = 1"
            ).fetchone()["n"],
            "queued": self.queued_count(),
        }
        out["total"] = out["active"] + out["lost"]
        return out

    def today_actions(self) -> int:
        row = self.conn.execute(
            "SELECT actions FROM daily WHERE date = ?", (date.today().isoformat(),)
        ).fetchone()
        return row["actions"] if row else 0

    def record_action(self) -> int:
        self.conn.execute(
            "INSERT INTO daily (date, actions) VALUES (?, 1) "
            "ON CONFLICT(date) DO UPDATE SET actions = actions + 1",
            (date.today().isoformat(),),
        )
        self.conn.commit()
        return self.today_actions()

    # ---------------------------------------------------------------------- demo
    def seed_demo(self, n: int = 250) -> None:
        if self.conn.execute("SELECT COUNT(*) n FROM followers").fetchone()["n"]:
            return
        names = [
            "Crypto Chad", "AI Builder", "News Bot", "Indie Hacker", "Dev Rel",
            "Growth Guru", "Meme Lord", "Finance Bro", "Design Daily", "Tech News",
            "Sports Updates", "Weather Feed", "Quote Machine", "Thread Guy", "NFT Fan",
        ]
        bios = [
            "Building things on the internet. DMs open.",
            "Sharing daily insights about AI and startups.",
            "Breaking news, 24/7. Not a real account.",
            "Indie hacker shipping side projects. Follow my journey.",
            "Helping developers succeed. Views are my own.",
            "Growth tips for SaaS founders. 10x or nothing.",
            "Just here for the memes. Occasionally profound.",
            "Markets, macro, and money. Not financial advice.",
            "Daily design inspiration. Curated by humans.",
            "Covering tech so you don't have to.",
        ]
        rows = [
            {
                "id": str(10_000_000 + i),
                "screen_name": f"demo_user_{i + 1}",
                "name": f"{names[i % len(names)]} #{i + 1}",
                "description": bios[i % len(bios)] + f" (demo bio {i + 1})",
                "followers_count": (i * 137) % 50_000,
                "following_count": (i * 53) % 3_000,
                "you_follow": i % 3 == 0,
            }
            for i in range(n)
        ]
        sync_id = self.begin_sync()
        self.upsert_followers(rows, sync_id)
        self.finish_sync(sync_id, total=len(rows), gained=len(rows), lost=0,
                         complete=True, reconciled=True, note="demo seed")
        # Give the demo a plausible history: a handful already walked away.
        sync2 = self.begin_sync()
        self.upsert_followers(rows[: max(1, n - 7)], sync2)
        gone = self.reconcile(sync2)
        self.finish_sync(sync2, total=n - 7, gained=0, lost=len(gone),
                         complete=True, reconciled=True, note="demo seed")
