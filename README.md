# Atlas

One page that shows what each session is doing, the task list of the work in
progress, and what waits for you. Sessions are grouped into a tree per project
folder, because the usual session list is too long to scan.

Open <http://127.0.0.1:8897/>. It starts at login in its own Chrome window.

## What it shows

One tree for each workspace folder. Inside each tree, in this order:

| Level | Content |
|---|---|
| Folder | the folder name, its full path, working count, needs-you count, session count |
| Session | title, state (`working`, `needs you`, `failed`), elapsed time, cost |
| Task | the newest `todowrite` list of that session, in progress first, done struck through |

Tree order: folders with something waiting on you first, then folders with work
running, then the rest by most recent activity. A session that needs you is
always at the top of its own folder.

The header shows sessions working, sessions needing you, today's cost and
today's tokens.

Sessions in a temp directory, and sessions named `te-side-*`, are hidden: those
are agent test runs, not work. A folder shows its live sessions plus six idle
ones; the rest are counted in a `+N more` line.

## How it is built

`board.py` serves `index.html` and proxies `/api/*` to the OpenCode server on
127.0.0.1:28894 with the password from `~/.local/state/opencode/service.json`
(`~/.config/opencode/service.json` is the fallback). The page therefore talks to
one origin and never sees the password.

The page polls every three seconds. It reads only; it never changes a session.

## Staying alive without staying resident

The board exists only while an Atlas window is open.

| Piece | Job |
|---|---|
| The page | sends a request every three seconds |
| `board.py` | exits 90 seconds after the last request, so it holds no memory while nobody looks |
| `--ensure` | starts the board only when an Atlas window is open and the board is not answering |
| "Atlas ensure" task | runs `ensure.vbs` every minute; the process exits at once when nothing is needed |
| `Atlas.vbs` in Startup | starts the board if needed, then opens the window |

So a closed window costs nothing, and an open window gets a board back within a
minute even after a crash, a sleep, or a restart of OpenCode.

## When the server is down

The page keeps the last good board in local storage and paints it with a banner
that says how old it is, instead of going blank. Three buttons sit in that banner:

- **Check again** polls at once.
- **Restart OpenCode** runs `opencode service restart` and waits for the server to answer.
- **Restart board** replaces the board process.

The board also retries every request once, watches the server every five seconds
while a page is open, and restarts the OpenCode server itself if it stays down a
full minute.

## Files

- `board.py` — proxy, static server, health, control, watchdog, idle exit.
- `index.html` — the board.
- `ensure.vbs` — the one-minute check that starts the board when it is needed.
- `Atlas.vbs` in the Startup folder — opens the window.
- `atlas.log` — what the board did; rotated at 1 MB.

## Run it by hand

```
python board.py                 serve on 127.0.0.1:8897 until idle
python board.py --idle 3600     keep it up for an hour after the page stops
python board.py --ensure        start it only if an Atlas window needs it
python board.py --once          print the OpenCode server health and exit
```