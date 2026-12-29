"""Shared links as a visitor sees them, over HTTP."""
import app
import explore
import forms_security
import json
import libraries
import re
import shared_links
import shutil
import subprocess
import time
import unittest
from test_access_tools import Desk

ADMIN = ("owner", "admin"), "127.0.0.1"


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required")
class SharedLinkTests(Desk):
    def setUp(self):
        super().setUp()
        root = self.media / "photos"
        root.mkdir()
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=2400x1600", "-frames:v", "1", "-metadata", "comment=secret place", str(root / "<b>one.png")], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=1", str(root / "song.wav")], check=True)
        (root / "page.html").write_text("<script>alert(1)</script>")
        with self.con:
            flow = self.con.execute("SELECT id FROM flows").fetchone()[0]
            libraries.create(self.con, {"name": "Photos", "path": str(root), "flow": flow, "enabled": False})
        self.root, self.library = root, self.con.execute("SELECT id FROM libraries WHERE name='Photos'").fetchone()[0]
        explore.act(self.con, app.DATA, None, {"action": "configure", "libraries": [self.library], "texts": False, "alike": False}, *ADMIN)
        explore.scan(app.db, app.DATA)

    def share(self, **values):
        answer = shared_links.act(self.con, {"action": "create", "name": "Trip <1>", "search": {"text": "", "libraries": [self.library]}, **values}, *ADMIN)
        return answer["path"]

    def items(self, path, **more):
        code, _, page = self.ask("GET", path, **more)
        self.assertEqual(code, 200)
        return {name: view for view, name in re.findall(r'href="[^"]*/view/(\d+)">.*?<span>(.*?)<small', page)}

    def fetch(self, path, headers=None):
        from http.client import HTTPConnection
        from contextlib import closing

        with closing(HTTPConnection("127.0.0.1", self.port, timeout=30)) as con:
            con.request("GET", path, headers={"Host": f"localhost:{self.port}", **(headers or {})})
            answer = con.getresponse()
            return answer.status, answer.headers, answer.read()

    def test_pictures_only(self):
        path = self.share()
        items = self.items(path)
        self.assertEqual(list(items), ["&lt;b&gt;one.png"])
        id_ = items["&lt;b&gt;one.png"]
        self.assertNotIn("Trip <1>", self.ask("GET", path)[2])
        code, headers, raw = self.fetch(f"{path}/large/{id_}")
        self.assertEqual((code, headers["Content-Type"], raw[:2], b"secret" in raw), (200, "image/jpeg", b"\xff\xd8", False))
        from PIL import Image
        import io
        self.assertEqual(Image.open(io.BytesIO(raw)).size, (1920, 1280))
        self.assertEqual(self.fetch(f"{path}/small/{id_}")[0], 200)
        self.assertEqual(self.ask("GET", f"{path}/view/{id_}")[0], 200)
        self.assertNotIn("Download", self.ask("GET", f"{path}/view/{id_}")[2])
        for wrong in (f"file/{id_}", "small/999", "large/../../x", "view/" + str(int(id_) + 1), "view/-1", "other/1"):
            self.assertEqual(self.fetch(f"{path}/{wrong}")[0], 404, wrong)

    def test_originals(self):
        path = self.share(originals=True)
        items = self.items(path)
        self.assertEqual(set(items), {"&lt;b&gt;one.png", "song.wav", "page.html"})
        source = (self.root / "song.wav").read_bytes()
        address = f"{path}/file/{items['song.wav']}"
        code, headers, raw = self.fetch(address)
        self.assertEqual((code, headers["Content-Type"], raw), (200, "audio/wav", source))
        for given, piece in (("bytes=10-19", source[10:20]), ("bytes=-5", source[-5:]), ("bytes=100-", source[100:])):
            code, headers, raw = self.fetch(address, {"Range": given})
            self.assertEqual((code, raw), (206, piece), given)
        self.assertEqual(self.fetch(address, {"Range": "bytes=99999999-"})[0], 416)
        code, headers, _ = self.fetch(f"{path}/file/{items['page.html']}")
        self.assertEqual((headers["Content-Type"], headers["Content-Disposition"][:10]), ("application/octet-stream", "attachment"))
        # A link inside the library that leads out of it is not followed.
        (self.root / "song.wav").unlink()
        (self.root / "song.wav").symlink_to("/etc/passwd")
        self.assertEqual(self.fetch(address)[0], 404)

    def test_password(self):
        path, other = self.share(password="open sesame"), self.share(password="something")
        code, _, page = self.ask("GET", path)
        self.assertIn('type="password"', page)
        self.assertNotIn("Trip", page)
        id_ = self.items(self.share()).popitem()[1]
        self.assertEqual(self.fetch(f"{path}/large/{id_}")[0], 403)
        self.assertEqual(self.ask("POST", path, "password=wrong")[0], 401)
        code, headers, _ = self.ask("POST", path, "password=open+sesame")
        cookie = headers["Set-Cookie"].partition(";")[0]
        self.assertEqual((code, headers["Location"]), (303, path))
        self.assertEqual(len(self.items(path, cookie=cookie)), 1)
        self.assertIn('type="password"', self.ask("GET", other, cookie=cookie)[2])
        self.assertIn('type="password"', self.ask("GET", path, cookie=cookie[:-1] + ("0" if cookie[-1] != "0" else "1"))[2])
        for _ in range(forms_security.settings(self.con)["maxAttempts"]):
            self.ask("POST", path, "password=wrong")
        self.con.rollback()
        self.assertEqual(self.ask("POST", path, "password=open+sesame")[0], 429)
        self.assertNotIn("sesame", json.dumps(shared_links.details(self.con)))

    def test_ends(self):
        path = self.share(days=1)
        self.assertEqual(self.ask("GET", path)[0], 200)
        with self.con:
            document = json.loads(self.con.execute("SELECT document FROM shared_links").fetchone()[0])
            self.con.execute("UPDATE shared_links SET document=?", (json.dumps(document | {"ends": time.time() - 1}),))
        self.assertEqual(self.ask("GET", path)[0], 404)
        path = self.share()
        with self.con:
            self.con.execute("DELETE FROM libraries WHERE id=?", (self.library,))
        self.assertEqual(self.items(path), {})
        shared_links.act(self.con, {"action": "remove", "token": path.rpartition("/")[2]}, *ADMIN)
        self.assertEqual(self.ask("GET", path)[0], 404)
        self.assertEqual((self.ask("GET", "/shared-links")[0], self.ask("GET", "/shared/x")[0], shared_links.redacted(path + "/view/1")), (401, 404, "/shared/[redacted]/view/1"))
        for wrong in ({"name": ""}, {"password": "abc"}, {"days": 0}, {"search": {"libraries": [99]}}, {"originals": 1}):
            with self.subTest(wrong), self.assertRaises(ValueError):
                self.share(**wrong)


del Desk

if __name__ == "__main__":
    unittest.main()
