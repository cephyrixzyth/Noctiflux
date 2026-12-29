from contextlib import closing
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import app
import event_hooks as events
import public_tasks
import tasks


class EventHookTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(app, "DATA", base / "data"))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        self.got, self.answers = [], []
        case = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                case.got.append((self.path, dict(self.headers), self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(case.answers.pop(0) if case.answers else 200)
                self.end_headers()

            def log_message(self, *_):
                pass
        server = self.enterContext(HTTPServer(("127.0.0.1", 0), Handler))
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.address = f"http://127.0.0.1:{server.server_port}"

    def configure(self, **values):
        with self.db:
            return events.configure(self.db, {"action": "save-address", **values})["uid"]

    def task(self, uid, trigger="File process success", **values):
        with self.db:
            return tasks.save(self.db, {"name": trigger, "trigger": trigger, "action": events.ACTION, "script": uid, **values})

    def states(self):
        return self.db.execute("SELECT status,attempts,detail FROM event_deliveries ORDER BY created").fetchall()

    def test_a_finished_file_is_sent_with_a_signature_and_without_shared_variables(self):
        uid = self.configure(name="Home", url=self.address + "/hook?token=1", secret="secret", headers={"Authorization": "Bearer abc"})
        self.task(uid)
        with self.db:
            self.db.execute("INSERT INTO jobs(id,name,status) VALUES('0123456789abcdef0123456789abcdef','film.mkv','Running')")
            self.db.execute("UPDATE jobs SET status='Complete'")
        with patch.object(tasks, "unique_global_variables", lambda con: {"Password": "hidden"}):
            tasks.dispatch(self.db, data=app.DATA)
        events.deliver(app.db)
        (path, headers, body), = self.got
        sent = json.loads(body)
        self.assertEqual((path, sent["event"], headers["Authorization"], headers["X-Noctiflux-Event"]), ("/hook?token=1", "file.succeeded", "Bearer abc", "file.succeeded"))
        self.assertIn("film.mkv", json.dumps(sent["file"]))
        self.assertNotIn(b"hidden", body)
        expected = hmac.new(b"secret", headers["X-Noctiflux-Timestamp"].encode() + b"." + body, hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-Noctiflux-Signature"], "sha256=" + expected)
        self.assertEqual(self.states(), [("Delivered", 1, "")])

    def test_a_server_error_is_tried_again_and_a_wrong_address_is_not(self):
        uid = self.configure(name="Home", url=self.address)
        with self.db:
            events.configure(self.db, {"action": "try-address", "uid": uid})
        self.answers = [503, 404]
        self.assertAlmostEqual(events.deliver(app.db), 30, delta=2)
        self.assertEqual(self.states(), [("Waiting", 1, "The address answered with 503")])
        events.deliver(app.db)
        self.assertEqual(len(self.got), 1)
        self.assertIsNone(events.deliver(app.db, now=time.time() + 60))
        self.assertEqual(self.states(), [("Failed", 2, "The address answered with 404")])

    def test_an_address_that_never_answers_is_given_up(self):
        uid = self.configure(name="Home", url="http://127.0.0.1:1")
        with self.db:
            events.configure(self.db, {"action": "try-address", "uid": uid})
        for _ in range(len(events.RETRIES) + 1):
            events.deliver(app.db, now=time.time() + 86400)
        (status, attempts, _), = self.states()
        self.assertEqual((status, attempts), ("Failed", len(events.RETRIES) + 1))

    def test_secrets_stay_on_the_server_and_do_not_follow_to_another_one(self):
        uid = self.configure(name="Home", url=self.address + "/private-path", secret="s3cret", headers={"X-Key": "val-ue"})
        shown, stored = json.dumps(events.snapshot(self.db)), self.db.execute("SELECT document FROM event_addresses").fetchone()[0]
        for text in (shown, stored):
            for hidden in ("private-path", "s3cret", "val-ue"):
                self.assertNotIn(hidden, text)
        self.configure(uid=uid, name="Home 2")
        entry, = events.snapshot(self.db)
        self.assertEqual((entry["name"], entry["hasSecret"], entry["headers"]), ("Home 2", True, ["X-Key"]))
        self.configure(uid=uid, name="Home 2", url="http://elsewhere.test/")
        entry, = events.snapshot(self.db)
        self.assertEqual((entry["hasSecret"], entry["headers"]), (False, []))

    def test_wrong_settings_are_refused(self):
        self.configure(name="Home", url=self.address)
        for wrong in ({"name": "", "url": self.address}, {"name": "home", "url": self.address}, {"name": "a", "url": "ftp://x"}, {"name": "a", "url": "http://a b"}, {"name": "a", "url": "http://x:99999"},
                      {"name": "a", "url": "http://u:p@x"}, {"name": "a", "url": self.address, "headers": {"Host": "x"}}, {"name": "a", "url": self.address, "headers": {"A": "x\r\nB: y"}}, {"name": "a"}):
            with self.subTest(wrong), self.assertRaises(ValueError):
                self.configure(**wrong)
        with self.assertRaisesRegex(ValueError, "address to send to"):
            self.task("nothing")

    def test_an_address_in_use_stays_and_the_task_survives_a_change_through_the_api(self):
        uid = self.configure(name="Home", url=self.address)
        self.task(uid)
        with self.assertRaisesRegex(ValueError, "File process success"), self.db:
            events.configure(self.db, {"action": "remove-address", "uid": uid})
        record = public_tasks.catalog(self.db)[0]
        model = public_tasks.document(self.db, record, public_tasks.library_refs(self.db))
        public_tasks.save(self.db, {**model, "name": "Renamed"})
        self.assertEqual(self.db.execute("SELECT name,action,script FROM system_tasks").fetchall(), [("Renamed", events.ACTION, uid)])
        with self.db:
            self.db.execute("DELETE FROM system_tasks")
            events.configure(self.db, {"action": "remove-address", "uid": uid})
        self.assertEqual(events.snapshot(self.db), [])


if __name__ == "__main__":
    unittest.main()
