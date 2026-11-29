"""Tests for the Atlas board's failure behaviour.

Each test starts a real board on a spare port and breaks something on purpose:
a dead upstream, a silent upstream (no answer, no error), and an idle page.

    python test_board.py
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 8901
UPSTREAM = 8902
BOARD = "http://127.0.0.1:%d" % PORT


def fetch(path, timeout=6):
    request = urllib.request.Request(BOARD + path)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, response.read()


class FakeUpstream(BaseHTTPRequestHandler):
    """A stand-in for the OpenCode server. mode: ok, down-answer, or silent."""

    mode = "ok"
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        if FakeUpstream.mode == "silent":
            time.sleep(30)
            return
        if FakeUpstream.mode == "error":
            body = b'{"_tag":"boom"}'
            self.send_response(500)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = json.dumps({"data": [{"id": "ses_x"}]}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_upstream():
    server = ThreadingHTTPServer(("127.0.0.1", UPSTREAM), FakeUpstream)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def write_service(folder):
    path = os.path.join(folder, "service.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"url": "http://127.0.0.1:%d" % UPSTREAM, "password": "test"}, handle)
    return path


class BoardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.mkdtemp()
        cls.service = write_service(cls.temp)
        cls.topics = os.path.join(cls.temp, "topics.json")
        with open(cls.topics, "w", encoding="utf-8") as handle:
            json.dump({"fallback": "Other", "topics": [{"name": "Code", "match": ["github"]}]}, handle)
        cls.launchers = os.path.join(cls.temp, "launchers.json")
        with open(cls.launchers, "w", encoding="utf-8") as handle:
            json.dump({"launchers": [
                {"id": "site-test", "name": "Test site", "kind": "url", "group": "Sites", "target": "https://example.com/"},
                {"id": "folder-test", "name": "Test folder", "kind": "folder", "group": "Folders", "target": cls.temp},
            ]}, handle)
        os.environ["ATLAS_STATE"] = cls.service
        cls.upstream = start_upstream()
        cls.board = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "board.py"), "--port", str(PORT), "--idle", "600"],
            cwd=HERE,
            env={**os.environ, "ATLAS_STATE": cls.service, "ATLAS_TOPICS": cls.topics,
                 "ATLAS_LAUNCHERS": cls.launchers},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(40):
            try:
                fetch("/health", timeout=2)
                break
            except Exception:
                time.sleep(0.25)

    @classmethod
    def tearDownClass(cls):
        cls.board.terminate()
        cls.upstream.shutdown()

    def test_page_is_served(self):
        status, body = fetch("/")
        self.assertEqual(status, 200)
        self.assertIn(b"Atlas", body)

    def test_health_reports_upstream(self):
        status, body = fetch("/health")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["up"])

    def test_proxy_answers_when_upstream_is_up(self):
        FakeUpstream.mode = "ok"
        status, body = fetch("/api/session")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["data"][0]["id"], "ses_x")

    def test_upstream_error_passes_through_as_data(self):
        FakeUpstream.mode = "error"
        with self.assertRaises(urllib.error.HTTPError) as caught:
            fetch("/api/session")
        self.assertEqual(caught.exception.code, 500)
        self.assertIn(b"boom", caught.exception.read())
        FakeUpstream.mode = "ok"

    def test_dead_upstream_returns_502_not_a_hang(self):
        FakeUpstream.mode = "silent"
        started = time.time()
        with self.assertRaises(urllib.error.HTTPError) as caught:
            fetch("/api/session", timeout=40)
        self.assertEqual(caught.exception.code, 502)
        self.assertLess(time.time() - started, 40)
        FakeUpstream.mode = "ok"

    def test_control_needs_the_header(self):
        request = urllib.request.Request(BOARD + "/control/restart-board", data=b"{}", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=6)
        self.assertEqual(caught.exception.code, 403)

    def test_inspect_reads_branch_and_last_commit(self):
        repo = tempfile.mkdtemp()
        git = os.path.join(repo, ".git")
        os.makedirs(os.path.join(git, "logs"))
        with open(os.path.join(git, "HEAD"), "w", encoding="utf-8") as handle:
            handle.write("ref: refs/heads/main\n")
        stamp = 1790000000
        with open(os.path.join(git, "logs", "HEAD"), "w", encoding="utf-8") as handle:
            handle.write(
                "0" * 40 + " " + "0" * 40 + " A <a@b> %d +0000\tcommit: the first line\n" % stamp
            )
            handle.write(
                "0" * 40 + " " + "0" * 40 + " A <a@b> %d +0000\tcheckout: moving\n" % (stamp + 5)
            )
        missing = os.path.join(repo, "gone")

        body = json.dumps({"dirs": [repo, missing]}).encode()
        request = urllib.request.Request(
            BOARD + "/local/inspect", data=body, method="POST",
            headers={"content-type": "application/json", "x-atlas": "1"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.load(response)["data"]

        self.assertEqual(data[repo]["branch"], "main")
        self.assertEqual(data[repo]["subject"], "the first line")
        self.assertEqual(data[repo]["at"], stamp * 1000)
        self.assertFalse(data[missing]["exists"])

    def test_inspect_needs_the_header(self):
        request = urllib.request.Request(
            BOARD + "/local/inspect", data=b'{"dirs":[]}', method="POST",
            headers={"content-type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=6)
        self.assertEqual(caught.exception.code, 403)

    def test_move_a_workspace_between_topics(self):
        body = json.dumps({"dir": "C:\\some\\workspace", "topic": "Media"}).encode()
        request = urllib.request.Request(
            BOARD + "/local/topic", data=body, method="POST",
            headers={"content-type": "application/json", "x-atlas": "1"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertTrue(json.load(response)["ok"])

        with urllib.request.urlopen(BOARD + "/topics.json", timeout=10) as response:
            saved = json.load(response)
        self.assertEqual(saved["folders"]["C:\\some\\workspace"], "Media")

        # An empty topic drops the override, so the rules take over again.
        body = json.dumps({"dir": "C:\\some\\workspace", "topic": ""}).encode()
        request = urllib.request.Request(
            BOARD + "/local/topic", data=body, method="POST",
            headers={"content-type": "application/json", "x-atlas": "1"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertTrue(json.load(response)["ok"])
        with urllib.request.urlopen(BOARD + "/topics.json", timeout=10) as response:
            saved = json.load(response)
        self.assertNotIn("C:\\some\\workspace", saved.get("folders", {}))

    def test_launch_lists_the_registry(self):
        with urllib.request.urlopen(BOARD + "/launch", timeout=10) as response:
            data = json.load(response)["data"]
        self.assertTrue(data, "the launcher list should not be empty")
        kinds = {entry["kind"] for entry in data}
        self.assertTrue(kinds.issubset({"url", "app", "folder", "session", "server"}))
        self.assertTrue(all(entry["id"] and entry["group"] for entry in data))

    def test_launch_refuses_an_unknown_id(self):
        body = json.dumps({"id": "no-such-launcher"}).encode()
        request = urllib.request.Request(
            BOARD + "/launch/run", data=body, method="POST",
            headers={"content-type": "application/json", "x-atlas": "1"},
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(caught.exception.code, 404)

    def test_launch_needs_the_header(self):
        request = urllib.request.Request(
            BOARD + "/launch/run", data=b'{"id":"x"}', method="POST",
            headers={"content-type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=6)
        self.assertEqual(caught.exception.code, 403)

    def test_a_command_on_the_path_is_resolved(self):
        import servers
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, "servers.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"python": sys.executable, "servers": [
                {"id": "path-test", "name": "Path test", "port": 8999, "folder": folder,
                 "command": ["python", "-c", "print(1)"]},
            ]}, handle)
        entries, problems = servers.load_registry(path)
        self.assertEqual(problems, [])
        self.assertTrue(os.path.isabs(entries[0]["command"][0]), "the program should resolve to a full path")
        self.assertTrue(os.path.isfile(entries[0]["command"][0]))

    def test_zz_board_exits_when_the_page_stops_asking(self):
        # A second board with a 4 second idle window; asking it nothing must end it.
        board = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "board.py"), "--port", "8903", "--idle", "4"],
            cwd=HERE,
            env={**os.environ, "ATLAS_STATE": self.service},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(40):
            try:
                urllib.request.urlopen("http://127.0.0.1:8903/health", timeout=2)
                break
            except Exception:
                time.sleep(0.25)
        time.sleep(14)
        self.assertIsNotNone(board.poll(), "the board should have exited when idle")


if __name__ == "__main__":
    unittest.main(verbosity=2)