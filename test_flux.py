import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import job_lifecycle
import flux
import flux_upload
import flux_output


class UploadTests(unittest.TestCase):
    def test_cd_server_activity_restores_an_acknowledged_track_without_reupload(self):
        from desktop_activity import DesktopActivity,UPLOAD_INTERRUPTED

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            server = "http://127.0.0.1:8787"
            store = DesktopActivity(root)
            try:
                queued, acknowledged = store.enqueue_items(
                    [(root/"disc.cue",(1,),2352),(root/"disc.cue",(2,),2352)],
                    "Audio CD",root/"out",server=server)
                store.update(queued,"Preparing")
                store.update(acknowledged,"Processing",job_id="already-uploaded")
            finally:
                store.close()
            store = DesktopActivity(root)
            try:
                restored = {row["id"]:row for row in store.restore()}
                self.assertEqual(restored[queued["id"]]["error"],UPLOAD_INTERRUPTED)
                self.assertEqual(restored[acknowledged["id"]]["state"],"Processing")
                pending, = store.pending_server(server)
                self.assertEqual(pending["server_job"],"already-uploaded")
            finally:
                store.close()

    def test_cancelled_download_preserves_the_existing_file(self):
        from threading import Event
        import batch

        cancelled = Event()

        class CancellingResponse(io.BytesIO):
            headers = {"Content-Disposition": "attachment; filename*=UTF-8''done.dat"}

            def read1(self, size):
                data = super().read1(size)
                cancelled.set()
                return data

        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory)
            result = destination / "job-id" / "done.dat"
            result.parent.mkdir()
            result.write_bytes(b"existing result")
            with self.assertRaises(batch.TransferCancelled):
                batch.download_result(lambda *args, **kwargs:CancellingResponse(b"new result"),
                                      "http://127.0.0.1", "job-id", destination, None, cancelled.is_set)
            self.assertEqual(result.read_bytes(), b"existing result")
            self.assertEqual(list(result.parent.iterdir()), [result])

    def test_retrying_server_download_reuses_identical_bytes_and_preserves_conflicts(self):
        import batch

        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory)

            def open_result(url):
                stream = io.BytesIO(b"server result")
                stream.headers = {"Content-Disposition": "attachment; filename*=UTF-8''done.dat"}
                return stream

            result = batch.download_result(open_result, "http://127.0.0.1", "job-id", destination, 13)
            original_inode = result.stat().st_ino
            self.assertEqual(batch.download_result(open_result, "http://127.0.0.1", "job-id", destination, 13),
                             result)
            self.assertEqual(result.stat().st_ino, original_inode)
            result.write_bytes(b"local contents")
            with self.assertRaisesRegex(ValueError, "existing download differs"):
                batch.download_result(open_result, "http://127.0.0.1", "job-id", destination, 13)
            self.assertEqual(result.read_bytes(), b"local contents")
            with self.assertRaisesRegex(ValueError, "output size differs"):
                batch.download_result(open_result, "http://127.0.0.1", "short-id", destination, 20)
            self.assertFalse((destination / "short-id" / "done.dat").exists())

    def test_desktop_activity_restores_local_and_remote_states(self):
        from desktop_activity import DesktopActivity, INTERRUPTED

        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            source = directory / "source.wav"
            source.write_bytes(b"source")
            output = directory / "result.mp3"
            output.write_bytes(b"out")
            store = DesktopActivity(directory / "profile")
            try:
                with self.assertRaisesRegex(RuntimeError, "already open"):
                    DesktopActivity(directory / "profile")
                queued, interrupted, completed = store.enqueue(
                    [source] * 3, "Local audio", directory, ("mp3", 128, 44100, ""))
                remote, = store.enqueue([source], "Server", directory)
                store.update(interrupted, "Processing")
                store.update(completed, "Completed", output=output)
                store.append_log(completed["id"], "Media command")
                store.update(remote, "Processing")
            finally:
                store.close()

            store = DesktopActivity(directory / "profile")
            try:
                rows = {row["id"]: row for row in store.restore()}
                self.assertEqual(rows[queued["id"]]["state"], "Queued")
                self.assertEqual(rows[interrupted["id"]]["error"], INTERRUPTED)
                self.assertEqual(rows[interrupted["id"]]["state"], "Failed")
                self.assertEqual(rows[completed["id"]]["final_bytes"], 3)
                self.assertEqual(rows[completed["id"]]["output"], str(output))
                self.assertEqual(rows[remote["id"]]["state"], "Processing")
                self.assertIn("[Info] Media command", store.read_log(completed["id"]))
                self.assertCountEqual(store.clear_finished(), [interrupted["id"], completed["id"]])
                self.assertEqual(store.read_log(completed["id"]), "")
                self.assertEqual(output.read_bytes(), b"out")
                self.assertCountEqual([item["id"] for item in store.restore()], [queued["id"], remote["id"]])
            finally:
                store.close()

    def test_desktop_batch_reports_server_states_against_each_source(self):
        import batch

        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "source.dat"
            source.write_bytes(b"source")
            destination = Path(root) / "output"
            updates = []
            states = iter(("Running", "Complete"))

            def response(request):
                path = request.full_url if hasattr(request, "full_url") else request
                if path.endswith("/api"):
                    return io.BytesIO(b'{"flows":[{"id":1}]}')
                if path.endswith("/upload"):
                    return io.BytesIO(b'{"id":"test-job"}')
                if path.endswith("/job-status/test-job"):
                    return io.BytesIO(json.dumps({"id": "test-job", "name": "source.dat",
                                                  "status": next(states)}).encode())
                self.assertTrue(path.endswith("/output/test-job"), path)
                output = io.BytesIO(b"result")
                output.headers = {"Content-Disposition": "attachment; filename*=UTF-8''done.dat"}
                return output

            with patch("batch.time.sleep"):
                batch.run("http://127.0.0.1", "1", [source], destination, progress=lambda message: None,
                          client=SimpleNamespace(open=response),
                          on_job=lambda path, state, **details: updates.append((path, state, details)))
            self.assertEqual([state for _, state, _ in updates],
                             ["Uploading", "Queued", "Processing", "Downloading", "Completed"])
            self.assertTrue(all(path == source for path, _, _ in updates))
            self.assertEqual(updates[-1][2]["output"].read_bytes(), b"result")

    def test_multipart_streams_file_and_checks_closing_boundary(self):
        file_data = b"x" * (1024 * 1024 + 1) + b"\r\n--flux-test-more"
        beginning = b'--flux-test\r\nContent-Disposition: form-data; name="file"; filename="upload.png"\r\n\r\n'
        formula = b'\r\n--flux-test\r\nContent-Disposition: form-data; name="formula"\r\n\r\n{"Format":"Png"}'
        ending = b"\r\n--flux-test--\r\n"

        def upload(payload, output):
            req = SimpleNamespace(headers={
                "Content-Type": "multipart/form-data; boundary=flux-test",
                "Content-Length": str(len(payload)),
            }, rfile=io.BytesIO(payload))
            return flux_upload.read(req, output)

        with tempfile.TemporaryFile() as output:
            self.assertEqual(upload(beginning + file_data + formula + ending, output),
                             ("upload.png", '{"Format":"Png"}', None))
            output.seek(0)
            self.assertEqual(output.read(), file_data)

        with tempfile.TemporaryFile() as output, self.assertRaisesRegex(ValueError, "Incomplete upload"):
            upload(beginning + file_data + formula, output)

        encoded_name = (b'filename="=?utf-8?B?Y2Fmw6kuanBn?="; filename*=utf-8\'\'caf%C3%A9.jpg')
        encoded_upload = beginning.replace(b'filename="upload.png"', encoded_name)
        with io.BytesIO() as output:
            self.assertEqual(upload(encoded_upload + b"test" + formula + ending, output),
                             ("café.jpg", '{"Format":"Png"}', None))
            self.assertEqual(output.getvalue(), b"test")

    def test_client_retention_preserves_queue_and_expires_the_whole_storage_generation(self):
        import app

        now = datetime(2026, 11, 24, 5)
        with tempfile.TemporaryDirectory() as directory, patch.object(app, "DATA", Path(directory)):
            data = Path(directory)
            app.setup()
            with closing(app.db()) as con:
                def add(status, owner=None):
                    key = uuid4().hex
                    (data / key).mkdir()
                    (data / key / "input").write_bytes(b"source")
                    con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)", (key, "clip", "Flux Image", "[]", status, "", ""))
                    if owner is not None:
                        con.execute("INSERT INTO flux_jobs(job,client,upload,media) VALUES(?,?,?,?)",
                                    (key, owner, str(uuid4()), "Image"))
                    return key

                with con:
                    con.executemany("INSERT INTO flux_client_storage VALUES(?,?)", [
                        ("old", (now - timedelta(days=3)).timestamp()),
                        ("recent", (now - timedelta(days=1)).timestamp()),
                    ])
                    complete, queued, active = (add(state, "old") for state in ("Complete", "Queued", "Running"))
                    recent = add("Complete", "recent")
                    ordinary = add("Complete")
                    con.execute("UPDATE report_jobs SET queued='2020-01-01 00:00:00' WHERE job=?", (recent,))
                    con.execute("INSERT INTO flux_publications VALUES(?,?,?,NULL)", (complete, "saved.png", 9))
                delete_workspace = flux.native_files.delete_working_file

                def delete(path):
                    if path.name == active:
                        raise OSError("busy")
                    delete_workspace(path)

                with self.assertLogs(level="WARNING"), patch.object(flux.native_files, "delete_working_file", side_effect=delete):
                    flux.prune(con, data, now=now)
                self.assertEqual(dict(con.execute("SELECT id,status FROM jobs")), {
                    complete: "Complete", queued: "Queued", active: "Running", recent: "Complete", ordinary: "Complete"})
                self.assertEqual(dict(con.execute("SELECT job,pending FROM flux_expired_storage")), {complete: 0, queued: 0, active: 1})
                self.assertEqual(con.execute("SELECT name,bytes FROM flux_publications WHERE job=?", (complete,)).fetchone(),
                                 ("saved.png", 9))
                self.assertTrue(all(not (data / key).exists() for key in (complete, queued)))
                self.assertTrue(all((data / key / "input").exists() for key in (active, recent, ordinary)))
                self.assertTrue(flux.input_unavailable(con, queued) and flux.input_unavailable(con, active))
                self.assertIsNone(con.execute("SELECT created FROM flux_client_storage WHERE client='old'").fetchone())
                with con:
                    con.execute("UPDATE jobs SET status='Failed' WHERE id=?", (active,))
                    con.execute("INSERT INTO flux_client_storage VALUES(?,?)", ("old", now.timestamp()))
                    fresh = add("Queued", "old")
                flux.prune(con, data, now=now + timedelta(days=1))
                self.assertFalse((data / active).exists())
                self.assertTrue((data / fresh / "input").is_file())
                self.assertTrue(flux.storage_expired(con, queued))
                self.assertFalse(flux.input_unavailable(con, fresh))

    def test_legacy_client_age_uses_detection_time_and_restart_preserves_expiry(self):
        import app

        with tempfile.TemporaryDirectory() as directory, patch.object(app, "DATA", Path(directory)):
            app.setup()
            key = uuid4().hex
            now = datetime(2026, 11, 24, 5)
            with closing(app.db()) as con, con:
                con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)", (key, "clip", "Flux Image", "[]", "Queued", "", ""))
                con.execute("INSERT INTO flux_jobs(job,client,upload,media) VALUES(?,?,?,?)", (key, "legacy", str(uuid4()), "Image"))
                con.execute("UPDATE report_file_detection SET detected='2000-01-01 00:00:00' WHERE job=?", (key,))
            app.setup()
            with closing(app.db()) as con:
                self.assertEqual(con.execute("SELECT created FROM flux_client_storage WHERE client='legacy'").fetchone(), (946684800,))
                flux.prune(con, Path(directory), now=now)
            app.setup()
            with closing(app.db()) as con:
                self.assertTrue(flux.storage_expired(con, key))
                self.assertIsNone(con.execute("SELECT created FROM flux_client_storage WHERE client='legacy'").fetchone())

    def test_next_prune_is_at_five_local_time(self):
        self.assertEqual(flux.next_prune(datetime(2026, 11, 24, 4, 59)), datetime(2026, 11, 24, 5))
        self.assertEqual(flux.next_prune(datetime(2026, 11, 24, 5)), datetime(2026, 11, 25, 5))
        self.assertEqual(flux.next_prune(datetime(2026, 12, 31, 20)), datetime(2027, 1, 1, 5))

    def test_external_schema_upgrade_adds_flux_storage_and_indexes_to_an_older_manifest(self):
        import app
        import server_database
        import server_database_triggers
        import server_mysql
        import server_mysql_triggers

        with tempfile.TemporaryDirectory() as directory, patch.object(app, "DATA", Path(directory)):
            app.setup()
            job, owner = uuid4(), uuid4()
            storage = {name for name, _ in (*job_lifecycle.FLUX_RECEIPT_SCHEMAS, *flux.STORAGE_SCHEMAS)}
            with closing(app.db()) as con, con:
                for name in flux.WIRE_TRIGGERS:
                    con.execute(f"DROP TRIGGER {name}")
                for table in storage:
                    con.execute(f"DROP TABLE {table}")
                con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)", (job.hex, "legacy.jpg", "Flux Image", "[]", "Queued", "", ""))
                con.execute("INSERT INTO flux_jobs(job,client,upload,media) VALUES(?,?,?,?)",
                            (job.hex, str(owner), str(job), "Image"))
                con.execute("UPDATE report_file_detection SET detected='2000-01-01 00:00:00' WHERE job=?", (job.hex,))
                manifest = {"schema": [list(row) for row in con.execute(
                    "SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")]}
                con.execute(f"CREATE TABLE {server_database.MANIFEST}(snapshot TEXT NOT NULL)")
                con.execute(f"INSERT INTO {server_database.MANIFEST} VALUES(?)", (json.dumps(manifest),))
                created = []

                def create(template, table, schema, definition):
                    created.append(table)
                    con.execute(schema)
                    mysql = server_mysql.table_ddl(template, table, schema, definition, invisible=True)
                    pg = []
                    target = SimpleNamespace(execute=pg.append)
                    server_database.create_table(target, table, schema, definition)
                    if table == flux.WIRE_EVENTS_TABLE:
                        con.execute(flux.WIRE_INDEX)
                        server_database.create_indexes(template, target, table, definition[2])
                        self.assertIn(f"INDEX `{flux.WIRE_INDEX_NAME}`", mysql)
                        self.assertTrue(any(flux.WIRE_INDEX_NAME in statement for statement in pg))

                self.assertTrue(server_database.migrate_runtime_storage(con, manifest, create, drop_default_index=lambda: None))
                self.assertEqual(set(created), storage)
                self.assertEqual(con.execute("SELECT created FROM flux_client_storage WHERE client=?", (str(owner),)).fetchone(), (946684800,))
                for name, (table, ddl) in flux.WIRE_TRIGGERS.items():
                    self.assertIn(["trigger", name, table, ddl], manifest["schema"])
                    self.assertEqual(server_database_triggers.compile_trigger(ddl)[1], table)
                    self.assertEqual(server_mysql_triggers.compile_trigger(name, ddl, "utf8mb4_0900_bin")[0], table)
                self.assertIn(["index", flux.WIRE_INDEX_NAME, flux.WIRE_EVENTS_TABLE, flux.WIRE_INDEX], manifest["schema"])
                created.clear()
                self.assertFalse(server_database.migrate_runtime_storage(con, manifest, create, drop_default_index=lambda: None))
                self.assertFalse(created)

    def test_wire_journal_keeps_fast_transitions_and_ignores_rolled_back_work(self):
        import app

        with tempfile.TemporaryDirectory() as directory, patch.object(app, "DATA", Path(directory)):
            data = Path(directory)
            app.setup()
            owner, other, job = uuid4(), uuid4(), uuid4()
            with closing(app.db()) as con:
                with con:
                    con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)", (job.hex, "photo.jpg", "Flux Image", "[]", "Queued", "", ""))
                    con.execute("UPDATE report_jobs SET input_bytes=46 WHERE job=?", (job.hex,))
                    con.execute("INSERT INTO flux_jobs(job,client,upload,media) VALUES(?,?,?,?)",
                                (job.hex, str(owner), str(job), "Image"))
                queued, = flux.wire_rows(con, data, str(owner), "Image")
                self.assertEqual(queued["OriginalSize"], 46)
                self.assertEqual(queued["RemotePath"], f"Flux/{owner}/{job}/input/photo.jpg")
                self.assertEqual(con.execute("SELECT COUNT(*) FROM flux_state_events").fetchone(), (0,))
                con.execute("UPDATE jobs SET status='Running' WHERE id=?", (job.hex,))
                con.rollback()
                self.assertEqual(con.execute("SELECT COUNT(*) FROM flux_state_events").fetchone(), (0,))
                with con:
                    con.execute("UPDATE jobs SET status='Running' WHERE id=?", (job.hex,))
                    con.execute("UPDATE jobs SET status='Failed' WHERE id=?", (job.hex,))
                columns = "job,upload,name,status,published,result,original_bytes,output_bytes,published_bytes,started_with_input"
                entries = con.execute(f"SELECT {columns} FROM flux_state_events WHERE client=? ORDER BY seq", (str(owner),))
                running, failed = [flux.wire_model(data, str(owner), *entry) for entry in entries]
                self.assertEqual((running["Status"], running["OutputFileName"], running["FinalSize"]), (2, None, 0))
                self.assertEqual((failed["Status"], failed["OutputFileName"], failed["FinalSize"]), (4, "photo.jpg", 46))
                self.assertIsNone(failed["MediaType"])
                self.assertIsNone(failed["MimeType"])
                self.assertFalse(flux.wire_rows(con, data, str(other), "Image"))
                with con:
                    job_lifecycle.retire(con, job.hex, lambda *_: None)
                self.assertEqual(con.execute("SELECT status FROM flux_state_events ORDER BY seq DESC LIMIT 1").fetchone(), ("Removed",))

    def test_download_prefers_completed_output_then_returns_the_original(self):
        with tempfile.TemporaryDirectory() as directory, closing(sqlite3.connect(":memory:")) as con:
            job_lifecycle.setup_flux_receipts(con)
            data = Path(directory)
            job = uuid4()
            folder = data / job.hex
            folder.mkdir()
            original = folder / "input"
            output = folder / "output"
            original.write_bytes(b"original JPEG")
            output.write_bytes(b"converted PNG")

            def download(state, span=None, *, name="café.jpg", consumed=False):
                status, headers, body = [], {}, io.BytesIO()
                request = SimpleNamespace(headers={"Range": span} if span is not None else {},
                                          send_response=status.append, send_header=headers.__setitem__,
                                          end_headers=lambda: None, wfile=body,
                                          reply=lambda content, kind, *, code, headers: status.append(code))
                result = "converted.png" if state == "Complete" or consumed else ""
                row = job.hex, name, result, state, str(job), "nested/albums", consumed
                with patch.object(flux, "principal", return_value="owner"), patch.object(flux, "rows", return_value=[row]):
                    flux.send_file(request, con, data, "owner", job.hex)
                return status[0], headers, body.getvalue()

            for state in ("Queued", "Running", "Stopping", "Failed", "Cancelled"):
                with self.subTest(state=state):
                    status, headers, body = download(state, "bytes=0-7")
                    self.assertEqual((status, body), (206, b"original"))
                    self.assertEqual(headers["Content-Range"], "bytes 0-7/13")
                    self.assertEqual(headers["Content-Disposition"], "attachment; filename*=UTF-8''caf.jpg")

            status, headers, body = download("Complete")
            self.assertEqual((status, body), (200, b"converted PNG"))
            self.assertEqual(headers["Content-Disposition"],
                             "attachment; filename*=UTF-8''nested__SEP__albums__SEP__converted.png")
            for state in ("Queued", "Running", "Failed", "Cancelled"):
                with self.subTest(state=state):
                    self.assertEqual(download(state, consumed=True)[2], b"converted PNG")
            with con:
                con.execute("INSERT INTO flux_expired_storage VALUES(?,1)", (job.hex,))
            self.assertEqual(download("Complete"), (404, {}, b""))
            self.assertEqual(download("Complete", "bytes=0-7"), (404, {}, b""))
            with con:
                con.execute("DELETE FROM flux_expired_storage")
            output.unlink()
            self.assertEqual(download("Complete")[2], b"original JPEG")
            self.assertEqual(download("Failed", consumed=True)[0], 404)
            _, headers, _ = download("Failed", name="=?utf-8?B?Y2Fmw6kuanBn?=")
            self.assertEqual(headers["Content-Disposition"], "attachment; filename*=UTF-8''caf.jpg")
            original.unlink()
            self.assertEqual(download("Complete")[0], 404)
            self.assertEqual(flux.upload_name(" é ", job.hex), "file_" + job.hex)
            self.assertEqual(flux.upload_name("a" * 201 + ".jpeg", job.hex), "a" * 195 + ".jpeg")

    def test_flux_log_keeps_runner_and_archived_bytes_scoped_to_the_owner(self):
        import zlib
        import app

        with tempfile.TemporaryDirectory() as directory, patch.object(app, "DATA", Path(directory)):
            app.setup()
            owner, other, ordinary, job = str(uuid4()), str(uuid4()), uuid4().hex, uuid4().hex
            result = []
            handler = SimpleNamespace(reply=lambda body, kind, *, code=200, headers=None:
                                      result.append((code, kind, body)))
            with closing(app.db()) as con:
                with con:
                    con.executemany("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)",
                                    [(key, "test.jpg", "", "[]", "Queued", "", "") for key in (job, ordinary)])
                    con.execute("INSERT INTO flux_jobs(job,client,upload,media) VALUES(?,?,?,?)",
                                (job, owner, str(uuid4()), "Image"))
                    con.execute("INSERT INTO events(job,stamp,message,source) VALUES(?,?,?,'server')",
                                (job, "2026-11-24 14:00:00", "Internal dispatch only"))

                def read_as(client, key=job, *, authorized=True):
                    with patch.object(flux, "principal", return_value=client if authorized else None):
                        flux.send_log(handler, con, client, key)
                    return result.pop()

                self.assertEqual(read_as(owner), (200, "text/plain", b""))
                self.assertEqual(read_as(other), (401, None, b""))
                self.assertEqual(read_as(owner, ordinary), (401, None, b""))
                self.assertEqual(read_as(owner, uuid4().hex), (404, "text/plain; charset=utf-8", b"File not found."))
                self.assertEqual(read_as(owner, authorized=False), (401, None, b""))
                with con:
                    con.execute("INSERT INTO events(job,stamp,message,source) VALUES(?,?,?,'runner')",
                                (job, "2026-11-24 14:00:01", "Encoding failed\nDiagnostic"))
                self.assertEqual(read_as(owner), (200, "text/plain", b"[2026-11-24 14:00:01] Encoding failed\nDiagnostic\n"))
                archived = "Imported café\r\nWithout a final newline".encode()
                with con:
                    con.execute("INSERT INTO native_job_logs VALUES(?,?,?,0)", (job, "runner", zlib.compress(archived)))
                    con.execute("INSERT INTO flux_expired_storage VALUES(?,0)", (job,))
                self.assertEqual(read_as(owner), (200, "text/plain", archived))
                self.assertEqual(read_as(other), (401, None, b""))

    def test_flux_publication_commits_before_retiring_only_the_owned_upload(self):
        import app

        definition = {"formulaDocument": {"FluxUpload": True}}
        with tempfile.TemporaryDirectory() as directory, patch.object(app, "DATA", Path(directory)):
            data = Path(directory)
            app.setup()
            with closing(app.db()) as con:
                first, replaced, other = (uuid4().hex for _ in range(3))
                with con:
                    for key in (first, replaced, other):
                        workspace = data / key
                        workspace.mkdir()
                        (workspace / "input").write_bytes(b"source")
                        (workspace / "output").write_bytes(b"published")
                        con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)",
                                    (key, "upload.jpg", "Flux Image", "[]", "Complete", "", "old.png"))
                        if key != other:
                            con.execute("INSERT INTO flux_jobs(job,client,upload,media) VALUES(?,?,?,?)",
                                        (key, "owner", str(key), "Image"))

                con.execute("BEGIN IMMEDIATE")
                self.assertTrue(flux.mark_result(con, first, definition, data / first, "final.png", "nested"))
                self.assertTrue((data / first / "input").is_file())
                con.rollback()
                self.assertFalse(flux.source_consumed(con, first))
                flux.reap_sources(con, data)
                self.assertEqual((data / first / "input").read_bytes(), b"source")
                self.assertEqual(flux.rows(con, "owner", job=first)[0][2], "old.png")

                with con:
                    self.assertTrue(flux.mark_result(con, first, definition, data / first, "final.png", "nested"))
                    self.assertTrue(flux.mark_result(con, replaced, definition, data / replaced, "other.png", ""))
                    self.assertFalse(flux.mark_result(con, other, definition, data / other, "untouched.png", ""))
                    self.assertFalse(flux.mark_result(con, first, definition, data / first, "repeat.png", ""))
                    con.execute("UPDATE jobs SET status='Failed',result='' WHERE id=?", (first,))
                new_input = data / replaced / "replacement"
                new_input.write_bytes(b"replacement")
                new_input.replace(data / replaced / "input")
                with self.assertLogs(level="WARNING"):
                    flux.reap_sources(con, data)
                flux.reap_sources(con, data, first)
                record = next(item for item in flux.wire_rows(con, data, "owner", "Image") if item["Uid"] == str(UUID(first)))
                self.assertEqual((record["Status"], record["OutputFileName"], record["FinalSize"]), (4, "final.png", 9))
                self.assertFalse((data / first / "input").exists())
                self.assertEqual((data / first / "output").read_bytes(), b"published")
                self.assertEqual((data / replaced / "input").read_bytes(), b"replacement")
                self.assertEqual((data / other / "input").read_bytes(), b"source")
                self.assertEqual(con.execute("SELECT pending_input FROM flux_publications WHERE job=?", (first,)).fetchone(),
                                 (None,))
                with con:
                    job_lifecycle.retire(con, first, lambda *_: None)
                self.assertFalse(flux.source_consumed(con, first))

    def test_queue_keeps_stock_client_ids_and_preserves_old_receipts(self):
        import app
        import auth
        from threading import Event
        from time import time

        class FixtureRequest:
            client_address = ("127.0.0.1", 45000)

            def __init__(self, token):
                self.headers = {"Authorization": "Bearer " + token}

            def reply(self, body):
                return 200, body

            def send_error(self, status, *_):
                return status, None

        def upload(request, output):
            output.write(request.headers["Authorization"].encode())
            return "..café #1 (Final).png", '{"Format":"Png"}', None

        with tempfile.TemporaryDirectory() as root:
            data = Path(root)
            with patch.object(app, "DATA", data), patch.object(flux.flux_upload, "read", upload):
                app.setup()
                with closing(app.db()) as con:
                    old_id, old_upload, supplied = uuid4(), uuid4(), uuid4()
                    with con:
                        con.execute("UPDATE flux_settings SET enabled=1")
                        for owner in ("first", "second"):
                            con.execute("INSERT INTO flux_connections VALUES(?,?,?,?)",
                                        (owner, auth.digest(owner), "127.0.0.1", time() + 60))
                        con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)",
                                    (old_id.hex, "legacy.png", "Flux Image", "[]", "Complete", "", ""))
                        con.execute("INSERT INTO flux_jobs(job,client,upload,media) VALUES(?,?,?,?)",
                                    (old_id.hex, "first", str(old_upload), "Image"))
                    wake = Event()
                    original = FixtureRequest("first")
                    self.assertEqual(flux.queue(original, con, data, "first", "Image", str(supplied), wake),
                                     (200, [str(supplied)]))
                    self.assertEqual(flux.queue(original, con, data, "first", "Image", str(supplied), wake),
                                     (200, [str(supplied)]))
                    self.assertEqual(flux.queue(FixtureRequest("second"), con, data, "second", "Image",
                                                str(supplied), wake), (409, None))
                    self.assertEqual(flux.queue(original, con, data, "first", "Image", str(old_upload), wake),
                                     (200, [str(old_id)]))
                    self.assertEqual((data / supplied.hex / "input").read_bytes(), b"Bearer first")
                    self.assertEqual(con.execute("SELECT name FROM jobs WHERE id=?", (supplied.hex,)).fetchone()[0],
                                     "caf1Final.png")
                    self.assertEqual(con.execute("SELECT name FROM jobs WHERE id=?", (old_id.hex,)).fetchone()[0],
                                     "legacy.png")
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 2)
                    self.assertTrue(wake.is_set())


    def test_server_output_publication_stages_bytes_before_replacing_a_file(self):
        import app

        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder).resolve()
            data = directory / "data"
            destination = directory / "archive"
            destination.mkdir()
            output = destination / "Movie.mp4"
            output.write_bytes(b"earlier output")
            contents = directory / "converted"
            contents.write_bytes(b"new converted file")
            definition = {"serverDelivery": True}
            actor = ("test", "admin")
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con, closing(app.db()) as observer:
                    with con:
                        flux_output.save(con, {"name":"Archive", "path":str(destination)}, data, actor, "127.0.0.1")
                        uid = flux_output.folders(con)[0]["uid"]
                        requested = flux_output.choose(con, json.dumps({"FolderUid":uid,"RelativePath":"Movie.mkv"}))
                        flux_output.assign(con, "job", requested)

                    with ExitStack() as stack:
                        planned = flux_output.prepare(stack, con, "job", definition, contents, "converted.mp4")
                        with observer:
                            observer.execute("BEGIN IMMEDIATE")
                        self.assertEqual(planned.filename,"Movie.mp4")
                        self.assertEqual(output.read_bytes(),b"earlier output")
                    self.assertEqual(list(destination.iterdir()),[output])

                    with ExitStack() as stack, con:
                        planned = flux_output.prepare(stack, con, "job", definition, contents, "converted.mp4")
                        self.assertEqual(planned.commit(con,"job"),"Saved output to Archive/Movie.mp4")
                    self.assertEqual(output.read_bytes(),contents.read_bytes())
                    self.assertEqual(list(destination.iterdir()),[output])

                    destination.rename(directory / "original")
                    destination.mkdir()
                    with ExitStack() as stack, self.assertRaisesRegex(ValueError,"folder changed after upload"):
                        flux_output.prepare(stack, con, "job", definition, contents, "converted.mp4")
                    self.assertFalse(any(destination.iterdir()))
