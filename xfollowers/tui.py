from __future__ import annotations

import asyncio
from pathlib import Path

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Header, Input, Label, RichLog, Static

from . import client as xclient
from .logbook import Logbook
from .pilot import CDP_URL, CdpError, PilotEngine
from .snapshots import SnapshotDir
from .store import ACTION_VERB, Store
from .sync import run_sync

# (key, label, kwargs for Store.get_followers)
VIEWS: list[tuple[str, str, dict]] = [
    ("followers", "FOLLOWERS", {"state": "active"}),
    ("new", "NEW", {"state": "active", "order": "recent"}),
    ("unfollowers", "UNFOLLOWED YOU", {"state": "lost"}),
    ("mutuals", "MUTUALS", {"state": "active", "mutual": True}),
    ("fans", "NOT FOLLOWED BACK", {"state": "active", "mutual": False}),
    ("queued", "QUEUED", {"action": "queued"}),
    ("done", "ACTED ON", {"action": "done"}),
]

ACTION_MARK = {
    "none": "",
    "queue_unfollow": "→ unfollow",
    "queue_block": "→ block",
    "queue_remove": "→ remove",
    "unfollowed": "✓ unfollowed",
    "blocked": "✓ blocked",
    "removed": "✓ removed",
    "error": "! error",
}


def fmt_num(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def excerpt(text: str, width: int = 60) -> str:
    text = (text or "").replace("\n", " ").strip()
    return text if len(text) <= width else text[: width - 1] + "…"


class PromptModal(ModalScreen[str | None]):
    DEFAULT_CSS = """
    PromptModal { align: center middle; }
    PromptModal > Vertical {
        width: 60; height: auto; max-height: 12;
        border: thick $accent; background: $surface; padding: 1 2;
    }
    PromptModal Label { margin-bottom: 1; }
    PromptModal .hint { color: $text-muted; height: 1; margin-top: 1; }
    """

    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel", show=False)]

    def __init__(self, title: str, initial: str = "", placeholder: str = ""):
        super().__init__()
        self._title = title
        self._initial = initial
        self._placeholder = placeholder

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._title)
            yield Input(value=self._initial, placeholder=self._placeholder,
                        id="prompt-input")
            yield Label("enter: confirm   esc: cancel", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#prompt-input", Input).focus()

    @on(Input.Submitted, "#prompt-input")
    def submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)


class ConfirmModal(ModalScreen[bool]):
    DEFAULT_CSS = """
    ConfirmModal { align: center middle; }
    ConfirmModal > Vertical {
        width: 68; height: auto; max-height: 16;
        border: thick $warning; background: $surface; padding: 1 2;
    }
    ConfirmModal .hint { color: $text-muted; margin-top: 1; }
    """

    BINDINGS = [
        Binding("escape", "dismiss(False)", "Cancel", show=False),
        Binding("n", "dismiss(False)", "No", show=False),
        Binding("y", "dismiss(True)", "Yes", show=False),
    ]

    def __init__(self, message: str):
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._message)
            yield Label("y: yes   n / esc: no", classes="hint")


class XFollowersApp(App):
    TITLE = "XFollowers"
    SUB_TITLE = "back up your followers, see who left"

    CSS = """
    #stats-bar { height: 1; background: $boost; color: $text; padding: 0 1; }
    #toolbar { height: 3; padding: 0 1; }
    #toolbar Input { width: 1fr; }
    #main { height: 1fr; }
    #table-wrap { width: 3fr; }
    #side { width: 2fr; min-width: 36; }
    #detail { height: 1fr; border: round $primary; padding: 1 2; }
    #detail .muted { color: $text-muted; }
    #activity-box { height: 9; border: round $secondary; }
    #activity { height: 1fr; padding: 0 1; }
    """

    BINDINGS = [
        Binding("r", "sync", "Sync followers"),
        Binding("v", "cycle_view", "View"),
        Binding("s", "toggle_run", "Start/Pause queue"),
        Binding("u", "queue_unfollow", "Queue unfollow"),
        Binding("b", "queue_block", "Queue block"),
        Binding("m", "queue_remove", "Queue remove"),
        Binding("n", "clear_action", "Un-queue"),
        Binding("o", "cycle_order", "Sort"),
        Binding("c", "set_cap", "Daily cap"),
        Binding("d", "set_delays", "Delays"),
        Binding("slash", "focus_search", "Search"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, data_dir: str | Path, demo: bool = False, pilot: bool = False,
                 cdp_url: str = CDP_URL):
        super().__init__()
        self.data_dir = Path(data_dir)
        db = "demo.db" if demo else "xfollowers.db"
        log = "demo_log.md" if demo else "followers_log.md"
        snaps = "demo_snapshots" if demo else "snapshots"
        self.store = Store(self.data_dir / db)
        self.logbook = Logbook(self.data_dir / log)
        self.snapshots = SnapshotDir(self.data_dir / snaps)
        self.demo = demo
        self.pilot = pilot
        handle = self.store.get_setting("screen_name")
        # Actions always go through the API client; pilot only ever reads.
        self.api = xclient.XClient(self.data_dir / "cookies.json", demo=demo,
                                   screen_name=handle,
                                   user_agent=self.store.get_setting("user_agent"))
        self.fetcher: object = (
            PilotEngine(cdp_url, screen_name=handle) if pilot else self.api
        )
        self.running = False
        self._view_index = 0
        self._order = "recent"
        self._search = ""
        self._rows: list[dict] = []
        self._consecutive_errors = 0
        self.me: dict | None = None

    # ------------------------------------------------------------------ compose
    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("", id="stats-bar")
        with Horizontal(id="toolbar"):
            yield Input(placeholder="search handle, name or bio…  ( / )", id="search")
        with Horizontal(id="main"):
            with Vertical(id="table-wrap"):
                yield DataTable(id="table")
            with Vertical(id="side"):
                yield Static("select an account to see details", id="detail")
        with Vertical(id="activity-box"):
            yield RichLog(id="activity", markup=True, wrap=True)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#table", DataTable)
        table.cursor_type = "row"
        table.add_columns("#", "@handle", "name", "followers", "since / lost",
                          "bio", "flags")
        table.focus()
        self._rebuild_table()
        stats = self.store.stats()
        self._activity(f"loaded [b]{stats['active']}[/] followers "
                       f"({stats['lost']} have unfollowed you)")
        last = self.store.last_sync()
        if last:
            self._activity(f"last sync: {last['finished_at']} — {last['total']} followers")
        if self.demo:
            self.notify("DEMO MODE — nothing touches your real account",
                        severity="warning")
            return
        if self.pilot:
            self._activity("[bold cyan]pilot mode[/] — reading from your Chrome window")
        self.run_worker(self._verify_session(), group="init")
        if stats["total"] == 0:
            self.run_worker(self._sync(), group="sync", exclusive=True)

    async def _verify_session(self) -> None:
        try:
            self.me = await self.fetcher.whoami()
            if self.me.get("screen_name"):
                self.store.set_setting("screen_name", self.me["screen_name"])
            self._refresh_stats()
        except Exception as exc:
            self.notify(f"Session invalid: {exc} — run `xfollowers setup`",
                        severity="error", timeout=15)
            self.logbook.error(f"session verification failed: {exc}")

    # -------------------------------------------------------------------- table
    @property
    def table(self) -> DataTable:
        return self.query_one("#table", DataTable)

    def _view(self) -> tuple[str, str, dict]:
        return VIEWS[self._view_index]

    def _selected_user(self) -> dict | None:
        row = self.table.cursor_row
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def _query_rows(self) -> list[dict]:
        _, _, kwargs = self._view()
        kwargs = dict(kwargs)
        kwargs.setdefault("order", self._order)
        if self._view()[0] == "new":
            kwargs["order"] = "recent"
        return self.store.get_followers(search=self._search, **kwargs)

    def _rebuild_table(self, keep: str | None = None) -> None:
        table = self.table
        prev_id = keep or (self._selected_user() or {}).get("id")
        table.clear()
        self._rows = self._query_rows()
        for i, u in enumerate(self._rows):
            when = u["lost_at"] or u["first_seen"]
            flags = []
            if u["state"] == "lost":
                flags.append("[red]gone[/]")
            if u["you_follow"]:
                flags.append("[cyan]mutual[/]")
            if ACTION_MARK.get(u["action"]):
                flags.append(ACTION_MARK[u["action"]])
            table.add_row(
                str(i + 1),
                f"@{u['screen_name']}",
                u["name"],
                fmt_num(u["followers_count"]),
                (when or "")[:10],
                excerpt(u["description"], 44),
                " ".join(flags),
                key=u["id"],
            )
        for i, u in enumerate(self._rows):
            if u["id"] == prev_id:
                table.move_cursor(row=i)
                break
        self._refresh_stats()

    def _refresh_stats(self) -> None:
        s = self.store.stats()
        who = f"@{self.me['screen_name']}" if self.me else (
            "demo" if self.demo else "no session")
        state = "[green]RUNNING[/]" if self.running else "idle"
        extra = ""
        if s["queued"]:
            extra = (f" │ queued [b]{s['queued']}[/] │ today "
                     f"{self.store.today_actions()}/{self.store.daily_cap}")
        bar = (
            f" {who} │ followers [b]{s['active']}[/] │ mutual {s['mutual']} │ "
            f"[red]left {s['lost']}[/]{extra} │ view {self._view()[1]} │ "
            f"sort {self._order} │ {state}"
        )
        self.query_one("#stats-bar", Static).update(bar)

    def _detail(self, u: dict) -> str:
        rel = "[cyan]you follow them back[/]" if u["you_follow"] else \
            "[dim]you don't follow them[/]"
        if u["state"] == "lost":
            head = (f"[red]UNFOLLOWED YOU[/] on {u['lost_at']}\n"
                    f"[dim]had followed you since {u['first_seen']}[/]")
        else:
            head = f"[green]following you[/] since {u['first_seen']}"
        # times_lost counts departures, and a currently-lost row includes the
        # one we are already showing above.
        if u["state"] == "active" and u["times_lost"]:
            head += f"\n[dim]left and came back {u['times_lost']}×[/]"
        elif u["state"] == "lost" and u["times_lost"] > 1:
            head += f"\n[dim]that's the {u['times_lost']}th time they've left[/]"
        act = ACTION_MARK.get(u["action"], "")
        return (
            f"[b]{u['name']}[/] @{u['screen_name']}\n"
            f"[dim]followers {fmt_num(u['followers_count'])} · "
            f"following {fmt_num(u['following_count'])}[/]\n"
            f"{rel}\n\n{head}\n"
            + (f"\n[yellow]{act}[/]\n" if act else "")
            + f"\n{u['description'] or '[dim](no bio)[/]'}"
        )

    @on(DataTable.RowHighlighted, "#table")
    def _row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        user = self._selected_user()
        detail = self.query_one("#detail", Static)
        detail.update(self._detail(user) if user else "[dim]empty[/]")

    def _activity(self, message: str) -> None:
        self.query_one("#activity", RichLog).write(message)

    # ------------------------------------------------------------------ search
    def action_focus_search(self) -> None:
        self.query_one("#search", Input).focus()

    @on(Input.Submitted, "#search")
    @on(Input.Changed, "#search")
    def _search_changed(self, event: Input.Changed | Input.Submitted) -> None:
        self._search = event.value.strip()
        self._rebuild_table()

    def on_key(self, event) -> None:
        if (event.key == "escape" and self.focused is not None
                and self.focused.id == "search"):
            event.stop()
            search = self.query_one("#search", Input)
            search.value = ""
            self._search = ""
            self._rebuild_table()
            self.table.focus()

    # ------------------------------------------------------------------- views
    def action_cycle_view(self) -> None:
        self._view_index = (self._view_index + 1) % len(VIEWS)
        self._rebuild_table()
        self._activity(f"view: {self._view()[1]}")

    def action_cycle_order(self) -> None:
        orders = ["recent", "oldest", "followers", "handle"]
        self._order = orders[(orders.index(self._order) + 1) % len(orders)]
        self._rebuild_table()
        self._activity(f"sort: {self._order}")

    # ---------------------------------------------------------------- settings
    def action_set_cap(self) -> None:
        self.push_screen(PromptModal("Daily action cap:", str(self.store.daily_cap)),
                         self._on_cap)

    def _on_cap(self, value: str | None) -> None:
        if not value:
            return
        try:
            cap = int(value)
        except ValueError:
            self.notify("Cap must be an integer", severity="error")
            return
        if cap > 400:
            self.notify("Cap > 400/day is likely to trigger X spam limits — refused",
                        severity="error")
            return
        self.store.set_setting("daily_cap", str(max(1, cap)))
        self.logbook.info(f"SETTING daily cap = {max(1, cap)}")
        self._refresh_stats()

    def action_set_delays(self) -> None:
        lo, hi = self.store.delays()
        self.push_screen(
            PromptModal("Delay range in seconds (min max):", f"{lo:.0f} {hi:.0f}"),
            self._on_delays,
        )

    def _on_delays(self, value: str | None) -> None:
        if not value:
            return
        try:
            parts = value.replace(",", " ").split()
            lo_n, hi_n = float(parts[0]), float(parts[-1])
        except (ValueError, IndexError):
            self.notify("Enter two numbers, e.g. `15 45`", severity="error")
            return
        self.store.set_setting("min_delay", str(max(1.0, lo_n)))
        self.store.set_setting("max_delay", str(max(1.0, hi_n)))
        self.logbook.info(f"SETTING delay = {lo_n:.0f}-{hi_n:.0f}s")
        self._refresh_stats()

    # ------------------------------------------------------------------- sync
    def action_sync(self) -> None:
        if self.demo:
            self.notify("Sync disabled in demo mode")
            return
        if self.running:
            self._pause("syncing follower list")
        self.run_worker(self._sync(), group="sync", exclusive=True)

    async def _sync(self, force: bool = False) -> None:
        self._activity("syncing followers from X… (rows appear as they arrive)")
        try:
            result = await run_sync(
                self.store, self.logbook, self.snapshots, self.fetcher,
                account=(self.me or {}).get("screen_name", ""),
                progress=lambda total, new: self._activity(f"…fetched {total}"),
                on_batch=lambda batch: self._rebuild_table(),
                force=force,
            )
        except Exception as exc:
            self.logbook.error(f"sync failed: {exc}")
            self._activity(f"[red]sync failed: {exc}[/]")
            self.notify(f"Sync failed: {exc}", severity="error", timeout=15)
            return

        self._rebuild_table()
        self._activity(f"[green]synced[/] — {result.summary}")
        self._activity(f"[dim]backup → {result.snapshot}[/]")
        for u in result.lost[:20]:
            self._activity(f"[red]-[/] @{u['screen_name']} unfollowed you "
                           f"[dim](followed since {u['first_seen']})[/]")
        if len(result.lost) > 20:
            self._activity(f"[dim]…and {len(result.lost) - 20} more — see the "
                           f"UNFOLLOWED YOU view[/]")

        if result.guard_tripped:
            self.push_screen(
                ConfirmModal(
                    f"This sync is missing {result.would_lose} of the followers we "
                    f"had on record.\n\nThat is usually a truncated fetch, not real "
                    f"unfollows, so nothing was recorded.\n\nRecord them as "
                    f"unfollowers anyway?"
                ),
                self._on_force_confirm,
            )
        elif not result.complete:
            self.notify("Partial fetch — unfollowers not recorded this round. "
                        "Re-sync when X calms down.", severity="warning", timeout=15)

    def _on_force_confirm(self, confirmed: bool | None) -> None:
        if confirmed:
            self._activity("[yellow]re-syncing with the loss guard disabled…[/]")
            self.run_worker(self._sync(force=True), group="sync", exclusive=True)

    # ----------------------------------------------------------------- actions
    def _queue(self, action: str) -> None:
        user = self._selected_user()
        if not user:
            return
        if self.demo:
            self.notify("Demo mode — queueing is simulated", severity="warning")
        self.store.set_action(user["id"], action)
        self.logbook.queued(user, ACTION_VERB[action])
        self._activity(f"[yellow]queued {ACTION_VERB[action]}[/] @{user['screen_name']}")
        self._rebuild_table()

    def action_queue_unfollow(self) -> None:
        user = self._selected_user()
        if user and not user["you_follow"]:
            self.notify("You don't follow them, so there is nothing to unfollow",
                        severity="warning")
            return
        self._queue("queue_unfollow")

    def action_queue_block(self) -> None:
        self._queue("queue_block")

    def action_queue_remove(self) -> None:
        self._queue("queue_remove")

    def action_clear_action(self) -> None:
        user = self._selected_user()
        if not user or user["action"] == "none":
            return
        self.store.set_action(user["id"], "none")
        self.logbook.unqueued(user)
        self._activity(f"@{user['screen_name']} un-queued")
        self._rebuild_table()

    # --------------------------------------------------------------- run queue
    def action_toggle_run(self) -> None:
        if self.running:
            self._pause("manual pause")
        else:
            self._start_run()

    def _start_run(self) -> None:
        queued = self.store.queued_count()
        if queued == 0:
            self.notify("Nothing queued — mark accounts with u / b / m first")
            return
        self.running = True
        lo, hi = self.store.delays()
        self.logbook.run_started(self.store.daily_cap, lo, hi, queued)
        self._activity(f"[bold green]run started[/] — {queued} queued")
        self.run_worker(self._auto_loop(), group="run", exclusive=True)
        self._refresh_stats()

    def _pause(self, reason: str) -> None:
        if not self.running:
            return
        self.running = False
        self.workers.cancel_group(self, "run")
        self.logbook.paused(reason)
        self._activity(f"[yellow]paused[/] — {reason}")
        self.notify(f"Paused: {reason}")
        self._refresh_stats()

    async def _auto_loop(self) -> None:
        while self.running:
            cap = self.store.daily_cap
            today = self.store.today_actions()
            if today >= cap:
                self.logbook.cap_reached(cap, today)
                self.running = False
                self._activity("[yellow]daily cap reached — auto-paused[/]")
                self.notify(f"Daily cap reached ({today}/{cap}) — paused")
                self._refresh_stats()
                return
            user = self.store.next_queued()
            if user is None:
                self.running = False
                self._activity("[green]queue empty — all done[/]")
                self.logbook.paused("queue empty")
                self._refresh_stats()
                return
            await self._do_action(user, from_run=True)
            if not self.running:
                return
            delay = self.store.random_delay()
            self._activity(f"sleeping {delay:.0f}s…")
            await asyncio.sleep(delay)

    async def _do_action(self, user: dict, from_run: bool = False) -> None:
        action = user["action"]
        verb = ACTION_VERB.get(action)
        if verb is None:
            return
        if user["id"] == user["screen_name"] and not self.demo:
            # A pilot-only row: we never saw a numeric id, and the API needs one.
            self.logbook.failed(user, verb, "no numeric id — run an API sync first")
            self._activity(f"[red]skipped @{user['screen_name']}[/] — API sync needed")
            self.store.set_action(user["id"], "error")
            self._rebuild_table()
            return
        try:
            if action == "queue_unfollow":
                await self.api.unfollow(user["id"])
            elif action == "queue_block":
                await self.api.block(user["id"])
            else:
                await self.api.remove_follower(user["id"])
        except Exception as exc:
            if xclient.is_auth_error(exc):
                self.store.set_action(user["id"], "error")
                self.logbook.error(f"auth failed: {exc} — run `xfollowers setup`")
                self.notify("Session expired — run `xfollowers setup`",
                            severity="error", timeout=15)
                if from_run:
                    self._pause("auth error")
                return
            if xclient.is_rate_limit_error(exc):
                self.logbook.failed(user, verb, f"rate limited: {exc}")
                self._activity(f"[red]rate limited on @{user['screen_name']}[/]")
                if from_run:
                    self._pause("rate limited by X — wait a while")
                else:
                    self.notify("X is rate-limiting you — slow down", severity="error")
                return
            self._consecutive_errors += 1
            self.store.set_action(user["id"], "error")
            self.logbook.failed(user, verb, str(exc))
            self._activity(f"[red]error on @{user['screen_name']}: {exc}[/]")
            if from_run and self._consecutive_errors >= 3:
                self._pause("3 consecutive errors")
            self._rebuild_table()
            return

        self._consecutive_errors = 0
        done = {"queue_unfollow": "unfollowed", "queue_block": "blocked",
                "queue_remove": "removed"}[action]
        self.store.set_action(user["id"], done)
        count = self.store.record_action()
        self.logbook.acted(user, verb)
        self._activity(f"[green]{done}[/] @{user['screen_name']} ({count} today)")
        self._rebuild_table()

    def on_unmount(self) -> None:
        self.store.close()
