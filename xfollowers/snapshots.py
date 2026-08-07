"""Timestamped JSON backups of the follower list.

The SQLite DB is the working store; these files are the durable, portable,
diffable backup. One per completed sync, never rewritten.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

FORMAT_VERSION = 1
FIELDS = ("id", "screen_name", "name", "description",
          "followers_count", "following_count", "you_follow", "first_seen")


def _slim(user: dict) -> dict:
    out = {k: user.get(k) for k in FIELDS if k in user}
    if "you_follow" in out:
        out["you_follow"] = bool(out["you_follow"])
    return out


class SnapshotDir:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _ensure(self) -> None:
        self.path.mkdir(parents=True, exist_ok=True)

    def write(self, *, account: str, sync_id: int, followers: list[dict],
              gained: list[dict], lost: list[dict], complete: bool) -> Path:
        self._ensure()
        # The sync id is in every name and zero-padded, so two syncs in the same
        # second can neither collide nor sort out of chronological order.
        stamp = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
        target = self.path / f"followers-{stamp}-{sync_id:06d}.json"
        payload = {
            "format_version": FORMAT_VERSION,
            "account": account,
            "synced_at": datetime.now().isoformat(timespec="seconds"),
            "sync_id": sync_id,
            "complete": complete,
            "total": len(followers),
            "gained": [_slim(u) for u in gained],
            "lost": [_slim(u) for u in lost],
            "followers": [_slim(u) for u in followers],
        }
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                          encoding="utf-8")
        return target

    def list(self) -> list[Path]:
        if not self.path.exists():
            return []
        return sorted(self.path.glob("followers-*.json"))

    def latest(self) -> Path | None:
        files = self.list()
        return files[-1] if files else None

    @staticmethod
    def load(path: str | Path) -> dict:
        return json.loads(Path(path).read_text(encoding="utf-8"))


def diff(old: dict, new: dict) -> dict[str, list[dict]]:
    """Compare two snapshot payloads by user id."""
    old_by_id = {u["id"]: u for u in old.get("followers", [])}
    new_by_id = {u["id"]: u for u in new.get("followers", [])}
    return {
        "gained": [u for i, u in new_by_id.items() if i not in old_by_id],
        "lost": [u for i, u in old_by_id.items() if i not in new_by_id],
    }
