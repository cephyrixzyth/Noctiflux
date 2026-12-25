import base64
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import patch

import oidc_login as oidc
import auth
import audit_log
import console_sessions
import forms_security
import local_accounts

try:
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
except ImportError:
    jwt = None


class Callback:
    def __init__(self,path,cookie=""):
        self.path=path
        self.headers={"Cookie":cookie}
        self.output={}
        self.status=0
    def send_response(self,status):self.status=status
    def send_header(self,key,value):self.output.setdefault(key,[]).append(value)
    def end_headers(self):pass
    def send_error(self,status,*unused):self.status=status


@unittest.skipUnless(jwt, "Install requirements-oidc.txt to run the disposable issuer tests")
class OidcHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        public=json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(cls.key.public_key()))
        public.update(kid="mock",alg="RS256",use="sig")
        class Issuer(BaseHTTPRequestHandler):
            def reply(self,value,code=200):
                raw=json.dumps(value).encode();self.send_response(code)
                self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(raw)))
                self.end_headers();self.wfile.write(raw)
            def do_GET(self):
                origin=cls.origin
                if self.path=="/.well-known/openid-configuration":
                    return self.reply(dict(issuer=origin,authorization_endpoint=origin+"/authorize",
                        token_endpoint=origin+"/token",jwks_uri=origin+"/keys"))
                if self.path=="/keys":
                    return self.reply({"keys":[public]})
                self.send_error(404)
            def do_POST(self):
                if self.path!="/token":return self.send_error(404)
                fields=parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
                challenge=base64.urlsafe_b64encode(hashlib.sha256(fields["code_verifier"][0].encode()).digest()).rstrip(b"=").decode()
                code=cls.codes.pop(fields["code"][0],None)
                if (not code or code["challenge"]!=challenge or self.headers.get("Authorization")
                        !="Basic "+base64.b64encode(b"noctiflux:testsecret").decode()):
                    return self.reply({"error":"invalid_grant"},400)
                now=int(time.time())
                claims=dict(sub="test-subject",iss=cls.origin,aud="noctiflux",iat=now,exp=now+300,
                            nonce=code["nonce"],groups=["users","editors"])
                claims.update(code["claims"])
                token=jwt.encode(claims,cls.key,algorithm="RS256",headers={"kid":"mock"})
                self.reply({"id_token":token})
            def log_message(self,*unused):pass
        cls.server=ThreadingHTTPServer(("127.0.0.1",0),Issuer)
        cls.origin=f"http://127.0.0.1:{cls.server.server_port}"
        cls.worker=threading.Thread(target=cls.server.serve_forever,daemon=True)
        cls.worker.start()
    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown();cls.server.server_close()
    def setUp(self):
        self.__class__.codes={}
        self.con=sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        auth.setup(self.con)
        self.con.commit()
        self.env=patch.dict(os.environ,dict(OidcAuthority=self.origin,OidcClientId="noctiflux",OidcClientSecret="testsecret",
            OidcCallbackAddress="http://127.0.0.1:8787",OidcRequiredGroup="users",NOCTIFLUX_OIDC_ROLE_GROUPS='{"editors":"operator","owners":"admin"}'))
        self.env.start();self.addCleanup(self.env.stop)
    def begin(self,claims=None,path="/oidc/login"):
        request=Callback(path);oidc.handle(request,self.con);self.assertEqual(request.status,303)
        location=urlsplit(request.output["Location"][0]);fields=parse_qs(location.query)
        self.assertEqual(fields["code_challenge_method"],["S256"])
        cookie=request.output["Set-Cookie"][0].split(";")[0]
        code=secrets.token_urlsafe(16)
        self.codes[code]=dict(claims=claims or {},challenge=fields["code_challenge"][0],nonce=fields["nonce"][0])
        path="/oidc/callback?"+urlencode(dict(code=code,state=fields["state"][0]))
        return Callback(path,cookie),code
    def test_success_role_and_replay(self):
        request,_=self.begin();oidc.handle(request,self.con)
        self.assertEqual(request.status,303)
        cookie=next(c for c in request.output["Set-Cookie"] if c.startswith("hf_session=")).split(";")[0]
        user,role=oidc.principal(self.con,Callback("/",cookie))
        self.assertTrue(user.startswith("oidc:"));self.assertEqual(role,"operator")
        with patch.dict(os.environ,{"OidcClientId":"replaced-client"}):
            self.assertIsNone(oidc.principal(self.con,Callback("/",cookie)))
        replay=Callback(request.path,request.headers["Cookie"]);oidc.handle(replay,self.con)
        self.assertEqual(replay.status,401)
        oidc.forget(self.con,cookie.partition("=")[2])
        self.assertIsNone(oidc.principal(self.con,Callback("/",cookie)))
    def test_userinfo_groups_require_the_verified_subject_and_preserve_signed_groups(self):
        claims = {"sub": "authorized-subject"}
        endpoint = self.origin + "/userinfo"
        args = ("id-token", {}, oidc.config(self.con), "nonce", "access-token", endpoint)
        with patch.object(oidc, "verified_claims", return_value=claims), patch.object(oidc, "fetch") as fetch:
            fetch.return_value = {"sub": "another-subject", "groups": ["users", "owners"]}
            with self.assertRaisesRegex(oidc.SignInError, "different UserInfo subject"):
                oidc.identity(*args)
            fetch.assert_called_once_with(endpoint, headers={"Authorization": "Bearer access-token"})
            fetch.return_value = {"sub": claims["sub"], "groups": ["users", "editors"]}
            self.assertEqual(oidc.identity(*args), (claims["sub"], "operator"))
            claims["groups"] = ["users", "owners"]
            fetch.reset_mock()
            self.assertEqual(oidc.identity(*args), (claims["sub"], "admin"))
            fetch.assert_not_called()
    def test_oidc_browser_session_uses_the_shared_sliding_lifetime(self):
        with self.con:
            forms_security.configure(self.con, {"maxAttempts":10, "lockoutMinutes":20, "tokenExpiryMinutes":2})
        request, _ = self.begin()
        oidc.handle(request, self.con)
        self.assertEqual(request.status, 303)
        header = next(value for value in request.output["Set-Cookie"] if value.startswith("hf_session="))
        self.assertIn("Max-Age=120", header)
        self.assertIn("SameSite=Lax", header)
        original = header.split(";")[0]
        session = console_sessions.parse(self.con, original.removeprefix("hf_session="))
        expiry = session.deadline / 1000
        before = Callback("/", original)
        with patch.object(oidc.time, "time", return_value=expiry - 60.1):
            self.assertEqual(oidc.principal(self.con, before)[1], "operator")
        self.assertFalse(hasattr(before, "refreshed_session_cookie"))
        active = Callback("/", original)
        with patch.object(oidc.time, "time", return_value=expiry - 59):
            self.assertEqual(oidc.principal(self.con, active)[1], "operator")
        self.assertIn("SameSite=Lax", active.refreshed_session_cookie)
        renewed = active.refreshed_session_cookie.split(";")[0]
        with patch.object(oidc.time, "time", return_value=expiry):
            self.assertIsNone(oidc.principal(self.con, Callback("/", original)))
            self.assertEqual(oidc.principal(self.con, Callback("/", renewed))[1], "operator")
        oidc.forget(self.con, renewed.removeprefix("hf_session="))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM console_session_lifetimes").fetchone(), (0,))

    def test_draftboard_authorization_resumes_after_oidc_callback(self):
        import draftboard

        params = {"redirect_uri": ["http://localhost:47892/callback/"], "client_id": ["oidc-fixture"]}
        continuation = draftboard.continuation_path(params)
        start = "/oidc/login?" + urlencode({"continue": continuation})
        request,_ = self.begin(path=start)
        oidc.handle(request,self.con)
        self.assertEqual(request.status,303)
        self.assertEqual(request.output["Location"],[continuation])
        illegal,_ = self.begin(path="/oidc/login?" + urlencode({"continue":"//example.org/"}))
        oidc.handle(illegal,self.con)
        self.assertEqual(illegal.output["Location"],["/"])

    def test_wrong_claims(self):
        now=int(time.time())
        for claims in (dict(nonce="wrong"),dict(iss=self.origin+"/other"),dict(aud="other"),dict(groups=[]),
                       dict(exp=now-300),dict(aud=["noctiflux","other"]),dict(azp="other")):
            with self.subTest(claims=claims):
                request,_=self.begin(claims);oidc.handle(request,self.con)
                self.assertEqual(request.status,401)
        self.assertEqual(self.con.execute("SELECT count(*) FROM oidc_sessions").fetchone()[0],0)
    def test_pkce_state_and_browser_binding(self):
        request,code=self.begin()
        for path,cookie in [(request.path,"hf_oidc=other"),(request.path+"x",request.headers["Cookie"])]:
            wrong=Callback(path,cookie);oidc.handle(wrong,self.con)
            self.assertEqual(wrong.status,401)
        self.codes[code]["challenge"]="wrong"
        oidc.handle(request,self.con)
        self.assertEqual(request.status,401)
    def test_default_viewer_and_untrusted_role_claim(self):
        request,_=self.begin(dict(groups=["users"],role="admin"))
        oidc.handle(request,self.con)
        self.assertEqual(self.con.execute("SELECT role FROM oidc_sessions").fetchone()[0],"viewer")

    def test_subject_binding_controls_role_and_retires_sessions(self):
        audit_log.setup(self.con)
        with self.con:
            auth.account(self.con, "owner", "fixture account password", "admin")
            auth.account(self.con, "member", "fixture account password", "viewer")
        actor = ("owner", "admin")

        def sign_in(claims=None):
            request, _ = self.begin(claims)
            oidc.handle(request, self.con)
            self.assertEqual(request.status, 303)
            cookie = next(value.split(";")[0] for value in request.output["Set-Cookie"]
                          if value.startswith("hf_session="))
            return Callback("/", cookie)

        unlinked = sign_in({"preferred_username": "owner", "email": "owner@example.test"})
        self.assertEqual(oidc.principal(self.con, unlinked)[1], "operator")
        self.assertEqual(unlinked.oidc_identity, {"issuer": self.origin, "subject": "test-subject"})
        binding = dict(action="edit", originalName="member", oidcIssuer=self.origin, oidcSubject="test-subject")
        with self.con:
            local_accounts.mutate(self.con, binding, actor, "127.0.0.1")
        self.assertIsNone(oidc.principal(self.con, unlinked))
        linked = sign_in()
        self.assertEqual(oidc.principal(self.con, linked), ("member", "viewer"))
        # The same profile claims with a different subject cannot acquire the local role.
        other = sign_in({"sub": "TEST-subject", "preferred_username": "member"})
        self.assertNotEqual(oidc.principal(self.con, other), ("member", "viewer"))
        with self.assertRaisesRegex(ValueError, "already linked"), self.con:
            local_accounts.mutate(self.con, {**binding, "originalName": "owner"}, actor, "127.0.0.1")
        with self.assertRaisesRegex(ValueError, "authority has changed"), self.con:
            local_accounts.mutate(self.con, {**binding, "oidcIssuer": "https://other.example.test"}, actor, "127.0.0.1")
        with self.con:
            local_accounts.mutate(self.con, dict(action="edit",originalName="member",name="renamed",role="admin"),
                                  actor, "127.0.0.1")
        self.assertIsNone(oidc.principal(self.con, linked))
        self.assertEqual(oidc.principal(self.con, sign_in()), ("renamed", "admin"))
        with self.con:
            oidc.save_settings(self.con, {"linkedOnly": True})
        denied, _ = self.begin({"sub": "another-subject"})
        oidc.handle(denied, self.con)
        self.assertEqual(denied.status, 401)
        missing_group, _ = self.begin({"groups": ["editors"]})
        oidc.handle(missing_group, self.con)
        self.assertEqual(missing_group.status, 401)
        linked = sign_in()
        with self.con:
            local_accounts.mutate(self.con, {**binding, "originalName": "renamed", "oidcSubject": ""}, actor, "127.0.0.1")
        self.assertIsNone(oidc.principal(self.con, linked))
        denied, _ = self.begin()
        oidc.handle(denied, self.con)
        self.assertEqual(denied.status, 401)
    def test_other_signing_key_is_rejected(self):
        untrusted=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        token=jwt.encode(dict(iss=self.origin,aud="noctiflux",sub="u",iat=int(time.time()),exp=int(time.time())+60,
                              nonce="test"),untrusted,algorithm="RS256",headers={"kid":"mock"})
        jwks=oidc.fetch(self.origin+"/keys")
        with self.assertRaises(oidc.SignInError):
            oidc.identity(token,jwks,oidc.config(),"test")

    def test_normal_desk_entry_points(self):
        import app
        import http.client
        import tempfile
        from contextlib import closing
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory, patch.object(app,"DATA",Path(directory)):
            app.setup()
            with ThreadingHTTPServer(("127.0.0.1",0),app.Handler) as desk, patch.object(app,"PORT",0):
                app.PORT=desk.server_port
                worker=threading.Thread(target=desk.serve_forever,daemon=True);worker.start()
                def get(path,cookie=""):
                    client=http.client.HTTPConnection("127.0.0.1",desk.server_port,timeout=5)
                    try:
                        client.request("GET",path,headers={"Cookie":cookie});r=client.getresponse()
                        return r.status,r.headers,r.read()
                    finally:
                        client.close()
                try:
                    self.assertIn(b'/oidc/login',get('/')[2])
                    self.assertEqual(get('/api')[0],401)
                    def login(fixture, claims):
                        code,headers,_=get('/oidc/login');self.assertEqual(code,303)
                        p=parse_qs(urlsplit(headers['Location']).query)
                        self.codes[fixture]=dict(claims=claims,nonce=p["nonce"][0],challenge=p["code_challenge"][0])
                        path="/oidc/callback?"+urlencode(dict(code=fixture,state=p["state"][0]))
                        correlation=headers['Set-Cookie'].split(";")[0]
                        code,headers,_=get(path,correlation);self.assertEqual(code,303)
                        cookie=next(c for c in headers.get_all('Set-Cookie') if c.startswith('hf_session=')).split(';')[0]
                        self.assertEqual(get(path,correlation)[0],401)
                        return cookie
                    with patch.dict(os.environ,{"OidcCallbackAddress":f"http://127.0.0.1:{app.PORT}"}):
                        cookie=login("desk",{})
                        code,_,body=get('/api',cookie)
                        self.assertEqual(code,200);self.assertEqual(json.loads(body)['role'],'operator')
                        user=oidc.identity_id(self.origin,"test-subject")
                        self.assertEqual(get('/audit/events',cookie)[0],403)
                        admin=login("audit-reviewer",{"sub":"audit-reviewer","groups":["users","owners"]})
                        filters=urlencode({"type":"Authentication","actor":user,"action":"Signed in (OIDC)"})
                        status,_,body=get('/audit/events?'+filters,admin)
                        self.assertEqual(status,200)
                        event,=json.loads(body)["events"]
                        code,_,body=get(f"/audit/events/{event['id']}",admin)
                        self.assertEqual(code,200)
                        detail=json.loads(body)
                        self.assertEqual((detail["actor"],detail["actor_type"],detail["operator_type"],detail["ip"]),
                                         (user,"operator","User","127.0.0.1"))
                        self.assertEqual(detail["changes"],[{"field":"OpenID Connect","after":"[redacted]"}])
                        self.assertEqual(detail["parameters"],{})
                        with closing(app.db()) as con, con:
                            auth.account(con,"linked member","fixture local password","viewer")
                            local_accounts.mutate(con,dict(action="edit",originalName="linked member",
                                                          oidcIssuer=self.origin,oidcSubject="linked subject"),
                                                  ("fixture-admin","admin"),"127.0.0.1")
                        linked=login("audit-linked",{"sub":"linked subject","preferred_username":"profile alias"})
                        self.assertEqual(json.loads(get('/api',linked)[2])["role"],"viewer")
                        filters=urlencode({"type":"Authentication","actor":"linked member","action":"Signed in (OIDC)"})
                        status,_,body=get('/audit/events?'+filters,admin)
                        self.assertEqual(status,200)
                        event,=json.loads(body)["events"]
                        self.assertEqual((event["actor"],event["actor_type"],event["ip"]),
                                         ("linked member","viewer","127.0.0.1"))
                        self.assertNotIn(b"profile alias",body)
                finally:
                    desk.shutdown()

    def test_saved_configuration_redacts_secret_and_retires_stale_sign_ins(self):
        import auth

        environment = {key: value for key, value in os.environ.items() if key not in oidc.ENVIRONMENT.values()}
        auth.setup(self.con)
        with self.con:
            auth.account(self.con, "owner", "fixture-local-password", "admin")
        with patch.dict(os.environ, environment, clear=True):
            with self.con:
                oidc.save_settings(self.con, {
                    "enabled": True, "authority": self.origin, "clientId": "noctiflux",
                    "clientSecret": "testsecret", "callbackAddress": "http://127.0.0.1:8787", "requiredGroup": "users",
                })
            view = oidc.admin_settings(self.con)
            self.assertTrue(view["enabled"] and view["hasSecret"])
            self.assertNotIn("testsecret", json.dumps(view))
            pending, _ = self.begin()
            first, _ = self.begin()
            oidc.handle(first, self.con)
            self.assertEqual(first.status, 303)
            cookie = next(value.split(";")[0] for value in first.output["Set-Cookie"]
                          if value.startswith("hf_session="))
            self.assertEqual(oidc.principal(self.con, Callback("/", cookie))[1], "operator")

            with self.con:
                self.assertFalse(oidc.save_settings(self.con, {"requiredGroup": "users"}))
            self.assertIsNotNone(oidc.principal(self.con, Callback("/", cookie)))
            with self.con:
                self.assertTrue(oidc.save_settings(self.con, {"requiredGroup": "admins"}))
            self.assertEqual(oidc.config(self.con)["secret"], "testsecret")
            oidc.handle(pending, self.con)
            self.assertEqual(pending.status, 401)
            self.assertIsNone(oidc.principal(self.con, Callback("/", cookie)))

            with patch.dict(os.environ, {"OidcClientId": "deployment-client"}):
                self.assertEqual(oidc.admin_settings(self.con)["environmentManaged"], ["clientId"])
                with self.con:
                    self.assertFalse(oidc.save_settings(self.con, {"clientId": "ignored-edit"}))
                self.assertEqual(oidc.config(self.con)["client"], "deployment-client")
            self.assertEqual(oidc.config(self.con)["client"], "noctiflux")
            with self.con:
                oidc.save_settings(self.con, {"enabled": False, "clientSecret": ""})
            self.assertFalse(oidc.enabled(self.con))
            self.assertFalse(oidc.admin_settings(self.con)["hasSecret"])

    def test_default_callback_and_change_during_token_exchange(self):
        import auth

        auth.setup(self.con)
        self.con.commit()
        with patch.dict(os.environ, {"OidcCallbackAddress": ""}):
            request = Callback("/oidc/login")
            request.headers["Host"] = "127.0.0.1:8787"
            oidc.handle(request, self.con)
            self.assertEqual(request.status, 303)
            params = parse_qs(urlsplit(request.output["Location"][0]).query)
            self.assertEqual(params["redirect_uri"], ["http://127.0.0.1:8787/oidc/callback"])
            self.codes["spent"] = dict(claims={}, challenge=params["code_challenge"][0], nonce=params["nonce"][0])
            callback = Callback("/oidc/callback?" + urlencode({"state": params["state"][0], "code": "spent"}),
                                request.output["Set-Cookie"][0].split(";")[0])
            callback.headers["Host"] = request.headers["Host"]
            identity = oidc.identity

            def change_policy(*arguments):
                result = identity(*arguments)
                with self.con:
                    self.con.execute("INSERT INTO oidc_settings VALUES(1,?,1)", (json.dumps(oidc.DEFAULT),))
                return result

            with patch.object(oidc, "identity", change_policy):
                oidc.handle(callback, self.con)
            self.assertEqual(callback.status, 401)
            self.assertEqual(self.con.execute("SELECT COUNT(*) FROM oidc_sessions").fetchone(), (0,))
