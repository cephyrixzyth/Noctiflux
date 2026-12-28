import io
import errno
import json
import os
import sqlite3
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import graph
import remote
import runner


class ConditionalDeliveryTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        self.steps={"start":"branch","nodes":[
            {"id":"branch","condition":"Extension is","value":"mp3","yes":"publish","no":None},
            {"id":"publish","native":"library.deliver","model":{},"ports":{"1":None}},
        ]}

    @unittest.skipUnless(os.name=="posix","Requires POSIX directory descriptors")
    def test_workspace_cross_volume_commit_and_output_modes(self):
        from contextlib import ExitStack
        import agent_workspace as workspace
        import native_files as fs

        source,destination = self.root/"source",self.root/"result"
        source.write_bytes(b"retained output bytes")
        rename = Path.replace
        def replace(path,target):
            if path==source:
                raise OSError(errno.EXDEV,"Different volume")
            return rename(path,target)
        with patch.object(Path,"replace",replace):
            workspace.promote(source,destination)
        self.assertEqual(destination.read_bytes(),source.read_bytes())
        self.assertFalse(list(self.root.glob(".result-*")))

        existing = self.root/"existing"
        existing.mkdir(mode=0o700)
        warnings = []
        # Select the Linux-specific policy while exercising real descriptor operations.
        token = workspace._policy.set(({"permissionsFiles":640,"permissionsFolders":750,"dontChangeOwner":True},warnings.append))
        try:
            with fs.directory_fd(self.root) as base, ExitStack() as stack:
                fd = fs.descend(base,("existing","new"),stack,create=True)[-1]
                with source.open("rb") as reader:
                    fs.publish(reader,fd,"result",overwrite=False)
                fs.touch("marker",existing/"new"/"result")
        finally:
            workspace._policy.reset(token)
        self.assertEqual(stat.S_IMODE((existing/"new").stat().st_mode),0o750)
        self.assertEqual(stat.S_IMODE((existing/"new"/"result").stat().st_mode),0o640)
        self.assertEqual(stat.S_IMODE((existing/"new"/"marker").stat().st_mode),0o640)
        self.assertEqual(stat.S_IMODE(existing.stat().st_mode),0o700)
        self.assertEqual(warnings,[])

    def test_remote_preserves_deferred_metadata_without_downloading_bytes(self):
        job = {"name": "unreadable.txt", "source_times": {"access_deferred_size": 15}}
        with patch.object(remote.urllib.request, "urlopen") as request:
            self.assertEqual(remote.stage_worker_input(request, job, self.root, {}), (None, None, job["source_times"]))
            self.assertFalse((self.root / "input").exists())
            for invalid in (True, -1, 2**63, "15"):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "Invalid deferred"):
                    remote.stage_worker_input(request, {**job, "source_times": {"access_deferred_size": invalid}}, self.root, {})
            request.assert_not_called()

    def test_selected_branch_enables_library_only_and_retains_download_in_both_cases(self):
        def final(*args):
            yield from ()
            return 1
        with patch.object(graph,"_run_native",final):
            for suffix,expected in [("mp3",True),("wav",False)]:
                work=self.root/suffix
                work.mkdir()
                (work/"input").write_bytes(b"test")
                result=runner.run_with_outcome(self.steps,"sample."+suffix,work,None,lambda *args:None)
                self.assertEqual(result.library_output,expected)
                self.assertEqual(runner.should_deliver(self.steps,result.library_output),expected)
                self.assertEqual((work/"output").read_bytes(),b"test")
        self.assertTrue(runner.should_deliver(["Copy file"],False))

    def test_job_without_a_library_output_finishes_and_keeps_its_file(self):
        source = self.root / "input"
        source.write_bytes(b"fixture")
        published = []
        operations = list(graph.iterate(self.steps, lambda:"sample.mp3", lambda:source,
                                        on_output=lambda:published.append(True)))
        self.assertEqual(operations, [])
        self.assertEqual(published, [True])

    def test_blank_destination_follows_error_connection(self):
        self.steps["nodes"][1]["error"] = "recover"
        self.steps["nodes"].append({"id":"recover", "op":"Copy file", "next":None})
        source = self.root / "input"
        source.write_bytes(b"fixture")
        errors, published = [], []
        operations = list(graph.iterate(self.steps, lambda:"sample.mp3", lambda:source,
                                        library_context={"LibraryOutput":{"OutputDestination":""}},
                                        on_error=lambda key, reason:errors.append((key, reason)),
                                        on_output=lambda:published.append(True)))
        self.assertEqual(operations, ["Copy file"])
        self.assertEqual(errors, [("publish", "Output Destination is not configured.")])
        self.assertEqual(published, [])

    def test_destination_preflight(self):
        source = self.root / "input"
        source.write_bytes(b"fixture")
        for options, expected in (({"OutputDestination":"   "}, "Output Destination is not configured."),
                                  ({"OutputDestination":str(self.root)}, False),
                                  ({"OutputDestination":str(self.root), "AlwaysMove":True}, True)):
            with self.subTest(options=options):
                published = []
                steps = graph.iterate(self.steps, lambda:"sample.mp3", lambda:source,
                                      library_context={"LibraryOutput":options},
                                      on_output=lambda:published.append(True))
                if isinstance(expected, str):
                    with self.assertRaisesRegex(ValueError, expected):
                        list(steps)
                else:
                    self.assertEqual(list(steps), [])
                    self.assertEqual(bool(published), expected)

    def test_variable_output_delivers_processed_file(self):
        import native_files
        watch = self.root / "input"
        watch.mkdir()
        target = self.root / "output"
        target.mkdir()
        source = watch / "track.mp3"
        for draftboard in (False, True):
            with self.subTest(draftboard=draftboard):
                job = self.root / str(draftboard)
                job.mkdir()
                source.write_bytes(b"track")
                (job / "input").write_bytes(source.read_bytes())
                facts = native_files.provenance(str(watch), source.name, source.stat())
                steps = {"start":"copy", "nodes":[{"id":"copy", "op":"Copy file", "next":"publish"},
                                                  {**self.steps["nodes"][1], "ports":{"1":"observe"}},
                                                  {"id":"observe","native":"log.write",
                                                   "model":{"message":"After {file.path}"}, "ports":{"1":None}}]}
                context = {"libraryFile.Name":str(source)}
                if draftboard:
                    context["DraftboardFile"] = True
                else:
                    context.update(LibraryOutputPath=str(target), RenamePattern="renamed.mp3")
                with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(self.root):str(self.root)})):
                    logs = []
                    result = runner.run_with_outcome(steps, source.name, job, str(source),
                                                     lambda *args:None, facts, library_context=context,
                                                     on_log=lambda key,line:logs.append(line))
                output = target / (source.name if draftboard else "renamed.mp3")
                self.assertTrue(any("After "+str(output) in line for line in logs), logs)
                self.assertEqual(output.read_bytes(), b"track")
                self.assertEqual(source.exists(), not draftboard)
                self.assertFalse(result.library_output)

    def test_renamed_replacement_preserves_library_relative_folder(self):
        import native_files
        watch = self.root / "library"
        album = watch / "album"
        album.mkdir(parents=True)
        source = album / "track.mp3"
        source.write_bytes(b"track")
        job = self.root / "job"
        job.mkdir()
        (job / "input").write_bytes(b"track")
        facts = native_files.provenance(str(watch), "album/track.mp3", source.stat())
        steps = {"start":"copy", "nodes":[{"id":"copy", "op":"Copy file", "next":"publish"},
                                          {**self.steps["nodes"][1], "ports":{"1":"observe"}},
                                          {"id":"observe","native":"log.write",
                                           "model":{"message":"After {file.path}"}, "ports":{"1":None}}]}
        context = {"libraryFile.Name":str(source), "LibraryOutput":{"ReplaceOriginal":True},
                   "RenamePattern":"finished/{file.stem}-final.mp3"}
        logs = []
        with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(watch):str(watch)})):
            outcome = runner.run_with_outcome(steps, source.name, job, str(source), lambda *args:None,
                                              facts, library_context=context, source_relative="album/track.mp3",
                                              on_log=lambda key,line:logs.append(line))
        delivered = album / "finished" / "track-final.mp3"
        self.assertEqual(delivered.read_bytes(), b"track")
        self.assertFalse(source.exists())
        self.assertFalse(outcome.library_output)
        self.assertTrue(any("After " + str(delivered) in line for line in logs), logs)

    def test_folder_cleanup_with_renamed_destination(self):
        import native_files
        for continues in (False, True):
            for wanted in (False, True):
                with self.subTest(continues=continues, wanted=wanted):
                    base = self.root / f"{continues}-{wanted}"
                    watch, target, job = base/"library", base/"out", base/"job"
                    folder = watch/"artist"/"album"
                    folder.mkdir(parents=True)
                    job.mkdir()
                    source = folder/"track.mp3"
                    source.write_bytes(b"track")
                    (folder/("other.mp3" if wanted else "cover.jpg")).write_bytes(b"other")
                    (job/"input").write_bytes(source.read_bytes())
                    relative = str(source.relative_to(watch))
                    facts = native_files.provenance(str(watch), relative, source.stat())
                    publish = dict(self.steps["nodes"][1])
                    nodes = [{"id":"copy","op":"Copy file","next":"publish"}, publish]
                    if continues:
                        publish["ports"] = {"1":"after"}
                        nodes.append({"id":"after","op":"Copy file","next":None})
                    context = {"libraryFile.Name":str(source), "RenamePattern":"final.mp3",
                               "LibraryOutput":{"OutputDestination":str(target), "OnCompletion":2},
                               "LibraryExtensions":{"FileTypes":2}}
                    with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(base):str(base)})):
                        runner.run_with_outcome({"start":"copy","nodes":nodes}, source.name, job, str(source),
                                                lambda *args:None, facts, library_context=context, source_relative=relative)
                    self.assertEqual((target/"artist"/"album"/"final.mp3").read_bytes(), b"track")
                    self.assertFalse(source.exists())
                    self.assertEqual((watch/"artist").exists(), wanted)
                    self.assertTrue(watch.is_dir())
                    if wanted:
                        self.assertEqual((folder/"other.mp3").read_bytes(), b"other")

    def test_remote_result_uses_frozen_flow_and_worker_visit(self):
        con=sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.executescript("CREATE TABLE jobs(id TEXT, steps TEXT, result TEXT, status TEXT, stage TEXT);"
                          "CREATE TABLE report_jobs(job TEXT, optimization TEXT);"
                          "CREATE TABLE events(job TEXT, message TEXT);")
        remote.setup(con)
        class Request:
            path="/node/result"
            def reply(self,value):
                self.answer=value
            def send_error(self,code):
                raise AssertionError(code)
        legacy = {"encoder": "libx265", "width": 160, "height": 96, "evaluations": 2, "vmaf": 91.5, "quality": 25}
        expanded = {**legacy, "elapsed_seconds": 2.5, "estimated_size_percent": 16.0, "forced": False}
        for index, (definition, header, published, metrics) in enumerate([
            (self.steps, None, False, None),
            (self.steps, "0", False, legacy),
            (self.steps, "1", True, expanded),
            (["Copy file"], None, True, None),
        ]):
            key=str(index); lease="lease"+key
            (self.root/key).mkdir()
            con.execute("INSERT INTO jobs(id,steps) VALUES(?,?)",(key,json.dumps(definition)))
            con.execute("INSERT INTO report_jobs(job) VALUES(?)", (key,))
            con.execute("INSERT INTO leases VALUES(?,?,?,?)",(key,lease,time.time()+120,"node"))
            con.commit()
            req=Request()
            req.headers={"Authorization":"Bearer secret","X-Lease":lease,"X-Filename":"file.mp3","Content-Length":"3"}
            if header is not None:
                req.headers["X-Library-Output"]=header
            if metrics is not None:
                req.headers["X-Optimization"] = json.dumps(metrics)
            req.rfile=io.BytesIO(b"out")
            with patch.dict(os.environ,NOCTIFLUX_NODE_TOKEN="secret"), patch.object(remote.libraries,"deliver",return_value=None) as deliver, \
                    patch.multiple(remote.rehearsal, waits=lambda *args: False, hold=lambda *args, **options: None), \
                    patch.object(remote.reporting,"measure_media"), patch.object(remote.reporting,"record_sizes"):
                remote.handle(req,con,self.root,"")
            self.assertEqual(deliver.called,published)
            self.assertEqual((self.root/key/"output").read_bytes(),b"out")
            self.assertEqual(con.execute("SELECT status FROM jobs WHERE id=?",(key,)).fetchone()[0],"Complete")
            stored, = con.execute("SELECT optimization FROM report_jobs WHERE job=?", (key,)).fetchone()
            self.assertEqual(json.loads(stored) if stored is not None else None, metrics)
