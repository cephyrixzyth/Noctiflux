"""Optional OAuth authorization-code login with OIDC discovery, PKCE and PyJWT.

Configure the provider in Sign-in settings or through the Oidc environment variables.
Optional OidcRequiredGroup restricts access. NOCTIFLUX_OIDC_ROLE_GROUPS maps
exact IdP group names to local role names as a JSON object. The default role
is viewer. Install requirements-oidc.txt into the server interpreter.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from http.cookies import SimpleCookie
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote_plus, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import console_sessions
import desk_gate
import desk_visits
import forms_security


ENVIRONMENT = {
    "authority": "OidcAuthority", "clientId": "OidcClientId", "clientSecret": "OidcClientSecret",
    "callbackAddress": "OidcCallbackAddress", "requiredGroup": "OidcRequiredGroup",
}
DEFAULT = {"enabled": False, "linkedOnly": False, **dict.fromkeys(ENVIRONMENT, "")}
ROLES = ("viewer", "operator", "admin")


class SignInError(ValueError):
    pass


def enabled(con):
    if "OidcAuthority" in os.environ:
        return bool(os.environ["OidcAuthority"])
    return saved_settings(con)[0]["enabled"]


def handles(path):
    return path.partition("?")[0] in ("/oidc/login", "/oidc/callback")


def login_page(con, local_page):
    if enabled(con):
        return local_page.replace(b"</html>", b'<p><a href="/oidc/login">Sign in with OpenID Connect</a></p></html>')
    return local_page


def setup(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS oidc_transactions(
          state TEXT PRIMARY KEY, browser TEXT NOT NULL, nonce TEXT NOT NULL, verifier TEXT NOT NULL,
          issuer TEXT NOT NULL, client TEXT NOT NULL, callback TEXT NOT NULL, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS oidc_sessions(
          id TEXT PRIMARY KEY, user TEXT NOT NULL, role TEXT NOT NULL, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS oidc_settings(
          id INTEGER PRIMARY KEY CHECK(id=1), document TEXT NOT NULL, revision INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS oidc_links(
          user TEXT PRIMARY KEY, issuer TEXT NOT NULL, subject TEXT NOT NULL, UNIQUE(issuer,subject));
    """)
    login_columns={row[1] for row in con.execute("PRAGMA table_info(oidc_transactions)")}
    if "continuation" not in login_columns:
        con.execute("ALTER TABLE oidc_transactions ADD COLUMN continuation TEXT NOT NULL DEFAULT '/'")
    columns={row[1] for row in con.execute("PRAGMA table_info(oidc_sessions)")}
    if "context" not in columns:
        con.execute("ALTER TABLE oidc_sessions ADD COLUMN context TEXT")
    if "account" not in columns:
        con.execute("ALTER TABLE oidc_sessions ADD COLUMN account TEXT")
    if "subject" not in columns:
        con.execute("ALTER TABLE oidc_sessions ADD COLUMN subject TEXT")
    forms_security.setup(con)
    console_sessions.setup(con)
    console_sessions.retire_with(con, "oidc_sessions")
    desk_visits.setup(con)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def cookie_value(handler,name):
    cookies=SimpleCookie()
    cookies.load(handler.headers.get("Cookie",""))
    return cookies[name].value if name in cookies else ""


def principal(con,handler):
    handler.oidc_identity = None
    token=cookie_value(handler,"hf_session")
    if token and enabled(con):
        try:
            cfg=config(con, handler)
            context=session_context(cfg)
        except (ValueError,TypeError):
            return None
        now = time.time()
        session = console_sessions.parse(con, token, now=now)
        if session is None:
            return None
        row = con.execute("SELECT COALESCE(account,user),role,subject FROM oidc_sessions WHERE id=? AND expires>? AND context=?",
                          (session.key, now, context)).fetchone()
        if row and desk_visits.still_valid(con, session.key, now, handler):
            handler.desk_session = session.key
            console_sessions.renew(con, handler, "oidc_sessions", session, now,
                                   secure=cfg["callback"].startswith("https:"), same_site="Lax")
            if row[2] is not None:
                handler.oidc_identity = {"issuer": cfg["issuer"], "subject": row[2]}
            return row[:2]


def session_context(cfg):
    policy=[cfg[k] for k in ("issuer","client","group","roles")]
    if cfg.get("linkedOnly"):
        policy.append("linked accounts only")
    return digest(json.dumps(policy,sort_keys=True))


def forget(con,token):
    session = console_sessions.parse(con, token)
    if session:
        con.execute("DELETE FROM oidc_sessions WHERE id=?",(session.key,))


def checked_url(value):
    if not isinstance(value,str):
        raise SignInError("Missing OIDC URL")
    parts=urlsplit(value)
    loopback=parts.hostname in ("localhost","127.0.0.1","::1")
    if (not parts.hostname or parts.username is not None or parts.password is not None or parts.fragment
            or (parts.scheme!="https" and not (loopback and parts.scheme=="http"))):
        raise SignInError("OIDC requires HTTPS or a loopback URL")
    return value


def saved_settings(con):
    row = con.execute("SELECT document,revision FROM oidc_settings WHERE id=1").fetchone() if con is not None else None
    return ({**DEFAULT, **json.loads(row[0])}, row[1]) if row else (DEFAULT.copy(), 0)


def environment_settings(values):
    fields = {field: os.environ[name] for field, name in ENVIRONMENT.items() if name in os.environ}
    if "authority" in fields:
        fields["enabled"] = bool(fields["authority"])
    return {**values, **fields}, list(fields)


def admin_settings(con):
    values, managed = environment_settings(saved_settings(con)[0])
    return {**{key: value for key, value in values.items() if key != "clientSecret"},
            "hasSecret": bool(values["clientSecret"]), "environmentManaged": managed}


def provider_url(value):
    checked_url(value)
    parts = urlsplit(value)
    if "?" in value or "\\" in value or any(char.isspace() or ord(char) < 32 for char in value):
        raise SignInError("Invalid authority or callback address")
    try:
        parts.port  # Force validation of an explicitly supplied port.
    except ValueError:
        raise SignInError("Invalid authority or callback port") from None
    return value


def validate_settings(values):
    if type(values["enabled"]) is not bool:
        raise SignInError("Choose whether to enable OpenID Connect")
    if type(values.get("linkedOnly", False)) is not bool:
        raise SignInError("Choose whether to require linked OpenID Connect accounts")
    for key in ENVIRONMENT:
        value = values[key]
        if (not isinstance(value, str) or len(value) > 4096
                or any(ord(char) < 32 for char in value)):
            raise SignInError("Invalid OpenID Connect setting")
    for key in ("authority", "callbackAddress"):
        if values[key]:
            provider_url(values[key])
    if values["enabled"] and (not values["authority"] or not values["clientId"].strip()):
        raise SignInError("Enter the identity provider authority and client ID")


def save_settings(con, data):
    if set(data) - DEFAULT.keys():
        raise SignInError("Unknown OpenID Connect setting")
    con.execute("BEGIN IMMEDIATE")
    previous, revision = saved_settings(con)
    _, managed = environment_settings(previous)
    values = {**previous, **{key: value for key, value in data.items() if key not in managed}}
    effective, _ = environment_settings(values)
    validate_settings(effective)
    if effective["enabled"] and not con.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1").fetchone():
        if effective["linkedOnly"]:
            raise SignInError("Set up a local administrator before requiring linked OpenID Connect accounts")
        if "enabled" not in managed and "admin" not in role_groups().values():
            raise SignInError("Set up a Noctiflux administrator or an OpenID Connect administrator group before enabling sign-in")
    if values == previous:
        return False
    store_settings(con, values, revision + 1)
    con.execute("DELETE FROM oidc_transactions")
    con.execute("DELETE FROM oidc_sessions")
    return True


def store_settings(con, values, revision):
    con.execute("""INSERT INTO oidc_settings VALUES(1,?,?)
                   ON CONFLICT(id) DO UPDATE SET document=excluded.document,revision=excluded.revision""",
                (json.dumps(values), revision))


def role_groups():
    groups=json.loads(os.environ.get("NOCTIFLUX_OIDC_ROLE_GROUPS","{}"))
    if not isinstance(groups,dict) or any(not isinstance(k,str) or not k or v not in ROLES for k,v in groups.items()):
        raise SignInError("Invalid OIDC role configuration")
    return groups


def config(con=None, handler=None):
    saved, revision = saved_settings(con)
    values, _ = environment_settings(saved)
    validate_settings(values)
    if not values["enabled"]:
        raise SignInError("OpenID Connect is disabled")
    base = values["callbackAddress"]
    if not base and handler is not None and handler.headers.get("Host"):
        # The console validates Host against its loopback listener before dispatching.
        base = desk_gate.base_url(handler)
    callback = provider_url(base).rstrip("/") + "/oidc/callback"
    return dict(issuer=values["authority"], callback=callback, client=values["clientId"], secret=values["clientSecret"],
                group=values["requiredGroup"], roles=role_groups(), revision=revision, linkedOnly=values["linkedOnly"])


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args):
        return None


def fetch(url,fields=None,headers=None):
    request=Request(checked_url(url),data=urlencode(fields).encode() if fields is not None else None,
                    headers={"Accept":"application/json",**(headers or {})})
    try:
        with build_opener(NoRedirect()).open(request,timeout=7) as result:
            raw=result.read(1048577)
    except HTTPError as error:
        error.close()
        raise SignInError("Identity provider request failed") from None
    if len(raw)>1048576:
        raise SignInError("OIDC response is too large")
    parsed=json.loads(raw)
    if not isinstance(parsed,dict):
        raise SignInError("Invalid OIDC response")
    return parsed


def metadata(cfg):
    md=fetch(cfg["issuer"].rstrip("/")+"/.well-known/openid-configuration")
    if md.get("issuer")!=cfg["issuer"]:
        raise SignInError("Discovery issuer mismatch")
    for key in ("authorization_endpoint","token_endpoint","jwks_uri"):
        checked_url(md.get(key))
    return md


def redirect(handler,url,cookies):
    handler.send_response(303)
    handler.send_header("Cache-Control","no-store")
    handler.send_header("Referrer-Policy","no-referrer")
    for cookie in cookies:
        handler.send_header("Set-Cookie",cookie)
    handler.send_header("Location",url)
    handler.end_headers()


def hdr_cookie(key,value,path,lifetime,samesite,secure):
    return f"{key}={value}; Path={path}; Max-Age={lifetime}; HttpOnly; SameSite={samesite}"+("; Secure" if secure else "")


def begin(handler,con,cfg,md):
    requested = parse_qs(urlsplit(handler.path).query, max_num_fields=8).get("continue", ["/"])[0]
    continuation = "/"
    if requested.startswith("/draftboard/authorize?"):
        from draftboard import continuation_path
        continuation = continuation_path(parse_qs(urlsplit(requested).query, max_num_fields=8))
    state,nonce,browser,verifier=(secrets.token_urlsafe(32) for _ in range(4))
    challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    now=int(time.time())
    with con:
        con.execute("BEGIN IMMEDIATE")
        if config(con, handler) != cfg:
            raise SignInError("OpenID Connect configuration changed")
        con.execute("DELETE FROM oidc_transactions WHERE expires<=?",(now,))
        con.execute("""INSERT INTO oidc_transactions(state,browser,nonce,verifier,issuer,client,callback,expires,continuation)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                    (digest(state),digest(browser),nonce,verifier,cfg["issuer"],cfg["client"],cfg["callback"],now+600,
                     continuation))
    params=dict(response_type="code",client_id=cfg["client"],redirect_uri=cfg["callback"],
                scope="openid profile email"+(" groups" if cfg["group"] or cfg["roles"] else ""),
                state=state,nonce=nonce,code_challenge=challenge,code_challenge_method="S256")
    endpoint=md["authorization_endpoint"]
    redirect(handler,endpoint+("&" if urlsplit(endpoint).query else "?")+urlencode(params),
             [hdr_cookie("hf_oidc",browser,"/oidc",600,"Lax",cfg["callback"].startswith("https:"))])


def subject_valid(value):
    return (isinstance(value, str) and 0 < len(value) <= 255
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def identity_id(issuer, subject):
    return "oidc:" + digest(json.dumps([issuer, subject]))


def verified_claims(raw_token,jwks,cfg,nonce):
    try:
        import jwt
        header=jwt.get_unverified_header(raw_token)
        alg=header.get("alg")
        allowed=("RS256","RS384","RS512","PS256","PS384","PS512","ES256","ES384","ES512")
        if alg not in allowed:
            raise SignInError("Unsupported ID token algorithm")
        keys=[k for k in jwks["keys"] if isinstance(k,dict) and k.get("use","sig")=="sig"
              and (not header.get("kid") or k.get("kid")==header["kid"])
              and k.get("alg",alg)==alg and "verify" in k.get("key_ops",["verify"])]
        if len(keys)!=1:
            raise SignInError("Unknown or ambiguous signing key")
        public=jwt.PyJWK.from_dict(keys[0],algorithm=alg).key
        claims=jwt.decode(raw_token,public,algorithms=[alg],audience=cfg["client"],issuer=cfg["issuer"],
                          options={"require":["iss","sub","aud","exp","iat","nonce"]})
    except ImportError:
        raise SignInError("OIDC dependencies are unavailable") from None
    except (KeyError,TypeError,ValueError) as error:
        raise SignInError("Invalid identity token") from error
    except jwt.PyJWTError as error:
        raise SignInError("Identity token validation failed") from error
    if not isinstance(claims["nonce"],str) or not hmac.compare_digest(claims["nonce"].encode(),nonce.encode()):
        raise SignInError("ID token nonce mismatch")
    if isinstance(claims["aud"],list) and len(claims["aud"])>1 and "azp" not in claims:
        raise SignInError("Missing authorized party")
    if claims.get("azp",cfg["client"])!=cfg["client"]:
        raise SignInError("Authorized party mismatch")
    if not subject_valid(claims["sub"]):
        raise SignInError("Invalid identity subject")
    return claims


def userinfo(endpoint, access_token, subject):
    if not isinstance(access_token, str) or not access_token:
        raise SignInError("The provider did not return a UserInfo access token")
    profile = fetch(endpoint, headers={"Authorization": "Bearer " + access_token})
    if profile.get("sub") != subject:
        raise SignInError("The provider returned a different UserInfo subject")
    return profile


def identity(raw_token,jwks,cfg,nonce,access_token=None,userinfo_endpoint=None):
    claims=verified_claims(raw_token,jwks,cfg,nonce)
    groups=claims.get("groups",[])
    if "groups" not in claims and userinfo_endpoint and (cfg["group"] or cfg["roles"]):
        groups = userinfo(userinfo_endpoint, access_token, claims["sub"]).get("groups", [])
    if not isinstance(groups,list) or not all(isinstance(g,str) for g in groups):
        raise SignInError("Invalid identity groups")
    if cfg["group"] and cfg["group"] not in groups:
        raise SignInError("Required group is missing")
    assigned={cfg["roles"][g] for g in groups if g in cfg["roles"]}
    role=next((r for r in ("admin","operator","viewer") if r in assigned),"viewer")
    return claims["sub"], role


def exchange(cfg,md,code,verifier):
    fields=dict(grant_type="authorization_code",code=code,redirect_uri=cfg["callback"],code_verifier=verifier)
    headers={}
    if cfg["secret"]:
        methods=md.get("token_endpoint_auth_methods_supported",["client_secret_basic"])
        if "client_secret_basic" in methods:
            credentials=quote_plus(cfg["client"])+":"+quote_plus(cfg["secret"])
            headers["Authorization"]="Basic "+base64.b64encode(credentials.encode()).decode()
        elif "client_secret_post" in methods:
            fields.update(client_id=cfg["client"],client_secret=cfg["secret"])
        else:
            raise SignInError("Provider client authentication is unsupported")
    else:
        fields["client_id"]=cfg["client"]
    return fetch(md["token_endpoint"],fields,headers)


def callback(handler,con,cfg,*,observe=None):
    params=parse_qs(urlsplit(handler.path).query,max_num_fields=12)
    if any(len(params.get(k,[]))!=1 for k in ("state","code")):
        raise SignInError("Missing callback parameters")
    browser=cookie_value(handler,"hf_oidc")
    if not browser:
        raise SignInError("Missing login cookie")
    con.execute("BEGIN IMMEDIATE")
    active = """FROM oidc_transactions WHERE state=? AND browser=? AND expires>?
        AND issuer=? AND client=? AND callback=?"""
    parameters = digest(params["state"][0]),digest(browser),time.time(),cfg["issuer"],cfg["client"],cfg["callback"]
    if getattr(con, "native_dml_returning", True):
        row = con.execute("DELETE " + active + " RETURNING nonce,verifier,continuation", parameters).fetchone()
    else:
        row = con.execute("SELECT nonce,verifier,continuation " + active, parameters).fetchone()
        if row:
            con.execute("DELETE " + active, parameters)
    con.commit()
    if not row:
        raise SignInError("Invalid or expired login state")
    md=metadata(cfg)
    tokens=exchange(cfg,md,params["code"][0],row[1])
    subject,role=identity(tokens["id_token"], fetch(md["jwks_uri"]), cfg, row[0],
                          tokens.get("access_token"), md.get("userinfo_endpoint"))
    user = identity_id(cfg["issuer"], subject)
    token=secrets.token_urlsafe(32)
    now = time.time()
    with con:
        con.execute("BEGIN IMMEDIATE")
        if config(con, handler) != cfg:
            raise SignInError("OpenID Connect configuration changed")
        linked = con.execute("""SELECT name,role FROM oidc_links JOIN users ON name=oidc_links.user
                                WHERE issuer=? AND subject=?""", (cfg["issuer"], subject)).fetchone()
        if linked:
            account, role = linked
        elif cfg["linkedOnly"]:
            raise SignInError("The OpenID Connect account is not linked")
        else:
            account = None
        session = console_sessions.issue(con, token, now)
        con.execute("DELETE FROM oidc_sessions WHERE expires<=?", (now,))
        con.execute("INSERT INTO oidc_sessions(id,user,role,expires,context,account,subject) VALUES(?,?,?,?,?,?,?)",
                    (session.key, user, role, session.deadline / 1000, session_context(cfg), account, subject))
        desk_visits.opened(con, session.key, now, handler)
        if observe is None:
            con.execute("INSERT INTO audit(user,action) VALUES(?,?)",(account or user,"OIDC sign in"))
        else:
            observe(account or user,role)
    secure=cfg["callback"].startswith("https:")
    redirect(handler,row[2],[hdr_cookie("hf_oidc","","/oidc",0,"Lax",secure),
                          console_sessions.cookie(con, session, secure=secure, same_site="Lax")])


def handle(handler,con,*,observe=None):
    if hasattr(handler,"requestline") and handler.path.partition("?")[0]=="/oidc/callback":
        handler.requestline="GET /oidc/callback "+handler.request_version
    if not enabled(con):
        return handler.send_error(404)
    try:
        cfg=config(con, handler)
        if handler.path.partition("?")[0]=="/oidc/login":
            return begin(handler,con,cfg,metadata(cfg))
        return callback(handler,con,cfg,observe=observe)
    except (SignInError,ValueError,KeyError,TypeError,URLError,TimeoutError,OSError):
        return handler.send_error(401,"OIDC sign-in failed")
