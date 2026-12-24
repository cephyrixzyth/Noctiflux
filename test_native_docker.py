import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import native_docker as docker
from interchange import native_outputs


class DockerExecuteTests(unittest.TestCase):
    def test_a_very_long_output_is_read_at_both_ends(self):
        with tempfile.TemporaryFile() as file, patch.object(docker, "OUTPUT_EDGE", 4):
            file.write(b"headmiddletail")
            self.assertEqual(docker.saved_output(file), "head\ntail")

    def test_default_model_reaches_the_same_error_as_explicit_empty_fields(self):
        with tempfile.TemporaryDirectory() as folder:
            cli = Path(folder) / "docker"
            cli.write_text("#!/bin/sh\nexit 125\n")
            cli.chmod(0o700)
            for model in ({}, {"image": None, "command": None}, {"image": "", "command": ""}):
                with self.subTest(model=model), patch.dict(os.environ, NOCTIFLUX_DOCKER_CLI=str(cli)):
                    self.assertEqual(native_outputs(docker.KIND, model), 1)
                    with self.assertRaisesRegex(ValueError, "Invalid exit code received: 125"):
                        docker.execute(model, {}, folder, lambda _: None)
        self.assertIsNone(native_outputs(docker.KIND, {"image": False, "command": ""}))
        self.assertIsNone(native_outputs(docker.KIND, {"image": "example", "command": ["test"]}))

    def test_worker_arguments_and_stderr_route(self):
        with tempfile.TemporaryDirectory() as folder:
            cli = Path(folder) / "docker"
            cli.write_text("#!/usr/bin/env python3\nimport json, sys\nfrom pathlib import Path\n"
                           "Path(__file__).with_suffix('.json').write_text(json.dumps(sys.argv[1:]))\n"
                           "print('finished',file=sys.stderr)\nsys.exit(7)\n")
            cli.chmod(0o700)
            model = {"image": "{image}", "command": 'tool "{file.path}"',
                     "volumes": [{"Key": " /host ", "Value": " /input "}],
                     "additional_outputs": ["other", "finished"]}
            variables = {"image": "example", "file.path": folder + "/a b"}
            self.assertEqual(native_outputs(docker.KIND, model), 3)
            with patch.dict(os.environ, NOCTIFLUX_DOCKER_CLI=str(cli)):
                self.assertEqual(docker.execute(model, variables, folder, lambda _: None), 3)
                model["additional_outputs"] = []
                with self.assertRaisesRegex(ValueError, "Invalid exit code received: 7"):
                    docker.execute(model, variables, folder, lambda _: None)
            self.assertEqual(json.loads(cli.with_suffix(".json").read_text()), [
                "run", "--rm", "-v", "/host:/input", "-v", folder + ":/temp",
                "example", "tool", "/temp/a b",
            ])

    def test_host_temp_mount_reaches_worker_files(self):
        from uuid import uuid4
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worker_root = root / "worker"
            worker_root.mkdir()
            host_root = root / "host"
            host_root.symlink_to(worker_root, target_is_directory=True)
            job = worker_root / "job"
            job.mkdir()
            (job / "input").write_bytes(b"original")
            cli = root / "docker"
            cli.write_text("#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n"
                           "mount = Path(sys.argv[4].removesuffix(':/temp'))\n"
                           "(mount/'output').write_bytes((mount/'input').read_bytes())\n")
            cli.chmod(0o700)
            uid = uuid4()
            model = {"image":"example", "command":"copy"}
            with patch.dict(os.environ, NOCTIFLUX_DOCKER_CLI=str(cli), TempPathHost=str(host_root)):
                self.assertEqual(docker.execute(model, {}, job, lambda _:None, runner_uid=uid), 1)
            self.assertEqual((job/"output").read_bytes(), b"original")
            self.assertFalse((worker_root/("Runner-"+str(uid))).is_symlink())

    def test_command_tokenization(self):
        self.assertEqual(docker.split_command('a "" b"c d"e x\ty'), ["a", "bc de", "x\ty"])

    def test_manual_download_mounts_selected_step_from_the_worker_workspace(self):
        from types import SimpleNamespace
        from uuid import uuid4

        with tempfile.TemporaryDirectory() as directory:
            worker = Path(directory).resolve() / "worker"
            workspace = worker / "job"
            download = workspace / "download"
            download.mkdir(parents=True)
            filename = "manual input.txt"
            (download / filename).write_bytes(b"verified original")
            selected = workspace / "step-selected"
            selected.write_bytes(b"working snapshot")
            host = worker.with_name("host")
            host.symlink_to(worker, target_is_directory=True)

            def run(command, **kwargs):
                alias = host / ("Runner-" + str(uid))
                self.assertEqual(command[1:], [
                    "run", "--rm", "-v", str(alias / "download") + ":/temp",
                    "-v", str(alias / selected.name) + ":/temp/" + filename,
                    "example", "tool", "/temp/" + filename, "/source/" + filename, "/temp",
                ])
                self.assertEqual((alias / selected.name).read_bytes(), b"working snapshot")
                self.assertEqual((alias / "download" / filename).read_bytes(), b"verified original")
                return SimpleNamespace(stdout="", stderr="", returncode=0)

            uid = uuid4()
            model = {"image":"example", "command":'tool "{file.path}" "{file.original.path}" "{folder.path}"'}
            variables = {"file.original.path":"/source/" + filename}
            with (patch.dict(os.environ, NOCTIFLUX_DOCKER_CLI="/fixture/docker", TempPathHost=str(host)),
                  patch.object(docker.subprocess, "run", side_effect=run)):
                self.assertEqual(docker.execute(model, variables, download, lambda _: None, runner_uid=uid,
                                               workspace=workspace, working=selected, filename=filename), 1)
            self.assertFalse(os.path.lexists(worker / ("Runner-" + str(uid))))
