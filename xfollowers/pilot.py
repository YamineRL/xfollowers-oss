from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from typing import Awaitable, Callable

CDP_URL = "http://127.0.0.1:9222"
DEBUG_PORT = 9222
# Attaching to a browser with many tabs open can take well over 5s.
CDP_TIMEOUT_MS = 30_000

# Any Chromium-family browser works over CDP. Ordered by preference; the first
# one actually installed wins unless the user names a path explicitly.
BROWSERS: list[dict] = [
    {
        "name": "Brave",
        "darwin": ["/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"],
        "linux": ["brave-browser", "brave", "brave-browser-stable"],
        "win32": [r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"],
        "proc": r"Brave Browser|brave-browser|brave\.exe",
    },
    {
        "name": "Google Chrome",
        "darwin": ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"],
        "linux": ["google-chrome", "google-chrome-stable"],
        "win32": [r"C:\Program Files\Google\Chrome\Application\chrome.exe"],
        "proc": r"Google Chrome|google-chrome|chrome\.exe",
    },
    {
        "name": "Chromium",
        "darwin": ["/Applications/Chromium.app/Contents/MacOS/Chromium"],
        "linux": ["chromium", "chromium-browser"],
        "win32": [r"C:\Program Files\Chromium\Application\chrome.exe"],
        "proc": r"Chromium|chromium",
    },
    {
        "name": "Microsoft Edge",
        "darwin": ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"],
        "linux": ["microsoft-edge", "microsoft-edge-stable"],
        "win32": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"],
        "proc": r"Microsoft Edge|microsoft-edge|msedge\.exe",
    },
]

ProgressCb = Callable[[int, int], Awaitable[None] | None]

# How many scrolls with no new rows before we call the list finished.
STALE_SCROLLS = 5

EXTRACT_ROWS_JS = """
() => {
  const cells = [...document.querySelectorAll('[data-testid="UserCell"]')];
  return cells.map(c => {
    const text = c.innerText || "";
    const m = text.match(/@(\\w+)/);
    const lines = text.split("\\n").map(s => s.trim()).filter(Boolean);
    const bio = lines.slice(1)
      .filter(l => !l.startsWith("@") && !/^Follows you$/i.test(l))
      .join(" ");
    const btn = c.querySelector('button');
    const label = btn
      ? ((btn.innerText || "") + " " + (btn.getAttribute('aria-label') || ""))
      : "";
    return {
      handle: m ? m[1] : null,
      name: lines[0] || "",
      bio: bio,
      // On the followers page the button reads "Following" when *you* follow
      // them back, so this is the mutual flag.
      you_follow: /following/i.test(label)
    };
  });
}
"""

WHOAMI_JS = """
() => {
  const el = document.querySelector('[data-testid="SideNav_AccountSwitcher_Button"]');
  const t = el ? (el.innerText || "") : "";
  const m = t.match(/@(\\w+)/);
  return { handle: m ? m[1] : null, name: t.split("\\n")[0] || "" };
}
"""


class CdpError(RuntimeError):
    pass


def _candidate_paths(spec: dict) -> list[str]:
    return spec.get(sys.platform, []) or []


def _resolve(spec: dict) -> str | None:
    """Absolute path to this browser's binary, or None if it isn't installed."""
    for cand in _candidate_paths(spec):
        if os.path.isabs(cand):
            if os.path.exists(cand) and os.access(cand, os.X_OK):
                return cand
        else:
            found = shutil.which(cand)
            if found:
                return found
    return None


def find_browser(path_override: str = "") -> tuple[str, str]:
    """Pick a Chromium-family browser. Returns (display name, binary path)."""
    if path_override:
        if not os.path.exists(path_override):
            raise CdpError(f"no browser at {path_override}")
        return (os.path.basename(path_override.rstrip("/")) or "browser",
                path_override)
    for spec in BROWSERS:
        found = _resolve(spec)
        if found:
            return spec["name"], found
    looked = ", ".join(b["name"] for b in BROWSERS)
    raise CdpError(
        f"no Chromium-based browser found (looked for: {looked}).\n"
        "Pass one explicitly with --browser-path, e.g.\n"
        '  --browser-path "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"'
    )


def browser_running(name: str = "") -> bool:
    """Is a Chromium-family browser already running? (any, or a named one)"""
    specs = [b for b in BROWSERS if b["name"] == name] or BROWSERS
    for spec in specs:
        try:
            r = subprocess.run(["pgrep", "-f", spec["proc"]], capture_output=True)
        except FileNotFoundError:
            return False
        if r.returncode == 0:
            return True
    return False


def launch_browser_debug(path: str = "", port: int = DEBUG_PORT) -> str:
    """Start the browser with its remote-debugging port open. Returns its name."""
    name, binary = find_browser(path)
    subprocess.Popen([binary, f"--remote-debugging-port={port}"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return name


def debug_port_hint(path: str = "") -> str:
    """A copy-pasteable command for starting the browser with the debug port."""
    try:
        name, binary = find_browser(path)
    except CdpError:
        return ('  "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser" '
                f"--remote-debugging-port={DEBUG_PORT}")
    return f'  "{binary}" --remote-debugging-port={DEBUG_PORT}'


async def connect_cdp(url: str = CDP_URL):
    from playwright.async_api import async_playwright

    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(url, timeout=CDP_TIMEOUT_MS)
    except Exception as exc:
        await pw.stop()
        try:
            name, _ = find_browser()
        except CdpError:
            name = "your browser"
        raise CdpError(
            f"cannot connect to {name} at {url}.\n\n"
            f"{name} must be started with the debug port, and a browser that is "
            f"already running ignores the flag — so quit {name} completely "
            "(Cmd-Q, not just closing the window), then either re-run this "
            "command or start it yourself with:\n"
            f"{debug_port_hint()}"
        ) from exc
    return pw, browser


def browser_user_agent(cdp_url: str = CDP_URL) -> str:
    """The real UA string of the browser behind this debug port.

    Worth capturing: X sits behind Cloudflare, which flags a session whose
    cookies came from Chrome but whose requests claim to be Safari.
    """
    import json as _json
    import urllib.request
    try:
        with urllib.request.urlopen(f"{cdp_url}/json/version", timeout=3) as r:
            return _json.loads(r.read()).get("User-Agent", "") or ""
    except Exception:
        return ""


async def grab_cookies(cdp_url: str = CDP_URL) -> dict[str, str]:
    pw, browser = await connect_cdp(cdp_url)
    try:
        cookies: list[dict] = []
        for ctx in browser.contexts:
            cookies.extend(await ctx.cookies("https://x.com"))
        vals = {c["name"]: c["value"] for c in cookies}
        if not vals.get("auth_token"):
            raise CdpError("connected to Chrome but no X session found — "
                           "log in to x.com in that browser window first")
        return {"auth_token": vals["auth_token"], "ct0": vals.get("ct0", ""),
                "twid": vals.get("twid", ""),
                "user_agent": browser_user_agent(cdp_url)}
    finally:
        await pw.stop()


class PilotEngine:
    """Reads your follower list out of the real X web UI in your own Chrome.

    Fetch-only: actions (unfollow / block / remove) always go through the API
    client, so nothing here ever clicks a destructive button.
    """

    def __init__(self, cdp_url: str = CDP_URL, screen_name: str = ""):
        self.cdp_url = cdp_url
        self.screen_name = (screen_name or "").lstrip("@")
        self._pw = None
        self._browser = None
        self.page = None
        self._started = False
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        async with self._lock:
            if self._started:
                return
            await self._start_locked()

    async def _start_locked(self) -> None:
        from playwright.async_api import TimeoutError as PWTimeout

        pw, browser = await connect_cdp(self.cdp_url)
        self._pw, self._browser = pw, browser
        ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = await ctx.new_page()
        self.page = page

        handle = self.screen_name
        if not handle:
            # The followers page is per-account, so we need our own handle first.
            await page.goto("https://x.com/home", wait_until="domcontentloaded")
            await asyncio.sleep(2)
            info = await page.evaluate(WHOAMI_JS)
            handle = info.get("handle") or ""
            self.screen_name = handle
        if not handle:
            await page.close()
            await pw.stop()
            self.page = None
            raise CdpError(
                "could not tell which account this Chrome is logged in as — "
                "log in to x.com in that window, or run `xfollowers setup --browser`"
            )

        await page.goto(f"https://x.com/{handle}/followers",
                        wait_until="domcontentloaded")
        try:
            await page.wait_for_selector('[data-testid="UserCell"]', timeout=30_000)
        except PWTimeout as exc:
            await page.close()
            await pw.stop()
            self.page = None
            raise CdpError(
                f"opened x.com/{handle}/followers but the list never loaded — is "
                "this browser logged in to X?"
            ) from exc
        self._started = True

    async def close(self) -> None:
        if self.page is not None:
            try:
                await self.page.close()
            except Exception:
                pass
        if self._pw is not None:
            await self._pw.stop()
        self._started = False
        self.page = None

    async def whoami(self) -> dict:
        await self.start()
        info = await self.page.evaluate(WHOAMI_JS)
        handle = info.get("handle") or self.screen_name
        return {
            "id": handle or "you",
            "screen_name": handle or "",
            "name": info.get("name") or "",
            "followers_count": 0,
            "following_count": 0,
        }

    async def fetch_followers(self, progress: ProgressCb | None = None,
                              on_batch=None) -> list[dict]:
        await self.start()
        rows: dict[str, dict] = {}
        stale = 0
        while stale < STALE_SCROLLS:
            visible = await self.page.evaluate(EXTRACT_ROWS_JS)
            batch: list[dict] = []
            for r in visible:
                h = r.get("handle")
                if h and h not in rows:
                    # No numeric ids in the DOM; the handle is the key. Store.merge_ids
                    # maps these onto API ids for accounts we already know.
                    row = {
                        "id": h,
                        "screen_name": h,
                        "name": r.get("name", ""),
                        "description": r.get("bio", ""),
                        "followers_count": 0,
                        "following_count": 0,
                        "you_follow": bool(r.get("you_follow")),
                    }
                    rows[h] = row
                    batch.append(row)
            if batch and on_batch:
                out = on_batch(batch)
                if asyncio.iscoroutine(out):
                    await out
            if progress:
                out = progress(len(rows), len(batch))
                if asyncio.iscoroutine(out):
                    await out
            stale = 0 if batch else stale + 1
            if stale >= STALE_SCROLLS:
                break
            await self.page.evaluate("window.scrollBy(0, window.innerHeight * 2)")
            await asyncio.sleep(1.2)
        return list(rows.values())
