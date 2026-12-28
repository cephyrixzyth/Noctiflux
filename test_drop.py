import gzip
import http.client
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
from urllib.parse import quote, urlencode
from uuid import UUID, uuid4
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import drop
import drop_retention
import native_files
from operations import apply


class DropHTTPTests(unittest.TestCase):

    def test_owned_upload_identity_is_rebound_after_full_backup_restore(self):
        import app
        import backup

        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        data = temp / "data"
        with patch.object(app, "DATA", data):
            app.setup()
            con = self.enterContext(closing(app.db()))
        owner, job, stored = (uuid4() for _ in range(3))
        relative = f"file-drop-users/{owner}/unprocessed/{job}/{stored}.txt"
        snapshot = data / job.hex / "input"
        snapshot.parent.mkdir()
        snapshot.write_bytes(b"FileDrop backup fixture")
        with con:
            con.execute("INSERT INTO jobs(id,name,status) VALUES(?,?,?)", (job.hex, "upload.txt", "Queued"))
            con.execute("INSERT INTO drop_owners(job,user,cost) VALUES(?,?,0)", (job.hex, owner.hex))
            con.execute("INSERT INTO drop_submissions(job,digest,relative) VALUES(?,?,?)",
                        (job.hex, uuid4().hex, relative))
        before = drop_retention.OwnedUpload.create(data, job.hex, owner.hex, relative)
        archive, restored = temp / "backup.zip", temp / "restored"
        backup.backup(data, archive)
        backup.restore(archive, restored)
        after = drop_retention.OwnedUpload.load(restored, job.hex, owner=owner.hex, relative=relative)
        self.assertTrue(after.exists())
        self.assertNotEqual(before.record["identity"], after.record["identity"])
        self.assertEqual(after.path.read_bytes(), snapshot.read_bytes())
        replaced = after.path.with_name("replacement.txt")
        replaced.write_bytes(b"replacement")
        replaced.replace(after.path)
        with self.assertRaisesRegex(ValueError, "source was replaced"):
            after.remove_source()
        self.assertEqual(after.path.read_bytes(), b"replacement")


    def test_result_media_type_preserves_recorded_type_and_outer_compression(self):
        self.assertEqual(drop.result_mime_type("diagram.svg", None), "image/svg+xml")
        self.assertEqual(drop.result_mime_type("picture.png.gz", None), "application/gzip")
        self.assertEqual(drop.result_mime_type("picture.png", "image/webp"), "image/webp")
        self.assertIsNone(drop.result_mime_type(None, None))

    def test_reference_download_name_uses_original_base_and_final_extension(self):
        for output, original, expected in (
            ("/processed/random/index.mp4", "Clip.mov", "Clip.mp4"),
            ("/processed/audio.wav.gz", "audio.wav", "audio.gz"),
            ("/processed/archive.tar.gz", "fixture.tar.bz2", "fixture.tar.gz"),
            ("/processed/output", "Clip.mov", "Clip"),
            ("/processed/item.webp", "Café 2026.JPG", "Café 2026.webp"),
            ("/processed/item.zip", "", "item.zip"),
        ):
            with self.subTest(output=output, original=original):
                self.assertEqual(drop.download_name(output, original), expected)

    def test_storage_alias_is_bound_to_the_upload_and_preserves_receipt_names(self):
        owner, job, identifier = (uuid4() for _ in range(3))
        original = "Café.wav"
        relative = f"file-drop-users/{owner}/unprocessed/{job}/{identifier}.wav"
        storage = drop.storage_relative(relative, owner.hex, job.hex)
        self.assertEqual(storage.as_posix(), relative)
        self.assertIsNone(drop.storage_relative(relative, uuid4().hex, job.hex))
        self.assertIsNone(drop.storage_relative(relative, owner.hex, uuid4().hex))
        self.assertIsNone(drop.storage_relative(relative.replace("unprocessed", "processed"), owner.hex, job.hex))
        self.assertIsNone(drop.storage_relative(relative + "/another.wav", owner.hex, job.hex))
        self.assertEqual(drop.receipt_name(f"{identifier}.mp3", original, storage), "Café.mp3")
        self.assertEqual(drop.receipt_name("Explicit.mp3", original, storage), "Explicit.mp3")

    def test_reference_download_recovers_retained_failed_upload_for_owner(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def db():
            return sqlite3.connect(root / "queue.sqlite")

        job = uuid4()
        with closing(db()) as con, con:
            con.executescript("""
                CREATE TABLE flows(id INTEGER PRIMARY KEY,name,steps);
                CREATE TABLE jobs(id TEXT PRIMARY KEY,name,flow,status,result);
                CREATE TABLE report_jobs(job TEXT PRIMARY KEY,input_bytes,output_bytes,finished);
                CREATE TABLE library_output_paths(job TEXT PRIMARY KEY,path TEXT NOT NULL);
                INSERT INTO flows VALUES(1,'Fixture','[]');
            """)
            drop.setup(con)
            drop.publish(con, {"flow":1,"published":True})
            publication, = con.execute("SELECT uid FROM drop_flows").fetchone()
            con.execute("UPDATE drop_policy SET required=1")
            cookies = []
            owners = ("owner@invalid.test", "visitor@invalid.test")
            for email in owners:
                self.assertTrue(drop.accounts.register(con, email, "", "FixturePassword9!"))
                cookies.append("hf_drop=" + drop.accounts.login(con, email, "FixturePassword9!"))
            owner, visitor = [con.execute("SELECT id FROM drop_users WHERE email=?", (email,)).fetchone()[0]
                              for email in owners]
            con.execute("INSERT INTO jobs VALUES(?,?,'Fixture','Queued','')", (job.hex, "Source file.txt"))
            con.execute("INSERT INTO drop_owners VALUES(?,?,0)", (job.hex, owner))
            con.execute("INSERT INTO drop_submissions(digest,job,flow_uid) VALUES(?,?,?)",
                        (uuid4().hex,job.hex,publication))
        snapshot = root / job.hex / "input"
        snapshot.parent.mkdir()
        snapshot.write_bytes(b"Original fixture")

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), drop.handler(db, root, threading.Event())))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def get(path, cookie):
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as client:
                client.request("GET", path, headers={"Cookie":cookie})
                response = client.getresponse()
                return response.status, response.getheader("Content-Disposition"), response.read()

        def download(cookie):
            return get(f"/download/{job}",cookie)

        def history(user):
            with closing(db()) as con:
                return [item["name"] for items in drop.file_drop_histories(con, user, root).values() for item in items]

        self.assertEqual(download(cookies[0])[0], 404)
        with closing(db()) as con, con:
            con.execute("UPDATE jobs SET status='Failed' WHERE id=?", (job.hex,))
        self.assertEqual(download(cookies[0]),
                         (200, "attachment; filename*=UTF-8''Source%20file.txt", b"Original fixture"))
        self.assertEqual(download(cookies[1])[0], 401)
        self.assertEqual(history(owner), ["Source file.txt"])
        self.assertEqual(history(visitor), [])
        snapshot.unlink()
        self.assertEqual(history(owner), [])
        self.assertEqual(download(cookies[0])[0], 404)

        storage_id = uuid4()
        owner_uid = str(UUID(owner))
        relative = f"file-drop-users/{owner_uid}/unprocessed/{job}/{storage_id}.txt"
        output = root / "file-drop-users" / owner_uid / "processed" / str(job) / "Renamed.md"
        output.parent.mkdir(parents=True)
        output.write_bytes(b"Previous publication")
        with closing(db()) as con, con:
            con.execute("UPDATE drop_submissions SET relative=? WHERE job=?", (relative, job.hex))
            con.execute("UPDATE jobs SET status='Complete',result=? WHERE id=?", (output.name, job.hex))
            con.execute("UPDATE jobs SET status='Queued',result='' WHERE id=?", (job.hex,))
        previous = (200, "attachment; filename*=UTF-8''Source%20file.md", b"Previous publication")
        self.assertEqual(download(cookies[0]), previous)
        self.assertEqual(download(cookies[1])[0], 401)
        with closing(db()) as con, con:
            con.execute("UPDATE jobs SET status='Failed' WHERE id=?", (job.hex,))
        self.assertEqual(download(cookies[0]), previous)
        output.unlink()
        snapshot.write_bytes(b"Original fixture")
        output.symlink_to(snapshot)
        self.assertEqual(download(cookies[0]),
                         (200, "attachment; filename*=UTF-8''Source%20file.txt", b"Original fixture"))
        with closing(db()) as con, con:
            upload = drop_retention.OwnedUpload.create(root, job.hex, owner, relative)
            con.execute("INSERT INTO library_output_paths VALUES(?,?)", (job.hex, "/agent-temp/unavailable.txt"))
        self.assertEqual(download(cookies[0])[0], 404)
        self.assertEqual(download(cookies[1])[0], 401)
        with closing(db()) as con, con:
            con.execute("UPDATE library_output_paths SET path=? WHERE job=?", (str(upload.path), job.hex))
        self.assertEqual(download(cookies[0]),
                         (200, "attachment; filename*=UTF-8''Source%20file.txt", b"Original fixture"))
        self.assertEqual(download(cookies[1])[0], 401)
        replacement = upload.path.with_name("replacement.txt")
        replacement.write_bytes(b"Replacement fixture")
        replacement.replace(upload.path)
        self.assertEqual(download(cookies[0])[0], 404)
        with closing(db()) as con, con:
            con.execute("DELETE FROM drop_submissions WHERE job=?", (job.hex,))
            self.assertFalse(con.execute("SELECT 1 FROM drop_previous_outputs WHERE job=?", (job.hex,)).fetchone())

    def test_history_previews_use_output_type_and_retained_thumbnails(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        con = self.enterContext(closing(sqlite3.connect(root / "queue.sqlite")))
        con.executescript("""
            CREATE TABLE flows(id INTEGER PRIMARY KEY,name,steps);
            CREATE TABLE jobs(id TEXT PRIMARY KEY,name,flow,status,result);
            CREATE TABLE report_jobs(job TEXT PRIMARY KEY,input_bytes,output_bytes,finished);
            CREATE TABLE file_thumbnails(job TEXT PRIMARY KEY,image BLOB NOT NULL);
            INSERT INTO flows VALUES(1,'Preview fixture','[]');
        """)
        drop.setup(con)
        drop.publish(con, {"flow":1, "published":True})
        publication, = con.execute("SELECT uid FROM drop_flows").fetchone()
        resize, document, expired, failed = (uuid4().hex for _ in range(4))

        older = [uuid4().hex for _ in range(8)]
        cases = [(key, "Earlier file", "Failed", "", False) for key in older] + [
                 (resize, "Source.dat", "Complete", "Result.png", True),
                 (document, "Document.png", "Complete", "Result.txt", True),
                 (expired, "Expired.png", "Complete", "Expired.png", False),
                 (failed, "Failed.png", "Failed", "", False)]
        for key, name, status, result, output_written in cases:
            con.execute("INSERT INTO jobs VALUES(?,?,'Preview fixture',?,?)", (key,name,status,result))
            con.execute("INSERT INTO drop_owners VALUES(?,'fixture-owner',0)", (key,))
            con.execute("INSERT INTO drop_submissions(digest,job,flow_uid) VALUES(?,?,?)", (key,key,publication))
            if output_written or status == "Failed":
                (root / key).mkdir()
                filename = "output" if output_written else "input"
                (root / key / filename).write_bytes(b"Fixture bytes")
        con.executemany("INSERT INTO file_thumbnails VALUES(?,?)",
                        [(expired,b"Native WebP"), (resize,b"Result WebP"), (failed,b"Historical WebP")])

        def history(mode):
            drop.publish(con, {"action":"preview-mode", "flow":1, "mode":mode})
            return {job["id"]:job for job in drop.file_drop_histories(con,"fixture-owner",root)[1,publication]}

        images = history(1)
        self.assertEqual(images[resize]["mime_type"], "image/png")
        self.assertEqual(images[document]["mime_type"], "text/plain")
        self.assertTrue(images[resize]["image_available"])
        self.assertFalse(images[document]["image_available"])
        self.assertTrue(images[document]["output_available"])
        thumbnails = history(2)
        self.assertNotIn(expired, thumbnails)
        self.assertEqual(len(thumbnails), 10)
        self.assertNotIn(older[0], thumbnails)
        self.assertIn(older[1], thumbnails)
        self.assertTrue(thumbnails[resize]["thumbnail_available"])
        self.assertFalse(thumbnails[failed]["thumbnail_available"])
        self.assertNotIn("thumbnail_available", history(0)[resize])

    @unittest.skipUnless(drop.drop_multipart.AVAILABLE, "Requires the FileDrop multipart parser")
    def test_signed_upload_field_rejections_preserve_native_response_types(self):
        from interchange import from_native

        data = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def db():
            return sqlite3.connect(data / "queue.sqlite")

        entry, finish = str(uuid4()), str(uuid4())
        document = {
            "name":"Fixture", "id":str(uuid4()), "kind": "drop",
            "fields":[{"name":"Scale","variable":"scale","type":"number","data":{"min":2,"max":5}}],
            "steps":[
                {"id":entry,"element":"file.input","type":"source","settings":{},
                 "inputs":0,"outputs":1,"links":[{"input":1,"output":1,"target":finish}]},
                {"id":finish,"element":"flow.complete","type":"logic","settings":{},
                 "inputs":1,"outputs":0,"links":[]},
            ],
        }
        steps = json.dumps(from_native(document)["steps"])
        with closing(db()) as con, con:
            con.executescript("""
                CREATE TABLE flows(id INTEGER PRIMARY KEY,name,steps);
                CREATE TABLE jobs(id TEXT PRIMARY KEY,name,flow,steps,status,stage,result);
            """)
            drop.setup(con)
            con.execute("INSERT INTO flows VALUES(1,'Fixture',?)", (steps,))
            drop.publish(con, {"flow":1,"published":True})
            publication, = con.execute("SELECT uid FROM drop_flows").fetchone()
            con.execute("UPDATE drop_policy SET required=1,initial_tokens=12")
            drop.accounts.register(con,"fixture@invalid.test","","FixturePassword9!")
            token = drop.accounts.login(con,"fixture@invalid.test","FixturePassword9!")
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1",0),drop.handler(db,data,threading.Event())))
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)

        def request(route, body, headers):
            with closing(http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=5)) as client:
                client.request("POST",route,body,{"Cookie":"hf_drop="+token,**headers})
                response=client.getresponse()
                return response.status,response.headers.get_content_type(),response.read()

        def multipart(fields):
            boundary = "hf-fields-fixture"
            form = {drop.drop_multipart.PROOF_FIELD:drop.accounts.form_token(token),**fields}
            body = b"".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
                             for key,value in form.items())
            body += (f'--{boundary}\r\nContent-Disposition: form-data; name="File"; filename="fixture.txt"\r\n'
                     f'Content-Type: text/plain\r\n\r\nfixture\r\n--{boundary}--\r\n').encode()
            return request(f"/service/upload/{publication}",body,
                           {"Content-Type":"multipart/form-data; boundary="+boundary})

        self.assertEqual(multipart({}), (400,"application/json",b'"Missing field: Scale"'))
        self.assertEqual(multipart({"field_scale":"int:9"}), (400,"application/json",b'"Invalid field: Scale"'))
        self.assertEqual(multipart({"field_scale":"int:3","field_note":"Undeclared"}), (401,"text/plain",b""))
        status, _, detail = request("/submit",b"fixture",{"Content-Type":"application/octet-stream",
                         "X-Filename":"fixture.txt","X-Flow":"1","X-Fields":quote('{"scale":9}')})
        self.assertEqual(status,400)
        self.assertEqual(json.loads(detail),{"error":"Scale: Value is outside the allowed range"})
        with closing(db()) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM jobs").fetchone(), (0,))
            self.assertEqual(con.execute("SELECT tokens FROM drop_users").fetchone(), (12,))

    @unittest.skipUnless(drop.drop_multipart.AVAILABLE, "Requires the FileDrop multipart parser")
    def test_multipart_stream_accepts_split_boundaries_and_requires_a_complete_form(self):
        class ShortReads(io.BytesIO):
            def read(self, count):
                return super().read(min(count, 11))

        boundary = b"filedrop-form-boundary"
        payload = b"first line\r\nsecond line\x00\xff"
        content = (
            b'--filedrop-form-boundary\r\n'
            b'Content-Disposition: form-data; name="__RequestVerificationToken"\r\n\r\n'
            b'sample-proof\r\n--filedrop-form-boundary\r\n'
            b'Content-Disposition: form-data; name="File"; filename="test.bin"\r\n'
            b'Content-Type: application/octet-stream\r\n\r\n'
            + payload + b'\r\n--filedrop-form-boundary\r\n'
            b'Content-Disposition: form-data; name="field_selection"\r\n\r\n'
            b'int:17\r\n'
        )
        ending = b"--" + boundary + b"--\r\n"
        mime = "multipart/form-data; boundary=" + boundary.decode()
        with io.BytesIO() as sink:
            result = drop.drop_multipart.read_form(
                ShortReads(content+ending), len(content+ending), mime, sink, len(payload))
            self.assertEqual(result, ("test.bin", len(payload), "sample-proof", {"selection":17}))
            self.assertEqual(sink.getvalue(), payload)
        with self.assertRaisesRegex(ValueError, "Incomplete multipart upload"), io.BytesIO() as sink:
            drop.drop_multipart.read_form(ShortReads(content), len(content), mime, sink, len(payload))
        with self.assertRaisesRegex(ValueError, "File size exceeds"), io.BytesIO() as sink:
            drop.drop_multipart.read_form(
                ShortReads(content+ending), len(content+ending), mime, sink, len(payload)-1)

    def test_live_stream_follows_each_page_and_stays_with_its_account(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("drop_accounts.urlopen", side_effect=OSError))

        def db():
            return sqlite3.connect(data / "queue.sqlite", timeout=5)

        with closing(db()) as con, con:
            con.executescript("""
                CREATE TABLE flows(id INTEGER PRIMARY KEY,name TEXT,steps TEXT);
                CREATE TABLE jobs(id TEXT PRIMARY KEY,name,flow,status,result);
                CREATE TABLE report_jobs(job TEXT PRIMARY KEY,input_bytes,output_bytes,finished);
                INSERT INTO flows VALUES(1,'FileDrop: First Flow','[]'),(2,'Second Flow','[]');
            """)
            drop.setup(con)
            for key in (1, 2):
                drop.publish(con, {"flow":key,"published":True})
            first, second = [row[0] for row in con.execute("SELECT uid FROM drop_flows ORDER BY flow")]
            con.execute("UPDATE drop_policy SET required=1,initial_tokens=5")
            cookies = []
            for email in ("event-owner@invalid.test", "event-other@invalid.test"):
                self.assertTrue(drop.accounts.register(con, email, email, "OldPass123!"))
                cookies.append("hf_drop=" + drop.accounts.login(con, email, "OldPass123!"))
            other_session = "hf_drop=" + drop.accounts.login(con, "event-owner@invalid.test", "OldPass123!")
            self.assertNotEqual(other_session, cookies[0])
            owner = con.execute("SELECT id FROM drop_users WHERE email='event-owner@invalid.test'").fetchone()[0]

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), drop.handler(db, data, threading.Event())))
        server.retired = threading.Event()
        server.daemon_threads = False
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.retired.set)

        def connect(path, cookie=None):
            client = self.enterContext(closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=6)))
            headers = {"Cookie":cookie} if cookie else {}
            client.request("GET", path, headers=headers)
            response = self.enterContext(closing(client.getresponse()))
            return response

        def event(response, expected, *, exclude=()):
            for _ in range(16):
                line = response.readline()
                self.assertTrue(line, expected)
                self.assertNotIn(line, [f"event: {name}\n".encode() for name in exclude])
                if line == b"event: " + expected.encode() + b"\n":
                    data = response.readline()
                    self.assertTrue(data.startswith(b"data: "))
                    self.assertEqual(response.readline(), b"\n")
                    return data[6:-1].decode()
            self.fail("Missing event " + expected)

        page = str(uuid4())
        self.assertEqual(connect("/sse", cookies[0]).status, 400)
        signed_out = connect("/sse?uid="+page)
        self.assertEqual((signed_out.status, signed_out.getheader("Location")), (302, "/login"))
        stream = connect("/sse?uid="+page, cookies[0])
        self.assertEqual(stream.status, 200)
        self.assertEqual(stream.getheader("Content-Type"), "text/event-stream")
        self.assertEqual(stream.readline(), b": keep-alive\n")
        self.assertEqual(stream.readline(), b"\n")
        self.assertEqual(connect("/sse?uid="+page, cookies[1]).status, 401)
        route = "/api/rflow/"
        self.assertEqual(connect(route + first + "/files", cookies[0]).status, 400)
        self.assertEqual(connect(route + "first-flow/" + page, cookies[0]).status, 404)
        self.assertEqual(connect(route + first + "/" + str(uuid4()), cookies[0]).status, 404)
        self.assertEqual(connect(route + second + "/" + page, cookies[1]).status, 404)
        other_page, foreign_page = str(uuid4()), str(uuid4())
        sibling = connect("/sse?uid=" + other_page, other_session)
        foreign = connect("/sse?uid=" + foreign_page, cookies[1])
        for response in (sibling, foreign):
            self.assertEqual(response.status, 200)
            self.assertEqual(response.readline(), b": keep-alive\n")
            self.assertEqual(response.readline(), b"\n")
        for uid, target, cookie in ((first, page, cookies[0]), (second, other_page, other_session),
                                    (first, foreign_page, cookies[1])):
            self.assertEqual(connect(route + uid + "/" + target, cookie).status, 204)

        def state(response, **options):
            return json.loads(event(response, "flow-state", **options))

        self.assertEqual(state(stream), {"flow": 1, "history": [], "price": 0})
        self.assertEqual(state(sibling), {"flow": 2, "history": [], "price": 0})
        self.assertEqual(state(foreign), {"flow": 1, "history": [], "price": 0})

        job = uuid4().hex
        (data / job).mkdir()
        (data / job / "input").write_bytes(b"Retained fixture input")
        with closing(db()) as con, con:
            con.execute("UPDATE drop_users SET tokens=3 WHERE id=?", (owner,))
            con.execute("INSERT INTO jobs VALUES(?,'<video>.txt','First','Queued','')", (job,))
            con.execute("INSERT INTO drop_owners VALUES(?,?,2)", (job,owner))
            con.execute("INSERT INTO drop_submissions(digest,job,flow_uid) VALUES('fixture',?,?)", (job,first))
        self.assertEqual(event(stream, "token-count"), "3")
        self.assertEqual([(item["id"], item["name"], item["status"]) for item in state(stream)["history"]],
                         [(job, "<video>.txt", "Queued")])
        # The other tab shows another blueprint, so only the balance changes there.
        self.assertEqual(event(sibling, "token-count", exclude=("flow-state",)), "3")

        with closing(db()) as con, con:
            con.execute("UPDATE jobs SET status='Failed' WHERE id=?", (job,))
        self.assertEqual(event(stream, "token-count"), "5")
        self.assertEqual([item["status"] for item in state(stream)["history"]], ["Failed"])
        self.assertEqual(event(sibling, "token-count", exclude=("flow-state",)), "5")
        self.assertEqual(connect(route + first + "/" + other_page, other_session).status, 204)
        self.assertEqual([item["id"] for item in state(sibling)["history"]], [job])

        with closing(db()) as con, con:
            con.execute("UPDATE drop_users SET tokens=7 WHERE email='event-other@invalid.test'")
        self.assertEqual(event(foreign, "token-count", exclude=("flow-state",)), "7")

        with closing(db()) as con, con:
            con.execute("DELETE FROM drop_sessions WHERE user=?", (owner,))
        self.assertEqual(event(stream, "signout"), "{}")
        self.assertEqual(event(sibling, "signout"), "{}")

    def test_visitors_without_an_account_are_limited_per_address(self):
        import drop_limits

        clock = self.enterContext(patch.object(drop_limits.time, "monotonic", return_value=1000.0))
        visitors = drop_limits.Visitors(2)
        self.assertEqual([visitors.admit("203.0.113.9") for _ in range(3)], [0, 0, 3600])
        self.assertEqual(visitors.admit("::ffff:203.0.113.9"), 3600)
        self.assertEqual(visitors.admit("203.0.113.10"), 0)
        clock.return_value += 3599.5
        self.assertEqual(visitors.admit("203.0.113.9"), 1)
        clock.return_value += 1
        self.assertEqual(visitors.admit("203.0.113.9"), 0)
        self.assertEqual([visitors.admit("2001:db8:1:2::" + end) for end in ("1", "2", "3")][-1], 3600)
        self.assertEqual(visitors.admit("2001:db8:1:3::1"), 0)
        self.assertEqual([drop_limits.Visitors(0).admit("203.0.113.9") for _ in range(9)], [0] * 9)
        with patch.object(drop_limits, "TRACKED", 3):
            for last in range(9):
                visitors.admit(f"198.51.100.{last}")
            self.assertEqual(len(visitors._seen), 3)
        self.assertEqual([drop_limits.read(text) for text in (None, "", "0", "25")], [100, 100, 0, 25])
        for text in ("-1", "many", "1.5"):
            with self.assertRaisesRegex(ValueError, "NOCTIFLUX_DROP_HOURLY_LIMIT"):
                drop_limits.read(text)

    def test_raw_uploads_without_an_account_stop_at_the_hourly_limit(self):
        self.enterContext(patch("drop_limits.HOURLY", 2))
        self.enterContext(patch("drop_accounts.urlopen", side_effect=OSError))
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def db():
            return sqlite3.connect(data / "queue.sqlite", timeout=5)

        with closing(db()) as con, con:
            con.executescript("""
                CREATE TABLE flows(id INTEGER PRIMARY KEY,name TEXT,steps TEXT);
                CREATE TABLE jobs(id TEXT PRIMARY KEY,name,flow,steps,status,stage,result);
                INSERT INTO flows VALUES(1,'Compress','["Gzip compress"]');
            """)
            drop.setup(con)
            drop.publish(con, {"flow": 1, "published": True})
            drop.publish(con, {"action": "upload-limits", "flow": 1, "extensions": ["txt", "bin"], "max_bytes": None})
            con.execute("UPDATE drop_policy SET required=1")
            drop.accounts.register(con, "member@invalid.test", "", "FixturePassword9!")
            member = drop.accounts.login(con, "member@invalid.test", "FixturePassword9!")
            con.execute("UPDATE drop_policy SET required=0")
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), drop.handler(db, data, threading.Event())))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def submit(name, body=b"fixture", **headers):
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as client:
                client.request("POST", "/submit", body, {"Content-Type": "application/octet-stream", "X-Flow": "1",
                                                         "X-Filename": name, **headers})
                response = client.getresponse()
                return response.status, response.getheader("Retry-After"), json.loads(response.read())

        # A file that the blueprint does not take is turned away without using up a submission.
        self.assertEqual(submit("picture.jpg")[0], 400)
        self.assertEqual([submit("note.txt")[0] for _ in range(2)], [201, 201])
        # The sender still gets the answer while most of a large file is on its way.
        for body in (b"fixture", bytes(4 * 1024 * 1024)):
            self.assertEqual(submit("large.bin", body), (429, "3600", {
                "error": "Too many files from this address. Try again in 60 minutes."}))
        # Another address in a header is not believed without a trusted proxy.
        self.assertEqual(submit("note.txt", **{"X-Forwarded-For": "203.0.113.9"})[0], 429)
        with patch("desk_gate.RELAYS", drop.desk_gate.read_relays("127.0.0.1")):
            self.assertEqual(submit("note.txt", **{"X-Forwarded-For": "203.0.113.9"})[0], 201)
        self.assertEqual([submit("note.txt", Cookie="hf_drop=" + member)[0] for _ in range(3)], [201] * 3)
        with closing(db()) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM jobs").fetchone(), (6,))

    def test_seven_day_file_retention_is_confined_to_owned_terminal_jobs(self):
        now = datetime(2025, 2, 20, 9).timestamp()
        cutoff = datetime(2025, 2, 13, 9).timestamp()
        stale, fresh = cutoff - 86400, cutoff + 3600
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        data = base / "data"
        data.mkdir()
        db_path = base / "queue.sqlite"
        owner, other = str(uuid4()), str(uuid4())

        def db():
            return sqlite3.connect(db_path)

        def file(path, created):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
            if sys.platform == "darwin":
                with path.open("rb") as source:
                    native_files.set_darwin_creation_ns(source.fileno(), int(created * 1_000_000_000))
            else:
                os.utime(path, (created, created))
            return path

        def job(con, status, user=owner):
            uid = uuid4()
            con.execute("INSERT INTO jobs VALUES(?,?)", (uid.hex, status))
            if user:
                con.execute("INSERT INTO drop_owners VALUES(?,?)", (uid.hex, user))
            return uid

        with closing(db()) as con, con:
            con.executescript("""CREATE TABLE jobs(id TEXT PRIMARY KEY,status TEXT);
                CREATE TABLE drop_owners(job TEXT PRIMARY KEY,user TEXT);
                CREATE TABLE drop_submissions(digest TEXT PRIMARY KEY,job TEXT UNIQUE NOT NULL);
                CREATE TABLE failure_runs(job TEXT,status TEXT);""")
            expired = job(con, "Complete")
            second = job(con, "Complete", other)
            running = job(con, "Running")
            failed = job(con, "Failed")
            anonymous = job(con, "Complete", None)
            swapped = job(con, "Complete")
            racing = job(con, "Complete")
            con.execute("INSERT INTO failure_runs VALUES(?, 'Pending')", (failed.hex,))
        expired_input = file(data / expired.hex / "input", cutoff)
        expired_output = file(data / expired.hex / "output", stale)
        user = data / "file-drop-users" / owner
        expired_copy = file(user / "processed" / str(expired) / "old.png", stale)
        expired_upload = file(user / "unprocessed" / str(expired) / "original.png", stale)
        outside = file(base / "external" / "input", stale)
        (data / swapped.hex).symlink_to(outside.parent, target_is_directory=True)
        (data / expired.hex / "external-link").symlink_to(outside)
        surviving = [
            file(user / "processed" / str(expired) / "fresh.png", fresh),
            file(data / second.hex / "output", fresh),
            file(data / running.hex / "input", stale),
            file(data / failed.hex / "input", stale),
            file(data / anonymous.hex / "output", stale),
            file(data / racing.hex / "input", stale),
            file(data / expired.hex / "events.json", stale),
            file(data / "unrelated.txt", stale),
            outside,
        ]
        scan = drop_retention.directory_candidates

        def requeue(root, current, until, stack):
            candidates = scan(root, current, until, stack)
            if current[0] == racing.hex:
                with closing(db()) as con, con:
                    con.execute("UPDATE jobs SET status='Queued' WHERE id=?", (racing.hex,))
            return candidates

        with drop_retention.open_output(data, expired.hex) as download, patch.object(
                drop_retention, "directory_candidates", side_effect=requeue):
            self.assertEqual(drop_retention.sweep(db, data, now=now), 4)
            self.assertEqual(download.read(), b"fixture")
        self.assertEqual(drop_retention.sweep(db, data, now=now), 0)
        # A submission made without an account expires too, once the portal has recorded it.
        with closing(db()) as con, con:
            con.execute("INSERT INTO drop_submissions(digest,job) VALUES('anonymous',?)", (anonymous.hex,))
        self.assertEqual(drop_retention.sweep(db, data, now=now), 1)
        surviving.remove(data / anonymous.hex / "output")
        self.assertFalse(drop_retention.output_available(data, expired.hex))
        self.assertTrue(drop_retention.output_available(data, second.hex))
        for path in (expired_input, expired_output, expired_copy, expired_upload):
            self.assertFalse(path.exists(), path)
        self.assertTrue((data / expired.hex / "external-link").is_symlink())
        for path in surviving:
            self.assertEqual(path.read_bytes(), b"fixture", path)

    def test_database_migration_repairs_portal_columns_and_manifest(self):
        import server_database

        with closing(sqlite3.connect(":memory:")) as con:
            con.execute("CREATE TABLE drop_policy(id INTEGER PRIMARY KEY, required INTEGER)")
            con.execute("INSERT INTO drop_policy VALUES(1,1)")
            con.execute(f"CREATE TABLE {server_database.identifier(server_database.MANIFEST)}(snapshot TEXT)")
            con.execute(f"INSERT INTO {server_database.identifier(server_database.MANIFEST)} VALUES('{{}}')")
            manifest = {"schema": [list(con.execute("""SELECT type,name,tbl_name,sql FROM sqlite_schema
                WHERE name='drop_policy'""").fetchone())]}
            # An interrupted MySQL upgrade can leave a column present before the manifest is committed.
            con.execute("ALTER TABLE drop_policy ADD COLUMN portal_enabled INTEGER NOT NULL DEFAULT 1")
            con.execute("UPDATE drop_policy SET portal_enabled=0")
            def physical_columns():
                return {row[1] for row in con.execute("PRAGMA table_info(drop_policy)")}
            def add(column, definition):
                con.execute(f"ALTER TABLE drop_policy ADD COLUMN {column[1]} {definition}")

            self.assertTrue(server_database.migrate_drop_portal(con,manifest,physical_columns(),add))
            self.assertFalse(server_database.migrate_drop_portal(con,manifest,physical_columns(),add))
            self.assertEqual(con.execute("""SELECT required,portal_enabled,session_minutes,captcha_site,grant_enabled
                                         FROM drop_policy""").fetchone(),(1,0,30,"",None))
            self.assertEqual([entry[1] for entry in manifest["schema"]],
                             ["retire_drop_sessions_lifetime","drop_policy"])
            self.assertEqual(json.loads(con.execute(
                f"SELECT snapshot FROM {server_database.identifier(server_database.MANIFEST)}").fetchone()[0]),manifest)

    def test_automatic_grants_can_pause_and_advance_disabled_accounts(self):
        accounts = drop.accounts
        now = 1_799_000_000
        old = now-10800
        with closing(sqlite3.connect(":memory:")) as con, con:
            accounts.setup(con)
            con.execute("UPDATE drop_policy SET grant_size=4")
            self.assertTrue(accounts.policy(con)["grant_enabled"])
            con.executemany("""INSERT INTO drop_users(id,email,enabled,tokens,created,last_grant,modified)
                            VALUES(?,?,?,?,?,?,?)""",[
                ("disabled","disabled@gmail.com",0,3,old,old,old),
                ("above","above@gmail.com",0,18,old,old,old),
                ("boundary","boundary@gmail.com",0,3,old,now-3600,old),
            ])
            settings=dict(action="auto-tokens",enabled=False,grant_size=4,cap=10,period=60)
            accounts.configure(con,settings)
            accounts.configure(con,dict(action="policy",required=True,digit=True,mixed=False,
                special=False,minlength=8,initial_tokens=5))
            config=accounts.policy(con)
            self.assertEqual((config["grant_enabled"],config["grant_size"],config["cap"],config["period"]),
                             (False,4,10,"60"))
            accounts.grant(con,now)
            self.assertEqual(con.execute("SELECT tokens,last_grant FROM drop_users WHERE id='disabled'").fetchone(),
                             (3,old))
            accounts.configure(con,{**settings,"enabled":True})
            accounts.grant(con,now)
            balances={uid:(enabled,tokens,last_grant,modified) for uid,enabled,tokens,last_grant,modified in
                      con.execute("SELECT id,enabled,tokens,last_grant,modified FROM drop_users")}
            self.assertEqual(balances,{"disabled":(0,7,now,now),"above":(0,18,now,now),
                                       "boundary":(0,3,now-3600,old)})

    def test_portal_switch_and_sliding_session_lifetime(self):
        now = 2_000_000_000
        self.enterContext(patch("drop_accounts.time.time", side_effect=lambda: now))
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def db():
            return sqlite3.connect(data/"queue.sqlite")

        with closing(db()) as con, con:
            con.executescript("""CREATE TABLE jobs(id PRIMARY KEY,status); CREATE TABLE flows(id PRIMARY KEY);
                INSERT INTO jobs VALUES('preserved','Queued');""")
            drop.setup(con)
            con.execute("UPDATE drop_policy SET required=1")
            with self.assertRaisesRegex(ValueError,"positive whole number"):
                drop.publish(con, {"action":"general","enabled":True,"session_minutes":0})
            self.assertEqual(drop.accounts.policy(con)["session_minutes"],30)
            drop.publish(con, {"action":"general","enabled":True,"session_minutes":2})
            drop.accounts.register(con,"session@gmail.com","Test","session-password")
            user_id, = con.execute("SELECT id FROM drop_users").fetchone()
            con.execute("INSERT INTO drop_sessions VALUES(?,?,?)",
                        (drop.accounts.token_hash("legacy-session"),user_id,now+200))

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1",0),drop.handler(db,data,threading.Event())))
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)

        def request(method, path, *, cookie="", body=None):
            headers={"Cookie":cookie}
            if body is not None:
                headers["Content-Type"]="application/json"
            with closing(http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=5)) as client:
                client.request(method,path,body,headers)
                response=client.getresponse()
                return response.status,dict(response.getheaders()),response.read()

        credentials=json.dumps({"email":"session@gmail.com","password":"session-password"})
        status,headers,_=request("POST","/account/login",body=credentials)
        self.assertEqual(status,204)
        self.assertNotIn("Max-Age",headers["Set-Cookie"])
        self.assertIn("SameSite=Lax",headers["Set-Cookie"])
        initial=headers["Set-Cookie"].partition(";")[0]
        proof=json.loads(request("GET","/account",cookie=initial)[2])["formToken"]
        now+=60
        self.assertNotIn("Set-Cookie",request("GET","/account",cookie=initial)[1])
        now+=1
        status,headers,body=request("GET","/account",cookie=initial)
        self.assertEqual(status,200)
        renewed=headers["Set-Cookie"].partition(";")[0]
        self.assertNotEqual(initial,renewed)
        self.assertEqual(json.loads(body)["formToken"],proof)
        now+=60
        self.assertIsNone(json.loads(request("GET","/account",cookie=initial)[2])["user"])
        self.assertIsNotNone(json.loads(request("GET","/account",cookie=renewed)[2])["user"])
        job = str(uuid4())
        for path in ("/", "/register", "/api/home", "/api/home?view=portal", "/api/files",
                     f"/api/rflow/{job}/{job}", f"/download/{job}", f"/thumbnail/{job}", f"/sse?uid={job}"):
            with self.subTest(path=path):
                code, redirect, body = request("GET", path, cookie=initial)
                self.assertEqual((code, redirect["Location"], body), (302, "/login", b""))
        self.assertEqual(request("GET", "/api/home?view=portal", cookie=renewed)[0], 200)
        self.assertEqual(request("GET", "/resource/none/none", cookie=initial)[0], 403)
        legacy=request("GET","/account",cookie="hf_drop=legacy-session")
        self.assertIsNotNone(json.loads(legacy[2])["user"])
        self.assertNotIn("Set-Cookie",legacy[1])
        with closing(db()) as con, con:
            drop.publish(con, {"action":"general","enabled":False,"session_minutes":2})
        for method,path in (("GET","/"),("GET","/account"),("GET","/flows"),("GET","/status"),("POST","/submit")):
            self.assertEqual(request(method,path,cookie=renewed)[0],404)
        with closing(db()) as con, con:
            self.assertEqual(con.execute("SELECT status FROM jobs").fetchall(),[("Queued",)])
            drop.publish(con, {"action":"general","enabled":True,"session_minutes":2})
        self.assertIsNotNone(json.loads(request("GET","/account",cookie=renewed)[2])["user"])
        self.assertEqual(request("POST","/account/logout",cookie=renewed,body="{}")[0],204)
        self.assertIsNone(json.loads(request("GET","/account",cookie=renewed)[2])["user"])

    def test_registration_captcha_protects_form_and_json_requests(self):
        self.enterContext(patch.dict("os.environ", NOCTIFLUX_DROP_PUBLIC_ORIGIN="https://drop.invalid.test"))
        verification = self.enterContext(patch("drop_accounts.oidc_login.fetch"))
        verification.side_effect = [{"success": "true"}, OSError("Provider unavailable"),
                                    {"success": True}, {"success": True}]
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def db():
            return sqlite3.connect(data/"queue.sqlite")

        secret = "fixture-server-secret"
        with closing(db()) as con, con:
            con.executescript("CREATE TABLE jobs(id PRIMARY KEY,status); CREATE TABLE flows(id PRIMARY KEY);")
            drop.setup(con)
            con.execute("UPDATE drop_policy SET required=1")
            drop.publish(con, {"action": "registration-captcha", "site": "fixture-site", "secret": secret})
            drop.publish(con, {"action": "registration-captcha", "site": "fixture-site", "secret": ""})
            settings = drop.accounts.admin(con)["policy"]
            self.assertTrue(settings["captcha_secret_set"])
            self.assertNotIn(secret, json.dumps(settings))

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), drop.handler(db, data, threading.Event())))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)

        def request(method, route, body=None, **headers):
            headers = {"Host": "drop.invalid.test", **headers}
            with closing(http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=5)) as client:
                client.request(method,route,body,headers)
                response = client.getresponse()
                return response.status, dict(response.getheaders()), response.read()

        self.assertEqual(request("GET", "/login", Host="wrong.invalid.test")[0], 403)
        self.assertEqual(request("GET", "/login", Origin="https://wrong.invalid.test")[0], 403)
        status, headers, body = request("GET", "/login")
        self.assertEqual(status, 200)
        self.assertIn("https://*.hcaptcha.com", headers["Content-Security-Policy"])
        self.assertNotIn(secret.encode(), body)
        status, headers, body = request("GET", "/account")
        self.assertEqual(status, 200)
        self.assertIn("; Secure", headers["Set-Cookie"])
        self.assertNotIn(secret.encode(), body)
        account = json.loads(body)
        self.assertEqual(account["hCaptchaSiteId"], "fixture-site")
        fields = dict(email="test@gmail.com",password="fixture-password",
                      __RequestVerificationToken=account["formToken"])
        form = {"Content-Type": "application/x-www-form-urlencoded",
                "Cookie": headers["Set-Cookie"].split(";", 1)[0], "Origin": "https://drop.invalid.test"}
        alternate = {"Content-Type": "application/json", "Origin": "https://drop.invalid.test"}
        form_route, json_route = "/auth/register", "/account/register"
        self.assertEqual(request("POST", form_route, urlencode(fields), **form)[0], 400)
        self.assertEqual(request("POST", json_route, json.dumps(fields), **alternate)[0], 400)
        verification.assert_not_called()
        fields["h-captcha-response"] = "fixture-verification-token"
        status, _, body = request("POST", form_route, urlencode(fields), **form)
        self.assertEqual((status, body), (400, b"hCaptcha is invalid."))
        self.assertEqual(request("POST", json_route, json.dumps(fields), **alternate)[0], 400)
        with closing(db()) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM drop_users").fetchone(), (0,))
        status, headers, body = request("POST", form_route, urlencode(fields), **form)
        self.assertEqual((status, body), (200,b"Registration successful!\n\nYou can now log in using your account credentials."))
        self.assertNotIn("Set-Cookie", headers)
        status, headers, _ = request("POST", json_route, json.dumps(dict(fields,email="other@gmail.com")), **alternate)
        self.assertEqual(status, 204)
        self.assertIn("; Secure", headers["Set-Cookie"])
        verification.assert_called_with(drop.accounts.CAPTCHA_VERIFY,
            dict(sitekey="fixture-site",secret=secret,response="fixture-verification-token"))
        with closing(db()) as con, con:
            self.assertEqual(con.execute("SELECT count(*) FROM drop_users").fetchone(), (2,))
            drop.publish(con, {"action": "registration-captcha", "site": "", "secret": ""})
        self.assertNotIn("hcaptcha.com", request("GET", "/login")[1]["Content-Security-Policy"])

    def test_hourly_worker_uses_local_clock_and_ceiling(self):
        chicago = ZoneInfo("America/Chicago")
        for month,day in [(3,8),(11,1)]:
            for fold in (0,1):
                with self.subTest(month=month,fold=fold):
                    now = datetime(2026,month,day,1,30,0,900000,tzinfo=chicago,fold=fold)
                    self.assertEqual(drop.next_grant_delay(now),1800)
        at_cutoff = datetime(2026,11,1,1,57,tzinfo=chicago)
        self.assertEqual(drop.next_grant_delay(at_cutoff),180)
        self.assertEqual(drop.next_grant_delay(at_cutoff.replace(microsecond=1)),3780)

    def test_failed_submission_refunds_charge_once(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""CREATE TABLE jobs(id TEXT PRIMARY KEY,name TEXT,flow TEXT,status TEXT,result TEXT);
                CREATE TABLE flows(id PRIMARY KEY);""")
            drop.setup(db)
            db.execute("INSERT INTO drop_users(id,tokens,enabled,modified,last_grant) VALUES('owner',5,0,2,1)")
            for job in ('failed','cancelled','complete'):
                db.execute("INSERT INTO jobs(id,status) VALUES(?,'Running')",(job,))
                db.execute("INSERT INTO drop_submissions(job,digest) VALUES(?,?)",(job,job))
                db.execute("INSERT INTO drop_owners VALUES(?,'owner',2)",(job,))
            for job,status in [('cancelled','Cancelled'),('complete','Complete')]:
                db.execute("UPDATE jobs SET status=? WHERE id=?",(status,job))
            self.assertEqual(db.execute("SELECT tokens,modified FROM drop_users").fetchone(),(5,2))
            db.execute("UPDATE jobs SET status='Failed' WHERE id='failed'")
            balance = db.execute("SELECT tokens,enabled,modified,last_grant FROM drop_users").fetchone()
            self.assertEqual((balance[0],balance[1],balance[3]),(7,0,1))
            self.assertGreater(balance[2],2)
            for status in ("Queued","Running","Failed"):
                db.execute("UPDATE jobs SET status=? WHERE id='failed'",(status,))
            self.assertEqual(db.execute("SELECT tokens,enabled,modified,last_grant FROM drop_users").fetchone(),balance)
            self.assertEqual(db.execute("SELECT job FROM drop_refunds").fetchall(),[('failed',)])

    def test_restored_filedrop_options_are_validated_and_bound_to_one_job(self):
        import drop_fields
        import flow_defaults
        import interchange

        doc = next(item for item in flow_defaults.definitions() if item["name"]=="Drop: Convert Picture")
        compiled = interchange.from_native(doc)["steps"]
        self.assertFalse(compiled.get("nativeDraft"))
        encoded = json.dumps(compiled)
        fields = drop_fields.schema(doc)
        format_id, quality_id = (field["variable"] for field in fields)
        with self.assertRaisesRegex(ValueError,"Unknown FileDrop field"):
            drop_fields.validate(fields,{format_id:"Png",quality_id:70,"arbitrary":1})
        with self.assertRaisesRegex(ValueError,"allowed range"):
            drop_fields.validate(fields,{format_id:"Png",quality_id:101})
        with self.assertRaisesRegex(ValueError,"allowed option"):
            drop_fields.validate(fields,{format_id:"png",quality_id:70})
        values, extra = drop_fields.validate(fields,{format_id:"Png",quality_id:"63"})
        self.assertEqual(extra,2)
        bound, extra_variables, overrides = drop_fields.bind(encoded, values)
        self.assertEqual(extra_variables,{})
        self.assertEqual(overrides, {format_id:"Png", quality_id:63})
        expected = next(p for p in json.loads(bound)["nodes"] if p.get("native","") == "image.convert")
        self.assertEqual(expected["model"],{"format":"Png","quality":63})
        original = next(p for p in json.loads(encoded)["nodes"] if p.get("native","") == "image.convert")
        self.assertEqual(original["model"],{"format":"Jpeg","quality":70})
        for key in ("FFmpeg", "FFmpegVMAF"):
            with self.subTest(executable_field=key):
                selection = {key: "/tools/ffmpeg"}
                text_field = {"name": key, "variable": key, "type": "text"}
                with self.assertRaisesRegex(ValueError, "Executable paths require configured choices"):
                    drop_fields.validate([text_field], selection)
                option = {"name": "Installed tool", "value": "/tools/ffmpeg", "tokens": 0}
                choice_field = {**text_field, "type": "choice", "options": [option]}
                self.assertEqual(drop_fields.validate([choice_field], selection), (selection, 0))

    def test_image_fields_keep_image_media_type_and_validate_base64(self):
        from base64 import b64encode

        import drop_fields

        fields = drop_fields.schema({"fields": [{"name": "Overlay", "variable": "overlay", "type": "image"}]})
        for media_type in ("image/bmp", "image/svg+xml", "image/AVIF", "image/vnd.noctiflux.fixture"):
            with self.subTest(media_type=media_type):
                values = {"overlay": f"data:{media_type};base64,AQID"}
                self.assertEqual(drop_fields.validate(fields, values), (values, 0))
        for value in ("data:text/plain;base64,AQID", "data:image/png;base64,", "data:image/png;base64,AAA"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Overlay:"):
                drop_fields.validate(fields, {"overlay": value})

        too_large = b64encode(bytes(drop_fields.MAX_IMAGE + 1)).decode("ascii")
        with self.assertRaisesRegex(ValueError, "512 KB"):
            drop_fields.validate(fields, {"overlay": "data:image/bmp;base64," + too_large})

    def test_public_flow_and_private_result(self):
        from unittest.mock import patch
        self.enterContext(patch("drop_accounts.urlopen",side_effect=OSError))
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)

            def db():
                return sqlite3.connect(data / "queue.sqlite", timeout=5)

            with closing(db()) as con, con:
                con.executescript("""
                    CREATE TABLE flows(id INTEGER PRIMARY KEY,name TEXT,steps TEXT);
                    CREATE TABLE jobs(id TEXT PRIMARY KEY,name,flow,steps,status,stage,result);
                    INSERT INTO flows VALUES(1,'Compress','["Gzip compress"]');
                    INSERT INTO flows VALUES(2,'Internal','["Copy file"]');
                """)
                drop.setup(con)
                drop.publish(con, {"flow": 1, "published": True})
            wake=threading.Event()
            with ThreadingHTTPServer(("127.0.0.1",0), drop.handler(db,data,wake)) as server:
                threading.Thread(target=server.serve_forever, daemon=True).start()

                def request(method,path,body=None,headers=None):
                    client=http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=5)
                    try:
                        client.request(method,path,body=body,headers=headers or {})
                        response=client.getresponse()
                        return response.status,response.read()
                    finally:
                        client.close()

                try:
                    status, body=request('GET','/flows')
                    self.assertEqual((status,json.loads(body)),(200,[{'id':1,'name':'Compress'}]))
                    self.assertEqual(request('GET','/api')[0],404)
                    self.assertEqual(request('GET','/',headers={'Origin':'http://example.com'})[0],403)
                    self.assertEqual(request('GET','/',headers={'Host':'tower.lan:8788'})[0],403)
                    with patch("desk_gate.ORIGINS",{"tower.lan:8787":"http://tower.lan:8787"}):
                        self.assertEqual(request('GET','/',headers={'Host':'tower.lan:8788'})[0],200)
                        self.assertEqual(request('GET','/',headers={'Host':'tower.lan:8788',
                                                                    'Origin':'http://tower.lan:8787'})[0],403)
                        self.assertEqual(request('GET','/',headers={'Host':'other.lan:8788'})[0],403)
                    with closing(db()) as con, con:
                        con.execute("UPDATE drop_policy SET required=1")
                        drop.accounts.register(con,"portal@invalid.test","Portal","OldPass123!")
                        token=drop.accounts.login(con,"portal@invalid.test","OldPass123!")
                    self.assertEqual(request("GET","/flows?view=portal"),(200,b"[]"))
                    signed_in=json.loads(request("GET","/flows",headers={"Cookie":"hf_drop="+token})[1])
                    self.assertEqual([flow["name"] for flow in signed_in],["Compress"])
                    with closing(http.client.HTTPConnection("127.0.0.1",server.server_port)) as client:
                        client.request("GET","/account")
                        response=client.getresponse()
                        nonce=response.getheader("Set-Cookie").split(";",1)[0]
                        proof=json.loads(response.read())["formToken"]
                    with closing(http.client.HTTPConnection("127.0.0.1",server.server_port)) as client:
                        client.request("GET","/")
                        response=client.getresponse()
                        self.assertEqual((response.status,response.getheader("Location")),(302,"/login"))
                    for slug,message in drop.LOGIN_ERRORS.items():
                        status,body=request("GET","/login/"+slug+"?from=portal")
                        self.assertEqual(status,200)
                        self.assertIn(message.encode(),body)
                    status,body=request("GET","/login/unknown")
                    self.assertEqual(status,200)
                    self.assertIn(b'id="error" role="alert"></p>',body)
                    for route in ("/auth/register/expired","/auth/password-reset/expired","/auth/reset-password/expired"):
                        with closing(http.client.HTTPConnection("127.0.0.1",server.server_port)) as client:
                            client.request("GET",route)
                            response=client.getresponse()
                            page=response.read()
                            self.assertEqual(response.status,200)
                            self.assertEqual(response.getheader("Pragma"),"no-cache")
                            self.assertIn(b"invalid or has expired",page)
                            self.assertIn(b'action="/login" method="get"',page)
                            self.assertIn(b'href="/portal.css"',page)
                    form_headers={"Cookie":nonce,"Content-Type":"application/x-www-form-urlencoded"}
                    credentials={"email":" portal@invalid.test ","password":" OldPass123! "}
                    self.assertEqual(request("POST","/auth/forms",urlencode(credentials),form_headers)[0],400)
                    credentials["__RequestVerificationToken"]=proof
                    self.assertEqual(request("POST","/auth/forms",urlencode(dict(credentials,password=" ")),form_headers),
                                     (400,b"Email or password is empty."))
                    for email,password,message in [
                        ("","x","Email or password is empty."),
                        ("invalid","x","Needs to be at least 8 characters."),
                        ("invalid","ValidPass123!","Email address is invalid."),
                    ]:
                        fields=dict(credentials,email=email,password=password)
                        self.assertEqual(request("POST","/auth/register",urlencode(fields),form_headers),
                                         (400,message.encode()))
                    for verify in (0,1):
                        with closing(db()) as con, con:
                            con.execute("UPDATE drop_policy SET verify_email=?",(verify,))
                        duplicate=dict(credentials,email="PORTAL@invalid.test",password="Different123!")
                        self.assertEqual(request("POST","/auth/register",urlencode(duplicate),form_headers),(200,b""))
                        self.assertEqual(request("POST","/auth/forms",urlencode(duplicate),form_headers)[0],400)
                    with closing(http.client.HTTPConnection("127.0.0.1",server.server_port)) as client:
                        client.request("POST","/auth/forms",urlencode(credentials),form_headers)
                        response=client.getresponse()
                        session=response.getheader("Set-Cookie").split(";",1)[0]
                        self.assertEqual((response.status,response.read()),(200,b""))
                    signed_in=json.loads(request("GET","/account",headers={"Cookie":session})[1])
                    self.assertEqual(signed_in["user"]["email"],"portal@invalid.test")
                    headers={"Cookie":"hf_drop="+token,"Content-Type":"application/x-www-form-urlencoded"}
                    fields={"currentPassword":"OldPass123!","newPassword":"NewPass123!"}
                    route="/api/change-password"
                    self.assertEqual(request("POST",route,urlencode(fields),headers)[0],400)
                    self.assertEqual(request("GET","/api/home"),(302,b""))
                    wrapper='<article class="content" id="content" data-page-type="home">\n{}\n</article>'
                    self.assertEqual(request("GET","/api/home",headers=headers),
                                     (200,wrapper.format("<span>No home page!</span>").encode()))
                    with closing(db()) as con, con:
                        con.execute("INSERT INTO portal_content VALUES(1,'','<p>Library</p>')")
                    self.assertEqual(request("GET","/api/home",headers=headers),
                                     (200,wrapper.format("<p>Library</p>").encode()))
                    account=json.loads(request("GET","/account",headers=headers)[1])
                    fields["__RequestVerificationToken"]=account["formToken"]
                    self.assertEqual(request("POST",route,urlencode(fields),headers),(200,b""))
                    status,body=request("POST",route,urlencode(fields),headers)
                    self.assertEqual((status,json.loads(body)),(400,"Current password is incorrect."))
                    for method,location in [("POST","/auth/logout"),("GET","/login")]:
                        with closing(http.client.HTTPConnection("127.0.0.1",server.server_port)) as client:
                            client.request(method,"/auth/logout",headers=headers)
                            response=client.getresponse()
                            self.assertEqual((response.status,response.getheader("Location")),(302,location))
                            self.assertIn("Max-Age=0",response.getheader("Set-Cookie"))
                        self.assertIsNone(json.loads(request("GET","/account",headers=headers)[1])["user"])
                    self.assertEqual(request("GET","/login")[0],200)
                    with closing(db()) as con, con:
                        con.execute("UPDATE drop_policy SET required=0")
                    upload={'Content-Type':'application/octet-stream','X-Filename':'hello.txt','X-Flow':'2'}
                    self.assertEqual(request('POST','/submit',b'hello',upload)[0],404)
                    upload['X-Flow']='1'
                    with closing(db()) as con, con:
                        drop.publish(con,dict(action="upload-limits",flow=1,extensions=["txt"],max_bytes=5))
                    self.assertEqual(request('POST','/submit',b'123456',upload)[0],400)
                    self.assertEqual(request('POST','/submit',b'x',dict(upload,**{'X-Filename':'file.jpg'}))[0],400)
                    with closing(db()) as con, con:
                        drop.publish(con, dict(action="price",flow=1,cost=3))
                    status, body=request("GET","/flows?view=portal")
                    self.assertEqual(status,200)
                    self.assertEqual(json.loads(body)[0]["base_tokens"],3)
                    code, body=request('POST','/submit',b'hello',upload)
                    self.assertEqual((code,json.loads(body)),(400,{"error":"Sign in to submit a file"}))
                    self.assertFalse(wake.is_set())
                    with closing(db()) as con, con:
                        self.assertIsNone(con.execute("SELECT id FROM jobs").fetchone())
                        drop.publish(con, dict(action="price",flow=1,cost=0))
                    for steps, expected in (('{"blueprint":{"enabled":false}}',404),('["Gzip compress"]',201)):
                        with closing(db()) as con, con:
                            con.execute("UPDATE flows SET steps=? WHERE id=1",(steps,))
                        code, body=request('POST','/submit',b'hello',upload)
                        self.assertEqual(code,expected)
                    self.assertTrue(wake.is_set())
                    token=json.loads(body)['token']
                    auth={'Authorization':'Bearer '+token}
                    self.assertEqual(request('GET','/status')[0],404)
                    self.assertEqual(request('GET','/status',headers={'Authorization':'Bearer '+'x'*43})[0],404)
                    self.assertEqual(request('GET','/download',headers=auth)[0],409)
                    with closing(db()) as con, con:
                        key,name=con.execute("SELECT id,name FROM jobs").fetchone()
                        submission=drop.submission_details(con,key)
                        self.assertEqual(submission["short_name"],"hello.txt")
                        self.assertEqual(submission["token_cost"],0)
                        self.assertEqual(submission["drop_blueprint_id"],con.execute("SELECT uid FROM drop_flows").fetchone()[0])
                        folder=data/key
                        result=apply('Gzip compress',folder/'input',folder/'output',name)
                        con.execute("UPDATE jobs SET status='Complete',result=? WHERE id=?",(result,key))
                        drop.publish(con,{"flow":1,"published":False})
                        self.assertEqual(drop.submission_details(con,key),submission)
                    details=json.loads(request('GET','/status',headers=auth)[1])
                    self.assertEqual(details['result'],'hello.txt.gz')
                    self.assertNotIn(key,details.values())
                    self.assertEqual(details['MimeType'],'application/gzip')
                    with closing(db()) as con, con:
                        con.execute("UPDATE jobs SET result='scan.PDF' WHERE id=?", (key,))
                    pdf=json.loads(request('GET','/status',headers=auth)[1])
                    self.assertEqual(pdf['MimeType'],'application/pdf')
                    self.assertTrue(pdf['IsPdf'])
                    self.assertFalse(any(pdf[field] for field in ('IsImage','IsVideo','IsAudio','IsZip')))
                    with closing(db()) as con, con:
                        con.execute("UPDATE jobs SET result=? WHERE id=?", (result,key))
                    status,body=request('GET','/download',headers=auth)
                    self.assertEqual((status,gzip.decompress(body)),(200,b'hello'))
                    status,body=request('POST','/download','token='+token,{'Content-Type':'application/x-www-form-urlencoded'})
                    self.assertEqual((status,gzip.decompress(body)),(200,b'hello'))
                    (folder/'output').unlink()
                    with closing(db()) as con, con:
                        con.execute("UPDATE jobs SET result='' WHERE id=?", (key,))
                    no_output=json.loads(request('GET','/status',headers=auth)[1])
                    self.assertEqual((no_output['status'],no_output['result']),('Complete',None))
                    self.assertEqual(request('GET','/download',headers=auth)[0],404)
                    self.assertEqual(request('POST','/submit',b'hello',upload)[0],404)
                finally:
                    server.shutdown()
