"""Collections: saving one, reading somebody else's, and taking things over."""
import base64
from contextlib import closing
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app
import repository
import shared_collections

USER = ("Ann", "admin")
ADDRESS = "https://example.org/c.json"


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(app, "DATA", Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()))
        app.setup()
        self.con = self.enterContext(closing(app.db()))
        with self.con:
            for table in ("shared_collections", "repository_versions", "repository_items"):
                self.con.execute(f"DELETE FROM {table}")
            self.flow = self.con.execute("SELECT MIN(id) FROM flows").fetchone()[0]
            self.template = repository.publish(self.con, {"action": "publish", "kind": "template", "name": "Films", "flow": self.flow, "expected": 0})
            self.resource = repository.store(self.con, "resource", "Logo", "logo.png", b"picture")

    def act(self, action, body=None, **values):
        class Reply:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def read(self, _limit):
                return body if isinstance(body, bytes) else json.dumps(body).encode()

        with patch.object(shared_collections.outbound_guard, "urlopen", return_value=Reply()) as self.asked:
            return shared_collections.act(self.con, {"action": action, "address": ADDRESS, **values}, USER, "::1")

    def saved(self):
        return self.act("save-file", name="Mine", description="For films", items=[self.template, self.resource])["file"]

    def test_a_saved_collection_can_be_taken_over_elsewhere(self):
        file = self.saved()
        with self.con:
            self.con.execute("DELETE FROM repository_versions")
            self.con.execute("DELETE FROM repository_items")
        opened = self.act("add", file)
        self.assertEqual(opened["collections"], [{"address": ADDRESS, "name": "Mine"}])
        self.assertEqual([(item["name"], item["state"]) for item in opened["opened"]["items"]], [("Films", "new"), ("Logo", "new")])
        self.assertEqual(repository.snapshot(self.con), [])
        for item in opened["opened"]["items"]:
            after = self.act("take", file, **{key: item[key] for key in ("kind", "name", "digest")})
        self.assertEqual({item["state"] for item in after["opened"]["items"]}, {"here"})
        films = next(item for item in repository.snapshot(self.con) if item["name"] == "Films")
        before = self.con.execute("SELECT COUNT(*) FROM flows").fetchone()[0]
        repository.save(self.con, {"action": "instantiate", "id": films["id"], "version": 1, "digest": films["versions"][0]["digest"], "name": "Films again"})
        self.con.commit()
        self.assertGreater(self.con.execute("SELECT COUNT(*) FROM flows").fetchone()[0], before)
        self.assertEqual(self.act("remove")["collections"], [])

    def test_own_things_stay_and_get_a_new_version(self):
        file = self.saved()
        body = b"other picture"
        file["items"][1].update(contents=base64.b64encode(body).decode(), digest=hashlib.sha256(body).hexdigest())
        item = self.act("open", file)["opened"]["items"][1]
        self.assertEqual(item["state"], "other")
        self.act("take", file, kind="resource", name="Logo", digest=item["digest"])
        logo = next(item for item in repository.snapshot(self.con) if item["name"] == "Logo")
        self.assertEqual([version["version"] for version in logo["versions"]], [2, 1])

    def test_what_changed_after_it_was_shown_is_not_taken(self):
        with self.assertRaisesRegex(ValueError, "has changed"):
            self.act("take", self.saved(), kind="resource", name="Logo", digest="0" * 64)

    def test_anything_else_is_refused(self):
        good = self.saved()
        broken = [b"<html>", b"[]", {}, {**good, "format": "x"}, {**good, "items": [{**good["items"][0], "digest": "0" * 64}]},
                  {**good, "items": [{**good["items"][1], "filename": 5}]}, {**good, "items": [{**good["items"][1], "kind": "webhook"}]},
                  {**good, "items": [{**good["items"][0], "contents": "e30=", "digest": hashlib.sha256(b"{}").hexdigest()}]}]
        for body in broken:
            with self.subTest(str(body)[:60]), self.assertRaisesRegex(ValueError, "does not lead to"):
                self.act("add", body)
        for address in ("file:///etc/passwd", "ftp://a/b", "x", None, 5):
            with self.subTest(address), self.assertRaisesRegex(ValueError, "Enter the address"):
                self.act("open", good, address=address)
        wrong = {**good, "items": [{**good["items"][1], "filename": "../x"}]}
        with self.assertRaises(ValueError):
            self.act("take", wrong, **{key: wrong["items"][0][key] for key in ("kind", "name", "digest")})
        self.assertEqual(self.act("remove")["collections"], [])

    def test_file_pages_lead_to_the_file(self):
        self.act("open", self.saved(), address="https://github.com/a/b/blob/main/x/c.json")
        self.assertEqual(self.asked.call_args.args[0], "https://raw.githubusercontent.com/a/b/main/x/c.json")
        self.assertEqual(shared_collections.raw_address("https://gitlab.com/a/b/-/blob/main/c.json"), "https://gitlab.com/a/b/-/raw/main/c.json")


if __name__ == "__main__":
    unittest.main()
