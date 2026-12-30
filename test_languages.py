"""The languages: the files that come along, files of one's own, and who gets which one."""
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import re
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

import app
import drop
import languages
from test_desk_security import DeskCase

FULL = ("de", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt-BR", "zh-Hans")
REGIONAL = {"de-CH": "de", "en-GB": "", "es-MX": "es", "fr-CA": "fr", "pt-PT": "pt-BR", "zh-Hant": "zh-Hans"}


def document(code):
    return json.loads((languages.OWN / f"{code}.json").read_text(encoding="utf-8"))


def holes(text, numbered):
    """The parts a text takes, by number."""
    found = re.findall(r"\{(\d?)\}", text)
    return sorted(int(number) if number and numbered else index + 1 for index, number in enumerate(found))


class FileTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.data / "languages").mkdir()

    def save(self, code, text):
        (self.data / "languages" / f"{code}.json").write_text(text, encoding="utf-8")

    def test_every_language_knows_every_text(self):
        self.assertEqual({path.stem for path in languages.OWN.glob("*.json")}, {*FULL, *REGIONAL})
        english = set(document("de")["texts"])
        for code in FULL:
            self.assertEqual(set(document(code)["texts"]), english, code)
        for code, base in REGIONAL.items():
            self.assertEqual(document(code).get("base", ""), base)
            self.assertLessEqual(set(document(code)["texts"]), english, code)

    def test_translations_keep_the_parts_that_change(self):
        for code in (*FULL, *REGIONAL):
            for text, other in document(code)["texts"].items():
                self.assertEqual(holes(other, True), holes(text, False), (code, text))
                self.assertTrue(other.strip(), (code, text))

    def test_the_english_texts_are_american_and_current(self):
        """A text that changes in the console has to change in these files, too."""
        english = set(document("de")["texts"])
        for new in ("All statuses", "Apply filters", "More filters", "File server", "Saved blueprints", "Popular movies"):
            self.assertIn(new, english)
        for old in ("Any library", "Every status", "Advanced search", "File Server", "Server and node logs", "Rescan enabled"):
            self.assertNotIn(old, english)
        british = re.compile(r"\b(films?|colour\w*|centre\w*|grey\w*|catalogues?|cancelled|favourites?|labelled|analyse\w*|afterwards"
                             r"|(normal|optim|recogn|summar|stabil|organ|author|custom|synchron)is(e|ed|es|ing|ation))\b", re.I)
        self.assertEqual([text for text in english if british.search(text) and text not in ("Cancelled", "Film Grain")], [])

    def test_files_of_your_own_add_to_the_ones_that_come_along(self):
        self.save("de", '{"name": "Deutsch", "texts": {"Queue": "Schlange"}}')
        self.save("sv", '{"name": "Svenska", "texts": {"Queue": "Kö"}}')
        self.save("fi", '{"texts": 1}')
        codes = [entry["code"] for entry in languages.read(self.data)]
        self.assertEqual(set(codes), {"en", "sv", *FULL, *REGIONAL})
        german = languages.read(self.data, "de")["texts"]
        self.assertEqual((german["Queue"], german["Save"]), ("Schlange", "Speichern"))
        self.assertIsNone(languages.read(self.data, "../de"))
        self.assertIsNone(languages.read(self.data, "fi"))

    def test_a_regional_version_starts_from_its_language(self):
        texts = languages.read(self.data, "es-MX")
        self.assertEqual(texts["name"], "Español (México)")
        self.assertEqual((texts["texts"]["Add"], texts["texts"]["Save"]), ("Agregar", languages.read(self.data, "es")["texts"]["Save"]))
        # What somebody changed in the language counts for its regional versions, and two files that name each other come to an end.
        self.save("es", '{"name": "Español", "texts": {"Save": "Grabar"}}')
        self.assertEqual(languages.read(self.data, "es-MX")["texts"]["Save"], "Grabar")
        self.save("aa", '{"name": "A", "base": "bb", "texts": {"Save": "a"}}')
        self.save("bb", '{"name": "B", "base": "aa", "texts": {"Save": "b", "Queue": "b"}}')
        self.assertEqual(languages.read(self.data, "aa")["texts"], {"Save": "a", "Queue": "b"})

    def test_a_page_of_the_server(self):
        self.save("qq", json.dumps({"name": "Q", "texts": {"Sign in": "IN", "Try again in {}.": "NACH {} NOCHMAL.", "{} minutes": "{} MIN",
                                                         "Too many tries.": "ZU OFT.", "{} to {}": "{} BIS {}", "Name & more": "<NAME>"}}))
        page = b'<!doctype html><html lang="en"><script>"Sign in"</script><h1>Sign in</h1><p>Too many tries. Try again in 5 minutes.</p>' \
               b'<input placeholder="Name &amp; more"><p>Write to us to hear more about it.</p>'
        made = languages.page(page, "qq", self.data).decode()
        self.assertIn('<html lang="qq"><script>"Sign in"</script><h1>IN</h1><p>ZU OFT. NACH ', made)
        self.assertIn('placeholder="&lt;NAME&gt;"', made)
        # A text that is little more than its gaps doesn't take whole sentences apart.
        self.assertIn("<p>Write to us to hear more about it.</p>", made)
        self.assertEqual(languages.page(page, "en", self.data), page)
        self.assertEqual(languages.page(page, "gone", self.data), page)


class ServerTests(DeskCase):
    def choose(self, code, cookie):
        return self.call("POST", "/languages", document={"server": code}, cookie=cookie)[0]

    def test_an_administrator_sets_the_language_of_the_server(self):
        self.serve()
        self.account()
        self.account("reader", "viewer")
        owner, reader = (self.sign_in(name)[1]["Set-Cookie"].split(";")[0] for name in ("owner", "reader"))
        self.assertIn('<html lang="en"', self.call("GET", "/")[2])
        self.assertEqual(self.choose("fr", reader), 403)
        self.assertEqual(self.choose("xx", owner), 400)
        self.assertEqual(self.choose("fr", owner), 201)
        page = self.call("GET", "/")[2]
        self.assertIn('<html lang="fr"', page)
        self.assertIn(languages.read(app.DATA, "fr")["texts"]["Password"], page)
        for cookie, admin in ((owner, True), (reader, False)):
            answer = json.loads(self.call("GET", "/languages", cookie=cookie)[2])
            self.assertEqual((answer["server"], answer["admin"]), ("fr", admin))
        self.assertIn('data-language="fr"', self.call("GET", "/", cookie=reader)[2])
        # The row of the server is nobody's own preference.
        self.assertNotIn("server-language", self.call("GET", "/console-preferences", cookie=owner)[2])

    def test_only_the_portal_heading_that_comes_along_is_translated(self):
        with closing(app.db()) as con, con:
            page = drop.portal_page(con).decode()
            self.assertIn("<h1>Submission portal</h1>", page)
            self.assertNotIn("{{", page)
            drop.publish(con, {"action": "branding", "name": "Studio", "heading": "Send us files", "accent": "#112233"})
            self.assertIn("<h1 data-own>Send us files</h1>", drop.portal_page(con).decode())

    def test_the_submission_portal_follows(self):
        with closing(app.db()) as con, con:
            languages.choose(con, app.DATA, "ja")
        self.enterContext(patch.dict(os.environ, NOCTIFLUX_LISTEN="127.0.0.1", NOCTIFLUX_DROP_PUBLIC_ORIGIN="", NOCTIFLUX_DROP_PORT="0"))
        # In a container the portal would answer with a certificate of its own.
        self.enterContext(patch("drop.native_media.in_docker", return_value=False))
        portal = drop.start(app.db, app.DATA, Event())
        self.addCleanup(portal.server_close)
        self.addCleanup(portal.shutdown)
        with closing(http.client.HTTPConnection("127.0.0.1", portal.server_port, timeout=5)) as client:
            for path, wanted in (("/", b'data-language="ja"'), ("/language.js", b"consoleLanguage"), ("/languages/ja", "日本語".encode())):
                client.request("GET", path)
                answer = client.getresponse()
                body = answer.read()
                self.assertEqual(answer.status, 200, path)
                self.assertTrue(wanted in body or wanted.decode() in json.dumps(json.loads(body), ensure_ascii=False), path)
            client.request("GET", "/languages/none")
            self.assertEqual(client.getresponse().status, 404)


if __name__ == "__main__":
    unittest.main()
