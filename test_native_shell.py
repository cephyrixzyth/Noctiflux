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
