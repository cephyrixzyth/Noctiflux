"""The Dashboard page's figures and the guided library setup."""
import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import app
import console_permissions
import library_setup
from test_desk_security import DeskCase


class DashboardTests(DeskCase):
    def add(self, key, status, finished="", before=None, after=None):
        with closing(app.db()) as con, con:
            con.execute("INSERT INTO jobs VALUES(?,?,'Copy file','[]','Queued','','')", (key, key + ".mkv"))
            con.execute("UPDATE jobs SET status=? WHERE id=?", (status, key))
            con.execute("UPDATE report_jobs SET finished=datetime('now',?),input_bytes=?,output_bytes=? WHERE job=?",
                        (finished, before, after, key))

    def desk(self, query="?jobs=view&dashboard=1", cookie=""):
        status, _, body = self.call("GET", "/api" + query, cookie=cookie)
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_the_figures_describe_the_queue(self):
        self.add("small", "Complete", "-1 minutes", 1000, 400)
        self.add("older", "Complete", "-3 days", 500, 500)
        self.add("ancient", "Complete", "-40 days", 100, 100)
        self.add("broken", "Failed", "-2 minutes")
        self.add("stopped", "Cancelled", "-2 minutes")
        self.add("waiting", "Queued")
        self.serve()
        desk = self.desk()
        view = desk["dashboard"]
        self.assertEqual(view["counts"], {"0": 1, "1": 3, "4": 2})
        self.assertEqual(view["cancelled"], 1)
        self.assertEqual([job["id"] for job in view["finished"]], ["small", "older", "ancient"])
        self.assertEqual([job["id"] for job in view["failed"]], ["broken"])
        self.assertEqual((sum(slot["finished"] for slot in view["activity"]), sum(slot["failed"] for slot in view["activity"])), (2, 1))
        self.assertEqual(view["saved"], {"files": 3, "before": 1600, "after": 1000})
        self.assertEqual({job["id"] for job in desk["jobs"]}, {"small", "older", "ancient", "broken"})
        self.assertIsNone(self.desk("?jobs=view")["dashboard"])

    def test_an_account_sees_only_its_own_areas(self):
        self.add("broken", "Failed", "-2 minutes")
        self.account()
        for area in ("Files", "Libraries", "Tasks"):
            self.account(area.lower(), console_permissions.role_for_mask(console_permissions.FLAGS[area]))
        self.serve()
        seen = {}
        for name in ("files", "libraries", "tasks"):
            seen[name] = self.desk(cookie=self.sign_in(name)[1]["Set-Cookie"].split(";")[0])["dashboard"]
        self.assertEqual(set(seen["files"]), {"days", "running", "finished", "failed", "activity", "cancelled", "counts"})
        self.assertEqual(set(seen["libraries"]), {"days", "libraries"})
        self.assertEqual(set(seen["tasks"]), {"days"})


class LibrarySetupTests(DeskCase):
    def setUp(self):
        super().setUp()
        self.media = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.media / "Movies" / "Heat").mkdir(parents=True)
        for name in ("Movies/one.mkv", "Movies/Heat/two.MP4", "Movies/.hidden.mkv", "song.flac", "notes.xyz"):
            (self.media / name).write_bytes(b"x")

    def look(self, path, cookie=""):
        from urllib.parse import quote
        status, _, body = self.call("GET", "/library-setup?path=" + quote(str(path)), cookie=cookie)
        return status, json.loads(body) if body.startswith("{") else body

    def save(self, cookie="", **fields):
        library = {"name": "Movies", "path": str(self.media / "Movies"), "goal": "video-hevc", "file_type": "video",
                   "output_mode": "existing", "enabled": False, **fields}
        status, _, body = self.call("POST", "/libraries", document=library, cookie=cookie)
        return status, json.loads(body)

    def test_a_folder_is_described(self):
        self.serve()
        status, folder = self.look(self.media)
        self.assertEqual(status, 200)
        self.assertEqual([entry["name"] for entry in folder["folders"]], ["Movies"])
        self.assertEqual((folder["counts"]["video"], folder["counts"]["audio"], folder["partial"]), (2, 1, False))
        with patch.object(library_setup, "LOOK_ENTRIES", 1):
            self.assertTrue(self.look(self.media)[1]["partial"])
        self.assertEqual(self.look(self.media / "absent"), (400, {"error": "This folder does not exist."}))
        self.assertEqual(self.look(self.data)[0], 400)
        self.assertNotIn(str(self.data), json.loads(self.call("GET", "/library-setup")[2])["places"])

    def test_a_goal_brings_its_blueprint_once(self):
        self.serve()
        self.assertEqual(self.save()[0], 201)
        self.assertEqual(self.save(name="More", path=str(self.media))[0], 201)
        with closing(app.db()) as con:
            flows = {row[0] for row in con.execute("SELECT flow_id FROM libraries")}
            self.assertEqual(len(flows), 1)
            name, steps = con.execute("SELECT name,steps FROM flows WHERE id=?", tuple(flows)).fetchone()
        self.assertEqual((name, json.loads(steps)["blueprint"]["enabled"]), ("Video to HEVC", True))

    def test_every_goal_has_a_blueprint_that_can_run(self):
        self.serve()
        for key in library_setup.GOALS:
            with self.subTest(key):
                self.assertEqual(self.save(name=key, goal=key)[0], 201)
        self.assertEqual(self.save(goal="unknown"), (400, {"error": "Choose what to do with the files"}))

    def test_a_deleted_starter_does_not_stand_in_the_way(self):
        self.serve()
        self.save()
        with closing(app.db()) as con, con:
            flow, = con.execute("SELECT flow_id FROM libraries").fetchone()
            con.execute("DELETE FROM libraries")
        self.assertEqual(self.call("POST", "/flows", document={"action": "delete", "id": flow, "version": 0})[0], 200)
        self.assertEqual(self.save()[0], 201)
        with closing(app.db()) as con:
            self.assertNotEqual(con.execute("SELECT flow_id FROM libraries").fetchone()[0], flow)
        self.assertEqual(self.call("POST", "/flows", document={"action": "recover", "id": flow})[0], 200)

    def test_nothing_is_added_when_the_library_is_refused(self):
        self.serve()
        self.assertEqual(self.save(path=str(self.media / "absent"))[0], 400)
        with closing(app.db()) as con:
            self.assertIsNone(con.execute("SELECT 1 FROM flows WHERE name='Video to HEVC'").fetchone())

    def test_new_folders_stay_inside_the_chosen_one(self):
        self.serve()
        def create(parent, name):
            status, _, body = self.call("POST", "/libraries", document={"action": "new-folder", "parent": str(parent), "name": name})
            return status, json.loads(body)
        self.assertEqual(create(self.media, "Smaller"), (201, {"path": str(self.media / "Smaller")}))
        self.assertTrue((self.media / "Smaller").is_dir())
        for parent, name in ((self.media, "Smaller"), (self.media, "../out"), (self.media, ".."), (self.media, ""),
                             (self.data, "x"), ("", "x"), (self.media, None)):
            with self.subTest(name=name, parent=parent):
                self.assertEqual(create(parent, name)[0], 400)

    def test_only_accounts_that_may_change_libraries_can_look(self):
        self.account()
        self.account("viewer", "viewer")
        for area in ("Files", "Libraries"):
            self.account(area.lower(), console_permissions.role_for_mask(console_permissions.FLAGS[area]))
        self.serve()
        for name, look, saved in (("viewer", 403, 403), ("files", 403, 403), ("libraries", 200, 201)):
            with self.subTest(name):
                cookie = self.sign_in(name)[1]["Set-Cookie"].split(";")[0]
                self.assertEqual(self.look(self.media, cookie)[0], look)
                status, _, _ = self.call("POST", "/libraries", cookie=cookie, document={
                    "name": "Movies", "path": str(self.media / "Movies"), "goal": "video-hevc", "enabled": False})
                self.assertEqual(status, saved)


# The imported base class holds no tests of its own.
del DeskCase

if __name__ == "__main__":
    unittest.main()
