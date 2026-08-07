from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

HEADER = ("# XFollowers log\n\nHuman-readable record of every follower gained, "
          "lost, and every action taken.\n")


def _bio_line(bio: str) -> str:
    bio = (bio or "").replace("\r", " ").replace("\n", " ⏎ ").strip()
    return bio or "(no bio)"


class Logbook:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        if not self.path.exists():
            self.path.write_text(HEADER, encoding="utf-8")
        self._current_day: str | None = None

    def _stamp(self) -> str:
        return datetime.now().strftime("%H:%M:%S")

    def _day(self) -> str:
        return date.today().isoformat()

    def _append(self, text: str) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            if self._current_day != self._day():
                self._current_day = self._day()
                f.write(f"\n## {self._current_day}\n\n")
            f.write(text + "\n")

    # ------------------------------------------------------------------ entries
    def info(self, message: str) -> None:
        self._append(f"- {self._stamp()} {message}")

    def error(self, message: str) -> None:
        self._append(f"- {self._stamp()} ERROR — {message}")

    # ------------------------------------------------------------------- syncs
    def sync_done(self, *, total: int, gained: int, lost: int, snapshot: str) -> None:
        self.info(
            f"SYNC — {total} followers ({gained:+d} gained, {lost:+d} lost) "
            f"→ backup `{snapshot}`"
        )

    def sync_partial(self, total: int, reason: str) -> None:
        self.info(
            f"SYNC INCOMPLETE — only reached {total} followers; NOT recording "
            f"unfollowers this round. Reason: {reason}"
        )

    def loss_guard(self, would_lose: int, active: int, ratio: float) -> None:
        self.info(
            f"LOSS GUARD TRIPPED — sync claimed {would_lose} of {active} followers "
            f"vanished (over the {ratio:.0%} limit). Treated as a bad fetch, not "
            f"unfollows. Re-sync to confirm; raise `max_loss_ratio` to override."
        )

    def gained(self, user: dict) -> None:
        self._append(
            f"- {self._stamp()} + NEW FOLLOWER @{user['screen_name']} ({user['name']})\n"
            f"    bio: {_bio_line(user.get('description', ''))}"
        )

    def regained(self, user: dict) -> None:
        self.info(f"+ REFOLLOWED @{user['screen_name']} ({user['name']}) — they're back")

    def lost(self, user: dict) -> None:
        self._append(
            f"- {self._stamp()} - UNFOLLOWED YOU @{user['screen_name']} "
            f"({user['name']})\n"
            f"    followed you since {user.get('first_seen', '?')}\n"
            f"    bio: {_bio_line(user.get('description', ''))}"
        )

    # ------------------------------------------------------------------ actions
    def queued(self, user: dict, verb: str) -> None:
        self.info(f"QUEUED {verb.upper()} @{user['screen_name']} ({user['name']})")

    def unqueued(self, user: dict) -> None:
        self.info(f"UNQUEUED @{user['screen_name']} — no action will be taken")

    def acted(self, user: dict, verb: str) -> None:
        self._append(
            f"- {self._stamp()} {verb.upper()} @{user['screen_name']} ({user['name']})\n"
            f"    bio: {_bio_line(user.get('description', ''))}"
        )

    def failed(self, user: dict, verb: str, error: str) -> None:
        self._append(
            f"- {self._stamp()} FAILED {verb} @{user['screen_name']} "
            f"({user['name']}) — {error}"
        )

    def run_started(self, cap: int, min_d: float, max_d: float, queue: int) -> None:
        self.info(f"RUN STARTED — daily cap {cap}, delay {min_d:.0f}-{max_d:.0f}s, "
                  f"queue {queue}")

    def paused(self, reason: str) -> None:
        self.info(f"PAUSED — {reason}")

    def cap_reached(self, cap: int, today: int) -> None:
        self.info(f"DAILY CAP REACHED — {today}/{cap} actions today, auto-paused")
