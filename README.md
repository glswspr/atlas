# Atlas

One page that shows what each session is doing, the task list of the work in
progress, and what waits for you. Sessions are grouped into a tree per project
folder, because the usual session list is too long to scan.

Open <http://127.0.0.1:8897/>. It starts at login in its own Chrome window.

## What it shows

Topics first, then the workspaces inside each topic:

| Level | Content |
|---|---|
| Server | one pill per entry in `servers.json`: dot, name, port, a reason when it is not up |
| Topic | Study, Games, Life, Code, Tools, Media — a heading with counts and a fold button |
| Folder | the folder name, its full path, working count, needs-you count, session count |
| Session | title, state (`working`, `needs you`, `failed`), elapsed time, cost, and a `▸ 3/5` task toggle |
| Task | the newest `todowrite` list of that session, in progress first, done struck through, open or closed by the toggle |

A server that is not up is the first thing on the page, because a dead link costs
more than a closed topic.

Order at every level: something waiting on you, then work running, then most
recent activity. A topic with nothing running starts folded, so the page opens on
what is actually moving; click its `+` to open it.

## The task list under a session

A session with a task list shows `▸ 3/5` beside its title. Press it to open the
list, press again to hide it. A working session starts open; a finished one
starts closed with one line saying what is in progress, or how many tasks are
still pending. The choice is remembered per session.

The list comes from the newest page of the session's messages, and from older
pages when a long session pushed its last `todowrite` out of that window. A
session whose update time has not changed is not asked again.

## Servers, including the OpenCode server itself

`servers.json` lists every local server Atlas keeps an eye on. It now includes
the OpenCode server at 127.0.0.1:28894, so it gets a pill with its port and its
state like any other entry, and can be started from the pill or from Launch.

```json
{ "id": "opencode", "name": "OpenCode", "port": 28894,
  "folder": "C:\\Users\\behro", "path": "/",
  "command": ["opencode", "service", "start"], "auto": true }
```

A program named on the PATH is resolved to its full path, and a launcher that
exits at once still counts as started if its port answers within the timeout,
which is what `opencode service start` does.

Three things bring the server back, all through this one entry: the watchdog in
the board after a minute down while a page is open, the one-minute ensure task
while an Atlas window is open, and the start action on its pill. An entry you
stop by hand stays stopped.

## Launching everything

**Launch** in the header, or press `/`, opens one panel that starts anything in
`launchers.json`:

| Kind | What it does |
|---|---|
| `url` | opens the page in the default browser |
| `app` | runs the program at `target` |
| `folder` | opens the folder in Explorer |
| `session` | creates an OpenCode session in that folder and opens it |
| `server` | starts the matching entry in `servers.json` |

Each entry is `{ id, name, kind, group, target }`; `group` is the heading it sits
under in the panel. The search box filters by name or group, Enter runs the first
match, Esc closes. Entries whose target is gone are shown dimmed rather than
hidden, so a broken path is visible instead of silent.

## Projects without sessions

The board asks the OpenCode server for every project it knows, not only the ones
with a session. A project whose sessions are all closed still gets a row, marked
`closed`, with one line that says where it got to: the last commit subject, the
branch, and how long ago. A folder with no repository says so instead.

Mail, temp and cache folders are left out; `ignore` in `topics.json` holds the
list. A project appears once its folder still exists.

## Topics

`topics.json` holds three things: `topics` (the rules), `ignore` (folders never
shown), and `folders` (manual moves). The first matching rule wins; a folder that
matches nothing takes `fallback`.

```json
{ "name": "Study", "match": ["Documents\\Uni Assignments"] }
```

`match` entries are case-insensitive fragments of the full folder path.

## Moving a workspace

Two ways, both saved to the `folders` map in `topics.json` and applied on the
next poll:

- drag the workspace header onto another topic heading;
- press the `⇄` beside the workspace name and pick the topic.

Choosing the topic it is already in changes nothing. `folders` beats the rules,
so a move survives a restart; deleting the entry there returns the workspace to
its rule.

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
| "Atlas ensure" task | runs `ensure.vbs` every minute: starts every auto server, then the board if an Atlas window needs it |
| `Atlas.vbs` in Startup | starts the auto servers and the board if needed, then opens the window |

So a closed window costs nothing, and an open window gets a board back within a
minute even after a crash, a sleep, or a restart of OpenCode.

## Servers

The panel above the board, and the one-minute task, read one file: `servers.json`.

```json
{ "python": "C:\\Python314\\pythonw.exe",
  "servers": [
    { "id": "farsi-posts", "name": "farsi-posts", "port": 8791,
      "folder": "C:\\Users\\behro\\Documents\\farsi-posts", "path": "/",
      "command": ["{python}", "-m", "http.server", "{port}", "--bind", "127.0.0.1", "--directory", "{folder}"],
      "auto": true }
  ] }
```

`{python}`, `{folder}` and `{port}` are filled in when the file is read, so one
entry survives a moved folder and a new interpreter. `path` is what an Open
button and the probe request; `auto` means the task starts it at login.
`self: true` marks the board, which reports itself as up and is never started or
stopped from the panel.

The panel shows one pill per entry: dot, name, port, and a reason when it is not
up. Green means the port answers HTTP; grey means nothing is there; amber means
something holds the port but does not answer. Click the name to open it, or to
start it when it is down. `stop` sits beside the name on every entry that has
something to stop.

Four states, because they need four different answers:

| State | Meaning | What the panel offers |
|---|---|---|
| `up` | the port answers HTTP | open |
| `down` | nothing on the port | start |
| `stuck` | the port accepts, nothing answers HTTP | stop, then start |
| `dead` | a process is alive but its port is free, or it failed three times | stop, or start again |

Three rules keep it from lying:

- A held port is never started twice. The entry reports who holds it, because a
  second server would exit without a word and show as down again.
- The state file (`servers.state.json`) records only processes this module
  started, so a server that was up before Atlas says `started outside Atlas`
  instead of pretending to be yours. Its `stop` still ends that process, and the
  log names the pid it ended.
- A server you stopped stays down: `stop` records the wish, the panel shows
  `stopped by you`, and the one-minute task skips it until you press start.
  Otherwise the task would undo every stop within a minute.

```
python servers.py --status      one line per server
python servers.py --ensure      start every auto server that is down
python servers.py --start study
python servers.py --stop study
```

Each server writes its own log under `logs/`, so a failure that only printed to a
window nobody saw is still readable. `logs/servers.log` holds the starts, the stops
and the failures. A port is asked for an HTTP answer at most every 25 seconds,
because every request lands in that server's log; a closed port is noticed at once.

## When the server is down

The page keeps the last good board in local storage and paints it with a banner
that says how old it is, instead of going blank. Three buttons sit in that banner:

- **Check again** polls at once.
- **Restart OpenCode** runs `opencode service restart` and waits for the server to answer.
- **Restart board** replaces the board process.

The board also retries every request once, watches the server every five seconds
while a page is open, and restarts the OpenCode server itself if it stays down a
full minute.

## Deploy

```
powershell -ExecutionPolicy Bypass -File install.ps1
powershell -ExecutionPolicy Bypass -File install.ps1 -Remove
```

It installs the startup entry, registers the one-minute task, and starts the
board. Each step prints `ok` or `FAIL`, so the result is visible without reading
logs. `-Port` and `-Python` change the defaults.

## Files

- `board.py` — proxy, static server, health, control, watchdog, idle exit.
- `servers.py` — the server registry: status, start, stop, ensure.
- `servers.json` — which servers exist, on which port, with which command.
- `index.html` — the board.
- `topics.json` — which workspace belongs to which topic.
- `launchers.json` — what the Launch panel can start.
- `servers.json` — the local servers, their ports and their start commands.
- `install.ps1` — deploys or removes the two Windows entries and starts the board.
- `launch.vbs` — the template for the startup entry; `__DIR__` becomes this folder.
- `ensure.vbs` — generated by `install.ps1`; the one-minute check.
- `test_board.py`, `test_servers.py` — the failure tests.
- `atlas.log`, `logs/` — what the board and the servers did; rotated at 1 MB.

## Run it by hand

```
python board.py                 serve on 127.0.0.1:8897 until idle
python board.py --idle 3600     keep it up for an hour after the page stops
python board.py --ensure        start it only if an Atlas window needs it
python board.py --once          print the OpenCode server health and exit
python servers.py --status      print every server and its state
```