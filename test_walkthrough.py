import json
import unittest
from contextlib import closing

import app
import auth
import console_permissions
import walkthrough
from test_desk_security import PASSWORD, DeskCase


class WalkthroughTests(DeskCase):
    def cookie(self, name):
        return self.sign_in(name)[1]["Set-Cookie"].split(";")[0]

    def state(self, cookie=""):
        status, _, body = self.call("GET", "/walkthrough", cookie=cookie)
        self.assertEqual(status, 200)
        return json.loads(body)

    def seen(self, tours, cookie=""):
        return self.call("POST", "/walkthrough", document={"seen": tours}, cookie=cookie)[0]

    def test_every_account_is_offered_its_own_tours_once(self):
        self.account()
        self.account("viewer", "viewer")
        self.account("files", console_permissions.role_for_mask(console_permissions.FLAGS["Files"]))
        self.serve()
        for name, tour, role in (("owner", "admin", "admin"), ("viewer", "user", "viewer"), ("files", "user", "custom")):
            with self.subTest(name):
                cookie = self.cookie(name)
                self.assertEqual(self.state(cookie), {"role": role, "tour": tour, "pending": [tour, "editor"]})
                self.assertEqual(self.seen([tour], cookie), 201)
                self.assertEqual(self.seen([tour], cookie), 201)
                self.assertEqual(self.state(cookie)["pending"], ["editor"])
                self.assertEqual(self.seen(["editor"], cookie), 201)
                self.assertEqual(self.state(self.cookie(name))["pending"], [])
        self.assertEqual(self.call("GET", "/walkthrough")[0], 401)
        self.assertEqual(self.call("GET", "/walkthrough.js", cookie=self.cookie("files"))[0], 200)

    def test_unknown_tours_are_refused(self):
        self.serve()
        for tours in (None, [], "admin", ["user"], ["admin", {}]):
            with self.subTest(tours):
                self.assertEqual(self.seen(tours), 400)
        self.assertEqual(self.state()["pending"], ["admin", "editor"])

    def test_a_new_administrator_gets_the_administrator_tour(self):
        self.account("member", "operator")
        with closing(app.db()) as con, con:
            walkthrough.mark(con, "member", "operator", ["user", "editor"])
            self.assertEqual(walkthrough.pending(con, "member", "admin"), ["admin"])

    def test_the_record_follows_a_rename_and_leaves_with_the_account(self):
        self.account()
        self.account("before", "viewer")
        self.serve()
        owner = self.cookie("owner")
        self.assertEqual(self.seen(["user", "editor"], self.cookie("before")), 201)
        self.assertEqual(self.call("POST", "/local-accounts", cookie=owner, document={
            "action": "edit", "originalName": "before", "name": "after"})[0], 200)
        self.assertEqual(self.state(self.cookie("after"))["pending"], [])
        self.assertEqual(self.call("POST", "/local-accounts", cookie=owner, document={
            "action": "delete", "originalName": "after"})[0], 200)
        with closing(app.db()) as con, con:
            auth.account(con, "after", PASSWORD, "viewer")
        self.assertEqual(self.state(self.cookie("after"))["pending"], ["user", "editor"])


# The imported base class holds no tests of its own.
del DeskCase

if __name__ == "__main__":
    unittest.main()
