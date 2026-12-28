from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import agents
import app
import libraries
import media_connections
import processing_guards as guards


class ProcessingGuardTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = base / "data"
        self.roots = [base / "films", base / "music"]
        self.enterContext(patch.object(app, "DATA", self.data))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        flow = self.db.execute("SELECT id FROM flows").fetchone()[0]
        for root in self.roots:
            root.mkdir()
            with self.db:
                libraries.create(self.db, {"name": root.name, "path": str(root), "flow": flow})
                id_ = self.db.execute("SELECT id FROM libraries WHERE name=?", (root.name,)).fetchone()[0]
                self.db.execute("INSERT INTO jobs VALUES(?,?,?,?,'Queued','','')",
                                (root.name, "file", "flow", json.dumps(["Copy file"])))
                self.db.execute("INSERT INTO library_queue(job_id,library_id,library_uid) VALUES(?,?,'')", (root.name, id_))

    def next_job(self):
        with self.db:
            job, _ = agents.claim(self.db, app.CLAIM, self.data, agents.local_uid(), 0, 1e10, local=True)
        return job and job[0]

    def configure(self, **values):
        with self.db:
            guards.configure(self.db, values)

    def check(self, now=1000.0):
        return guards.check(app.db, self.data, now=now)

    def test_only_the_library_on_the_full_disk_waits_and_it_resumes(self):
        self.configure(space=True, minimumGb=10)
        free = {self.roots[0]: 9}
        with patch.object(guards, "free_space", lambda path: free.get(Path(path), 100) * guards.GIGABYTE):
            self.assertFalse(self.check())
            self.assertEqual(self.next_job(), "music")
            hold, = guards.details(self.db)["holds"]
            self.assertEqual((hold["library"], hold["kind"]), ("films", "space"))
            free[self.roots[0]] = 10.2
            self.assertFalse(self.check())
            free[self.roots[0]] = 11
            self.assertTrue(self.check())
        self.assertEqual(guards.details(self.db)["holds"], [])
        with self.db:
            self.db.execute("DELETE FROM jobs WHERE id='music'")
        self.assertEqual(self.next_job(), "films")

    def test_full_data_disk_stops_everything_even_a_forced_file(self):
        self.configure(space=True)
        with self.db:
            self.db.execute("INSERT INTO job_controls(job,forced) VALUES('films',1) ON CONFLICT(job) DO UPDATE SET forced=1")
        with patch.object(guards, "free_space", lambda path: 0 if Path(path) == self.data else 1e15):
            self.check()
        self.assertIsNone(self.next_job())

    def test_playback_holds_until_it_has_stopped_for_a_while(self):
        answers = {"/status/sessions": b'<MediaContainer size="1"><Video><Player state="playing"/></Video></MediaContainer>'}

        class Server(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("X-Plex-Token")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(answers[self.path])

            def log_message(self, *args):
                pass

        seen = []
        server = HTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with self.assertRaisesRegex(ValueError, "Connect Plex"):
            self.configure(watching=True)
        with self.db:
            media_connections.save(self.db, {"service": "Plex", "access_token": "token",
                                             "server_url": f"http://127.0.0.1:{server.server_port}"})
        self.configure(watching=True, resumeMinutes=5)
        self.check(1000)
        self.assertEqual(guards.details(self.db)["holds"][0]["reason"], "Plex is playing 1 stream")
        self.assertIsNone(self.next_job())
        self.assertEqual(seen, [("/status/sessions", "token")])
        answers["/status/sessions"] = answers["/status/sessions"].replace(b"playing", b"paused")
        self.check(1200)
        self.assertIsNone(self.next_job())
        self.assertTrue(self.check(1301))
        self.assertIsNotNone(self.next_job())

    def test_a_silent_media_server_does_not_stop_the_queue(self):
        with self.db:
            media_connections.save(self.db, {"service": "Jellyfin", "access_token": "token",
                                             "server_url": "http://127.0.0.1:9"})
        self.configure(watching=True)
        self.check()
        self.assertIn("Could not ask Jellyfin", guards.details(self.db)["problems"][0])
        self.assertIsNotNone(self.next_job())

    def test_jellyfin_counts_only_running_streams(self):
        sessions = [{"NowPlayingItem": {"Name": "x"}, "PlayState": {"IsPaused": False}},
                    {"NowPlayingItem": {"Name": "y"}, "PlayState": {"IsPaused": True}}, {"UserName": "idle"}]

        class Reply:
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self): return json.dumps(sessions).encode()

        with patch.object(guards, "urlopen", return_value=Reply()):
            for service in ("Jellyfin", "Emby"):
                self.assertEqual(guards.playing(service, {"server_url": "http://x", "access_token": "t"}), 1)


if __name__ == "__main__":
    unittest.main()
