import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _client():
    spec = importlib.util.spec_from_file_location(
        "slack_workflow", ROOT / "integrations" / "notifications" / "slack-workflow" / "client.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cfg(webhook_file: str, var: str = "text") -> dict:
    return {"integrations": {"notifications": {
        "feed": {"use": "slack-workflow", "webhookFile": webhook_file, "payloadVariable": var},
        "operator": {"use": "slack-workflow", "webhookFile": "/nonexistent", "payloadVariable": var},
    }}}


class SlackWorkflowTest(unittest.TestCase):
    def test_reads_the_named_channel(self):
        mod = _client()
        self.assertEqual(mod.from_config(_cfg("/a"), "operator").webhook_file, "/nonexistent")
        self.assertEqual(mod.from_config(_cfg("/a"), "feed").webhook_file, "/a")

    def test_missing_webhook_skips_without_failing(self):
        self.assertIn("feed: SKIPPED", _client().from_config(_cfg("/nonexistent"), "feed").post("hi"))

    def test_empty_inputs_skip(self):
        mod = _client()
        with tempfile.NamedTemporaryFile("w", suffix=".url", delete=False) as fh:
            fh.write("")
        self.assertIn("webhook file is empty", mod.from_config(_cfg(fh.name), "feed").post("hi"))
        self.assertIn("payloadVariable is empty", mod.from_config(_cfg(fh.name, ""), "feed").post("hi"))
        self.assertIn("no message", mod.from_config(_cfg(fh.name), "feed").post(""))

    def test_cli_always_exits_zero(self):
        self.assertEqual(_client().main(["feed"]), 0)

    def test_the_cli_takes_the_message_from_a_file(self):
        import contextlib
        import io
        mod = _client()
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("Spec ready: `$(reboot)`")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(mod.main(["feed", fh.name]), 0)
            self.assertEqual(mod.main(["feed", "/nonexistent/message.txt"]), 0)
        first, second = out.getvalue().splitlines()
        self.assertIn("feed: SKIPPED", first)  # read the file, then found no webhook configured
        self.assertIn("feed: FAILED (cannot read the message file", second)

    def test_the_message_file_is_read_as_utf8_whatever_the_locale(self):
        """A scheduler often runs with the C locale, where the default encoding is ASCII."""
        import subprocess
        import sys
        client = ROOT / "integrations" / "notifications" / "slack-workflow" / "client.py"
        with tempfile.NamedTemporaryFile("wb", suffix=".txt", delete=False) as fh:
            fh.write("Spec ready — café ✅".encode("utf-8"))
        with tempfile.NamedTemporaryFile("wb", suffix=".txt", delete=False) as bad:
            bad.write(b"\xff\xfe not utf-8")
        env = {"LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "PATH": "/usr/bin:/bin"}
        for path, status in ((fh.name, "feed: SKIPPED"), (bad.name, "feed: FAILED (cannot read the message file")):
            r = subprocess.run([sys.executable, str(client), "feed", path], capture_output=True, text=True,
                               env=env, timeout=30)
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            self.assertIn(status, r.stdout)


def _teams():
    spec = importlib.util.spec_from_file_location(
        "teams_webhook", ROOT / "integrations" / "notifications" / "teams-webhook" / "client.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TeamsWebhookTest(unittest.TestCase):
    ENV = "TEAMS_TEST_WEBHOOK"

    def setUp(self):
        import http.server
        import json
        import os
        import threading
        self.mod = _teams()
        self.requests, self.script = [], []  # script: list of (status, headers) to answer with
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                outer.requests.append((self.path, json.loads(self.rfile.read(n))))
                status, headers = outer.script.pop(0) if outer.script else (202, {})
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/hook?sig=SECRETSIG"
        os.environ[self.ENV] = self.url
        self.sleeps = []
        self.mod._sleep = self.sleeps.append
        self.client = self.mod.from_config(
            {"integrations": {"notifications": {"feed": {"use": "teams-webhook", "webhookEnv": self.ENV}}}}, "feed")

    def tearDown(self):
        import os
        os.environ.pop(self.ENV, None)
        self.server.shutdown()
        self.server.server_close()

    def test_posts_an_adaptive_card_message(self):
        status = self.client.post("**Spec ready**\n- item [PR](https://x/y)", markdown=True)
        self.assertEqual(status, "feed: OK (http 202)")
        payload = self.requests[0][1]
        self.assertEqual(payload["type"], "message")
        att = payload["attachments"][0]
        self.assertEqual(att["contentType"], "application/vnd.microsoft.card.adaptive")
        self.assertEqual(att["content"]["type"], "AdaptiveCard")
        self.assertEqual([b["text"] for b in att["content"]["body"]],
                         ["**Spec ready**", "- item [PR](https://x/y)"])

    def test_the_url_is_never_in_the_status(self):
        self.script = [(500, {})]
        self.assertNotIn("SECRETSIG", self.client.post("hi"))
        self.assertEqual(self.client.post("hi"), "feed: OK (http 202)")

    def test_skips_without_failing(self):
        import os
        mod = self.mod
        cfg = lambda env: {"integrations": {"notifications": {"feed": {"webhookEnv": env}}}}
        self.assertIn("webhookEnv is empty", mod.from_config(cfg(""), "feed").post("hi"))
        self.assertIn("unset or empty", mod.from_config(cfg("TEAMS_NOPE_UNSET"), "feed").post("hi"))
        self.assertIn("no message", self.client.post("  "))
        os.environ[self.ENV] = "http://example.com/hook"
        self.assertIn("not https", self.client.post("hi"))
        self.assertEqual(self.requests, [])

    def test_429_is_retried_with_retry_after_then_succeeds(self):
        self.script = [(429, {"Retry-After": "2"}), (503, {})]
        self.assertEqual(self.client.post("hi"), "feed: OK (http 202)")
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.sleeps, [2.0, 2.0])

    def test_retries_are_bounded_and_backoff_capped(self):
        self.script = [(429, {"Retry-After": "9999"})] * 10
        self.assertEqual(self.client.post("hi"), "feed: FAILED (http 429)")
        self.assertEqual(len(self.requests), self.mod.MAX_RETRIES + 1)
        self.assertEqual(self.sleeps, [self.mod.MAX_WAIT] * self.mod.MAX_RETRIES)

    def test_other_http_errors_are_not_retried(self):
        self.script = [(400, {})]
        self.assertEqual(self.client.post("hi"), "feed: FAILED (http 400)")
        self.assertEqual(len(self.requests), 1)

    def test_an_oversize_message_is_cut_to_fit(self):
        import json
        status = self.client.post("\n".join("line %d %s" % (i, "é" * 50) for i in range(2000)))
        self.assertEqual(status, "feed: OK (http 202)")
        sent = json.dumps(self.requests[0][1], ensure_ascii=False).encode("utf-8")
        self.assertLessEqual(len(sent), self.mod.MAX_BYTES)
        self.assertTrue(self.requests[0][1]["attachments"][0]["content"]["body"][-1]["text"].endswith("…"))

    def test_unreachable_endpoint_reports_without_raising(self):
        self.server.shutdown()
        self.server.server_close()
        self.assertIn("feed: FAILED (no response", self.client.post("hi"))
        import threading
        self.server = type("S", (), {"shutdown": lambda s: None, "server_close": lambda s: None})()

    def test_cli_always_exits_zero(self):
        self.assertEqual(self.mod.main(["feed"]), 0)
        self.assertEqual(self.mod.main(["feed", "/nonexistent/message.txt"]), 0)


if __name__ == "__main__":
    unittest.main()
