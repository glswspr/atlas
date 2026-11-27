"""Tests for the servers registry.

Each test drives servers.py against a temporary registry and real processes on
spare ports, because the failures worth testing are process failures: a port
held by someone else, a process that dies at once, a port that accepts but
never answers.

    python test_servers.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

TEMP = tempfile.mkdtemp(prefix="atlas-servers-")
os.environ["ATLAS_SERVERS"] = os.path.join(TEMP, "servers.json")
os.environ["ATLAS_SERVERS_STATE"] = os.path.join(TEMP, "servers.state.json")
os.environ["ATLAS_SERVERS_LOGS"] = os.path.join(TEMP, "logs")

import servers  # noqa: E402  the env above must be set before this import

PORT_WEB = 8911
PORT_AUTO = 8912
PORT_IDLE = 8913
PORT_STUCK = 8914
PORT_SQUAT = 8915


def write_registry(entries):
    with open(os.environ["ATLAS_SERVERS"], "w", encoding="utf-8") as handle:
        json.dump({"python": sys.executable, "servers": entries}, handle)


def web_entry(server_id, port, auto=False, name=None):
    return {
        "id": server_id,
        "name": name or server_id,
        "port": port,
        "folder": TEMP,
        "path": "/",
        "command": ["{python}", "-m", "http.server", "{port}", "--bind", "127.0.0.1", "--directory", "{folder}"],
        "auto": auto,
    }


def clear_state():
    for path in (os.environ["ATLAS_SERVERS_STATE"],):
        if os.path.exists(path):
            os.remove(path)


def spawn_http(port):
    """A server started outside the registry, the way a shell would start one."""
    return subprocess.Popen(
        [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1", "--directory", TEMP],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def wait_for_port(port, timeout=8):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if servers.port_open(port, 0.2):
            return True
        time.sleep(0.1)
    return False


class SilentListener:
    """Accepts TCP connections and never speaks HTTP, which is what a half-dead
    server looks like from the outside."""

    def __init__(self, port):
        import socket
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(8)
        self.stop = False
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while not self.stop:
            try:
                self.sock.settimeout(0.3)
                connection, _ = self.sock.accept()
                connection.close()
            except OSError:
                continue

    def close(self):
        self.stop = True
        try:
            self.sock.close()
        except OSError:
            pass


class RegistryTests(unittest.TestCase):
    def setUp(self):
        servers.forget_cache()
        clear_state()
        self.web = None
        self.stuck = None

    def tearDown(self):
        for process in (self.web,):
            if process and process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        if self.stuck:
            self.stuck.close()
        servers.forget_cache()
        clear_state()

    def test_registry_resolves_placeholders(self):
        write_registry([web_entry("web", PORT_WEB)])
        entries, problems = servers.load_registry()
        self.assertEqual(problems, [])
        self.assertEqual(entries[0]["command"][3], str(PORT_WEB))
        self.assertEqual(entries[0]["command"][-1], TEMP)

    def test_duplicate_port_is_a_problem_not_a_crash(self):
        write_registry([web_entry("one", PORT_WEB), web_entry("two", PORT_WEB)])
        entries, problems = servers.load_registry()
        self.assertEqual(len(entries), 2)
        self.assertTrue(any(p["kind"] == "duplicate-port" for p in problems))

    def test_broken_json_raises_one_sentence(self):
        with open(os.environ["ATLAS_SERVERS"], "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with self.assertRaises(ValueError) as caught:
            servers.load_registry()
        self.assertIn("not valid JSON", str(caught.exception))

    def test_down_entry_can_start(self):
        write_registry([web_entry("web", PORT_WEB)])
        row = servers.snapshot(fresh=True)["servers"][0]
        self.assertEqual(row["state"], "down")
        self.assertTrue(row["can"]["start"])
        self.assertFalse(row["can"]["stop"])

    def test_start_then_stop(self):
        write_registry([web_entry("web", PORT_WEB)])
        result = servers.start(servers.entry_for("web"))
        self.assertTrue(result["ok"], result["message"])
        self.assertIn("8911", result["message"])

        row = servers.snapshot(fresh=True)["servers"][0]
        self.assertEqual(row["state"], "up")
        self.assertTrue(row["mine"])
        self.assertGreater(row["pid"], 0)
        self.assertTrue(row["can"]["open"])

        stopped = servers.stop(servers.entry_for("web"))
        self.assertTrue(stopped["ok"], stopped["message"])
        self.assertFalse(servers.port_open(PORT_WEB))

        row = servers.snapshot(fresh=True)["servers"][0]
        self.assertEqual(row["state"], "down")
        self.assertTrue(row["can"]["start"])

    def test_start_refuses_a_held_port(self):
        write_registry([web_entry("web", PORT_WEB)])
        self.web = spawn_http(PORT_WEB)
        self.assertTrue(wait_for_port(PORT_WEB))
        result = servers.start(servers.entry_for("web"))
        self.assertFalse(result["ok"])
        self.assertIn("already in use", result["message"])

    def test_held_port_is_named_as_outside(self):
        write_registry([web_entry("web", PORT_WEB)])
        self.web = spawn_http(PORT_WEB)
        self.assertTrue(wait_for_port(PORT_WEB))
        row = servers.snapshot(fresh=True)["servers"][0]
        self.assertEqual(row["state"], "up")
        self.assertFalse(row["mine"])
        self.assertEqual(row["detail"], "started outside Atlas")
        self.assertEqual(row["owner"], self.web.pid)

    def test_stop_clears_a_held_port(self):
        write_registry([web_entry("web", PORT_WEB)])
        self.web = spawn_http(PORT_WEB)
        self.assertTrue(wait_for_port(PORT_WEB))
        result = servers.stop(servers.entry_for("web"))
        self.assertTrue(result["ok"], result["message"])
        self.assertFalse(servers.port_open(PORT_WEB))

    def test_silent_port_reports_stuck(self):
        write_registry([web_entry("web", PORT_STUCK)])
        self.stuck = SilentListener(PORT_STUCK)
        row = servers.snapshot(fresh=True)["servers"][0]
        self.assertEqual(row["state"], "stuck")
        self.assertIn("nothing answers", row["detail"])
        self.assertTrue(row["can"]["stop"])
        self.assertFalse(row["can"]["start"])

    def test_dead_process_is_not_restarted(self):
        write_registry([{
            "id": "ghost", "name": "ghost", "port": PORT_IDLE, "folder": TEMP, "path": "/",
            "command": ["{python}", "-c", "import time; time.sleep(30)"], "auto": True,
        }])
        result = servers.start(servers.entry_for("ghost"))
        self.assertFalse(result["ok"])
        self.assertIn("does not answer", result["message"])
        row = servers.snapshot(fresh=True)["servers"][0]
        self.assertEqual(row["state"], "dead")
        self.assertIn("port", row["detail"])
        self.assertTrue(row["can"]["stop"])
        servers.stop(servers.entry_for("ghost"))

    def test_stop_then_ensure_leaves_it_alone(self):
        write_registry([web_entry("auto", PORT_AUTO, auto=True)])
        self.assertTrue(servers.start(servers.entry_for("auto"))["ok"])
        self.assertTrue(servers.stop(servers.entry_for("auto"))["ok"])

        row = servers.snapshot(fresh=True)["servers"][0]
        self.assertEqual(row["state"], "down")
        self.assertTrue(row["stopped"])
        self.assertEqual(row["detail"], "stopped by you")
        self.assertTrue(row["can"]["start"])

        result = servers.ensure(timeout=8)
        self.assertEqual(result["started"], [])
        self.assertIn("stopped by you", result["skipped"][0])
        self.assertFalse(servers.port_open(PORT_AUTO))

        # Pressing start by hand ends the quiet period.
        self.assertTrue(servers.start(servers.entry_for("auto"))["ok"])
        row = servers.snapshot(fresh=True)["servers"][0]
        self.assertFalse(row["stopped"])
        servers.stop(servers.entry_for("auto"))

    def test_ensure_starts_auto_only(self):
        write_registry([
            dict(web_entry("auto", PORT_AUTO, auto=True), path="/"),
            web_entry("manual", PORT_WEB),
        ])
        result = servers.ensure(timeout=8)
        self.assertEqual(len(result["started"]), 1, result)
        self.assertIn("auto", result["started"][0])
        self.assertTrue(servers.port_open(PORT_AUTO))
        self.assertFalse(servers.port_open(PORT_WEB))

        again = servers.ensure(timeout=8)
        self.assertEqual(again["started"], [])

        servers.stop(servers.entry_for("auto"))

    def test_ensure_skips_a_failing_entry_after_three_tries(self):
        write_registry([{
            "id": "ghost", "name": "ghost", "port": PORT_IDLE, "folder": TEMP, "path": "/",
            "command": ["{python}", "-c", "raise SystemExit(1)"], "auto": True,
        }])
        for index in range(3):
            servers.ensure(timeout=5)
        result = servers.ensure(timeout=5)
        self.assertEqual(result["started"], [])
        self.assertTrue(result["skipped"])
        self.assertIn("failed to start 3 times", result["skipped"][0])
        self.assertTrue(servers.give_up_reason("ghost"))


class BoardRouteTests(unittest.TestCase):
    """The panel reads and writes through the board, so the board's two guards
    have to hold: status is readable, actions need the header."""

    PORT = 8916

    @classmethod
    def setUpClass(cls):
        write_registry([web_entry("web", PORT_WEB)])
        cls.board = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "board.py"), "--port", str(cls.PORT), "--idle", "600"],
            cwd=HERE,
            env={**os.environ, "ATLAS_SERVERS": os.environ["ATLAS_SERVERS"]},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(40):
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/servers/status" % cls.PORT, timeout=2)
                break
            except Exception:
                time.sleep(0.25)

    @classmethod
    def tearDownClass(cls):
        cls.board.terminate()
        try:
            cls.board.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.board.kill()

    def get(self, path):
        with urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.PORT, path), timeout=10) as response:
            return response.status, json.load(response)

    def post(self, path, body, headers=None):
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.PORT, path),
            data=json.dumps(body).encode(), method="POST",
            headers={"content-type": "application/json", **(headers or {})},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, json.load(response)

    def test_status_lists_the_registry(self):
        status, data = self.get("/servers/status")
        self.assertEqual(status, 200)
        self.assertEqual([row["id"] for row in data["servers"]], ["web"])
        self.assertEqual(data["servers"][0]["state"], "down")

    def test_status_survives_a_broken_registry(self):
        with open(os.environ["ATLAS_SERVERS"], "w", encoding="utf-8") as handle:
            handle.write("{not json")
        status, data = self.get("/servers/status")
        self.assertEqual(status, 200)
        self.assertEqual(data["servers"], [])
        self.assertIn("not valid JSON", data["problems"][0]["text"])

    def test_action_requires_the_header(self):
        write_registry([web_entry("web", PORT_WEB)])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.post("/servers/start", {"id": "web"})
        self.assertEqual(caught.exception.code, 403)

    def test_start_and_stop_through_the_board(self):
        write_registry([web_entry("web", PORT_WEB)])
        status, data = self.post("/servers/start", {"id": "web"}, {"x-atlas": "1"})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"], data.get("message"))
        self.assertTrue(servers.port_open(PORT_WEB))
        servers.stop(servers.entry_for("web"))

    def test_unknown_id_is_a_sentence(self):
        write_registry([web_entry("web", PORT_WEB)])
        request = urllib.request.Request(
            "http://127.0.0.1:%d/servers/start" % self.PORT,
            data=json.dumps({"id": "nope"}).encode(), method="POST",
            headers={"content-type": "application/json", "x-atlas": "1"},
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(caught.exception.code, 400)
        self.assertIn(b"no server called nope", caught.exception.read())


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        shutil.rmtree(TEMP, ignore_errors=True)
