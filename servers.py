"""
Atlas servers — the small local HTTP servers this machine runs, in one registry.

A server that dies with the shell that started it, or that silently exits because
another process already holds its port, is the same failure twice: nothing knows
which servers should be running. This module is that knower.

    servers.json            one entry per server: name, port, folder, command, auto
    servers.py --status     what is up, what is down, who holds each port
    servers.py --ensure     start every entry marked auto that is not answering
    servers.py --start ID   start one
    servers.py --stop ID    stop one

The board calls the same functions for its Servers panel, so the panel, the
command line and the logon task all read one registry.

Two rules keep the state honest:
    * a port that is already listening is never started again; the entry reports
      who holds it instead, because a second python would exit silently;
    * the state file holds only processes this module started, so "started
      outside Atlas" stays visible and stopping one asks first.
"""

import argparse
import ctypes
import ctypes.wintypes as wt
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
REGISTRY = os.environ.get("ATLAS_SERVERS") or os.path.join(HERE, "servers.json")
STATE = os.environ.get("ATLAS_SERVERS_STATE") or os.path.join(HERE, "servers.state.json")
LOGS = os.environ.get("ATLAS_SERVERS_LOGS") or os.path.join(HERE, "logs")

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
SYNCHRONIZE = 0x00100000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
WAIT_TIMEOUT = 0x102

PROBE_TIMEOUT = 1.5
PROBE_EVERY = 25
STATUS_TTL = 1.5
GIVE_UP_AFTER = 3
GIVE_UP_WINDOW = 600

_lock = threading.Lock()
_cache = {"at": 0.0, "data": None, "stamp": None}
_probe_cache = {}
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


# --------------------------------------------------------------- logging

def log(line, entry_id=None):
    """Append one line to logs/servers.log, rotated at 1 MB."""
    folder = os.path.join(LOGS)
    try:
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "servers.log")
        if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
            os.replace(path, path + ".1")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("%s %s%s\n" % (stamp, ("[" + entry_id + "] ") if entry_id else "", line))
    except OSError:
        pass


def log_path(entry_id):
    return os.path.join(LOGS, (entry_id or "unknown") + ".log")


def log_tail(entry_id, size=800):
    try:
        with open(log_path(entry_id), "rb") as handle:
            data = handle.read()[-size:]
        return data.decode("utf-8", "replace").strip()
    except OSError:
        return ""


# --------------------------------------------------------------- processes

class _TcpRow(ctypes.Structure):
    _fields_ = [
        ("state", wt.DWORD), ("addr", wt.DWORD), ("port", wt.DWORD),
        ("raddr", wt.DWORD), ("rport", wt.DWORD), ("pid", wt.DWORD),
    ]


def tcp_listeners():
    """{port: pid} for every listening TCP socket. Read from the kernel table, so
    it costs no process and no WMI query."""
    try:
        iphlpapi = ctypes.WinDLL("iphlpapi")
    except OSError:
        return {}
    size = wt.DWORD(0)
    call = iphlpapi.GetExtendedTcpTable
    call(None, ctypes.byref(size), False, socket.AF_INET, 3, 0)
    if not size.value:
        return {}
    buffer = ctypes.create_string_buffer(size.value)
    if call(buffer, ctypes.byref(size), False, socket.AF_INET, 3, 0) != 0:
        return {}
    count = ctypes.cast(buffer, ctypes.POINTER(wt.DWORD)).contents.value
    rows = ctypes.cast(ctypes.addressof(buffer) + 4, ctypes.POINTER(_TcpRow))
    out = {}
    for index in range(count):
        row = rows[index]
        port = socket.ntohs(int(row.port) & 0xFFFF)
        if port:
            out[port] = int(row.pid)
    return out


def running(pid):
    if not pid:
        return False
    handle = _kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        return _kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
    finally:
        _kernel32.CloseHandle(handle)


def exe_name(pid):
    """The image name of a process, so a port holder can be named without WMI."""
    if not pid:
        return ""
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if not _kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return ""
        return os.path.basename(buffer.value)
    finally:
        _kernel32.CloseHandle(handle)


def kill(pid):
    """End a process and its children. Returns True when it is gone."""
    if not pid:
        return False
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(int(pid))],
            capture_output=True, timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass
    for _ in range(30):
        if not running(pid):
            return True
        time.sleep(0.1)
    return not running(pid)


# --------------------------------------------------------------- registry

class RegistryProblem(dict):
    pass


def _python(raw):
    """The interpreter that runs registry commands. A missing path falls back to
    the interpreter that is already running this module."""
    candidate = (raw or "").strip()
    if candidate and os.path.isfile(candidate):
        return candidate, ""
    fallback = sys.executable
    return fallback, "python %s was not found, using %s" % (candidate or "(empty)", fallback)


def load_registry(path=None):
    """Read servers.json and resolve {python}, {folder} and {port}.

    Returns (entries, problems). A problem is a dict with a short sentence; the
    panel shows them above the rows instead of hiding the entries."""
    path = path or REGISTRY
    problems = []
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except OSError as error:
        raise ValueError("cannot read %s: %s" % (path, error.strerror or error))
    except ValueError as error:
        raise ValueError("%s is not valid JSON: %s" % (os.path.basename(path), error))

    python, note = _python(raw.get("python"))
    if note:
        problems.append({"kind": "python", "text": note})

    entries = []
    seen_ids = set()
    for item in raw.get("servers") or []:
        entry = {
            "id": str(item.get("id") or "").strip(),
            "name": str(item.get("name") or item.get("id") or "").strip(),
            "port": int(item.get("port") or 0),
            "folder": str(item.get("folder") or ""),
            "path": str(item.get("path") or "/"),
            "auto": bool(item.get("auto")),
            "self": bool(item.get("self")),
            "command": [],
        }
        if not entry["id"]:
            problems.append({"kind": "entry", "text": "an entry has no id"})
            continue
        if entry["id"] in seen_ids:
            problems.append({"kind": "entry", "id": entry["id"], "text": "%s is listed twice" % entry["id"]})
            continue
        seen_ids.add(entry["id"])
        if not entry["port"] or not (1 <= entry["port"] <= 65535):
            problems.append({"kind": "entry", "id": entry["id"], "text": "%s has no usable port" % entry["id"]})
            continue
        for part in item.get("command") or []:
            entry["command"].append(
                str(part).replace("{python}", python).replace("{folder}", entry["folder"]).replace("{port}", str(entry["port"]))
            )
        # A command may name a program on PATH, which is how the OpenCode server
        # is started: `opencode service start`.
        if entry["command"]:
            exe = entry["command"][0]
            if not os.path.isabs(exe) and not os.path.isfile(exe):
                found = shutil.which(exe)
                if found:
                    entry["command"][0] = found
        entries.append(entry)

    for entry in entries:
        for other in entries:
            if other["port"] == entry["port"] and other["id"] != entry["id"]:
                problems.append({
                    "kind": "duplicate-port",
                    "id": entry["id"],
                    "text": "%s and %s both claim port %d" % (entry["id"], other["id"], entry["port"]),
                })
                break

    return entries, problems


def entry_for(server_id, path=None):
    entries, problems = load_registry(path)
    for entry in entries:
        if entry["id"] == server_id:
            return entry
    raise LookupError("no server called %s in %s" % (server_id, os.path.basename(path or REGISTRY)))


# --------------------------------------------------------------- state

def read_state():
    try:
        with open(STATE, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(data):
    try:
        with open(STATE + ".tmp", "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.replace(STATE + ".tmp", STATE)
    except OSError as error:
        log("cannot write the state file: %s" % error)


def remember(entry_id, pid):
    data = read_state()
    record = data.get(entry_id) or {}
    data[entry_id] = {"pid": int(pid), "since": time.time(), "tries": record.get("tries") or []}
    write_state(data)


def forget(entry_id):
    """Drop the remembered process but keep the attempt history, so an entry that
    keeps failing at once still reaches its give-up limit."""
    data = read_state()
    record = data.get(entry_id) or {}
    tries = [t for t in (record.get("tries") or []) if time.time() - t < GIVE_UP_WINDOW]
    if tries:
        data[entry_id] = {"tries": tries}
        write_state(data)
    elif entry_id in data:
        del data[entry_id]
        write_state(data)


def clear_tries(entry_id):
    """A server that answered is healthy again: forget the failures and the wish
    to keep it down."""
    data = read_state()
    record = data.get(entry_id) or {}
    if record.get("tries") or record.get("last") or record.get("stopped"):
        record["tries"] = []
        record.pop("last", None)
        record.pop("stopped", None)
        record.pop("stopped_at", None)
        data[entry_id] = record
        write_state(data)


def note_failure(entry_id, message):
    """Keep the last failure reason, so the panel says why a server is down
    instead of only that it is."""
    data = read_state()
    record = data.get(entry_id) or {}
    record["last"] = {"text": str(message)[:160], "at": time.time()}
    data[entry_id] = record
    write_state(data)


def note_try(entry_id):
    """Record a start attempt, so a server that dies at once is not restarted
    forever once a minute. An explicit stop clears the count."""
    data = read_state()
    record = data.get(entry_id) or {}
    if record.get("stopped"):
        record.pop("stopped", None)
        record.pop("stopped_at", None)
        record["tries"] = []
    tries = [t for t in (record.get("tries") or []) if time.time() - t < GIVE_UP_WINDOW]
    tries.append(time.time())
    record["tries"] = tries
    data[entry_id] = record
    write_state(data)
    return len(tries)


def give_up_reason(entry_id):
    record = read_state().get(entry_id) or {}
    tries = [t for t in (record.get("tries") or []) if time.time() - t < GIVE_UP_WINDOW]
    if len(tries) >= GIVE_UP_AFTER:
        return "it failed to start %d times in %d minutes" % (len(tries), GIVE_UP_WINDOW // 60)
    return ""


# --------------------------------------------------------------- probing

def port_open(port, timeout=0.4):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def http_answers(port, path="/", timeout=PROBE_TIMEOUT):
    """Any status counts as an answer, 404 and 501 included. Only silence or a
    closed socket means the port is open but nothing is serving on it."""
    connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    try:
        connection.request("HEAD", path or "/")
        return True, connection.getresponse().status
    except Exception:
        return False, 0
    finally:
        try:
            connection.close()
        except Exception:
            pass


def probe(entry, deep=False):
    if entry["self"]:
        return {"reach": True, "http": True, "status": 200}
    if not port_open(entry["port"]):
        # A closed port is final: no request is sent, so nothing is written to
        # any server's log.
        _probe_cache.pop(entry["id"], None)
        return {"reach": False, "http": False, "status": 0}

    # A port that answered recently is asked again only every PROBE_EVERY
    # seconds. Each request lands in that server's own log, and the panel polls
    # every six seconds, so asking every time would bury the log in HEAD lines.
    # A port that stops listening is still noticed at once, above. `deep` skips
    # the cache, which is what a start or an ensure checks before it decides.
    hit = _probe_cache.get(entry["id"])
    if hit and not deep and time.time() - hit["at"] < PROBE_EVERY:
        return {"reach": True, "http": hit["http"], "status": hit["status"]}

    answered, status = http_answers(entry["port"], entry["path"])
    _probe_cache[entry["id"]] = {"at": time.time(), "http": answered, "status": status}
    return {"reach": True, "http": answered, "status": status}


# --------------------------------------------------------------- status

def describe(entry, probe_result, listeners, state):
    """Turn the four facts (is the port open, does it answer, who holds it, what
    did we start) into one state and one sentence."""
    port = entry["port"]
    pid = listeners.get(port, 0)
    record = state.get(entry["id"]) or {}
    recorded = int(record.get("pid") or 0)
    recorded_alive = running(recorded) if recorded else False
    row = {
        "id": entry["id"], "name": entry["name"], "port": port,
        "url": "http://127.0.0.1:%d%s" % (port, entry["path"] or "/"),
        "folder": entry["folder"], "auto": entry["auto"], "self": entry["self"],
        "pid": 0, "owner": pid, "owner_name": exe_name(pid) if pid else "",
        "mine": False, "since": 0, "state": "down", "detail": "",
        "stopped": False,
        "can": {"start": False, "stop": False, "open": False},
    }

    if entry["self"]:
        row.update({
            "state": "up", "pid": recorded, "detail": "this page",
            "since": record.get("since") or 0,
            "can": {"start": False, "stop": False, "open": True},
        })
        return row

    if probe_result["reach"]:
        if probe_result["http"]:
            row["state"] = "up"
            row["can"] = {"start": False, "stop": True, "open": True}
            if pid and recorded and pid != recorded:
                row["state"] = "conflict"
                row["detail"] = "pid %d answers, Atlas started pid %d" % (pid, recorded)
                row["can"] = {"start": False, "stop": True, "open": True}
            elif pid and not recorded:
                row["detail"] = "started outside Atlas"
                row["can"] = {"start": False, "stop": True, "open": True}
            elif recorded_alive:
                row["mine"] = True
                row["pid"] = recorded
                row["since"] = record.get("since") or 0
                row["can"] = {"start": False, "stop": True, "open": True}
            else:
                row["can"] = {"start": False, "stop": True, "open": True}
            return row

        row["state"] = "stuck"
        row["detail"] = "port is open, nothing answers HTTP"
        row["can"] = {"start": False, "stop": True, "open": False}
        row["owner"] = pid
        row["owner_name"] = exe_name(pid) if pid else ""
        return row

    # Nothing on the port. Either the entry was never started, or its process is
    # still alive and failed to bind, which is the silent-death case.
    row["can"] = {"start": True, "stop": bool(recorded_alive), "open": False}
    if recorded_alive:
        row["state"] = "dead"
        row["detail"] = "pid %d is alive but port %d is free" % (recorded, port)
        row["pid"] = recorded
        row["can"] = {"start": False, "stop": True, "open": False}
        return row

    if record.get("stopped"):
        row["stopped"] = True
        row["detail"] = "stopped by you"
        return row

    reason = give_up_reason(entry["id"])
    last = record.get("last") or {}
    if reason:
        row["state"] = "dead"
        row["detail"] = reason
        row["can"] = {"start": True, "stop": False, "open": False}
    elif last.get("text") and time.time() - (last.get("at") or 0) < GIVE_UP_WINDOW:
        row["detail"] = str(last["text"])
    return row


def registry_stamp():
    """The registry file's modification time and size. A cache that was built
    from a different file must not answer for the new one."""
    try:
        info = os.stat(REGISTRY)
        return (round(info.st_mtime, 3), info.st_size)
    except OSError:
        return ("missing", 0)


def snapshot(fresh=False, deep=False):
    """The whole board: every entry, probed in parallel, with registry problems.

    `deep` asks every listening port for a real answer, which start and ensure
    need before they decide that nothing is running."""
    stamp = registry_stamp()
    with _lock:
        usable = (
            not fresh and not deep and _cache["data"]
            and time.time() - _cache["at"] < STATUS_TTL
            and _cache["stamp"] == stamp
        )
        if usable:
            return dict(_cache["data"], cached=round(time.time() - _cache["at"], 1))

    entries, problems = load_registry()
    listeners = tcp_listeners()
    state = read_state()

    if entries:
        with ThreadPoolExecutor(max_workers=min(8, len(entries))) as pool:
            probes = list(pool.map(lambda entry: probe(entry, deep), entries))
    else:
        probes = []

    servers = [describe(entry, result, listeners, state) for entry, result in zip(entries, probes)]
    data = {"checked": time.time(), "servers": servers, "problems": problems}
    with _lock:
        _cache["at"] = time.time()
        _cache["data"] = data
        _cache["stamp"] = stamp
    return dict(data, cached=0)


def forget_cache():
    with _lock:
        _cache["at"] = 0.0
        _cache["data"] = None
        _cache["stamp"] = None
    _probe_cache.clear()


# --------------------------------------------------------------- actions

def start(entry, timeout=12):
    """Start one entry. Refuses when the port is already held, because a second
    server would exit without a word."""
    port = entry["port"]
    if port_open(port):
        holder = tcp_listeners().get(port, 0)
        name = exe_name(holder) if holder else ""
        message = "port %d is already in use%s" % (port, (" by %s (pid %d)" % (name, holder)) if holder else "")
        log(message, entry["id"])
        return {"ok": False, "message": message}
    if not entry["command"]:
        return {"ok": False, "message": "%s has no start command in servers.json" % entry["id"]}
    if not os.path.isdir(entry["folder"]):
        return {"ok": False, "message": "the folder is missing: %s" % entry["folder"]}

    exe = entry["command"][0]
    if not os.path.isfile(exe):
        return {"ok": False, "message": "the command is missing: %s" % exe}

    try:
        os.makedirs(LOGS, exist_ok=True)
        handle = open(log_path(entry["id"]), "ab")
        handle.write(("\n=== %s start %s ===\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), entry["command"])).encode())
        process = subprocess.Popen(
            entry["command"],
            cwd=entry["folder"],
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW | DETACHED_PROCESS,
            close_fds=True,
        )
        handle.close()
    except OSError as error:
        log("cannot start: %s" % error, entry["id"])
        return {"ok": False, "message": str(error)[:200]}

    remember(entry["id"], process.pid)
    forget_cache()
    log("started pid %d" % process.pid, entry["id"])

    deadline = time.time() + timeout
    answered = False
    while time.time() < deadline:
        if port_open(port, 0.3):
            answered, _status = http_answers(port, entry["path"], 1.0)
            if answered:
                break
        # A launcher such as `opencode service start` exits at once and the
        # daemon binds a moment later, so the launcher exiting is not a failure
        # by itself: only a port that never answers is.
        time.sleep(0.1)

    if answered:
        clear_tries(entry["id"])
        return {"ok": True, "message": "running on port %d" % port, "pid": process.pid}
    tail = log_tail(entry["id"])
    exited = process.poll()
    if exited is not None:
        forget(entry["id"])
        message = "it exited with code %s" % exited
    else:
        message = "it is running as pid %d but port %d does not answer" % (process.pid, port)
    note_failure(entry["id"], message)
    log("start failed: %s" % message, entry["id"])
    return {"ok": False, "message": message, "log": tail, "pid": process.pid}


def stop(entry, timeout=6):
    """Stop whatever serves this port and remember that you asked, so the
    one-minute task does not start it again while you meant it to stay off."""
    port = entry["port"]
    holder = tcp_listeners().get(port, 0)
    record = read_state().get(entry["id"]) or {}
    recorded = int(record.get("pid") or 0)
    targets = [pid for pid in (recorded if running(recorded) else 0, holder) if pid]
    targets = list(dict.fromkeys(targets))

    data = read_state()
    data[entry["id"]] = {"stopped": True, "stopped_at": time.time(), "tries": []}
    write_state(data)
    forget_cache()

    if not targets:
        return {"ok": True, "message": "port %d was already free" % port}

    names = ", ".join("%s %d" % (exe_name(pid) or "pid", pid) for pid in targets)
    log("stopping %s" % names, entry["id"])
    for pid in targets:
        kill(pid)

    deadline = time.time() + timeout
    while time.time() < deadline:
        if not port_open(port, 0.3):
            break
        time.sleep(0.1)

    alive = [pid for pid in targets if running(pid)]
    if alive:
        log("stop failed, still alive: %s" % alive, entry["id"])
        return {"ok": False, "message": "%s did not stop" % names}
    return {"ok": True, "message": "stopped %s" % names}


def ensure(timeout=12):
    """Start every entry marked auto that is not answering. Nothing else.

    Runs from the one-minute Atlas ensure task. A server that is up but was
    started by hand is left alone: killing someone else's process to take
    ownership of it would be worse than the problem it solves.
    """
    guard = os.path.join(LOGS, "ensure.lock")
    try:
        os.makedirs(LOGS, exist_ok=True)
        if os.path.exists(guard) and time.time() - os.path.getmtime(guard) < 120:
            return {"started": [], "failed": [], "skipped": ["another ensure is still running"]}
        with open(guard, "w", encoding="utf-8") as handle:
            handle.write(str(time.time()))
    except OSError:
        pass

    data = snapshot(fresh=True, deep=True)
    started, failed, skipped = [], [], []
    for row in data["servers"]:
        if not row["auto"] or row["self"]:
            continue
        if row["state"] in ("up", "conflict"):
            continue
        if row["state"] == "stuck":
            skipped.append("%s: port is open but nothing answers" % row["id"])
            continue
        if row["state"] == "dead" and row["detail"].startswith("pid"):
            skipped.append("%s: %s" % (row["id"], row["detail"]))
            continue
        if row.get("stopped"):
            skipped.append("%s: stopped by you" % row["id"])
            continue
        reason = give_up_reason(row["id"])
        if reason:
            skipped.append("%s: %s" % (row["id"], reason))
            continue
        try:
            entry = entry_for(row["id"])
        except LookupError as error:
            failed.append(str(error))
            continue
        note_try(row["id"])
        result = start(entry, timeout)
        if result["ok"]:
            started.append("%s on %d" % (row["id"], row["port"]))
        else:
            failed.append("%s: %s" % (row["id"], result["message"]))
    for line in started:
        log("ensure started " + line)
    for line in failed:
        log("ensure failed " + line)
    try:
        os.remove(guard)
    except OSError:
        pass
    return {"started": started, "failed": failed, "skipped": skipped}


# --------------------------------------------------------------- command line

def print_status():
    data = snapshot(fresh=True, deep=True)
    width = max([len(row["name"]) for row in data["servers"]] or [8])
    for row in data["servers"]:
        detail = ("  " + row["detail"]) if row["detail"] else ""
        print("%-6s %-*s :%-5d%s" % (row["state"], width, row["name"], row["port"], detail))
    for problem in data["problems"]:
        print("problem  " + problem["text"])
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Atlas servers")
    parser.add_argument("--status", action="store_true", help="print one line per server")
    parser.add_argument("--ensure", action="store_true", help="start every auto server that is down")
    parser.add_argument("--start", metavar="ID")
    parser.add_argument("--stop", metavar="ID")
    args = parser.parse_args(argv)

    try:
        if args.status:
            return print_status()
        if args.ensure:
            result = ensure()
            for key in ("started", "failed", "skipped"):
                for line in result[key]:
                    print("%-8s %s" % (key + ":", line))
            return 0
        if args.start:
            print(json.dumps(start(entry_for(args.start))))
            return 0
        if args.stop:
            print(json.dumps(stop(entry_for(args.stop))))
            return 0
    except (ValueError, LookupError) as error:
        print(str(error), file=sys.stderr)
        return 2

    print_status()
    return 0


if __name__ == "__main__":
    sys.exit(main())
