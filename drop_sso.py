"""FileDrop account sign-in through Google, Microsoft, or an OpenID provider."""

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import drop_accounts as accounts
import drop_pictures
import oidc_login


STORAGE_SCHEMAS = (
    ("drop_sso_settings", """CREATE TABLE IF NOT EXISTS drop_sso_settings(
        provider TEXT PRIMARY KEY, document TEXT NOT NULL, revision TEXT NOT NULL)"""),
    ("drop_sso_transactions", """CREATE TABLE IF NOT EXISTS drop_sso_transactions(
        state TEXT PRIMARY KEY, provider TEXT NOT NULL, browser TEXT NOT NULL, nonce TEXT NOT NULL,
        verifier TEXT NOT NULL, context TEXT NOT NULL, expires REAL NOT NULL)"""),
    ("drop_sso_links", """CREATE TABLE IF NOT EXISTS drop_sso_links(
        user_id TEXT PRIMARY KEY, provider TEXT NOT NULL, issuer TEXT NOT NULL, subject TEXT NOT NULL,
        UNIQUE(provider,issuer,subject))"""),
    (drop_pictures.TABLE, drop_pictures.SCHEMA),
)
LABELS = {"google": "Google", "microsoft": "Microsoft", "custom": "Custom"}
FIXED = {
    "google": {
        "issuer": "https://accounts.google.com",
        "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_endpoint": "https://oauth2.googleapis.com/token",
        "userinfo_endpoint": "https://www.googleapis.com/oauth2/v3/userinfo",
        "scope": "openid profile email",
    },
    "microsoft": {
        "issuer": "https://login.microsoftonline.com",
        "authorization_endpoint": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token_endpoint": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "userinfo_endpoint": "https://graph.microsoft.com/v1.0/me",
        "scope": "https://graph.microsoft.com/user.read",
    },
}
EMPTY = {"enabled": False, "name": "", "authority": "", "client": "", "secret": ""}
FLOW_SECONDS = 600
STATE = re.compile(r"[A-Za-z0-9_-]{43}")


class AccountUnavailable(ValueError):
    pass


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema)


def settings(con):
    configured = {
        provider: {**EMPTY, "name": label, "revision": ""}
        for provider, label in LABELS.items()
    }
    configured["custom"]["allow_unverified_email"] = False
    for provider, raw, revision in con.execute("SELECT provider,document,revision FROM drop_sso_settings"):
        if provider in configured:
            configured[provider].update(json.loads(raw), revision=revision)
    return configured


def admin(con):
    return {
        provider: {key: value for key, value in cfg.items() if key not in ("secret", "revision")}
        | {"hasSecret": bool(cfg["secret"])}
        for provider, cfg in settings(con).items()
    }


def choices(con):
    return [{"id": provider, "name": cfg["name"]} for provider, cfg in settings(con).items() if cfg["enabled"]]


def configure(con, obj):
    provider = obj.get("provider")
    enabled, clear = obj.get("enabled"), obj.get("clearSecret", False)
    if not isinstance(provider, str) or provider not in LABELS or type(enabled) is not bool or type(clear) is not bool:
        raise ValueError("Choose a FileDrop sign-in provider and its enabled state")
    previous = settings(con)[provider]
    values = {"enabled": enabled}
    for field, limit in (("name", 100), ("authority", 2048), ("client", 1024), ("secret", 4096)):
        value = obj.get(field, previous[field])
        if not isinstance(value, str) or len(value) > limit or any(ord(char) < 32 for char in value):
            raise ValueError("Invalid FileDrop sign-in setting")
        values[field] = value.strip()
    values["secret"] = "" if clear else values["secret"] or previous["secret"]
    if provider in FIXED:
        values.update(name=LABELS[provider], authority="")
    else:
        allow_unverified = obj.get("allow_unverified_email", previous["allow_unverified_email"])
        if type(allow_unverified) is not bool:
            raise ValueError("Choose whether to allow unverified provider email")
        values["allow_unverified_email"] = allow_unverified
        if values["authority"]:
            oidc_login.provider_url(values["authority"])
    if enabled and (not all(values[field] for field in ("name", "client", "secret")) or
                    (provider == "custom" and not values["authority"])):
        raise ValueError("Enter the provider name, authority and credentials")
    if any(previous[key] != value for key, value in values.items()):
        con.execute("""INSERT INTO drop_sso_settings(provider,document,revision) VALUES(?,?,?)
                    ON CONFLICT(provider) DO UPDATE SET document=excluded.document,revision=excluded.revision""",
                    (provider,json.dumps(values),uuid4().hex))
        con.execute("DELETE FROM drop_sso_transactions WHERE provider=?",(provider,))


def config(con, handler, provider):
    policy=accounts.policy(con)
    cfg=settings(con).get(provider)
    if not cfg or not cfg["enabled"] or not policy["portal_enabled"] or not policy["required"]:
        return None
    return {**cfg, "callback": handler.origin()+"/signin-"+provider}


def metadata(provider, cfg):
    if provider in FIXED:
        return {**FIXED[provider], "token_endpoint_auth_methods_supported": ["client_secret_post"]}
    suffix="/.well-known/openid-configuration"
    authority=cfg["authority"]
    url=authority if authority.endswith(suffix) else authority.rstrip("/")+suffix
    document=oidc_login.fetch(url)
    issuer=oidc_login.provider_url(document.get("issuer"))
    if issuer.rstrip("/") != url.removesuffix(suffix).rstrip("/"):
        raise oidc_login.SignInError("Discovery issuer mismatch")
    method="client_secret_basic" if "jwks_uri" in document else "client_secret_post"
    result={"issuer":issuer,"scope":"openid profile email",
            "token_endpoint_auth_methods_supported":
                document.get("token_endpoint_auth_methods_supported",[method])}
    for field in ("authorization_endpoint","token_endpoint","userinfo_endpoint","jwks_uri"):
        if field in document:
            result[field]=oidc_login.checked_url(document[field])
    if not all(field in result for field in ("authorization_endpoint","token_endpoint")):
        raise oidc_login.SignInError("Missing OpenID Connect endpoints")
    if not ("userinfo_endpoint" in result or "jwks_uri" in result):
        raise oidc_login.SignInError("Missing OpenID Connect identity source")
    return result


def context(cfg, endpoints):
    return oidc_login.digest(json.dumps([cfg["revision"],cfg["callback"],endpoints],sort_keys=True))


def state_cookie(cfg, state, browser, lifetime):
    return oidc_login.hdr_cookie(
        "hf_drop_sso_"+state,browser,urlsplit(cfg["callback"]).path,lifetime,"Lax",cfg["callback"].startswith("https:"))


def start(handler,con):
    try:
        length=int(handler.headers.get("Content-Length","0"))
        if handler.headers.get_content_type()!="application/x-www-form-urlencoded" or not 0<length<=8192:
            return handler.send_error(400)
        fields=parse_qs(handler.rfile.read(length).decode(),max_num_fields=8)
        proof=fields.get("__RequestVerificationToken",[""])[0]
        browser_token=accounts.cookie_token(handler,"hf_login")
        if not browser_token or not hmac.compare_digest(proof.encode(),accounts.form_token(browser_token).encode()):
            return handler.send_error(400)
        provider=fields.get("provider",[""])[0]
        cfg=config(con,handler,provider)
        if cfg is None:
            return handler.send_error(404)
        endpoints=metadata(provider,cfg)
        state,browser,nonce,verifier=(secrets.token_urlsafe(32) for _ in range(4))
        now=time.time()
        with con:
            con.execute("BEGIN IMMEDIATE")
            if config(con,handler,provider)!=cfg:
                raise oidc_login.SignInError("Provider settings changed")
            con.execute("DELETE FROM drop_sso_transactions WHERE expires<=?",(now,))
            con.execute("""INSERT INTO drop_sso_transactions(state,provider,browser,nonce,verifier,context,expires)
                        VALUES(?,?,?,?,?,?,?)""",(oidc_login.digest(state),provider,oidc_login.digest(browser),nonce,
                                                verifier,context(cfg,endpoints),now+FLOW_SECONDS))
        params=dict(response_type="code",client_id=cfg["client"],redirect_uri=cfg["callback"],
                    scope=endpoints["scope"],state=state,code_challenge_method="S256",
                    code_challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode())
        if provider=="custom":
            params["nonce"]=nonce
        endpoint=endpoints["authorization_endpoint"]
        return oidc_login.redirect(handler,endpoint+("&" if urlsplit(endpoint).query else "?")+urlencode(params),
                                   [state_cookie(cfg,state,browser,FLOW_SECONDS)])
    except (OSError, ValueError, TypeError, KeyError):
        return oidc_login.redirect(handler,"/login/invalid-identity-provider",[])


def profile(provider,cfg,endpoints,tokens,nonce):
    claims={}
    allows_unverified = provider == "custom" and cfg.get("allow_unverified_email") is True
    if provider=="custom" and "id_token" in tokens:
        if "jwks_uri" not in endpoints:
            raise oidc_login.SignInError("Missing provider signing keys")
        claims=oidc_login.verified_claims(tokens["id_token"],oidc_login.fetch(endpoints["jwks_uri"]),
                                         {**cfg,"issuer":endpoints["issuer"]},nonce)
    if not allows_unverified and claims.get("email_verified") in (False,"false"):
        raise oidc_login.SignInError("Provider email is unverified")
    if "userinfo_endpoint" in endpoints:
        access_token=tokens.get("access_token")
        if not isinstance(access_token,str) or not re.fullmatch(r"[!-~]{1,16384}",access_token):
            raise oidc_login.SignInError("Missing provider access token")
        info=oidc_login.fetch(endpoints["userinfo_endpoint"],headers={"Authorization":"Bearer "+access_token})
        if claims and info.get("sub")!=claims["sub"]:
            raise oidc_login.SignInError("UserInfo subject mismatch")
        if not allows_unverified and info.get("email_verified") in (False,"false"):
            raise oidc_login.SignInError("Provider email is unverified")
        claims={**claims,**info}
    if provider=="microsoft":
        return claims.get("id"),claims.get("mail") or claims.get("userPrincipalName"),claims.get("displayName"),claims.get("picture")
    return (claims.get("sub") or claims.get("id"),claims.get("email"),
            claims.get("name") or claims.get("given_name"),claims.get("picture"))


def account(con,provider,issuer,subject,email,name):
    if not oidc_login.subject_valid(subject) or not isinstance(email,str):
        raise oidc_login.SignInError("Missing provider identity")
    email=email.strip().casefold()
    if len(email)>254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",email):
        raise oidc_login.SignInError("Invalid provider email")
    identity=(provider,issuer,subject)
    lookup = """SELECT u.id,u.email,u.enabled FROM drop_users u
                JOIN drop_sso_links s ON u.id=s.user_id
                WHERE s.provider=? AND s.issuer=? AND s.subject=?"""
    match = con.execute(lookup, identity).fetchone()
    if match:
        if match[1]!=email:
            raise AccountUnavailable("user-already-exists")
        if not match[2]:
            raise AccountUnavailable("user-disabled")
        return match[0]
    if con.execute("SELECT 1 FROM drop_users WHERE email=?",(email,)).fetchone():
        raise AccountUnavailable("user-already-exists")
    policy=accounts.policy(con)
    if not policy["allow_registrations"]:
        raise AccountUnavailable("registration-not-allowed")
    uid,now=uuid4().hex,int(time.time())
    name=(name.strip()[:200] if isinstance(name,str) else "") or email
    con.execute("""INSERT INTO drop_users(id,email,name,enabled,tokens,created,last_grant)
                VALUES(?,?,?,1,?,?,?)""",(uid,email,name,policy["initial_tokens"],now,now))
    con.execute("INSERT INTO drop_sso_links(user_id,provider,issuer,subject) VALUES(?,?,?,?)",(uid,*identity))
    return uid


def refresh_picture(con,handler,provider,cfg,issuer,uid,source):
    if not isinstance(source,str) or not source:
        return
    saved = "SELECT mime,data FROM drop_sso_pictures WHERE user_id=?"
    previous = con.execute(saved,(uid,)).fetchone()
    result = drop_pictures.download(source,issuer if provider=="custom" else None)
    if result is None or result == previous:
        return
    with con:
        con.execute("BEGIN IMMEDIATE")
        if config(con,handler,provider)!=cfg or con.execute(saved,(uid,)).fetchone()!=previous:
            return
        if not con.execute("SELECT 1 FROM drop_users WHERE id=? AND enabled<>0",(uid,)).fetchone():
            return
        con.execute("""INSERT INTO drop_sso_pictures(user_id,mime,data) VALUES(?,?,?)
                    ON CONFLICT(user_id) DO UPDATE SET mime=excluded.mime,data=excluded.data""",(uid,*result))
        con.execute("UPDATE drop_users SET modified=? WHERE id=?",(time.time(),uid))


def callback(handler,con,provider):
    cfg=config(con,handler,provider)
    if cfg is None:
        return handler.send_error(404)
    cookies=[]
    location="/login/invalid-identity-provider"
    try:
        params=parse_qs(urlsplit(handler.path).query,max_num_fields=12)
        states=params.get("state",[])
        codes=params.get("code",[])
        if len(states)!=1 or not STATE.fullmatch(states[0]):
            raise oidc_login.SignInError("Missing provider state")
        state=states[0]
        browser=accounts.cookie_token(handler,"hf_drop_sso_"+state)
        if not STATE.fullmatch(browser):
            raise oidc_login.SignInError("Missing browser correlation")
        cookies.append(state_cookie(cfg,state,"",0))
        key=oidc_login.digest(state)
        with con:
            con.execute("BEGIN IMMEDIATE")
            row=con.execute("""SELECT nonce,verifier,context FROM drop_sso_transactions
                            WHERE state=? AND provider=? AND browser=? AND expires>?""",
                            (key,provider,oidc_login.digest(browser),time.time())).fetchone()
            if row:
                con.execute("DELETE FROM drop_sso_transactions WHERE state=?",(key,))
        if not row or len(codes)!=1 or not codes[0] or len(codes[0])>4096 or "error" in params:
            raise oidc_login.SignInError("Invalid or expired provider callback")
        endpoints=metadata(provider,cfg)
        if row[2]!=context(cfg,endpoints):
            raise oidc_login.SignInError("Provider endpoints changed during sign-in")
        tokens=oidc_login.exchange(cfg,endpoints,codes[0],row[1])
        subject,email,name,picture=profile(provider,cfg,endpoints,tokens,row[0])
        with con:
            con.execute("BEGIN IMMEDIATE")
            if config(con,handler,provider)!=cfg:
                raise oidc_login.SignInError("Provider settings changed")
            uid=account(con,provider,endpoints["issuer"],subject,email,name)
            session=accounts.issue_session(con,uid,accounts.policy(con))
        refresh_picture(con,handler,provider,cfg,endpoints["issuer"],uid,picture)
        cookies.append(handler.session_cookie("hf_drop",session))
        location="/"
    except AccountUnavailable as error:
        location="/login/"+str(error)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return oidc_login.redirect(handler,location,cookies)
