"""
Atlas — one page that shows what is running, what it is working on, and what
waits for you, so a pile of sessions never has to be scrolled through.

The page runs at http://127.0.0.1:8897/ and reads the OpenCode server through a
local proxy, so the browser keeps one origin and the server password never
reaches the page.

Life cycle
    The board lives only while an Atlas window is open. The page sends a request
    every three seconds; when they stop, the board exits after 90 seconds, so it
    holds no memory while nobody looks at it. `--ensure` starts it only when an
    Atlas window exists and the board is not answering, which is what the login
    task and the Atlas shortcut call.

Servers
    /servers reports every entry in servers.json with its state, and
    /servers/start, /servers/stop and /servers/ensure act on one entry through
    servers.py. The panel in the page and the logon task therefore share one
    registry.

    python board.py                 serve on 127.0.0.1:8897 until idle
    python board.py --ensure        start only if an Atlas window needs it
    python board.py --once          print the server health and exit
"""

import argparse
import base64
import json
import os
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import servers

HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "atlas.log")
STATE = os.environ.get("ATLAS_STATE") or os.path.join(os.path.expanduser("~"), ".local", "state", "opencode", "service.json")
FALLBACK = os.path.join(os.path.expanduser("~"), ".config", "opencode", "service.json")
TARGET = "http://127.0.0.1:28894"
UPSTREAM_TIMEOUT = 12
STARTED = time.time()

_lock = threading.Lock()
_health = {"up": None, "since": None, "error": "", "checked": 0}
_touch = {"at": time.time()}
_restart_at = 0.0
_git_cache = {}


def log(line):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    text = "%s %s\n" % (stamp, line)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 1_000_000:
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(text)
    except OSError:
        pass


def credentials():
    """Read the running server's URL and password. The state file names the live
    service; the config file is the fallback for a cold start."""
    for path in (STATE, FALLBACK):
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        password = data.get("password", "")
        url = data.get("url") or TARGET
        if password:
            return url, "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
    return TARGET, ""


def upstream_health(timeout=4):
    url, auth = credentials()
    request = urllib.request.Request(
        url + "/api/session?limit=1",
        headers={"Authorization": auth, "accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(64)
        return True, ""
    except urllib.error.HTTPError:
        # Any answer, even an error page, means the server is listening.
        return True, ""
    except Exception as error:
        return False, str(error)[:200]


def set_health(up, error=""):
    with _lock:
        if _health["up"] != up:
            _health["since"] = time.time()
            log("upstream %s %s" % ("up" if up else "down", error))
        _health["up"] = up
        _health["error"] = error
        _health["checked"] = time.time()


def health():
    with _lock:
        return dict(_health)


def touch():
    with _lock:
        _touch["at"] = time.time()


def idle_seconds():
    with _lock:
        return time.time() - _touch["at"]


def restart_server():
    """Restart the OpenCode background server. Returns (ok, message)."""
    global _restart_at
    with _lock:
        if time.time() - _restart_at < 20:
            return False, "a restart was asked for a moment ago"
        _restart_at = time.time()
    log("restart: opencode service restart")
    try:
        done = subprocess.run(
            ["opencode", "service", "restart"],
            capture_output=True, text=True, timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError:
        return False, "the opencode command was not found"
    except subprocess.TimeoutExpired:
        return False, "the restart did not finish in 120 seconds"
    if done.returncode != 0:
        message = (done.stderr or done.stdout or "").strip()[:300]
        log("restart failed rc=%s %s" % (done.returncode, message))
        return False, message or "the restart failed"
    for _ in range(30):
        up, _error = upstream_health(timeout=2)
        set_health(up)
        if up:
            return True, "the server is back"
        time.sleep(1)
    return False, "the restart ran but the server did not answer"


def start_upstream_from_registry():
    """Start the OpenCode server through the one registry that also feeds the
    server pills and the one-minute ensure task. Falls back to a direct service
    restart when the registry has no entry for it."""
    try:
        entry = servers.entry_for("opencode")
        result = servers.start(entry)
        return bool(result.get("ok")), result.get("message", "")
    except Exception:
        return restart_server()


def watchdog(idle):
    """Poll the server while a page is open, and stop the board when the page
    goes quiet. Restarts the OpenCode server only if it stays down a minute."""
    down_since = None
    while True:
        time.sleep(5)

        if idle_seconds() > idle:
            log("idle for %ds, the board is stopping" % int(idle_seconds()))
            os._exit(0)

        if idle_seconds() > 30:
            # No page is watching. Do not spend requests on the server.
            down_since = None
            continue

        up, error = upstream_health()
        set_health(up, error)
        if up:
            down_since = None
        elif down_since is None:
            down_since = time.time()
        elif time.time() - down_since > 60:
            log("watchdog: server down for a minute, starting it")
            ok, message = start_upstream_from_registry()
            log("watchdog: %s %s" % ("started" if ok else "could not start", message))
            down_since = time.time()


def inspect_dirs(dirs):
    """What a folder is doing: whether it exists, its git branch and last commit.
    Read from files, not from a git process, so a poll of thirty folders is cheap."""
    out = {}
    now = time.time()
    for folder in dirs[:80]:
        if not isinstance(folder, str) or not folder:
            continue
        hit = _git_cache.get(folder)
        if hit and now - hit["at"] < 60:
            out[folder] = hit["info"]
            continue
        info = {"exists": os.path.isdir(folder), "branch": "", "subject": "", "at": 0}
        try:
            dot = os.path.join(folder, ".git")
            gitdir = dot
            if os.path.isfile(dot):
                with open(dot, encoding="utf-8", errors="replace") as handle:
                    first = handle.readline().strip()
                if first.lower().startswith("gitdir:"):
                    gitdir = first.split(":", 1)[1].strip()
                    if not os.path.isabs(gitdir):
                        gitdir = os.path.join(folder, gitdir)
            if os.path.isdir(gitdir):
                head = os.path.join(gitdir, "HEAD")
                if os.path.isfile(head):
                    with open(head, encoding="utf-8", errors="replace") as handle:
                        text = handle.readline().strip()
                    if text.startswith("ref:"):
                        info["branch"] = text.split("/")[-1]
                    else:
                        info["branch"] = text[:7]
                log_path = os.path.join(gitdir, "logs", "HEAD")
                if os.path.isfile(log_path):
                    with open(log_path, encoding="utf-8", errors="replace") as handle:
                        lines = handle.readlines()[-40:]
                    for line in reversed(lines):
                        parts = line.rstrip("\n").split("\t", 1)
                        if len(parts) != 2 or not parts[1].startswith("commit"):
                            continue
                        bits = parts[0].split()
                        if len(bits) >= 5:
                            try:
                                info["at"] = int(bits[-2]) * 1000
                            except ValueError:
                                pass
                        info["subject"] = parts[1][len("commit"):].strip(": ")[:90]
                        break
        except OSError:
            pass
        _git_cache[folder] = {"at": now, "info": info}
        out[folder] = info
    return out


TOPICS = os.environ.get("ATLAS_TOPICS") or os.path.join(HERE, "topics.json")
LAUNCHERS = os.environ.get("ATLAS_LAUNCHERS") or os.path.join(HERE, "launchers.json")


def set_topic(folder, topic):
    """Write a manual topic for one folder into topics.json.

    The rules stay the default; this map beats them, so a workspace can be moved
    by hand and stay where it is put. An empty topic removes the entry."""
    folder = (folder or "").strip()
    topic = (topic or "").strip()
    if not folder:
        return False, "no folder given"
    if len(topic) > 40:
        return False, "that topic name is too long"

    try:
        with open(TOPICS, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {"fallback": "Other", "topics": []}

    folders = data.get("folders")
    if not isinstance(folders, dict):
        folders = {}
    if topic:
        folders[folder] = topic
    else:
        # Drop any spelling of the same path, since Windows paths vary in case.
        for key in [k for k in folders if k.lower() == folder.lower()]:
            folders.pop(key, None)
    data["folders"] = folders

    try:
        with open(TOPICS, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
    except OSError as error:
        return False, str(error)[:200]

    log("topic: %s -> %s" % (folder, topic or "(rules)"))
    return True, topic or "rules"


def load_launchers():
    """Everything the page can start: a site, a program, a folder, a session, or
    a server from servers.json. One registry, so the panel and the file agree."""
    try:
        with open(LAUNCHERS, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    entries = data.get("launchers") if isinstance(data, dict) else data
    out = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        entry_id = str(entry.get("id") or "").strip()
        target = str(entry.get("target") or "").strip()
        kind = str(entry.get("kind") or "").strip()
        if not entry_id or not target or kind not in ("url", "app", "folder", "session", "server"):
            continue
        item = {
            "id": entry_id,
            "name": entry.get("name") or entry_id,
            "kind": kind,
            "group": entry.get("group") or "Other",
            "target": target,
        }
        if kind in ("app", "folder", "session"):
            item["exists"] = os.path.isdir(target) if kind != "app" else os.path.isfile(target)
        out.append(item)
    return out


def run_launcher(entry):
    """Do one launch. Returns (ok, message, url)."""
    kind = entry["kind"]
    target = entry["target"]

    if kind == "url":
        import webbrowser
        webbrowser.open(target)
        return True, "opened", target

    if kind == "folder":
        if not os.path.isdir(target):
            return False, "that folder is gone", ""
        os.startfile(target)
        return True, "opened", ""

    if kind == "app":
        if not os.path.isfile(target):
            return False, "that program is not where the registry says", ""
        subprocess.Popen([target], cwd=os.path.dirname(target),
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        return True, "started", ""

    if kind == "server":
        found = servers.entry_for(target)
        result = servers.start(found)
        return bool(result.get("ok")), result.get("message", ""), ""

    if kind == "session":
        if not os.path.isdir(target):
            return False, "that folder is gone", ""
        url, auth = credentials()
        body = json.dumps({"title": os.path.basename(target) or target,
                           "location": {"directory": target}}).encode()
        request = urllib.request.Request(url + "/api/session", data=body, method="POST",
                                         headers={"Authorization": auth,
                                                  "content-type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                session = json.load(response)["data"]
        except Exception as error:
            return False, "the session was not created: %s" % str(error)[:120], ""
        key = base64.b64encode(url.encode()).decode().rstrip("=")
        return True, "session opened", url + "/server/" + key + "/session/" + session["id"]

    return False, "unknown kind", ""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "atlas"

    def log_message(self, *args):
        pass

    def do_GET(self):
        touch()
        try:
            if self.path == "/health":
                # Probe live: this endpoint is what the login script and the page
                # use to decide whether the server is there.
                up, error = upstream_health(timeout=3)
                set_health(up, error)
                snapshot = health()
                snapshot["board"] = round(time.time() - STARTED)
                snapshot["idle"] = round(idle_seconds())
                self.reply(200, json.dumps(snapshot).encode(), "application/json")
                return
            if self.path.startswith("/api/"):
                self.proxy()
                return
            if self.path.startswith("/servers/status"):
                self.status()
                return
            if self.path == "/launch":
                self.reply(200, json.dumps({"data": load_launchers()}).encode(), "application/json")
                return
            self.static()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log("GET %s failed\n%s" % (self.path, traceback.format_exc()[-800:]))
            try:
                self.reply(500, b'{"error":"the board failed on that request"}', "application/json")
            except Exception:
                pass

    def do_POST(self):
        touch()
        # A custom header keeps a form on another site from reaching these.
        if self.headers.get("x-atlas") != "1":
            self.reply(403, b'{"error":"forbidden"}', "application/json")
            return

        length = int(self.headers.get("content-length") or 0)
        payload = self.rfile.read(length) if length else b""

        if self.path == "/local/inspect":
            try:
                body = json.loads(payload or b"{}")
            except ValueError:
                body = {}
            dirs = body.get("dirs") or []
            self.reply(200, json.dumps({"data": inspect_dirs(dirs)}).encode(), "application/json")
            return

        if self.path == "/local/topic":
            try:
                body = json.loads(payload or b"{}")
            except ValueError:
                body = {}
            ok, message = set_topic(body.get("dir"), body.get("topic"))
            self.reply(200 if ok else 400, json.dumps({"ok": ok, "message": message}).encode(), "application/json")
            return

        if self.path == "/control/restart-server":
            ok, message = restart_server()
            self.reply(200 if ok else 503, json.dumps({"ok": ok, "message": message}).encode(), "application/json")
            return

        if self.path == "/control/restart-board":
            log("restart: board")
            self.reply(200, b'{"ok":true,"message":"the board is restarting"}', "application/json")
            threading.Timer(0.4, relaunch).start()
            return

        if self.path == "/launch/run":
            try:
                body = json.loads(payload or b"{}")
            except ValueError:
                body = {}
            wanted = str(body.get("id") or "").strip()
            entry = next((e for e in load_launchers() if e["id"] == wanted), None)
            if not entry:
                self.reply(404, json.dumps({"ok": False, "message": "no such launcher"}).encode(), "application/json")
                return
            try:
                ok, message, url = run_launcher(entry)
            except Exception:
                log("launch %s failed\n%s" % (wanted, traceback.format_exc()[-600:]))
                self.reply(500, json.dumps({"ok": False, "message": "the launch failed"}).encode(), "application/json")
                return
            log("launch: %s %s" % (wanted, message))
            self.reply(200 if ok else 503,
                       json.dumps({"ok": ok, "message": message, "url": url}).encode(), "application/json")
            return

        if self.path == "/servers/start":
            self.act(payload, servers.start)
            return

        if self.path == "/servers/stop":
            self.act(payload, servers.stop)
            return

        if self.path == "/servers/ensure":
            try:
                self.reply(200, json.dumps(servers.ensure()).encode(), "application/json")
            except ValueError as error:
                self.reply(400, json.dumps({"ok": False, "message": str(error)}).encode(), "application/json")
            return

        self.reply(404, b'{"error":"unknown control"}', "application/json")

    def status(self):
        try:
            body = json.dumps(servers.snapshot())
        except ValueError as error:
            body = json.dumps({
                "checked": time.time(), "servers": [],
                "problems": [{"kind": "registry", "text": str(error)}],
            })
        self.reply(200, body.encode(), "application/json")

    def act(self, payload, action):
        """Run a start or stop for the id named in the request body."""
        try:
            body = json.loads(payload or b"{}")
        except ValueError:
            body = {}
        server_id = str(body.get("id") or "").strip()
        try:
            entry = servers.entry_for(server_id)
        except (LookupError, ValueError) as error:
            self.reply(400, json.dumps({"ok": False, "message": str(error)}).encode(), "application/json")
            return
        except Exception:
            log("servers: %s hit a registry problem\n%s" % (server_id, traceback.format_exc()[-600:]))
            self.reply(500, json.dumps({"ok": False, "message": "the registry could not be read"}).encode(), "application/json")
            return
        try:
            result = action(entry)
        except Exception:
            log("servers: %s %s failed\n%s" % (action.__name__, server_id, traceback.format_exc()[-800:]))
            self.reply(500, json.dumps({"ok": False, "message": "the action failed"}).encode(), "application/json")
            return
        self.reply(200 if result.get("ok") else 503, json.dumps(result).encode(), "application/json")

    def static(self):
        name = "index.html" if self.path in ("/", "") else self.path.lstrip("/").split("?")[0]
        path = TOPICS if name == "topics.json" else os.path.join(HERE, name)
        allowed = path == TOPICS or os.path.abspath(path).startswith(HERE)
        if not allowed or not os.path.isfile(path):
            self.reply(404, b"not found", "text/plain")
            return
        with open(path, "rb") as handle:
            body = handle.read()
        self.reply(200, body, kind_of(name))

    def proxy(self):
        url, auth = credentials()
        last = "no attempt"
        for attempt in range(2):
            request = urllib.request.Request(
                url + self.path,
                headers={"Authorization": auth, "accept": "application/json"},
            )
            try:
                with urllib.request.urlopen(request, timeout=UPSTREAM_TIMEOUT) as upstream:
                    body = upstream.read()
                    set_health(True)
                    self.reply(upstream.status, body, "application/json")
                    return
            except urllib.error.HTTPError as error:
                set_health(True)
                self.reply(error.code, error.read(), "application/json")
                return
            except Exception as error:
                last = str(error)[:200]
                set_health(False, last)
                if attempt == 0:
                    time.sleep(0.4)
        self.reply(
            502,
            json.dumps({"error": "the OpenCode server did not answer", "detail": last}).encode(),
            "application/json",
        )

    def reply(self, status, body, kind):
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(body)


KINDS = {
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
}


def kind_of(name):
    return KINDS.get(os.path.splitext(name)[1].lower(), "application/octet-stream")


def windowless_python():
    python = sys.executable
    if python.lower().endswith("python.exe"):
        candidate = python[: -len("python.exe")] + "pythonw.exe"
        if os.path.exists(candidate):
            return candidate
    return python


def relaunch():
    """Replace this process with a fresh one, so a code change takes effect."""
    touch()
    subprocess.Popen(
        [windowless_python(), os.path.abspath(__file__)],
        cwd=HERE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0),
        close_fds=True,
    )
    os._exit(0)


def answering(port):
    request = urllib.request.Request("http://127.0.0.1:%d/health" % port)
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status == 200
    except Exception:
        return False


def atlas_window_open():
    """True when a Chrome window is pointed at the board. That is the only thing
    that justifies a running board."""
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        "Where-Object { $_.CommandLine -like '*127.0.0.1:8897*' } | "
        "Measure-Object | Select-Object -ExpandProperty Count"
    )
    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return int((done.stdout or "0").strip() or 0) > 0
    except Exception:
        return False


def ensure(port, idle):
    """Keep what an open Atlas window needs: the board itself, and every server
    in servers.json marked auto. With no Atlas window open, nothing is started."""
    if not atlas_window_open():
        log("ensure: no Atlas window, nothing started")
        return 0

    if answering(port):
        log("ensure: board is up")
    else:
        log("ensure: an Atlas window is open with no board, starting one")
        subprocess.Popen(
            [windowless_python(), os.path.abspath(__file__), "--port", str(port), "--idle", str(idle)],
            cwd=HERE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0),
            close_fds=True,
        )

    # The OpenCode server and the other auto entries are part of what Atlas
    # promises to keep up, so a window being open is enough to bring them back.
    try:
        result = servers.ensure()
        for row in result.get("data", []) if isinstance(result, dict) else []:
            if row.get("state") != "up":
                log("ensure: server %s %s %s" % (row.get("id"), row.get("state"), row.get("detail", "")))
    except Exception:
        log("ensure: servers could not be checked\n%s" % traceback.format_exc()[-400:])
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8897)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--idle", type=int, default=90, help="seconds without a page before the board exits")
    parser.add_argument("--ensure", action="store_true", help="start only if an Atlas window needs it")
    parser.add_argument("--once", action="store_true", help="print the server health and exit")
    args = parser.parse_args()

    if args.once:
        up, error = upstream_health()
        print(json.dumps({"up": up, "error": error}))
        return 0

    if args.ensure:
        return ensure(args.port, args.idle)

    if answering(args.port):
        log("another board already answers on %d, leaving it alone" % args.port)
        return 0

    log("board starting on %s:%d, idle exit after %ds" % (args.host, args.port, args.idle))
    threading.Thread(target=watchdog, args=(args.idle,), daemon=True).start()

    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print("atlas on http://%s:%d/" % (args.host, args.port), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    log("board stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())