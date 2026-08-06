from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

HEADER = "# XFollowing log\n\nHuman-readable record of every account processed.\n"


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

    def run_started(self, cap: int, min_d: float, max_d: float, queue: int) -> None:
        self.info(
            f"RUN STARTED — daily cap {cap}, delay {min_d:.0f}-{max_d:.0f}s, "
            f"queue {queue}"
        )

    def paused(self, reason: str) -> None:
        self.info(f"PAUSED — {reason}")

    def unfollowed(self, user: dict) -> None:
        self._append(
            f"- {self._stamp()} UNFOLLOWED @{user['screen_name']} ({user['name']})\n"
            f"    bio: {_bio_line(user['description'])}"
        )

    def kept(self, user: dict) -> None:
        self._append(
            f"- {self._stamp()} KEPT @{user['screen_name']} ({user['name']}) — stays followed\n"
            f"    bio: {_bio_line(user['description'])}"
        )

    def unkept(self, user: dict) -> None:
        self.info(f"UNKEPT @{user['screen_name']} ({user['name']}) — back in unfollow queue")

    def failed(self, user: dict, error: str) -> None:
        self._append(
            f"- {self._stamp()} FAILED @{user['screen_name']} ({user['name']}) — {error}\n"
            f"    bio: {_bio_line(user['description'])}"
        )

    def fetched(self, count: int) -> None:
        self.info(f"FOLLOWING LIST FETCHED — {count} accounts synced")

    def cap_reached(self, cap: int, today: int) -> None:
        self.info(f"DAILY CAP REACHED — {today}/{cap} unfollows today, auto-paused")

    def error(self, message: str) -> None:
        self._append(f"- {self._stamp()} ERROR — {message}")
