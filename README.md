# XFollowing

Batch-unfollow tool for X (Twitter) with a keyboard-driven TUI. It works against
your real logged-in session via cookies, paces itself with random delays, enforces
a daily cap, and writes a human-readable log of every account and bio it touches.

> **Read the safety note at the bottom before unfollowing thousands of accounts.**

## Features

- TUI table of everyone you follow: handle, name, follower count, bio preview, status.
- Side panel showing the full bio of the highlighted account.
- Auto-run mode: unfollows one account at a time with a random delay between each.
- **Unfollow-by-default workflow:** every fetched account starts queued to unfollow;
  you mark the ones you want to keep (`x`), then let it run.
- Manual controls: unfollow / keep / un-keep the highlighted row.
- **Daily cap** you set (hard-stops the run when reached).
- **Search** across handle, name, and bio.
- View switcher: to unfollow / keeping / unfollowed.
- State persisted in SQLite (`xfollowing.db`) — safe to quit and resume.
- Human-readable log (`unfollow_log.md`) with every account + bio processed.

## Install

Requires Python 3.11+. Install straight from this repo:

```bash
uv tool install git+https://github.com/YamineRL/xfollowing-oss.git
```

or with pipx:

```bash
pipx install git+https://github.com/YamineRL/xfollowing-oss.git
```

Prefer running from source? Clone the repo, then `uv sync` and prefix every
`xfollow` command below with `uv run`.

## Setup

### 1. Save your session cookies

You need two cookies from a browser where you are logged into X: `auth_token` and `ct0`.

**Easy way — let the tool read them from Chrome:**

```bash
uv run xfollow setup --browser
```

This connects to Chrome over its debug port, reads the X cookies, and verifies the
session. If Chrome isn't running with a debug port, the tool relaunches it for you
(or start it yourself: `"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
--remote-debugging-port=9222`). Make sure you're logged into x.com in that window.

**Manual way:**

1. Log in to https://x.com in Chrome/Firefox.
2. Open DevTools → **Application** (Chrome) or **Storage** (Firefox) → **Cookies** → `https://x.com`.
3. Copy the values of `auth_token` and `ct0`.
4. Run:

```bash
uv run xfollow setup
```

Paste both values when prompted (input is hidden). The tool saves them to `cookies.json`
(chmod 600), verifies the session, and prints the account it authenticated as.

### 2. Try it safely in demo mode first

```bash
uv run xfollow run --demo
```

This loads 250 fake accounts and lets you learn every keybinding with **no real
unfollows**. Great way to get comfortable before pointing it at your account.

## Two engines: API vs. pilot

XFollowing can unfollow in two ways. Same TUI, same log, same daily cap.

| | **API mode** (default) | **Pilot mode** (`--pilot`) |
|---|---|---|
| How | Calls X directly using your saved cookies | Drives your real Chrome window and clicks Unfollow |
| Needs | `cookies.json` from `setup` | Chrome running with a debug port (`setup --browser`) |
| Speed | Faster, headless | Slower (has to scroll & click in the page) |
| Robustness | Stable API | Can break if X changes its markup |
| Best for | Large batches | When you'd rather not export cookies, or API is limited |

Start Chrome with a debug port once, then either engine works:

```bash
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --remote-debugging-port=9222
```

## Usage

```bash
uv run xfollow               # open the TUI in API mode (fetches list on first run)
uv run xfollow run --pilot   # open the TUI in pilot mode (drives Chrome)
uv run xfollow setup         # (re)enter cookies manually
uv run xfollow setup --browser   # read cookies from Chrome automatically
uv run xfollow fetch         # re-sync the following list (API mode)
uv run xfollow fetch --pilot # re-sync by scrolling the page in Chrome
uv run xfollow stats         # print counters, today's usage, and settings
uv run xfollow run --demo    # safe practice run, no real unfollows
```

The TUI auto-fetches your following list the first time it runs against an empty DB.
Use `r` inside the TUI to re-fetch later.

### Keybindings

| Key | Action |
|-----|--------|
| `s` | Start / pause the auto-run |
| `u` | Unfollow the highlighted account |
| `x` | Keep the highlighted account (stays followed, out of the queue) |
| `a` | Un-keep (put them back in the unfollow queue) |
| `r` | Fetch / refresh your following list from X |
| `v` | Cycle view: to unfollow → keeping → unfollowed |
| `c` | Set the daily cap |
| `d` | Set the delay range (seconds, `min max`) |
| `/` | Focus search (esc clears and returns to the table) |
| `q` | Quit |

## Files

| File | Purpose |
|------|---------|
| `cookies.json` | Your X session cookies (**never commit**) |
| `xfollowing.db` | SQLite state: accounts, statuses, daily counters |
| `unfollow_log.md` | Human-readable log of every action + bios |

All three are gitignored.

## Safety

Mass unfollowing can trip X's automation/spam detection and get the account
temporarily limited or locked. This tool is deliberately conservative, but **you are
responsible for how you use it.** Guidance:

- **Keep the daily cap low.** The TUI refuses to set a cap above 400/day. Start at
  50–150/day and spread the work over days, not hours.
- **Keep the delays real.** The default 15–45s between unfollows mimics human pacing.
  Don't drop it to 1s just to go faster.
- **If you get rate-limited, stop.** The tool auto-pauses on X rate-limit or auth
  errors. Wait a while (hours) before resuming.
- The tool pauses automatically when it hits your daily cap, when the queue empties,
  or after repeated errors.

The pacing defaults are stored in `xfollowing.db` and can be changed live with `c`
and `d` in the TUI.

## How it works

- `twikit` talks to X using your saved cookies (no app registration / API key needed).
  Note: twikit is unmaintained and X changed three things it relied on; `xfollow/twikit_shim.py`
  patches around them at runtime (transaction-id scraping, the removed v1.1 settings
  endpoint, and brittle user-field parsing).
- Your following list is cached locally so you can browse, search, mark keeps, and resume
  without hammering X.
- Unfollows go through X one at a time; each success is recorded in SQLite and the log.
- On a re-fetch, accounts no longer in your following list are marked done so the
  queue stays accurate.

## Dev

```bash
uv run python -m xfollow.cli stats   # run subcommands directly
```

The demo mode (`--demo`) is also handy for TUI development without live credentials.

## License

GPL-3.0 — see [LICENSE](LICENSE). Free to use and modify; distributed copies
and modifications must stay under the same license.

---

Not affiliated with X Corp. Use at your own risk; automating your account may
violate X's terms of service.
