import datetime as dt
import os
import unittest
from unittest.mock import patch
import openwa_monitor as m


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.root = "https://example.onrender.com"
        self.good = {"status": "ok", "details": {
            "mainDatabase": {"status": "up"}, "dataDatabase": {"status": "up"}}}

    def probe(self, ready=None, health=None, sessions=None):
        answers = {
            "/api/health/ready": ready or (200, self.good),
            "/api/health": health or (200, {"status": "ok", "version": "0.24"}),
            "/api/sessions?limit=1000": sessions or (200, [{"status": "ready"}]),
        }
        def get(url, headers=None):
            path = url.removeprefix(self.root)
            self.assertEqual(headers, None if path.endswith("/ready") else {"X-API-Key": "secret"})
            return answers[path]
        return m.probe(self.root, "secret", get=get, sleep=lambda _: None)

    def test_private_digest(self):
        def fake(url, headers):
            self.assertEqual(url, self.root + "/api/operations/summary")
            self.assertEqual(headers, {"Authorization": "Bearer private"})
            return 200, dict(version=1, messages={"read": 4, "failed": 2}, rss=215,
                             reconnects=1, loops=0, attention=0, stopped=1, other="PII")
        text = m.delivery_summary(self.root, "private", fake)
        self.assertIn("Read 4 | Failed 2", text)
        self.assertNotIn("PII", text)
        self.assertNotIn("private", text)
        self.assertIn("unavailable", m.delivery_summary(self.root, "private", lambda *_: (503, None)))
        self.assertEqual(m.delivery_summary(self.root, ""), "")

    def test_good(self):
        self.assertTrue(self.probe()["healthy"])

    def test_database_failure(self):
        result = self.probe(ready=(503, None))
        self.assertFalse(result["ready"])
        self.assertFalse(result["healthy"])

    def test_key_failure(self):
        self.assertFalse(self.probe(health=(401, None))["authenticated"])

    def test_disconnected(self):
        result = self.probe(sessions=(200, [{"status": "qr_ready", "phone": "PII"}]))
        self.assertFalse(result["healthy"])
        self.assertEqual(result["session_counts"], {"qr_ready": 1})
        self.assertNotIn("PII", str(result))

    def test_bad_config(self):
        for url in ("http://example.com", self.root + "/api", self.root + "?token=x"):
            result = m.probe(url, "secret", get=lambda *_: self.fail("Unexpected network call"))
            self.assertFalse(result["healthy"])

    def test_cold_start(self):
        replies = iter([(503, None), (200, self.good),
                        (200, {"status": "ok", "version": "1"}), (200, [{"status": "ready"}])])
        result = m.probe(self.root, "secret", get=lambda *_: next(replies), sleep=lambda _: None)
        self.assertTrue(result["healthy"])

    def test_recovered_gateway_is_visible(self):
        replies = iter([(502, None), (503, None), (200, self.good),
                        (200, {"status": "ok", "version": "1"}), (200, [{"status": "ready"}])])
        result = m.probe(self.root, "secret", get=lambda *_: next(replies), sleep=lambda _: None)
        self.assertTrue(result["healthy"])
        self.assertEqual(result["gateway_errors"], {"502": 1, "503": 1})
        self.assertEqual(result["attempts"], 3)

    def test_summary_checks_live_engine_without_master_key(self):
        def run(status, data):
            def get(url, headers=None):
                if url.endswith("/health/ready"):
                    self.assertIsNone(headers)
                    return 200, self.good
                self.assertEqual(url, self.root + "/api/operations/summary")
                self.assertEqual(headers, {"Authorization": "Bearer private"})
                return status, data
            result = m.probe(self.root, "", get, sleep=lambda _: None, token="private", now=lambda: 900)
            self.assertNotIn("private", str(result))
            return result
        valid = {"at": 900000, "engineReady": 1, "version": 1, "ready": 1}
        self.assertTrue(run(200, valid)["healthy"])
        for modified in ({"engineReady": 0}, {"engineReady": True}, {"at": 1}, {"engineReady": None}):
            self.assertFalse(run(200, {**valid, **modified})["healthy"])
        self.assertEqual(run(403, None)["attempts"], 1)

    def test_alert_deduplication(self):
        self.assertIn("Failure alert", m.mail_reason(False, True, False, "", "schedule"))
        self.assertEqual("", m.mail_reason(False, False, False, "", "schedule"))
        self.assertIn("Failure alert", m.mail_reason(False, False, True, "", "schedule"))
        self.assertIn("Recovery alert", m.mail_reason(True, False, False, "", "schedule"))
        self.assertIn("Daily 24-hour summary", m.mail_reason(False, False, False, "30 15 * * *", "schedule"))
        self.assertIn("Manual", m.mail_reason(True, True, False, "", "workflow_dispatch"))

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo", "GITHUB_RUN_ID": "3"})
    def test_history_and_budget(self):
        def fetch(path):
            if "/jobs?" in path:
                return {"jobs": [{"steps": [{"name": "Probe health", "conclusion": "failure"},
                                           {"name": "Send report", "conclusion": "success"}]}]}
            return {"workflow_runs": [{"id": 3, "conclusion": "success", "created_at": "2026-12-31T00:00:00Z"},
                                      {"id": 2, "conclusion": "failure", "created_at": "2026-12-30T23:50:00Z"},
                                      {"id": 1, "conclusion": "success", "created_at": "2026-12-30T23:40:00Z"}]}
        now = dt.datetime(2026, 12, 31, tzinfo=dt.timezone.utc)
        prior, failed_mail, counts = m.history(now, fetch)
        self.assertFalse(prior)
        self.assertFalse(failed_mail)
        self.assertEqual(counts["total"], 2)
        self.assertIn("744/750", m.make_body({"healthy": True}, now, counts))

    @patch.dict(os.environ, {"OPENWA_REPORT_FROM": "source@example.com",
                             "OPENWA_REPORT_TO": "destination@example.com",
                             "OPENWA_SMTP_APP_PASSWORD": "mock password"})
    def test_smtp(self):
        calls = []
        class SMTP:
            def __init__(self, host, port, **kw):
                self.assertion = (host, port)
                calls.append(self.assertion)
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def login(self, sender, password): calls.append(("login", sender, password))
            def send_message(self, msg): calls.append(("send", msg["To"], msg["Subject"]))
        m.send_mail("Test", "Body", SMTP)
        self.assertEqual(calls[0], ("smtp.gmail.com", 465))
        self.assertEqual(calls[-1], ("send", "destination@example.com", "Test"))


if __name__ == "__main__":
    unittest.main()
