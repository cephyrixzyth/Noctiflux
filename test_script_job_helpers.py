import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import native_javascript


class Target(BaseHTTPRequestHandler):
    def do_POST(self):
        sent = self.rfile.read(int(self.headers["Content-Length"]))
        body = b'{"got":' + sent + b"}"
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class JobHelperTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(os.path.realpath(folder.name))
        self.library = self.root / "library"
        self.work = self.root / "work"
        self.outside = self.root / "outside"
        for made in (self.library, self.work, self.outside):
            made.mkdir()
        self.source = self.work / "sample.txt"
        self.source.write_text("sample")
        (self.outside / "secret.txt").write_text("secret")

    def run_code(self, code, variables=None):
        lines = []
        fields = {"file.path": str(self.source), "library.path": str(self.library), **(variables or {})}
        result = native_javascript.run_flow_code(code, fields, str(self.source), str(self.source), lines.append)
        return result, lines

    def test_files_reach_the_library_and_the_working_folder(self):
        result, _ = self.run_code(
            "files.write_text(vars.get('library.path') + '/note.txt', 'kept');"
            "files.make_folder(vars.get('library.path') + '/sub');"
            "files.copy(job.working_file, vars.get('library.path') + '/sub/copy.txt');"
            "files.write_bytes('made.bin', new Uint8Array([1, 2, 250]));"
            "return [files.read_text(vars.get('library.path') + '/note.txt'), files.exists('made.bin'),"
            " Array.from(files.read_bytes('made.bin')).join(','),"
            " files.list(vars.get('library.path'), {recursive: true}).map(item => item.name).join(',')].join('|');")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["value"], "kept|true|1,2,250|note.txt,sub,copy.txt")
        # A relative path belongs to the job's working folder.
        self.assertEqual((self.work / "made.bin").read_bytes(), bytes([1, 2, 250]))
        self.assertEqual((self.library / "sub" / "copy.txt").read_text(), "sample")

    def test_files_refuse_paths_outside_both_folders(self):
        os.symlink(self.outside, self.library / "link")
        secret = str(self.outside / "secret.txt")
        code = """
            const refused = [];
            for (const attempt of [
                () => files.read_text(SECRET),
                () => files.write_text(SECRET, 'changed'),
                () => files.read_text(vars.get('library.path') + '/link/secret.txt'),
                () => files.read_text(vars.get('library.path') + '/../outside/secret.txt'),
                () => files.remove(vars.get('library.path'), {recursive: true}),
                () => files.copy(job.working_file, SECRET, {overwrite: true})
            ]) { try { attempt(); refused.push('allowed'); } catch (error) { refused.push('refused'); } }
            return refused.join(',');
        """.replace("SECRET", repr(secret))
        result, _ = self.run_code(code)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["value"], ",".join(["refused"] * 6))
        self.assertEqual((self.outside / "secret.txt").read_text(), "secret")
        self.assertTrue(self.library.is_dir())

    def test_a_link_is_moved_or_removed_without_touching_its_target(self):
        kept = self.library / "kept.txt"
        kept.write_text("kept")
        os.symlink(kept, self.library / "one")
        os.symlink(kept, self.library / "two")
        os.symlink(self.library, self.library / "home")
        result, _ = self.run_code("""
            const root = vars.get('library.path');
            files.move(root + '/one', root + '/moved');
            const removed = files.remove(root + '/two');
            try { files.remove(root + '/home', {recursive: true}); return 'allowed'; }
            catch (error) { return String(removed); }
        """)
        self.assertEqual(result["value"], "true", result)
        self.assertEqual(kept.read_text(), "kept")
        self.assertTrue((self.library / "moved").is_symlink())
        self.assertFalse((self.library / "one").is_symlink() or (self.library / "two").is_symlink())
        self.assertTrue((self.library / "home").is_symlink())

    def test_files_without_a_library_keep_to_the_working_folder(self):
        result, _ = self.run_code(
            "files.write_text('here.txt', 'ok');"
            "try { files.read_text(" + repr(str(self.library)) + " + '/x'); return 'allowed'; }"
            "catch (error) { return files.read_text('here.txt'); }", {"library.path": None})
        self.assertEqual(result["value"], "ok")

    def test_files_reach_the_other_enabled_libraries_the_server_names(self):
        import file_properties

        other = self.root / "other"
        other.mkdir()
        asked = []

        def properties(action, name, value):
            asked.append(action)
            return [str(self.library), str(other)] if action == file_properties.SCRIPT_LIBRARIES else None

        code = ("files.write_text(%r, 'a'); files.write_text(%r, 'b');"
                "try { files.read_text(%r); return 'allowed'; } catch (error) { return 'refused'; }"
                % (str(other / "one.txt"), str(other / "two.txt"), str(self.outside / "secret.txt")))
        result, _ = self.run_code(code, {file_properties.ACCESS: properties})
        self.assertEqual(result["value"], "refused")
        self.assertEqual((other / "two.txt").read_text(), "b")
        self.assertEqual(asked.count(file_properties.SCRIPT_LIBRARIES), 1)

    def test_library_folders_follow_the_worker_path_mappings(self):
        import script_files

        with patch.dict(os.environ, {"NOCTIFLUX_NATIVE_PATH_MAP": '{"/srv/media": "/mnt/media"}'}):
            self.assertEqual(script_files.on_this_worker(["/srv/media/films", "/srv/other", 7]),
                             ["/mnt/media/films", "/srv/other"])

    def test_http_calls_a_host_the_outbound_guard_allows(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Target)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        code = ("const answer = http.post('http://127.0.0.1:%d/hook', {body: {n: 1}});"
                "return [answer.status, answer.ok, answer.json().got.n, answer.headers['content-type']].join('|');"
                % server.server_port)
        with patch.dict(os.environ, {"NOCTIFLUX_OUTBOUND_ALLOW": "127.0.0.0/8"}):
            result, _ = self.run_code(code)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["value"], "201|true|1|application/json")

    def test_http_is_stopped_by_the_outbound_guard(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Target)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        code = ("try { http.post('http://127.0.0.1:%d/hook', {body: {n: 1}}); return 'allowed'; }"
                "catch (error) { return 'refused'; }" % server.server_port)
        with patch.dict(os.environ, {"NOCTIFLUX_OUTBOUND": "public", "NOCTIFLUX_OUTBOUND_ALLOW": ""}):
            result, _ = self.run_code(code)
        self.assertEqual(result["value"], "refused")
        with patch.dict(os.environ, {"NOCTIFLUX_OUTBOUND": "local", "NOCTIFLUX_OUTBOUND_ALLOW": ""}):
            result, _ = self.run_code(code)
        self.assertEqual(result["value"], "allowed")

if __name__ == "__main__":
    unittest.main()
