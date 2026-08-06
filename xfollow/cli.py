from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from pathlib import Path

from . import pilot as pilot_mod
from .client import XClient
from .logbook import Logbook
from .pilot import CdpError, PilotEngine
from .store import Store

DATA_DIR = Path.cwd()


def _verify_cookies(cookies: Path, screen_name: str) -> bool:
    async def verify() -> str:
        client = XClient(cookies, screen_name=screen_name)
        me = await client.whoami()
        print(f"authenticated as @{me['screen_name']} ({me['name']})")
        return me["screen_name"]

    try:
        handle = asyncio.run(verify())
    except Exception as exc:
        print(f"verification failed: {exc}", file=sys.stderr)
        print("cookies saved anyway — fix and re-run `xfollow setup` if needed",
              file=sys.stderr)
        return False
    if screen_name and screen_name.lower() != handle.lower():
        print(f"note: session belongs to @{handle}, not @{screen_name}")
    store = Store(DATA_DIR / "xfollowing.db")
    store.set_setting("screen_name", handle)
    store.close()
    return True


def _setup_browser(cdp_url: str) -> int:
    cookies = DATA_DIR / "cookies.json"

    async def grab() -> dict[str, str]:
        try:
            return await pilot_mod.grab_cookies(cdp_url)
        except CdpError:
            if pilot_mod.chrome_running():
                raise
            print("Chrome is not running with a debug port — launching it…")
            pilot_mod.launch_chrome_debug()
            await asyncio.sleep(4)
            return await pilot_mod.grab_cookies(cdp_url)

    print("Reading your X session straight from Chrome…")
    try:
        vals = asyncio.run(grab())
    except CdpError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    XClient.save_cookies(cookies, vals["auth_token"], vals["ct0"], vals.get("twid", ""))
    print(f"cookies saved to {cookies} (chmod 600)")
    ok = _verify_cookies(cookies, "")
    if ok:
        print("\nok. next: `xfollow` (API mode) or `xfollow run --pilot` (browser mode).")
    return 0 if ok else 1


def cmd_setup(args: argparse.Namespace) -> int:
    if getattr(args, "browser", False):
        return _setup_browser(getattr(args, "cdp_url", pilot_mod.CDP_URL))
    cookies = DATA_DIR / "cookies.json"
    print("XFollowing setup")
    print("----------------")
    print("Tip: `xfollow setup --browser` reads the cookies from Chrome automatically.")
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
    print(f"cookies saved to {cookies} (chmod 600)")
    ok = _verify_cookies(cookies, screen_name)
    if ok:
        print("\nok. next: `xfollow` to open the TUI (it will fetch your following list).")
    return 0 if ok else 1


def cmd_fetch(args: argparse.Namespace) -> int:
    store = Store(DATA_DIR / "xfollowing.db")
    logbook = Logbook(DATA_DIR / "unfollow_log.md")
    pilot = getattr(args, "pilot", False)
    client: object = (
        PilotEngine(getattr(args, "cdp_url", pilot_mod.CDP_URL))
        if pilot else XClient(DATA_DIR / "cookies.json",
                              screen_name=store.get_setting("screen_name"))
    )

    def ingest(batch):
        store.merge_ids(batch)
        store.upsert_users(batch)

    async def run() -> None:
        users = await client.fetch_following(
            progress=lambda total, new: print(f"  fetched {total}…", flush=True),
            on_batch=ingest,
        )
        gone = store.purge_gone({u["id"] for u in users})
        logbook.fetched(len(users))
        print(f"synced {len(users)} accounts"
              + (f" ({gone} no longer followed → marked done)" if gone else ""))
        if pilot:
            await client.close()

    try:
        asyncio.run(run())
    except Exception as exc:
        print(f"fetch failed: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from .tui import XFollowingApp

    app = XFollowingApp(
        DATA_DIR,
        demo=args.demo,
        pilot=getattr(args, "pilot", False),
        cdp_url=getattr(args, "cdp_url", pilot_mod.CDP_URL),
    )
    if args.demo:
        app.store.seed_demo(args.demo_count)
    app.run()
    return 0


def cmd_stats(_args: argparse.Namespace) -> int:
    store = Store(DATA_DIR / "xfollowing.db")
    s = store.stats()
    settings = store.settings()
    print(f"to unfollow: {s['pending']}")
    print(f"keeping:     {s['keep']}")
    print(f"unfollowed: {s['unfollowed']}")
    print(f"errors:     {s['error']}")
    print(f"today:      {store.today_unfollowed()}/{store.daily_cap}")
    print(f"delays:     {settings['min_delay']}-{settings['max_delay']}s")
    print(f"log:        {DATA_DIR / 'unfollow_log.md'}")
    store.close()
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="xfollow", description="Batch unfollow X accounts with a TUI"
    )
    sub = parser.add_subparsers(dest="command")

    setup_p = sub.add_parser("setup", help="save session cookies and verify login")
    setup_p.add_argument("--browser", action="store_true",
                         help="read cookies directly from Chrome (needs debug port)")
    setup_p.add_argument("--cdp-url", default=pilot_mod.CDP_URL)

    fetch_p = sub.add_parser("fetch", help="sync your following list into the local DB")
    fetch_p.add_argument("--pilot", action="store_true",
                         help="scrape the list from your browser instead of the API")
    fetch_p.add_argument("--cdp-url", default=pilot_mod.CDP_URL)

    sub.add_parser("stats", help="show local counters and settings")

    run_p = sub.add_parser("run", help="open the TUI (default)")
    run_p.add_argument("--demo", action="store_true", help="demo mode, no real unfollows")
    run_p.add_argument("--demo-count", type=int, default=250)
    run_p.add_argument("--pilot", action="store_true",
                       help="unfollow by clicking in your Chrome window instead of the API")
    run_p.add_argument("--cdp-url", default=pilot_mod.CDP_URL)

    args = parser.parse_args()
    if args.command == "setup":
        raise SystemExit(cmd_setup(args))
    if args.command == "fetch":
        raise SystemExit(cmd_fetch(args))
    if args.command == "stats":
        raise SystemExit(cmd_stats(args))
    if args.command is None:
        args = argparse.Namespace(demo=False, demo_count=250)
        raise SystemExit(cmd_run(args))
    raise SystemExit(cmd_run(args))
