import re
import unittest
from pathlib import Path

import app
import console_permissions
import page_style
from test_desk_security import DeskCase

ROOT = Path(__file__).resolve().parent
THEME = (ROOT / "theme.css").read_text()


def blocks():
    """The color roles of each theme, with the default's filled in."""
    found = {name or "blueprint": dict(re.findall(r"--([a-z0-9-]+):(#[0-9A-Fa-f]{3,6})\b", body))
             for name, body in re.findall(r':root(?:\[data-theme="([a-z-]+)"\])?\{(.*?)\}', THEME, re.S)}
    return {name: {**found["blueprint"], **roles} for name, roles in found.items()}


def light(color):
    digits = color[1:] if len(color) == 7 else "".join(digit * 2 for digit in color[1:])
    parts = [int(digits[at:at + 2], 16) / 255 for at in (0, 2, 4)]
    red, green, blue = (part / 12.92 if part <= .04045 else ((part + .055) / 1.055) ** 2.4 for part in parts)
    return .2126 * red + .7152 * green + .0722 * blue


def contrast(one, two):
    high, low = sorted((light(one), light(two)), reverse=True)
    return (high + .05) / (low + .05)


def element_from_plugin(row):
    return bool(row.get("plugin"))


class ConsoleLookTests(DeskCase):
    def test_text_is_readable_in_every_theme(self):
        themes = blocks()
        self.assertEqual(set(themes), set(re.findall(r"\['([a-z-]+)', '[A-Z][^']+', '#", (ROOT / "shell.js").read_text())))
        for name, roles in themes.items():
            for role in ("text", "muted", "link", "accent", "good", "warn", "bad"):
                for ground in ("bg", "panel", "chip"):
                    with self.subTest(theme=name, role=role, ground=ground):
                        self.assertGreaterEqual(contrast(roles[role], roles[ground]), 4.5)
            self.assertGreaterEqual(contrast(roles["accent-ink"], roles["accent"]), 4.5, name)

    def test_sign_in_pages_carry_the_default_theme(self):
        own = dict(re.findall(r"--([a-z0-9-]+):(#[0-9A-Fa-f]{6})\b", page_style.ROLES))
        shared = {role: color for role, color in blocks()["blueprint"].items() if role in own}
        self.assertEqual({role: color for role, color in own.items() if role in shared}, shared)

    def test_every_account_gets_the_shared_files_and_nothing_else_from_fonts(self):
        self.account()
        self.account("files", console_permissions.role_for_mask(console_permissions.FLAGS["Files"]))
        self.serve()
        cookie = self.sign_in("files")[1]["Set-Cookie"].split(";")[0]
        for path, kind in (("/theme.css", "text/css; charset=utf-8"), ("/console.css", "text/css; charset=utf-8"),
                           ("/shell.js", "text/javascript"), ("/panels.css", "text/css; charset=utf-8"),
                           ("/panels.js", "text/javascript"), ("/look.js", "text/javascript"), ("/fonts/plex-sans-400.woff2", "font/woff2")):
            with self.subTest(path):
                status, headers, _ = self.call("GET", path, cookie=cookie)
                self.assertEqual((status, headers["Content-Type"]), (200, kind))
                self.assertEqual(self.call("GET", path)[0], 401)
        for path in ("/fonts/LICENSE", "/fonts/../app.py", "/fonts/%2e%2e/app.py", "/fonts/", "/other.css"):
            with self.subTest(path):
                self.assertEqual(self.call("GET", path, cookie=cookie)[0], 404)
        self.assertEqual(len(app.FONTS), 4)

    def test_buttons_go_through_the_shared_places(self):
        """Dialog ends come from consoleShell.foot and section heads from consoleShell.head, so buttons stand in the same place everywhere."""
        own = {"shell.js", "panels.js", "blueprints.js", "library_setup.js", "player.js", "drop.js", "drop_forms.js", "workshop_console.js", "walkthrough.js", "graph.js"}
        for path in sorted(ROOT.glob("*.js")):
            if path.name in own:
                continue
            code = path.read_text()
            with self.subTest(path.name):
                self.assertNotRegex(code, r"""\(\s*['"]footer['"].*(Cancel|Close)""")
                self.assertNotRegex(code, r"MiB|GiB|User name|e-mail'|Any (library|agent|blueprint|status)\b|Every (library|agent|blueprint|status)'")

    def test_the_editor_knows_the_elements_it_suggests(self):
        """The first steps, the suggestions and the pictures of the Blueprint editor name elements and groups that exist."""
        import elements
        code = (ROOT / "blueprints.js").read_text()
        table = elements.table()
        first = code[code.index("const FIRST = "):code.index("// ----- a list to choose from")]
        named = {name for name in re.findall(r'"([a-z]+\.[a-z0-9_]+)"', first) if name != "build."}
        self.assertGreater(len(named), 40)
        self.assertEqual({name for name in named if name not in table or table[name].get("retired")}, set())
        glyphs = code[code.index("const GLYPHS = "):code.index("function sort(")]
        for group in {row["group"] for row in table.values() if not element_from_plugin(row)}:
            self.assertRegex(glyphs, rf'"?{re.escape(group)}"?:', group)

    def test_translations_keep_up_with_the_console(self):
        """A text that a translation file knows has to be in the console still, for the words that were changed together."""
        import json
        for path in (ROOT / "languages").glob("*.json"):
            texts = json.loads(path.read_text())["texts"]
            for old in ("Any library", "Every status", "Advanced search", "File Server", "Server and node logs", "Rescan enabled"):
                self.assertNotIn(old, texts, path.name)
            for new in ("All statuses", "Apply filters", "More filters", "File server", "Saved blueprints"):
                self.assertIn(new, texts, path.name)


if __name__ == "__main__":
    unittest.main()
