"""Only members of the required group may administer the Workshop through OpenID Connect."""
from contextlib import closing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import oidc_login
import workshop_console
import workshop_console_oidc as workshop_oidc
import workshop_service

SETTINGS = {"OidcAuthority": "https://id.example.invalid", "OidcClientId": "workshop", "OidcClientSecret": "secret",
            "OidcCallbackAddress": "https://workshop.example.invalid"}


class WorkshopSignInTests(unittest.TestCase):
    def provider(self, group):
        with patch.dict(os.environ, {**SETTINGS, "OidcRequiredGroup": group}):
            return workshop_oidc.Provider.configured(9000)

    def accepted(self, provider, claims):
        discovery = {"jwks_uri": "https://id.example.invalid/keys"}
        with patch.object(provider, "claim", return_value=("code", "nonce", "verifier")), \
                patch.object(oidc_login, "metadata", return_value=discovery), \
                patch.object(oidc_login, "exchange", return_value={"id_token": "token"}), \
                patch.object(oidc_login, "fetch"), \
                patch.object(oidc_login, "verified_claims", return_value={"sub": "someone", **claims}):
            return provider.authenticate(None, provider.config(None), None)

    def test_membership_decides(self):
        provider = self.provider("owners")
        self.assertTrue(self.accepted(provider, {"groups": ["users", "owners"]}))
        for claims in ({}, {"groups": ["users"]}, {"groups": "owners"}):
            self.assertFalse(self.accepted(provider, claims))

    def test_no_group_lets_nobody_in_and_ends_earlier_sessions(self):
        provider = self.provider("")
        for claims in ({}, {"groups": [""]}, {"groups": ["owners"]}):
            self.assertFalse(self.accepted(provider, claims))
        with self.assertRaises(oidc_login.SignInError):
            provider.begin(None, None)
        former = oidc_login.digest('["https://id.example.invalid","workshop","","https://workshop.example.invalid/oauth2/callback"]')
        self.assertNotEqual(provider.policy, former)
        with TemporaryDirectory() as folder, patch.dict(os.environ, {**SETTINGS, "OidcRequiredGroup": ""}):
            store = workshop_service.Store(Path(folder), workshop_service.SlotLimit(), None)
            try:
                with closing(store.connect()) as con, con:
                    workshop_console.initialize_schema(con)
                    con.execute("INSERT INTO workshop_console_sessions(session_id,expires,policy) VALUES('old',9e9,?)", (former,))
                console = workshop_console.Console(store, None, 9000)
                try:
                    self.assertFalse(console.active("old"))
                    handler = SimpleNamespace(data_reply=Mock())
                    console.oidc_begin(handler)
                    self.assertIn(b"OidcRequiredGroup", handler.data_reply.call_args.args[0])
                finally:
                    console.close()
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
