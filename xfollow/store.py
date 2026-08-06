from __future__ import annotations

import random
import sqlite3
from datetime import date, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    screen_name TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    followers_count INTEGER NOT NULL DEFAULT 0,
    following_count INTEGER NOT NULL DEFAULT 0,
    fetched_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    status_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_users_status ON users(status);
CREATE INDEX IF NOT EXISTS idx_users_screen_name ON users(screen_name);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily (
    date TEXT PRIMARY KEY,
    unfollowed INTEGER NOT NULL DEFAULT 0
);
"""

VALID_STATUS = ("pending", "keep", "unfollowed", "error")
DEFAULT_SETTINGS = {
    "daily_cap": "100",
    "min_delay": "15",
    "max_delay": "45",
    "screen_name": "",
}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.execute("UPDATE users SET status = 'keep' WHERE status = 'skipped'")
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

    # --------------------------------------------------------------------- users
    def ids_by_screen_name(self) -> dict[str, str]:
        rows = self.conn.execute("SELECT screen_name, id FROM users").fetchall()
        return {r["screen_name"].lower(): r["id"] for r in rows}

    def merge_ids(self, users: list[dict]) -> None:
        """Reuse existing row ids for known handles (keeps statuses across engines)."""
        existing = self.ids_by_screen_name()
        for u in users:
            known = existing.get(u["screen_name"].lower())
            if known:
                u["id"] = known

    def upsert_users(self, users: list[dict]) -> int:
        now = _now()
        self.conn.executemany(
            """
            INSERT INTO users (id, screen_name, name, description,
                               followers_count, following_count, fetched_at)
            VALUES (:id, :screen_name, :name, :description,
                    :followers_count, :following_count, :fetched_at)
            ON CONFLICT(id) DO UPDATE SET
                screen_name = excluded.screen_name,
                name = excluded.name,
                description = excluded.description,
                followers_count = excluded.followers_count,
                following_count = excluded.following_count,
                fetched_at = excluded.fetched_at
            """,
            [
                {
                    "id": u["id"],
                    "screen_name": u["screen_name"],
                    "name": u.get("name", ""),
                    "description": u.get("description", "") or "",
                    "followers_count": u.get("followers_count", 0) or 0,
                    "following_count": u.get("following_count", 0) or 0,
                    "fetched_at": now,
                }
                for u in users
            ],
        )
        self.conn.commit()
        return len(users)

    def get_users(self, status: str | None = None, search: str = "") -> list[dict]:
        sql = "SELECT * FROM users"
        where: list[str] = []
        args: list = []
        if status:
            where.append("status = ?")
            args.append(status)
        if search:
            where.append("(screen_name LIKE ? OR name LIKE ? OR description LIKE ?)")
            like = f"%{search}%"
            args.extend([like, like, like])
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY rowid"
        return [dict(r) for r in self.conn.execute(sql, args)]

    def get_user(self, user_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None

    def next_pending(self) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM users WHERE status = 'pending' ORDER BY rowid LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def set_status(self, user_id: str, status: str) -> None:
        assert status in VALID_STATUS
        self.conn.execute(
            "UPDATE users SET status = ?, status_at = ? WHERE id = ?",
            (status, _now(), user_id),
        )
        self.conn.commit()

    def purge_gone(self, present_ids: set[str]) -> int:
        """Mark pending users no longer in the following list as unfollowed/gone."""
        rows = self.conn.execute(
            "SELECT id FROM users WHERE status = 'pending'"
        ).fetchall()
        gone = [r["id"] for r in rows if r["id"] not in present_ids]
        for uid in gone:
            self.set_status(uid, "unfollowed")
        return len(gone)

    # --------------------------------------------------------------------- stats
    def stats(self) -> dict[str, int]:
        out = {s: 0 for s in VALID_STATUS}
        for row in self.conn.execute("SELECT status, COUNT(*) n FROM users GROUP BY status"):
            out[row["status"]] = row["n"]
        out["total"] = sum(out.values())
        return out

    def today_unfollowed(self) -> int:
        row = self.conn.execute(
            "SELECT unfollowed FROM daily WHERE date = ?", (date.today().isoformat(),)
        ).fetchone()
        return row["unfollowed"] if row else 0

    def record_unfollow(self) -> int:
        today = date.today().isoformat()
        self.conn.execute(
            "INSERT INTO daily (date, unfollowed) VALUES (?, 1) "
            "ON CONFLICT(date) DO UPDATE SET unfollowed = unfollowed + 1",
            (today,),
        )
        self.conn.commit()
        return self.today_unfollowed()

    # ---------------------------------------------------------------------- demo
    def seed_demo(self, n: int = 250) -> None:
        first = self.conn.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        if first:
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
        rows = []
        for i in range(n):
            base = names[i % len(names)]
            handle = f"demo_user_{i + 1}"
            rows.append(
                {
                    "id": str(10_000_000 + i),
                    "screen_name": handle,
                    "name": f"{base} #{i + 1}",
                    "description": bios[i % len(bios)] + f" (demo bio {i + 1})",
                    "followers_count": (i * 137) % 50_000,
                    "following_count": (i * 53) % 3_000,
                }
            )
        self.upsert_users(rows)
