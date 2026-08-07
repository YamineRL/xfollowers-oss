"""One follower sync: fetch, diff against the last known list, back it up.

Everything that decides "did this person actually unfollow me?" lives here, so
the CLI and the TUI can never drift apart on that answer.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from .client import IncompleteFetch
from .logbook import Logbook
from .snapshots import SnapshotDir
from .store import Store


@dataclass
class SyncResult:
    sync_id: int
    total: int = 0
    gained: list[dict] = field(default_factory=list)
    regained: list[dict] = field(default_factory=list)
    lost: list[dict] = field(default_factory=list)
    complete: bool = True
    reconciled: bool = False
    guard_tripped: bool = False
    would_lose: int = 0
    snapshot: Path | None = None
    note: str = ""

    @property
    def summary(self) -> str:
        bits = [f"{self.total} followers"]
        if self.gained:
            bits.append(f"+{len(self.gained)} new")
        if self.regained:
            bits.append(f"+{len(self.regained)} back")
        if self.reconciled:
            bits.append(f"-{len(self.lost)} unfollowed you")
        elif self.guard_tripped:
            bits.append(f"!{self.would_lose} unconfirmed losses")
        elif not self.complete:
            bits.append("partial — losses not recorded")
        return ", ".join(bits)


async def run_sync(
    store: Store,
    logbook: Logbook,
    snapshots: SnapshotDir,
    client,
    *,
    account: str = "",
    progress: Callable[[int, int], Awaitable[None] | None] | None = None,
    on_batch: Callable[[list[dict]], None] | None = None,
    force: bool = False,
) -> SyncResult:
    """Fetch the follower list and reconcile it against what we already had.

    `force` skips the mass-loss guard. It never skips the completeness check --
    a truncated fetch can't tell you who unfollowed, no matter what you pass.
    """
    active_before = store.active_count()
    sync_id = store.begin_sync()
    result = SyncResult(sync_id=sync_id)

    def ingest(batch: list[dict]) -> None:
        store.merge_ids(batch)
        gained, regained = store.upsert_followers(batch, sync_id)
        result.gained.extend(gained)
        result.regained.extend(regained)
        if on_batch:
            on_batch(batch)

    try:
        users = await client.fetch_followers(progress=progress, on_batch=ingest)
    except IncompleteFetch as exc:
        users = exc.users
        result.complete = False
        result.note = str(exc)

    result.total = len(users)

    if result.complete:
        result.would_lose = store.would_lose(sync_id)
        ratio = store.max_loss_ratio
        over_limit = (
            active_before > 0
            and result.would_lose / active_before > ratio
        )
        if over_limit and not force:
            result.guard_tripped = True
            result.note = (
                f"{result.would_lose} of {active_before} followers missing from this "
                f"sync (over the {ratio:.0%} guard) — not recorded as unfollows"
            )
            logbook.loss_guard(result.would_lose, active_before, ratio)
        else:
            result.lost = store.reconcile(sync_id)
            result.reconciled = True
    else:
        logbook.sync_partial(result.total, result.note)

    # The backup is written either way — a partial list is still worth keeping,
    # it is just flagged so a later diff knows not to trust its absences.
    snapshot = snapshots.write(
        account=account,
        sync_id=sync_id,
        followers=store.get_followers(state="active", order="handle"),
        gained=result.gained,
        lost=result.lost,
        complete=result.complete and not result.guard_tripped,
    )
    result.snapshot = snapshot

    store.finish_sync(
        sync_id,
        total=result.total,
        gained=len(result.gained),
        lost=len(result.lost),
        complete=result.complete,
        reconciled=result.reconciled,
        snapshot=str(snapshot),
        note=result.note,
    )

    for u in result.gained:
        logbook.gained(u)
    for u in result.regained:
        logbook.regained(u)
    for u in result.lost:
        logbook.lost(u)
    logbook.sync_done(total=result.total, gained=len(result.gained),
                      lost=len(result.lost), snapshot=snapshot.name)
    return result
