"""What is on the pictures and films of the libraries: things, and the faces of people. Part of the index of the Explore page.

Both are off until an administrator turns them on. The models run on this computer. The index keeps a small picture and
128 numbers for each face; the names that people were given are in the server's database, with the numbers of their faces.
"""
import base64
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading

import explore
import library_health
import local_models

SCHEMA = """
    CREATE TABLE things(file INTEGER NOT NULL, name TEXT NOT NULL, score REAL NOT NULL, PRIMARY KEY(file,name)) WITHOUT ROWID;
    CREATE TABLE faces(id INTEGER PRIMARY KEY, file INTEGER NOT NULL, size INTEGER NOT NULL, marks BLOB NOT NULL, picture BLOB NOT NULL, person INTEGER);
    CREATE INDEX faces_file ON faces(file);
    CREATE INDEX faces_person ON faces(person);
    CREATE TABLE people(id INTEGER PRIMARY KEY, name TEXT);
"""
SPOTS = (.1, .35, .6, .85)
MOST = 1280
# How alike the numbers of two faces are: the same person is above .36, by the makers of the model.
SAME, JOIN, KNOWN = .42, .5, .45
KEPT, LISTED, SHOWN = 12, 200, 8
PATIENCE = 180


def available():
    return importlib.util.find_spec("cv2") is not None and importlib.util.find_spec("numpy") is not None


class Unavailable(RuntimeError):
    """Looking at more pictures makes no sense."""


class Viewer:
    """The program that looks at pictures. It is started again when a picture was too much for it."""
    def __init__(self, things, faces, log):
        if not available():
            raise ValueError("Finding things and faces needs the Python package opencv-python-headless. Install it with: python3 -m pip install -r requirements-pictures.txt")
        models = [local_models.path("objects", log) if things else "-", *(local_models.path(name, log) if faces else "-" for name in ("faces", "face-marks"))]
        self.command = [*library_health.low_priority(), sys.executable, "-B", str(Path(__file__).with_name("look_helper.py")), *map(str, models)]
        self.process = None

    def close(self):
        if self.process:
            self.process.kill()
            self.process.wait()
            self.process.stdin.close()
            self.process.stdout.close()
            self.process = None

    def begin(self):
        with tempfile.TemporaryFile() as problems:
            self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=problems)
            guard = threading.Timer(PATIENCE, self.process.kill)
            guard.start()
            started = self.process.stdout.readline()
            guard.cancel()
            if started.strip() != b'"ready"':
                self.close()
                problems.seek(0)
                raise Unavailable("The models for pictures could not be started: " + problems.read().decode("utf-8", "replace").strip()[-400:])

    def look(self, raw):
        if self.process is None:
            self.begin()
        guard = threading.Timer(PATIENCE, self.process.kill)
        guard.start()
        try:
            self.process.stdin.write(struct.pack(">I", len(raw)) + raw)
            self.process.stdin.flush()
            return json.loads(self.process.stdout.readline())
        except (OSError, ValueError):
            self.close()
            return None
        finally:
            guard.cancel()


@contextmanager
def viewer(things, faces, log):
    made = Viewer(things, faces, log)
    try:
        yield made
    finally:
        made.close()


def pictures(path, kind, facts):
    if kind == "image":
        yield explore.small_picture(path, kind, facts, MOST)
        return
    for share in SPOTS if (facts.get("seconds") or 0) >= 3 else ():
        yield explore.ffmpeg_picture(path, "-vf", f"scale='min({MOST},iw)':-2", "-c:v", "mjpeg", "-q:v", "3", "-f", "image2pipe", start=facts["seconds"] * share)


def recognize(viewer, path, kind, facts):
    """The things with their certainty, and the faces as (size, marks, picture)."""
    import numpy

    things, faces, answers = {}, [], 0
    for raw in pictures(path, kind, facts):
        if not raw or (found := viewer.look(raw)) is None:
            continue
        answers += 1
        for name, score in found.get("things", {}).items():
            things[name] = max(score, things.get(name, 0))
        for face in found.get("faces", ()):
            marks = base64.b64decode(face["marks"])
            # One person is in many pictures of a film.
            if all(float(numpy.frombuffer(marks, numpy.float32) @ numpy.frombuffer(other, numpy.float32)) < .6 for _, other, _ in faces):
                faces.append((face["size"], marks, base64.b64decode(face["picture"])))
    return things, faces


def write(con, id_, things, faces):
    con.execute("DELETE FROM things WHERE file=?", (id_,))
    con.execute("DELETE FROM faces WHERE file=?", (id_,))
    con.executemany("INSERT INTO things VALUES(?,?,?)", [(id_, name, score) for name, score in things.items()])
    con.executemany("INSERT INTO faces(file,size,marks,picture) VALUES(?,?,?,?)", [(id_, *face) for face in faces])


# Who is who

def known_people(server):
    return {name: [base64.b64decode(part) for part in json.loads(marks)] for name, marks in server.execute("SELECT name,marks FROM explore_people ORDER BY name").fetchall()}


def group(vectors, known):
    """A number for each face: the faces of one person have the same. Below len(known) it is the person at that place of ``known``."""
    import numpy

    anchors = numpy.frombuffer(b"".join(mark for marks in known for mark in marks), numpy.float32).reshape(-1, vectors.shape[1])
    owner = [number for number, marks in enumerate(known) for _ in marks]
    result, sums, counts = numpy.full(len(vectors), -1), numpy.zeros((64, vectors.shape[1]), numpy.float32), []
    normal = lambda rows: rows / numpy.maximum(numpy.linalg.norm(rows, axis=1, keepdims=True), 1e-9)
    if len(anchors):
        for start in range(0, len(vectors), 4096):
            near = vectors[start:start + 4096] @ anchors.T
            best = near.argmax(1)
            sure = near[numpy.arange(len(near)), best] >= KNOWN
            result[start:start + 4096][sure] = numpy.array(owner)[best[sure]]
    left = numpy.flatnonzero(result < 0)
    for face in left:
        middle = normal(sums[:len(counts)])
        near = middle @ vectors[face] if counts else ()
        place = int(near.argmax()) if counts else 0
        if not counts or near[place] < JOIN:
            place = len(counts)
            counts.append(0)
            if place == len(sums):
                sums = numpy.concatenate((sums, numpy.zeros_like(sums)))
        sums[place] += vectors[face]
        counts[place] += 1
    # Groups that turned out to be the same person are put together, and each face goes to the group it is nearest to.
    middle, into = normal(sums[:len(counts)]), list(range(len(counts)))
    for place in sorted(range(len(counts)), key=lambda number: counts[number]):
        near = middle @ middle[place]
        near[[number for number in range(len(counts)) if into[number] != number or number == place]] = -1
        if len(counts) > 1 and near.max() >= .6:
            into[place] = other = int(near.argmax())
            sums[other] += sums[place]
            middle[other] = normal(sums[other][None])[0]
    alive = [number for number, target in enumerate(into) if target == number]
    alone = len(known) + len(alive)
    for start in range(0, len(left), 4096):
        part = left[start:start + 4096]
        near = vectors[part] @ middle[alive].T
        best = near.argmax(1)
        for face, place, score in zip(part, best, near[numpy.arange(len(near)), best]):
            result[face] = len(known) + place if score >= SAME else alone
            alone += score < SAME
    return result


def group_faces(con, server):
    """Put the faces of the index together by person."""
    import numpy

    rows = con.execute("SELECT id,marks FROM faces ORDER BY size DESC,id").fetchall()
    people = known_people(server)
    names, places = list(people), {}
    if rows:
        vectors = numpy.frombuffer(b"".join(marks for _, marks in rows), numpy.float32).reshape(len(rows), -1)
        numbers = group(vectors, list(people.values()))
        for (face, _), number in zip(rows, numbers.tolist()):
            places.setdefault(number, []).append(face)
    with con:
        con.execute("DELETE FROM people")
        for number, faces in places.items():
            person = min(faces)
            con.execute("INSERT INTO people VALUES(?,?)", (person, names[number] if number < len(names) else None))
            con.executemany("UPDATE faces SET person=? WHERE id=?", [(person, face) for face in faces])


def people(con):
    """The people for the page: those with a name first, then those on the most files."""
    rows = con.execute("""SELECT p.id,p.name,COUNT(DISTINCT f.file) AS files FROM people p JOIN faces f ON f.person=p.id GROUP BY p.id,p.name
        HAVING p.name IS NOT NULL OR files>1 ORDER BY p.name IS NULL,p.name COLLATE NOCASE,files DESC LIMIT ?""", (LISTED,)).fetchall()
    return [{"id": id_, "name": name, "files": files, "faces": [face for face, in con.execute("SELECT id FROM faces WHERE person=? ORDER BY size DESC,id LIMIT ?", (id_, SHOWN))]} for id_, name, files in rows]


def name_person(con, server, id_, name):
    """Give a group of faces a name. A name that is there already gets these faces as well."""
    import numpy

    if not isinstance(name, str) or not 0 < len(name := " ".join(name.split())) <= 80 or not name.isprintable():
        raise ValueError("Enter a name of up to 80 characters")
    rows = con.execute("SELECT f.marks,p.name FROM faces f JOIN people p ON p.id=f.person WHERE p.id=?", (id_,)).fetchall() if type(id_) is int else []
    if not rows:
        raise ValueError("These faces were put together anew. Read the list again")
    old, saved = rows[0][1], known_people(server)
    name = next((other for other in saved if other.casefold() == name.casefold() and other != old), name)
    middle = numpy.frombuffer(b"".join(marks for marks, _ in rows), numpy.float32).reshape(len(rows), -1).mean(0)
    middle /= numpy.linalg.norm(middle) or 1
    marks = saved.get(old) if old in saved else [middle.tobytes()]
    if name != old and name in saved:
        marks = saved[name] + marks
    with server:
        if old:
            server.execute("DELETE FROM explore_people WHERE name=?", (old,))
        server.execute("INSERT INTO explore_people(name,marks) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET marks=excluded.marks", (name, json.dumps([base64.b64encode(part).decode() for part in marks[-KEPT:]])))
    group_faces(con, server)
    return name


def forget_name(con, server, name):
    with server:
        if not server.execute("DELETE FROM explore_people WHERE name=?", (str(name),)).rowcount:
            raise ValueError("This name is no longer in the list")
    group_faces(con, server)


def face(con, id_):
    row = con.execute("SELECT picture FROM faces WHERE id=?", (id_,)).fetchone()
    return row and row[0]


def beside(con, files):
    """Adds what was recognized to files that were found."""
    marks = ",".join(str(file["id"]) for file in files)
    if not marks:
        return
    things, names = {}, {}
    for id_, name in con.execute(f"SELECT file,name FROM things WHERE file IN ({marks}) ORDER BY score DESC"):
        things.setdefault(id_, []).append(name)
    for id_, name in con.execute(f"SELECT DISTINCT f.file,p.name FROM faces f JOIN people p ON p.id=f.person WHERE p.name IS NOT NULL AND f.file IN ({marks}) ORDER BY p.name"):
        names.setdefault(id_, []).append(name)
    for file in files:
        if things.get(file["id"]):
            file["shows"] = things[file["id"]]
        if names.get(file["id"]):
            file["people"] = names[file["id"]]
