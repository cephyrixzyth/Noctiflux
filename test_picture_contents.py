"""Things and faces in the index of the Explore page. A stand-in takes the place of the models."""
import base64
from io import BytesIO
from unittest.mock import patch
import unittest

import app
import explore
import local_models
import picture_contents
import test_explore

try:
    import numpy
    from PIL import Image
except ImportError:
    numpy = None

REAL = picture_contents.Viewer
COLORS = {"ann": (220, 30, 30), "bob": (30, 200, 30), "dog": (30, 30, 220)}


def marks(who, change=0):
    """The numbers of a face. The same person gives numbers that are close to each other."""
    source = numpy.random.default_rng({"ann": 1, "bob": 2}[who]).normal(size=128)
    source += numpy.random.default_rng(100 + change).normal(size=128) * .5
    return (source / numpy.linalg.norm(source)).astype(numpy.float32)


class Stand:
    seen = 0

    def __init__(self, things, faces, log):
        self.wanted = things, faces

    def close(self):
        pass

    def look(self, raw):
        Stand.seen += 1
        color = Image.open(BytesIO(raw)).resize((1, 1)).getpixel((0, 0))
        who = min(COLORS, key=lambda name: sum(abs(one - other) for one, other in zip(color, COLORS[name])))
        face = {"size": 90, "marks": base64.b64encode(marks(who, Stand.seen).tobytes()).decode(), "picture": base64.b64encode(who.encode()).decode()} if who != "dog" else None
        return {**({"things": {"dog": .9} if who == "dog" else {"person": .8}} if self.wanted[0] else {}), **({"faces": [face] if face else []} if self.wanted[1] else {})}


@unittest.skipUnless(numpy, "NumPy and Pillow are required")
class PictureContentsTests(unittest.TestCase):
    setUp_, act, scan, find = test_explore.ExploreTests.setUp, test_explore.ExploreTests.act, test_explore.ExploreTests.scan, test_explore.ExploreTests.find

    def setUp(self):
        self.setUp_()
        self.enterContext(patch.object(picture_contents, "Viewer", Stand))
        Stand.seen = 0

    def picture(self, who, name):
        Image.new("RGB", (64, 64), COLORS[who]).save(self.papers / name)

    def people(self):
        return {(entry["name"], entry["files"]) for entry in self.act("people")["people"]}

    def test_nothing_is_recognized_unless_it_is_turned_on(self):
        self.picture("ann", "1.png")
        self.scan()
        self.assertEqual(Stand.seen, 0)
        self.assertEqual(explore.settings(self.db)["faces"], False)

    def test_things(self):
        self.picture("dog", "1.png")
        self.picture("ann", "2.png")
        self.scan(things=True)
        self.assertEqual(self.find("", ("shows", "is", "Dog")), ["1.png"])
        self.assertEqual(self.find("", ("shows", "not", "dog")), ["2.png"])
        self.assertEqual(self.find("", ("shows", "has", "pers")), ["2.png"])
        self.assertEqual(self.act("find", search={"text": "1.png"})["files"][0]["shows"], ["dog"])
        self.scan(things=True)
        self.assertEqual(Stand.seen, 2)
        self.scan()
        self.assertEqual(self.find("", ("shows", "is", "dog")), [])

    def test_people_keep_their_names(self):
        for number in range(3):
            self.picture("ann", f"a{number}.png")
        for number in range(2):
            self.picture("bob", f"b{number}.png")
        self.scan(faces=True)
        self.assertEqual(self.people(), {(None, 3), (None, 2)})
        most = max(self.act("people")["people"], key=lambda entry: entry["files"])
        self.assertEqual(explore.face(self.data, most["faces"][0]), b"ann")
        self.act("name-person", id=most["id"], name=" Ann  Smith ")
        self.assertEqual(self.people(), {("Ann Smith", 3), (None, 2)})
        self.assertEqual(self.find("", ("person", "is", "ann smith")), ["a0.png", "a1.png", "a2.png"])
        # New pictures go to the person, also when the index was lost.
        self.picture("ann", "a3.png")
        (self.data / "explore.db").write_bytes(b"damaged" * 1000)
        for suffix in ("-wal", "-shm"):
            (self.data / ("explore.db" + suffix)).unlink(missing_ok=True)
        explore.scan(app.db, self.data)
        self.assertEqual(self.people(), {("Ann Smith", 4), (None, 2)})
        ann = next(entry for entry in self.act("people")["people"] if entry["name"])
        self.act("name-person", id=ann["id"], name="Ann")
        self.assertEqual(self.people(), {("Ann", 4), (None, 2)})
        with self.assertRaisesRegex(ValueError, "put together anew"):
            self.act("name-person", id=999, name="X")
        self.act("forget-person", name="Ann")
        self.assertEqual(self.people(), {(None, 4), (None, 2)})

    def test_two_groups_can_be_one_person(self):
        self.picture("ann", "a.png")
        self.picture("bob", "b.png")
        self.picture("bob", "c.png")
        self.scan(faces=True)
        self.act("name-person", id=self.act("people")["people"][0]["id"], name="Ann")
        with explore.closing(explore.index(self.data)) as con:
            other = con.execute("SELECT id FROM people WHERE name IS NULL").fetchone()[0]
        self.act("name-person", id=other, name="ANN")
        self.assertEqual(self.people(), {("Ann", 3)})

    def test_turning_faces_off_deletes_them(self):
        self.picture("ann", "1.png")
        self.picture("ann", "2.png")
        self.scan(faces=True)
        self.act("name-person", id=self.act("people")["people"][0]["id"], name="Ann")
        self.scan()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM explore_people").fetchone()[0], 0)
        with explore.closing(explore.index(self.data)) as con:
            self.assertEqual([con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("faces", "people")], [0, 0])

    def test_many_faces_are_grouped(self):
        people = numpy.random.default_rng(5).normal(size=(40, 128))
        rows = numpy.repeat(people, 25, 0) + numpy.random.default_rng(6).normal(size=(1000, 128)) * .6
        rows = (rows / numpy.linalg.norm(rows, axis=1, keepdims=True)).astype(numpy.float32)
        found = picture_contents.group(rows, [])
        self.assertEqual(len(set(found.tolist())), 40)
        self.assertTrue(all(len(set(found[start:start + 25].tolist())) == 1 for start in range(0, 1000, 25)))

    def test_a_missing_model_leaves_the_rest_alone(self):
        self.picture("ann", "1.png")
        (self.papers / "a.txt").write_text("alpha")
        with patch.object(picture_contents, "Viewer", side_effect=ValueError("No connection")), self.assertRaisesRegex(ValueError, "No connection"):
            self.scan(things=True)
        self.assertEqual(self.find("alpha"), ["a.txt"])

    def test_a_program_that_cannot_start_marks_nothing_as_seen(self):
        self.picture("ann", "1.png")
        with patch.object(picture_contents, "Viewer", REAL), patch.object(local_models, "path", return_value="/nowhere"), self.assertRaisesRegex(RuntimeError, "could not be started"):
            self.scan(things=True)
        with explore.closing(explore.index(self.data)) as con:
            self.assertEqual(con.execute("SELECT thinged FROM files").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
