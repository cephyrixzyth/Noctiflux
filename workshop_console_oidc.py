"""OpenID Connect for the standalone Workshop browser console."""
from contextlib import closing
import base64
import hashlib
import json
import logging
import os
from secrets import token_urlsafe
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import workshop_db
import oidc_login

LOG = logging.getLogger("noctiflux.workshop")
CALLBACK = "/oauth2/callback"
STATE_COOKIE = "hf_workshop_oidc"
STATE_LIFETIME = 600
NO_GROUP = "Set OidcRequiredGroup to the group that may administer the Workshop, then restart it."
FAILURES = (ValueError, TypeError, KeyError, OSError)


def append_params(endpoint, params):
    return endpoint + ("&" if urlsplit(endpoint).query else "?") + urlencode(params)


def initialize_schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS workshop_oidc_transactions(
        state VARCHAR(64) PRIMARY KEY, browser VARCHAR(64) NOT NULL,
        nonce VARCHAR(64) NOT NULL, verifier VARCHAR(64) NOT NULL, callback TEXT NOT NULL,
        policy VARCHAR(64) NOT NULL, expires DOUBLE PRECISION NOT NULL)""")


class Provider:
    @classmethod
    def configured(cls, port):
        issuer = os.environ.get("OidcAuthority", "").strip()
        return cls(issuer, port) if issuer else None

    def __init__(self, issuer, port):
        client = os.environ.get("OidcClientId", "").strip()
        secret = os.environ.get("OidcClientSecret", "")
        group = os.environ.get("OidcRequiredGroup", "").strip()
        if not client or any(len(value) > 4096 or any(ord(char) < 32 for char in value)
                             for value in (client, secret, group)):
            raise ValueError("Configure a valid Workshop OIDC client ID, secret and required group")
        oidc_login.provider_url(issuer)
        callback = os.environ.get("OidcCallbackAddress", "").strip()
        if callback:
            oidc_login.provider_url(callback)
            callback = callback.rstrip("/")
            if not urlsplit(callback).path.endswith(CALLBACK):
                callback += CALLBACK
        self.callback = callback
        self.port = port
        self.base = {"issuer": issuer, "client": client, "secret": secret, "group": group}
        # Without a group every account at the provider would be an administrator, so nobody gets in. The
        # changed policy also ends the sessions that were opened before a group was needed.
        rule = (issuer, client, group, callback) if group else (issuer, client, "no group", callback, "closed")
        self.policy = oidc_login.digest(json.dumps(rule, separators=(",", ":")))

    def config(self, handler):
        if self.callback:
            return dict(self.base, callback=self.callback)
        host = handler.headers.get("Host", "")
        # An external or proxied address must be supplied explicitly as
        # the registered callback.
        default_hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"[::1]:{self.port}"}
        if host.lower() not in default_hosts or handler.headers.get("X-Forwarded-Proto", "").lower() == "https":
            raise oidc_login.SignInError("Configure OidcCallbackAddress for the Workshop console address")
        return dict(self.base, callback=f"http://{host.lower()}{CALLBACK}")

    def state_cookie(self, cfg, browser=""):
        return oidc_login.hdr_cookie(STATE_COOKIE, browser, urlsplit(cfg["callback"]).path,
                                     STATE_LIFETIME if browser else 0,
                                     "Lax", cfg["callback"].startswith("https:"))

    def begin(self, handler, store):
        if not self.base["group"]:
            raise oidc_login.SignInError(NO_GROUP)
        cfg = self.config(handler)
        discovery = oidc_login.metadata(cfg)
        state, nonce, browser, verifier = (token_urlsafe(32) for _ in range(4))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        now = time.time()
        with closing(store.connect()) as con, con:
            workshop_db.write_lock(con)
            con.execute("DELETE FROM workshop_oidc_transactions WHERE expires<=?", (now,))
            con.execute("INSERT INTO workshop_oidc_transactions VALUES(?,?,?,?,?,?,?)",
                        (oidc_login.digest(state), oidc_login.digest(browser), nonce, verifier,
                         cfg["callback"], self.policy, now + STATE_LIFETIME))
        params = dict(response_type="code", client_id=cfg["client"], redirect_uri=cfg["callback"],
                      scope="openid profile email", state=state, nonce=nonce, code_challenge=challenge,
                      code_challenge_method="S256")
        return append_params(discovery["authorization_endpoint"], params), self.state_cookie(cfg, browser)

    def claim(self, handler, cfg, store):
        query = parse_qs(urlsplit(handler.path).query, max_num_fields=12)
        if any(len(query.get(field, ())) != 1 for field in ("state", "code")):
            raise oidc_login.SignInError("The provider did not complete sign-in")
        browser = oidc_login.cookie_value(handler, STATE_COOKIE)
        if not browser:
            raise oidc_login.SignInError("Missing sign-in browser")
        selector = "WHERE state=? AND browser=? AND policy=? AND callback=?"
        values = oidc_login.digest(query["state"][0]), oidc_login.digest(browser), self.policy, cfg["callback"]
        with closing(store.connect()) as con, con:
            workshop_db.write_lock(con)
            row = con.execute("SELECT nonce,verifier,expires FROM workshop_oidc_transactions " + selector,
                              values).fetchone()
            if row:
                con.execute("DELETE FROM workshop_oidc_transactions " + selector, values)
        if not row or row[2] <= time.time():
            raise oidc_login.SignInError("The sign-in has expired")
        return query["code"][0], row[0], row[1]

    def authenticate(self, handler, cfg, store):
        code, nonce, verifier = self.claim(handler, cfg, store)
        discovery = oidc_login.metadata(cfg)
        exchange = oidc_login.exchange(cfg, discovery, code, verifier)
        token = exchange.get("id_token")
        if not isinstance(token, str) or not token:
            raise oidc_login.SignInError("The provider did not return an ID token")
        identity = oidc_login.verified_claims(token, oidc_login.fetch(discovery["jwks_uri"]), cfg, nonce)
        profile = {}
        if endpoint := discovery.get("userinfo_endpoint"):
            profile = oidc_login.userinfo(endpoint, exchange.get("access_token"), identity["sub"])
        login = profile.get("preferred_username", identity.get("preferred_username", identity["sub"]))
        if not isinstance(login, str) or not login.isprintable():
            login = "OIDC account"
        else:
            login = login[:100]
        groups = profile.get("groups", identity.get("groups", ()))
        if not cfg["group"] or not isinstance(groups, list) or cfg["group"] not in groups:
            LOG.warning("Workshop OIDC sign-in denied for %s. Required group is missing.", login)
            return False
        LOG.info("Workshop OIDC sign-in completed for %s.", login)
        return True

    def logout_url(self, handler):
        cfg = self.config(handler)
        endpoint = oidc_login.metadata(cfg).get("end_session_endpoint")
        if not endpoint:
            return "/signed-out"
        oidc_login.checked_url(endpoint)
        return append_params(endpoint, {"client_id": cfg["client"],
                                         "post_logout_redirect_uri": cfg["callback"].removesuffix(CALLBACK)
                                         + "/signed-out"})
