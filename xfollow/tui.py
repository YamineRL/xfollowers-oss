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
from .store import Store

VIEWS = ["pending", "keep", "unfollowed"]
VIEW_LABELS = {"pending": "TO UNFOLLOW", "keep": "KEEPING", "unfollowed": "UNFOLLOWED"}
STATUS_MARK = {
    "pending": "· to unfollow",
    "keep": "★ keep",
    "unfollowed": "✓ unfollowed",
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
            yield Input(value=self._initial, placeholder=self._placeholder, id="prompt-input")
            yield Label("enter: confirm   esc: cancel", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#prompt-input", Input).focus()

    @on(Input.Submitted, "#prompt-input")
    def submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)


class XFollowingApp(App):
    TITLE = "XFollowing"
    SUB_TITLE = "batch unfollow, gently"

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
        Binding("s", "toggle_run", "Start/Pause"),
        Binding("u", "unfollow_selected", "Unfollow"),
        Binding("x", "keep_selected", "Keep"),
        Binding("a", "unkeep_selected", "Un-keep"),
        Binding("r", "refresh", "Fetch list"),
        Binding("v", "cycle_view", "View"),
        Binding("c", "set_cap", "Daily cap"),
        Binding("d", "set_delays", "Delays"),
        Binding("slash", "focus_search", "Search"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, data_dir: str | Path, demo: bool = False, pilot: bool = False,
                 cdp_url: str = CDP_URL):
        super().__init__()
        self.data_dir = Path(data_dir)
        db = "demo.db" if demo else "xfollowing.db"
        log = "demo_log.md" if demo else "unfollow_log.md"
        self.store = Store(self.data_dir / db)
        self.logbook = Logbook(self.data_dir / log)
        self.demo = demo
        self.pilot = pilot
        if pilot:
            self.client: object = PilotEngine(cdp_url)
        else:
            self.client = xclient.XClient(self.data_dir / "cookies.json", demo=demo,
                                          screen_name=self.store.get_setting("screen_name"))
        self.running = False
        self._view_index = 0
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
        table.add_columns("#", "@handle", "name", "followers", "bio", "status")
        table.focus()
        self._refresh_stats()
        self._rebuild_table()
        self._activity(f"loaded [b]{self.store.stats()['total']}[/] accounts — "
                       f"view: {VIEW_LABELS[self._view_status()]}")
        if self.demo:
            self.notify("DEMO MODE — no real unfollows happen", severity="warning")
            return
        if self.pilot:
            self._activity("[bold cyan]pilot mode[/] — driving your Chrome window")
        self.run_worker(self._verify_session(), group="init")
        if self.store.stats()["total"] == 0:
            self.run_worker(self._fetch_following(), group="fetch", exclusive=True)

    async def _verify_session(self) -> None:
        try:
            self.me = await self.client.whoami()
            self.store.set_setting("screen_name", self.me["screen_name"])
            self._refresh_stats()
        except Exception as exc:
            self.notify(f"Session invalid: {exc} — run `xfollow setup`",
                        severity="error", timeout=15)
            self.logbook.error(f"session verification failed: {exc}")

    # -------------------------------------------------------------------- table
    @property
    def table(self) -> DataTable:
        return self.query_one("#table", DataTable)

    def _view_status(self) -> str:
        return VIEWS[self._view_index]

    def _selected_user(self) -> dict | None:
        row = self.table.cursor_row
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def _rebuild_table(self, keep: str | None = None) -> None:
        table = self.table
        prev_id = keep or (self._selected_user() or {}).get("id")
        table.clear()
        self._rows = self.store.get_users(status=self._view_status(), search=self._search)
        for i, u in enumerate(self._rows):
            table.add_row(
                str(i + 1),
                f"@{u['screen_name']}",
                u["name"],
                fmt_num(u["followers_count"]),
                excerpt(u["description"]),
                STATUS_MARK[u["status"]],
                key=u["id"],
            )
        for i, u in enumerate(self._rows):
            if u["id"] == prev_id:
                table.move_cursor(row=i)
                break
        self._refresh_stats()

    def _refresh_stats(self) -> None:
        s = self.store.stats()
        today = self.store.today_unfollowed()
        cap = self.store.daily_cap
        lo, hi = self.store.delays()
        who = f"@{self.me['screen_name']}" if self.me else (
            "demo" if self.demo else "no session")
        state = "[green]RUNNING[/]" if self.running else "idle"
        bar = (
            f" {who} │ to unfollow [b]{s['pending']}[/] │ keeping {s['keep']} │ "
            f"unfollowed {s['unfollowed']} │ today [b]{today}/{cap}[/] │ "
            f"delay {lo:.0f}-{hi:.0f}s │ view {VIEW_LABELS[self._view_status()]} │ {state}"
        )
        self.query_one("#stats-bar", Static).update(bar)

    def _detail(self, u: dict) -> str:
        return (
            f"[b]{u['name']}[/] @{u['screen_name']}  "
            f"[dim]({STATUS_MARK[u['status']]})[/]\n"
            f"[dim]followers {fmt_num(u['followers_count'])} · "
            f"following {fmt_num(u['following_count'])}[/]\n\n"
            f"{u['description'] or '[dim](no bio)[/]'}"
        )

    @on(DataTable.RowHighlighted, "#table")
    def _row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        user = self._selected_user()
        detail = self.query_one("#detail", Static)
        detail.update(self._detail(user) if user else "[dim]empty[/]")

    def _activity(self, message: str) -> None:
        self.query_one("#activity", RichLog).write(message)

    # ------------------------------------------------------------------ actions
    def action_focus_search(self) -> None:
        self.query_one("#search", Input).focus()

    @on(Input.Submitted, "#search")
    @on(Input.Changed, "#search")
    def _search_changed(self, event: Input.Changed | Input.Submitted) -> None:
        self._search = event.value.strip()
        self._rebuild_table()

    def on_key(self, event) -> None:
        if (
            event.key == "escape"
            and self.focused is not None
            and self.focused.id == "search"
        ):
            event.stop()
            search = self.query_one("#search", Input)
            search.value = ""
            self._search = ""
            self._rebuild_table()
            self.table.focus()

    def action_cycle_view(self) -> None:
        self._view_index = (self._view_index + 1) % len(VIEWS)
        self._rebuild_table()
        self._activity(f"view: {VIEW_LABELS[self._view_status()]}")

    def action_set_cap(self) -> None:
        self.push_screen(
            PromptModal("Daily unfollow cap:", str(self.store.daily_cap)),
            self._on_cap,
        )

    def _on_cap(self, value: str | None) -> None:
        if not value:
            return
        try:
            cap = int(value)
        except ValueError:
            self.notify("Cap must be an integer", severity="error")
            return
        if cap > 2000:
            self.notify("Cap > 2000/day is likely to trigger X spam limits — refused",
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

    def action_toggle_run(self) -> None:
        if self.demo and not self._rows:
            self.notify("Nothing to do in demo", severity="warning")
            return
        if self.running:
            self._pause("manual pause")
        else:
            self._start_run()

    def _start_run(self) -> None:
        if self.store.stats()["pending"] == 0:
            self.notify("Queue is empty — fetch your following list first (r)")
            return
        self.running = True
        lo, hi = self.store.delays()
        self.logbook.run_started(self.store.daily_cap, lo, hi, self.store.stats()["pending"])
        self._activity("[bold green]run started[/]")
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
            today = self.store.today_unfollowed()
            if today >= cap:
                self.logbook.cap_reached(cap, today)
                self.running = False
                self._activity("[yellow]daily cap reached — auto-paused[/]")
                self.notify(f"Daily cap reached ({today}/{cap}) — paused")
                self._refresh_stats()
                return
            user = self.store.next_pending()
            if user is None:
                self.running = False
                self._activity("[green]queue empty — all done[/]")
                self.logbook.paused("queue empty")
                self._refresh_stats()
                return
            await self._do_unfollow(user, from_run=True)
            if not self.running:
                return
            delay = self.store.random_delay()
            self._activity(f"sleeping {delay:.0f}s…")
            await asyncio.sleep(delay)

    async def _do_unfollow(self, user: dict, from_run: bool = False) -> None:
        try:
            if self.pilot:
                await self.client.unfollow(user)
            else:
                await self.client.unfollow(user["id"])
        except Exception as exc:
            if isinstance(exc, CdpError):
                self.logbook.error(f"browser connection lost: {exc}")
                self.notify("Lost connection to Chrome — paused", severity="error", timeout=15)
                if from_run:
                    self._pause("browser connection lost")
                return
            if xclient.is_auth_error(exc):
                self.store.set_status(user["id"], "error")
                self.logbook.error(f"auth failed: {exc} — run `xfollow setup`")
                self.notify("Session expired — run `xfollow setup`", severity="error", timeout=15)
                if from_run:
                    self._pause("auth error")
                return
            if xclient.is_rate_limit_error(exc):
                self.logbook.failed(user, f"rate limited: {exc}")
                self._activity(f"[red]rate limited on @{user['screen_name']}[/]")
                if from_run:
                    self._pause("rate limited by X — wait a while")
                else:
                    self.notify("X is rate-limiting you — slow down", severity="error")
                return
            self._consecutive_errors += 1
            self.store.set_status(user["id"], "error")
            self.logbook.failed(user, str(exc))
            self._activity(f"[red]error on @{user['screen_name']}: {exc}[/]")
            if from_run and self._consecutive_errors >= 3:
                self._pause("3 consecutive errors")
            self._rebuild_table()
            return

        self._consecutive_errors = 0
        self.store.set_status(user["id"], "unfollowed")
        count = self.store.record_unfollow()
        self.logbook.unfollowed(user)
        self._activity(f"[green]unfollowed[/] @{user['screen_name']} ({count} today)")
        self._rebuild_table()

    async def action_unfollow_selected(self) -> None:
        user = self._selected_user()
        if not user:
            return
        if user["status"] == "unfollowed":
            self.notify("Already unfollowed")
            return
        if user["status"] == "keep":
            self.notify("Marked to keep — press `a` to un-keep first", severity="warning")
            return
        if self.store.today_unfollowed() >= self.store.daily_cap:
            self.notify("Daily cap reached", severity="warning")
            return
        await self._do_unfollow(user)

    def action_keep_selected(self) -> None:
        user = self._selected_user()
        if not user or user["status"] != "pending":
            return
        self.store.set_status(user["id"], "keep")
        self.logbook.kept(user)
        self._activity(f"[yellow]keeping[/] @{user['screen_name']}")
        self._rebuild_table()

    def action_unkeep_selected(self) -> None:
        user = self._selected_user()
        if not user or user["status"] != "keep":
            return
        self.store.set_status(user["id"], "pending")
        self.logbook.unkept(user)
        self._activity(f"@{user['screen_name']} back in the unfollow queue")
        self._rebuild_table()

    def action_refresh(self) -> None:
        if self.demo:
            self.notify("Fetch disabled in demo mode")
            return
        if self.running:
            self._pause("fetching following list")
        self.run_worker(self._fetch_following(), group="fetch", exclusive=True)

    async def _fetch_following(self) -> None:
        self._activity("fetching following list from X… (rows appear as they arrive)")

        def ingest(batch: list[dict]) -> None:
            self.store.merge_ids(batch)
            self.store.upsert_users(batch)
            self._rebuild_table()

        try:
            users = await self.client.fetch_following(
                progress=lambda total, new: self._activity(f"…fetched {total}"),
                on_batch=ingest,
            )
        except Exception as exc:
            self.logbook.error(f"fetch failed: {exc}")
            self._activity(f"[red]fetch failed: {exc}[/]")
            self.notify(f"Fetch failed: {exc}", severity="error", timeout=15)
            return
        gone = self.store.purge_gone({u["id"] for u in users})
        self.logbook.fetched(len(users))
        if gone:
            self.logbook.info(f"{gone} pending accounts no longer followed — marked done")
        self._activity(f"[green]synced {len(users)} accounts[/]"
                       + (f" ({gone} already gone)" if gone else ""))
        self._rebuild_table()

    def on_unmount(self) -> None:
        self.store.close()
