import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path, PurePosixPath, PureWindowsPath
from subprocess import CompletedProcess
from unittest.mock import patch

import native_files as f
import folder_input
import graph
import interchange
import native_audiobook
import native_tmdb
import runner


class FileNodes(unittest.TestCase):
    def test_drop_guid_filename_formats(self):
        uid="01234567-89ab-cdef-0123-456789abcdef"
        for stem in (uid, uid.replace("-",""), "{"+uid+"}", "("+uid+")",
                     "{0x1,0x2,0x3,{0x4,0x5,0x6,0x7,0x8,0x9,0xa,0xb}}"):
            self.assertTrue(f.is_guid_filename(stem),stem)
        for stem in ("urn:uuid:"+uid,uid.replace("-","",1),"{"+uid.replace("-","")+"}","Movie"):
            self.assertFalse(f.is_guid_filename(stem),stem)

    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        self.library=self.root/"library"
        self.folder=self.library/"Show"/"Season"
        self.folder.mkdir(parents=True)
        self.source=self.folder/"movie.mkv"
        self.source.write_bytes(b"original")
        self.sidecar=self.folder/"meta.nfo"
        self.sidecar.write_bytes(b"notes")
        self.job=self.root/"job"
        self.job.mkdir()
        self.orig=self.job/"input"
        self.orig.write_bytes(self.source.read_bytes())
        self.work=self.job/"step-0"
        self.work.write_bytes(b"converted")
        self.out=self.root/"destination"
        self.out.mkdir()
        self.mapping={str(self.library):str(self.library),"/media":str(self.out)}
        mapping=patch.dict(os.environ,NOCTIFLUX_NATIVE_PATH_MAP=json.dumps(self.mapping))
        mapping.start()
        self.addCleanup(mapping.stop)
        from library_inputs import current_file_stat, parent_directory

        with parent_directory(self.folder) as parent:
            source_info = current_file_stat(parent, self.source.name)
            self.record = f.provenance(self.library, "Show/Season/movie.mkv", source_info)
        self.variables={}
        self.move={"destination_path":"/media/converted/tv","delete_original":True,"move_folder":True}
        self.prune={"if_empty":True,"include_patterns":["*.mkv","*.mp4"]}

    def run_node(self,kind,model,src=None):
        return f.evaluate(kind,model,src or self.work,self.orig,"movie.mkv",self.variables,self.record)

    def test_original_stream_maps_a_logical_root_from_another_platform(self):
        foreign = "/server/Media" if os.name == "nt" else "C:\\server\\Media"
        record = {**self.record, "root": foreign}
        logical = f.agent_mapping_path(foreign).joinpath("Show", "Season", "movie.mkv")
        with patch.object(f, "source_folder_mapping",
                          return_value=(self.library, ("Show", "Season", "movie.mkv"))) as mapping:
            with ExitStack() as handles:
                self.assertIsNone(f.open_original_stream(handles, record, use_mapping=False))
                location, _, stream = f.open_original_stream(handles, record)
                self.assertEqual(location, self.source)
                self.assertEqual(stream.read(), b"original")
            mapping.assert_called_once_with(str(logical))

    def test_mapped_windows_selection_reports_with_the_server_path_flavor(self):
        root = PureWindowsPath("D:/worker/Media")
        working = object()
        variables = {graph._WINDOWS_SELECTION_MAPPING: (working, root, PurePosixPath("/server/Media"))}
        self.assertEqual(graph.mapped_windows_selection(variables, working, root / "Season/renamed.txt"),
                         "/server/Media/Season/renamed.txt")
        self.assertIsNone(graph.mapped_windows_selection(variables, working, root.parent / "unrelated.txt"))
        self.assertIsNone(graph.mapped_windows_selection(variables, object(), root / "previous.txt"))
        renamed = root / "Season/renamed.txt"
        self.assertIsNone(graph.mapped_windows_selection(variables, working, renamed, recorded=True))
        variables[graph._WINDOWS_RECORDED_SELECTION] = working
        self.assertEqual(graph.mapped_windows_selection(variables, working, renamed, recorded=True),
                         "/server/Media/Season/renamed.txt")
        self.assertIsNone(graph.mapped_windows_selection(variables, object(), renamed, recorded=True))

    def test_mapped_script_paths_reverse_only_the_effective_windows_mapping(self):
        rules = {"/server/media": "D:\\library", "/server/media/redirected": "E:\\elsewhere",
                 "/server/other": "D:\\library\\subfolder"}
        self.assertEqual(f.windows_mapped_server_path("d:/Library/show/episode.mkv", rules=rules),
                         "/server/media/show/episode.mkv")
        self.assertEqual(f.windows_mapped_server_path("D:/library/subfolder/episode.mkv", rules=rules),
                         "/server/other/episode.mkv")
        self.assertIsNone(f.windows_mapped_server_path("D:/library/redirected/episode.mkv", rules=rules))
        self.assertIsNone(f.windows_mapped_server_path("D:/library-backup/episode.mkv", rules=rules))
        self.assertIsNone(f.windows_mapped_server_path("D:/library/../outside.mkv", rules=rules))
        ambiguous = {**rules, "/server/other-alias": "d:\\Library\\Subfolder"}
        self.assertIsNone(f.windows_mapped_server_path("D:/library/subfolder/episode.mkv", rules=ambiguous))

    def test_predicate_links_preserve_timestamps_and_stay_within_the_mapping(self):
        import stat

        (self.out / "entry").write_bytes(b"fixture")
        (self.out / "directory").mkdir()
        (self.out / "file-link").symlink_to("entry")
        (self.out / "directory-link").symlink_to("directory", target_is_directory=True)
        (self.out / "dangling").symlink_to("absent")
        (self.out / "escape").symlink_to(self.source)
        (self.out / "loop").symlink_to("loop")
        own_stamp = 1704153600000000000
        os.utime(self.out / "file-link", ns=(own_stamp, own_stamp), follow_symlinks=False)
        with f.predicate_stat(self.out, ("file-link",)) as (info, mode, _, _):
            self.assertTrue(stat.S_ISLNK(info.st_mode))
            self.assertTrue(stat.S_ISREG(mode))
            self.assertEqual(info.st_mtime_ns, own_stamp)
        with f.predicate_stat(self.out, ("directory-link",)) as (_, mode, _, _):
            self.assertTrue(stat.S_ISDIR(mode))
        with f.predicate_stat(self.out, ("dangling",)) as (_, mode, _, _):
            self.assertIsNone(mode)
        for name in ("escape", "loop"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                with f.predicate_stat(self.out, (name,)):
                    self.fail("A predicate followed an invalid mapped link")

    def test_script_mapping_uses_ordered_prefixes_and_managed_substitutions(self):
        rules = {"/media": "/work/$$/$&/$1", "/media/other": "/unreached"}
        self.assertEqual(f.script_path_mapping("/MEDIA/other/file", rules=rules, separator="/"),
                         "/work/$//MEDIA/$1/other/file")
        with f.agent_mappings({"/media": "/server"}, script={"/media": "/worker"}):
            self.assertEqual(f.script_path_mapping("/Media/file", separator="/"), "/worker/file")
            self.assertEqual(f.script_path_mapping("/WORKER/file", reverse=True), "/media/file")
        with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP="invalid JSON"):
            self.assertEqual(f.script_path_mapping("/media/file", separator="/"), "/media/file")
        self.assertEqual(f.script_path_mapping(r"\\STORE\share\file",
                                               rules={r"\\store\share": "/work"}, separator="/"),
                         "/work/file")

    def test_script_moves_staged_working_files_without_overwriting_the_job_input(self):
        temp = self.job / "Runner-fixture"
        temp.mkdir()
        selected = temp / "selected.txt"
        selected.write_bytes(b"selected")
        target = temp / "new" / "result.txt"
        with self.assertRaisesRegex(ValueError, "must be in the runner temporary directory"):
            f.script_move_scratch_file(self.job, temp, selected, str(self.orig))
        self.assertEqual(self.orig.read_bytes(), b"original")
        self.assertEqual(selected.read_bytes(), b"selected")
        f.script_move_scratch_file(self.job, temp, selected, str(target))
        self.assertFalse(selected.exists())
        self.assertEqual(target.read_bytes(), b"selected")
        f.script_move_scratch_file(self.job, temp, target, "/media/subfolder/result.txt")
        self.assertFalse(target.exists())
        self.assertEqual((self.out / "subfolder" / "result.txt").read_bytes(), b"selected")

    def test_date_comparisons_use_a_selected_file_and_its_folder(self):
        for path in (self.sidecar, self.folder):
            os.utime(path, (1467604800,1467604800))
        date = {"date":1, "date_comparision":{"Comparison":32, "DateValue":"2019-01-01T00:00:00Z"}}
        steps = {"start":"select", "nodes":[
            {"id":"select", "native":interchange.SET_WORKING_FILE,
             "model":{"file":str(self.sidecar), "dont_delete_previous":True}, "ports":{"1":"file"}},
            {"id":"file", "native":interchange.FILE_DATE, "model":date, "ports":{"1":"folder","2":"folder"}},
            {"id":"folder", "native":interchange.FOLDER_DATE, "model":date, "ports":{"1":None,"2":None}},
        ]}
        work = self.job / "dates"
        work.mkdir()
        (work / "input").write_bytes(self.orig.read_bytes())
        got = {}
        result = runner.run_with_outcome(steps, self.source.name, work, str(self.source),
                                         lambda *_: None,
                                         on_result=lambda key, port, *_:got.__setitem__(key, port))
        self.assertEqual([got[key] for key in ("select","file","folder")], [1,2,2])
        self.assertTrue(result.has_output)
        self.assertEqual((work/"output").read_bytes(), self.sidecar.read_bytes())

    def test_complete_flow_reports_the_selected_physical_file(self):
        work = self.job / "selected"
        work.mkdir()
        before = self.source.read_bytes()
        selected = self.sidecar.read_bytes()
        (work / "input").write_bytes(before)
        steps = {"start": "select", "nodes": [
            {"id": "select", "native": interchange.SET_WORKING_FILE,
             "model": {"file": str(self.sidecar), "dont_delete_previous": True},
             "ports": {"1": "complete"}},
            {"id": "complete", "op": "Copy file", "next": None},
        ], "blueprint": {"steps": [
            {"Uid": "select", "element": interchange.SET_WORKING_FILE},
            {"Uid": "complete", "element": interchange.COMPLETE},
        ]}}
        result = runner.run_with_outcome(steps, self.source.name, work, str(self.source), lambda *_: None)
        self.assertEqual(result.published_path, str(self.sidecar))
        self.assertEqual((work / "output").read_bytes(), selected)
        self.assertEqual(self.sidecar.read_bytes(), selected)
        self.assertEqual(self.source.read_bytes(), before)

    def test_default_delete_reports_removal_only_for_the_mapped_original(self):
        steps = {"start": "delete", "nodes": [
            {"id": "delete", "native": f.DELETE_PATH, "model": {}, "ports": {"1": None}},
        ]}
        with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP="{}"):
            private = runner.run_with_outcome(steps, self.source.name, self.job, str(self.source),
                                              lambda *_: None, provenance=self.record)
        self.assertFalse(private.has_output)
        self.assertIsNone(private.missing_original)
        self.assertEqual(self.source.read_bytes(), b"original")

        mapped = runner.run_with_outcome(steps, self.source.name, self.job, str(self.source),
                                        lambda *_: None, provenance=self.record)
        self.assertFalse(mapped.has_output)
        self.assertEqual(mapped.missing_original, ("delete", 0))
        self.assertFalse(self.source.exists())
        self.assertEqual(self.orig.read_bytes(), b"original")
        self.assertEqual(self.sidecar.read_bytes(), b"notes")

    def test_failed_saved_script_reports_the_selected_physical_file(self):
        from uuid import uuid4

        key = str(uuid4())
        script = {"uid": key, "name": "Test failure", "language": 0, "parameters": [],
                  "code": "function Script() { return job.fail('Inspector failed'); }"}
        steps = {"start": "select", "nodes": [
            {"id": "select", "native": interchange.SET_WORKING_FILE,
             "model": {"file": str(self.sidecar), "dont_delete_previous": True},
             "ports": {"1": "inspect"}},
            {"id": "inspect", "native": "Script:" + key, "model": {}, "ports": {"1": None}},
        ], "scriptBundle": {"documents": {key: script}}}
        work = self.job / "script-failure"
        work.mkdir()
        (work / "input").write_bytes(self.orig.read_bytes())
        with self.assertRaises(graph.ScriptFlowFailure) as raised:
            runner.run_with_outcome(steps, self.source.name, work, str(self.source), lambda *_: None)
        failure = raised.exception
        self.assertEqual(failure.part, "inspect")
        self.assertEqual(failure.reported_reason, "Inspector failed")
        self.assertEqual(failure.selected, str(self.sidecar))
        self.assertEqual(failure.final_size, len(b"notes"))
        self.assertFalse(failure.retained_input)
        self.assertEqual(self.source.read_bytes(), b"original")
        self.assertEqual(self.sidecar.read_bytes(), b"notes")
        self.assertFalse((work / "output").exists())

    def test_csharp_deletion_preserves_logical_file_and_completes_without_output(self):
        import native_csharp
        import native_shell

        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        remove = "File.Delete(Job.WorkingFile); return 1;"
        filename = json.dumps(str(self.source))
        check = f"""
if (File.Exists(Job.WorkingFile) || Job.WorkingFile != {filename} ||
    Job.FileName != {filename} || Job.WorkingFileSize != 8 ||
    Job.LastValidWorkingFileSize != 8 || (string)Job.GetVariable("file.path") != {filename})
    return Job.Fail("Expected the removed source and its original working size");
return 1;
"""
        check_reset = check.replace("Job.WorkingFileSize != 8", "Job.WorkingFileSize != 0")
        for body in (remove, check, check_reset):
            (self.root / (native_shell.digest(body) + ".cs")).write_text(body)
        steps = {"start": "remove", "nodes": [
            {"id": "remove", "native": interchange.CSHARP, "model": {"code": remove, "outputs": 1},
             "ports": {"1": "check"}},
            {"id": "check", "native": interchange.CSHARP, "model": {"code": check, "outputs": 1},
             "ports": {"1": "restore"}},
            {"id": "restore", "native": graph.ORIGINAL_FILE, "model": {}, "ports": {"1": "check-reset"}},
            {"id": "check-reset", "native": interchange.CSHARP, "model": {"code": check_reset, "outputs": 1},
             "ports": {"1": None}},
        ]}
        work = self.job / "csharp-deletion"
        work.mkdir()
        (work / "input").write_bytes(b"original")
        with patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=str(self.root)):
            outcome = runner.run_with_outcome(steps, self.source.name, work, str(self.source), lambda *_: None,
                                              provenance=self.record)
        self.assertFalse(outcome.has_output)
        self.assertEqual(outcome.logical_result, (str(self.source), 8))
        self.assertFalse(self.source.exists())
        self.assertEqual((work / "input").read_bytes(), b"original")
        self.assertFalse((work / "output").exists())

    def test_javascript_working_file_changes_update_folder_variables_in_the_script(self):
        import native_javascript

        selected = self.root / "selected"
        (selected / "nested").mkdir(parents=True)
        (selected / "nested" / "sidecar.bin").write_bytes(b"notes")
        target = selected / "working.bin"
        target.write_bytes(b"replacement")
        original_size = self.source.stat().st_size + self.sidecar.stat().st_size
        code = f"""
const originalSize = {original_size};
function checkFolder(name, size) {{
    if (job.get_variable("folder.name") !== name ||
        job.replace_variables("{{folder.name}}") !== name ||
        Number(job.get_variable("folder.size")) !== size ||
        Number(job.get_variable("folder.original.size")) !== originalSize)
        throw new Error("Unexpected folder variables for " + name);
}}
checkFolder("Season", originalSize);
job.set_working_file({json.dumps(str(target))}, true);
checkFolder("selected", 16);
job.reset_working_file();
checkFolder("Season", originalSize);
return 1;
"""
        steps = {"start": "script", "nodes": [
            {"id": "script", "native": native_javascript.INLINE,
             "model": {"code": code, "outputs": 1}, "ports": {"1": None}},
        ]}
        work = self.job / "javascript-folder-variables"
        work.mkdir()
        (work / "input").write_bytes(b"original")
        with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(self.root): str(self.root)})):
            outcome = runner.run_with_outcome(steps, self.source.name, work, str(self.source), lambda *_: None,
                                              provenance=self.record)
        self.assertTrue(outcome.has_output)
        self.assertEqual((work / "output").read_bytes(), b"original")

    def test_csharp_working_file_changes_update_folder_variables_in_the_script(self):
        import native_csharp
        import native_shell

        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        selected = self.root / "selected"
        (selected / "nested").mkdir(parents=True)
        (selected / "nested" / "sidecar.bin").write_bytes(b"notes")
        target = selected / "working.bin"
        target.write_bytes(b"replacement")
        original_size = self.source.stat().st_size + self.sidecar.stat().st_size
        code = f"""
if (Job.GetVariable<long>("folder.size") != {original_size} ||
    Job.GetVariable<long>("folder.original.size") != {original_size})
    return Job.Fail("Expected the initial watched folder sizes");
Job.SetWorkingFile({json.dumps(str(target))}, true);
if (Job.GetVariable<string>("folder.path") != {json.dumps(str(selected))} ||
    Job.ReplaceVariables("{{folder.name}}") != "selected" ||
    Job.GetVariable<long>("folder.size") != 16 ||
    Job.GetVariable<long>("folder.original.size") != {original_size})
    return Job.Fail("Expected selected folder variables in this script");
Job.ResetWorkingFile();
if (Job.GetVariable<string>("folder.path") != {json.dumps(str(self.folder))} ||
    Job.ReplaceVariables("{{folder.name}}") != "Season" ||
    Job.GetVariable<long>("folder.size") != {original_size})
    return Job.Fail("Expected original folder variables in this script");
return 1;
"""
        selected_check = """
if (Job.GetVariable<long>("folder.size") != 16)
    return Job.Fail("Expected updated folder size after the native selection");
return 1;
"""
        restored_check = f"""
if (Job.GetVariable<long>("folder.size") != {original_size})
    return Job.Fail("Expected updated folder size after the native restore");
return 1;
"""
        for body in (code, selected_check, restored_check):
            (self.root / (native_shell.digest(body) + ".cs")).write_text(body)
        steps = {"start": "script", "nodes": [
            {"id": "script", "native": interchange.CSHARP, "model": {"code": code, "outputs": 1},
             "ports": {"1": "select"}},
            {"id": "select", "native": interchange.SET_WORKING_FILE,
             "model": {"file": str(target), "dont_delete_previous": True}, "ports": {"1": "check-selected"}},
            {"id": "check-selected", "native": interchange.CSHARP, "model": {"code": selected_check, "outputs": 1},
             "ports": {"1": "restore"}},
            {"id": "restore", "native": graph.ORIGINAL_FILE, "model": {}, "ports": {"1": "check-restored"}},
            {"id": "check-restored", "native": interchange.CSHARP, "model": {"code": restored_check, "outputs": 1},
             "ports": {"1": None}},
        ]}
        work = self.job / "csharp-folder-variables"
        work.mkdir()
        (work / "input").write_bytes(b"original")
        with patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=str(self.root),
                        NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(self.root): str(self.root)})):
            outcome = runner.run_with_outcome(steps, self.source.name, work, str(self.source), lambda *_: None,
                                              provenance=self.record)
        self.assertTrue(outcome.has_output)
        self.assertEqual((work / "output").read_bytes(), b"original")

    def test_watched_csharp_captures_edits_for_the_output(self):
        import native_csharp
        import native_shell

        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        check = """
if (Job.WorkingFileSize != 8 || new FileInfo(Job.WorkingFile).Length != 15)
    return Job.Fail("Expected the edited bytes and the original working-size value");
return 1;
"""
        (self.root / (native_shell.digest(check) + ".cs")).write_text(check)
        bodies = {
            "append": 'File.AppendAllText(Job.WorkingFile, " edited"); return 1;',
            "replace": ('var next = Job.WorkingFile + ".pending"; '
                        'File.WriteAllText(next, "original edited"); '
                        'File.Move(next, Job.WorkingFile, true); return 1;'),
        }
        for method, code in bodies.items():
            with self.subTest(method=method):
                self.source.write_bytes(b"original")
                facts = f.provenance(self.library, self.record["relative"], self.source.stat())
                work = self.job / method
                work.mkdir()
                (work / "input").write_bytes(b"original")
                (self.root / (native_shell.digest(code) + ".cs")).write_text(code)
                steps = {"start": "edit", "nodes": [
                    {"id": "edit", "native": interchange.CSHARP, "model": {"code": code, "outputs": 1},
                     "ports": {"1": "check"}},
                    {"id": "check", "native": interchange.CSHARP, "model": {"code": check, "outputs": 1},
                     "ports": {"1": None}},
                ]}
                with patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=str(self.root)):
                    outcome = runner.run_with_outcome(steps, self.source.name, work, str(self.source), lambda *_: None,
                                                      provenance=facts)
                self.assertEqual(outcome.csharp_edited_size, 8)
                self.assertEqual(self.source.read_bytes(), b"original edited")
                self.assertEqual((work / "input").read_bytes(), b"original")
                self.assertEqual((work / "output").read_bytes(), b"original edited")

    def test_folder_csharp_can_read_a_folder_and_reset_after_selection(self):
        from zipfile import ZipFile
        import native_csharp
        import native_shell

        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        album = self.library / "Album"
        album.mkdir()
        chapter = album / "chapter.txt"
        chapter.write_bytes(b"chapter text")
        with ZipFile(self.orig, "w") as archive:
            archive.write(chapter, chapter.name)
        snapshot = self.orig.read_bytes()
        selected = json.dumps(str(self.sidecar))
        code = f"""
if (!Job.IsDirectory || !Job.OriginalIsDirectory || Job.FileName != Job.WorkingFile ||
    !Directory.Exists(Job.WorkingFile) || Job.WorkingFileName != "Album" ||
    File.ReadAllText(Path.Combine(Job.WorkingFile, "chapter.txt")) != "chapter text")
    return Job.Fail("Expected a readable album directory");
Job.SetWorkingFile({selected}, true);
if (!Job.IsDirectory || Job.WorkingFileSize != 5 || !File.Exists(Job.WorkingFile) ||
    Job.GetVariable("file.path") != null || (string)Job.GetVariable("folder.path") != {selected})
    return Job.Fail("Expected the selected regular file in folder scope");
Job.ResetWorkingFile();
if (!Directory.Exists(Job.WorkingFile) || Job.WorkingFile != Job.FileName ||
    Job.WorkingFileSize != 5 || Job.LastValidWorkingFileSize != 5)
    return Job.Fail("Expected the album directory with the most recent working size");
return 1;
"""
        confirm = ("if (!Directory.Exists(Job.WorkingFile) || Job.WorkingFileSize != 5) "
                   "return Job.Fail(\"Folder restore state was lost\"); return 1;")
        for body in (code, confirm):
            (self.root / (native_shell.digest(body) + ".cs")).write_text(body)
        steps = {"start": "script", "nodes": [
            {"id": "script", "native": interchange.CSHARP, "model": {"code": code, "outputs": 1},
             "ports": {"1": "confirm"}},
            {"id": "confirm", "native": interchange.CSHARP, "model": {"code": confirm, "outputs": 1},
             "ports": {"1": None}},
        ]}
        facts = {"input_type": "folder", "root": str(self.library), "relative": album.name,
                 "signature": f.signature(album.stat())}
        with patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=str(self.root)):
            for path_available in (True, False):
                with self.subTest(path_available=path_available):
                    if not path_available:
                        album.rename(self.library / "Moved")
                    runner.run_with_outcome(steps, album.name, self.job, str(album), lambda *_: None, provenance=facts)
                    self.assertEqual((self.job / "output").read_bytes(), snapshot)

    def test_folder_javascript_keeps_directory_scope_through_selection_and_reset(self):
        from zipfile import ZipFile

        album = self.library / "Album"
        album.mkdir()
        (album / "title.txt").write_bytes(b"chapter text")
        with ZipFile(self.orig, "w") as archive:
            archive.write(album / "title.txt", "title.txt")
        snapshot = self.orig.read_bytes()
        original = json.dumps(str(album))
        selected = json.dumps(str(self.sidecar))
        code = f"""
function check(expected, size) {{
    if (!job.is_directory || !job.original_is_directory || job.working_file !== expected ||
        job.working_file_size !== size || job.last_valid_working_file_size !== size ||
        vars.get("folder") !== undefined ||
        vars.get('folder.path') !== expected || vars.has("file.path") ||
        typeof vars.get("folder.size") !== "number")
        throw Error("Unexpected folder working state");
}}
check({original}, 12);
job.set_working_file({selected}, true);
check({selected}, 5);
job.reset_working_file();
check({original}, 5);
return 1;
"""
        steps = {"start": "script", "nodes": [
            {"id": "script", "native": "function.javascript",
             "model": {"code": code, "outputs": 1}, "ports": {"1": "confirm"}},
            {"id": "confirm", "native": "function.javascript",
             "model": {"code": "if (job.working_file_size !== 5) throw Error('Restore lost size'); return 1;",
                       "outputs": 1}, "ports": {"1": None}},
        ]}
        runner.run_with_outcome(steps, album.name, self.job, str(album), lambda *_: None,
                                provenance={"input_type": "folder", "root": str(self.library),
                                            "relative": album.name})
        self.assertEqual((self.job / "output").read_bytes(), snapshot)

    def test_saved_javascript_keeps_working_file_state_and_reports_the_last_valid_size(self):
        from uuid import uuid4

        self.sidecar.write_bytes(b"x")
        quoted_path = json.dumps(str(self.sidecar))
        key = str(uuid4())
        script = {"uid": key, "name": "Switch working file", "language": 0, "parameters": [],
                  "code": ("function Script() { job.set_working_file(" + quoted_path + ", true); "
                           "if (job.working_file_size !== 1 || vars.get('file.size') !== 1) "
                           "  throw Error('Expected the updated working size'); return 1; }")}
        steps = {"start": "script", "nodes": [
            {"id": "script", "native": "Script:" + key, "model": {}, "ports": {"1": "complete"}},
            {"id": "complete", "op": "Copy file", "next": None},
        ], "blueprint": {"steps": [
            {"Uid": "script", "Name": "Switch working file", "element": "Script:" + key},
            {"Uid": "complete", "element": interchange.COMPLETE},
        ]}, "scriptBundle": {"documents": {key: script}}}
        work = self.job / "script-selected"
        work.mkdir()
        (work / "input").write_bytes(self.orig.read_bytes())
        result = runner.run_with_outcome(steps, self.source.name, work, str(self.source), lambda *_: None)
        self.assertEqual(result.published_path, str(self.sidecar))
        self.assertEqual(result.reported_working_size, len(b"original"))
        self.assertEqual((work / "output").read_bytes(), b"x")
        self.assertEqual(self.sidecar.read_bytes(), b"x")
        self.assertEqual(self.source.read_bytes(), b"original")

    def test_default_delete_reports_success_without_output(self):
        for model in ({}, {"file_name": None}, {"file_name": ""}):
            with self.subTest(model=model), patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP="{}"):
                steps = {"start": "delete", "nodes": [
                    {"id": "delete", "native": f.DELETE_PATH, "model": model, "ports": {"1": "exists"}},
                    {"id": "exists", "native": native_tmdb.EXISTS, "model": {}, "ports": {"1": "fail", "2": None}},
                    {"id": "fail", "fail": "The working file still exists"},
                ]}
                steps = interchange.from_native(interchange.to_native("Delete working file", steps))["steps"]
                self.assertFalse(graph.is_native_draft(steps), steps.get("diagnostics"))
                outcome = runner.run_with_outcome(steps, "movie.mkv", self.job, "movie.mkv", lambda *_: None)
                self.assertFalse(outcome.has_output)
                self.assertFalse((self.job/"output").exists())
                self.assertEqual(self.orig.read_bytes(), b"original")

    def test_original_file_restores_input_after_deleting_a_converted_copy(self):
        steps = {"start": "gzip", "nodes": [
            {"id": "gzip", "op": "Gzip compress", "next": "delete"},
            {"id": "delete", "native": f.DELETE_PATH, "model": {}, "ports": {"1": "restore"}},
            {"id": "restore", "native": graph.ORIGINAL_FILE, "model": {}, "ports": {"1": None}},
        ]}
        outcome = runner.run_with_outcome(steps, "movie.mkv", self.job, "movie.mkv", lambda *_: None)
        self.assertTrue(outcome.has_output)
        self.assertEqual(outcome.name, "movie.mkv")
        self.assertEqual((self.job/"output").read_bytes(), b"original")
        self.assertEqual(list(self.job.glob("step-*")), [self.work])
        self.assertEqual(self.work.read_bytes(), b"converted")

    def test_blank_delete_removes_shared_source_and_preserves_queued_snapshot(self):
        steps = {"start": "delete", "nodes": [
            {"id": "delete", "native": f.DELETE_PATH, "model": {}, "ports": {"1": "restore"}},
            {"id": "restore", "native": graph.ORIGINAL_FILE, "model": {}, "ports": {"1": None}},
        ]}
        steps = interchange.from_native(interchange.to_native("Shared working file", steps))["steps"]
        changed = self.source.with_name("replacement.mkv")
        changed.write_bytes(b"new file occupying the same name")
        changed.replace(self.source)
        with self.assertRaisesRegex(ValueError, "Source identity changed"):
            runner.run_with_outcome(steps, "movie.mkv", self.job, str(self.source), lambda *_: None, self.record)
        self.assertEqual(self.source.read_bytes(), b"new file occupying the same name")
        self.source.write_bytes(b"original")
        facts = f.provenance(self.library, "Show/Season/movie.mkv", self.source.stat())
        for _ in range(2):
            outcome = runner.run_with_outcome(steps, "movie.mkv", self.job, str(self.source), lambda *_: None, facts)
            self.assertFalse(outcome.has_output)
            self.assertFalse(self.source.exists())
            self.assertEqual(self.orig.read_bytes(), b"original")
            self.assertEqual(self.sidecar.read_bytes(), b"notes")

    def test_blank_delete_recursively_removes_the_verified_shared_folder(self):
        steps = {"start": "folder", "nodes": [
            {"id": "folder", "native": native_audiobook.FOLDER, "model": {}, "ports": {"1": "delete"}},
            {"id": "delete", "native": f.DELETE_PATH, "model": {}, "ports": {"1": None}},
        ]}
        steps = interchange.from_native(interchange.to_native("Shared working folder", steps))["steps"]
        self.assertFalse(graph.is_native_draft(steps), steps.get("diagnostics"))
        nested = self.folder/"nested"
        nested.mkdir()
        member = nested/"data.txt"
        member.write_bytes(b"nested source")
        outside = self.root/"outside.txt"
        outside.write_bytes(b"outside the working folder")
        (nested/"reference").symlink_to(outside)

        def snapshot():
            with f.directory_fd(self.folder) as folder, self.orig.open("wb") as output:
                entries = folder_input.inventory(folder)
                record = {"root": str(self.library), "relative": "Show/Season", "input_type": "folder",
                          "signature": f.signature(os.fstat(folder)), "entries": entries}
                folder_input.write_snapshot(folder, entries, output)
            return record

        facts = snapshot()
        member.write_bytes(b"updated nested source")
        with self.assertRaisesRegex(ValueError, "Source folder contents changed"):
            runner.run_with_outcome(steps, "Season", self.job, str(self.folder), lambda *_: None, facts)
        self.assertEqual(member.read_bytes(), b"updated nested source")
        facts = snapshot()
        queued = self.orig.read_bytes()
        for _ in range(2):
            outcome = runner.run_with_outcome(steps, "Season", self.job, str(self.folder), lambda *_: None, facts)
            self.assertFalse(outcome.has_output)
            self.assertFalse(self.folder.exists())
            self.assertEqual(self.orig.read_bytes(), queued)
            self.assertEqual(outside.read_bytes(), b"outside the working folder")

    def test_native_shapes_move_then_prune_unmodified_sidecar(self):
        self.assertEqual(self.run_node(f.MOVE,self.move),1)
        self.assertEqual((self.out/"converted/tv/Show/Season/movie.mkv").read_bytes(),b"converted")
        self.assertFalse(self.source.exists())
        self.assertEqual(self.run_node(f.DELETE,self.prune),1)
        self.assertFalse((self.library/"Show").exists())
        self.assertEqual(list(self.library.iterdir()),[])
        self.assertEqual(self.orig.read_bytes(),b"original")

    def test_replacement_collision_leaves_original_retryable(self):
        target=self.source.with_suffix(".mp4")
        target.write_bytes(b"existing")
        before=f.signature(self.source.stat())
        def replace():
            return f.evaluate(f.REPLACE_ORIGINAL,{},self.work,self.orig,"converted.mp4",self.variables,self.record)
        with self.assertRaises(FileExistsError):
            replace()
        self.assertEqual(f.signature(self.source.stat()),before)
        self.assertEqual(target.read_bytes(),b"existing")
        target.unlink()
        self.assertEqual(replace(),1)
        self.assertEqual(target.read_bytes(),b"converted")
        self.assertFalse(self.source.exists())

    def test_replace_with_older_provenance_preserves_dates_and_next_operation(self):
        import sys
        before=self.source.stat()
        self.record.pop("modified_ns",None)
        self.record.pop("created_ns",None)
        self.assertEqual(self.run_node(f.REPLACE_ORIGINAL,{"preserve_original_dates":True}),1)
        self.assertEqual(self.source.stat().st_mtime_ns,before.st_mtime_ns)
        if sys.platform=="darwin":
            self.assertEqual(self.source.stat().st_birthtime,before.st_birthtime)
        self.assertEqual(self.run_node(f.DELETE_ORIGINAL,{}),1)

    def test_extension_replacement_reports_and_replaces_only_the_pinned_destination(self):
        target = self.source.with_suffix(".mp4")
        target.write_bytes(b"existing")
        self.record = f.provenance(self.library, "Show/Season/movie.mkv", self.source.stat())
        target.write_bytes(b"changed after enqueue")
        with self.assertRaises(FileExistsError):
            f.evaluate(f.REPLACE_ORIGINAL, {}, self.work, self.orig, "converted.mp4", self.variables, self.record)
        self.assertEqual(self.source.read_bytes(), b"original")
        self.assertEqual(target.read_bytes(), b"changed after enqueue")

        self.record = f.provenance(self.library, "Show/Season/movie.mkv", self.source.stat())
        self.assertEqual(f.evaluate(f.REPLACE_ORIGINAL, {}, self.work, self.orig, "converted.mp4",
                                    self.variables, self.record), 1)
        self.assertEqual(target.read_bytes(), b"converted")
        self.assertFalse(self.source.exists())
        self.assertEqual(self.variables[f.PUBLISHED_WORKING], (self.work, target, f.signature(target.stat())))

    def test_failed_replacement_refreshes_restored_entries_before_retry(self):
        target = self.source.with_suffix(".mp4")
        target.write_bytes(b"existing")
        self.record = f.provenance(self.library, "Show/Season/movie.mkv", self.source.stat())
        alternate = self.out / "chosen.mp4"
        alternate.write_bytes(self.work.read_bytes())
        selected = f.provenance(self.out, alternate.name, alternate.stat(), with_siblings=False)
        original_before = self.record["signature"]
        target_before = self.record["siblings"][target.name]
        receipts = []

        def replace():
            return f.evaluate(f.REPLACE_ORIGINAL, {}, self.work, self.orig, target.name,
                              self.variables, self.record, selected_source=selected, replacement_rollback=receipts.append)

        with patch.object(f, "rename_exclusive", side_effect=PermissionError("fixture denied publication")):
            with self.assertRaisesRegex(PermissionError, "fixture denied publication"):
                replace()
        self.assertEqual([path.read_bytes() for path in (self.source, target, alternate)],
                         [b"original", b"existing", b"converted"])
        self.assertEqual(self.record["signature"], f.signature(self.source.stat()))
        self.assertEqual(self.record["siblings"][target.name], f.signature(target.stat()))
        self.assertEqual(selected["signature"], f.signature(alternate.stat()))
        self.assertNotIn(f.PUBLISHED_WORKING, self.variables)
        for filename, old in ((self.source.name, original_before), (target.name, target_before)):
            received = [change[filename] for change in receipts if filename in change]
            current = self.record["signature"] if filename == self.source.name else self.record["siblings"][filename]
            self.assertEqual(received, [[old, current]] if old != current else [])
        self.assertEqual(replace(), 1)
        self.assertEqual(target.read_bytes(), b"converted")
        self.assertFalse(self.source.exists())
        self.assertFalse(alternate.exists())

    def test_replace_consumes_only_the_verified_selected_file(self):
        alternate = self.out / "chosen.mkv"
        alternate.write_bytes(b"converted")
        selected = f.provenance(self.out, alternate.name, alternate.stat(), with_siblings=False)
        alternate.write_bytes(b"new content")
        with self.assertRaisesRegex(ValueError, "identity"):
            f.evaluate(f.REPLACE_ORIGINAL, {}, self.work, self.orig, self.source.name,
                       self.variables, self.record, selected_source=selected)
        self.assertEqual(self.source.read_bytes(), b"original")
        self.assertEqual(alternate.read_bytes(), b"new content")

        self.work.write_bytes(alternate.read_bytes())
        selected = f.provenance(self.out, alternate.name, alternate.stat(), with_siblings=False)
        self.assertEqual(f.evaluate(f.REPLACE_ORIGINAL, {}, self.work, self.orig, self.source.name,
                                   self.variables, self.record, selected_source=selected), 1)
        self.assertFalse(alternate.exists())
        self.assertEqual(self.source.read_bytes(), b"new content")
        self.assertEqual(self.variables[f.PUBLISHED_WORKING],
                         (self.work, self.source, f.signature(self.source.stat())))
        self.assertEqual(self.sidecar.read_bytes(), b"notes")

    def test_preserve_library_dates_on_converted_output(self):
        import sys
        os.utime(self.source,ns=(1600000000000000000,1660000000123456000))
        before=self.source.stat()
        self.record=f.provenance(self.library,"Show/Season/movie.mkv",before)
        self.assertEqual(self.run_node(f.MOVE,{**self.move,"preserve_original_dates":True}),1)
        result=(self.out/"converted/tv/Show/Season/movie.mkv").stat()
        self.assertEqual(result.st_mtime_ns,before.st_mtime_ns)
        if sys.platform=="darwin":
            self.assertEqual(result.st_birthtime,before.st_birthtime)

    def test_filedrop_move_preserves_the_selected_working_file_dates(self):
        import sys

        # A converted working file can have a different date from the uploaded input.
        dates = {"created_ns": 1_535_000_000_020_000_000,
                 "modified_ns": 1_533_000_000_040_000_000}
        f.set_filedrop_dates(self.work, dates)
        selected = self.work.stat()
        location = str(self.out/"processed")
        result = f.move_to_user_folder(location, self.work, "movie.jpg", "movie.png", None,
                                        bound=(location, self.out))
        self.assertEqual(result.read_bytes(), b"converted")
        self.assertEqual(result.stat().st_mtime_ns, selected.st_mtime_ns)
        if sys.platform == "darwin" or os.name == "nt":
            self.assertEqual(f.creation_ns(result.stat(), result),
                             f.creation_ns(selected, self.work))
        self.assertEqual(self.orig.read_bytes(), b"original")

    def test_insufficient_stale_or_swapped_source_prevents_output(self):
        with self.assertRaisesRegex(ValueError,"provenance"):
            f.evaluate(f.MOVE,self.move,self.work,self.orig,"movie",{},None)
        self.source.write_bytes(b"later replacement")
        with self.assertRaisesRegex(ValueError,"changed"):
            self.run_node(f.MOVE,self.move)
        self.assertEqual(list(self.out.iterdir()),[])
        self.folder.rename(self.folder.with_name("real"))
        self.folder.symlink_to(self.folder.with_name("real"),target_is_directory=True)
        with self.assertRaises(OSError):
            self.run_node(f.MOVE,self.move)
        self.assertEqual(list(self.out.iterdir()),[])

    def test_unsafe_directory_rejected_and_regular_destination_replaced(self):
        self.assertFalse(f.supports(f.MOVE,{"destination_path":"/media/../outside"}))
        self.assertFalse(f.supports(f.MOVE,{"destination_path":"/unmapped/media"}))
        victim=self.root/"victim"
        victim.mkdir()
        (self.out/"converted").symlink_to(victim,target_is_directory=True)
        with self.assertRaises(OSError):
            self.run_node(f.MOVE,self.move)
        self.assertEqual(list(victim.iterdir()),[])
        (self.out/"converted").unlink()
        dest=self.out/"converted/tv/Show/Season/movie.mkv"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"already there")
        self.assertEqual(self.run_node(f.MOVE,self.move),1)
        self.assertFalse(self.source.exists())
        self.assertEqual(dest.read_bytes(),b"converted")

    def test_thumbnail_variables_confined_and_movefolder_false(self):
        thumbnail=self.job/"poster.tmp"
        thumbnail.write_bytes(b"fake picture")
        self.variables.update(ThumbOutput=str(thumbnail),ThumbFile="poster.jpg")
        model={"input_file":"{ThumbOutput}","destination_path":"/media","destination_file":"{ThumbFile}",
               "move_folder":False,"delete_original":False,"additional_files":None,"additional_files_from_original":False,
               "preserve_original_dates":False}
        self.variables["ThumbFile"]="../escape.jpg"
        with self.assertRaisesRegex(ValueError,"outside"):
            self.run_node(f.MOVE,model)
        self.variables["ThumbFile"]="poster.jpg"
        self.variables["ThumbOutput"]=str(self.source)
        with self.assertRaisesRegex(ValueError,"job"):
            self.run_node(f.MOVE,model)
        self.variables["ThumbOutput"]=str(thumbnail)
        (self.out/"poster.jpg").write_bytes(b"old poster")
        self.assertEqual(self.run_node(f.MOVE,model),1)
        self.assertEqual((self.out/"poster.jpg").read_bytes(),b"fake picture")
        self.assertFalse(thumbnail.exists())
        self.assertTrue(self.source.exists())

    def test_changed_and_new_sidecars_preserve_folder_and_skip(self):
        self.run_node(f.MOVE,self.move)
        extra=self.folder/"new.txt"
        extra.write_text("new")
        self.assertEqual(self.run_node(f.DELETE,self.prune),2)
        self.assertTrue(self.sidecar.exists())
        extra.unlink()
        self.sidecar.write_text("changed after enqueue")
        self.assertEqual(self.run_node(f.DELETE,self.prune),2)
        self.assertTrue(self.sidecar.exists())

    def test_new_symlink_or_subdirectory_cannot_trigger_recursive_deletion(self):
        self.run_node(f.MOVE,self.move)
        link=self.folder/"shortcut"
        link.symlink_to(self.job,target_is_directory=True)
        self.assertEqual(self.run_node(f.DELETE,self.prune),2)
        self.assertTrue(self.work.exists())
        link.unlink()
        link.mkdir()
        self.assertEqual(self.run_node(f.DELETE,self.prune),2)
        self.assertTrue(self.sidecar.exists())

    def test_topmost_only_and_root_guard(self):
        self.run_node(f.MOVE,self.move)
        self.assertEqual(self.run_node(f.DELETE,{**self.prune,"top_most_only":True}),1)
        self.assertTrue((self.library/"Show").exists())
        root_file=self.library/"root.mkv"
        root_file.write_text("root")
        record=f.provenance(self.library,"root.mkv",root_file.stat())
        self.assertEqual(f.evaluate(f.DELETE,self.prune,self.work,self.orig,"root",{},record),2)

    def test_source_folder_pattern_checks_the_full_path_in_each_ancestor(self):
        note = self.folder.parent / "parent.txt"
        note.write_bytes(b"parent annotation")
        self.record = f.provenance(self.library, "Show/Season/movie.mkv", self.source.stat(),
                                   with_ancestors=True)
        model = {"if_empty": True, "include_patterns": [r" /SHOW/PARENT[.]txt$ "]}
        self.assertEqual(self.run_node(f.DELETE, model), 2)
        self.assertFalse(self.folder.exists())
        self.assertEqual(note.read_bytes(), b"parent annotation")
        self.assertTrue(self.library.exists())

    def test_source_folder_protects_replaced_nonmatching_ancestor_file(self):
        note = self.folder.parent / "parent.txt"
        note.write_bytes(b"parent annotation")
        self.record = f.provenance(self.library, "Show/Season/movie.mkv", self.source.stat(),
                                   with_ancestors=True)
        replacement = self.folder.parent / "replacement.tmp"
        replacement.write_bytes(b"replacement annotation")
        replacement.replace(note)
        model = {"if_empty": True, "include_patterns": [r"[.]mp4$"]}
        self.assertEqual(self.run_node(f.DELETE, model), 2)
        self.assertFalse(self.folder.exists())
        self.assertEqual(note.read_bytes(), b"replacement annotation")

    def test_original_deletion_failed_uses_second_port(self):
        with patch.object(f,"remove_verified",side_effect=PermissionError("denied")):
            self.assertEqual(self.run_node(f.MOVE,self.move),2)
        self.assertTrue(self.source.exists())
        self.assertTrue((self.out/"converted/tv/Show/Season/movie.mkv").exists())

    def test_renamer_overwrites_existing_destination_and_skips_same_path(self):
        output = self.out/"movie.mkv"
        output.write_bytes(b"old")
        def rename(directory):
            steps = {"start":"r","nodes":[{"id":"r","native":interchange.RENAMER,
                     "model":{"pattern":"movie.mkv","destination_path":directory},"ports":{"1":None}}]}
            list(graph.iterate(steps,lambda:"movie.mkv",lambda:self.work,
                               source_name=str(self.source),provenance=self.record))
        rename("/media")
        self.assertEqual(output.read_bytes(), b"converted")
        with patch.object(f,"publish",side_effect=AssertionError("unexpected publication")):
            rename(str(self.folder))

    def test_library_rename_replaces_destination_and_recognizes_retry(self):
        renamed = self.source.with_name("renamed.mkv")
        renamed.write_bytes(b"previous destination")
        original_id = self.source.stat().st_ino
        f.rename_library_file(self.record, renamed.name)
        self.assertFalse(self.source.exists())
        self.assertEqual(renamed.read_bytes(), b"original")
        self.assertEqual(renamed.stat().st_ino, original_id)
        f.rename_library_file(self.record, renamed.name)
        replacement = self.folder / "replacement.tmp"
        replacement.write_bytes(b"replacement")
        replacement.replace(renamed)
        with self.assertRaisesRegex(ValueError, "identity changed"):
            f.rename_library_file(self.record, renamed.name)
        self.assertEqual(renamed.read_bytes(), b"replacement")

    def test_pattern_replacer_routes_a_null_or_missing_key_to_the_error_branch(self):
        model = {"replacements": [{"Key": None, "Value": "take"}, {"Key": "movie", "Value": "final"}]}
        self.assertEqual(interchange.native_outputs(interchange.PATTERN_REPLACE, model), 2)
        steps = {"start": "replace", "nodes": [
            {"id": "replace", "native": interchange.PATTERN_REPLACE, "model": model,
             "ports": {"1": None, "2": None}, "error": "recover"},
            {"id": "recover", "op": "Copy file", "next": None},
        ]}
        traced = []
        rejected = CompletedProcess([], 1, "", "Value cannot be null. (Parameter 'oldValue')")
        with patch.object(graph.subprocess, "run", return_value=rejected) as helper:
            runner.run(steps, self.source.name, self.job, str(self.source), lambda key, _: traced.append(key))
        self.assertEqual(json.loads(helper.call_args.kwargs["input"]), ["movie.mkv", None, "take", "movie", "final"])
        self.assertIn("recover", traced)
        self.assertEqual(self.source.read_bytes(), b"original")
        self.assertFalse(self.source.with_name("final.mkv").exists())

        del model["replacements"][0]["Key"]
        self.assertEqual(interchange.native_outputs(interchange.PATTERN_REPLACE, model), 2)
        traced.clear()
        with patch.object(graph.subprocess, "run", return_value=rejected) as helper:
            runner.run(steps, self.source.name, self.job, str(self.source), lambda key, _: traced.append(key))
        self.assertEqual(json.loads(helper.call_args.kwargs["input"]), ["movie.mkv", None, "take", "movie", "final"])
        self.assertIn("recover", traced)

    def test_pattern_replacer_uses_the_no_match_branch_when_a_rule_cannot_bind(self):
        model = {}
        steps = {"start": "replace", "nodes": [
            {"id": "replace", "native": interchange.PATTERN_REPLACE, "model": model,
             "ports": {"1": None, "2": "copy"}},
            {"id": "copy", "op": "Copy file", "next": None},
        ]}
        rule = {"Key": "movie", "Value": "final"}
        shapes = ([rule, None], [rule, "movie"], [rule, {"key": 42}], [rule, {"value": 42}],
                  [{"Key": 42, "kEy": "movie"}], rule, json.dumps([rule]))
        for configured in shapes:
            with self.subTest(configured=configured), patch.object(graph.subprocess, "run") as helper:
                model["replacements"] = configured
                self.assertEqual(interchange.native_outputs(interchange.PATTERN_REPLACE, model), 2)
                traced = []
                runner.run(steps, self.source.name, self.job, str(self.source), lambda key, _: traced.append(key))
                helper.assert_not_called()
                self.assertIn("copy", traced)
                self.assertEqual(self.source.read_bytes(), b"original")
                self.assertFalse(self.source.with_name("final.mkv").exists())

    def test_pattern_replacer_binds_case_variant_properties_in_authored_order(self):
        rules = [{"key": "movie", "value": "final"},
                 {"Key": "other", "kEy": "final", "vAlUe": "settled", "ignored": True}]
        self.assertEqual(f.pattern_replacement_pairs(rules), [("movie", "final"), ("final", "settled")])
        self.assertEqual(list(rules[1]), ["Key", "kEy", "vAlUe", "ignored"])

    def test_pattern_replacer_keeps_a_relative_working_subfolder_for_a_staged_input(self):
        steps = {"start": "move", "nodes": [
            {"id": "move", "native": interchange.PATTERN_REPLACE,
             "model": {"replacements": [{"Key": "^movie[.]mkv$", "Value": "archive/movie.mkv"}]},
             "ports": {"1": "check", "2": None}},
            {"id": "check", "condition": "Variable equals", "variable": "folder.name", "value": "archive",
             "yes": "copy", "no": None},
            {"id": "copy", "op": "Copy file", "next": None},
        ]}
        traced = []
        replacement = CompletedProcess([], 0, json.dumps("./archive//./movie.mkv"), "")
        with patch.object(graph.subprocess, "run", return_value=replacement):
            final = runner.run(steps, "movie.mkv", self.job, str(self.source),
                               lambda key, _: traced.append(key))
        self.assertEqual(final, "movie.mkv")
        self.assertIn("copy", traced)
        self.assertEqual((self.job / "output").read_bytes(), b"original")
        self.assertEqual(self.orig.read_bytes(), b"original")
        self.assertFalse((self.folder / "archive").exists())

        for target in ("../movie.mkv", "archive/../movie.mkv", "archive/movie.mkv/",
                       "/archive/movie.mkv", "C:/movie.mkv", r"archive\..\movie.mkv"):
            with self.subTest(target=target), patch.object(
                graph.subprocess, "run", return_value=CompletedProcess([], 0, json.dumps(target), "")
            ), self.assertRaisesRegex(ValueError, "Invalid replacement filename"):
                runner.run(steps, "movie.mkv", self.job, str(self.source), lambda *_: None)

    def test_pattern_replacer_reports_the_authored_spelling_of_a_verified_move(self):
        if os.name == "nt":
            self.skipTest("POSIX output spelling")
        target = "./archive//movie.mkv"
        steps = {"start": "move", "nodes": [
            {"id": "move", "native": interchange.PATTERN_REPLACE,
             "model": {"replacements": [{"Key": "^movie[.]mkv$", "Value": target}]},
             "ports": {"1": None, "2": None}},
        ]}
        original_id = self.source.stat().st_ino
        with patch.object(graph.subprocess, "run", return_value=CompletedProcess([], 0, json.dumps(target), "")):
            result = runner.run_with_outcome(steps, "movie.mkv", self.job, str(self.source),
                                             lambda *_: None, self.record)
        canonical = self.folder / "archive/movie.mkv"
        self.assertEqual(result.published_path, str(canonical))
        self.assertEqual(result.reported_published_path, str(self.folder) + "/" + target)
        self.assertEqual(canonical.stat().st_ino, original_id)
        self.assertEqual((self.job / "output").read_bytes(), b"original")

    def test_pattern_replacer_moves_to_a_parent_within_the_configured_source(self):
        steps = {"start": "move", "nodes": [
            {"id": "move", "native": interchange.PATTERN_REPLACE,
             "model": {"replacements": [{"Key": "^movie[.]mkv$", "Value": "../Elsewhere/renamed.nfo"}]},
             "ports": {"1": None, "2": None}},
        ]}
        original_id = self.source.stat().st_ino

        def run(target):
            with patch.object(graph.subprocess, "run", return_value=CompletedProcess([], 0, json.dumps(target), "")):
                return runner.run_with_outcome(steps, "movie.mkv", self.job, str(self.source),
                                               lambda *_: None, self.record)

        with self.assertRaises(ValueError):
            run("../../../unmapped.nfo")
        self.assertEqual(self.source.stat().st_ino, original_id)
        self.assertFalse((self.root / "unmapped.nfo").exists())
        result = run("../Elsewhere/renamed.nfo")
        canonical = self.folder.parent / "Elsewhere/renamed.nfo"
        self.assertEqual(result.published_path, str(canonical))
        if os.name != "nt":
            self.assertEqual(result.reported_published_path, str(self.folder) + "/../Elsewhere/renamed.nfo")
        self.assertEqual(canonical.stat().st_ino, original_id)
        self.assertEqual((self.job / "output").read_bytes(), b"original")

    def test_pattern_replacer_keeps_a_literal_posix_move_out_of_the_download_path(self):
        if os.name == "nt":
            self.skipTest("POSIX output filename")
        target = r"archive\movie.mkv"
        steps = {"start": "move", "nodes": [
            {"id": "move", "native": interchange.PATTERN_REPLACE,
             "model": {"replacements": [{"Key": "^movie[.]mkv$", "Value": target}]},
             "ports": {"1": None, "2": None}},
        ]}
        original_id = self.source.stat().st_ino
        with patch.object(graph.subprocess, "run", return_value=CompletedProcess([], 0, json.dumps(target), "")):
            result = runner.run_with_outcome(steps, "movie.mkv", self.job, str(self.source),
                                             lambda *_: None, self.record)
        self.assertEqual((self.folder / target).stat().st_ino, original_id)
        self.assertEqual(result.name, target)
        self.assertFalse(result.has_output)
        self.assertEqual(result.logical_result, (str(self.folder / "archive/movie.mkv"), 8))

    def test_windows_pattern_filename_preserves_mixed_separator_tail(self):
        self.assertEqual(f.windows_pattern_filename(r"C:\fixture\Runner/casegenerated.txt"),
                         "Runner/casegenerated.txt")
        self.assertEqual(f.windows_pattern_filename(r"C:\fixture\Runner\casegenerated.txt"),
                         "casegenerated.txt")
        self.assertEqual(f.windows_pattern_filename("C:/fixture/Runner/casegenerated.txt"),
                         "casegenerated.txt")
        self.assertEqual(f.windows_pattern_filename("casegenerated.txt"), "casegenerated.txt")

    def test_windows_pattern_scratch_stays_inside_the_runner_workspace(self):
        private = self.job / "subfolder" / "generated.txt"
        external = self.folder / "generated.txt"
        check = graph.windows_pattern_scratch
        self.assertTrue(check(private, private, self.orig, self.job))
        self.assertFalse(check(external, external, self.orig, self.job))
        self.assertFalse(check(private, external, self.orig, self.job))
        self.assertFalse(check(self.orig, self.orig, self.orig, self.job))
        self.assertFalse(check(external, external, self.source, self.job))

    def test_windows_runner_path_preserves_the_worker_service_prefix(self):
        workspace = r"C:\fixture\Runner"
        remote = f.windows_runner_path_uses_remote_service
        self.assertTrue(remote("C:/fixture/Runner/generated.txt", workspace))
        self.assertTrue(remote(r"C:\FIXTURE\Runner\generated.txt", workspace))
        self.assertFalse(remote(r"C:\fixture\Runner\generated.txt", workspace))
        self.assertFalse(remote(r"C:\fixture\Runner/generated.txt", workspace))
        self.assertFalse(remote("C:/fixture/RunnerBackup/generated.txt", workspace))
        self.assertFalse(remote("generated.txt", workspace))

    def test_pattern_alias_recovery_commits_before_removing_source(self):
        from library_inputs import current_file_stat, parent_directory
        from server_restore import replacement_names

        root = self.root / "recovery-data"
        root.mkdir()
        recovery = root / "backups/pattern-replacer-recovery"
        with parent_directory(self.folder) as parent:
            signature = f.signature(current_file_stat(parent, self.source.name))
            with patch.object(f, "copy_original_snapshot", side_effect=OSError("storage failure")):
                with self.assertRaisesRegex(OSError, "storage failure"):
                    f.retain_pattern_alias(root, parent, self.source.name, signature, self.source, alias="Movie.mkv")
            self.assertEqual(self.source.read_bytes(), b"original")
            self.assertEqual(list(recovery.iterdir()), [])
            f.retain_pattern_alias(root, parent, self.source.name, signature, self.source, alias="Movie.mkv")
        self.assertFalse(self.source.exists())
        record, = recovery.iterdir()
        self.assertEqual((record / "input").read_bytes(), b"original")
        self.assertEqual(json.loads((record / "source.json").read_text())["path"], str(self.source))
        restored = self.root / "restored"
        restored.mkdir()
        self.assertNotIn("backups", replacement_names(root, restored, "full"))

    def test_remove_verified_opens_a_windows_path_with_delete_access(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest.mock import Mock

        selected = Mock()
        selected.fileno.return_value = 17
        remove = Mock()
        platform = SimpleNamespace(remove_open_file=remove)
        with (patch.dict("sys.modules", windows_files=platform),
              patch("library_inputs.open_file", return_value=nullcontext(selected)) as opened):
            f.remove_verified(self.folder, self.source.name, self.record["signature"])
        opened.assert_called_once_with(self.folder, self.source.name, self.record["signature"], delete=True)
        remove.assert_called_once_with(17)

    def test_case_only_library_rename_preserves_file_identity(self):
        renamed = self.source.with_name("Movie.mkv")
        original_id = self.source.stat().st_ino
        f.rename_library_file(self.record, renamed.name)
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ["Movie.mkv", "meta.nfo"])
        self.assertEqual(renamed.read_bytes(), b"original")
        self.assertEqual(renamed.stat().st_ino, original_id)
        f.rename_library_file(self.record, renamed.name)
        self.assertEqual(renamed.read_bytes(), b"original")

    def test_unchanged_rename_retains_original_file_date(self):
        steps = {"start":"rename","nodes":[
            {"id":"rename","native":interchange.RENAMER,"model":{"pattern":"movie.mkv"},"ports":{"1":"date"}},
            {"id":"date","native":interchange.FILE_DATE,"model":{"date":1,"date_comparision":{
                "Comparison":64,"DateValue":"2000-01-01"}},"ports":{"1":"done","2":None}},
            {"id":"done","op":"Copy file","next":None}]}
        lines = []
        result = list(graph.iterate(steps,lambda:"movie.mkv",lambda:self.work,
                      source_name=str(self.source),source_times={"modified_ns":0},
                      on_log=lambda key,line:lines.append(line)))
        self.assertEqual(result, ["Copy file"])
        self.assertIn(f"Info: Renaming file to: {self.source}",lines)

    def test_renamer_normalizes_hidden_file_extension_and_logs_pattern(self):
        pattern = "archive / .CONFIG"
        model = {"pattern":pattern,"destination_path":"/media"}
        steps = {"start":"r","nodes":[{"id":"r","native":interchange.RENAMER,
                 "model":model,"ports":{"1":None}}]}
        messages = []
        list(graph.iterate(steps,lambda:"movie.mkv",lambda:self.work,
             on_log=lambda key,message:messages.append(message)))
        self.assertEqual((self.out/"archive"/".config").read_bytes(),b"converted")
        self.assertEqual(messages.count("Info: Pattern: "+pattern),2)
        self.assertIn("Info: New File: archive/.CONFIG",messages)

    def test_graph_move_refreshes_path_without_rename(self):
        steps={"start":"move","nodes":[
            {"id":"move","native":f.MOVE,"model":self.move,"ports":{"1":"path","2":None}},
            {"id":"path","condition":"Variable equals","variable":"file.path",
             "value":"/media/converted/tv/Show/Season/movie.mkv","yes":"done","no":None},
            {"id":"done","op":"Copy file","next":None}]}
        self.assertEqual(list(graph.iterate(steps,lambda:"movie.mkv",lambda:self.orig,
                             source_name=str(self.source),provenance=self.record)),["Copy file"])

    def test_graph_and_subflow_provenance_gate(self):
        steps={"start":"m","nodes":[{"id":"m","native":f.MOVE,"model":self.move,"ports":{"1":None,"2":None}}]}
        graph.validate(steps,[])
        frozen={"root":"1","definitions":{"1":{"start":"s","nodes":[{"id":"s","subflow":2,"next":None}]},"2":steps}}
        self.assertTrue(f.needs_provenance(frozen))
        with self.assertRaisesRegex(ValueError,"provenance"):
            list(graph.iterate(frozen,lambda:"movie",lambda:self.work))
        self.assertEqual(list(graph.iterate(frozen,lambda:"movie",lambda:self.work,provenance=self.record)),[])
        self.assertFalse(self.source.exists())

    def test_new_entry_during_prune_restores_all_staged_sidecars(self):
        self.run_node(f.MOVE,self.move)
        real_rename=os.rename
        def change_folder(src,dst,*,src_dir_fd,dst_dir_fd):
            real_rename(src,dst,src_dir_fd=src_dir_fd,dst_dir_fd=dst_dir_fd)
            if src=="meta.nfo":
                fd=os.open("arrived",os.O_CREAT|os.O_WRONLY|os.O_EXCL,0o600,dir_fd=src_dir_fd)
                os.close(fd)
        with patch.object(os,"rename",side_effect=change_folder):
            self.assertEqual(self.run_node(f.DELETE,self.prune),2)
        self.assertEqual(self.sidecar.read_bytes(),b"notes")
        self.assertTrue((self.folder/"arrived").exists())
        self.assertEqual(sorted(p.name for p in self.folder.parent.iterdir()),["Season"])

    def test_destination_variables_in_folder_and_filename(self):
        self.variables.update(series={"title":"Orbit"},season=2,extension="mkv")
        model={"destination_path":"/media/{series.title}/Season {season}",
               "destination_file":"{series.title} S{season} [{missing}].{extension}"}
        self.assertEqual(self.run_node(f.MOVE,model),1)
        self.assertEqual((self.out/"Orbit/Season 2/Orbit S2 .mkv").read_bytes(),b"converted")
        self.variables["series"]["title"]="../outside"
        with self.assertRaises(ValueError):
            self.run_node(f.MOVE,model)

    def test_delete_selected_sidecar(self):
        self.variables["sidecar"]=str(self.sidecar)
        self.assertEqual(self.run_node(f.DELETE_PATH,{"file_name":"{sidecar}"}),1)
        self.assertFalse(self.sidecar.exists())
        self.assertEqual(self.source.read_bytes(),b"original")

    def test_delete_selected_sidecar_replaced_since_scan(self):
        self.sidecar.unlink()
        self.sidecar.write_bytes(b"new data")
        with self.assertRaisesRegex(ValueError,"identity"):
            self.run_node(f.DELETE_PATH,{"file_name":self.sidecar.name})
        self.assertEqual(self.sidecar.read_bytes(),b"new data")

    def test_delete_original_and_retry(self):
        for _ in range(2):
            self.assertEqual(self.run_node(f.DELETE_ORIGINAL,{}),1)
        self.assertFalse(self.source.exists())
        self.assertEqual(self.work.read_bytes(),b"converted")
        self.assertEqual(self.sidecar.read_bytes(),b"notes")
        self.source.write_bytes(b"replacement")
        with self.assertRaises(ValueError):
            self.run_node(f.DELETE_ORIGINAL,{})
        self.assertEqual(self.source.read_bytes(),b"replacement")

    def test_delete_original_already_absent(self):
        self.source.unlink()
        self.assertEqual(self.run_node(f.DELETE_ORIGINAL,{}),1)
        self.assertTrue(self.variables[f.REMOVED])

    def test_copy_preserves_original_sidecar_and_selects_destination(self):
        model={"destination_path":"/media","copy_folder":True,"additional_files_from_original":True,
               "additional_files":["meta.nfo"],"destination_file":"published.mkv"}
        for _ in range(2):
            names, locations = [], []
            self.assertEqual(f.evaluate(f.COPY,model,self.orig,self.orig,"movie.mkv",self.variables,self.record,
                                        on_name=names.append,on_location=locations.append),1)
            self.assertEqual(names, ["published.mkv"])
            self.assertEqual(locations, [Path("/media/Show/Season/published.mkv")])
            self.assertEqual(self.variables[f.PUBLISHED_WORKING][:2], (self.orig, locations[0]))
        dest=self.out/"Show"/"Season"
        self.assertEqual((dest/"published.mkv").read_bytes(),self.source.read_bytes())
        self.assertEqual((dest/"meta.nfo").read_bytes(),self.sidecar.read_bytes())
        self.assertNotIn(f.REMOVED,self.variables)

    def test_additional_source_files(self):
        for entry in ("movie.en.srt","other.srt","cover.jpg"):
            (self.folder/entry).write_text(entry)
        self.record=f.provenance(self.library,"Show/Season/movie.mkv",self.source.stat())
        self.variables["art"]="cover.jpg"
        model={"destination_path":"/media","additional_files_from_original":True,
               "additional_files":[".srt","{art}","*.srt"]}
        self.assertEqual(self.run_node(f.MOVE,model),1)
        for entry in ("movie.en.srt","cover.jpg"):
            self.assertEqual((self.out/entry).read_text(),entry)
            self.assertFalse((self.folder/entry).exists())
        self.assertTrue((self.folder/"other.srt").exists())
        self.assertTrue(self.source.exists())

    def test_original_moved_to_itself_is_unchanged(self):
        before=self.source.stat()
        model={"destination_path":str(self.folder),"delete_original":True}
        self.assertEqual(self.run_node(f.MOVE,model,self.orig),1)
        self.assertEqual(self.source.read_bytes(),b"original")
        self.assertEqual(f.signature(before),f.signature(self.source.stat()))
        self.assertNotIn(f.REMOVED,self.variables)

    def test_touch_preserves_access_time(self):
        target=self.out/"existing"
        target.write_bytes(b"keep")
        os.utime(target,ns=(10**18,11*10**17))
        f.touch("/media/existing",self.work)
        self.assertEqual(target.stat().st_atime_ns,10**18)
        self.assertGreater(target.stat().st_mtime_ns,11*10**17)
        self.assertEqual(target.read_bytes(),b"keep")

    def test_sidecar_overwrite_and_same_folder(self):
        model={"destination_path":"/media","additional_files_from_original":True,"additional_files":["meta.nfo"]}
        (self.out/"meta.nfo").write_bytes(b"old notes")
        self.assertEqual(self.run_node(f.MOVE,model),1)
        self.assertEqual((self.out/"meta.nfo").read_bytes(),b"notes")
        self.assertFalse(self.sidecar.exists())
        self.sidecar.write_bytes(b"retained")
        self.record=f.provenance(self.library,"Show/Season/movie.mkv",self.source.stat())
        model.update(destination_path=str(self.folder),destination_file="converted.mkv")
        self.assertEqual(self.run_node(f.MOVE,model),1)
        self.assertEqual(self.sidecar.read_bytes(),b"retained")
        self.assertEqual((self.folder/"converted.mkv").read_bytes(),b"converted")

    def test_dynamic_destination_root(self):
        model={"destination_path":"{library.output}"}
        self.assertTrue(f.supports(f.MOVE,model))
        for folder in (None,"/unmapped","/media/../outside"):
            self.variables["library"]={"output":folder}
            with self.assertRaises(ValueError):
                self.run_node(f.MOVE,model)
            self.assertEqual(list(self.out.iterdir()),[])
        self.variables["library"]={"output":r"/media\season"}
        self.assertEqual(self.run_node(f.MOVE,model),1)
        self.assertEqual((self.out/"season/movie.mkv").read_bytes(),b"converted")

    def test_input_template_and_missing_input_fallback(self):
        self.variables.update(job={"folder":str(self.job)},language="en")
        subtitle=self.job/"movie.en.srt"
        subtitle.write_bytes(b"caption")
        model={"destination_path":"/media","input_file":"{job.folder}/movie.{language}.srt"}
        self.assertEqual(self.run_node(f.MOVE,model),1)
        self.assertEqual((self.out/subtitle.name).read_bytes(),b"caption")
        self.assertEqual(self.run_node(f.MOVE,{**model,"input_file":"{missing}"}),1)
        self.assertEqual((self.out/"movie.mkv").read_bytes(),b"converted")
        self.assertTrue(self.source.exists())

    def test_working_extension_and_alternate_input_name(self):
        base={"destination_path":"/media"}
        for template,expected in (("","movie.mp4"),("edited.backup.avi","edited.backup.mp4"),("extensionless","extensionless")):
            self.assertEqual(f.evaluate(f.MOVE,{**base,"destination_file":template},self.work,self.orig,
                                        "transcoded.mp4",self.variables,self.record),1)
            self.assertEqual((self.out/expected).read_bytes(),b"converted")
        subtitle=self.job/"episode.en.srt"
        subtitle.write_bytes(b"subtitle")
        self.variables["subtitle"]=str(subtitle)
        self.assertEqual(self.run_node(f.MOVE,{**base,"input_file":"{subtitle}"}),1)
        self.assertEqual((self.out/subtitle.name).read_bytes(),b"subtitle")

    def test_current_file_rename_callback_and_upload_provenance_gate(self):
        model={"destination_path":"/media","destination_file":"{OutputName}","delete_original":False,"move_folder":False}
        self.variables["OutputName"]="published.mkv"
        labels=[]
        status=f.evaluate(f.MOVE,model,self.work,self.orig,"media.mkv",self.variables,self.record,on_name=labels.append)
        self.assertEqual(status,1)
        self.assertEqual(labels,["published.mkv"])
        self.assertTrue(self.source.exists())
