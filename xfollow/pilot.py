from __future__ import annotations

import asyncio
import subprocess
import sys
from typing import Awaitable, Callable

CDP_URL = "http://127.0.0.1:9222"
CHROME_PATHS = {
    "darwin": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "linux": "google-chrome",
    "win32": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
}

ProgressCb = Callable[[int, int], Awaitable[None] | None]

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
    return {
      handle: m ? m[1] : null,
      name: lines[0] || "",
      bio: bio,
      has_button: !!btn,
      following: !!btn && /following/i.test(
        (btn.innerText || "") + " " + (btn.getAttribute('aria-label') || ""))
    };
  });
}
"""

UNFOLLOW_JS = """
(handle) => {
  const cells = [...document.querySelectorAll('[data-testid="UserCell"]')];
  for (const c of cells) {
    if ((c.innerText || "").includes("@" + handle)) {
      const btn = c.querySelector('button');
      if (btn) { btn.click(); return true; }
    }
  }
  return false;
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


def chrome_running() -> bool:
    try:
        r = subprocess.run(["pgrep", "-f", "Google Chrome|google-chrome|chrome.exe"],
                           capture_output=True)
        return r.returncode == 0
    except FileNotFoundError:
        return False


def launch_chrome_debug() -> None:
    path = CHROME_PATHS.get(sys.platform)
    if not path:
        raise RuntimeError("unsupported platform for auto-launch; start Chrome "
                           f"yourself with --remote-debugging-port=9222")
    subprocess.Popen([path, "--remote-debugging-port=9222"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class CdpError(RuntimeError):
    pass


async def connect_cdp(url: str = CDP_URL):
    from playwright.async_api import async_playwright

    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(url, timeout=5000)
    except Exception as exc:
        await pw.stop()
        raise CdpError(
            f"cannot connect to Chrome at {url}.\n"
            "Quit Chrome fully, then re-run — this tool will relaunch it with the "
            "debug port, or start it yourself with:\n"
            f"  \"{CHROME_PATHS.get(sys.platform, 'google-chrome')}\" "
            "--remote-debugging-port=9222"
        ) from exc
    return pw, browser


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
                "twid": vals.get("twid", "")}
    finally:
        await pw.stop()


class PilotEngine:
    """Drives the real X web UI in the user's Chrome over CDP."""

    def __init__(self, cdp_url: str = CDP_URL):
        self.cdp_url = cdp_url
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
        await page.goto("https://x.com/following", wait_until="domcontentloaded")
        try:
            await page.wait_for_selector('[data-testid="UserCell"]', timeout=30_000)
        except PWTimeout as exc:
            await page.close()
            await pw.stop()
            raise CdpError(
                "opened x.com/following but the list never loaded — is this "
                "browser logged in to X?"
            ) from exc
        self.page = page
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
        if not info.get("handle"):
            await self.page.goto("https://x.com/home", wait_until="domcontentloaded")
            await asyncio.sleep(2)
            info = await self.page.evaluate(WHOAMI_JS)
        return {
            "id": info.get("handle") or "you",
            "screen_name": info.get("handle") or "",
            "name": info.get("name") or "",
        }

    async def fetch_following(self, progress: ProgressCb | None = None,
                              on_batch=None) -> list[dict]:
        await self.start()
        rows: dict[str, dict] = {}
        stale = 0
        while stale < 5:
            visible = await self.page.evaluate(EXTRACT_ROWS_JS)
            batch: list[dict] = []
            for r in visible:
                h = r.get("handle")
                if h and h not in rows:
                    row = {
                        "id": h,
                        "screen_name": h,
                        "name": r.get("name", ""),
                        "description": r.get("bio", ""),
                        "followers_count": 0,
                        "following_count": 0,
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
            if stale >= 5:
                break
            await self.page.evaluate("window.scrollBy(0, window.innerHeight * 2)")
            await asyncio.sleep(1.2)
        return list(rows.values())

    async def unfollow(self, user: dict) -> None:
        await self.start()
        handle = user["screen_name"]
        ok = await self.page.evaluate(UNFOLLOW_JS, handle)
        scrolls = 0
        while not ok and scrolls < 60:
            await self.page.evaluate("window.scrollBy(0, window.innerHeight)")
            await asyncio.sleep(0.8)
            scrolls += 1
            ok = await self.page.evaluate(UNFOLLOW_JS, handle)
        if not ok:
            raise RuntimeError(f"@{handle} not found in the following list")
        await asyncio.sleep(1.5)
