import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import native_shell as shell


class ShellTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "Requires a POSIX shell")
    def test_remote_shell_preserves_source_selection_and_size_projection(self):
        import native_files
        import runner

        original = b"original\n"
        edited = original + b"command edit\n"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            trusted = root / "trusted"
            trusted.mkdir()
            for route in ("direct", "mapped", "nested-map", "download"):
                for reselect in (False, True):
                    with self.subTest(route=route, reselect=reselect):
                        trial = root / f"{route}-{reselect}"
                        server, worker, mapped = (trial / item for item in ("server", "worker", "mapped"))
                        for directory in (server, worker, mapped):
                            directory.mkdir(parents=True)
                        source = (server / "series" if route == "nested-map" else server) / "origin.txt"
                        source.parent.mkdir(exist_ok=True)
                        mirror = mapped / source.name
                        for file in (source, mirror, worker / "input"):
                            file.write_bytes(original)
                        facts = native_files.provenance(server, source.relative_to(server).as_posix(), source.stat())
                        active = source if route == "direct" else mirror
                        mappings = {str(source.parent): str(mapped)} if route in ("mapped", "nested-map") else {}
                        if route == "download":
                            server.rename(trial / "unavailable")
                        code = """working='{file.path}'
[ "${working##*/}" = 'origin.txt' ] || exit 2
printf 'command edit\\n' >> "$working" || exit 2
"""
                        if reselect:
                            code += 'Job_SetWorkingFile "$working"\n'
                        code += "exit 0\n"
                        (trusted / (shell.digest(code) + ".sh")).write_text(code)
                        plan = {"start": "shell", "nodes": [
                            {"id": "shell", "native": shell.SAVED_SCRIPT_TYPES[1],
                             "model": {"code": code, "outputs": 1}, "ports": {"1": None}}
                        ]}
                        with (native_files.agent_mappings(mappings),
                              patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=str(trusted))):
                            result = runner.run_with_outcome(plan, source.name, worker, str(source), lambda *_: None,
                                facts, transferred_input=True, remote_input=route == "download")
                        self.assertEqual((worker / "output").read_bytes(), edited)
                        self.assertEqual((worker / "input").read_bytes(), original)
                        self.assertEqual(result.shell_edited_size, None if reselect else len(original))
                        if route == "download":
                            self.assertIsNone(result.shell_original_size)
                            path, size = result.logical_result
                            self.assertEqual(size, len(edited) if reselect else len(original))
                            self.assertEqual(Path(path).name, source.name)
                            self.assertTrue(Path(path).is_relative_to(worker))
                            self.assertEqual((trial / "unavailable" / source.name).read_bytes(), original)
                        else:
                            self.assertEqual(result.shell_original_size, len(original))
                            self.assertEqual(result.published_path, str(source))
                            self.assertEqual(active.read_bytes(), edited)
                            if route in ("mapped", "nested-map"):
                                self.assertEqual(source.read_bytes(), original)

    @unittest.skipUnless(os.name == "posix", "Requires a POSIX shell")
    def test_remote_shell_can_complete_after_removing_its_working_file(self):
        import native_files
        import runner

        code = """working='{file.path}'
rm -- "$working" || exit 2
exit 0
"""
        plan = {"start": "shell", "nodes": [{"id": "shell", "native": shell.SAVED_SCRIPT_TYPES[1],
            "model": {"code": code, "outputs": 1}, "ports": {"1": None}}]}
        data = b"disposable source"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / (shell.digest(code) + ".sh")).write_text(code)
            for direct in (False, True):
                with self.subTest(direct=direct):
                    trial = root / ("direct" if direct else "download")
                    server, worker = trial / "server", trial / "worker"
                    server.mkdir(parents=True)
                    worker.mkdir()
                    source = server / "origin.txt"
                    source.write_bytes(data)
                    facts = native_files.provenance(server, source.name, source.stat())
                    (worker / "input").write_bytes(data)
                    if not direct:
                        server.rename(trial / "unavailable")
                    with patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=str(root)):
                        result = runner.run_with_outcome(plan, source.name, worker, str(source), lambda *_: None,
                            facts, transferred_input=True, remote_input=not direct)
                    self.assertFalse(result.has_output)
                    self.assertFalse((worker / "output").exists())
                    self.assertEqual((worker / "input").read_bytes(), data)
                    path, size = result.logical_result
                    self.assertEqual(size, len(data))
                    if direct:
                        self.assertFalse(source.exists())
                        self.assertEqual(path, str(source))
                        self.assertEqual(result.shell_original_size, len(data))
                    else:
                        self.assertTrue(Path(path).is_relative_to(worker))
                        self.assertEqual(Path(path).name, source.name)
                        self.assertEqual((trial / "unavailable" / source.name).read_bytes(), data)

    @unittest.skipUnless(os.name == "posix", "Requires a POSIX shell")
    def test_original_file_after_a_remote_shell_selection(self):
        import native_files
        import runner

        initial = b"queued source\n"
        updated = initial + b"working edit\n"
        alternate = b"alternate\n"
        probe = """working='{file.path}'
bytes=$(wc -c 2>/dev/null < "$working") || bytes=-1
printf '%s:%s:%s\\n' "${working##*/}" "$bytes" '{file.size}' > "$PWD/observation"
exit 0
"""
        cases = {
            "plain": 'printf "working edit\\n" >> "$working"',
            "same": 'printf "working edit\\n" >> "$working"; Job_SetWorkingFile "$working"',
            "local": 'printf "working edit\\n" >> "$working"; printf "alternate\\n" > "$PWD/other.txt"; '
                     'Job_SetWorkingFile "$PWD/other.txt"',
            "outside": 'printf "working edit\\n" >> "$working"; printf "alternate\\n" > "{Selection}"; '
                       'Job_SetWorkingFile "{Selection}"',
            "removed": 'rm -- "$working"',
        }
        identifier = "file.source"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            trusted = root / "trusted"
            trusted.mkdir()
            (trusted / (shell.digest(probe) + ".sh")).write_text(probe)
            for route in ("download", "direct", "mapped", "watched-download"):
                for selection, command in cases.items():
                    watched = route == "watched-download"
                    if watched and selection in ("outside", "removed"):
                        continue
                    with self.subTest(route=route, selection=selection):
                        trial = root / f"{route}-{selection}"
                        server, worker, mapped = (trial / item for item in ("server", "worker", "mapped"))
                        for directory in (server, worker, mapped):
                            directory.mkdir(parents=True)
                        source, mirror = server / "origin.txt", mapped / "origin.txt"
                        for path in (source, mirror, worker / "input"):
                            path.write_bytes(initial)
                        facts = native_files.provenance(server, source.name, source.stat())
                        mappings = {str(mapped): str(mapped)}
                        if route == "mapped":
                            mappings[str(server)] = str(mapped)
                        downloaded = route in ("download", "watched-download")
                        if downloaded:
                            server.rename(trial / "unavailable")
                        code = "working='{file.path}'\n" + command + " || exit 2\nexit 1\n"
                        (trusted / (shell.digest(code) + ".sh")).write_text(code)
                        nodes = [
                            {"id": "edit", "native": shell.SAVED_SCRIPT_TYPES[1],
                             "model": {"code": code, "outputs": 1}, "ports": {"1": "restore"}},
                            {"id": "restore", "native": identifier, "model": {}, "ports": {"1": "probe"}},
                            {"id": "probe", "native": shell.SAVED_SCRIPT_TYPES[1],
                             "model": {"code": probe, "outputs": 1}, "ports": {"1": None}},
                        ]
                        with (native_files.agent_mappings(mappings),
                              patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=str(trusted))):
                            result = runner.run_with_outcome({"start": "edit", "nodes": nodes}, source.name,
                                worker, str(source), lambda *_: None, facts, transferred_input=True,
                                remote_input=downloaded, library_context={"Selection": str(mapped / "other.txt")},
                                library_uid="99999999-9999-9999-9999-999999999999" if watched else None)
                        leaf, physical, projected = (worker / "observation").read_text().rstrip().split(":")
                        kept_alternate = route == "download" and selection == "local"
                        unavailable = watched or selection == "removed"
                        data = alternate if kept_alternate else updated
                        self.assertEqual(leaf, "other.txt" if kept_alternate else "origin.txt")
                        self.assertEqual(int(physical), -1 if unavailable else len(data))
                        size_changed = kept_alternate or (not downloaded and selection in ("local", "outside"))
                        size_changed |= route == "mapped" and selection == "same"
                        self.assertEqual(int(projected), len(data) if size_changed else len(initial))
                        self.assertEqual((worker / "input").read_bytes(), initial)
                        self.assertEqual(result.has_output, not unavailable)
                        if unavailable:
                            self.assertEqual(result.logical_result, (str(source), len(initial)))
                        else:
                            self.assertEqual((worker / "output").read_bytes(), data)
                            self.assertEqual(result.published_path, str(source))
                            stale_final_size = route == "download" and selection in ("plain", "outside")
                            self.assertEqual(result.shell_edited_size, len(initial) if stale_final_size else None)

    @unittest.skipUnless(os.name == "posix", "Requires a POSIX shell")
    def test_shell_applies_working_selection_before_validating_the_output(self):
        import graph
        import native_files
        import runner

        edit = """selected="$PWD/selected.txt"
printf 'selected bytes\\n' > "$selected" || exit 1
Job_SetWorkingFile "$selected"
exit 2
"""
        observe = """file='{file.path}'
[ "${file##*/}" = selected.txt ] || exit 3
grep -qx 'selected bytes' "$file" || exit 3
exit 0
"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            original = root / "original.txt"
            original.write_bytes(b"original bytes\n")
            facts = native_files.provenance(root, original.name, original.stat())
            for body in (edit, observe):
                (root / (shell.digest(body) + ".sh")).write_text(body)
            for outputs, error_edge in ((1, None), (1, "observe"), (2, None)):
                with self.subTest(outputs=outputs, error_edge=error_edge):
                    worker = root / f"worker-{outputs}-{error_edge}"
                    worker.mkdir()
                    (worker / "input").write_bytes(original.read_bytes())
                    command = {"id": "edit", "native": shell.SAVED_SCRIPT_TYPES[1],
                               "model": {"code": edit, "outputs": outputs},
                               "ports": {"1": None, **({"2": "observe"} if outputs == 2 else {})}}
                    if error_edge:
                        command["error"] = error_edge
                    plan = {"start": "edit", "nodes": [
                        command,
                        {"id": "observe", "native": shell.SAVED_SCRIPT_TYPES[1],
                         "model": {"code": observe, "outputs": 1}, "ports": {"1": None}},
                    ]}
                    failure = outputs == 1 and error_edge is None
                    self.assertEqual(shell.command_output_failure(
                        plan, "edit", command["native"], "Unexpected output: 2"), outputs == 1)
                    with patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=str(root)):
                        if failure:
                            with self.assertRaisesRegex(graph.ShellOutputFailure, "Unexpected output: 2") as caught:
                                runner.run_with_outcome(plan, original.name, worker, str(original), lambda *_: None,
                                                        facts, transferred_input=True)
                            self.assertEqual(caught.exception.selected, str(worker / "selected.txt"))
                            self.assertEqual(caught.exception.final_size, len(b"selected bytes\n"))
                        else:
                            result = runner.run_with_outcome(plan, original.name, worker, str(original), lambda *_: None,
                                                             facts, transferred_input=True)
                            self.assertEqual(result.logical_result, (str(worker / "selected.txt"), len(b"selected bytes\n")))
                            self.assertEqual((worker / "output").read_bytes(), b"selected bytes\n")
                    self.assertEqual((worker / "input").read_bytes(), b"original bytes\n")

    def test_saved_csharp_completes_with_selected_file_and_literal_workflow_value(self):
        import native_csharp
        import runner
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        code = """
            Log.Info("Named value: {Probe}");
            var target = Path.Combine(Job.TempPath, "selected.txt");
            File.Move(Job.WorkingFile, target);
            Job.SetWorkingFile(target);
            if (Job.WorkingFileName != "selected.txt" || Job.WorkingFileSize != 11)
                return Job.Fail("The selected file was not applied in the script");
            return 0;
        """
        plan = {"start": "script", "nodes": [
            {"id": "script", "native": "Script:Saved CSharp", "model": {"Probe": "MODEL"}, "ports": {}}
        ], "scriptBundle": {"documents": {"saved csharp":
            {"name": "Saved CSharp", "code": code, "language": 4, "outputs": [], "parameters": []}}}}
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=folder):
            root = Path(folder)
            (root / (shell.digest(code) + ".cs")).write_text(code)
            (root / "input").write_bytes(b"queued data")
            messages = []
            value = '" ); throw new Exception("UNINTENDED"); //'
            result = runner.run_with_outcome(
                plan, "Original.txt", root, "Original.txt", lambda *_: None,
                library_context={"globalVariables": {"Probe": value}},
                on_log=lambda _, message: messages.append(message))
            self.assertEqual(result.name, "selected.txt")
            self.assertIn("Info: Named value: " + value, messages)
            self.assertEqual((root / "output").read_bytes(), b"queued data")
            self.assertEqual((root / "input").read_bytes(), b"queued data")

    def test_csharp_import_accepts_type_three_and_preserves_trusted_code(self):
        from copy import deepcopy
        from uuid import uuid4
        import interchange

        flow = interchange.to_native("Imported C# function", ["Copy file"])
        start, finish = flow["steps"]
        uid = str(uuid4())
        code = 'Log.Info("Imported body"); return 1;'
        model = {"code": code, "outputs": 1}
        start["links"][0]["target"] = uid
        flow["steps"].insert(1, {"id": uid, "type": "process", "element": interchange.CSHARP,
                                "inputs": 1, "outputs": 1, "settings": model,
                                "links": [dict(input=1, output=1, target=finish["id"])]})
        with tempfile.TemporaryDirectory() as folder, patch.dict(
                os.environ, NOCTIFLUX_DOTNET_SDK="/fixture-compiler", NOCTIFLUX_TRUSTED_SHELL_DIR=folder):
            trusted = Path(folder) / (shell.digest(code) + ".cs")
            trusted.write_text(code)
            for kind in ("process", "logic"):
                with self.subTest(kind=kind):
                    authored = deepcopy(flow)
                    authored["steps"][1]["type"] = kind
                    steps = interchange.from_native(authored)["steps"]
                    self.assertFalse(steps.get("nativeDraft"), steps.get("diagnostics"))
                    self.assertEqual(steps["blueprint"]["steps"][1]["type"], kind)
                    node, = (node for node in steps["nodes"] if node["id"] == uid)
                    self.assertEqual((node["native"], node["model"]), (interchange.CSHARP, model))
            authored["steps"][1]["type"] = "build_start"
            self.assertTrue(interchange.from_native(authored)["steps"]["nativeDraft"])
            authored["steps"][1]["type"] = "logic"
            trusted.unlink()
            self.assertTrue(interchange.from_native(authored)["steps"]["nativeDraft"])

    def test_installed_csharp_body_runs_on_sdk(self):
        import native_csharp
        import interchange
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        code = ('await Task.Yield(); '
                'var label = new StringBuilder(Regex.Replace("reading_input", "_", " ")); '
                'Log.Info(Convert.ToString(label, CultureInfo.InvariantCulture)); Vars.Remove("remove"); '
                'Log.Info("new names"); Vars.Set("made.here", 4); '
                'if ((int)Vars.Get("made.here") != 4 || !Vars.Has("made.here") '
                '|| Vars.Has("file.path") != Vars.Has("file.path") || !Vars.Remove("made.here")) return 1; '
                'Notification.Success("Checked"); Notification.Error(" "); '
                'SendNotification("CRITICAL", "Disk", "Full"); SendNotification("warning", "Capacity"); '
                'SendNotification("success", "Done", "Processed"); '
                'Job.SetParameter("size", 1); Job.SetParameter("size", 3); '
                'if (Job.Parameters.Count != 1 || Job.GetParameter<int>("size") != 3) return 1; '
                'if (Job.GetParameter<string>("SIZE") != "" || Job.GetParameter<int>("missing") != 0) return 1; '
                'if (!Guid.TryParseExact(Job.NewGuid(), "D", out _) || Job.NewGuid() == Job.NewGuid()) return 1; '
                'if (Job.GetSafeFilename("  Season : Episode/1  ") != "Season - Episode1") return 1; '
                'JobContext context = Job; if (context.Variables == null) return 1; '
                'if (Job.WorkingFileName != "input" || Job.GetVariable("MISSING") != null) return 1; '
                'if ((string)Job.GetVariable("EXAMPLE") != "abc") return Job.Fail("missing example"); '
                'if (Job.WorkingFileSize != 1 || Job.LastValidWorkingFileSize != 12 || Job.IsDirectory || !Job.OriginalIsDirectory) return 1; '
                'if (Job.GetDirectorySize("tree") != 8 || Job.GetDirectorySize("missing") != 0) return 1; '
                f'Noctiflux.Scripting.Tools.FileHelper.DontChangeOwner = true; '
                f'var create = Noctiflux.Scripting.Tools.FileHelper.CreateDirectoryIfNotExists; '
                'if (create(null, "") || create(null, "new/sub") != OperatingSystem.IsWindows() '
                '|| !Directory.Exists("new/sub") || !create(null, "new/sub")) return 1; '
                'if (!OperatingSystem.IsWindows() && create(null, "input")) return 1; '
                f'Noctiflux.Scripting.Tools.FileHelper.SaveFile(null, "blob", new byte[] {{1, 2}}); '
                f'Noctiflux.Scripting.Tools.FileHelper.SaveFile(null, "blob", new byte[] {{3}}); '
                'System.IO.Compression.ZipFile.CreateFromDirectory("tree", "tree.zip"); '
                f'Noctiflux.Scripting.Tools.FileHelper.ExtractFile(null, "tree.zip", "unpacked"); '
                'if (File.ReadAllBytes("blob").Single() != 3 || new FileInfo("unpacked/child/two").Length != 5) return 1; '
                f'var helper = new Noctiflux.Scripting.Tools.FileHelper(); '
                f'if (Noctiflux.Scripting.Tools.FileHelper.Permissions != 0 || Noctiflux.Scripting.Tools.FileHelper.PermissionsFolders != 0) return 1; '
                f'if (Noctiflux.Scripting.Tools.FileHelper.SetPermissions(null, "missing") == OperatingSystem.IsLinux()) return 1; '
                f'Noctiflux.Scripting.Tools.FileHelper.DontSetPermissions = true; '
                f'if (!Noctiflux.Scripting.Tools.FileHelper.SetPermissions(null, "missing", file:true)) return 1; '
                f'var convert = Noctiflux.Scripting.Tools.FileHelper.ConvertLinuxPermissionsToUnixFileMode; '
                'if ((int)convert(755) != 493 || (int)convert(68) != 48 || (int)convert(7) != 7 '
                '|| convert(778) != UnixFileMode.None || convert(-1) != UnixFileMode.None) return 1; '
                'if (helper.GetDirectorySize("tree") != 8 || helper.GetDirectorySize("missing") != 0) return 1; '
                f'if (Noctiflux.Scripting.Tools.FileHelper.IsSystemDirectory(" ")) return 1; '
                'if (Environment.OSVersion.Platform == PlatformID.Unix && '
                f'(!Noctiflux.Scripting.Tools.FileHelper.IsSystemDirectory("/USR/bin") || '
                f'Noctiflux.Scripting.Tools.FileHelper.IsSystemDirectory("/usr2/bin"))) return 1; '
                'if (Job.GetToolPath("EXAMPLE") != "abc" || Job.GetToolPath("unknown") != null) return 1; '
                'Vars["example"] = ""; if (Job.GetToolPath("example") != "fallback") return 1; Vars["example"] = "abc"; '
                'if (Job.MapPath("/SOURCE/movie") != Path.Combine(Path.DirectorySeparatorChar + "local","movie")) return 1; '
                'if (Job.UnMapPath("/local/movie") != "/stage/movie") return 1; '
                'Job.GetToolPathActual = name => name == "formats" ? "a" + Environment.NewLine + "/^mp[34]$/i" : "/bin/" + name; '
                'if (!Job.HasPlugin("v-ID_Eo2") || !Job.HasPlugin("AUDIO") || Job.HasPlugin("uninstalled")) return 1; '
                'Job.HasPluginActual = name => name == "Video"; '
                'if (!Job.HasPlugin("Video") || Job.HasPlugin("Other") || Job.GetToolPath("tool") != "/bin/tool") return 1; '
                'if (!Job.MatchesVariable("formats", "MP4") || !Job.MatchesVariable("formats", "A") || Job.MatchesVariable("formats", "x")) return 1; '
                'if (!Job.LogContains("earlier step") || !Job.LogContains("[INFO] -> reading input") || Job.LogContains("absent message")) return 1; '
                'var stats = new List<string>(); Job.StatisticRecorderRunningTotals = (n,v) => stats.Add(n+v); '
                'Job.StatisticRecorderAverage = (n,v) => stats.Add(n+v); '
                'Job.AdditionalInfoRecorder = (n,v,s,e) => stats.Add($"{n}{v}{s}{e?.TotalSeconds}"); '
                'Job.RecordStatisticRunningTotals("total","2"); Job.RecordStatisticAverage("mean",3); '
                'Job.RecordAdditionalInfo("phase","a",4,TimeSpan.FromSeconds(5)); '
                'if (!stats.SequenceEqual(new[]{"total2","mean3","phasea45"})) return 1; '
                'if (Job.SetTags("media") != 1 || Job.AddTags("MEDIA") != 1) return 1; '
                'Job.SetTagsByUid(new[]{Guid.Empty}, false); '
                'if (Job.GetProperty("stage") != "initial") return 1; Job.SetProperty("stage","done"); '
                'if (Job.GetProperty("stage") != "done") return 1; Job.SetProperty("stage"," "); '
                'if (Job.GetProperty("stage") != null) return 1; '
                'Job.SetTraits("first"); Job.SetTraits(null); Job.SetTraits("HD","HD","Stereo"); '
                f'Job.SetMetaReference("series-1","episode-2",new Noctiflux.Scripting.MetaInfo {{ Title="Pilot", Type=Noctiflux.Scripting.MetaInfoType.TV }}); '
                'Job.SetMimeType("application/pdf"); Job.SetMimeType(null); Job.SetMimeType("text/csv"); '
                'Job.SetOriginalSize(1536); Job.SetDisplayName("Working"); Job.SetDisplayName(null); Job.SetDisplayName("Final"); '
                'Environment.SetEnvironmentVariable("CPU_THREADS", null); '
                'if (Job.GetCpuThreads() != (Environment.ProcessorCount == 1 ? 6 : Environment.ProcessorCount)) return 1; '
                'Vars["cputhreads"] = "3"; Environment.SetEnvironmentVariable("CPU_THREADS", "invalid"); '
                'if (Job.GetCpuThreads() != 3) return 1; Environment.SetEnvironmentVariable("CPU_THREADS", "0"); '
                'if (Job.GetCpuThreads() != 0) return 1; Vars.Remove("cputhreads"); '
                'if (Job.GetPluginSettings<System.Collections.Generic.Dictionary<string,int>>()["threads"] != 3) return 1; '
                'if (Job.GetPluginSettings<StringBuilder>() != null) return 1; '
                'Job.GetPluginSettingsJson = name => name == "System" ? "27" : null; '
                'if (Job.GetPluginSettings<int>() != 27) return 1; '
                'if (Job.ReplaceVariables("{example|upper}:{missing}") != "ABC:{missing}") return 1; '
                'if (Job.ReplaceVariables(" {example!} [{missing}] end ", stripMissing:true) != "ABC end") return 1; '
                'Vars["amount"] = "2024-02-03T15:04:05.1234567"; if (Job.ReplaceVariables("{amount|yyyy-MM-dd HH:mm:ss.fffffff}") != "2024-02-03 15:04:05.1234567") return 1; '
                'try { Job.ReplaceVariables("{amount|HH:mm:ss.ffffffff}"); return 1; } catch (FormatException) { } '
                'Vars["amount"] = 638425694451234567L; if (Job.ReplaceVariables("{amount|yyyy-MM-dd HH:mm:ss.fffffff}") != "2024-02-03 15:04:05.1234567") return 1; '
                'Vars["amount"] = 1.9d; if (Job.ReplaceVariables("{amount|fffffff}") != "0000001") return 1; '
                'Vars["amount"] = 0L; if (Job.ReplaceVariables("{amount|yyyy}") != "0") return 1; '
                'Vars["amount"] = "ac-dc"; if (Job.ReplaceVariables("{amount|title}") != "AC/DC") return 1; '
                'Vars["amount"] = "a : b/x?. "; if (Job.ReplaceVariables("{amount|safe}") != "a - bx") return 1; '
                'Vars["amount"] = 3.25; if (Job.ReplaceVariables("{amount|channel_layout}") != "3.3") return 1; '
                'Vars["record"] = new { item = (21, 42) }; '
                'if (Job.ReplaceVariables("{record.item.Item2}") != "42") return 1; '
                'Vars["record.item"] = JsonSerializer.SerializeToElement(new { Item2 = 7 }); '
                'if (Job.ReplaceVariables("{record.item.Item2}") != "7" || Job.ReplaceVariables("{record.item.item2}") != "{record.item.item2}") return 1; '
                'Vars.Remove("record"); Vars.Remove("record.item"); '
                'Vars["outer"] = "{inner}"; Vars["inner"] = "MiXeD"; '
                'if (Job.ReplaceVariables("{outer}/{inner!} {INNER!}") != "MiXeD/MIXED MIXED") return 1; '
                'Vars.Remove("outer"); Vars.Remove("inner"); '
                'Vars["amount"] = 12345; if (Job.ReplaceVariables("{amount|size} / {amount|bitrate}") != "12.35 KB / 12.3 kbps") return 1; '
                'Vars["amount"] = -1000; if (Job.ReplaceVariables("{amount|filesize}") != "-1000 B") return 1; '
                'Vars["amount"] = 1000000000000000L; if (Job.ReplaceVariables("{amount|size}") != "1000 TB") return 1; '
                'Vars.Remove("amount"); var watch = Stopwatch.StartNew(); Vars["size"] = (await File.ReadAllBytesAsync(Job.WorkingFile)).Length; '
                'return (int)Vars["size"] == 5 ? 2 : 1;')
        model = {"code":code,"outputs":2}
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=folder,
                NOCTIFLUX_CONFIG_VARIABLES='{"Example":"fallback"}',
                NOCTIFLUX_PLUGIN_SETTINGS=r'{"Collections.Generic":"{\"threads\":3}"}',
                NOCTIFLUX_CONFIG_TAGS='{"00000000-0000-0000-0000-000000000001":"Media"}',
                NOCTIFLUX_AGENT_MAPPINGS='[{"Key":"/source","Value":"/stage"},{"Key":"/stage","Value":"/local"}]'):
            self.assertIsNone(interchange.native_outputs(interchange.CSHARP, model))
            installed = Path(folder)/(shell.digest(code)+".cs")
            installed.write_text(code)
            (Path(folder)/"input").write_text("hello")
            tree = Path(folder)/"tree"
            (tree/"child").mkdir(parents=True)
            (tree/"one").write_bytes(bytes(3))
            (tree/"child"/"two").write_bytes(bytes(5))
            self.assertEqual(interchange.native_outputs(interchange.CSHARP, model), 2)
            messages = []
            state = {"remove":"value", "example":"abc"}
            import sqlite3
            import failure_flows
            import file_properties
            records = sqlite3.connect(":memory:")
            self.addCleanup(records.close)
            records.execute("CREATE TABLE jobs(id, status, stage, flow, name)")
            failure_flows.setup(records)
            file_properties.setup(records)
            import reporting
            reporting.setup(records, Path(folder))
            records.execute("INSERT INTO jobs(id,status) VALUES(?,?)", ("test-job","Running"))
            file_properties.access(records, "test-job", "set", "stage", "initial")
            records.execute("CREATE TABLE drop_submissions(job PRIMARY KEY,mime_type)")
            records.execute("INSERT INTO drop_submissions VALUES(?,NULL)", ("test-job",))
            mime_types = []
            display_names = []
            def deliver(action, title, payload):
                file_properties.access(records, "test-job", action, title, payload)
                if action == "set-output-mime":
                    mime_types.append(records.execute("SELECT mime_type FROM drop_submissions WHERE job=?", ("test-job",)).fetchone()[0])
                if action == "set-display-name":
                    display_names.append(records.execute("SELECT name FROM file_display_names WHERE job=?", ("test-job",)).fetchone())
            self.assertEqual(native_csharp.execute(model, state, folder, messages.append,
                                                  deliver, working_file=Path(folder)/"input",
                                                  sizes=(1, 12), original_directory=True, previous_log=["Earlier step"],
                                                  file_properties=file_properties.access(records, "test-job", "list-properties", None)), 2)
            self.assertEqual(records.execute("SELECT uid FROM file_tags WHERE job=?", ("test-job",)).fetchall(),
                             [("00000000-0000-0000-0000-000000000001",)])
            self.assertEqual(file_properties.access(records, "test-job", "list-properties", None), {})
            records.execute("UPDATE jobs SET status='Complete' WHERE id='test-job'")
            reporting.record_sizes(records, "test-job", Path(folder))
            self.assertEqual(records.execute("SELECT input_bytes FROM report_jobs WHERE job='test-job'").fetchone(), (1536,))
            import json
            saved = json.loads(records.execute("SELECT payload FROM file_media_metadata WHERE job=?", ("test-job",)).fetchone()[0])
            self.assertEqual((saved["metaId"],saved["metaIdAdditional"],saved["metadata"]["Title"],saved["metadata"]["Type"]),
                             ("series-1","episode-2","Pilot",1))
            self.assertEqual(json.loads(records.execute("SELECT traits FROM file_traits WHERE job=?", ("test-job",)).fetchone()[0]), ["HD","HD","Stereo"])
            self.assertEqual(mime_types, ["application/pdf", None, "text/csv"])
            self.assertEqual(display_names, [("Working",), None, ("Final",)])
            self.assertEqual(records.execute("SELECT title,severity,message FROM notifications WHERE job=? ORDER BY id",
                                             ("test-job",)).fetchall(),
                             [("Checked", "Success", ""), ("Disk", "Error", "Full"),
                              ("Capacity", "Warning", None), ("Done", "Information", "Processed")])
            self.assertEqual((state, messages), ({"size":5, "example":"abc"}, ["Info: reading input", "Info: new names", "Warning: Notification not sent, no title given",
                "Info: ToolPathVariable 'EXAMPLE' = 'abc'", "Info: Tool 'EXAMPLE' variable = 'abc'",
                "Info: ToolPathVariable 'example' = ''", "Info: Tool 'example' variable = 'fallback'",
                "Info: Setting file property: stage => done", "Info: Removing file property: stage =>  ",
                "Info: Setting file traits: first", "Info: Setting file traits: ", "Info: Setting file traits: HD, HD, Stereo",
                "Info: Setting Meta reference", "Info: Setting original size: 1.54 KB", "Info: Updating display name to : Working", "Info: Updating display name to : null",
                "Info: Updating display name to : Final"]))

    def test_csharp_progress_is_delivered_before_the_function_exits(self):
        import native_csharp
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        code = """
            Job.PartPercentageUpdate(float.NaN);
            Job.PartPercentageUpdate(-1);
            Job.PartPercentageUpdate(101);
            Job.PartPercentageUpdate(12.5f);
            var gate = Path.Combine(Job.TempPath, "release");
            var clock = Stopwatch.StartNew();
            while (!File.Exists(gate) && clock.Elapsed.TotalSeconds < 8)
                await Task.Delay(40);
            if (!File.Exists(gate)) return Job.Fail("Progress did not arrive during execution");
            Job.PartPercentageUpdate(65.75f);
            Job.SetProperty("fixture-progress", "done");
            return 1;
        """
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=directory):
            folder = Path(directory)
            (folder / (shell.digest(code) + ".cs")).write_text(code)
            progress, calls = [], []
            def observe(percent):
                progress.append(percent)
                if percent == 12.5:
                    (folder / "release").touch()
            def notify(action, field, value):
                calls.append((action, field, value))
            port = native_csharp.execute({"code":code, "outputs":1}, {"temp":directory}, folder,
                                         lambda _:None, notify, on_progress=observe)
        self.assertEqual(port, 1)
        self.assertEqual(progress, [12.5, 65.75])
        self.assertEqual(calls, [("set", "fixture-progress", "done")])

    def test_csharp_custom_details_are_delivered_before_the_function_exits(self):
        import native_csharp
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        code = """
            Job.RecordAdditionalInfo("Count", 0, 2, null);
            Job.RecordAdditionalInfo("Payload", new { Ready = false }, 1, TimeSpan.FromSeconds(3));
            Job.RecordAdditionalInfo("Duration", TimeSpan.FromSeconds(61), 2, null);
            var gate = Path.Combine(Job.TempPath, "release");
            var clock = Stopwatch.StartNew();
            while (!File.Exists(gate) && clock.Elapsed.TotalSeconds < 8)
                await Task.Delay(40);
            if (!File.Exists(gate)) return Job.Fail("Custom details did not arrive during execution");
            Job.RecordAdditionalInfo("Count", null, 1, null);
            return 1;
        """
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=directory):
            folder = Path(directory)
            (folder / (shell.digest(code) + ".cs")).write_text(code)
            updates = []
            def observe(name, value, steps, expiry):
                updates.append((name, value, steps, expiry))
                if name == "Duration":
                    (folder / "release").touch()
            port = native_csharp.execute({"code":code, "outputs":1}, {"temp":directory}, folder,
                                         lambda _:None, on_step_info=observe)
        self.assertEqual(port, 1)
        self.assertEqual(updates, [("Count",0,2,None), ("Payload",{"Ready":False},1,3),
                                   ("Duration","61 seconds",2,None), ("Count",None,1,None)])

    def test_csharp_statistics_are_applied_once_before_the_function_exits(self):
        import native_csharp
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        code = """
            Job.RecordStatisticRunningTotals("Codec", "av1");
            Job.RecordStatisticRunningTotals("Codec", " ");
            Job.RecordStatisticRunningTotals("Codec", "av1");
            Job.RecordStatisticAverage("Duration", -4);
            var gate = Path.Combine(Job.TempPath, "release");
            var clock = Stopwatch.StartNew();
            while (!File.Exists(gate) && clock.Elapsed.TotalSeconds < 8)
                await Task.Delay(40);
            if (!File.Exists(gate)) return Job.Fail("Statistics did not arrive during execution");
            Job.RecordStatisticAverage("Duration", 0);
            return 1;
        """
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=directory):
            folder = Path(directory)
            (folder / (shell.digest(code) + ".cs")).write_text(code)
            updates = []
            def record(action, name, value):
                updates.append((action, name, value))
                if value == -4:
                    (folder / "release").touch()
            port = native_csharp.execute({"code":code, "outputs":1}, {"temp":directory}, folder,
                                         lambda _:None, record)
        self.assertEqual(port, 1)
        self.assertEqual(updates, [("record-running-total","Codec","av1"), ("record-running-total","Codec","av1"),
                                   ("record-average","Duration",-4), ("record-average","Duration",0)])

    def test_csharp_notifications_are_delivered_once_before_the_function_exits(self):
        import native_csharp
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        code = """
            Notification.Success("Ready");
            var gate = Path.Combine(Job.TempPath, "release");
            var clock = Stopwatch.StartNew();
            while (!File.Exists(gate) && clock.Elapsed.TotalSeconds < 8)
                await Task.Delay(40);
            if (!File.Exists(gate)) return Job.Fail("The notification arrived too late");
            SendNotification("Critical", "After release", "Fixture message");
            return 1;
        """
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=directory):
            folder = Path(directory)
            (folder/(shell.digest(code)+".cs")).write_text(code)
            updates = []

            def notify(action, title, message):
                updates.append((action,title,message))
                if title == "Ready":
                    (folder/"release").touch()

            port = native_csharp.execute({"code":code,"outputs":1}, {"temp":directory}, folder,
                                         lambda _:None, notify)
        self.assertEqual(port,1)
        self.assertEqual(updates,[("notify","Ready",[1,""]),("notify","After release",[3,"Fixture message"])])

    def test_csharp_flow_failure_reports_reason(self):
        import native_csharp
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        code = ('if (Job.RelativeFile != "album/t.mp3" || Job.LibraryFileName != "/music/album/t.mp3" '
                '|| Job.TempPathName != new DirectoryInfo(Job.TempPath).Name) return 1; '
                'return Job.Fail("missing artwork");')
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=folder):
            (Path(folder)/(shell.digest(code)+".cs")).write_text(code)
            variables = {"libraryFile.RelativePath":"album/t.mp3", "libraryFile.Name":"/music/album/t.mp3"}
            logs = []
            with self.assertRaisesRegex(ValueError, "^missing artwork$"):
                native_csharp.execute({"code":code,"outputs":1}, variables, folder, logs.append)
            self.assertEqual(logs, ["Error: missing artwork"])

    def test_csharp_typed_lookup_and_removal(self):
        import native_csharp
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        code = """
            if (Job.GetVariable<int>("NUMBER") != 1234 || Job.GetVariable<long>("signed") != -4) return 1;
            if (Job.RemoveVariable("on", false) != true || !Job.GetVariable<bool>("native")) return 1;
            if (Job.TryRemoveVariable<bool>("text", out var b) || b) return 1;
            if (Job.RemoveVariable("invalid", 77) != 77 || Job.GetVariable("missing", 12) != 12) return 1;
            return Job.GetVariable<float>("single") == 3.14f ? 2 : 1;
        """
        state = {"number":"1,234.9", "signed":"-4.8", "on":"on", "native":2,
                 "text":"2", "invalid":"invalid", "single":"3.14"}
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=folder):
            (Path(folder)/(shell.digest(code)+".cs")).write_text(code)
            self.assertEqual(native_csharp.execute({"code":code,"outputs":2}, state, folder, lambda _:None), 2)
        self.assertTrue({"on", "text", "invalid"}.isdisjoint(state))

    def test_complex_csharp_variables(self):
        import native_csharp
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        code = """
            if (Job.GetVariable<System.Drawing.Point>("shape").Y != 5) return 1;
            if (!Job.TryGetVariable<System.Drawing.Point>("lower", out var lower) || lower.X != 0) return 1;
            if (Job.GetVariable<System.Drawing.Point>("mapping").X != 7) return 1;
            if (!Job.GetVariable<int[]>("numbers").SequenceEqual(new[]{2,3})) return 1;
            if (string.Join("",Job.GetVariable<List<string>>("text")) != "abc") return 1;
            if (Job.TryGetVariable<List<int>>("bad", out _) || Job.TryGetVariable<List<int>>("nil", out _)) return 1;
            return 2;
        """
        state = {"shape":'{"X":3,"Y":5}', "lower":'{"x":9}', "mapping":{"X":7},
                 "numbers":"[2,3]", "text":"abc", "bad":"broken", "nil":"null"}
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=folder):
            (Path(folder)/(shell.digest(code)+".cs")).write_text(code)
            logs = []
            self.assertEqual(native_csharp.execute({"code":code,"outputs":2}, state, folder, logs.append), 2)
            self.assertTrue(any("Failed to convert variable 'bad' of type String" in line for line in logs))

    def test_csharp_copy_to_temp(self):
        import native_csharp
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        code = """
            if (Job.RelativeFile != null) return 1;
            var destination = Job.CopyToTemp();
            if (destination != Path.Combine(Job.TempPath, "sample.txt") || !Job.FileExists(destination)) return 1;
            if (File.ReadAllText(destination) != "first") return 1;
            File.WriteAllText(Job.WorkingFile, "second");
            if (Job.CopyToTemp(Job.WorkingFile) != destination || File.ReadAllText(destination) != "second") return 1;
            var missing = Path.Combine(Job.TempPath, "missing.mp4");
            if (Job.FileExists(missing) || Job.CopyToTemp(missing) != missing) return 1;
            try { Job.CopyToTemp(Path.Combine(Path.GetDirectoryName(Job.WorkingFile), "missing.mp4")); }
            catch (FileNotFoundException) { return 2; }
            return 1;
        """
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=folder):
            root = Path(folder).resolve()
            job = root/"job"
            job.mkdir()
            source = root/"sample.txt"
            source.write_text("first")
            (root/(shell.digest(code)+".cs")).write_text(code)
            output = native_csharp.execute({"code":code, "outputs":2}, {"temp":str(job)}, job,
                                           lambda _:None, working_file=source)
            self.assertEqual(output, 2)
            self.assertEqual((job/"sample.txt").read_text(), "second")

    def test_csharp_and_native_string_matching(self):
        import native_csharp
        from file_properties import string_matches
        for expression, value, expected in [("=clip","x=clip",True), ("pre*","xpre*y",True),
                ("*", "*", True), ("//","abc",False), ("!pre*","other",True),
                ("=YES","yes",True), ("/x.+y/","XzzY",True), ("0","False",False)]:
            self.assertEqual(string_matches(expression,value),expected)
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        code = ("""
            if (Noctiflux.Scripting.Tools.FileHelper.GetShortFileNameWithoutExtension("x.y/plain") != "") return 1;
            if (Noctiflux.Scripting.Tools.FileHelper.GetShortFileNameWithoutExtension(".hidden.txt") != ".hidden") return 1;
            if (Noctiflux.Scripting.Tools.FileHelper.GetDirectoryName(@"a/b\\clip") != "b") return 1;
            if (Noctiflux.Scripting.Tools.FileHelper.GetDirectoryName("single") != "single") return 1;
            if (Noctiflux.Scripting.Tools.FileHelper.GetSafeFileName("a/...we ird-1.mov") != "weird1.mov") return 1;
            if (Noctiflux.Scripting.Tools.FileHelper.ChangeExtension("dir.v1/movie", "mp4") != "dir.mp4") return 1;
            if (Noctiflux.Scripting.Tools.FileHelper.InsertBeforeExtension("a/movie.mp4", ".small") != Path.Combine("a","movie.small.mp4")) return 1;
            var win = ((char)92).ToString();
            if (Noctiflux.Scripting.Tools.FileHelper.Combine("C:" + win, "/media/", null, "clip") != "C:" + win + "media/" + win + "clip") return 1;
            if (Noctiflux.Scripting.Tools.FileHelper.Combine("a" + win + "b/", "/dir", "", "/") != "a" + win + "b/dir/") return 1;
            if (Noctiflux.Scripting.Tools.FileHelper.Combine("", "clip", (string[])null) != "/clip") return 1;
            if (Noctiflux.Scripting.Tools.FileHelper.GetExtension(null) != "") return 1;
            if (!Noctiflux.Scripting.Tools.FileHelper.IsUrl("HTTPS://") || Noctiflux.Scripting.Tools.FileHelper.IsUrl("ftp://x")) return 1;
            if (Job.GetSafeName("single.txt") != "/single.txt") return 1;
            if (Job.GetSafeName("dir/file") != "dir/file") return 1;
            if (Job.GetSafeName("nested//file") != "nested/file") return 1;
            if (Job.GetSafeName(@"C - folder\\clip") != "C:folder/clip") return 1;
            if (Job.RelativeFile != "") return 1;
            Noctiflux.Scripting.IJobLog scriptLogger = Log;
            var constructed = new Noctiflux.Scripting.Tools.StringHelper(_logger: scriptLogger);
            if (!constructed.Matches("=CLIP", "clip") || constructed.Matches("/nomatch/", "clip")) return 1;
            var h = Job.StringHelper;
            h.Silent = true;
            if (!h.Matches("=clip","x=clip") || !h.Matches("pre*","xpre*y") || !h.Matches("*","*")) return 1;
            if (!h.Matches("!pre*","other") || !h.Matches("=YES","yes") || !h.Matches("/x.+y/","XzzY")) return 1;
            if (h.Matches("0","False") || !h.Matches("^0",true) || h.Matches("yes",true)) return 1;
            try { h.Matches("*","abc"); } catch (ArgumentOutOfRangeException) { return 2; }
            return 1;
        """)
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=folder):
            (Path(folder)/(shell.digest(code)+".cs")).write_text(code)
            logs = []
            self.assertEqual(native_csharp.execute({"code":code, "outputs":2}, {"libraryFile.RelativePath":""}, folder, logs.append), 2)
            self.assertEqual(logs, ["Info: Match found: 'clip' equals'=CLIP'",
                                    "Info: Match found: 'clip' matches pattern 'nomatch'"])

    def test_csharp_worker_and_library_identity(self):
        import graph
        import interchange
        import native_csharp
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        agent = "6cf8129c-89cf-42c6-9d4f-bd3985d51953"
        library = "211314a4-8efc-4ef4-93e4-39b2bd1c64e2"
        code = """
            if (Job.RunnerUid == Guid.Empty) return Job.Fail("missing runner identity");
            if (Job.IsWindows != OperatingSystem.IsWindows() || Job.IsLinux != OperatingSystem.IsLinux() ||
                Job.IsMac != OperatingSystem.IsMacOS()) return Job.Fail("worker OS mismatch");
            var architecture = System.Runtime.InteropServices.RuntimeInformation.ProcessArchitecture;
            if (Job.IsArm != (architecture is System.Runtime.InteropServices.Architecture.Arm or
                                               System.Runtime.InteropServices.Architecture.Arm64) || !Job.IsDocker)
                return Job.Fail("worker architecture or Docker flag mismatch");
            if (!Job.LibraryOutput.AlwaysMove || Job.LibraryExtensions.Extensions.Single() != "mkv")
                return Job.Fail("library options missing");
            Job.LibraryOutput.OutputDestination = "/edited";
            var math = Job.MathHelper;
            if (!math.IsMathOperation(" >= 2 MiB ") || math.IsMathOperation("!=2") ||
                !math.IsTrue(">=2MiB", "2097152") || !math.IsFalse(">=2MB", 1999999d) ||
                !math.IsTrue("2><3", 3d) || !math.IsFalse("2<>3", "2") ||
                !math.IsTrue("!=2", 3d) || math.IsTrue("=0", 0.01d) ||
                math.IsTrue("!=0", 0.01d) || !math.IsTrue("2", 2.009d)) return Job.Fail("math mismatch");
            Job.StringHelper.Silent = true;
            var archive = Path.Combine(Job.TempPathHost, "check.zip");
            var missing = Job.ArchiveHelper.FileExists(archive, "input");
            if (!missing.Failed(out var reason) || reason != "Archive file not found: " + archive)
                return Job.Fail("archive error changed");
            using (var zip = System.IO.Compression.ZipFile.Open(archive, System.IO.Compression.ZipArchiveMode.Create))
                zip.CreateEntry("nested/File.TXT");
            if (!Job.ArchiveHelper.AddToArchive(archive, Job.WorkingFile).Is(true) ||
                !Job.ArchiveHelper.FileExists(archive, "NESTED/file.txt").Value ||
                Job.ArchiveHelper.GetFileCount(archive, "^nested/") != 1) return Job.Fail("archive mismatch");
            var tree = Path.Combine(Job.TempPathHost, "tree");
            Directory.CreateDirectory(Path.Combine(tree, "nested"));
            File.WriteAllText(Path.Combine(tree, "nested", "pic.JPG"), "picture");
            File.WriteAllText(Path.Combine(tree, "note.txt"), "note");
            var progress = new List<float>();
            if (!Job.ArchiveHelper.Compress(tree, archive, "^pic", true, progress.Add).Is(true) ||
                !progress.SequenceEqual(new float[]{0,0,100})) return Job.Fail("directory archive progress");
            using (var zip = System.IO.Compression.ZipFile.OpenRead(archive)) {
                var entry = zip.Entries.Single();
                using var reader = new StreamReader(entry.Open());
                if (entry.FullName != "nested/pic.JPG" || reader.ReadToEnd() != "picture") return Job.Fail("archive contents");
            }
            using (var zip = System.IO.Compression.ZipFile.Open(archive, System.IO.Compression.ZipArchiveMode.Update)) {
                zip.CreateEntry("empty-folder/");
                zip.CreateEntry("empty.txt");
            }
            var extracted = Path.Combine(Job.TempPathHost, "extracted");
            Directory.CreateDirectory(Path.Combine(extracted, "nested"));
            var picture = Path.Combine(extracted, "nested", "pic.JPG");
            File.WriteAllText(picture, "old");
            progress.Clear();
            if (!Job.ArchiveHelper.Extract(archive, extracted, progress.Add).Is(true) ||
                !progress.SequenceEqual(new float[]{50,100}) || File.ReadAllText(picture) != "picture" ||
                new FileInfo(Path.Combine(extracted, "empty.txt")).Length != 0)
                return Job.Fail("archive extraction mismatch");
            var freshDestination = Directory.CreateDirectory(Path.Combine(tree, "fresh extraction"));
            progress.Clear();
            if (!Job.ArchiveHelper.Extract(archive, freshDestination.FullName, progress.Add).Is(true) ||
                !progress.SequenceEqual(new float[]{50,100}) ||
                File.ReadAllText(Path.Combine(freshDestination.FullName, "nested", "pic.JPG")) != "picture")
                return Job.Fail("ZIP extraction into a fresh destination failed");
            if (!Job.ArchiveHelper.Compress(Job.WorkingFile, archive).Is(true) ||
                Job.ArchiveHelper.GetFileCount(archive, ".*").Value != 1) return Job.Fail("single-file archive");
            var compressedSet = Environment.GetEnvironmentVariable("NOCTIFLUX_TEST_COMPRESSED_RAR_DIR");
            if (!string.IsNullOrEmpty(compressedSet)) {
                Environment.SetEnvironmentVariable("NOCTIFLUX_UNRAR", null);
                for (int index = 1; index <= 3; index++) {
                    var volume = Path.Combine(compressedSet, $"archive.part{index}.rar");
                    var output = Directory.CreateDirectory(Path.Combine(tree, $"compressed volume {index}"));
                    progress.Clear();
                    var result = Job.ArchiveHelper.Extract(volume, output.FullName, progress.Add);
                    var bytes = File.ReadAllBytes(Path.Combine(output.FullName, "file.bin"));
                    if (index == 1) {
                        if (!result.Is(true) || !progress.SequenceEqual(new float[]{100}) ||
                            !bytes.SequenceEqual(File.ReadAllBytes(Path.Combine(compressedSet, "file.bin"))))
                            return Job.Fail("Compressed multipart RAR reconstruction mismatch");
                    } else if (result.Error != "Failed to extract RAR archive: Cannot start process because a file name has not been provided." ||
                               progress.Count != 0 || bytes.Length != 0)
                        return Job.Fail("Compressed RAR continuation mismatch");
                }
            }
            var splitVolume = Environment.GetEnvironmentVariable("NOCTIFLUX_TEST_SPLIT_RAR");
            if (!string.IsNullOrEmpty(splitVolume)) {
                int[] splitCounts = {1,1,2};
                for (int index = 0; index < splitCounts.Length; index++) {
                    var volume = Path.Combine(Path.GetDirectoryName(splitVolume), $"archive.part{index+1}.rar");
                    if (!Job.ArchiveHelper.GetFileCount(volume, "^FILE[.]BIN$").Is(splitCounts[index]))
                        return Job.Fail("RAR5 later-volume count mismatch");
                }
                for (int index = 2; index <= 3; index++) {
                    var volume = Path.Combine(Path.GetDirectoryName(splitVolume), $"archive.part{index}.rar");
                    var output = Directory.CreateDirectory(Path.Combine(tree, $"later archive {index}"));
                    Environment.SetEnvironmentVariable("NOCTIFLUX_UNRAR", null);
                    progress.Clear();
                    if (Job.ArchiveHelper.Extract(volume, output.FullName, progress.Add).Error !=
                        "Failed to extract RAR archive: Cannot start process because a file name has not been provided." ||
                        progress.Count != 0) return Job.Fail("Later volume fallback mismatch");
                    var partial = Path.Combine(output.FullName, "file.bin");
                    if (new FileInfo(partial).Length != (index == 2 ? 32767 : 8511))
                        return Job.Fail("Later volume partial size mismatch");
                    var unrar = Environment.GetEnvironmentVariable("NOCTIFLUX_TEST_UNRAR");
                    if (!string.IsNullOrEmpty(unrar)) {
                        Environment.SetEnvironmentVariable("NOCTIFLUX_UNRAR", unrar);
                        var failed = Job.ArchiveHelper.Extract(volume, output.FullName, progress.Add);
                        if (failed.Error?.Contains("replace the existing file") != true || progress.Count != 0)
                            return Job.Fail("Configured unrar overwrite result mismatch");
                    }
                }
                var splitOutput = Directory.CreateDirectory(Path.Combine(tree, "split archive"));
                progress.Clear();
                if (!Job.ArchiveHelper.Extract(splitVolume, splitOutput.FullName, progress.Add).Is(true) ||
                    !progress.SequenceEqual(new float[]{100}) ||
                    !File.ReadAllBytes(Path.Combine(splitOutput.FullName, "file.bin")).SequenceEqual(
                        File.ReadAllBytes(Path.Combine(Path.GetDirectoryName(splitVolume), "file.bin"))))
                    return Job.Fail("Multipart RAR extraction mismatch");
            }
            var legacyVolume = Environment.GetEnvironmentVariable("NOCTIFLUX_TEST_LEGACY_RAR");
            if (!string.IsNullOrEmpty(legacyVolume)) {
                var output = Directory.CreateDirectory(Path.Combine(tree, "legacy archive"));
                progress.Clear();
                if (!Job.ArchiveHelper.Extract(legacyVolume, output.FullName, progress.Add).Is(true) ||
                    progress.Count != 0 || !File.ReadAllBytes(Path.Combine(output.FullName,"file.bin")).SequenceEqual(
                        File.ReadAllBytes(Path.Combine(Path.GetDirectoryName(legacyVolume),"file.bin"))))
                    return Job.Fail("Legacy multipart RAR mismatch");
            }
            var oldFormat = Environment.GetEnvironmentVariable("NOCTIFLUX_TEST_OLD_RAR_DIR");
            if (!string.IsNullOrEmpty(oldFormat)) {
                foreach (var filename in new[]{"book.rar", "test_rar_multivolume_single_file.part1.rar"}) {
                    var output = Directory.CreateDirectory(Path.Combine(tree, filename + "-output"));
                    progress.Clear();
                    if (!Job.ArchiveHelper.Extract(Path.Combine(oldFormat, filename), output.FullName, progress.Add).Is(true) ||
                        !progress.SequenceEqual(filename == "book.rar" ? Array.Empty<float>() : new float[]{100}))
                        return Job.Fail("Older RAR volume extraction mismatch");
                    var member = File.ReadAllBytes(Path.Combine(output.FullName, "LibarchiveAddingTest.html"));
                    if (Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(member)).ToLowerInvariant() !=
                        "ee16390e87152d7dec632ae2b37566da6135966e46b5166e6f40a1c827fa61ad")
                        return Job.Fail("Older RAR member contents mismatch");
                }
            }
            var manyRar = Environment.GetEnvironmentVariable("NOCTIFLUX_TEST_MANY_RAR_DIR");
            if (!string.IsNullOrEmpty(manyRar)) {
                int[] totals = {2,2,3,2,2,3}, secondNames = {1,1,1,0,0,1};
                for (int index = 0; index < totals.Length; index++) {
                    var volume = Path.Combine(manyRar, $"test_rar_multivolume_multiple_files.part{index+1}.rar");
                    if (!Job.ArchiveHelper.GetFileCount(volume, ".*").Is(totals[index]) ||
                        !Job.ArchiveHelper.GetFileCount(volume, "2[.]HTML$").Is(secondNames[index]))
                        return Job.Fail("RAR count mismatch for " + volume);
                }
            }
            var incomplete = Environment.GetEnvironmentVariable("NOCTIFLUX_TEST_INCOMPLETE_RAR");
            if (!string.IsNullOrEmpty(incomplete)) {
                Environment.SetEnvironmentVariable("NOCTIFLUX_UNRAR", null);
                var output = Directory.CreateDirectory(Path.Combine(tree, "incomplete archive"));
                progress.Clear();
                var result = Job.ArchiveHelper.Extract(incomplete, output.FullName, progress.Add);
                if (result.Error != "Failed to extract RAR archive: Cannot start process because a file name has not been provided." ||
                    progress.Count != 0 || new FileInfo(Path.Combine(output.FullName, "file.bin")).Length != 0)
                    return Job.Fail("Incomplete multipart RAR mismatch");
            }
            var realRar = Environment.GetEnvironmentVariable("NOCTIFLUX_TEST_RAR");
            if (!string.IsNullOrEmpty(realRar)) {
                Environment.SetEnvironmentVariable("NOCTIFLUX_RAR", realRar);
                foreach (var extension in new[]{"rar", "cbr"}) {
                    var target = Path.Combine(Job.TempPathHost, "real." + extension);
                    var first = Path.Combine(tree, "note.txt");
                    var second = Path.Combine(tree, "nested", "pic.JPG");
                    if (!Job.ArchiveHelper.Compress(first, target).Is(true) ||
                        !Job.ArchiveHelper.AddToArchive(target, second).Is(true))
                        return Job.Fail("Real RAR write failed");
                    var list = new System.Diagnostics.ProcessStartInfo(realRar) {
                        RedirectStandardOutput=true, UseShellExecute=false,
                        ArgumentList={"lb", target}
                    };
                    using var process = System.Diagnostics.Process.Start(list);
                    var names = process.StandardOutput.ReadToEnd().Split(Environment.NewLine, StringSplitOptions.RemoveEmptyEntries);
                    process.WaitForExit();
                    if (process.ExitCode != 0 || !names.Select(x => Path.GetFileName(x)).Order().SequenceEqual(new[]{"note.txt","pic.JPG"}))
                        return Job.Fail("Real RAR contents mismatch");
                    if (!Job.ArchiveHelper.GetFileCount(target, "[.]JPG$").Is(1))
                        return Job.Fail("Real RAR count mismatch");
                    var unpacked = Directory.CreateDirectory(Path.Combine(tree, extension));
                    progress.Clear();
                    if (!Job.ArchiveHelper.Extract(target, unpacked.FullName, progress.Add).Is(true) ||
                        !progress.SequenceEqual(new float[]{50,100}) ||
                        Directory.GetFiles(unpacked.FullName, "pic.JPG", SearchOption.AllDirectories).Select(File.ReadAllText).Single() != "picture" ||
                        Directory.GetFiles(unpacked.FullName, "note.txt", SearchOption.AllDirectories).Select(File.ReadAllText).Single() != "note")
                        return Job.Fail("Real RAR extraction mismatch");
                    if (Job.ArchiveHelper.FileExists(target, "note.txt").Error != "End of Central Directory record could not be found.")
                        return Job.Fail("Real RAR lookup mismatch");
                }
            }
            if (!OperatingSystem.IsWindows()) {
                var isoSource = Environment.GetEnvironmentVariable("NOCTIFLUX_TEST_ISO");
                if (!string.IsNullOrEmpty(isoSource)) {
                    var isoOutput = Path.Combine(Job.TempPathHost, "ISO output");
                    progress.Clear();
                    if (!Job.ArchiveHelper.Extract(isoSource, isoOutput, progress.Add).Is(true) ||
                        progress.Count != 0 ||
                        File.ReadAllText(Path.Combine(isoOutput, "nested", "member.txt")) != "Noctiflux ISO fixture" + (char)10)
                        return Job.Fail("Real disk image extraction mismatch");
                }
                var diskImage = Path.Combine(Job.TempPathHost, "disk image.ISO");
                File.WriteAllText(diskImage, "");
                var seven = Path.Combine(Job.TempPathHost, "7zip fixture");
                File.WriteAllLines(seven, new[]{"#!/bin/sh", @"printf '%s\\n' ""$@"" > ""$2"" "});
                File.SetUnixFileMode(seven, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
                Environment.SetEnvironmentVariable("NOCTIFLUX_7ZIP", seven);
                progress.Clear();
                if (!Job.ArchiveHelper.Extract(diskImage, extracted, progress.Add).Is(true) ||
                    !File.ReadAllLines(diskImage).SequenceEqual(new[]{"x",diskImage,"-o" + extracted,"-y"}) ||
                    progress.Count != 0) return Job.Fail("Disk image extraction arguments");
                File.WriteAllLines(seven, new[]{"#!/bin/sh", "exit 2"});
                if (!Job.ArchiveHelper.Extract(diskImage, extracted).Is(false))
                    return Job.Fail("Disk image extraction exit code");
                var fixture = Path.Combine(Job.TempPathHost, "rar fixture");
                var outputPath = Path.Combine(Job.TempPathHost, "result archive.cbr");
                var sourcePath = Path.Combine(Job.TempPathHost, "source folder");
                File.WriteAllLines(fixture, new[]{"#!/bin/sh", @"printf '%s\\n' ""$1"" ""$3"" > ""$2"" "});
                File.SetUnixFileMode(fixture, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
                Environment.SetEnvironmentVariable("NOCTIFLUX_RAR", fixture);
                progress.Clear();
                var rarResult = Job.ArchiveHelper.Compress(sourcePath, outputPath, "*.txt", true, progress.Add);
                if (!rarResult.Is(true)) return Job.Fail(rarResult.Error);
                if (
                    !File.ReadAllLines(outputPath).SequenceEqual(new[]{"a", sourcePath + (char)92 + "*.txt"}) ||
                    progress.Count != 0) return Job.Fail("RAR argument mismatch " + File.ReadAllText(outputPath) + progress.Count);
                if (!Job.ArchiveHelper.AddToArchive(outputPath, sourcePath).Is(true) ||
                    !File.ReadAllLines(outputPath).SequenceEqual(new[]{"a", sourcePath}))
                    return Job.Fail("RAR add arguments mismatch");
                File.WriteAllLines(fixture, new[]{"#!/bin/sh", "echo bad >&2", "exit 4"});
                if (Job.ArchiveHelper.AddToArchive(outputPath, sourcePath).Error != "Failed to add file to RAR archive: bad" + Environment.NewLine)
                    return Job.Fail("RAR add error mismatch");
                if (Job.ArchiveHelper.Compress(sourcePath, outputPath).Error != "Failed to create RAR archive: bad" + Environment.NewLine)
                    return Job.Fail("RAR error mismatch");
            }
            var tarPath = Path.Combine(Job.TempPathHost, "tar-fixture");
            using (var file = File.Create(tarPath))
            using (var tar = new System.Formats.Tar.TarWriter(file, System.Formats.Tar.TarEntryFormat.Ustar)) {
                tar.WriteEntry(new System.Formats.Tar.UstarTarEntry(System.Formats.Tar.TarEntryType.Directory, "nested/"));
                tar.WriteEntry(Job.WorkingFile, "nested/File.TXT");
                tar.WriteEntry(Job.WorkingFile, "other.bin");
            }
            if (Job.ArchiveHelper.GetFileCount(tarPath, ".*").Value != 2 ||
                Job.ArchiveHelper.GetFileCount(tarPath, "^nested/.*txt$").Value != 1)
                return Job.Fail("tar count mismatch");
            File.WriteAllText(Path.Combine(extracted, "other.bin"), "old");
            progress.Clear();
            if (!Job.ArchiveHelper.Extract(tarPath, extracted, progress.Add).Is(true) ||
                File.ReadAllText(Path.Combine(extracted, "nested", "File.TXT")) != "sample" ||
                File.ReadAllText(Path.Combine(extracted, "other.bin")) != "sample" ||
                !progress.SequenceEqual(new float[]{50,100})) return Job.Fail("tar extraction mismatch");
            var compressedTar = tarPath + ".gz";
            using (var input = File.OpenRead(tarPath))
            using (var output = File.Create(compressedTar))
            using (var gzip = new System.IO.Compression.GZipStream(output, System.IO.Compression.CompressionMode.Compress))
                input.CopyTo(gzip);
            try {
                Job.ArchiveHelper.GetFileCount(compressedTar, ".*");
                return Job.Fail("compressed tar count unexpectedly succeeded");
            } catch (SharpCompress.Common.SharpCompressException ex) {
                if (ex is not SharpCompress.Common.ArchiveOperationException ||
                    ex.Message != "Cannot determine compressed stream type. Supported Archive Formats: Zip, Rar, Tar, GZip, 7Zip")
                    return Job.Fail("compressed tar error changed");
            }
            File.WriteAllBytes(tarPath, Convert.FromBase64String("H4sIAAAAAAAA/ytOzC3ISQUAw3YL8QYAAAA="));
            if (Job.ArchiveHelper.GetFileCount(tarPath, "^INSIDE[.]dat$").Value != 0) return Job.Fail("gzip name mismatch");
            Environment.SetEnvironmentVariable("NOCTIFLUX_UNRAR", null);
            progress.Clear();
            var unnamed = Job.ArchiveHelper.Extract(tarPath, extracted, progress.Add);
            if (unnamed.Error != "Failed to extract RAR archive: Cannot start process because a file name has not been provided." ||
                progress.Count != 0) return Job.Fail("unnamed gzip fallback mismatch");
            File.WriteAllBytes(tarPath, Convert.FromBase64String("H4sICAAAAAAA/2luc2lkZS5kYXQAK07MLchJBQDDdgvxBgAAAA=="));
            if (Job.ArchiveHelper.GetFileCount(tarPath, "^INSIDE[.]dat$").Value != 1) return Job.Fail("gzip name mismatch");
            progress.Clear();
            if (!Job.ArchiveHelper.Extract(tarPath, extracted, progress.Add).Is(true) ||
                !progress.SequenceEqual(new float[]{100}) ||
                File.ReadAllText(Path.Combine(extracted, "inside.dat")) != "sample") return Job.Fail("gzip extraction mismatch");
            foreach (var content in new[]{"", "ordinary text"}) {
                File.WriteAllText(tarPath, content);
                try {
                    Job.ArchiveHelper.GetFileCount(tarPath, ".*");
                    return Job.Fail("unrecognized input counted");
                } catch (SharpCompress.Common.ArchiveOperationException) { }
            }
            File.Delete(tarPath);
            using (System.IO.Compression.ZipFile.Open(tarPath, System.IO.Compression.ZipArchiveMode.Create)) { }
            if (!Job.ArchiveHelper.GetFileCount(tarPath, ".*").Is(0)) return Job.Fail("empty zip count");
            File.WriteAllBytes(tarPath, Convert.FromBase64String("N3q8ryccAAOsOb1xswAAAAAAAAAiAAAAAAAAAOFthwIAOZhJ/u/k7DVxA1NqreOwGHStz//GUwAAAACBMweuD8+SbmAP6+qeAQ1iA43TTEI/DnGuKISRAiIHAaRKFO9Klb/f28FyDNXsCorHG+M40ieRN5gRYQOdtGfUEdjznuSu/Mu5eRkWEAouVg0akl7rNGxNeee+2ECkHPI/Wn6ZJQFNcOpfzwEy9Tx1fp9h6ED43UpA5hq1wGXnyKvOJzdRlhmdCmb71IBYXb1v0B//noAAABcGGQEJgJoABwsBAAEjAwEBBV0AAIAADIDbCgEH1gnPAAA="));
            if (!Job.ArchiveHelper.GetFileCount(tarPath, ".*").Is(2) || !Job.ArchiveHelper.GetFileCount(tarPath, "^nested/.*txt$").Is(1)) return Job.Fail("7zip count mismatch");
            progress.Clear();
            if (!Job.ArchiveHelper.Extract(tarPath, extracted, progress.Add).Is(true) ||
                !progress.SequenceEqual(new float[]{50,100}) ||
                File.ReadAllText(Path.Combine(extracted, "nested", "File.TXT")) != "sample" + (char)10 ||
                File.ReadAllText(Path.Combine(extracted, "other.bin")) != "binary" + (char)10)
                return Job.Fail("7-Zip extraction mismatch");
            if (!Job.LogContains("Extracted: 2 File2")) return Job.Fail("archive completion log mismatch");
            var checksum = Job.CheckSumHelper;
            if (checksum.MD5("café") != "07117fe4a1ebd544965dc19573183da2") return Job.Fail("MD5 mismatch");
            if (checksum.MD5(new byte[]{0,255}) != "d07d34efac6328007ad67c7e0a985e00") return Job.Fail("MD5 mismatch");
            if (checksum.MD5File(Job.WorkingFile) != "5e8ff9bf55ba3508199d22e984129be6") return Job.Fail("MD5File mismatch");
            if (checksum.SHA1("café") != "f424452a9673918c6f09b0cdd35b20be8e6ae7d7") return Job.Fail("SHA1 mismatch");
            if (checksum.SHA1(new byte[]{0,255}) != "aa3e5dcdd77b153f2e59bd0d8794fde33cb4e486") return Job.Fail("SHA1 mismatch");
            if (checksum.SHA1File(Job.WorkingFile) != "8151325dcdbae9e0ff95f9f9658432dbedfdb209") return Job.Fail("SHA1File mismatch");
            if (checksum.SHA256("café") != "850f7dc43910ff890f8879c0ed26fe697c93a067ad93a7d50f466a7028a9bf4e") return Job.Fail("SHA256 mismatch");
            if (checksum.SHA256(new byte[]{0,255}) != "06eb7d6a69ee19e5fbdf749018d3d2abfa04bcbd1365db312eb86dc7169389b8") return Job.Fail("SHA256 mismatch");
            if (checksum.SHA256File(Job.WorkingFile) != "af2bdbe1aa9b6ec1e2ade1d694f41fc71a831d0268e9891562113d8a62add1bf") return Job.Fail("SHA256File mismatch");
            if (checksum.SHA512("café") != "0c9dac7fe613719170790f08a5f7b9f5ef876c7b57ff429074bf417969c2c54107d924daf5e706568afca4712d91da1cfdf77588d76403a845177e23e3aeb8ce") return Job.Fail("SHA512 mismatch");
            if (checksum.SHA512(new byte[]{0,255}) != "fb9c0429487655082fe197f64eb8f045a706a4a5de8817478ee3ab47e208c27fd87502458026613794e69b0d1b3fc6916456754bd08088422144503682db5986") return Job.Fail("SHA512 mismatch");
            if (checksum.SHA512File(Job.WorkingFile) != "39a5e04aaff7455d9850c605364f514c11324ce64016960d23d5dc57d3ffd8f49a739468ab8049bf18eef820cdb1ad6c9015f838556bc7fad4138b23fdf986c7") return Job.Fail("SHA512File mismatch");
            if (!Job.IsRemote) return Job.Fail("remote source not reported");
            Job.IsRemote = Job.IsDocker = false;
            Job.IsWindows = Job.IsLinux = Job.IsMac = true;
            Job.IsArm = !Job.IsArm;
            Vars["updatedArm"] = Job.IsArm;
            Job.SetParameter("Duration", 2L);
            Job.SetParameter("Duration", 3L);
            Job.SetMetadata(new() { ["size"] = 1L });
            if (Job.Metadata != null) return Job.Fail("unexpected current metadata");
            Job.SetMetadata(new() { ["size"] = 2 });
            Job.SetMetadata(new() { ["size"] = 3 });
            Job.SetProperty("Processing stage", "révision");
            Vars["smallTicks"] = 1L;
            Vars["nested"] = new Dictionary<string,object> { ["a/b~c"] = new object[]{2f,2d,1L} };
            Vars["singleValue"] = 2f;
            Vars["doubleValue"] = 2d;
            Vars["firstElapsed"] = Job.ReplaceVariables("{time.processing}");
            if (!DateTime.TryParse(Job.ReplaceVariables("{time.now}"), out _)) return Job.Fail("missing clock");
            Vars["initialRunner"] = Job.RunnerUid.ToString();
            File.WriteAllText(Path.Combine(Job.TempPathHost, "host-file"), File.ReadAllText(Job.WorkingFile));
            ObjectReference agent = Job.Agent;
            Log.Raw("Warning: marker from raw");
            Vars["firstLog"] = "[INFO] -> " + agent.Uid;
            Log.Info($"{agent.Uid}|{agent}|{Job.Library.Uid}|{Job.Library.Name}|{Job.LibraryPath}");
            Job.Agent.Name = "renamed worker";
            Job.Library = new ObjectReference {Uid=Job.Agent.Uid, Name="alternate"};
            Job.LibraryPath = "/alternate";
            return 1;
        """
        read_back = """
            if (!Job.StringHelper.Silent) return Job.Fail("helper logging was reset");
            if (Job.GetParameter<long>("Duration") != 3L || Job.GetParameter<string>("duration") != "")
                return Job.Fail("flow parameters changed");
            if (Job.IsRemote || Job.IsDocker || !Job.IsWindows || !Job.IsLinux || !Job.IsMac ||
                Job.IsArm != (bool)Vars["updatedArm"]) return Job.Fail("worker flags reset");
            if (Job.GetProperty("Processing stage") != "révision") return Job.Fail("property missing");
            if (Job.OriginalMetadata["size"] is not long original || original != 1 ||
                !Equals(Job.Metadata["size"], 3)) return Job.Fail("metadata changed");
            if (Job.LibraryOutput.OutputDestination != "/edited") return Job.Fail("library output changed");
            Job.SetProperty("Processing stage", null);
            if (!Job.LogContains("Warning: marker from raw") || Job.LogContains("[WARN] -> marker from raw")) return Job.Fail("raw entry changed");
            if (!Job.LogContains("[INFO] -> Is from library: alternate") ||
                !Job.LogContains((string)Vars["firstLog"])) return Job.Fail("earlier log missing");
            var numbers = (object[])((Dictionary<string,object>)Vars["nested"])["a/b~c"];
            if (numbers[0] is not float || numbers[1] is not double || numbers[2] is not long) return Job.Fail("nested type changed");
            if (Vars["singleValue"] is not float || Vars["doubleValue"] is not double) return Job.Fail("floating type changed");
            if (Vars["smallTicks"] is not long || Job.ReplaceVariables("{smallTicks|fffffff}") != "0000001")
                return Job.Fail("integer type changed");
            if (!TimeSpan.TryParse(Job.ReplaceVariables("{time.processing_seconds}"), out var elapsed) ||
                elapsed <= TimeSpan.Parse((string)Vars["firstElapsed"])) return Job.Fail("elapsed time reset");
            if ((string)Vars["initialRunner"] != Job.RunnerUid.ToString()) return Job.Fail("runner changed");
            if (Job.TempPathHost != Path.Combine(Environment.GetEnvironmentVariable("TempPathHost"), "Runner-" + Job.RunnerUid)) return Job.Fail("host path");
            if (File.ReadAllText(Path.Combine(Job.TempPathHost, "host-file")) != "sample") return Job.Fail("host file");
            Log.Info($"{Job.Agent}|{Job.Library}|{Job.LibraryPath}");
            return 1;
        """
        plan = {"start":"rename", "nodes":[
            {"id":"rename", "set":"AgentName", "value":"changed", "next":"function"},
            {"id":"function", "native":interchange.CSHARP, "model":{"code":code, "outputs":1}, "ports":{"1":"library"}},
            {"id":"library","native":interchange.LIBRARY,"model":{"library":{"id":agent}},
             "ports":{"1":"read","2":"fail"}},
            {"id":"read","native":interchange.CSHARP,"model":{"code":read_back,"outputs":1},"ports":{"1":None}},
            {"id":"fail","fail":"library reference was lost"}]}
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=folder,
                                                                  NOCTIFLUX_AGENT_UID=agent, DOTNET_RUNNING_IN_CONTAINER="true", TempPathHost=folder):
            (Path(folder)/(shell.digest(code)+".cs")).write_text(code)
            (Path(folder)/(shell.digest(read_back)+".cs")).write_text(read_back)
            job = Path(folder)/"job"
            job.mkdir()
            src = job/"input"
            src.write_text("sample")
            logs = []
            import sqlite3
            import json
            import io
            import time
            import remote
            from types import SimpleNamespace
            records = sqlite3.connect(":memory:")
            self.addCleanup(records.close)
            records.execute("CREATE TABLE jobs(id, status, stage, flow, name)")
            remote.setup(records)
            remote.file_properties.setup(records)
            records.execute("INSERT INTO leases VALUES(?,?,?,?)", ("job", "fixture", time.time()+120, "worker A"))
            records.commit()
            def property_request(action, name, value):
                body = json.dumps(dict(action=action, name=name, value=value)).encode()
                request = SimpleNamespace(path="/node/property", rfile=io.BytesIO(body),
                                          headers={"Authorization":"Bearer test-token", "X-Lease":"fixture",
                                                   "Content-Length":str(len(body))},
                                          reply=lambda data: json.loads(json.dumps(data)), send_error=self.fail)
                with patch.dict(os.environ, NOCTIFLUX_NODE_TOKEN="test-token"):
                    return remote.handle(request, records, Path(folder), "")
            list(graph.iterate(plan, lambda:"sample.txt", lambda:src, remote_input=True, agent_name="worker A", library_uid=library,
                               library_context={"library.name":"Films","library.path":"/media",
                                                "LibraryOutput":{"AlwaysMove":True},
                                                "LibraryExtensions":{"Extensions":["mkv"]}}, properties=property_request,
                               on_log=lambda key, msg: logs.append(msg)))
            self.assertEqual(property_request("list-properties", None, None), {})
            self.assertEqual((job/"host-file").read_text(), "sample")
            self.assertEqual(list(Path(folder).glob("Runner-*")), [])
            self.assertIn("Info: Is from library: alternate", logs)
            self.assertIn("Info: renamed worker|alternate|/alternate", logs)
            self.assertIn(f"Info: {agent}|worker A|{library}|Films|/media", logs)

    def test_csharp_detects_native_thumbnail(self):
        import base64
        import graph
        import interchange
        import native_csharp
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        before = 'return Job.HasThumbnailBeenSet() ? Job.Fail("unexpected thumbnail") : 1;'
        after = 'return Job.HasThumbnailBeenSet() ? 1 : Job.Fail("missing thumbnail");'
        plan = {"start":"before", "nodes":[
            {"id":"before","native":interchange.CSHARP,"model":{"code":before,"outputs":1},"ports":{"1":"thumb"}},
            {"id":"thumb","native":interchange.SET_THUMBNAIL,"model":{},"ports":{"1":"after"}},
            {"id":"after","native":interchange.CSHARP,"model":{"code":after,"outputs":1},"ports":{"1":None}}]}
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=folder):
            for code in (before, after):
                (Path(folder)/(shell.digest(code)+".cs")).write_text(code)
            source = Path(folder)/"input"
            source.write_bytes(base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="))
            list(graph.iterate(plan, lambda:"pixel.gif", lambda:source))
            create = 'Job.LogImage(Job.WorkingFile); Job.LogImage("absent"); Job.SetThumbnail(Job.WorkingFile); return Job.HasThumbnailBeenSet() ? 1 : Job.Fail("conversion failed");'
            (Path(folder)/(shell.digest(create)+".cs")).write_text(create)
            plan["nodes"][0]["model"]["code"] = create
            plan["nodes"][1]["model"]["if_not_set"] = True
            previews = []
            def store(action, name, value):
                if action == "set-thumbnail":
                    previews.append(base64.b64decode(value))
            logs = []
            list(graph.iterate(plan, lambda:"pixel.gif", lambda:source, properties=store, on_log=lambda _,msg: logs.append(msg)))
            images = [msg for msg in logs if msg.startswith("data:image/jpeg;base64,")]
            self.assertEqual(len(images), 1)
            self.assertTrue(images[0].endswith(":640x480"))
            self.assertTrue(base64.b64decode(images[0].split(",")[1].split(":")[0]).startswith(bytes.fromhex("ffd8")))
            self.assertEqual(len(previews), 1)
            self.assertEqual(previews[0][8:12], b"WEBP")

    def test_csharp_structured_logger(self):
        import native_csharp
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        code = ("""
            Noctiflux.Scripting.IJobLog logger = Job.Log;
            logger.Raw("untagged");
            logger.Section("abc", "body", Noctiflux.Scripting.LogType.Warning);
            logger.Section("skip", " ");
            return logger.GetTail() == "" ? 1 : 2;
        """)
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=folder):
            (Path(folder)/(shell.digest(code)+".cs")).write_text(code)
            logs = []
            self.assertEqual(native_csharp.execute({"code":code,"outputs":2}, {}, folder, logs.append), 1)
            self.assertEqual(logs, ["untagged", "Warning: "+os.linesep + "-"*57 + " abc " + "-"*58
                                    + os.linesep + "body" + os.linesep + "-"*120])

    def test_csharp_log_table_matches_reference(self):
        import native_csharp
        if not native_csharp.sdk():
            self.skipTest("Requires .NET 10 SDK")
        code = ("""
            var rows = new[]{new {Name="A",Count=2},new {Name=(string)null,Count=12000}};
            Noctiflux.Scripting.IJobLog logger = Job.Log;
            logger.Table(rows,"Title");
            Log.Table(rows," ",new[]{"Count","name","bad","Count"});
            Log.Table(rows,null,new[]{"bad"});
            Log.Table(rows.Take(0));
            return 1;
        """)
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=folder):
            (Path(folder)/(shell.digest(code)+".cs")).write_text(code)
            logs = []
            self.assertEqual(native_csharp.execute({"code":code,"outputs":1}, {}, folder, logs.append), 1)
            self.assertEqual(logs, [
                "Info: \nTitle\n| Name | Count |\n|------|-------|\n| A    | 2     |\n|      | 12000 |\n\n",
                "Info: \n| Count | Count |\n|-------|-------|\n| 2     | 2     |\n| 12000 | 12000 |\n\n",
                "Info: \nNo properties to display.\n", "Info: \n| Name | Count |\n|------|-------|\n\n",
            ])

    def test_installed_bytes_and_branches(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=temp):
            path = Path(temp)/'input'
            path.write_text('hello')
            code='[[ -s "{file.path}" && "{marker}" == "hello" ]] && exit 2\nexit 0'
            model={"code":code,"outputs":2}
            installed=Path(temp)/(shell.digest(code)+'.sh')
            self.assertFalse(shell.supported_model(model))
            installed.write_text(code)
            self.assertEqual(shell.evaluate(model,path,path,{"marker":"hello"}),2)
            self.assertEqual(shell.evaluate(model,path,path,{"marker":"other"}),0)
            self.assertEqual(shell.evaluate(model,path,path,{"marker":'$(touch injected)'}),0)
            self.assertFalse((path.parent/'injected').exists())
            with self.assertRaisesRegex(ValueError,'exited 2'):
                shell.evaluate({**model,"outputs":1},path,path,{"marker":"hello"})
            installed.write_text('different')
            self.assertFalse(shell.supported_model(model))

    @unittest.skipUnless(os.name == "posix", "Bash requires a POSIX worker")
    def test_shell_handoff_uses_last_reported_file_and_preserves_the_snapshot(self):
        import interchange
        import runner

        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=temporary):
            root = Path(temporary).resolve()
            for scenario in ("selected", "missing", "zero", "intermediate"):
                with self.subTest(scenario=scenario):
                    job = root / scenario
                    job.mkdir()
                    original = job / "input"
                    original.write_text("queued bytes")
                    selected = "missing.txt" if scenario == "missing" else "renamed file.txt"
                    port = 0 if scenario == "zero" else 2
                    code = ("printf '%s\\n' '{marker|upper}'\n"
                            "printf 'ignored first choice' > first.txt\n"
                            'Job_SetWorkingFile "$PWD/first.txt"\n'
                            'if [[ "{mode}" != "missing" ]]; then mv "{file.path}" "$PWD/renamed file.txt"; fi\n'
                            f'Job_SetWorkingFile "$PWD/{selected}"\n'
                            f"exit {port}\n")
                    (root/(shell.digest(code)+".sh")).write_text(code)
                    model = {"code": code, "outputs": 2}
                    steps = {"start": "shell", "nodes": [
                        {"id": "shell", "native": interchange.SHELL, "model": model,
                         "ports": {"1": None, "2": "verify"}},
                        {"id": "verify", "native": interchange.LOG, "model": {"message": "Working {file.name}", "log_type": 2},
                         "ports": {"1": None}},
                    ]}
                    if scenario == "intermediate":
                        steps["nodes"].insert(0, {"id": "prepare", "op": "Copy file", "next": "shell"})
                        steps["start"] = "prepare"
                    messages = []
                    outcome = runner.run_with_outcome(
                        steps, "Original name.txt", job, "Original name.txt", lambda *_: None,
                        library_context={"globalVariables": {"mode": scenario, "marker": 'original $(printf injection)'}},
                        on_log=lambda _, line: messages.append(line))
                    expected = "Original name.txt" if scenario == "missing" else "renamed file.txt"
                    self.assertEqual(outcome.name, expected)
                    self.assertEqual((job/"output").read_text(), "queued bytes")
                    self.assertEqual(original.read_text(), "queued bytes")
                    self.assertIn("Info: ORIGINAL $(PRINTF INJECTION)", messages)
                    self.assertFalse(list(job.glob(".script-input-*")))
                    self.assertEqual(any(line.startswith("Info: Working ") for line in messages), port != 0)
                    self.assertEqual(any("file not found" in line for line in messages), scenario == "missing")
