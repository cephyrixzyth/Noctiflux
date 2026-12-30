"""FileDrop form accounts, sessions and token balances."""
from html import escape
import hashlib
import hmac
import json
from ipaddress import ip_address
import re
import secrets
import string
import time
import unicodedata
import uuid
from http.client import HTTPException
from urllib.parse import urlsplit
from http.cookies import SimpleCookie

import auth
import oidc_login
import console_sessions
import forms_security

PERIODS = {"day":86400,"week":604800}
CAPTCHA_VERIFY = "https://api.hcaptcha.com/siteverify"
PORTAL_POLICY_COLUMNS = {
    "captcha_site": "TEXT NOT NULL DEFAULT ''",
    "captcha_secret": "TEXT NOT NULL DEFAULT ''",
    "portal_enabled": "INTEGER NOT NULL DEFAULT 1",
    "session_minutes": "INTEGER NOT NULL DEFAULT 30",
    "grant_enabled": "INTEGER",
    "custom_port": "INTEGER",
    "blocked_domains": "TEXT",
}
# Providers of throwaway addresses. This list counts until an administrator saves another one.
THROWAWAY = """
0-mail.com 10minutemail.com 10minutemail.net 1secmail.com 1secmail.net 1secmail.org 20minutemail.com 33mail.com anonbox.net
burnermail.io byom.de crazymailing.com cs.email deadaddress.com discard.email discardmail.com dispostable.com dropmail.me
emailfake.com emailondeck.com fakeinbox.com fakemail.net fakemailgenerator.com getairmail.com getnada.com grr.la guerrillamail.biz
guerrillamail.com guerrillamail.de guerrillamail.info guerrillamail.net guerrillamail.org guerrillamailblock.com harakirimail.com
incognitomail.org inboxkitten.com jetable.org linshiyouxiang.net mail-temp.com mail.tm mailcatch.com maildrop.cc mailexpire.com
mailinator.com mailinator.net mailnesia.com mailnull.com mailpoof.com mailsac.com meltmail.com minuteinbox.com mintemail.com moakt.cc
moakt.com mohmal.com mytemp.email mytrashmail.com nada.email nowmymail.com sharklasers.com spam4.me spambog.com spambox.us spamex.com
spamgourmet.com spamhole.com temp-mail.io temp-mail.org tempail.com tempinbox.com tempmail.com tempmail.net tempmail.plus tempmailo.com
tempr.email throwawaymail.com tmail.ws tmailor.com tmpmail.net tmpmail.org trash-mail.com trashmail.com trashmail.de trashmail.net
wegwerfemail.de wegwerfmail.de wegwerfmail.net yopmail.com yopmail.fr yopmail.net
""".split()
GRANT_SETTINGS = "UPDATE drop_policy SET grant_enabled=?,grant_size=?,cap=?,period=? WHERE id=1"


def setup(con):
    con.executescript("""
      CREATE TABLE IF NOT EXISTS drop_policy(id INTEGER PRIMARY KEY,required INTEGER DEFAULT 0,
        minlength INTEGER DEFAULT 8,digit INTEGER DEFAULT 0,mixed INTEGER DEFAULT 0,special INTEGER DEFAULT 0,
        initial_tokens INTEGER DEFAULT 0, grant_size INTEGER DEFAULT 0, cap INTEGER DEFAULT 100,period TEXT DEFAULT 'day');
      INSERT OR IGNORE INTO drop_policy(id) VALUES(1);
      CREATE TABLE IF NOT EXISTS drop_users(id TEXT PRIMARY KEY,email TEXT UNIQUE COLLATE NOCASE,name TEXT,
        salt BLOB,digest BLOB,enabled INTEGER,tokens INTEGER,created INTEGER,last_grant INTEGER);
      CREATE TABLE IF NOT EXISTS drop_sessions(id TEXT PRIMARY KEY,user TEXT,expires INTEGER);
      CREATE TABLE IF NOT EXISTS drop_registrations(code TEXT PRIMARY KEY,email TEXT,name TEXT,salt BLOB,digest BLOB,expires INTEGER);
      CREATE TABLE IF NOT EXISTS drop_resets(digest TEXT PRIMARY KEY,user TEXT,expires INTEGER);
      CREATE TABLE IF NOT EXISTS drop_prices(flow INTEGER PRIMARY KEY,cost INTEGER);
      CREATE TABLE IF NOT EXISTS drop_owners(job TEXT PRIMARY KEY,user TEXT,cost INTEGER);
    """)
    if "modified" not in {row[1] for row in con.execute("PRAGMA table_info(drop_users)")}:
        con.execute("ALTER TABLE drop_users ADD COLUMN modified REAL")
    columns={row[1] for row in con.execute("PRAGMA table_info(drop_policy)")}
    if "verify_email" not in columns:
        con.execute("ALTER TABLE drop_policy ADD COLUMN verify_email INTEGER NOT NULL DEFAULT 0")
    if "purchase_url" not in columns:
        con.execute("ALTER TABLE drop_policy ADD COLUMN purchase_url TEXT NOT NULL DEFAULT ''")
    if "purchase_popup" not in columns:
        con.execute("ALTER TABLE drop_policy ADD COLUMN purchase_popup INTEGER NOT NULL DEFAULT 0")
    if "allow_registrations" not in columns:
        con.execute("ALTER TABLE drop_policy ADD COLUMN allow_registrations INTEGER NOT NULL DEFAULT 1")
    for name, definition in PORTAL_POLICY_COLUMNS.items():
        if name not in columns:
            con.execute(f"ALTER TABLE drop_policy ADD COLUMN {name} {definition}")
    console_sessions.setup(con)
    forms_security.setup(con)
    console_sessions.retire_with(con, "drop_sessions")
    import drop_sso
    drop_sso.setup(con)


def records(cursor):
    keys=[f[0] for f in cursor.description]
    return [dict(zip(keys,row)) for row in cursor]


def policy(con):
    result=records(con.execute("SELECT * FROM drop_policy"))[0]
    result["verify_email"]=bool(result["verify_email"])
    enabled=result["grant_enabled"]
    result["grant_enabled"]=bool(result["grant_size"] if enabled is None else enabled)
    if result["blocked_domains"] is None:
        result["blocked_domains"]="\n".join(THROWAWAY)
    return result


def portal_enabled(con):
    return bool(con.execute("SELECT portal_enabled FROM drop_policy WHERE id=1").fetchone()[0])


def number(value, maximum=1000000000):
    if type(value) is not int or not 0<=value<=maximum:
        raise ValueError("Enter a nonnegative whole number within the supported range")
    return value


def grant_values(obj):
    period=obj.get("period")
    if type(period) is int and 60<=period<=2147483647:
        period=str(period)
    elif not isinstance(period,str) or period not in PERIODS:
        raise ValueError("Grant interval must be at least 60 whole minutes")
    return number(obj.get("grant_size")),number(obj.get("cap")),period


def set_price(con, flow, cost):
    con.execute("""INSERT INTO drop_prices(flow,cost) VALUES(?,?)
                    ON CONFLICT(flow) DO UPDATE SET cost=excluded.cost""", (flow, cost))


def configure(con,obj):
    action=obj["action"]
    if action=="policy":
        flags=[obj[k] for k in ("required","digit","mixed","special")]
        if any(type(flag) is not bool for flag in flags):
            raise ValueError("Invalid account policy")
        verification=obj.get("verify_email")
        if verification is not None and type(verification) is not bool:
            raise ValueError("Invalid email verification setting")
        registrations=obj.get("allow_registrations")
        if "allow_registrations" in obj and type(registrations) is not bool:
            raise ValueError("Invalid registration setting")
        length=number(obj["minlength"],256)
        legacy_grants=grant_values(obj) if {"grant_size","cap","period"}.intersection(obj) else None
        if length<1:
            raise ValueError("Invalid password length")
        con.execute("""UPDATE drop_policy SET required=?,digit=?,mixed=?,special=?,minlength=?,
                    initial_tokens=?,verify_email=COALESCE(?,verify_email),allow_registrations=COALESCE(?,allow_registrations)""",
                    (*flags,length,number(obj["initial_tokens"]),verification,registrations))
        if legacy_grants is not None:
            con.execute(GRANT_SETTINGS,(None,*legacy_grants))
    elif action=="auto-tokens":
        enabled=obj.get("enabled")
        if type(enabled) is not bool:
            raise ValueError("Choose whether to grant FileDrop tokens automatically")
        con.execute(GRANT_SETTINGS,(enabled,*grant_values(obj)))
    elif action=="general":
        enabled, minutes = obj.get("enabled"), obj.get("session_minutes")
        if type(enabled) is not bool or type(minutes) is not int or not 1 <= minutes <= (1 << 31) - 1:
            raise ValueError("Choose whether FileDrop is enabled and enter a positive whole number of minutes")
        if "custom_port" in obj:
            port = obj["custom_port"]
            if port is not None and (type(port) is not int or not 1 <= port <= 65535):
                raise ValueError("Enter a FileDrop port from 1 to 65535 or leave the port blank")
            con.execute("UPDATE drop_policy SET custom_port=? WHERE id=1", (port,))
        con.execute("UPDATE drop_policy SET portal_enabled=?,session_minutes=? WHERE id=1",(enabled,minutes))
    elif action=="registration-captcha":
        site, secret = obj.get("site"), obj.get("secret")
        if not isinstance(site, str) or (secret is not None and not isinstance(secret, str)):
            raise ValueError("Enter an hCaptcha site ID and secret")
        site = site.strip()
        secret = (secret or "").strip()
        if not site:
            secret = ""
        elif not secret:
            current = policy(con)
            if site != current["captcha_site"] or not current["captcha_secret"]:
                raise ValueError("Enter the secret for this hCaptcha site ID")
            secret = current["captcha_secret"]
        if any(not re.fullmatch(r"[!-~]{1,512}", value) for value in (site, secret) if value):
            raise ValueError("Enter a valid hCaptcha site ID and secret")
        con.execute("UPDATE drop_policy SET captcha_site=?,captcha_secret=? WHERE id=1",(site,secret))
    elif action=="blocked-domains":
        text=obj.get("domains")
        if not isinstance(text,str) or len(text)>200000:
            raise ValueError("Enter the blocked email domains, one per line")
        domains=sorted({word.lstrip("@.").rstrip(".") for word in re.split(r"[\s,;]+",text.casefold())}-{""})
        for domain in domains:
            if not re.fullmatch(r"[^@/\\:]+\.[^@/\\:.]+",domain):
                raise ValueError(f"{domain[:100]} is not an email domain, such as example.com")
        con.execute("UPDATE drop_policy SET blocked_domains=? WHERE id=1",("\n".join(domains),))
    elif action=="purchase":
        url=obj.get("url")
        popup=obj.get("popup")
        if not isinstance(url,str) or type(popup) is not bool:
            raise ValueError("Invalid purchase link settings")
        url=url.strip()
        if url and (urlsplit(url).scheme not in ("http","https") or not urlsplit(url).hostname):
            raise ValueError("Enter an HTTP or HTTPS purchase URL")
        con.execute("UPDATE drop_policy SET purchase_url=?,purchase_popup=?",(url,popup))
    elif action=="price":
        if not con.execute("SELECT 1 FROM flows WHERE id=?",(obj["flow"],)).fetchone():
            raise ValueError("Unknown blueprint")
        set_price(con, obj["flow"], number(obj["cost"]))
    elif action=="user":
        if type(obj["enabled"]) is not bool:
            raise ValueError("Invalid enabled setting")
        if not con.execute("UPDATE drop_users SET enabled=?,tokens=?,modified=? WHERE id=?",
                           (obj["enabled"],number(obj["tokens"]),time.time(),obj["id"])).rowcount:
            raise ValueError("Unknown FileDrop user")
        if not obj["enabled"]:
            con.execute('DELETE FROM drop_sessions WHERE "user"=?',(obj["id"],))
    else:
        raise ValueError("Unknown account setting")


def password_credentials(cfg,password):
    if not isinstance(password,str):
        raise ValueError("Enter a password")
    units=password.encode("utf-16-le")
    if not password or len(units)//2 < cfg["minlength"]:
        raise ValueError(f"Needs to be at least {cfg['minlength']} characters.")
    categories={unicodedata.category(chr(units[i] | units[i+1]<<8)) for i in range(0,len(units),2)}
    if cfg["mixed"] and "Lu" not in categories:
        raise ValueError("At least one uppercase character is required.")
    if cfg["mixed"] and "Ll" not in categories:
        raise ValueError("At least one lowercase character is required.")
    if cfg["digit"] and "Nd" not in categories:
        raise ValueError("At least one digit is required.")
    if cfg["special"] and not categories.difference({"Lu","Ll","Nd"}):
        raise ValueError("At least one special character is required.")
    salt=secrets.token_bytes(16)
    hashed=hashlib.scrypt(password.encode(),salt=salt,n=16384,r=8,p=1)
    return salt,hashed


def blocked_domain(cfg,domain):
    """Whether the domain of an address, or one above it, is on the list."""
    names=domain.casefold().rstrip(".").split(".")
    return not {".".join(names[at:]) for at in range(len(names))}.isdisjoint(cfg["blocked_domains"].split())


def verify_captcha(site, secret, response, address):
    if not secret or not isinstance(response, str) or not re.fullmatch(r"[!-~]{1,4096}", response):
        raise ValueError("hCaptcha is invalid.")
    fields = dict(sitekey=site, secret=secret, response=response)
    if address and ip_address(address).is_global:
        fields["remoteip"] = address
    try:
        verified = oidc_login.fetch(CAPTCHA_VERIFY, fields)
    except (OSError, ValueError, HTTPException):
        raise ValueError("hCaptcha is invalid.") from None
    if verified.get("success") is not True:
        raise ValueError("hCaptcha is invalid.")


def register(con, email, name, password, *, base_url=None, send=None, captcha=None, address=None):
    cfg=policy(con)
    email=email.strip().casefold()
    if not cfg["portal_enabled"] or not cfg["required"]:
        raise ValueError("Portal accounts are disabled")
    if not cfg["allow_registrations"]:
        raise ValueError("Registration is closed")
    if not email or not password:
        raise ValueError("Email or password is empty.")
    salt,hashed=password_credentials(cfg,password)
    if len(email)>254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",email):
        raise ValueError("Email address is invalid.")
    if blocked_domain(cfg,email.rsplit("@",1)[1]):
        raise ValueError("Email address is invalid.")
    if len(name)>200:
        raise ValueError("Display name must be at most 200 characters.")
    # Verify remotely before acquiring the registration write lock.
    if cfg["captcha_site"]:
        verify_captcha(cfg["captcha_site"],cfg["captcha_secret"],captcha,address)
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    latest = policy(con)
    fields = ("portal_enabled", "required", "allow_registrations", "minlength", "digit", "mixed",
              "special", "captcha_site", "captcha_secret")
    if any(latest[field] != cfg[field] for field in fields):
        raise ValueError("Registration settings changed. Please try again.")
    cfg = latest
    now=int(time.time())
    if con.execute("SELECT 1 FROM drop_users WHERE email=?",(email,)).fetchone():
        return False
    if cfg["verify_email"]:
        if not base_url or not send:
            raise ValueError("Email confirmation is required")
        code=str(uuid.uuid4())
        con.execute("DELETE FROM drop_registrations WHERE expires<=?",(now,))
        con.execute("INSERT INTO drop_registrations VALUES(?,?,?,?,?,?)",(token_hash(code),email,name,salt,hashed,now+7200))
        # Release the write lock before the mail server is contacted.
        con.commit()
        url=f"{base_url}/auth/register/{code}"
        html=f'<p>Complete your submission portal registration.</p><p><a href="{escape(url)}">Complete Registration</a></p>'
        if send([email],"Submission portal registration",f"Complete your registration at {url}",html_body=html)!=1:
            con.execute("DELETE FROM drop_registrations WHERE digest=?",(token_hash(code),))
            con.commit()
            raise ValueError("Confirmation email could not be sent")
        return False
    created=con.execute("""INSERT INTO drop_users(id,email,name,salt,digest,enabled,tokens,created,last_grant) VALUES(?,?,?,?,?,1,?,?,?)
                           ON CONFLICT DO NOTHING""",
                        (uuid.uuid4().hex,email,name,salt,hashed,cfg["initial_tokens"],now,now))
    return bool(created.rowcount)


def confirm_registration(con,code):
    con.execute("BEGIN IMMEDIATE")
    cfg=policy(con)
    if not cfg["portal_enabled"] or not cfg["required"] or not cfg["allow_registrations"]:
        return "Registrations are currently closed."
    now=int(time.time())
    row=con.execute("SELECT email,name,salt,digest FROM drop_registrations WHERE code=? AND expires>?",(token_hash(code),now)).fetchone()
    if not row:
        return "This confirmation link is invalid or has expired."
    con.execute("DELETE FROM drop_registrations WHERE email=?",(row[0],))
    created=con.execute("INSERT OR IGNORE INTO drop_users(id,email,name,salt,digest,enabled,tokens,created,last_grant) VALUES(?,?,?,?,?,1,?,?,?)",(uuid.uuid4().hex,*row,cfg["initial_tokens"],now,now))
    return "Registration successful!" if created.rowcount else "Registration unavailable for this address"


def password_matches(password, salt, expected):
    hashed = auth.hash_password(password, salt if salt is not None else bytes(16))
    return expected is not None and hmac.compare_digest(hashed, expected)


def login(con,email,password):
    row=con.execute("SELECT id,salt,digest,enabled FROM drop_users WHERE email=?",(email.strip().casefold(),)).fetchone()
    salt, expected = row[1:3] if row else (None, None)
    verified = password_matches(password, salt, expected)
    if not row or not row[3] or not verified:
        raise ValueError("Sign-in failed")
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    cfg = policy(con)
    current = con.execute("SELECT salt,digest,enabled FROM drop_users WHERE id=?", (row[0],)).fetchone()
    if not cfg["portal_enabled"] or not current or tuple(current) != tuple(row[1:]):
        raise ValueError("Sign-in failed")
    return issue_session(con,row[0],cfg)


def issue_session(con,user_id,cfg):
    token = secrets.token_urlsafe(32)
    now = time.time()
    session = console_sessions.issue(con,token,now,seconds=(cfg["session_minutes"] or 30)*60)
    con.execute("DELETE FROM drop_sessions WHERE expires<=?",(now,))
    con.execute("INSERT INTO drop_sessions VALUES(?,?,?)",(session.key,user_id,session.deadline/1000))
    return console_sessions.signed_value(con,session)


def change_password(con,token,current,password,confirmation):
    con.execute("BEGIN IMMEDIATE")
    who=user(con,token)
    if not who:
        raise ValueError("Sign in to change your password")
    salt,digest=password_credentials(policy(con),password)
    row=con.execute("SELECT salt,digest FROM drop_users WHERE id=?",(who["id"],)).fetchone()
    if not row or row[0] is None or row[1] is None:
        raise ValueError("This account uses an external sign-in provider")
    if not password_matches(current, *row):
        raise ValueError("Current password is incorrect")
    if password!=confirmation:
        raise ValueError("New passwords do not match")
    con.execute("UPDATE drop_users SET salt=?,digest=? WHERE id=?",(salt,digest,who["id"]))
    con.execute('DELETE FROM drop_resets WHERE "user"=?',(who["id"],))
    key = console_sessions.fingerprint(token.partition(".")[0])
    con.execute('DELETE FROM drop_sessions WHERE "user"=? AND id<>?',(who["id"],key))
    return token


def form_token(token):
    return hmac.digest(token.partition(".")[0].encode(), b"File Drop password form", "sha256").hex()


def request_reset(con,email,base_url,send):
    row=con.execute("SELECT id,email FROM drop_users WHERE email=? AND enabled<>0 AND salt IS NOT NULL",
                    (email.strip().casefold(),)).fetchone()
    if not row:
        return
    code=str(uuid.uuid4())
    url=f"{base_url}/auth/reset-password/{code}"
    html=f'<p>A password reset was requested for your submission portal account.</p><p><a href="{escape(url)}">Reset Password</a></p>'
    # The mail goes out before any write, so the write lock is never held while the mail server answers.
    if send([row[1]],"Submission portal password reset",f"Reset your submission portal password at {url}",html_body=html)!=1:
        return
    now=int(time.time())
    con.execute("DELETE FROM drop_resets WHERE expires<=?",(now,))
    con.execute("INSERT INTO drop_resets VALUES(?,?,?)",(token_hash(code),row[0],now+7200))


def recovery_password(cfg):
    symbols="!@#$%^&*()-_=+[]{}|;:,.<>?/~"
    alphabet=string.ascii_letters+string.digits+symbols
    chars=[]
    if cfg["mixed"]:
        chars.extend((secrets.choice(string.ascii_lowercase),secrets.choice(string.ascii_uppercase)))
    if cfg["digit"]:
        chars.append(secrets.choice(string.digits))
    if cfg["special"]:
        chars.append(secrets.choice(symbols))
    length=max(12,cfg["minlength"])
    chars.extend(secrets.choice(alphabet) for _ in range(length-len(chars)))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def complete_reset(con,code,send,base_url):
    def pending():
        return con.execute("""SELECT u.id,u.email FROM drop_resets r JOIN drop_users u ON u.id=r.user
                           WHERE r.digest=? AND r.expires>? AND u.enabled<>0 AND u.salt IS NOT NULL""",
                           (token_hash(code),int(time.time()))).fetchone()
    row=pending()
    if not row:
        return "This password reset link is invalid or has expired."
    cfg=policy(con)
    password=recovery_password(cfg)
    salt,digest=password_credentials(cfg,password)
    body=f"Your new submission portal password is {password}\n\nLogin at {base_url}/login"
    html=(f"<p>Your new submission portal password is <strong>{escape(password)}</strong></p>"
          f'<p><a href="{escape(base_url)}/login">Sign in to the submission portal</a></p>')
    if send([row[1]],"New submission portal password",body,html_body=html)!=1:
        return "The new password could not be delivered. Please try again."
    # The mail was sent without the write lock. The link is checked again before the password changes.
    con.execute("BEGIN IMMEDIATE")
    if pending()!=row:
        return "This password reset link is invalid or has expired."
    con.execute("UPDATE drop_users SET salt=?,digest=? WHERE id=?",(salt,digest,row[0]))
    con.execute('DELETE FROM drop_resets WHERE "user"=?',(row[0],))
    con.execute('DELETE FROM drop_sessions WHERE "user"=?',(row[0],))
    return "Your password has been successfully reset."


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def cookie_token(handler,name="hf_drop"):
    jar=SimpleCookie()
    jar.load(handler.headers.get("Cookie",""))
    return jar[name].value if name in jar else ""


def forget(con,token):
    if session := console_sessions.parse(con,token):
        con.execute("DELETE FROM drop_sessions WHERE id=?", (session.key,))


def user(con,token,handler=None):
    now = time.time()
    session = console_sessions.parse(con,token,now=now)
    if not session:
        return None
    cursor=con.execute("""SELECT u.id,email,name,tokens,COALESCE(external.provider,'forms') AS provider
                         FROM drop_users u JOIN drop_sessions s ON u.id=s.user
                         LEFT JOIN drop_sso_links external ON external.user_id=u.id
                         WHERE s.id=? AND s.expires>? AND u.enabled<>0""",(session.key,now))
    found=next(iter(records(cursor)),None)
    if found and handler is not None:
        renewed = console_sessions.renew(con,handler,"drop_sessions",session,now,
                                         secure=handler.origin().startswith("https://"),
                                         name="hf_drop",same_site="Lax",persistent=False)
        if renewed:
            handler.refreshed_drop_token = console_sessions.signed_value(con,renewed)
    return found


def grant(con,now=None):
    now=int(time.time() if now is None else now)
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    cfg=policy(con)
    size,cap=cfg["grant_size"],cfg["cap"]
    if cfg["grant_enabled"] and size:
        period=PERIODS.get(cfg["period"]) or int(cfg["period"])*60
        con.execute("""UPDATE drop_users SET
            tokens=CASE WHEN tokens>=? THEN tokens WHEN tokens>=? THEN ? ELSE tokens+? END,
            last_grant=?,modified=?
            WHERE last_grant<? AND created<?""",(cap,cap-size,cap,size,now,now,now-period,now-period))


def charge(con,token,flow,job,*,surcharge=0, require_account=False):
    row=con.execute("SELECT cost FROM drop_prices WHERE flow=?",(flow,)).fetchone()
    cost=(row[0] if row else 0)+surcharge
    if not 0 <= cost < 2**31:
        raise ValueError("FileDrop token cost is out of range")
    if not cost and not require_account and not policy(con)["required"]:
        return
    who=user(con,token)
    if not who:
        raise ValueError("Sign in to submit a file")
    updated=con.execute("""UPDATE drop_users SET tokens=tokens-?,
                       modified=CASE WHEN ?>0 THEN ? ELSE modified END
                       WHERE id=? AND enabled<>0 AND tokens>=?""",
                       (cost,cost,time.time(),who["id"],cost)).rowcount
    # MySQL and MariaDB count changed rows, so a zero debit can affect no rows.
    if not updated and (cost or not con.execute(
            "SELECT 1 FROM drop_users WHERE id=? AND enabled<>0 AND tokens>=0", (who["id"],)).fetchone()):
        raise ValueError("Insufficient FileDrop tokens")
    con.execute("INSERT INTO drop_owners VALUES(?,?,?)",(job,who["id"],cost))


def admin(con):
    settings = policy(con)
    settings["captcha_secret_set"] = bool(settings.pop("captcha_secret"))
    return {"policy":settings,"users":records(con.execute("""SELECT u.id,email,name,enabled,tokens,
            COALESCE(s.provider,'forms') AS provider FROM drop_users u LEFT JOIN drop_sso_links s ON s.user_id=u.id
            ORDER BY email""")),
            "prices":dict(con.execute("SELECT flow,cost FROM drop_prices"))}


def set_balance(con, uid, amount, *, add=False, maximum=(1 << 31) - 1):
    row = con.execute("SELECT tokens FROM drop_users WHERE id=?", (uid,)).fetchone()
    if row is None:
        return None
    updated = row[0] + amount if add else amount
    if updated > maximum:
        raise ValueError("Token limit exceeded")
    con.execute("UPDATE drop_users SET tokens=?,modified=? WHERE id=?", (updated,time.time(),uid))
    return updated


def token_api(handler,con):
    import os
    key=os.environ.get("NOCTIFLUX_DROP_ACCESS_TOKEN","")
    if not key:
        return handler.reply({"error":"API disabled"},code=404)
    provided=handler.headers.get("Authorization","")
    if not hmac.compare_digest(provided.encode(),key.encode()):
        return handler.reply({"error":"Unauthorized"},code=401)
    match=re.fullmatch(r"/api/drop-users/([a-f0-9-]{36})/tokens",handler.path)
    if not match:
        return handler.reply({"error":"Unknown endpoint"},code=404)
    try:
        length=int(handler.headers.get("Content-Length","0"))
        model=json.loads(handler.rfile.read(length)) if 0<length<=1024 else None
        if not isinstance(model,dict) or len(model)!=1 or next(iter(model)) not in ("add","set"):
            raise ValueError
        adding="add" in model
        user_id=uuid.UUID(match[1]).hex
        amount=number(model["add" if adding else "set"])
    except (ValueError,TypeError):
        return handler.reply({"error":'Send {"add": n} or {"set": n}'},code=400)
    con.execute("BEGIN IMMEDIATE")
    try:
        updated = set_balance(con, user_id, amount, add=adding, maximum=1000000000)
    except ValueError as error:
        return handler.reply({"error":str(error)},code=400)
    if updated is None:
        return handler.reply({"error":"Unknown user"},code=404)
    con.commit()
    return handler.reply({"tokens":updated})
