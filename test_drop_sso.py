"""Exercise FileDrop social login through the portal HTTP entry points."""

from contextlib import closing
import base64
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import drop
import drop_accounts
import drop_pictures
import drop_sso
import public_drop_users


class FileDropSignInTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db_path=self.root/"queue.sqlite"
        with closing(self.db()) as con, con:
            con.executescript("CREATE TABLE jobs(id PRIMARY KEY,status); CREATE TABLE flows(id PRIMARY KEY,name TEXT,steps TEXT);")
            drop.setup(con)
            con.execute("UPDATE drop_policy SET required=1,initial_tokens=9")
            for provider in drop_sso.LABELS:
                drop.publish(con,dict(action="sign-in-provider",provider=provider,
                    enabled=True,client="fixture-client",secret="fixture-secret",authority="http://127.0.0.1:37991"))
            self.assertNotIn("fixture-secret",json.dumps(drop.admin_snapshot(con)))
        self.server=self.enterContext(ThreadingHTTPServer(("127.0.0.1",0),drop.handler(self.db,self.root,threading.Event())))
        worker=threading.Thread(target=self.server.serve_forever,daemon=True)
        worker.start()
        self.addCleanup(self.server.shutdown)
        status,headers,raw=self.request("GET","/account?view=login")
        self.assertEqual(status,200)
        visible=json.loads(raw)
        self.assertEqual(set(row["id"] for row in visible["signInProviders"]),set(drop_sso.LABELS))
        self.assertNotIn("fixture-client",raw.decode())
        self.browser=self.cookie(headers,"hf_login")
        self.proof=visible["formToken"]

    def db(self):
        return sqlite3.connect(self.db_path,timeout=5)

    def request(self,method,path,fields=None,cookie="",fetch_site=None):
        headers={"Cookie":cookie}
        if fetch_site is not None:
            headers.update({"Origin":"null","Sec-Fetch-Site":fetch_site})
        body=None
        if fields is not None:
            headers["Content-Type"]="application/x-www-form-urlencoded"
            body=urlencode(fields)
        with closing(http.client.HTTPConnection("127.0.0.1",self.server.server_port,timeout=8)) as client:
            client.request(method,path,body,headers)
            response=client.getresponse()
            return response.status,response.getheaders(),response.read()

    def cookie(self,headers,name):
        return next(value.split(";")[0] for key,value in headers
                    if key.lower()=="set-cookie" and value.startswith(name+"="))

    def start(self,provider):
        fields=dict(provider=provider,__RequestVerificationToken=self.proof)
        status,headers,_=self.request("POST","/auth/external",fields,self.browser,fetch_site="same-origin")
        self.assertEqual(status,303)
        url=urlsplit(dict(headers)["Location"])
        self.assertTrue(url.netloc)
        params={key:values[0] for key,values in parse_qs(url.query).items()}
        self.assertEqual(params["code_challenge_method"],"S256")
        self.assertTrue(params["redirect_uri"].endswith("/signin-"+provider))
        state=params["state"]
        path="/signin-"+provider+"?"+urlencode(dict(code="provider-code",state=state))
        return path,self.cookie(headers,"hf_drop_sso_"+state),params

    def oauth(self,provider,identity):
        path,cookie,params=self.start(provider)
        calls=[]
        def provider_request(url,fields=None,headers=None):
            calls.append(url)
            if url==drop_sso.FIXED[provider]["token_endpoint"]:
                self.assertEqual(fields["client_secret"],"fixture-secret")
                self.assertEqual(fields["redirect_uri"],params["redirect_uri"])
                challenge=base64.urlsafe_b64encode(hashlib.sha256(fields["code_verifier"].encode()).digest()).rstrip(b"=").decode()
                self.assertEqual(challenge,params["code_challenge"])
                return {"access_token":"fixture-access"}
            self.assertEqual(url,drop_sso.FIXED[provider]["userinfo_endpoint"])
            self.assertEqual(headers,{"Authorization":"Bearer fixture-access"})
            return identity

        failed=self.request("GET",path,cookie=self.browser)
        self.assertEqual(dict(failed[1])["Location"],"/login/invalid-identity-provider")
        with patch.object(drop_sso.oidc_login,"fetch",side_effect=provider_request):
            result=self.request("GET",path,cookie=cookie)
            replay=self.request("GET",path,cookie=cookie)
        self.assertEqual(dict(replay[1])["Location"],"/login/invalid-identity-provider")
        self.assertEqual(len(calls),2)
        return result

    def test_google_and_microsoft_provision_bound_accounts(self):
        status,_,_=self.request("POST","/auth/external",{"provider":"google"},self.browser)
        self.assertEqual(status,400)
        status,_,_=self.request("POST","/auth/external",
            dict(provider="google",__RequestVerificationToken=self.proof),self.browser,fetch_site="cross-site")
        self.assertEqual(status,403)
        for provider,identity in (
            ("google",{"sub":"google-id","email":"google-user@gmail.com","name":"Google User","email_verified":True}),
            ("microsoft",{"id":"microsoft-id","userPrincipalName":"microsoft-user@invalid.test","displayName":"Microsoft User"}),
        ):
            with self.subTest(provider=provider):
                status,headers,_=self.oauth(provider,identity)
                self.assertEqual((status,dict(headers)["Location"]),(303,"/"))
                session=self.cookie(headers,"hf_drop")
                account=json.loads(self.request("GET","/account",cookie=session)[2])["user"]
                self.assertEqual((account["provider"],account["tokens"]),(provider,9))
                with self.assertRaisesRegex(ValueError,"Sign-in failed"):
                    with closing(self.db()) as con, con:
                        drop_accounts.login(con,account["email"],"fixture-password")
                with closing(self.db()) as con, con:
                    self.assertEqual(public_drop_users.documents(con,account["id"])[0]["provider"],
                                     drop_sso.LABELS[provider])
                    con.execute("UPDATE drop_policy SET allow_registrations=0")
                existing=self.oauth(provider,identity)
                self.assertEqual(dict(existing[1])["Location"],"/")
                with closing(self.db()) as con, con:
                    con.execute("UPDATE drop_users SET enabled=0 WHERE id=?",(account["id"],))
                denied=self.oauth(provider,identity)
                self.assertEqual(dict(denied[1])["Location"],"/login/user-disabled")
                with closing(self.db()) as con, con:
                    con.execute("UPDATE drop_policy SET allow_registrations=1")
        conflict=self.oauth("google",dict(sub="different-subject",email="microsoft-user@invalid.test"))
        self.assertEqual(dict(conflict[1])["Location"],"/login/user-already-exists")
        with closing(self.db()) as con, con:
            con.execute("UPDATE drop_policy SET allow_registrations=0")
        closed=self.oauth("google",dict(sub="new-subject",email="new-user@gmail.com"))
        self.assertEqual(dict(closed[1])["Location"],"/login/registration-not-allowed")

    def test_custom_provider_validates_signed_claims(self):
        try:
            import jwt
            from cryptography.hazmat.primitives.asymmetric import rsa
        except ImportError:
            self.skipTest("Install requirements-oidc.txt")
        issuer="http://127.0.0.1:37991"
        key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        public=json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        public.update(kid="fixture",alg="RS256")
        nonce=""
        subject=info_subject="custom-id"
        verified=True
        def provider_request(url,fields=None,headers=None):
            if url.endswith("/.well-known/openid-configuration"):
                return dict(issuer=issuer,authorization_endpoint=issuer+"/authorize",token_endpoint=issuer+"/token",
                            jwks_uri=issuer+"/jwks",userinfo_endpoint=issuer+"/claims")
            if url.endswith("/token"):
                self.assertIn("Basic ",headers["Authorization"])
                now=int(time.time())
                token=jwt.encode(dict(iss=issuer,aud="fixture-client",sub=subject,iat=now,exp=now+60,nonce=nonce,
                                      email_verified=verified),
                                 key,algorithm="RS256",headers={"kid":"fixture"})
                return {"access_token":"fixture-access","id_token":token}
            if url.endswith("/jwks"):
                return {"keys":[public]}
            self.assertTrue(url.endswith("/claims"))
            return dict(sub=info_subject,email="custom-user@invalid.test",name="Custom User",email_verified=verified)
        with patch.object(drop_sso.oidc_login,"fetch",side_effect=provider_request):
            path,cookie,params=self.start("custom")
            rejected=self.request("GET",path,cookie=cookie)
            self.assertEqual(dict(rejected[1])["Location"],"/login/invalid-identity-provider")
            path,cookie,params=self.start("custom")
            nonce=params["nonce"]
            success=self.request("GET",path,cookie=cookie)
            self.assertEqual(dict(success[1])["Location"],"/")
            account=json.loads(self.request("GET","/account",cookie=self.cookie(success[1],"hf_drop"))[2])["user"]
            self.assertEqual(account["provider"],"custom")

            verified=False
            path,cookie,params=self.start("custom")
            nonce=params["nonce"]
            denied=self.request("GET",path,cookie=cookie)
            self.assertEqual(dict(denied[1])["Location"],"/login/invalid-identity-provider")
            path,cookie,params=self.start("custom")
            nonce=params["nonce"]
            with closing(self.db()) as con, con:
                setting=dict(action="sign-in-provider",provider="custom",enabled=True)
                self.assertFalse(drop_sso.admin(con)["custom"]["allow_unverified_email"])
                with self.assertRaises(ValueError):
                    drop.publish(con,dict(setting,allow_unverified_email="true"))
                drop.publish(con,dict(setting,allow_unverified_email=True))
                self.assertTrue(drop_sso.admin(con)["custom"]["allow_unverified_email"])
                self.assertNotIn("allow_unverified_email",drop_sso.admin(con)["google"])
            expired=self.request("GET",path,cookie=cookie)
            self.assertEqual(dict(expired[1])["Location"],"/login/invalid-identity-provider")

            path,cookie,params=self.start("custom")
            nonce=params["nonce"]
            returning=self.request("GET",path,cookie=cookie)
            self.assertEqual(dict(returning[1])["Location"],"/")
            user=json.loads(self.request("GET","/account",cookie=self.cookie(returning[1],"hf_drop"))[2])["user"]
            self.assertEqual(user["id"],account["id"])

            info_subject="another-id"
            path,cookie,params=self.start("custom")
            nonce=params["nonce"]
            mismatch=self.request("GET",path,cookie=cookie)
            self.assertEqual(dict(mismatch[1])["Location"],"/login/invalid-identity-provider")
            subject=info_subject
            path,cookie,params=self.start("custom")
            nonce=params["nonce"]
            conflicting=self.request("GET",path,cookie=cookie)
            self.assertEqual(dict(conflicting[1])["Location"],"/login/user-already-exists")
            with closing(self.db()) as con:
                self.assertEqual(con.execute("SELECT count(*) FROM drop_users").fetchone(), (1,))

    def test_changing_provider_credentials_retires_pending_sign_in(self):
        path,cookie,_=self.start("google")
        with closing(self.db()) as con, con:
            drop.publish(con,dict(action="sign-in-provider",provider="google",
                                 enabled=True,secret="rotated-secret"))
        with patch.object(drop_sso.oidc_login,"fetch") as fetch:
            denied=self.request("GET",path,cookie=cookie)
            self.assertEqual(dict(denied[1])["Location"],"/login/invalid-identity-provider")
            fetch.assert_not_called()
        with closing(self.db()) as con:
            self.assertFalse(con.execute("SELECT 1 FROM drop_users").fetchone())

    def test_provider_picture_is_private_cached_and_refreshed(self):
        first="https://images.invalid/initial.png"
        changed="https://images.invalid/replacement.png"
        image=b"\x89PNG\r\n\x1a\nfixture"
        updated=image+b" same URL"
        replacement=image+b" updated"
        identity=dict(sub="with-picture",email="avatar@gmail.com",name="Avatar User",picture=first)
        self.assertEqual(self.request("GET","/account/picture")[0],401)
        with patch.object(drop_pictures,"download",side_effect=[
            ("image/png",image),("image/png",updated),None,("image/png",replacement)
        ]) as download:
            status,headers,_=self.oauth("google",identity)
            self.assertEqual((status,dict(headers)["Location"]),(303,"/"))
            session=self.cookie(headers,"hf_drop")
            account=json.loads(self.request("GET","/account",cookie=session)[2])["user"]
            self.assertEqual(account["picture"],"/account/picture")
            status,headers,raw=self.request("GET",account["picture"],cookie=session)
            self.assertEqual((status,dict(headers)["Content-Type"],raw),(200,"image/png",image))
            self.assertEqual(dict(headers)["Cross-Origin-Resource-Policy"],"same-origin")
            with closing(self.db()) as con, con:
                document=public_drop_users.documents(con,account["id"])[0]
                self.assertEqual(document["pictureBase64"],drop_pictures.data_uri("image/png",image))
                self.assertIsNone(document["picture"])
                drop_accounts.register(con,"second@gmail.com","Second User","fixture-password")
                second=drop_accounts.login(con,"second@gmail.com","fixture-password")
            self.assertEqual(self.request("GET","/account/picture",cookie="hf_drop="+second)[0],404)
            self.oauth("google",identity)
            self.assertEqual(self.request("GET","/account/picture",cookie=session)[2],updated)
            self.oauth("google",{**identity,"picture":changed})
            self.assertEqual(self.request("GET","/account/picture",cookie=session)[2],updated)
            self.oauth("google",{**identity,"picture":changed})
            self.assertEqual(self.request("GET","/account/picture",cookie=session)[2],replacement)
            self.assertEqual([args.args for args in download.call_args_list],[(first,None)]*2+[(changed,None)]*2)

    def test_picture_transport_matches_reference_and_restricts_destinations(self):
        image=b"\x89PNG\r\n\x1a\nfixture"
        resolved=[(socket.AF_INET6,socket.SOCK_STREAM,0,"",(address,443,0,0))
                  for address in ("::ffff:127.0.0.1","64:ff9b::a00:1","2002:a00:1::1","2606:4700::1")]
        with patch.object(drop_pictures.socket,"getaddrinfo",return_value=resolved):
            _,host,port,addresses=drop_pictures.destination("https://pictures.invalid/here",None)
            self.assertEqual((host,port,addresses),("pictures.invalid",443,["2606:4700::1"]))
        paths=[]
        class Pictures(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                if self.path in ("/redirect","/outside"):
                    self.send_response(302)
                    self.send_header("Location","/picture" if self.path=="/redirect" else outside)
                    self.end_headers()
                    return
                self.send_response(404 if self.path=="/missing" else 200)
                if self.path!="/no-type":
                    self.send_header("Content-Type","image/svg+xml" if self.path=="/unsafe" else "image/png")
                self.send_header("Content-Length",str(drop_pictures.MAX_BYTES+1 if self.path=="/large" else len(image)))
                self.end_headers()
                if self.path!="/large":
                    self.wfile.write(image)

        with ThreadingHTTPServer(("127.0.0.1",0),Pictures) as server:
            issuer=f"http://127.0.0.1:{server.server_port}"
            outside=f"http://localhost:{server.server_port}/denied"
            threading.Thread(target=server.serve_forever,daemon=True).start()
            try:
                self.assertEqual(drop_pictures.download(issuer+"/picture",issuer),("image/png",image))
                self.assertEqual(drop_pictures.download(issuer+"/no-type",issuer),("image/jpeg",image))
                self.assertEqual(drop_pictures.download(issuer+"/redirect",issuer),("image/png",image))
                for path in ("/missing","/large","/outside","/unsafe"):
                    self.assertIsNone(drop_pictures.download(issuer+path,issuer),path)
                self.assertIsNone(drop_pictures.download(issuer+"/denied"))
                self.assertIsNone(drop_pictures.download("https://127.0.0.1/denied"))
                self.assertNotIn("/denied",paths)
            finally:
                server.shutdown()
