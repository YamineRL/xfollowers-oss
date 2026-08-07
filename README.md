# XFollowers

Back up your X (Twitter) follower list and see exactly who unfollowed you between
syncs. Keyboard-driven TUI, local SQLite + JSON backups, no API key needed — it
works against your real logged-in session via cookies.

Forked from [XFollowing](https://github.com/YamineRL/xfollowing-oss), which does
the opposite job (batch-unfollowing the people *you* follow).

## What it does

Run `xfollowers sync` whenever you like. Each sync:

1. walks your full follower list,
2. writes a timestamped JSON backup of it,
3. diffs it against the previous state, and
4. tells you who's new and who left — with the bio and how long they'd followed you.

Nothing is ever deleted from the local DB. Someone who unfollows you stays on
record forever, with the date they arrived and the date they left.

## Features

- **Follower backups.** One `snapshots/followers-<timestamp>.json` per sync, never
  rewritten. Portable, diffable, and independent of the SQLite DB.
- **Unfollower detection.** A dedicated view listing everyone who left, newest first.
- **Mutual detection.** Shows whether you follow each follower back, so you can find
  the accounts you follow who never followed you.
- **Boomerang tracking.** If someone leaves and comes back, it counts.
- **Search** across handle, name, and bio; sort by recency, age, follower count, or handle.
- **Optional actions.** Queue an unfollow, a block, or a "remove follower", then let
  it work through the queue with random delays and a daily cap.
- **Human-readable log** (`followers_log.md`) of every gain, loss, and action.

### Why it won't cry wolf

The hard part of a follower tracker isn't the diff, it's *not lying to you* when the
fetch goes wrong. A truncated page looks exactly like a thousand people unfollowing
at once. Three guards:

- **Completeness check.** If the walk is cut short — network error, rate limit — the
  sync is marked partial and **no** unfollowers are recorded that round. The backup
  is still written, flagged `"complete": false`.
- **Quality Filter detection.** X can silently hide part of your follower list. When
  that happens the sync is treated as partial rather than reporting the hidden
  accounts as losses.
- **Mass-loss guard.** If a sync claims more than 25% of your known followers vanished
  at once, it refuses to record it and asks you to confirm. Override with `--force`,
  or tune it: `max_loss_ratio` in the settings table.

## Install

Requires Python 3.11+.

```bash
uv tool install git+https://github.com/YamineRL/xfollowers-oss.git
```

or with pipx:

```bash
pipx install git+https://github.com/YamineRL/xfollowers-oss.git
```

Running from source? Clone, `uv sync`, and prefix every command with `uv run`.

## Setup

You need two cookies from a browser logged into X: `auth_token` and `ct0`.

**Easy way — read them from your browser:**

```bash
uv run xfollowers setup --browser
```

This connects to your browser over its debug port, reads the X cookies, and verifies
the session. Brave, Chrome, Chromium, and Edge are auto-detected in that order; point
it somewhere specific with `--browser-path`.

The browser must be started with the debug port open, and one that is **already
running ignores the flag** — so quit it completely first (Cmd-Q, not just closing the
window), then re-run. Or start it yourself:

```bash
"/Applications/Brave Browser.app/Contents/MacOS/Brave Browser" --remote-debugging-port=9222
```

Make sure you're logged into x.com in that window.

**Manual way:**

1. Log in to https://x.com in your browser.
2. DevTools → **Application** (Chrome) or **Storage** (Firefox) → **Cookies** → `https://x.com`.
3. Copy `auth_token` and `ct0`.
4. Run `uv run xfollowers setup` and paste both when prompted (input is hidden).

Then take your first backup:

```bash
uv run xfollowers sync
```

The first sync has nothing to compare against, so everyone counts as new. The
*second* one is where unfollowers start showing up.

Want to learn the TUI without touching your account first?

```bash
uv run xfollowers run --demo
```

## Usage

```bash
uv run xfollowers                # open the TUI (syncs on first run)
uv run xfollowers sync           # fetch followers, back up, print the diff
uv run xfollowers sync --pilot   # sync by scrolling the page in your browser
uv run xfollowers sync --force   # record losses even if the mass-loss guard trips
uv run xfollowers lost           # list everyone who unfollowed you
uv run xfollowers history        # every past sync with its gains/losses
uv run xfollowers backups        # list JSON backups
uv run xfollowers backups --diff # diff the two most recent backups
uv run xfollowers export -o followers.csv   # CSV export
uv run xfollowers stats          # counters, last sync, settings
uv run xfollowers setup          # (re)enter cookies
uv run xfollowers setup --browser --browser-path /path/to/browser  # pick the browser
uv run xfollowers run --demo     # safe practice run
```

### Keybindings

| Key | Action |
|-----|--------|
| `r` | Sync your follower list from X |
| `v` | Cycle view: followers → new → unfollowed you → mutuals → not followed back → queued → acted on |
| `o` | Cycle sort: recent / oldest / follower count / handle |
| `/` | Focus search (esc clears and returns to the table) |
| `u` | Queue an unfollow (only if you follow them) |
| `b` | Queue a block |
| `m` | Queue a "remove follower" (soft-block: they stop following, aren't told, aren't left blocked) |
| `n` | Un-queue the highlighted account |
| `s` | Start / pause working through the queue |
| `c` | Set the daily action cap |
| `d` | Set the delay range (seconds, `min max`) |
| `q` | Quit |

Queued actions do nothing until you press `s`. Syncing is always read-only.

## Two engines: API vs. pilot

| | **API mode** (default) | **Pilot mode** (`--pilot`) |
|---|---|---|
| How | Calls X directly using your saved cookies | Reads `x.com/<you>/followers` in your real browser window |
| Needs | `cookies.json` from `setup` | A Chromium-family browser with a debug port |
| Speed | Faster, headless | Slower (has to scroll the page) |
| Data | Full profiles, numeric ids, follower counts | Handle, name, bio only |
| Robustness | Can be blocked by Cloudflare on some networks | Can break if X changes its markup |
| Best for | Everything, when it isn't blocked | When the API is blocked, or you'd rather not export cookies |

Pilot mode is **read-only** — it only ever scrolls and reads. Actions always go
through the API, so an account first seen in pilot mode needs one API sync before
it can be actioned (it has no numeric id yet).

Two things to know about pilot syncs:

- It stops after 5 scrolls that surface no new rows. On a long list that X is
  lazy-loading slowly, a sync can end early — which is exactly what the guards in
  [Why it won't cry wolf](#why-it-wont-cry-wolf) are for. A short fetch is never
  recorded as people unfollowing you.
- Rows are keyed by handle rather than numeric id, so if someone changes their
  handle between syncs they look like one departure and one arrival.

## Files

| File | Purpose |
|------|---------|
| `cookies.json` | Your X session cookies (**never commit**) |
| `xfollowers.db` | SQLite: followers, sync history, events, settings |
| `snapshots/` | Timestamped JSON backups, one per sync |
| `followers_log.md` | Human-readable log of gains, losses, and actions |

All are gitignored. They land in whatever directory you run the command from, so
pick one and stick with it — that's where your history lives.

## Troubleshooting

### `cannot connect to <browser> at http://127.0.0.1:9222`

The browser has to be started *with* the debug port, and one that is already
running silently ignores the flag. Quit it completely — Cmd-Q, closing the window
is not enough — then re-run; the tool relaunches it for you.

If it is already running with the port open and you still see this, it may simply
be slow to attach: a window with dozens of tabs takes a while. The tool waits 30s.
Check the port is live:

```bash
curl -s http://127.0.0.1:9222/json/version
```

### `verification failed: blocked by Cloudflare ...`

x.com sits behind Cloudflare, which fingerprints clients by far more than their
User-Agent. On some networks and sessions the request is blocked before it ever
reaches X's API. **This does not mean your cookies are wrong.**

Use pilot mode, which reads the page inside your real browser and is unaffected:

```bash
uv run xfollowers sync --pilot
uv run xfollowers run --pilot
```

`setup --browser` detects this case, saves your handle from the browser, and points
you at the same thing.

### `cannot identify your account`

Your user id is read from the `twid` cookie. If a session doesn't set it, run plain
`uv run xfollowers setup` and type your @handle when prompted.

### No browser found

Auto-detection covers Brave, Chrome, Chromium and Edge. Anything else, name it:

```bash
uv run xfollowers setup --browser --browser-path "/path/to/browser"
```

## Safety

Syncing is read-only and safe to run often, though every sync walks your whole
follower list, so once or twice a day is plenty. If you use the action queue:

- **Keep the daily cap low.** The TUI refuses a cap above 400/day. Start at 50–150.
- **Keep the delays real.** The default 15–45s between actions mimics human pacing.
- **If you get rate-limited, stop.** The tool auto-pauses on rate-limit or auth
  errors. Wait hours, not minutes, before resuming.
- Blocking and removing are visible to the other person in different ways. A block
  is permanent and obvious; a "remove follower" is silent but they can re-follow.

Mass actions can trip X's automation detection and get your account limited. **You
are responsible for how you use this.**

## How it works

- `twikit` talks to X using your saved cookies (no app registration needed). twikit is
  unmaintained and X changed things it relied on; `xfollowers/twikit_shim.py` patches
  around them at runtime (transaction-id scraping, brittle user-field parsing) and
  keeps the raw payload so we can read the `following` flag for mutual detection.
- Pagination stops on X's terminal cursor rather than on an empty page, and dedupes
  by id, so a repeated page can't inflate or hang the walk.
- All the "did they really unfollow me?" logic lives in `xfollowers/sync.py`, so the
  CLI and TUI can't disagree about it.

## Dev

```bash
uv run python -m xfollowers stats
uv run xfollowers run --demo     # TUI development without live credentials
```

## License

GPL-3.0 — see [LICENSE](LICENSE). Free to use and modify; distributed copies and
modifications must stay under the same license.

---

Not affiliated with X Corp. Use at your own risk; automating your account may
violate X's terms of service.
