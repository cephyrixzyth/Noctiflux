from email.message import Message
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
from collections import namedtuple
from contextlib import closing
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
from uuid import uuid4
import unittest
from unittest.mock import patch

import forge_service
import forge_db
import forge_llm
import forge_generate
import forge_language
import forge_migrate
import forge_tasks
import forge_catalog
import forge_models
import forge_settings
import forge_subsync
import forge_vmaf
import compute


class ForgeTests(unittest.TestCase):
    def test_forge_event_subscribers_receive_latest_committed_revision(self):
        with TemporaryDirectory() as directory:
            store = forge_service.Store(Path(directory),threading.BoundedSemaphore(1),0)
            first, second = store.event_batches(), store.event_batches()
            try:
                initial = b"event: tasks\ndata: 0\n\nevent: uploads\ndata: 0\n\n"
                self.assertEqual(next(first),initial)
                self.assertEqual(next(second),initial)
                for _ in range(3):
                    store.queue("subtitleidentification",{},"Fixture","Desk")
                self.assertEqual(next(first),b"event: tasks\ndata: 3\n\n")
                key = store.queue("subtitleidentification",{},"Cancelled fixture","Desk")["id"]
                store.cancel(key)
                latest = b"event: tasks\ndata: 5\n\n"
                self.assertEqual(next(first),latest)
                self.assertEqual(next(second),latest)
            finally:
                store.close()
            with self.assertRaises(StopIteration):
                next(first)

    def test_running_cancellation_waits_for_backend_cleanup(self):
        started, release = threading.Event(), threading.Event()

        def backend(*args):
            started.set()
            release.wait(5)
            return {"result":{"detectedLanguageCode":"fra"}}

        with TemporaryDirectory() as directory, patch.object(forge_service.Store,"run_backend",side_effect=backend):
            store = forge_service.Store(Path(directory),forge_service.SlotLimit(),1)
            try:
                key = store.queue("subtitleidentification",{},"In progress","Desk")["id"]
                self.assertTrue(started.wait(5))
                self.assertTrue(store.cancel(key))
                self.assertTrue(store.cancel(key))
                self.assertEqual(store.status(key,wire=True)["status"],"Running")
                self.assertIsNone(store.task_details(key)["completed"])
                self.assertEqual(store.running_cancellation(key),forge_service.CANCEL_TASK)
                self.assertEqual(store.task_log(key)["log"].count(f"Task {key} cancellation requested"),1)
                release.set()
                end = time.monotonic()+5
                while f"Task {key} cancelled" not in store.task_log(key)["log"]:
                    self.assertLess(time.monotonic(),end)
                    time.sleep(.03)
                self.assertEqual(store.status(key,wire=True),{"id":key,"status":"Cancelled","result":""})
            finally:
                release.set()
                store.close()

    def test_restart_completes_requested_cancellation_and_recovers_other_work(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            first = forge_service.Store(data,threading.BoundedSemaphore(1),0)
            try:
                cancelled = first.queue("subtitleidentification",{},"Cancelled","Desk")["id"]
                retried = first.queue("subtitleidentification",{},"Retry","Desk")["id"]
                self.assertEqual(first.claim()[0],cancelled)
                self.assertEqual(first.claim()[0],retried)
                first.cancel(cancelled)
                self.assertEqual(first.status(cancelled,wire=True)["status"],"Running")
            finally:
                first.close()
            resumed = forge_service.Store(data,threading.BoundedSemaphore(1),0)
            try:
                self.assertEqual(resumed.status(cancelled,wire=True)["status"],"Cancelled")
                self.assertEqual(resumed.status(retried,wire=True)["status"],"Pending")
                self.assertEqual(resumed.claim()[0],retried)
            finally:
                resumed.close()

    def test_task_result_accepts_serialized_stock_results(self):
        identifier = str(uuid4())
        raw = json.dumps({"Tracks":[{"Name":"English.srt","Content":"sample"}],"LanguageCode":"eng"})
        with patch("compute.forge_call",return_value={"status":2,"result":raw}):
            result = compute.task_result({},identifier,"Desk")
        self.assertEqual(result,{"tracks":[{"name":"English.srt","content":"sample"}],"languageCode":"eng"})
        self.assertEqual(compute.subtitle_download(result,0),(b"sample","English.srt"))

    def test_zero_task_limit_preserves_waiting_and_running_work(self):
        with TemporaryDirectory() as directory:
            store = forge_service.Store(Path(directory),threading.BoundedSemaphore(1),0)
            try:
                kind = "subtitleidentification"
                running = store.queue(kind,{},"Running","Agent")["id"]
                waiting = store.queue(kind,{},"Waiting","Agent")["id"]
                self.assertEqual(store.claim()[0],running)
                store.settings({"kind":kind,"values":{"concurrency":0}})
                with self.assertRaisesRegex(forge_service.TaskDisabledError, "SubtitleIdentification is disabled"):
                    store.queue(kind,{},"Rejected","Agent")
                self.assertIsNone(store.claim())
                other = store.queue("computevmaf",{},"Other task","Agent")["id"]
                self.assertEqual(store.claim()[0],other)
                self.assertEqual(store.task_details(running)["state"],"Running")
                self.assertEqual(store.task_details(waiting)["state"],"Queued")
                store.settings({"kind":kind,"values":{"concurrency":2}})
                self.assertEqual(store.claim()[0],waiting)
            finally:
                store.close()

    def test_manual_subtitle_generation_queues_unselected_tracks_with_reference_defaults(self):
        key = str(uuid4())
        kind, _, fields = forge_catalog.manual("generatesubtitles", {"FileGuid":key})
        self.assertEqual(kind, "GenerateSubtitles")
        self.assertFalse(fields["FullSubtitles"])
        self.assertFalse(fields["ForceSubtitles"])
        with TemporaryDirectory() as directory:
            uploads = Path(directory)
            (uploads/key).touch()
            with self.assertRaisesRegex(ValueError, "Neither forced nor full subtitles"):
                forge_tasks.run(kind.lower(), fields, uploads, {})

    def test_raw_forge_bitmap_uses_reference_final_cue_timing(self):
        from test_subtitle_ops import fixture

        with TemporaryDirectory() as folder:
            root = Path(folder)
            _, source = fixture(root, "MORNING")
            key = str(uuid4())
            uploaded = root / key
            source.rename(uploaded)
            cases = {"Language":"  ", "FileGuid":key}
            with patch("subtitle_ops.recognize", return_value="MORNING"):
                result = forge_tasks.run("imagesubtitleconverter", cases, root, {}, upload_name="cue.sup")
            self.assertEqual(result, {"srtContent":"1\n00:00:01,000 --> 00:00:09,000\nMORNING\n\n",
                                      "cueCount":1,"language":"eng"})

    def test_subtitle_generation_splits_outputs_and_reuses_translations(self):
        lines = [(0, 1, "Hello"), (2, 3, "Hola"), (3, 4, "Hola"), (5, 6, "(Music)")]
        from unittest.mock import Mock
        translate = Mock(return_value="Hi")
        result = forge_generate.build_tracks(lines, ["eng", "spa", "spa", None], "eng", "eng",
                                             True, True, translate)
        translate.assert_called_once_with("Hola", "spa", "eng")
        full, forced = result["tracks"]
        self.assertEqual((full["kind"], full["cueCount"]), ("full", 4))
        self.assertEqual((forced["kind"], forced["cueCount"]), ("forced", 2))
        self.assertIn("(Music)", full["content"])
        self.assertEqual(compute.subtitle_download(result, 1), (forced["content"].encode(), "English (Forced).srt"))
        forced["name"] = 'bad"\r\n.srt'
        self.assertEqual(compute.subtitle_download(result, 1)[1], "subtitles.srt")

    def test_audio_language_uses_transcription_and_preserves_stock_result_shape(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            uploads = data / "uploads"
            uploads.mkdir()
            source = uploads / str(uuid4())
            source.touch()
            model = data / "faster-whisper/small"
            model.mkdir(parents=True)
            for file in ("model.bin", "config.json", "tokenizer.json"):
                (model / file).touch()
            fields = {"FileGuid":source.name, "SourceLanguage":"fr"}
            with (patch.object(forge_language, "probe_audio", return_value=12),
                  patch.object(forge_language.forge_speech, "run") as speech,
                  patch.object(forge_language, "text_language") as classifier):
                speech.return_value = {"language":"fr", "lines":[[0, 1, "Un bonjour."]]}
                classifier.return_value = None
                self.assertEqual(forge_tasks.run("detectlanguage", fields, uploads, {}),
                                 {"detectedLanguageCode":"fra"})
                speech.assert_called_once_with(source, model, {}, "detect-language-transcript", "fr", None)
                classifier.assert_not_called()
                speech.return_value = {"language":"pt", "lines":[[0, 1, "Bom dia."]]}
                classifier.return_value = "spa"
                self.assertEqual(forge_tasks.run("detectlanguage", fields, uploads, {}),
                                 {"detectedLanguageCode":"spa"})
                classifier.assert_called_once_with("Bom dia.")
                speech.return_value = {"language":"", "lines":[]}
                classifier.return_value = None
                with self.assertRaisesRegex(ValueError, "^Unable to detect language from the audio"):
                    forge_tasks.run("detectlanguage", fields, uploads, {})
            with self.assertRaisesRegex(ValueError, "^File not found or expired"):
                forge_tasks.run("detectlanguage", {"FileGuid":str(uuid4())}, uploads, {})

    def test_audio_language_chunks_merge_intersecting_lines_and_deduplicate_boundary_text(self):
        lines = []
        forge_language.merge_lines(lines, [[0, 4, "Outside"], [12, 20, "First"]],
                                   start=10, end=19, offset=0)
        self.assertEqual(lines, [(12, 19, "First")])
        forge_language.merge_lines(lines, [[6.1, 13.2, "FIRST!"], [14, 19, "Second"]],
                                   start=10, end=22, offset=6)
        self.assertEqual(lines, [(12, 19, "First"), (20, 22, "Second")])

    def test_subtitle_sync_uses_last_reported_timing_and_reference_cue_counting(self):
        self.assertEqual(forge_subsync.timing(""), (0.0, 1.0))
        messages = ("offset seconds: 1.25\nframerate scale factor: 1.02\n"
                    "offset seconds: -0.33\nframerate scale factor: 0.999")
        self.assertEqual(forge_subsync.timing(messages), (-0.33, 0.999))
        captions = "1\n00:00:01,200 --> 00:00:03,456\nCaption points --> elsewhere.\n"
        self.assertEqual(forge_subsync.cue_count(captions, "srt"), 2)
        styled = "[Events]\nDialogue: valid\ndialogue: lowercase\n  Dialogue: spaced\n"
        for format_ in ("ass", "ssa"):
            self.assertEqual(forge_subsync.cue_count(styled, format_), 3)

    def test_vmaf_cache_uses_upload_content_and_scoring_options(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            transcoded = root / "transcoded"
            replacement = root / "new-upload"
            source.write_bytes(b"source payload")
            transcoded.write_bytes(b"transcoded payload")
            replacement.write_bytes(b"transcoded payload")
            key = forge_vmaf.Request(source, transcoded, 6, "yuv420p", False).cache_key()
            duplicate = forge_vmaf.Request(source, replacement, 6, " YUV420P ", False).cache_key()
            swapped = forge_vmaf.Request(transcoded, source, 6, "yuv420p", False).cache_key()
            self.assertEqual(key, duplicate)
            self.assertNotEqual(key, swapped)
            self.assertNotEqual(key, forge_vmaf.Request(source, transcoded, 6, "yuv420p", True).cache_key())
        cache = forge_vmaf.ScoreCache()
        with patch.object(forge_vmaf, "monotonic", return_value=10):
            value = forge_vmaf.single_precision_score(b"40.370275")
            self.assertEqual(value, 40.370274)
            cache.store(key, value)
        with patch.object(forge_vmaf, "monotonic", return_value=86409):
            self.assertEqual(cache.get(duplicate), value)
        with patch.object(forge_vmaf, "monotonic", return_value=86410):
            self.assertIsNone(cache.get(duplicate))

    def test_subtitle_identification_returns_the_language_or_a_failure(self):
        import subtitle_language

        clock = "1\r\n00:00:01,000 --> 00:00:03,000\r\n"
        french = clock + "Bonjour, je suis très heureux de vous rencontrer dans cette belle ville française.\r\n"
        short = clock + "OK\r\n"
        self.assertEqual(subtitle_language.identify(short), {"language": "und", "confidence": 0})
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(forge_tasks.run("subtitleidentification", {"SrtContent": french}, root, {}),
                             {"detectedLanguageCode": "fr"})
            with self.assertRaisesRegex(ValueError, "Unable to identify subtitle language"):
                forge_tasks.run("subtitleidentification", {"SrtContent": short}, root, {})

    def test_cancel_closes_a_stalled_task_response_and_cancels_the_forge_task(self):
        identifier = "ec5069da-3508-447b-942a-53659f1011f4"
        held, release, stopped, completed, cancelled_task = (threading.Event() for _ in range(5))
        errors = []

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                if self.path == f"/remote/task/{identifier}/cancel":
                    cancelled_task.set()
                else:
                    self.rfile.read(int(self.headers["Content-Length"]))
                body = json.dumps({"id":identifier}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                body = b'{"status":1}'
                self.send_response(200)
                self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                self.wfile.write(body[:1])
                self.wfile.flush()
                held.set()
                release.wait(5)

        with TemporaryDirectory() as directory, ThreadingHTTPServer(("127.0.0.1",0),Fixture) as server:
            source = Path(directory) / "sample.srt"
            source.write_text("Bonjour", encoding="utf-8")
            config = {"url":f"http://127.0.0.1:{server.server_port}","token":"test"}
            service = threading.Thread(target=server.serve_forever,daemon=True)
            service.start()

            def request():
                with forge_settings.using(config,"Held response","Fixture",stopped.is_set):
                    try:
                        compute.request("subtitle-language",{},source)
                    except Exception as error:
                        errors.append(error)
                    finally:
                        completed.set()

            client = threading.Thread(target=request,daemon=True)
            client.start()
            try:
                self.assertTrue(held.wait(4))
                stopped.set()
                self.assertTrue(completed.wait(3))
                self.assertTrue(cancelled_task.is_set())
                self.assertEqual([type(error) for error in errors],[InterruptedError])
            finally:
                release.set()
                server.shutdown()
                service.join(4)
                client.join(4)

    def test_portable_forge_migration_preserves_legacy_records_and_shared_uploads(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            source = data/"old.sqlite"
            backup = data/"portable.sqlite"
            media_id = "92eb6b58-f659-44dc-813d-75ddf8ce03d2"
            missing_id = "998ee89f-0948-47a9-9dfc-549eb536bb1e"
            (data/"uploads").mkdir()
            (data/"uploads"/media_id).write_bytes(b"fixture bytes")
            with closing(sqlite3.connect(source)) as con, con:
                forge_service.initialize_schema(con)
                con.execute("ALTER TABLE uploads DROP COLUMN expires")
                con.execute("ALTER TABLE uploads DROP COLUMN agent")
                con.execute("ALTER TABLE uploads DROP COLUMN wire_session")
                con.execute("ALTER TABLE tasks DROP COLUMN progress")
                con.execute("ALTER TABLE tasks DROP COLUMN started")
                con.execute("ALTER TABLE tasks DROP COLUMN completed")
                con.execute("ALTER TABLE tasks DROP COLUMN original_name")
                con.execute("ALTER TABLE tasks DROP COLUMN cancel_requested")
                con.execute("ALTER TABLE tasks DROP COLUMN wire_mode")
                con.execute("DROP INDEX forge_occupying")
                con.execute("ALTER TABLE tasks DROP COLUMN occupying")
                con.executemany("INSERT INTO uploads VALUES(?,?,?)",
                                [(media_id,"sample.wav",1),(missing_id,"missing.wav",2)])
                con.executemany("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?)",
                                [(str(i).zfill(4),"audionormalization","{}","Fixture 🎙","Node",2.5,"Complete","{}",None)
                                 for i in range(forge_migrate.PAGE+1)])
                con.execute("INSERT INTO llm_providers(id,name,url,model,token) VALUES(?,?,?,?,?)",
                            ("fixture","Local","http://localhost/v1","test","fixture-private"))
            original = source.read_bytes()
            report = forge_migrate.migrate(data,from_sqlite=source,to_sqlite=backup)
            self.assertEqual(report,{"records":{"uploads":2,"tasks":forge_migrate.PAGE+1,"task_settings":0,
                                                 "llm_providers":1},"unavailable_uploads":1})
            self.assertEqual(backup.stat().st_mode & 0o777,0o600)
            self.assertEqual(source.read_bytes(),original)
            self.assertEqual((data/"uploads"/media_id).read_bytes(),b"fixture bytes")
            with closing(sqlite3.connect(backup)) as con:
                self.assertEqual(con.execute("SELECT expires,agent,wire_session FROM uploads WHERE id=?",
                                             (media_id,)).fetchone(),(None,"",""))
                self.assertEqual(con.execute("SELECT occupying,progress FROM tasks WHERE id='0000'").fetchone(),(0,None))
                self.assertEqual(con.execute("SELECT original_name,wire_mode FROM tasks WHERE id='0000'").fetchone(),
                                 (None,forge_service.TASK_DURABLE))
                self.assertEqual(con.execute("SELECT token FROM llm_providers").fetchone(),("fixture-private",))
            with self.assertRaisesRegex(ValueError,"new destination"):
                forge_migrate.migrate(data,from_sqlite=source,to_sqlite=backup)
            with patch.object(forge_migrate,"copy_table",side_effect=ValueError("injected copy failure")):
                failed = data/"failed.sqlite"
                with self.assertRaisesRegex(ValueError,"injected copy failure"):
                    forge_migrate.migrate(data,from_sqlite=source,to_sqlite=failed)
                self.assertFalse(failed.exists())

    def test_mysql_connection_preserves_ado_and_url_fields(self):
        fields = forge_db.mysql_parameters(
            'Provider=MariaDB;Server=localhost;Port=3309;Database=forge;Uid=runner;Pwd="quoted;password";'
            'Ssl Mode=VerifyFull;Root Certificate=/tmp/ca.pem'
        )
        self.assertEqual(fields,{"host":"localhost","port":3309,"database":"forge","user":"runner",
                                 "password":"quoted;password","connect_timeout":5,"ssl_ca":"/tmp/ca.pem",
                                 "ssl_verify_cert":True,"ssl_verify_identity":True})
        url = "mysql://runner:p%40ss@localhost/forge?ssl_mode=required"
        self.assertEqual(forge_db.mysql_parameters(url)["password"],"p@ss")
        self.assertTrue(forge_db.mysql_parameters(url)["ssl"])
        with self.assertRaises(ValueError) as problem:
            forge_db.mysql_parameters("mysql://runner:hidden@localhost:0/forge")
        self.assertNotIn("hidden",str(problem.exception))

    def test_postgres_connection_accepts_named_fields_and_quoted_password(self):
        dsn, fields = forge_db.postgres_parameters(
            'Provider=PostgreSQL; Host=localhost; Port=5434; Database=forge; User Id=runner; '
            'Password="a;b=""c"""; SSL Mode=VerifyFull'
        )
        self.assertEqual(dsn, "")
        self.assertEqual(fields, {"host":"localhost","port":"5434","dbname":"forge","user":"runner",
                                  "password":'a;b="c"',"sslmode":"verify-full","connect_timeout":5})
        uri = "postgresql://runner:p%40ss@localhost/forge"
        self.assertEqual(forge_db.postgres_parameters(uri)[0],uri)
        with self.assertRaises(ValueError) as problem:
            forge_db.postgres_parameters('Provider=mysql;Host=localhost;Password=sensitive')
        self.assertNotIn("sensitive",str(problem.exception))

    def test_model_publish_verifies_every_part_and_keeps_local_models(self):
        source = {"config.json":b"config","model.bin":b"model","tokenizer.json":b"tokenizer"}
        metadata = {"fixture":{"repo":"Fixture/weights","revision":"pinned","files":[
            {"name":name,"bytes":len(data),"sha256":hashlib.sha256(data).hexdigest()} for name,data in source.items()]}}
        job = "8fac98e9-0c1d-4dae-826c-1d8f82f666f1"
        with TemporaryDirectory() as folder, patch("forge_models.presets",return_value=metadata):
            data = Path(folder).resolve()
            model = data/"faster-whisper"/"fixture"
            progress = []
            def fetch(url):
                return BytesIO(source[url.split("/")[-1].partition("?")[0]])
            with patch("forge_models.fetch",side_effect=fetch):
                forge_models.download(data,job,"fixture",lambda *event: progress.append(event))
                self.assertFalse(model.exists())
                self.assertEqual(forge_catalog.models(data),[])
                model.mkdir()
                (model/"local").write_text("operator file")
                with self.assertRaisesRegex(ValueError,"already uses this name"):
                    forge_models.publish(data,job,"fixture")
                self.assertEqual((model/"local").read_text(),"operator file")
                (model/"local").unlink()
                model.rmdir()
                forge_models.publish(data,job,"fixture")
                self.assertEqual(forge_catalog.models(data),["fixture"])
                self.assertTrue(forge_models.verified_marker(model,job,"fixture",recheck=True))
                self.assertEqual(progress[-1],(20,20,"bytes"))
            (model/"model.bin").write_bytes(b"other")
            with self.assertRaisesRegex(ValueError,"already uses this name"):
                forge_models.download(data,job,"fixture",lambda *_: None)

    def test_model_queue_is_idempotent_and_rejects_insufficient_space(self):
        with TemporaryDirectory() as folder:
            store = forge_service.Store(Path(folder),threading.BoundedSemaphore(1),0)
            try:
                request = {"model":"tiny","action":"install"}
                self.assertEqual(store.models(request),store.models(request))
                store.models({"model":"tiny","action":"cancel"})
                self.assertIsNone(store.claim())
                stats = namedtuple("DiskUsage",("total","used","free"))(10,8,2)
                with patch("forge_models.shutil.disk_usage",return_value=stats):
                    with self.assertRaisesRegex(ValueError,"needs .* bytes"):
                        store.models(request)
                self.assertEqual(next(row["state"] for row in store.models()["models"] if row["model"]=="tiny"),"Cancelled")
            finally:
                store.close()

    def test_active_model_cancel_removes_partial_files_and_releases_worker(self):
        processes = []
        launch = subprocess.Popen
        with TemporaryDirectory() as folder:
            data = Path(folder).resolve()

            def download(_command, **options):
                worker = (
                    "import json, sys, time\n"
                    "from pathlib import Path\n"
                    "import forge_models\n"
                    "job = json.loads(sys.stdin.buffer.readline())\n"
                    "stage = forge_models.staging(Path(sys.argv[1]), job['id'])\n"
                    "stage.mkdir(parents=True)\n"
                    "(stage / 'model.bin').write_bytes(b'partial')\n"
                    "time.sleep(60)\n"
                )
                child = launch([sys.executable, "-c", worker, str(data)], **options)
                processes.append(child)
                return child

            with patch("forge_service.subprocess.Popen",side_effect=download):
                store = forge_service.Store(data,threading.BoundedSemaphore(1),1)
                try:
                    key = store.models({"model":"tiny","action":"install"})["id"]
                    partial = forge_models.staging(data,key) / "model.bin"
                    deadline = time.monotonic() + 5
                    while not partial.is_file() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertEqual(partial.read_bytes(), b"partial")
                    self.assertEqual(store.models({"model":"tiny","action":"cancel"}),{"id":key})
                    self.assertLess(processes[0].wait(5),0)
                finally:
                    store.close()
            self.assertFalse(forge_models.staging(data,key).exists())
            self.assertEqual(store.status(key)["status"],3)
            # An interrupted cleanup can leave files owned by the cancelled receipt.
            pending = forge_models.staging(data,key)
            pending.mkdir()
            (pending/"model.bin").write_bytes(b"stale")
            reopened = forge_service.Store(data,threading.BoundedSemaphore(1),0)
            try:
                self.assertFalse(pending.exists())
                self.assertEqual(reopened.status(key)["status"],3)
            finally:
                reopened.close()

    def test_local_whisper_catalog_distinguishes_ggml_and_model_directories(self):
        with TemporaryDirectory() as folder:
            data = Path(folder)
            models = data/"faster-whisper"
            models.mkdir()
            (models/"legacy.bin").touch()
            model = models/"custom"
            model.mkdir()
            for name in ("config.json","tokenizer.json","model.bin"):
                (model/name).touch()
            (models/"partial").mkdir()
            (models/"alias").symlink_to(model)
            fields = {field["key"]:field for field in forge_catalog.setting_fields("generatesubtitles",data)}
            self.assertEqual(fields["model"]["choices"],["","custom","legacy.bin"])
            self.assertEqual(fields["model"]["choiceLabels"]["custom"],"custom (Faster-Whisper)")

    def test_speech_requests_preserve_full_and_forced_tracks(self):
        identifier = "ec5069da-3508-447b-942a-53659f1011f4"
        messages = []

        def exchange(_config, method, path, _agent, **options):
            messages.append((method,path,options))
            if method=="POST":
                return {"id":identifier}
            return {"status":2,"result":{"Tracks":[
                {"LanguageCode":"es","Kind":"Forced","Content":"SPANISH"},
                {"LanguageCode":"en","Kind":"Full","Content":"ENGLISH"}]}}

        config = {"url":"http://127.0.0.1:8790","token":"fixture"}
        with forge_settings.using(config,"Speech","Fixture"), patch("compute.forge_call",side_effect=exchange):
            result = compute.request("subtitle-speech",{"forced_language":"es"},Path("/tmp/speech.wav"))
        self.assertEqual(result,{"srt":"ENGLISH","language":"en","forced_srt":"SPANISH"})
        self.assertEqual(messages[1][2]["body"],{"fileGuid":identifier,"fullSubtitles":True,
                                                "forceSubtitles":True,"translateLanguage":"es"})

    def test_bitmap_ocr_falls_back_per_bitmap_and_caches_repetitions(self):
        with TemporaryDirectory() as folder:
            image = Path(folder)/"subtitle.png"
            image.write_bytes(b"fixture")
            settings = {"provider":"first","fallback_provider":"second","llm":{"id":"first"},
                        "fallback_llm":{"id":"second"},"fallback_local":True}
            calls, progress = [], []

            def read_bitmap(provider, path, language):
                calls.append((provider["id"],path,language))
                if provider["id"]=="first":
                    raise ValueError("Provider unavailable")
                return "Caption"

            def process(_task,_path,*,recognizer):
                self.assertEqual([recognizer(image),recognizer(image)],["Caption","Caption"])
                return {"srt":"1\n00:00:01,000 --> 00:00:03,000\nCaption\n"}

            with (patch("forge_llm.read_bitmap",side_effect=read_bitmap),
                  patch("subtitle_ops.process",side_effect=process),
                  patch("subtitle_ops.recognize") as local):
                output = forge_tasks.convert_bitmaps(image,"eng",settings,lambda *p: progress.append(p))
                local.assert_not_called()
            self.assertEqual(calls,[("first",image,"eng"),("second",image,"eng")])
            self.assertEqual(progress,[(1,None,"images"),(2,None,"images")])
            self.assertEqual((output["cueCount"],output["imagesProcessed"],output["fallbackCount"]),(1,2,1))

    def test_provider_cues_keep_timing_and_wrap_with_context(self):
        lines = [f"{index}\r\n00:00:{index:02},000 --> 00:00:{index:02},500\r\n<i>Cue {index}</i>\r\n"
                 for index in range(1,8)]
        text = "\r\n".join(lines).rstrip("\r\n")
        requests, progress = [], []

        def reply(_provider, messages):
            request = json.loads(messages[1]["content"])
            requests.append(request)
            translations = [{"id":cue["id"],"text":cue["text"].replace("Cue","Línea")}
                            for cue in reversed(request["cues"]) if cue["id"]!=5]
            return "```json\n" + json.dumps({"translations":translations}) + "\n```"

        with patch("forge_llm.complete",side_effect=reply):
            result = forge_llm.translate({},text,"eng","spa",5,2,2,lambda *p: progress.append(p))
        self.assertEqual(requests[0]["contextBefore"],[])
        self.assertEqual(requests[0]["contextAfter"],["<i>Cue 6</i>","<i>Cue 7</i>"])
        self.assertEqual(requests[1]["contextBefore"],["<i>Cue 4</i>","<i>Cue 5</i>"])
        self.assertEqual(requests[1]["contextAfter"],[])
        expected = "\r\n".join(line if index==6 else line.replace("Cue","Línea")
                              for index,line in enumerate(lines,1)).rstrip("\r\n")
        self.assertEqual(result,{"translatedSrt":expected,"cueCount":7,"errorCount":1})
        self.assertEqual(progress,[(5,7),(7,7)])

    def test_translation_preview_uses_selected_provider_without_queuing_or_saving(self):
        with TemporaryDirectory() as folder:
            store = forge_service.Store(Path(folder),threading.BoundedSemaphore(1),0)
            try:
                provider, = store.providers({"action":"save","name":"Preview","kind":"ollama","model":"fixture"})
                prior = store.settings()
                params = {"LlmUid":provider["id"],"SourceLanguageCode":"eng","TargetLanguageCode":"spa",
                          "SrtContent":"1\n00:00:01,000 --> 00:00:03,000\nHello."}
                data = json.dumps(params).encode()
                request = SimpleNamespace(headers=Message(),rfile=BytesIO(data),
                                          json_reply=lambda value,code=200:(code,value))
                request.headers["Content-Length"] = str(len(data))
                with patch.object(forge_llm,"complete",return_value="1 ||| Hola."):
                    status, result = store.translation_test(request)
                self.assertEqual(status,200)
                self.assertEqual(result,{"translatedSrt":"1\n00:00:01,000 --> 00:00:03,000\nHola.",
                                         "cueCount":1,"errorCount":0})
                self.assertEqual(store.settings(),prior)
                self.assertEqual(store.recent(),[])
            finally:
                store.close()

    def test_typed_subtitle_translation_language_names_follow_forge(self):
        for code,label in {"ZhT":"Chinese Traditional","GA":"Ga","MI":"Māori","Gre":"Gre",
                           "EL":"Greek, Modern (1453-)","zzZ":"zzZ","fr":"French"}.items():
            with self.subTest(code=code):
                self.assertEqual(forge_llm.forge_language_name(code),label)

    def test_typed_subtitle_translation_retries_and_uses_translated_context(self):
        source = ("4\n00:00:01,000 --> 00:00:02,000\nHello.\n\n"
                  "8\n00:00:03,000 --> 00:00:04,000\nGoodbye.\n")
        provider = {"kind":"ollama"}
        settings = {"provider":"fixture","llm":provider,"batch":1,"before":1,"after":1}
        params = {"SrtContent":source,"SourceLanguageCode":"eng","TargetLanguageCode":"spa"}
        with patch.object(forge_llm,"complete",side_effect=["","1 ||| Hola.","Adiós."]) as complete, \
                patch("time.sleep") as delay:
            result = forge_tasks.run("subtitletranslator",params,Path("/unused"),settings)
        self.assertEqual(result,{"translatedSrt":("1\n00:00:01,000 --> 00:00:02,000\nHola.\n\n"
                                                  "2\n00:00:03,000 --> 00:00:04,000\nAdiós."),
                                 "cueCount":2,"errorCount":0,"sourceLanguageCode":"eng","targetLanguageCode":"spa"})
        self.assertIn("English to Spanish",complete.call_args_list[0].args[1][0]["content"])
        self.assertEqual(complete.call_args_list[0],complete.call_args_list[1])
        self.assertIn("[Before: Hola.]",complete.call_args_list[2].args[1][1]["content"])
        delay.assert_called_once_with(3)

    def test_subtitle_provider_keys_and_selection_are_protected(self):
        with TemporaryDirectory() as folder:
            store = forge_service.Store(Path(folder),threading.BoundedSemaphore(1),0)
            try:
                profile = dict(name="Studio",url="http://127.0.0.1:1234/v1",model="translator")
                listed = store.providers({"action":"save",**profile,"key":"fixture-key"})[0]
                self.assertTrue(listed["hasKey"])
                self.assertNotIn("fixture-key",str(listed))
                store.providers({"action":"save","id":listed["id"],**profile})
                store.settings({"kind":"subtitletranslator","values":{"provider":listed["id"]}})
                store.queue("subtitletranslator",{},"Fixture","Operator")
                self.assertEqual(store.claim()[3]["llm"]["key"],"fixture-key")
                with self.assertRaisesRegex(ValueError,"Choose another provider"):
                    store.providers({"action":"delete","id":listed["id"]})
                listed = store.providers({"action":"save","id":listed["id"],**profile,
                                          "url":"https://other.example/v1"})[0]
                self.assertFalse(listed["hasKey"])
                store.settings({"kind":"subtitletranslator","values":{"provider":""}})
                self.assertEqual(store.providers({"action":"delete","id":listed["id"]}),[])
            finally:
                store.close()

    def test_upload_maintenance_expires_old_files_and_trims_to_ninety_percent(self):
        with TemporaryDirectory() as directory, patch.object(forge_service, "GIB", 1000):
            store = forge_service.Store(Path(directory), threading.BoundedSemaphore(1), 0)
            try:
                before = time.time()
                fixtures = {"expired":(30,3700,-1), "expired_recent":(10,10,-1),
                            "oldest":(70,4000,7200), "middle":(90,3900,7200),
                            "newest":(840,3800,7200), "queued":(20,4200,-1)}
                keys = {}
                with closing(store.connect()) as con, con:
                    for label, (size, age, expires) in fixtures.items():
                        key = keys[label] = str(uuid4())
                        (store.uploads / key).write_bytes(b"x"*size)
                        con.execute("INSERT INTO uploads(id,name,created,expires) VALUES(?,?,?,?)",
                                    (key,label,before-age,before+expires))
                store.queue("audionormalization", {"FileGuid":keys["queued"]}, "", "")
                result = store.upload_settings({"maxUploadStorageGb":1})
                self.assertEqual(result["usedUploadBytes"], 870)
                for label in ("expired","oldest","middle"):
                    self.assertFalse((store.uploads / keys[label]).exists(), label)
                self.assertEqual({row["name"] for row in result["uploads"]},
                                 {"expired_recent","newest","queued"})
                with closing(store.connect()) as con:
                    records = {row[0] for row in con.execute("SELECT name FROM uploads")}
                self.assertEqual(records, {"expired_recent","newest","queued"})
            finally:
                store.close()
            resumed = forge_service.Store(Path(directory), threading.BoundedSemaphore(1), 0)
            try:
                self.assertEqual(resumed.upload_settings()["maxUploadStorageGb"], 1)
                self.assertEqual(resumed.upload_settings()["usedUploadBytes"], 870)
            finally:
                resumed.close()

    def test_upload_capacity_reserves_in_flight_requests_and_keeps_expiry_header(self):
        with TemporaryDirectory() as directory, patch.object(forge_service, "GIB", 32):
            store = forge_service.Store(Path(directory), threading.BoundedSemaphore(1), 0)
            reached = threading.Event()
            release = threading.Event()
            reported = []

            class SlowBody(BytesIO):
                def read(self, length):
                    reached.set()
                    if not release.wait(3):
                        raise AssertionError("Timed out waiting to resume upload")
                    return super().read(length)

            def request(stream, length):
                headers = Message()
                headers["Content-Length"] = str(length)
                headers["x-file-expiry"] = "7"
                headers["x-agent-name"] = "Fixture"
                return SimpleNamespace(headers=headers,rfile=stream)

            def send():
                try:
                    reported.append(store.receive(request(SlowBody(b"x"*24),24), limit=32))
                except Exception as error:
                    reported.append(error)

            worker = threading.Thread(target=send)
            try:
                store.upload_settings({"maxUploadStorageGb":1})
                worker.start()
                self.assertTrue(reached.wait(3))
                with self.assertRaises(forge_service.UploadCapacityError):
                    store.receive(request(BytesIO(b"y"*12),12), limit=32)
                release.set()
                worker.join(3)
                self.assertEqual(len(reported),1)
                self.assertIsInstance(reported[0],dict)
                upload, = store.upload_settings()["uploads"]
                self.assertEqual((upload["id"],upload["agent"],upload["bytes"]),
                                 (reported[0]["id"],"Fixture",24))
                self.assertEqual(upload["expires"]-upload["created"],60)
                self.assertEqual(store.upload_reserved,0)
            finally:
                release.set()
                if worker.ident is not None:
                    worker.join(3)
                store.close()

    def test_upload_cursor_stays_valid_after_removing_its_boundary_record(self):
        with TemporaryDirectory() as directory, patch.object(forge_service,"UPLOAD_PAGE_SIZE",2):
            store = forge_service.Store(Path(directory),threading.BoundedSemaphore(1),0)
            now=time.time()
            keys=[f"00000000-0000-4000-8000-{i:012d}" for i in range(5)]
            try:
                with closing(store.connect()) as con, con:
                    for i,key in enumerate(keys):
                        (store.uploads/key).write_bytes(b"x")
                        con.execute("INSERT INTO uploads(id,name,created,expires) VALUES(?,?,?,?)",
                                    (key,str(i),now+(i==4),now+3600))
                first=store.upload_settings()
                self.assertEqual([row["id"] for row in first["uploads"]],[keys[4],keys[0]])
                self.assertEqual(store.delete_uploads(keys[0])["removed"],1)
                second=store.upload_settings(cursor=first["nextCursor"])
                self.assertEqual([row["id"] for row in second["uploads"]],keys[1:3])
                final=store.upload_settings(cursor=second["nextCursor"])
                self.assertEqual([row["id"] for row in final["uploads"]],[keys[3]])
                self.assertNotIn("nextCursor",final)
                for invalid in ("",True,"nan:"+keys[0], "3:bad"):
                    with self.assertRaisesRegex(ValueError,"Invalid Forge upload cursor"):
                        store.upload_settings(cursor=invalid)
            finally:
                store.close()

    def test_upload_removal_rolls_back_files_and_preserves_queued_inputs(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = forge_service.Store(root, threading.BoundedSemaphore(1), 0)
            keys = {}
            try:
                now = time.time()
                with closing(store.connect()) as con, con:
                    for label in ("protected", "unlinked", "blocked"):
                        key = keys[label] = str(uuid4())
                        (store.uploads/key).write_bytes(label.encode())
                        con.execute("INSERT INTO uploads(id,name,created,expires) VALUES(?,?,?,?)",
                                    (key,label,now,now+3600))
                    con.execute("""CREATE TRIGGER refuse_upload_delete BEFORE DELETE ON uploads
                        WHEN OLD.name='blocked' BEGIN SELECT RAISE(ABORT,'fixture removal refused'); END""")
                companions = {label: store.publish_bitmap_subtitle(key, label) for label, key in keys.items()}
                store.queue("audionormalization", {"FileGuid":keys["protected"]}, "", "")
                self.assertEqual(store.delete_uploads(keys["protected"]),{"removed":0,"protected":1,"failed":0})
                with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture removal refused"):
                    store.delete_uploads()
                self.assertFalse(list(store.uploads.glob(".retired-*")))
                for label, key in keys.items():
                    self.assertEqual((store.uploads/key).read_bytes(),label.encode())
                    self.assertEqual(companions[label].read_bytes(), label.encode("utf-8-sig"))
                with closing(store.connect()) as con, con:
                    con.execute("DROP TRIGGER refuse_upload_delete")
                self.assertEqual(store.delete_uploads(),{"removed":2,"protected":1,"failed":0})
                self.assertFalse(companions["blocked"].exists())
                self.assertFalse(companions["unlinked"].exists())
                self.assertEqual(store.delete_uploads(keys["blocked"]),{"removed":0,"protected":0,"failed":0})
                identifier = keys["protected"]
                (store.uploads/identifier).rename(store.uploads/(".retired-"+identifier))
                active_subtitle = companions["protected"]
                active_subtitle.rename(store.uploads / (".retired-" + active_subtitle.name))
            finally:
                store.close()
            resumed = forge_service.Store(root, threading.BoundedSemaphore(1), 0)
            try:
                self.assertEqual((resumed.uploads/identifier).read_bytes(),b"protected")
                self.assertEqual(active_subtitle.read_bytes(), "protected".encode("utf-8-sig"))
                self.assertFalse(list(resumed.uploads.glob(".retired-*")))
                self.assertEqual(resumed.upload_settings()["usedUploadBytes"],9)
            finally:
                resumed.close()

    def test_restart_retires_only_unprotected_bitmap_uploads_from_wire_sessions(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = forge_service.Store(root, threading.BoundedSemaphore(1), 0)
            keys = {name: str(uuid4()) for name in ("converted", "active", "durable", "unconverted")}
            try:
                now = time.time()
                with closing(store.connect()) as con, con:
                    for name, key in keys.items():
                        (store.uploads / key).write_bytes(name.encode())
                        session = "" if name == "durable" else store.wire_session
                        con.execute("INSERT INTO uploads(id,name,created,expires,wire_session) VALUES(?,?,?,?,?)",
                                    (key, name, now, now + 3600, session))
                for name in ("converted", "active", "durable"):
                    store.publish_bitmap_subtitle(keys[name], name)
                store.queue("imagesubtitleconverter", {"FileGuid": keys["active"]}, "", "")
            finally:
                store.close()

            resumed = forge_service.Store(root, threading.BoundedSemaphore(1), 0)
            try:
                with closing(resumed.connect()) as con:
                    stored_keys = {key for key, in con.execute("SELECT id FROM uploads")}
                self.assertEqual(stored_keys, {keys[name] for name in ("active", "durable", "unconverted")})
                self.assertEqual({path.name for path in resumed.uploads.iterdir()},
                                 stored_keys | {keys[name] + ".srt" for name in ("active", "durable")})
            finally:
                resumed.close()

    def test_chunked_requests_are_framed_and_bounded(self):
        headers = Message()
        headers["Transfer-Encoding"] = "chunked"
        body = b"3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n"
        handler = SimpleNamespace(headers=headers,rfile=BytesIO(body))
        self.assertEqual(b"".join(forge_service.body_chunks(handler,5)),b"abcde")
        for invalid,limit in [(body,4),(body[:-3],5),(b"+2\r\nab\r\n0\r\n\r\n",5)]:
            with self.subTest(invalid=invalid,limit=limit), self.assertRaises(ValueError):
                handler.rfile = BytesIO(invalid)
                list(forge_service.body_chunks(handler,limit))
        headers["Content-Length"] = "5"
        handler.rfile = BytesIO(body)
        with self.assertRaises(ValueError):
            list(forge_service.body_chunks(handler,5))

    def test_running_cancellation_terminates_worker_and_survives_restart(self):
        launched = threading.Event()
        process = []
        launch = subprocess.Popen

        def start_process(_argv, **options):
            child = launch([sys.executable,"-c","import time; time.sleep(60)"],**options)
            process.append(child)
            launched.set()
            return child

        with TemporaryDirectory() as folder:
            capacity = threading.BoundedSemaphore(1)
            with patch("forge_service.subprocess.Popen",side_effect=start_process):
                store = forge_service.Store(Path(folder),capacity,1)
                try:
                    key = store.queue("audionormalization",{},"Fixture","Test")["id"]
                    self.assertTrue(launched.wait(5))
                    self.assertEqual(store.status(key)["status"],1)
                    self.assertTrue(store.cancel(key))
                    self.assertLess(process[0].wait(5),0)
                finally:
                    store.close()
            reopened = forge_service.Store(Path(folder),capacity,1)
            try:
                self.assertEqual(reopened.recent()[0]["state"],"Cancelled")
                self.assertEqual(reopened.status(key),{
                    "id":key,"status":3,"error":"Operation cancelled","result":None})
            finally:
                reopened.close()

    def test_new_forge_task_defaults_and_saved_settings_after_restart(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            store = forge_service.Store(data,threading.BoundedSemaphore(1),0)
            try:
                configs = {task["name"]:task["values"] for task in store.settings()["tasks"]}
                self.assertEqual({key:value["concurrency"] for key,value in configs.items()},
                    {"ComputeVmaf":2,"AudioNormalization":4,"GenerateSubtitles":2,"DetectLanguage":2,
                     "SubtitleTranslator":2,"ImageSubtitleConverter":2,"SubtitleIdentification":4,"SubtitleSync":2})
                self.assertEqual(configs["ComputeVmaf"]["threads"],1)
                translation = configs["SubtitleTranslator"]
                self.assertEqual((translation["batch"],translation["before"],translation["after"]),(15,5,5))
                store.settings({"kind":"subtitletranslator","values":{"concurrency":1,"before":2,"after":3}})
            finally:
                store.close()
            reopened = forge_service.Store(data,threading.BoundedSemaphore(1),0)
            try:
                translation = next(task["values"] for task in reopened.settings()["tasks"] if task["id"]=="subtitletranslator")
                self.assertEqual((translation["concurrency"],translation["before"],translation["after"]),(1,2,3))
            finally:
                reopened.close()

    def test_task_queue_pages_stay_stable_when_a_boundary_task_leaves(self):
        with TemporaryDirectory() as directory, patch.object(forge_service,"TASK_PAGE_SIZE",2):
            store = forge_service.Store(Path(directory),threading.BoundedSemaphore(1),0)
            try:
                keys = [store.queue("computevmaf",{},str(index),"Fixture")["id"] for index in range(5)]
                self.assertEqual(store.claim()[0],keys[0])
                self.assertEqual([row["id"] for row in store.queue_view("processing")["items"]],keys[:1])
                first = store.queue_view("upcoming")
                self.assertEqual([row["id"] for row in first["items"]],keys[1:3])
                store.cancel(keys[2])
                second = store.queue_view("upcoming",cursor=first["nextCursor"])
                self.assertEqual([row["id"] for row in second["items"]],keys[3:])
                self.assertNotIn("nextCursor",second)
                with closing(store.connect()) as con, con:
                    con.execute("UPDATE tasks SET state='Failed',completed=? WHERE id=?",(time.time(),keys[0]))
                self.assertEqual([row["id"] for row in store.queue_view("recent","3","ComputeVmaf")["items"]],keys[:1])
                self.assertEqual(store.queue_view("recent","Cancelled")["items"],[])
            finally:
                store.close()

    def test_task_logs_persist_validate_ids_and_redact_provider_secrets(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            store = forge_service.Store(data,threading.BoundedSemaphore(1),0)
            try:
                key=store.queue("subtitleidentification",{},"sample","")["id"]
                self.assertEqual(store.task_log(key),{"id":key,"log":"","truncated":False})
                text=store.redact_task_log("Using fixture-key",{"llm":{"key":"fixture-key"}})
                store.append_task_log(key,text)
                store.append_task_log(key,"  ")
                store.append_task_log("../invalid","must stay inside the data directory")
                self.assertFalse((data/"invalid.log").exists())
                self.assertTrue(store.cancel(key))
                log=store.task_log(key)
                self.assertIn("Using [redacted]",log["log"])
                self.assertIn("Task cancelled",log["log"])
                self.assertEqual(len(log["log"].splitlines()),2)
            finally:
                store.close()
            reopened=forge_service.Store(data,threading.BoundedSemaphore(1),0)
            try:
                self.assertEqual(reopened.task_log(key),log)
            finally:
                reopened.close()

    def test_task_details_keep_original_name_after_upload_removal(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            store = forge_service.Store(data,threading.BoundedSemaphore(1),0)
            try:
                upload = str(uuid4())
                now = time.time()
                with closing(store.connect()) as con, con:
                    con.execute("INSERT INTO uploads(id,name,created,expires) VALUES(?,?,?,?)",
                                (upload,"Dialogue.wav",now,now+60))
                key = store.queue("audionormalization",{"fileGuid":upload},"Review audio","Desk agent")["id"]
                self.assertEqual(store.task_details(key)["elapsed"],"-")
                with closing(store.connect()) as con, con:
                    con.execute("DELETE FROM uploads WHERE id=?", (upload,))
                    con.execute("UPDATE tasks SET state='Complete',started=?,completed=?,result=? WHERE id=?",
                                (1000,1179,'{"filter":"volume=1.25dB"}',key))
                store.append_task_log(key,"Fixture complete")
                details = store.task_details(key)
                self.assertEqual((details["name"],details["agent"],details["originalName"]),
                                 ("Review audio","Desk agent","Dialogue.wav"))
                self.assertEqual((details["started"],details["completed"],details["elapsed"],details["resultText"]),
                                 (1000,1179,"2 minutes","volume=1.25dB"))
                self.assertIn("Fixture complete",details["log"])
                self.assertIsNone(store.task_details(str(uuid4())))
            finally:
                store.close()
            reopened = forge_service.Store(data,threading.BoundedSemaphore(1),0)
            try:
                self.assertEqual(reopened.task_details(key),details)
            finally:
                reopened.close()

    def test_dashboard_persists_task_timestamps_and_groups_finished_work(self):
        with TemporaryDirectory() as directory, patch.object(
                forge_service.Store,"run_backend",side_effect=[{"result":{"language":"fra"}},
                                                               {"error":" Input  file missing "}]):
            location = Path(directory)
            store = forge_service.Store(location,threading.BoundedSemaphore(1),1)
            try:
                complete=store.queue("subtitleidentification",{},"Complete fixture","Node")["id"]
                failed=store.queue("subtitleidentification",{},"Failed fixture","Node")["id"]
                end=time.monotonic()+5
                while store.status(failed)["status"] not in (2,3):
                    self.assertLess(time.monotonic(),end)
                    time.sleep(.03)
                self.assertEqual(store.status(complete)["status"],2)
                self.assertEqual(store.status(failed)["status"],3)
                figures=store.dashboard("24h","SubtitleIdentification","")
                self.assertEqual(figures["metrics"],{"totalTasks":2,"failedTasks":1,
                                                     "previousTasks":0,"previousFailedTasks":0})
                for task in figures["recent"]:
                    self.assertLessEqual(task["created"],task["started"])
                    self.assertLessEqual(task["started"],task["completed"])
                self.assertEqual(figures["charts"]["outcomes"],
                    [{"label":"SubtitleIdentification","percentage":50,"value":"1 ok, 1 failed"}])
                self.assertEqual(figures["charts"]["failureReasons"],
                    [{"label":"Input file missing","percentage":100,"value":"1"}])
            finally:
                store.close()
            reopened=forge_service.Store(location,threading.BoundedSemaphore(1),0)
            try:
                self.assertEqual(reopened.dashboard("24h","SubtitleIdentification",""),figures)
            finally:
                reopened.close()

    def test_service_settings_resize_shared_capacity_and_supply_the_vmaf_default(self):
        with TemporaryDirectory() as directory, patch.object(forge_service.Store,"work"):
            data = Path(directory)
            slots = forge_service.SlotLimit()
            store = forge_service.Store(data,slots,None)
            try:
                self.assertEqual(store.service_options()["workers"],2)
                self.assertTrue(slots.acquire(blocking=False))
                self.assertTrue(slots.acquire(blocking=False))
                store.service_options({"workers":1,"vmafThreads":3})
                slots.release()
                self.assertFalse(slots.acquire(blocking=False))
                slots.release()
                self.assertTrue(slots.acquire(blocking=False))
                slots.release()

                first = store.queue("computevmaf",{},"","")["id"]
                store.settings({"kind":"computevmaf","values":{"threads":0}})
                self.assertEqual(store.claim()[3]["threads"],3)
                second = store.queue("subtitleidentification",{},"","")["id"]
                self.assertIsNone(store.claim())
                store.service_options({"workers":2})
                self.assertEqual(store.claim()[0],second)
                with closing(store.connect()) as con, con:
                    con.execute("UPDATE tasks SET state='Complete',occupying=0 WHERE id IN (?,?)",(first,second))
                store.settings({"kind":"computevmaf","values":{"threads":4}})
                store.queue("computevmaf",{},"","")
                self.assertEqual(store.claim()[3]["threads"],4)
                store.service_options({"vmafThreads":None})
                with self.assertRaisesRegex(ValueError,"from 1 to 32"):
                    store.service_options({"workers":True})
                self.assertEqual(store.service_options()["workers"],2)
            finally:
                store.close()

            reopened = forge_service.Store(data,forge_service.SlotLimit(),None)
            try:
                self.assertIsNone(reopened.service_options()["vmafThreads"])
                self.assertEqual(reopened.service_options()["workers"],2)
            finally:
                reopened.close()

    def test_task_limit_survives_reopen_and_skips_saturated_task_kind(self):
        with TemporaryDirectory() as folder:
            capacity = threading.BoundedSemaphore(2)
            store = forge_service.Store(Path(folder),capacity,0)
            store.settings({"kind":"audionormalization","values":{"concurrency":1}})
            first = store.queue("audionormalization",{},"First","Test")["id"]
            second = store.queue("audionormalization",{},"Second","Test")["id"]
            shortcut = store.queue("subtitleidentification",{},"Different kind","Test")["id"]
            self.assertEqual(store.claim()[0],first)
            self.assertEqual(store.claim()[0],shortcut)
            self.assertIsNone(store.claim())
            self.assertTrue(store.cancel(first))
            self.assertIsNone(store.claim(), "A cancelling subprocess still owns its slot")
            store.close()
            reopened = forge_service.Store(Path(folder),capacity,0)
            try:
                saved = next(task for task in reopened.settings()["tasks"] if task["id"]=="audionormalization")
                self.assertEqual(saved["values"],{"concurrency":1})
                self.assertEqual(reopened.claim()[0],second)
                self.assertEqual(reopened.claim()[0],shortcut)
                self.assertIsNone(reopened.claim())
            finally:
                reopened.close()
