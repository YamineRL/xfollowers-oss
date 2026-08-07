from __future__ import annotations

import argparse
import asyncio
import csv
import getpass
import sys
from pathlib import Path

from . import pilot as pilot_mod
from .client import XClient
from .logbook import Logbook
from .pilot import CdpError, PilotEngine
from .snapshots import SnapshotDir, diff
from .store import Store
from .sync import run_sync

DATA_DIR = Path.cwd()
DB_NAME = "xfollowers.db"
LOG_NAME = "followers_log.md"
SNAP_DIR = "snapshots"


def _open() -> tuple[Store, Logbook, SnapshotDir]:
    return (Store(DATA_DIR / DB_NAME),
            Logbook(DATA_DIR / LOG_NAME),
            SnapshotDir(DATA_DIR / SNAP_DIR))


def _fetcher(args: argparse.Namespace, store: Store):
    handle = store.get_setting("screen_name")
    if getattr(args, "pilot", False):
        return PilotEngine(getattr(args, "cdp_url", pilot_mod.CDP_URL),
                           screen_name=handle)
    return XClient(DATA_DIR / "cookies.json", screen_name=handle,
                   user_agent=store.get_setting("user_agent"))


# ---------------------------------------------------------------------- setup
def _short_error(exc: BaseException) -> str:
    """Collapse an HTML error page into one readable line.

    x.com sits behind Cloudflare, which answers with a full HTML block page.
    Printing that raw buries the actual problem in 80 lines of markup.
    """
    msg = str(exc)
    low = msg.lower()
    if "<!doctype html" in low or "<html" in low:
        if "cloudflare" in low or "sorry, you have been blocked" in low:
            return ("blocked by Cloudflare before the request reached X's API "
                    "(it fingerprints non-browser clients)")
        return "X returned an HTML error page instead of API data"
    return msg.split("\n")[0][:300]


def _verify_cookies(cookies: Path, screen_name: str, user_agent: str = "") -> bool:
    async def verify() -> str:
        client = XClient(cookies, screen_name=screen_name, user_agent=user_agent)
        me = await client.whoami()
        print(f"authenticated as @{me['screen_name']} ({me['name']})")
        return me["screen_name"]

    try:
        handle = asyncio.run(verify())
    except Exception as exc:
        print(f"verification failed: {_short_error(exc)}", file=sys.stderr)
        print("cookies saved anyway — fix and re-run `xfollowers setup` if needed",
              file=sys.stderr)
        return False
    if screen_name and screen_name.lower() != handle.lower():
        print(f"note: session belongs to @{handle}, not @{screen_name}")
    store = Store(DATA_DIR / DB_NAME)
    store.set_setting("screen_name", handle)
    store.close()
    return True


def _setup_browser(cdp_url: str, browser_path: str = "") -> int:
    cookies = DATA_DIR / "cookies.json"
    try:
        name, _ = pilot_mod.find_browser(browser_path)
    except CdpError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    async def grab() -> dict[str, str]:
        try:
            return await pilot_mod.grab_cookies(cdp_url)
        except CdpError:
            # An already-running browser silently ignores the debug-port flag,
            # so relaunching would look like it worked and then fail again.
            if pilot_mod.browser_running(name):
                raise
            print(f"{name} is not running with a debug port — launching it…")
            pilot_mod.launch_browser_debug(browser_path)
            await asyncio.sleep(4)
            return await pilot_mod.grab_cookies(cdp_url)

    print(f"Reading your X session straight from {name}…", flush=True)
    try:
        vals = asyncio.run(grab())
    except CdpError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    XClient.save_cookies(cookies, vals["auth_token"], vals["ct0"], vals.get("twid", ""))
    print(f"cookies saved to {cookies} (chmod 600)", flush=True)
    ua = vals.get("user_agent", "")
    if ua:
        store = Store(DATA_DIR / DB_NAME)
        store.set_setting("user_agent", ua)
        store.close()
        print(f"matched request fingerprint to {name}")
    ok = _verify_cookies(cookies, "", ua)
    if ok:
        print("\nok. next: `xfollowers sync` to take your first backup.")
        return 0

    # The API can be unreachable (Cloudflare fronts x.com and does not love
    # non-browser TLS) while the browser itself is perfectly logged in. Pilot
    # mode still works, so learn the handle from the browser and say so.
    handle = _handle_from_browser(cdp_url)
    if handle:
        store = Store(DATA_DIR / DB_NAME)
        store.set_setting("screen_name", handle)
        store.close()
        print(f"\nBut {name} is logged in as @{handle}, so pilot mode will work:")
        print("  xfollowers sync --pilot     # read your followers from the browser")
        print("  xfollowers run --pilot      # same, in the TUI")
        print("\nPilot mode reads the page directly, so it is unaffected by whatever "
              "blocked the API.")
        return 0
    return 1


def _handle_from_browser(cdp_url: str) -> str:
    """Ask the live browser which account it is logged in as."""
    async def go() -> str:
        engine = PilotEngine(cdp_url)
        try:
            me = await engine.whoami()
            return me.get("screen_name", "")
        finally:
            await engine.close()

    try:
        return asyncio.run(go())
    except Exception:
        return ""


def cmd_setup(args: argparse.Namespace) -> int:
    if getattr(args, "browser", False):
        return _setup_browser(getattr(args, "cdp_url", pilot_mod.CDP_URL),
                              getattr(args, "browser_path", ""))
    cookies = DATA_DIR / "cookies.json"
    print("XFollowers setup")
    print("----------------")
    print("Tip: `xfollowers setup --browser` reads the cookies from your browser "
          "automatically.")
    print("Manual way: open x.com while logged in, then DevTools → Application")
    print("→ Cookies → https://x.com and copy the values of `auth_token` and `ct0`.")
    print()
    auth_token = getpass.getpass("auth_token (hidden): ").strip()
    ct0 = getpass.getpass("ct0 (hidden): ").strip()
    screen_name = input("your X @handle (required to verify): ").strip().lstrip("@")
    if not auth_token or not ct0:
        print("auth_token and ct0 are required", file=sys.stderr)
        return 1
    if not screen_name:
        print("your @handle is required (the old lookup endpoint was removed by X)",
              file=sys.stderr)
        return 1
    XClient.save_cookies(cookies, auth_token, ct0)
    print(f"cookies saved to {cookies} (chmod 600)", flush=True)
    ok = _verify_cookies(cookies, screen_name)
    if ok:
        print("\nok. next: `xfollowers sync` to take your first backup.")
    return 0 if ok else 1


# ----------------------------------------------------------------------- sync
def cmd_sync(args: argparse.Namespace) -> int:
    store, logbook, snaps = _open()
    client = _fetcher(args, store)
    first_run = store.stats()["total"] == 0

    async def run() -> int:
        me = {}
        try:
            me = await client.whoami()
            if me.get("screen_name"):
                store.set_setting("screen_name", me["screen_name"])
        except Exception as exc:
            print(f"warning: could not identify your account: {exc}", file=sys.stderr)

        result = await run_sync(
            store, logbook, snaps, client,
            account=me.get("screen_name", ""),
            progress=lambda total, new: print(f"  fetched {total}…", flush=True),
            force=args.force,
        )
        print(f"\n{result.summary}")
        print(f"backup written to {result.snapshot}")
        if first_run:
            print("\nThis was your first sync, so everyone counts as new. Run "
                  "`xfollowers sync` again later to see who left.")
        if result.gained and not first_run:
            print(f"\nnew followers ({len(result.gained)}):")
            for u in result.gained[:50]:
                print(f"  + @{u['screen_name']}  {u['name']}")
            if len(result.gained) > 50:
                print(f"  … and {len(result.gained) - 50} more")
        if result.lost:
            print(f"\nunfollowed you ({len(result.lost)}):")
            for u in result.lost[:50]:
                print(f"  - @{u['screen_name']}  {u['name']}"
                      f"   (followed you since {u['first_seen'][:10]})")
            if len(result.lost) > 50:
                print(f"  … and {len(result.lost) - 50} more")
        if result.guard_tripped:
            print(f"\n!! {result.note}", file=sys.stderr)
            print("   Re-run `xfollowers sync` to confirm. If it really is that "
                  "many, re-run with --force.", file=sys.stderr)
            return 2
        if not result.complete:
            print(f"\n!! partial fetch — {result.note}", file=sys.stderr)
            print("   Unfollowers were NOT recorded this round.", file=sys.stderr)
            return 2
        return 0

    try:
        code = asyncio.run(run())
    except Exception as exc:
        print(f"sync failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if getattr(args, "pilot", False):
            asyncio.run(client.close())
        store.close()
    return code


# ----------------------------------------------------------------------- info
def cmd_stats(_args: argparse.Namespace) -> int:
    store, _, snaps = _open()
    s = store.stats()
    settings = store.settings()
    last = store.last_sync()
    print(f"followers:      {s['active']}")
    print(f"  mutual:       {s['mutual']}")
    print(f"unfollowed you: {s['lost']}")
    print(f"queued actions: {s['queued']}")
    print(f"today:          {store.today_actions()}/{store.daily_cap}")
    print(f"delays:         {settings['min_delay']}-{settings['max_delay']}s")
    print(f"loss guard:     {store.max_loss_ratio:.0%}")
    if last:
        flag = "" if last["reconciled"] else "  (partial — losses not recorded)"
        print(f"last sync:      {last['finished_at']} — {last['total']} followers"
              f"{flag}")
    print(f"backups:        {len(snaps.list())} in {snaps.path}")
    print(f"log:            {DATA_DIR / LOG_NAME}")
    store.close()
    return 0


def cmd_lost(args: argparse.Namespace) -> int:
    store, _, _ = _open()
    rows = store.get_followers(state="lost", search=args.search, order="recent")
    if not rows:
        print("nobody has unfollowed you since you started tracking.")
    for u in rows[: args.limit]:
        mutual = " [you follow them]" if u["you_follow"] else ""
        print(f"- @{u['screen_name']}  {u['name']}{mutual}")
        print(f"    followed you {u['first_seen'][:10]} → left {(u['lost_at'] or '')[:10]}")
    if len(rows) > args.limit:
        print(f"… and {len(rows) - args.limit} more (use --limit)")
    store.close()
    return 0


def cmd_history(_args: argparse.Namespace) -> int:
    store, _, _ = _open()
    syncs = store.recent_syncs(30)
    if not syncs:
        print("no syncs yet — run `xfollowers sync`")
    for s in reversed(syncs):
        flag = "" if s["reconciled"] else "  !partial"
        print(f"{s['finished_at']}  {s['total']:>6} followers  "
              f"+{s['gained']:<4} -{s['lost']:<4}{flag}")
    store.close()
    return 0


def cmd_backups(args: argparse.Namespace) -> int:
    snaps = SnapshotDir(DATA_DIR / SNAP_DIR)
    files = snaps.list()
    if not files:
        print(f"no backups yet in {snaps.path} — run `xfollowers sync`")
        return 0
    for f in files:
        data = snaps.load(f)
        flag = "" if data.get("complete", True) else "  !partial"
        print(f"{f.name}  {data.get('total', 0):>6} followers  "
              f"{data.get('synced_at', '')}{flag}")
    if args.diff:
        if len(files) < 2:
            print("\nneed at least two backups to diff", file=sys.stderr)
            return 1
        old, new = snaps.load(files[-2]), snaps.load(files[-1])
        d = diff(old, new)
        print(f"\n{files[-2].name} → {files[-1].name}")
        for u in d["gained"]:
            print(f"  + @{u['screen_name']}")
        for u in d["lost"]:
            print(f"  - @{u['screen_name']}")
        if not d["gained"] and not d["lost"]:
            print("  (no change)")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    store, _, _ = _open()
    rows = store.get_followers(state=args.state or None, order="handle")
    target = Path(args.output)
    with target.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["handle", "name", "followers", "following", "you_follow",
                    "state", "first_seen", "lost_at", "bio"])
        for u in rows:
            w.writerow([u["screen_name"], u["name"], u["followers_count"],
                        u["following_count"], bool(u["you_follow"]), u["state"],
                        u["first_seen"], u["lost_at"] or "",
                        (u["description"] or "").replace("\n", " ")])
    print(f"wrote {len(rows)} rows to {target}")
    store.close()
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from .tui import XFollowersApp

    app = XFollowersApp(
        DATA_DIR,
        demo=getattr(args, "demo", False),
        pilot=getattr(args, "pilot", False),
        cdp_url=getattr(args, "cdp_url", pilot_mod.CDP_URL),
    )
    if getattr(args, "demo", False):
        app.store.seed_demo(args.demo_count)
    app.run()
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="xfollowers",
        description="Back up your X followers and see who unfollowed you",
    )
    sub = parser.add_subparsers(dest="command")

    setup_p = sub.add_parser("setup", help="save session cookies and verify login")
    setup_p.add_argument("--browser", action="store_true",
                         help="read cookies directly from your browser (needs debug port)")
    setup_p.add_argument("--cdp-url", default=pilot_mod.CDP_URL)
    setup_p.add_argument("--browser-path", default="",
                         help="path to a Chromium-family browser binary "
                              "(auto-detects Brave/Chrome/Chromium/Edge)")

    sync_p = sub.add_parser("sync", help="fetch followers, back them up, show the diff")
    sync_p.add_argument("--pilot", action="store_true",
                        help="scrape the list from your browser instead of the API")
    sync_p.add_argument("--cdp-url", default=pilot_mod.CDP_URL)
    sync_p.add_argument("--force", action="store_true",
                        help="record losses even if the mass-loss guard trips")

    sub.add_parser("stats", help="show counters, last sync, and settings")
    sub.add_parser("history", help="list past syncs and their gains/losses")

    lost_p = sub.add_parser("lost", help="list everyone who unfollowed you")
    lost_p.add_argument("--limit", type=int, default=100)
    lost_p.add_argument("--search", default="")

    back_p = sub.add_parser("backups", help="list JSON backups")
    back_p.add_argument("--diff", action="store_true",
                        help="also diff the two most recent backups")

    exp_p = sub.add_parser("export", help="export followers to CSV")
    exp_p.add_argument("-o", "--output", default="followers.csv")
    exp_p.add_argument("--state", choices=["active", "lost"], default="active")

    run_p = sub.add_parser("run", help="open the TUI (default)")
    run_p.add_argument("--demo", action="store_true", help="demo mode, no real actions")
    run_p.add_argument("--demo-count", type=int, default=250)
    run_p.add_argument("--pilot", action="store_true",
                       help="read the list from your Chrome window instead of the API")
    run_p.add_argument("--cdp-url", default=pilot_mod.CDP_URL)

    args = parser.parse_args()
    handlers = {
        "setup": cmd_setup, "sync": cmd_sync, "stats": cmd_stats,
        "history": cmd_history, "lost": cmd_lost, "backups": cmd_backups,
        "export": cmd_export, "run": cmd_run,
    }
    if args.command is None:
        args = argparse.Namespace(demo=False, demo_count=250)
        raise SystemExit(cmd_run(args))
    raise SystemExit(handlers[args.command](args))
