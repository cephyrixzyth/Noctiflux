"""Layouts and the look of the console, kept with each account."""
import json
import unittest
from contextlib import closing

import app
import auth
import console_permissions
import console_preferences
import server_database
from test_desk_security import PASSWORD, DeskCase


class ConsolePreferenceTests(DeskCase):
    def cookie(self, name):
        return self.sign_in(name)[1]["Set-Cookie"].split(";")[0]

    def state(self, cookie=""):
        status, headers, body = self.call("GET", "/console-preferences", cookie=cookie)
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        return json.loads(body)

    def save(self, part, value, cookie=""):
        return self.call("POST", "/console-preferences", document={"part": part, "value": value}, cookie=cookie)[0]

    def test_every_account_keeps_its_own(self):
        self.account()
        self.account("viewer", "viewer")
        self.account("files", console_permissions.role_for_mask(console_permissions.FLAGS["Files"]))
        self.serve()
        for name in ("owner", "viewer", "files"):
            with self.subTest(name):
                cookie = self.cookie(name)
                self.assertEqual(self.state(cookie), {"account": name, "values": {}})
                self.assertEqual(self.save("look", {"theme": name}, cookie), 201)
                self.assertEqual(self.save("dashboard", {"name": "Default"}, cookie), 201)
                self.assertEqual(self.save("dashboard", {"name": "Evening"}, cookie), 201)
                self.assertEqual(self.state(self.cookie(name))["values"], {"look": {"theme": name}, "dashboard": {"name": "Evening"}})
        self.assertEqual(self.call("GET", "/console-preferences")[0], 401)
        self.assertEqual(self.save("look", {}), 401)

    def test_only_known_parts_of_a_sensible_size_are_kept(self):
        self.serve()
        for part, value in ((None, {}), ("other", {}), (["look"], {}), ("look", None), ("look", []), ("look", "blue"),
                            ("queue", {"saved": "x" * console_preferences.LIMIT})):
            with self.subTest(part=part):
                self.assertEqual(self.save(part, value), 400)
        self.assertEqual(self.state()["values"], {})

    def test_they_follow_a_rename_and_leave_with_the_account(self):
        self.account()
        self.account("before", "viewer")
        self.serve()
        owner = self.cookie("owner")
        self.assertEqual(self.save("look", {"theme": "aurora"}, self.cookie("before")), 201)
        self.assertEqual(self.call("POST", "/local-accounts", cookie=owner, document={
            "action": "edit", "originalName": "before", "name": "after"})[0], 200)
        self.assertEqual(self.state(self.cookie("after"))["values"], {"look": {"theme": "aurora"}})
        self.assertEqual(self.call("POST", "/local-accounts", cookie=owner, document={
            "action": "delete", "originalName": "after"})[0], 200)
        with closing(app.db()) as con, con:
            auth.account(con, "after", PASSWORD, "viewer")
        self.assertEqual(self.state(self.cookie("after"))["values"], {})

    def test_an_older_external_database_gets_the_table(self):
        with closing(app.db()) as con, con:
            con.execute("DROP TABLE console_preferences")
            manifest = {"schema": [list(row) for row in con.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")]}
            con.execute(f"CREATE TABLE {server_database.MANIFEST}(snapshot TEXT NOT NULL)")
            con.execute(f"INSERT INTO {server_database.MANIFEST} VALUES(?)", (json.dumps(manifest),))
            created = []

            def create(_, table, schema, definition):
                created.append(table)
                con.execute(schema)

            for expected in (["console_preferences"], []):
                created.clear()
                server_database.migrate_runtime_storage(con, manifest, create, drop_default_index=lambda: None)
                self.assertEqual(created, expected)
            console_preferences.save(con, "owner", "look", {"theme": "lamplight"})
            self.assertEqual(console_preferences.state(con, "owner")["values"], {"look": {"theme": "lamplight"}})


# The imported base class holds no tests of its own.
del DeskCase

if __name__ == "__main__":
    unittest.main()
