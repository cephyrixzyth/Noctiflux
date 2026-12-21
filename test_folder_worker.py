"""Exercise the same claim, snapshot download and upload used by polling workers."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.request import urlopen
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import app
import folder_input
import libraries
import interchange
import uuid
import native_audiobook
import native_files
import remote


class FolderWorkerTests(unittest.TestCase):
    def test_folder_deletion_recovers_after_claim_or_partial_unlink(self):
        crash = """
import json
import os
import sys
import folder_input
facts, phase = json.loads(sys.argv[1])
if phase == 'claimed':
    rename = folder_input.fs.rename_exclusive
    def fault(src_fd, src, dst_fd, dst):
        rename(src_fd, src, dst_fd, dst)
        os._exit(29)
    folder_input.fs.rename_exclusive = fault
else:
    unlink = os.unlink
    def fault(name, *, dir_fd=None):
        unlink(name, dir_fd=dir_fd)
        if name == 'first':
            os._exit(29)
    os.unlink = fault
folder_input.remove_source(facts)
"""
        for phase, changed in (("claimed", False), ("partial", False), ("partial", True)):
            with self.subTest(phase=phase, changed=changed), tempfile.TemporaryDirectory() as temp:
                library = Path(temp).resolve()
                album = library / "Album"
                album.mkdir()
                (album / "first").write_text("original")
                (album / "set").mkdir()
                os.link(album / "first", album / "set" / "hardlink")
                target = library / "outside"
                target.write_text("outside the original")
                (album / "set" / "outside-link").symlink_to(target)
                with native_files.directory_fd(album) as opened:
                    facts = dict(root=str(library), relative="Album", input_type="folder",
                                 signature=native_files.signature(os.fstat(opened)),
                                 entries=folder_input.inventory(opened))
                with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(library): str(library)})):
                    dead = subprocess.run([sys.executable, "-c", crash, json.dumps((facts, phase))],
                                          cwd=Path(__file__).resolve().parent)
                    self.assertEqual(dead.returncode, 29)
                    self.assertFalse(album.exists())
                    hold, = library.glob(".noctiflux-move-*")
                    album.mkdir()
                    (album / "replacement").write_text("operator replacement")
                    if changed:
                        added = hold / "folder" / "set" / "new"
                        added.write_text("unexpected member")
                        with self.assertRaisesRegex(ValueError, "new or changed entry"):
                            folder_input.remove_source(facts)
                        self.assertEqual(added.read_text(), "unexpected member")
                        self.assertEqual((added.parent / "hardlink").read_text(), "original")
                        added.unlink()
                    folder_input.remove_source(facts)
                    self.assertFalse(hold.exists())
                    self.assertEqual((album / "replacement").read_text(), "operator replacement")
                    self.assertEqual(target.read_text(), "outside the original")

    def test_polling_worker_completes_after_deleting_the_working_file(self):
        with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server:
            data = Path(tmp).resolve()
            original = b"preserve the queued snapshot"
            delete_flow = {"start": "delete", "nodes": [
                {"id": "delete", "native": native_files.DELETE_PATH, "model": {}, "ports": {"1": None}},
            ]}
            with patch.object(app, "DATA", data), patch.object(app, "PORT", server.server_port), \
                    patch.dict(os.environ, NOCTIFLUX_NODE_TOKEN="fixture"):
                app.setup()
                key = str(uuid.uuid4())
                folder = data/key
                folder.mkdir()
                (folder/"input").write_bytes(original)
                (folder/"output").write_bytes(b"stale result")
                with closing(app.db()) as con, con:
                    con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)",
                                (key, "fixture.txt", "Delete", json.dumps(delete_flow), "Queued", "", ""))
                base = f"http://127.0.0.1:{server.server_port}"
                listener = threading.Thread(target=server.serve_forever, daemon=True)
                listener.start()
                try:
                    remote.work(base, "Delete worker", "fixture", True)
                    with urlopen(f"{base}/job-status/{key}") as response:
                        details = json.load(response)
                    self.assertEqual((details["status"], details["stage"], details["FinalSize"]),
                                     ("Complete", "No output file", None))
                    with self.assertRaises(HTTPError) as failure:
                        urlopen(f"{base}/output/{key}").close()
                    self.assertEqual(failure.exception.code, 404)
                    failure.exception.close()
                finally:
                    server.shutdown()
                    listener.join()
                with closing(app.db()) as con:
                    self.assertIsNone(con.execute("SELECT 1 FROM leases WHERE job=?", (key,)).fetchone())
                self.assertEqual((folder/"input").read_bytes(), original)
                self.assertFalse((folder/"output").exists())

    def test_scanned_folder_becomes_chaptered_remote_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            library = root/"library"
            album = library/"Album"
            album.mkdir(parents=True)
            for title in ("Part 10","Part 2"):
                subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i","sine=duration=0.12",
                                str(album/(title+".flac"))],check=True)
            data = root/"data"
            with patch.object(app,"DATA",data), patch.dict(os.environ,NOCTIFLUX_NODE_TOKEN="fixture"):
                app.setup()
                steps = {"start":"folder","nodes":[
                    {"id":"folder","native":native_audiobook.FOLDER,"model":{},"ports":{"1":"folderinfo"}},
                    {"id":"folderinfo","native":interchange.LOG,"model":{"log_type":2,
                     "message":"{folder.original_name}|{folder.name}|{folder.path}|{folder.size}|{folder.date.year}|"
                               "{file.path}|{file.original.path}|{file.original_name}"},
                     "ports":{"1":"book"}},
                    {"id":"book","native":native_audiobook.BOOK,"model":{"update_working_file":True},
                     "ports":{"1":"metadata","2":None}},
                    {"id":"metadata","native":interchange.LOG,"model":{"log_type":2,
                     "message":"{library.name}|{library.path}|{libraryFile.Name}|{libraryFile.Uid}|{libraryFile.RelativePath}|{NodeName}|{common}|{folder.original.name}|{folder.original.path}"},
                     "ports":{"1":None}}]}
                prefix="処理"*150
                steps["blueprint"]={"steps":[{"Uid":"folder","Name":prefix+" input"},{"Uid":"folderinfo","Name":"Folder info"},{"Uid":"book","Name":prefix+" output"},{"Uid":"metadata","Name":"Library metadata"}]}
                with closing(app.db()) as con, con:
                    flow = con.execute("INSERT INTO flows(name,steps) VALUES(?,?)",("Audio book",json.dumps(steps))).lastrowid
                    libraries.create(con,dict(name="Albums",path=str(library),flow=flow,input_type="folder",
                                              recursive=False,settle=0))
                libraries.scan_due(app.db,data,threading.Event())
                with ThreadingHTTPServer(("127.0.0.1",0),app.Handler) as server, patch.object(app,"PORT",server.server_port):
                    worker = threading.Thread(target=server.serve_forever,daemon=True)
                    worker.start()
                    try:
                        with patch.dict(os.environ, DOTNET_RUNNING_IN_CONTAINER="true"):
                            remote.work(f"http://127.0.0.1:{server.server_port}","Test worker","fixture",True)
                        with closing(app.db()) as con:
                            job,started,ended,agent = con.execute("SELECT job,started,finished,agent FROM report_jobs").fetchone()
                        with closing(app.db()) as con, con:
                            con.execute("UPDATE libraries SET name='Renamed Albums' WHERE name='Albums'")
                        with urlopen(f"http://127.0.0.1:{server.server_port}/job-status/{job}") as response:
                            details = json.load(response)
                        self.assertEqual((details["LibraryName"],details["RelativePath"],details["IsDirectory"]),("Albums","Album",True))
                        self.assertTrue(details["LibraryUid"])
                        self.assertTrue(started and ended)
                        self.assertEqual((details["ProcessingStarted"], details["ProcessingEnded"]), (started, ended))
                        self.assertEqual((details["AgentName"],agent), ("Test worker","Test worker"))
                        self.assertEqual(details["OriginalSize"], sum(f.stat().st_size for f in album.iterdir()))
                        self.assertEqual(details["FinalSize"], (data/job/"output").stat().st_size)

                    finally:
                        server.shutdown()
                        worker.join()
                with closing(app.db()) as con:
                    job,status,result,stage = con.execute("SELECT id,status,result,stage FROM jobs").fetchone()
                    self.assertEqual((status,result),("Complete","Album.m4b"),stage)
                    expected = f"Info: Albums|{library}|{album}|{uuid.UUID(job)}|Album|Test worker|/app/common|Album|{album} [metadata]"
                    from datetime import datetime
                    stamps = libraries.source_times(con, job)
                    year = datetime.fromtimestamp(stamps["created_ns"]/1e9).year
                    size = sum(f.stat().st_size for f in album.iterdir())
                    folder_log = f"Info: {album}|Album|{album}|{size}|{year}| | | [folderinfo]"
                    self.assertIn((folder_log,), con.execute("SELECT message FROM events WHERE job=?", (job,)).fetchall())
                    self.assertIn((expected,), con.execute("SELECT message FROM events WHERE job=?", (job,)).fetchall())
                    self.assertEqual(dict(con.execute("SELECT element,sum(visits) FROM report_elements GROUP BY element")),
                                     {prefix+" input":1,prefix+" output":1,"Library metadata":1,"Folder info":1})
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM leases").fetchone()[0],0)
                info = json.loads(subprocess.check_output(["ffprobe","-v","error","-show_chapters","-of","json",
                                                           str(data/job/"output")]))
                self.assertEqual([chapter["tags"]["title"] for chapter in info["chapters"]],["Part 2","Part 10"])

    def test_remote_input_checks_worker_path_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root/"track.wav").touch()
            with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({"/library":str(root)})):
                self.assertFalse(remote.needs_remote_input("/library/track.wav"))
                self.assertTrue(remote.needs_remote_input("/library/missing.wav"))
                self.assertTrue(remote.needs_remote_input("upload.wav"))
                self.assertTrue(remote.needs_remote_input("https://example.org/track.wav"))

    def test_worker_continues_after_library_output_and_cleans_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            library, target, data = root/"library", root/"published", root/"data"
            folder = library/"artist"/"album"
            folder.mkdir(parents=True)
            target.mkdir()
            (folder/"track.wav").write_bytes(b"audio fixture")
            (folder.parent/"cover.jpg").write_bytes(b"cover fixture")
            steps = {"start":"copy", "nodes":[
                {"id":"copy", "op":"Copy file", "next":"output"},
                {"id":"output", "native":"library.deliver", "model":{}, "ports":{"1":"observe"}},
                {"id":"observe", "native":interchange.LOG, "model":{"message":"Delivered {file.path}"}, "ports":{"1":None}}]}
            with patch.object(app, "DATA", data), patch.dict(os.environ, NOCTIFLUX_NODE_TOKEN="fixture",
                                                              NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(root):str(root)})):
                app.setup()
                with closing(app.db()) as con, con:
                    output_node = steps["nodes"][1]
                    child_steps = {"start":"output", "nodes":[{**output_node, "ports":{"1":None}}]}
                    child = con.execute("INSERT INTO flows(name,steps) VALUES(?,?)",
                                        ("Library delivery", json.dumps(child_steps))).lastrowid
                    steps["nodes"][1] = {"id":"output", "subflow":child, "next":"observe"}
                    flow = con.execute("INSERT INTO flows(name,steps) VALUES(?,?)",
                                       ("Publish",json.dumps(steps))).lastrowid
                    libraries.create(con, dict(name="Albums", path=str(library), flow=flow, settle=0,
                                               file_type="audio", destination=str(target),
                                               output_mode="new_location", completion="delete_folder"))
                libraries.scan_due(app.db, data, threading.Event())
                with ThreadingHTTPServer(("127.0.0.1",0), app.Handler) as server, patch.object(app,"PORT",server.server_port):
                    listener = threading.Thread(target=server.serve_forever, daemon=True)
                    listener.start()
                    try:
                        remote.work(f"http://127.0.0.1:{server.server_port}", "Test worker", "fixture", True)
                    finally:
                        server.shutdown()
                        listener.join()
                delivered = target/"track.wav"
                with closing(app.db()) as con:
                    [(job,status,stage)] = con.execute("SELECT id,status,stage FROM jobs").fetchall()
                    self.assertEqual(status, "Complete", stage)
                    logs = [r[0] for r in con.execute("SELECT message FROM events WHERE job=?", (job,))]
                    self.assertTrue(any("Delivered " + str(delivered) in line for line in logs), logs)
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM leases").fetchone()[0], 0)
                self.assertEqual(delivered.read_bytes(), b"audio fixture")
                self.assertEqual((data/job/"output").read_bytes(), delivered.read_bytes())
                self.assertEqual(list(library.iterdir()), [])
                self.assertEqual(list(target.iterdir()), [delivered])

    def test_worker_uses_saved_connection_for_media_refresh(self):
        from http.server import BaseHTTPRequestHandler
        import media_connections
        import native_jellyfin

        requests = []
        class Receiver(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("X-MediaBrowser-Token")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"Items":[{"Path":"/media","Id":"item"}]}')

            def do_POST(self):
                requests.append((self.path, self.headers.get("X-MediaBrowser-Token")))
                self.send_response(204)
                self.end_headers()

        with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1",0),Receiver) as media:
            root = Path(tmp)
            data = root/"data"
            with patch.object(app,"DATA",data), patch.dict(os.environ,NOCTIFLUX_NODE_TOKEN="fixture"), patch.object(media_connections,"server_db",None):
                app.setup()
                steps = {"start":"refresh","nodes":[{"id":"refresh","native":native_jellyfin.EMBY,
                         "model":{},"ports":{"1":None,"2":None}}]}
                with closing(app.db()) as con, con:
                    media_connections.save(con,{"service":"Emby","server_url":f"http://127.0.0.1:{media.server_port}",
                        "access_token":"saved","mapping":[{"Key":"clip.mkv","Value":"/media/clip.mkv"}]})
                    con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)",
                                ("test","clip.mkv","refresh",json.dumps(steps),"Queued","",""))
                folder = data/"test"
                folder.mkdir()
                (folder/"input").write_bytes(b"fixture")
                with ThreadingHTTPServer(("127.0.0.1",0),app.Handler) as server, patch.object(app,"PORT",server.server_port):
                    threads = [threading.Thread(target=s.serve_forever,daemon=True) for s in (media,server)]
                    for thread in threads:
                        thread.start()
                    try:
                        worker = "import remote,sys; remote.work(sys.argv[1],'Worker','fixture',True)"
                        subprocess.run([os.sys.executable,"-c",worker,f"http://127.0.0.1:{server.server_port}"],check=True,timeout=20)
                    finally:
                        server.shutdown()
                        media.shutdown()
                        for thread in threads:
                            thread.join()
                with closing(app.db()) as con:
                    self.assertEqual(con.execute("SELECT status FROM jobs WHERE id='test'").fetchone()[0],"Complete")
                self.assertEqual(len(requests),2,requests)
                self.assertEqual(requests[-1],("/Items/item/Refresh?MetadataRefreshMode=FullRefresh","saved"))
