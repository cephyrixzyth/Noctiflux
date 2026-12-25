import sqlite3
import unittest
from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
import auth
import audit_log
import forms_recovery
import forms_security
import local_accounts


class Request:
    path='/login'
    headers={}
    def __init__(self):
        self.response_headers={}
    def send_response(self,code):self.status=code
    def send_header(self,k,v):self.response_headers[k]=v
    def end_headers(self):pass
    def send_error(self,code,*args):self.status=code
    def reply(self,data,*args,code=200,headers=None,**kwargs):
        self.status=code
        self.content=data
        self.response_headers.update(headers or {})


class Accounts(unittest.TestCase):
    def test_forms_and_draftboard_create_one_typed_audit_event_per_known_attempt(self):
        from contextlib import closing
        from http.client import HTTPConnection
        from http.server import ThreadingHTTPServer
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from threading import Thread

        import app
        import draftboard

        with TemporaryDirectory() as directory, patch.object(app,"DATA",Path(directory)), patch.dict(
                auth.os.environ,{"NOCTIFLUX_ADMIN_PASSWORD":"","OidcAuthority":""}):
            app.setup()
            with closing(app.db()) as con, con:
                auth.account(con,"audit-admin","local fixture password","admin")
                auth.account(con,"worker","local fixture password","operator")
                con.commit()
                draftboard.configure(con,{"enabled":True},("audit-admin","admin"),"127.0.0.1",data=app.DATA)
            with ThreadingHTTPServer(("127.0.0.1",0),app.Handler) as desk, patch.object(app,"PORT",desk.server_port):
                server=Thread(target=desk.serve_forever,daemon=True)
                server.start()

                def request(method,path,form=None,cookie="",document=None):
                    with closing(HTTPConnection("127.0.0.1",desk.server_port,timeout=5)) as client:
                        headers={"Cookie":cookie}
                        body = None
                        if form is not None:
                            headers["Content-Type"]="application/x-www-form-urlencoded"
                            body = urlencode(form)
                        if document is not None:
                            headers["Content-Type"]="application/json"
                            body = json.dumps(document)
                        client.request(method,path,body,headers)
                        with client.getresponse() as reply:
                            return reply.status,reply.headers,reply.read()

                correct={"user":"worker","password":"local fixture password"}
                try:
                    failed=request("POST","/login",correct|{"password":"fixture rejected"})
                    self.assertEqual(failed[0],401)
                    signed=request("POST","/login",correct)
                    self.assertEqual(signed[0],303)
                    continuation="/draftboard/authorize?"+urlencode({"client_id":"fixture","redirect_uri":"http://127.0.0.1:38715/callback"})
                    desktop=request("POST",continuation,correct)
                    redirected=urlsplit(desktop[1]["Location"])
                    self.assertEqual((desktop[0],redirected.path),(303,"/draftboard/authorize"))
                    self.assertEqual(parse_qs(redirected.query),parse_qs(urlsplit(continuation).query))
                    self.assertEqual(request("POST","/login",correct|{"user":"unrecognized"})[0],401)
                    worker_cookie=signed[1]["Set-Cookie"].split(";")[0]
                    self.assertEqual(request("GET","/audit/events",cookie=worker_cookie)[0],403)
                    database = "/server-database-settings"
                    self.assertEqual(request("GET",database,cookie=worker_cookie)[0],403)
                    self.assertEqual(request("POST",database,cookie=worker_cookie,document={"action":"test",
                        "provider":"postgres","host":"127.0.0.1","port":1,"user":"denied"})[0],403)
                    self.assertEqual(request("POST",database,cookie=worker_cookie,document={"action":"switch",
                        "provider":"postgres","host":"127.0.0.1","port":1,"user":"denied"})[0],403)
                    self.assertEqual(request("POST",database,cookie=worker_cookie,document={"action":"upgrade-backup",
                        "skipBackupOnUpgrade":True})[0],403)
                    admin=request("POST","/login",correct|{"user":"audit-admin"})
                    cookie=admin[1]["Set-Cookie"].split(";")[0]
                    status,_,body=request("GET","/audit/events?actor=worker",cookie=cookie)
                    self.assertEqual(status,200)
                    rows=json.loads(body)["events"]
                    self.assertEqual([row["action"] for row in rows],["Signed in","Signed in","Sign-in failed"])
                    self.assertEqual(len({row["uid"] for row in rows}),1)
                    self.assertTrue(all(row["actor_type"]=="operator" and row["ip"]=="127.0.0.1" for row in rows))
                    status,_,body=request("GET",f"/audit/events/{rows[-1]['id']}",cookie=cookie)
                    self.assertEqual(status,200)
                    self.assertEqual(json.loads(body)["operator_type"],"User")
                    self.assertNotIn(b"fixture rejected",body)
                    self.assertEqual(json.loads(request("GET","/audit/events?actor=unrecognized",cookie=cookie)[2])["events"],[])
                finally:
                    desk.shutdown()

    def test_local_account_editor_bootstraps_an_admin_and_protects_the_last_admin(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        with patch.dict(auth.os.environ, {"NOCTIFLUX_ADMIN_PASSWORD": "", "OidcAuthority": ""}):
            auth.setup(db)
            audit_log.setup(db)
            actor = ("local", "admin")
            options = dict(action="create", name="Owner", role="viewer")
            with self.assertRaisesRegex(ValueError, "first local account"), db:
                local_accounts.mutate(db, options, actor, "127.0.0.1")
            with db:
                result = local_accounts.mutate(db, {**options, "role": "admin"}, actor, "127.0.0.1")
            password = result["initialPassword"]
            self.assertEqual(len(password), 20)
            self.assertTrue(auth.password_matches(password, auth.credentials(db, "Owner")))
            self.assertEqual(local_accounts.list_accounts(db), [dict(name="Owner", role="admin", email="")])
            for change in (dict(action="delete"), dict(action="edit", role="operator")):
                with self.assertRaisesRegex(ValueError, "at least one local administrator"), db:
                    local_accounts.mutate(db, dict(originalName="Owner", **change), actor, "127.0.0.1")
            self.assertNotIn(password, str(db.execute("SELECT * FROM audit_events").fetchall()))

    def test_first_launch_names_the_administrator(self):
        password = "first launch fixture password"
        for chosen, expected in ((None, "admin"), ("  ", "admin"), (" Chief Archivist ", "Chief Archivist")):
            with self.subTest(chosen=chosen), patch.dict(
                    auth.os.environ, {"NOCTIFLUX_ADMIN_PASSWORD": password, "OidcAuthority": ""}):
                auth.os.environ.pop("NOCTIFLUX_ADMIN_USER", None)
                if chosen is not None:
                    auth.os.environ["NOCTIFLUX_ADMIN_USER"] = chosen
                db = sqlite3.connect(":memory:")
                self.addCleanup(db.close)
                auth.setup(db)
                self.assertEqual(local_accounts.list_accounts(db), [dict(name=expected, role="admin", email="")])
                self.assertTrue(auth.password_matches(password, auth.credentials(db, expected)))
                auth.os.environ["NOCTIFLUX_ADMIN_USER"] = "someone else"
                auth.initial_account(db)
                self.assertEqual([item["name"] for item in local_accounts.list_accounts(db)], [expected])

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        with patch.dict(auth.os.environ, {"NOCTIFLUX_ADMIN_PASSWORD": password, "NOCTIFLUX_ADMIN_USER": "x" * 255}):
            with self.assertRaisesRegex(ValueError, "NOCTIFLUX_ADMIN_USER"):
                auth.setup(db)

    def test_recovery_consumes_link_only_after_delivery_and_revokes_sessions(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        with patch.dict(auth.os.environ, {"NOCTIFLUX_ADMIN_PASSWORD": ""}):
            auth.setup(db)
        audit_log.setup(db)
        with db:
            auth.account(db, "recover", "before password fixture", "operator", email="recover@example.test")
            db.execute("INSERT INTO sessions VALUES(?,?,?)", (auth.digest("old-session"), "recover", 10**12))
        handler = Request()
        handler.client_address = ("127.0.0.1", 0)
        sent = []
        delivered = True

        def send(config, recipients, subject, body, **kwargs):
            if not delivered:
                return 2
            sent.append((recipients, subject, body))
            return 1

        with patch.object(forms_recovery.native_email, "settings", return_value={"HOST":"fixture","FROM":"local@example.test"}):
            with patch.object(forms_recovery.native_email, "send_configured", side_effect=send):
                forms_recovery.request_link(db, "missing", "http://127.0.0.1:8787", "127.0.0.1")
                self.assertEqual(sent, [])
                forms_recovery.request_link(db, "RECOVER@example.test", "http://127.0.0.1:8787", "127.0.0.1")
                code = sent[0][2].strip().rsplit("/", 1)[1]
                digest, expiry = db.execute("SELECT digest,expires FROM forms_password_resets").fetchone()
                self.assertEqual(digest, auth.digest(code))
                self.assertAlmostEqual(expiry - forms_recovery.time.time(), 7200, delta=5)
                with patch.object(forms_recovery.time, "time", return_value=expiry):
                    forms_recovery.redeem(handler, db, code)
                self.assertEqual(handler.status, 400)
                self.assertEqual(sent[0][0], ["recover@example.test"])
                delivered = False
                forms_recovery.redeem(handler, db, code)
                self.assertEqual(handler.status, 503)
                self.assertTrue(auth.password_matches("before password fixture", auth.credentials(db, "recover")))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM forms_password_resets").fetchone(), (1,))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM sessions").fetchone(), (1,))
                delivered = True
                forms_recovery.redeem(handler, db, code)
                self.assertEqual(handler.status, 200)
                password = sent[-1][2].split("Temporary password: ")[1].splitlines()[0]
                self.assertEqual(len(password), 20)
                self.assertTrue(auth.password_matches(password, auth.credentials(db,"recover")))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM sessions").fetchone(), (0,))
                forms_recovery.redeem(handler, db, code)
                self.assertEqual(handler.status, 400)
                self.assertEqual(len(sent), 2)

    def test_session_renews_after_midpoint_without_extending_the_original_cookie(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        with patch.dict(auth.os.environ, {"NOCTIFLUX_ADMIN_PASSWORD": ""}):
            auth.setup(db)
        password = "browser account fixture"
        with db:
            auth.account(db, "session-fixture", password, "viewer")
            forms_security.configure(db, {"maxAttempts": 10, "lockoutMinutes": 20, "tokenExpiryMinutes": 1})
        body = urlencode({"user": "session-fixture", "password": password}).encode()
        request = Request()
        request.headers = {"Content-Length": str(len(body))}
        request.rfile = BytesIO(body)
        with patch.object(auth.time, "time", return_value=1000):
            auth.login(request, db)
        header = request.response_headers["Set-Cookie"]
        self.assertIn("Max-Age=60", header)
        original = header.split(";")[0]

        def authenticate(cookie, stamp):
            call = Request()
            call.headers = {"Cookie": cookie}
            with patch.object(auth.time, "time", return_value=stamp):
                result = auth.principal(db, call)
            return result, getattr(call, "refreshed_session_cookie", None)

        actor = ("session-fixture", "viewer")
        self.assertEqual(authenticate(original, 1030), (actor, None))
        with db:
            forms_security.configure(db, {"maxAttempts":10, "lockoutMinutes":20, "tokenExpiryMinutes":2})
        result, renewed_header = authenticate(original, 1031)
        self.assertEqual(result, actor)
        self.assertIn("Max-Age=60", renewed_header)
        renewed = renewed_header.split(";")[0]
        self.assertEqual(authenticate(original, 1060), (None, None))
        self.assertEqual(authenticate(renewed, 1060), (actor, None))
        self.assertEqual(authenticate(renewed.split(".")[0], 1060), (None, None))
        self.assertEqual(authenticate(renewed[:-2] + "zz", 1060), (None, None))
        request.headers = {"Cookie": renewed}
        auth.logout(request, db)
        self.assertEqual(authenticate(renewed, 1061), (None, None))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM console_session_lifetimes").fetchone(), (0,))

    def test_forms_lockout_uses_fixed_window_and_clears_successful_sign_in(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        with patch.dict(auth.os.environ, {"NOCTIFLUX_ADMIN_PASSWORD": ""}):
            auth.setup(db)
        with db:
            auth.account(db, "locked-fixture", "correct fixture password", "operator")
            self.assertEqual(forms_security.settings(db), {"maxAttempts": 10, "lockoutMinutes": 20,
                                                           "tokenExpiryMinutes": 1440})
            forms_security.configure(db, {"maxAttempts": 2, "lockoutMinutes": 2})
        key = forms_security.scope(db, "locked-fixture")
        self.addCleanup(forms_security.clear, key)

        def request(password, stamp, name="locked-fixture"):
            body = urlencode({"user": name, "password": password}).encode()
            handler = Request()
            handler.headers = {"Content-Length": str(len(body))}
            handler.rfile = BytesIO(body)
            with patch.object(forms_security.time, "time", return_value=stamp):
                auth.login(handler, db)
            return handler

        self.assertEqual(request("wrong", 1000).status, 401)
        self.assertEqual(request("wrong", 1121).status, 401)
        self.assertEqual(request("correct fixture password", 1122).status, 303)
        self.assertEqual(request("wrong", 1123).status, 401)
        self.assertEqual(request("wrong", 1123, "unknown").status, 401)
        self.assertEqual(request("wrong", 1124).status, 401)
        blocked = request("correct fixture password", 1126)
        self.assertEqual((blocked.status, blocked.response_headers["Retry-After"]), (429, "118"))
        later = request("wrong", 1200)
        self.assertEqual((later.status, later.response_headers["Retry-After"]), (429, "44"))
        self.assertEqual(request("correct fixture password", 1244).status, 303)
        self.assertNotIn(key, forms_security.attempts)
        self.assertEqual(db.execute("SELECT count(*) FROM audit WHERE user='unknown'").fetchone(), (0,))

    def test_sign_in_authorization_revocation(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        with patch.dict(auth.os.environ,{'NOCTIFLUX_ADMIN_PASSWORD':''}):auth.setup(db)
        auth.account(db,'reader','test-phrase-read','viewer')
        req=Request()
        self.assertFalse(auth.authorize(req,db))
        data=b'user=reader&password=test-phrase-read'
        req.headers={'Content-Length':str(len(data))}
        req.rfile=BytesIO(data)
        auth.login(req,db)
        self.assertEqual(req.status,303)
        req.headers={'Cookie':req.response_headers['Set-Cookie'].split(';')[0]}
        self.assertTrue(auth.authorize(req,db))
        self.assertFalse(auth.authorize(req,db,True))
        self.assertEqual(req.status,403)
        auth.logout(req,db)
        self.assertFalse(auth.authorize(req,db))
