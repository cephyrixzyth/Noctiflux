import base64
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
import uuid
from io import BytesIO
from pathlib import Path
from threading import Event
from unittest.mock import patch
from urllib.parse import unquote
import public_api


class Request:
    client_address = ("127.0.0.1", 40401)
    path = "/api/status?detail=short"
    command = "GET"

    def __init__(self):
        self.headers = {}
        self.rfile = BytesIO()

    def reply(self, data, code=200, kind="application/json", headers=None):
        self.response_headers = headers or {}
        return code, data


class SigningTests(unittest.TestCase):
    def test_signature_replay_and_expiry(self):
        req = Request()
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        public_api.setup(con)
        with patch.dict(os.environ, {"NOCTIFLUX_API_TOKEN":"fixture-token"}):
            stamp = str(int(time.time()))
            signed = f"GET:/api/status:{stamp}:unique:"
            signature = hmac.new(b"fixture-token", signed.encode(), hashlib.sha256).hexdigest()
            req.headers = {"X-Timestamp":stamp,"X-Nonce":"unique","X-Signature":signature.upper()}
            with patch.object(public_api, "status", return_value={"queue": 0}) as status:
                self.assertEqual(public_api.serve(req, con), (200, {"queue": 0}))
                status.assert_called_once_with(con, None)
            self.assertEqual(public_api.serve(req,con), (401, b"Unauthorized: The nonce has already been used"))
            req.headers["X-Nonce"]="changed"
            self.assertEqual(public_api.serve(req,con), (401, b"Unauthorized: Invalid signature"))
            req.headers["X-Timestamp"]="0"
            self.assertEqual(public_api.serve(req,con), (
                401, b"Unauthorized: The request timestamp is too old, or the clocks are out of sync"))
            req.headers["X-Timestamp"]="invalid"
            self.assertEqual(public_api.serve(req,con), (401, b"Unauthorized: Invalid timestamp"))
            del req.headers["X-Nonce"]
            self.assertEqual(public_api.serve(req,con), (401, b"Unauthorized: The request is not signed"))
        with patch.dict(os.environ, {"NOCTIFLUX_API_TOKEN":""}):
            self.assertEqual(public_api.serve(req,con)[0],404)


def flow_response_view(row):
    """Read typed DTOs with the established assertions' member spelling."""
    if not isinstance(row, dict) or not {"Uid", "Name", "Type"} <= row.keys():
        return row

    def camel_members(values):
        return {key[:1].lower() + key[1:]: value for key, value in values.items()}

    def part_view(part):
        converted = camel_members(part)
        if isinstance(part.get("links"), list):
            converted["links"] = [camel_members(link) for link in part["links"]]
        if isinstance(part.get("error_link"), dict):
            converted["error_link"] = camel_members(part["error_link"])
        return converted

    converted = camel_members(row)
    for name in ("Properties", "FileDropOptions"):
        if isinstance(row.get(name), dict):
            converted[name[:1].lower() + name[1:]] = camel_members(row[name])
    if isinstance(row.get("steps"), list):
        converted["steps"] = [part_view(part) for part in row["steps"]]
    if isinstance(row.get("UsedBy"), list):
        converted["usedBy"] = [camel_members(reference) for reference in row["UsedBy"]]
    return converted


class SignedRequests:
    def send(self, method, path, data=None, token=None, *, tamper=False, db=None, raw=False):
        if path.split("?")[0].rstrip("/") == "/api/flow" or path.startswith("/api/flow/"):
            return self.design(method, path, data)
        request = Request()
        request.search_order = getattr(self, "search_order", None)
        request.library_detail_names = getattr(self, "library_detail_names", None)
        request.path = path
        request.command = method
        now = str(int(time.time()))
        nonce = uuid.uuid4().hex
        body = json.dumps(data).encode() if data is not None else b""
        body_hash = hashlib.sha256(body).hexdigest() if body else ""
        signed = ":".join((method, unquote(path.split("?")[0]), now, nonce, body_hash))
        signature = hmac.new((token or self.token).encode(), signed.encode(), hashlib.sha256).hexdigest()
        if tamper:
            body += b" "
        request.rfile = BytesIO(body)
        request.headers = {"Content-Length": str(len(body)), "X-Timestamp": now,
                           "X-Nonce": nonce, "X-Signature": signature}
        if data is not None:
            request.headers["Content-Type"] = "application/json"
        reply = public_api.serve(request, self.con, data=getattr(self, "data", None), wake=Event(), db=db)
        if raw or len(reply) != 2:
            return reply
        return reply

    def store(self, document):
        """Save an engine document as the server stores it, for cases a blueprint cannot express."""
        import flow_packages
        import public_workflows as workflows
        from types import SimpleNamespace

        doc = {**workflows.SIGNED_SAVE_DEFAULTS, **workflows.translate_flow(document, signed=True)}
        doc["Properties"] = workflows.flow_properties(doc.get("Properties"), for_storage=True)
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            return workflows.store_document(self.con, SimpleNamespace(client_address=("127.0.0.1", 0)), doc,
                                            workflows.flow_catalog(self.con), flow_packages.failure_catalog(self.con))

    def design(self, method, path, data=None):
        """Reach the blueprint routes with the engine's document form.

        Many cases here build the document the engine compiles and name the routes by their earlier
        spelling. This turns each call into the blueprint route a client uses, sends a blueprint, and
        gives the answer back as that document. It goes when these cases are written as blueprints.
        """
        import blueprint
        import public_workflows as workflows
        from urllib.parse import parse_qs, urlsplit

        root = "/api/blueprints"
        split = urlsplit(path)
        suffix = split.path[len("/api/flow"):].strip("/")
        query = {key.casefold(): values[-1] for key, values in parse_qs(split.query, keep_blank_values=True).items()}
        flag = lambda name: query.get(name, "false").casefold() == "true"

        def view(saved):
            return flow_response_view(workflows.signed_flow_output(blueprint.decode(saved)))

        def answer(reply, empty=False):
            status, result = reply
            if status == 404:
                return 204, b""
            if status in (200, 201) and blueprint.is_blueprint(result):
                return 200, b"" if empty else view(result)
            return status, result

        def incoming(document):
            doc = {**workflows.SIGNED_SAVE_DEFAULTS, **workflows.translate_flow(document, signed=True)}
            if doc.get("Uid") in (None, "00000000-0000-0000-0000-000000000000"):
                doc.pop("Uid", None)
            return blueprint.encode(doc)

        if method == "PUT" and not suffix:
            if flag("uniquename"):
                return answer(self.send("POST", root + "/import", incoming(data)))
            return answer(self.send("PUT", root, incoming(data)))
        if method == "GET" and suffix in ("", "list-all"):
            status, rows = self.send("GET", root)
            if suffix:
                kinds = list(blueprint.KINDS)
                return status, [{"uid": row["id"], "name": row["name"], "type": kinds.index(row["kind"]),
                                 **({"usedBy": [{"uid": use["id"], "name": use["name"], "kind": use["kind"]}
                                               for use in row["used_by"]]} if row.get("used_by") else {})}
                                for row in rows]
            return status, [view(self.send("GET", root + "/" + row["id"])[1]) for row in rows]
        if method == "DELETE":
            status, result = self.send("POST", root + "/delete", {"ids": data.get("Uids", data.get("uids"))})
            return status, b"" if status == 200 else result
        if suffix.startswith("state/"):
            identifier = suffix.removeprefix("state/")
            if "enable" not in query:
                return answer(self.send("GET", root + "/" + identifier))
            return answer(self.send("POST", f"{root}/{identifier}/" + ("enable" if flag("enable") else "disable")))
        if suffix.endswith("/rename"):
            return answer(self.send("POST", f"{root}/{suffix}", {"name": query.get("name", "")}), empty=True)
        if suffix.startswith("duplicate/"):
            return answer(self.send("POST", f"{root}/{suffix.removeprefix('duplicate/')}/copy",
                                    {"as_drop_form": flag("asfiledropflow")}))
        if suffix.startswith("set-default/"):
            return answer(self.send("POST", f"{root}/{suffix.removeprefix('set-default/')}/default",
                                    {"default": flag("isdefault")}), empty=True)
        if suffix.startswith("failure-flow/by-library/"):
            return answer(self.send("GET", root + "/failure-default"))
        if suffix == "restore-defaults":
            status, result = self.send("POST", root + "/restore-starters", {"replace": flag("replaceexisting")})
            return status, b"" if status == 200 else result
        if suffix == "export":
            wanted = parse_qs(split.query).get("uids", [])
            return self.send("POST", root + "/export", {"ids": wanted})
        if suffix == "import":
            document = json.loads(data)
            if not blueprint.is_blueprint(document):
                stated = any(key.casefold() == "enabled" for key in document)
                document = incoming(document)
                if not stated:
                    del document["enabled"]
            return answer(self.send("POST", root + "/import", {"blueprint": document, "as_drop_form": flag("asfiledropflow")}))
        return answer(self.send(method, root + "/" + suffix, data))


class PublicObjectsTests(SignedRequests, unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        public_api.setup(self.con)
        public_api.setup_objects(self.con)
        import file_properties

        self.con.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,status TEXT,flow TEXT)")
        file_properties.setup(self.con)
        environment = patch.dict(os.environ, {"NOCTIFLUX_API_TOKEN": ""})
        environment.start()
        self.addCleanup(environment.stop)
        self.token = public_api.configure(self.con, {"enabled": True})["token"]

    def test_tag_lookup_update_and_delete(self):
        status, tag = self.send("POST", "/api/tags", {"name": "Review Café #1", "icon": "label"})
        self.assertEqual(status, 201)
        self.assertEqual(set(tag), {"id", "name", "description", "icon", "created", "modified"})
        self.assertIsNone(tag["description"])
        self.assertEqual(self.send("GET", "/api/tags/by-name/Review%20Caf%C3%A9%20%231?x=1"), (200, tag))
        self.assertEqual(self.send("GET", "/api/tags/by-name/review%20caf%C3%A9%20%231?x=1")[0], 404)
        self.assertEqual(self.send("POST", "/api/tags", {"name": tag["name"].upper()})[0], 409)
        self.assertEqual(self.send("POST", "/api/tags", {"name": "Other", "Uid": tag["id"]})[0], 400)
        status, changed = self.send("PUT", "/api/tags/" + tag["id"], {"name": "Review", "description": "Updated"})
        self.assertEqual(status, 200)
        self.assertEqual((changed["created"], changed["icon"], changed["description"]),
                         (tag["created"], "label", "Updated"))
        self.assertEqual(self.send("GET", "/api/tags/" + tag["id"]), (200, changed))
        self.assertEqual(self.send("PUT", "/api/tags/" + str(uuid.uuid4()), {"name": "Absent"})[0], 404)
        with self.con:
            self.con.execute("INSERT INTO file_tags VALUES('job',?)", (tag["id"],))
        self.assertEqual(self.send("POST", "/api/tags/delete", {"ids": [tag["id"], "invalid"]})[0], 400)
        self.assertEqual(self.send("GET", "/api/tags"), (200, [changed]))
        self.assertEqual(self.send("DELETE", "/api/tags/" + tag["id"]), (204, b""))
        self.assertEqual(self.send("GET", "/api/tags/" + tag["id"])[0], 404)
        self.assertEqual(self.send("DELETE", "/api/tags/" + tag["id"])[0], 404)
        self.assertEqual(self.con.execute("SELECT count(*) FROM file_tags").fetchone()[0], 0)

    def test_script_tag_replacement_preserves_order_and_membership(self):
        import file_properties

        _, first = self.send("POST", "/api/tags", {"name":"Café"})
        _, second = self.send("POST", "/api/tags", {"name":"Review"})
        alpha,beta = first["id"],second["id"]
        empty = file_properties.EMPTY_TAG
        with self.con:
            self.con.execute("INSERT INTO jobs(id,status) VALUES('job','Complete')")
            count = file_properties.access(self.con,"job","set-tags-by-name",None,
                                           ["Review","missing","REVIEW","Cafe\u0301"])
            self.assertEqual(count,4)
            self.assertEqual(file_properties.tag_list(self.con,"job"),[beta,empty,beta,alpha])
            self.assertEqual([row[0] for row in self.con.execute("SELECT uid FROM file_tags ORDER BY rowid")],
                             [beta,empty,alpha])
        self.assertEqual(self.send("POST", "/api/tags/delete", {"ids":[alpha]})[0],204)
        self.assertEqual(file_properties.tag_list(self.con,"job"),[beta,empty,beta])
        with self.con:
            count = file_properties.access(self.con,"job","append-tags-by-name",None,["review",None])
            self.assertEqual(count,2)
            self.assertEqual(file_properties.tag_list(self.con,"job"),[beta,empty])
            file_properties.access(self.con,"job","set-tags-by-name",None,["Review","Review"])
            self.con.execute("DELETE FROM jobs WHERE id='job'")
        self.assertFalse(file_properties.tag_list(self.con,"job"))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM file_tag_orders").fetchone()[0],0)

    def test_global_variables_and_token_rotation(self):
        payload = {"name": "Example.Title", "value": "The first value"}
        self.assertEqual(self.send("POST", "/api/variables", payload, tamper=True)[0], 401)
        self.assertEqual(public_api.workflow_variables(self.con), {})
        status, variable = self.send("POST", "/api/variables", payload)
        self.assertEqual(status, 201)
        self.assertEqual(self.send("POST", "/api/variables", {**payload, "name": payload["name"].upper()})[0], 409)
        self.assertEqual(public_api.workflow_variables(self.con), {payload["name"]: payload["value"]})
        self.assertNotIn("token", public_api.admin_settings(self.con))
        rotated = public_api.configure(self.con, {"rotate": True})["token"]
        self.assertEqual(self.send("GET", "/api/variables")[0], 401)
        self.assertEqual(self.send("GET", "/api/variables", token=rotated), (200, [variable]))
        public_api.configure(self.con, {"enabled": False})
        self.assertEqual(self.send("GET", "/api/variables", token=rotated)[0], 404)
        self.assertEqual(public_api.workflow_variables(self.con), {payload["name"]: payload["value"]})

class PublicWorkflowTests(SignedRequests, unittest.TestCase):
    def setUp(self):
        import app
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.data = self.folder / "server"
        with patch.object(app, "DATA", self.data):
            app.setup()
            self.con = app.db()
        self.addCleanup(self.con.close)
        self.token = public_api.configure(self.con, {"enabled": True, "rotate": True})["token"]

    def files(self, query=""):
        status, body = self.send("GET", "/api/files" + query)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["total"] >= len(body["files"]), True)
        return body["files"]

    def test_signed_head_authenticates_and_returns_empty_not_found(self):
        identifier = str(uuid.uuid4())
        for route in ("/api/status", "/api/help", "/api/blueprints", "/api/files/" + identifier + "/download"):
            with self.subTest(route=route):
                self.assertEqual(self.send("HEAD", route), (404, b""))
        self.assertEqual(self.send("HEAD", "/api/status", token="wrong-token")[0], 401)
        self.assertEqual(self.send("GET", "/api/status")[0], 200)

    def test_signed_overview_uses_the_current_native_title(self):
        import job_records
        import reporting

        job = uuid.uuid4().hex
        caption = "Canvas caption"
        self.addCleanup(reporting.clear_step, job)
        with self.con:
            self.con.execute("INSERT INTO jobs(id,name,status,stage) VALUES(?,'input.txt','Running',?)", (job, caption))
        reporting.begin_step(job, "attempt", 3, caption, percent=40, total_parts=5, signed_title="Sleep")
        code, overview = self.send("GET", "/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(set(overview), {"queued", "processing", "done", "elapsed_seconds", "files"})
        item, = overview["files"]
        self.assertEqual(item, {"name": "input.txt", "relative_path": "input.txt", "library": "Manually Added",
                                "step": "Sleep", "step_percent": 40})
        detail = job_records.details(self.con, self.folder, job)
        self.assertEqual(detail["stepPercent"], 40)
        self.assertAlmostEqual(detail["overallPercent"], 68)
        self.assertEqual(self.con.execute("SELECT stage FROM jobs WHERE id=?", (job,)).fetchone(), (caption,))

        with self.con:
            self.con.execute("UPDATE jobs SET stage='Saving' WHERE id=?", (job,))
        item, = self.send("GET", "/api/status")[1]["files"]
        self.assertEqual((item["step"], item["step_percent"]), ("Saving", 0))

    def test_signed_overview_counts_the_unprocessed_and_success_buckets(self):
        jobs = {name: uuid.uuid4() for name in ("ready", "held", "disabled", "finished", "failed")}
        with self.con:
            self.con.executemany("INSERT INTO jobs(id,name,status) VALUES(?,?,?)", [
                (jobs[name].hex, f"{name}.txt", state) for name, state in (
                    ("ready", "Queued"), ("held", "Queued"), ("disabled", "Queued"),
                    ("finished", "Complete"), ("failed", "Failed"),
                )
            ])
        for name, state in (("held", "on_hold"), ("disabled", "disabled")):
            self.assertEqual(self.send("POST", "/api/files/status",
                                       {"ids": [str(jobs[name])], "status": state}), (204, b""))
        self.assertEqual(self.send("GET", "/api/status"), (200, {
            "queued": 1, "processing": 0, "done": 1, "elapsed_seconds": None, "files": [],
        }))
        self.assertEqual(self.send("GET", "/api/files/counts"), (200, {
            "queued": 1, "done": 1, "processing": 0, "failed": 1, "on_hold": 1, "disabled": 1, "out_of_schedule": 0}))
        self.assertEqual(self.send("POST", "/api/files/status",
                                   {"ids": [str(jobs["ready"])], "status": "out_of_schedule"}), (204, b""))
        self.assertEqual(self.send("GET", "/api/status")[1]["queued"], 0)

    def test_signed_integrated_overview_orders_runner_buckets_and_shared_bucket_entries(self):
        cohort = ((1, "later-bucket.txt"), (37, "first-collision.txt"),
                  (2, "last-bucket.txt"), (74, "second-collision.txt"))
        with self.con:
            for sequence, (hash_value, name) in enumerate(cohort):
                uid = uuid.UUID(f"{hash_value:08x}-0000-0000-0000-000000000000").hex
                self.con.execute("INSERT INTO jobs(id,name,status,stage) VALUES(?,?,'Running','Sleep')", (uid, name))
                self.con.execute("UPDATE report_jobs SET started=? WHERE job=?", (f"2026-01-01 00:00:0{sequence}", uid))
        with patch("agents.os.process_cpu_count", return_value=8, create=True):
            code, overview = self.send("GET", "/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(overview["processing"], 4)
        self.assertEqual([row["name"] for row in overview["files"]],
                         ["first-collision.txt", "second-collision.txt", "later-bucket.txt", "last-bucket.txt"])

    def test_native_polling_late_log_is_selected_only_for_the_completed_lease(self):
        from app import CLAIM
        import job_events
        import remote

        flow = self.create_flow()
        sample = self.folder / "fixture.txt"
        sample.write_bytes(b"polling log input")
        self.assertEqual(self.send("POST", "/api/files",
                                  {"blueprint": flow["uid"], "paths": [str(sample)]})[0], 204)
        key, = self.con.execute("SELECT id FROM jobs").fetchone()
        signed_log = f"/api/files/{uuid.UUID(key)}/log"
        node_token = "native-polling-fixture"

        def post(path, headers=None, payload=None):
            request = Request()
            request.command = "POST"
            request.path = "/node/" + path
            body = json.dumps(payload).encode() if payload is not None else b""
            request.rfile = BytesIO(body)
            request.headers = {"Authorization": "Bearer " + node_token, "X-Node": "Poller",
                               "Content-Length": str(len(body)), **(headers or {})}
            request.send_error = lambda code, *_: (code, None)
            self.con.commit()
            return remote.handle(request, self.con, self.data, CLAIM)

        with patch.dict(os.environ, NOCTIFLUX_NODE_TOKEN=node_token):
            code, claimed = post("claim", {remote.POLLING_LOG_RELAY: "1"})
            self.assertEqual(code, 200)
            self.assertEqual(claimed["polling_log_job"], key)
            scope = {"X-Lease": claimed["lease"], remote.POLLING_LOG_JOB: key}
            main = {"part":"Test", "message":"canonical\0output"}
            self.assertEqual(post("log", scope, main), (200, True))
            self.assertEqual(post("log-relay", scope, main), (200, True))
            self.assertEqual(post("log-relay", {**scope, "X-Lease": "a" * 43}, main)[0], 409)
            runner_events = job_events.page(self.con, key, "runner", 0)["events"]
            self.assertEqual([entry[2] for entry in runner_events], ["canonical\0output [Test]"])
            self.assertEqual(post("no-output", scope)[0], 200)
            self.assertIn(b"canonical\0output [Test]", self.send("GET", signed_log + "/download")[1])
            self.assertEqual(post("log-relay", scope, {"part":"Test", "message":"late\0output"}), (200, True))
            for suffix in ("/download", ""):
                self.assertEqual(self.send("GET", signed_log + suffix), (200, b"late\0output [Test]\n"))
            self.assertIn(b"canonical\0output [Test]", self.send("GET", signed_log + "?format=html")[1])
            self.assertEqual(job_events.page(self.con, key, "runner", 0)["events"], runner_events)
            with self.con:
                self.con.execute("UPDATE jobs SET status='Queued' WHERE id=?", (key,))
            code, later = post("claim", {})
            self.assertEqual(code, 200)
            self.assertNotIn("polling_log_job", later)
            self.assertNotEqual(later["lease"], claimed["lease"])
            self.assertEqual(post("log-relay", scope, main)[0], 409)
            self.assertNotIn(b"late\0output", self.send("GET", signed_log + "/download")[1])

    def test_native_polling_step_logs_keep_the_complete_record_and_late_view(self):
        from app import CLAIM
        import job_events
        import remote

        flow = self.create_flow()
        sample = self.folder / "step.txt"
        sample.write_bytes(b"native Polling step-log fixture")
        self.assertEqual(self.send("POST", "/api/files",
                                  {"blueprint": flow["uid"], "paths": [str(sample)]})[0], 204)
        key, = self.con.execute("SELECT id FROM jobs").fetchone()
        route = f"/api/files/{uuid.UUID(key)}/log"
        node_token = "native-step-log-fixture"

        def post(path, headers, payload=None):
            request = Request()
            request.command = "POST"
            request.path = "/node/" + path
            body = json.dumps(payload).encode() if payload is not None else b""
            request.rfile = BytesIO(body)
            request.headers = {"Authorization": "Bearer " + node_token, "X-Node": "Poller",
                               "Content-Type": "application/json", "Content-Length": str(len(body)), **headers}
            request.send_error = lambda code, *_: (code, None)
            self.con.commit()
            return remote.handle(request, self.con, self.data, CLAIM)

        with patch.dict(os.environ, NOCTIFLUX_NODE_TOKEN=node_token):
            feature = {remote.POLLING_LOG_RELAY: "1", remote.POLLING_LOG_EVENTS: "1", remote.POLLING_LOG_OUTCOME: "1"}
            code, claim = post("claim", feature)
            self.assertEqual(code, 200)
            self.assertTrue(claim["polling_log_events"])
            self.assertTrue(claim["polling_log_outcome"])
            self.assertEqual(claim["polling_log_job"], key)
            scope = {"X-Lease": claim["lease"], remote.POLLING_LOG_JOB: key, remote.POLLING_LOG_EVENTS: "1"}
            stage = {"part": "Check", "label": "Checking file", "active": True}
            self.assertEqual(post("stage", scope, stage), (200, True))
            result = {"part": "Check", "output": 2, "depth": 0, "duration": 1_234_567_890}
            self.assertEqual(post("execution", scope, result), (200, True))
            step_log = "Step duration: 1.2345678 seconds\nStep output: 2"
            entry = {"part": "Check", "message": step_log}
            self.assertEqual(post("log-relay", scope, entry), (200, True))
            complete = job_events.page(self.con, key, "runner", 0)["events"]
            self.assertEqual([row[2] for row in complete], ["Checking file [Check]", step_log + " [Check]"])
            terminal = {**scope, remote.POLLING_LOG_OUTCOME: "[2000000000,31,null]"}
            self.assertEqual(post("no-output", {**terminal, remote.POLLING_LOG_OUTCOME: "[true,31,null]"})[0], 400)
            self.assertEqual(post("no-output", terminal)[0], 200)
            full = self.send("GET", route + "/download")[1]
            self.assertIn(b"Checking file [Check]", full)
            self.assertIn(b"Runner input: 31 bytes", full)
            accepted = {"part": "Runner", "message": "Runner status: completed without transferable output", "outcome": True}
            rejected = {**accepted, "message": "Runner status: failed"}
            self.assertEqual(post("log-relay", scope, rejected)[0], 409)
            self.assertEqual(post("log-relay", scope, accepted), (200, True))
            self.assertEqual(self.send("GET", route + "/download"), (200, (accepted["message"] + " [Runner]\n").encode()))
            self.assertEqual(post("log-relay", scope, {**entry, "outcome": True}), (200, True))
            expected = (accepted["message"] + " [Runner]" + step_log + " [Check]\n").encode()
            for suffix in ("/download", ""):
                self.assertEqual(self.send("GET", route + suffix), (200, expected))
            self.assertIn(b"Checking file [Check]", self.send("GET", route + "?format=html")[1])
            canonical = job_events.page(self.con, key, "runner", 0)["events"]
            self.assertEqual(canonical[:len(complete)], complete)
            self.assertEqual(canonical[-1][2], accepted["message"] + " [Runner]")

    def test_polling_relay_selects_the_log_after_an_overlapping_completion_commit(self):
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import closing
        import app
        import job_events
        import remote

        flow = self.create_flow()
        sample = self.folder / "overlap.txt"
        sample.write_bytes(b"terminal log ordering fixture")
        self.assertEqual(self.send("POST", "/api/files",
                                  {"blueprint": flow["uid"], "paths": [str(sample)]})[0], 204)
        key, = self.con.execute("SELECT id FROM jobs").fetchone()
        signed_log = f"/api/files/{uuid.UUID(key)}/log"
        token = "polling-commit-order-fixture"
        release_commit = Event()
        ready_to_commit = Event()
        relay_at_database = Event()

        def post(con, path, headers, payload=None):
            request = Request()
            request.command = "POST"
            request.path = "/node/" + path
            body = json.dumps(payload).encode() if payload else b""
            request.rfile = BytesIO(body)
            request.headers = {"Authorization": "Bearer " + token, "X-Node": "Poller",
                               "Content-Length": str(len(body)), **headers}
            request.send_error = lambda code, *_: (code, None)
            return remote.handle(request, con, self.data, app.CLAIM)

        remember_completion = job_events.retain_native_polling_completion

        def before_commit(con, job, executor):
            remember_completion(con, job, executor)
            ready_to_commit.set()
            self.assertTrue(release_commit.wait(10), "The fixture did not release the terminal transaction")

        class ObservedRelay:
            def __init__(self, con):
                self.con = con

            def __getattr__(self, name):
                return getattr(self.con, name)

            def execute(self, statement, *args):
                if statement == "BEGIN IMMEDIATE":
                    relay_at_database.set()
                result = self.con.execute(statement, *args)
                if statement.startswith("SELECT 1 FROM leases"):
                    relay_at_database.set()
                return result

        with patch.dict(os.environ, NOCTIFLUX_NODE_TOKEN=token), patch.object(app, "DATA", self.data):
            connect = getattr(self, "polling_connection_factory", app.db)
            features = {remote.POLLING_LOG_RELAY: "1", remote.POLLING_LOG_EVENTS: "1",
                        remote.POLLING_LOG_OUTCOME: "1"}
            self.con.commit()
            status, worker = post(self.con, "claim", features)
            self.assertEqual(status, 200)
            scope = {"X-Lease": worker["lease"], remote.POLLING_LOG_JOB: key}
            self.assertEqual(post(self.con, "log", scope, {"part": "Check", "message": "canonical log"}), (200, True))
            terminal = {**scope, remote.POLLING_LOG_EVENTS: "1", remote.POLLING_LOG_OUTCOME: "[2000000000,31,null]"}
            tail = {"part": "Runner", "outcome": True, "message": "Runner status: completed without transferable output"}

            def complete():
                with closing(connect()) as con:
                    return post(con, "no-output", terminal)

            def relay():
                with closing(connect()) as con:
                    return post(ObservedRelay(con), "log-relay", scope, tail)

            with patch.object(job_events, "retain_native_polling_completion", before_commit), ThreadPoolExecutor(2) as workers:
                terminal_report = workers.submit(complete)
                try:
                    self.assertTrue(ready_to_commit.wait(8), "The terminal transaction did not reach log publication")
                    append = workers.submit(relay)
                    self.assertTrue(relay_at_database.wait(8), "The relay did not reach the database")
                finally:
                    release_commit.set()
                self.assertEqual(terminal_report.result(timeout=10), (200, True))
                self.assertEqual(append.result(timeout=10), (200, True))

        expected = (tail["message"] + " [Runner]\n").encode()
        for suffix in ("/download", ""):
            self.assertEqual(self.send("GET", signed_log + suffix), (200, expected))
        self.assertIn(b"canonical log [Check]", self.send("GET", signed_log + "?format=html")[1])

    def test_signed_library_detection_dates_preserve_wall_time_and_precision(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace

        import libraries

        flow = self.create_flow()
        root = self.folder / "watched"
        root.mkdir()
        stamp = 1_700_000_000
        utc = datetime.fromtimestamp(stamp, timezone.utc)
        local = utc.astimezone()
        utc_wire = utc.isoformat().replace("+00:00", "Z")
        local_ticks = int(local.replace(tzinfo=timezone.utc).timestamp())
        metadata = SimpleNamespace(st_mtime=stamp, st_mtime_ns=stamp * 1_000_000_000)
        size_detect = {"modified": {"mode": "after", "lower": stamp - 1}}
        self.assertTrue(libraries.detects(metadata, size_detect, stamp + 1))
        base = {"path": str(root), "blueprint": flow["uid"], "enabled": False}
        cases = (
            ("UTC", "after", {"date": utc_wire}, utc_wire, False),
            ("numeric", "after", {"date": utc.isoformat()}, local.isoformat(), stamp > local_ticks),
            ("bare", "after", {"date": utc_wire[:-1]}, utc_wire[:-1], False),
            ("tick", "before", {"date": utc_wire.replace("Z", ".0000001Z")},
             utc_wire.replace("Z", ".0000001Z"), True),
            ("null", "before", {"date": None}, None, False),
            ("omitted", "after", {}, None, False),
        )
        for name, mode, setting, wire, accepted in cases:
            with self.subTest(name=name):
                request = {**base, "name": name, "detection": {"modified": {"mode": mode, **setting}}}
                status, created = self.send("POST", "/api/libraries", request)
                self.assertEqual(status, 201, created)
                self.assertEqual(created["detection"]["modified"], {"mode": mode, "date": wire})
                status, saved = self.send("GET", "/api/libraries/" + created["id"])
                self.assertEqual(status, 200)
                self.assertEqual(saved["detection"]["modified"]["date"], wire)
                options = next(lib for lib in libraries.snapshot(self.con) if lib["name"] == name)
                self.assertEqual(libraries.detects(metadata, options["detection"], stamp + 1), accepted)

    def script_request(self, method, path, data=None):
        """Save a script: a document that carries its id is changed, any other is created."""
        if method == "POST" and path == "/api/scripts" and data.get("id"):
            fields = ("name", "code", "type", "language", "description", "author", "parameters", "outputs")
            return self.send("PUT", path + "/" + data["id"], {key: data[key] for key in fields if key in data})
        return self.send(method, path, data)

    def test_signed_script_save_uses_portable_header_and_wire_fields(self):
        source = "function Script(sample) { return 1; }"
        code = ("/**\n * @name Metadata name\n * @description Header description\n"
                " * @author Fixture Author\n * @param {string} sample Header parameter\n"
                " * @output Continue\n */\n" + source)
        request = {"name": "Request name", "code": code, "type": "flow", "description": "Request description"}
        status, saved = self.send("POST", "/api/scripts", request)
        self.assertEqual(status, 201, saved)
        self.assertEqual(saved["name"], "Metadata name")
        self.assertEqual(saved["code"], source)
        self.assertEqual((saved["type"], saved["language"]), ("flow", "javascript"))
        self.assertEqual(saved["description"], "Header description")
        self.assertEqual(saved["author"], "Fixture Author")
        self.assertEqual(saved["parameters"], [{"name": "sample", "type": "string", "description": "Header parameter"}])
        self.assertEqual(saved["outputs"], ["Continue"])
        route = "/api/scripts/" + saved["id"]
        self.assertEqual(self.send("GET", route + "/code"), (200, source.encode()))
        stored = saved
        self.assertEqual(self.send("GET", "/api/scripts?type=flow"), (200, [stored]))
        self.assertEqual(self.send("GET", "/api/scripts?type=shared"), (200, []))
        self.assertEqual(self.send("GET", "/api/scripts"), (200, [stored]))
        self.assertEqual(self.send("GET", "/api/scripts?type=other")[0], 400)

        status, changed = self.send("PUT", route, {"description": "Changed", "outputs": ["Yes", "No"]})
        self.assertEqual(status, 200, changed)
        self.assertEqual((changed["name"], changed["code"], changed["description"], changed["outputs"],
                          changed["parameters"]),
                         ("Metadata name", source, "Changed", ["Yes", "No"], saved["parameters"]))
        for bad in ({"Name": "x"}, {"type": 0}, {"language": "ruby"}, {"outputs": [{"Key": 1}]}):
            with self.subTest(bad=bad):
                self.assertEqual(self.send("PUT", route, bad)[0], 400)
        self.assertEqual(self.send("POST", "/api/scripts/validate", {"code": source}), (204, b""))
        self.assertEqual(self.send("POST", "/api/scripts/validate", {"code": "function ("})[0], 400)

        status, duplicate = self.send("POST", route + "/copy")
        self.assertEqual(status, 201, duplicate)
        self.assertNotEqual(duplicate["id"], saved["id"])
        self.assertEqual(duplicate["name"], "Metadata name (2)")
        self.assertEqual(duplicate["code"], source)
        missing = "/api/scripts/" + str(uuid.uuid4())
        for method, path in (("GET", missing), ("POST", missing + "/copy"), ("PUT", missing), ("DELETE", missing),
                             ("GET", missing + "/code"), ("GET", missing + "/export")):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.send(method, path, {} if method == "PUT" else None)[0], 404)
        self.assertEqual(self.send("DELETE", "/api/scripts/" + duplicate["id"]), (204, b""))
        self.assertEqual(self.send("POST", "/api/scripts/delete", {"ids": [saved["id"]]}), (204, b""))
        self.assertEqual(self.send("GET", "/api/scripts"), (200, []))

    def test_signed_flow_script_syntax_and_missing_entry_are_distinct(self):
        import native_javascript

        header = "/**\n * @output Continue\n */\n"
        cases = (
            ("const Script = () => 1;", 201, None),
            ("log.info('premature output');", 201, None),
            ("const value = 1;\nreturn value;", 201, None),
            ("const value = 1; return value;", 400, b"Line 1: Illegal return statement"),
            ("function Script(", 400, b"Line 1: Unexpected end of input"),
        )
        for index, (source, expected, diagnostic) in enumerate(cases):
            with self.subTest(source=source):
                request = {"name": f"Portable validation {index}", "type": "flow", "code": header + source}
                status, response = self.send("POST", "/api/scripts", request)
                self.assertEqual(status, expected)
                if diagnostic is not None:
                    self.assertEqual(response, {"error": diagnostic.decode()})
                    continue
                self.assertEqual(response["code"], source)
                saved = {"uid": response["id"], "name": response["name"], "language": 0,
                         "code": source, "parameters": []}
                variables = {native_javascript.SCRIPTS: {"documents": {saved["uid"]: saved}}}
                self.assertEqual(self.send("GET", "/api/scripts/" + saved["uid"] + "/code"),
                                 (200, source.encode()))
                node = {"native": "Script:" + saved["uid"], "model": {}, "id": "fixture", "ports": [1]}
                messages = []
                with self.assertRaisesRegex(ValueError, "A Flow script needs a Script function"):
                    native_javascript.evaluate(node, variables, self.folder, self.folder, messages.append)
                line = 6 if "\n" in source else 5
                self.assertEqual(messages, ["Failed executing script: Error while loading module: error in module "
                                            f"'Script': Unexpected token 'export' (Script:{line}:1)"])

    def test_saved_javascript_keeps_writes_and_reports_only_explicit_failure(self):
        import native_javascript
        from graph import ScriptFlowFailure

        cases = (
            ("throw new Error('Unexpected');", "", "Failed executing script: Unexpected"),
            ("return -1;", "", None),
            ("return job.fail('Explicit reason');", "Explicit reason", "Explicit reason"),
        )
        for statement, reason, log in cases:
            with self.subTest(statement=statement):
                uid = str(uuid.uuid4())
                script = {"uid": uid, "name": "Fixture", "language": 0, "parameters": [],
                          "code": "function Script() { vars.set('Probe', 'kept'); " + statement + " }"}
                variables = {native_javascript.SCRIPTS: {"documents": {uid: script}}}
                node = {"native": "Script:" + uid, "model": {}, "id": "fixture", "ports": [1]}
                messages = []
                with self.assertRaises(ScriptFlowFailure) as failure:
                    native_javascript.evaluate(node, variables, self.folder, self.folder, messages.append)
                self.assertEqual(failure.exception.reported_reason, reason)
                self.assertEqual(variables["Probe"], "kept")
                self.assertEqual(messages, [log] if log else [])

    def create_flow(self):
        import interchange
        definition = interchange.to_native("Signed workflow", ["Copy file"])
        definition["Enabled"] = True
        status, flow = self.send("PUT", "/api/flow", definition)
        self.assertEqual(status, 200, flow)
        return flow

    def test_goto_freezes_disabled_failure_target_and_routes_its_error(self):
        import failure_flows
        import flow_lifecycle
        import graph
        import interchange as ff

        def part(kind, model, ports, next_part=None):
            inputs, outputs, category = ports
            return dict(Uid=str(uuid.uuid4()), element=kind, Type=category,
                        Inputs=inputs, Outputs=outputs, settings=model, links=[
                            dict(Input=1, Output=1, target=next_part["Uid"])] if next_part else [])

        outcome = part(ff.LOG, {"message":"Failure destination reached", "log_type":2}, (1,1,3))
        target_input = part(ff.FAILURE_INPUT, {}, (0,1,0), outcome)
        target = dict(Uid=str(uuid.uuid4()), Name="Disabled failure target", Enabled=False, Type=1,
                      steps=[target_input, outcome])
        status, saved = self.send("PUT", "/api/flow", target)
        self.assertEqual(status, 200, saved)
        for catch in (False, True):
            with self.subTest(catch=catch):
                recovered = part(ff.LOG, {"message":"Transfer caught", "log_type":2}, (1,1,3))
                transfer = part(ff.GOTO_FLOW, {"blueprint":{"Uid":target["Uid"],"Name":target["Name"]},
                                               "update_blueprint_used":True}, (1,0,3))
                if catch:
                    transfer["error_link"] = dict(Input=1, Output=-1, target=recovered["Uid"])
                source = dict(Name=f"Goto with catch {catch}", Type=0, Enabled=True,
                              steps=[part(ff.INPUT, {}, (0,1,0), transfer), transfer] + ([recovered] if catch else []))
                status, saved = self.send("PUT", "/api/flow", source)
                self.assertEqual(status, 200, saved)
                listing_status, listing = self.send("GET", "/api/flow/list-all")
                self.assertEqual(listing_status, 200)
                entry = next(item for item in listing if item["uid"] == target["Uid"])
                self.assertIn({"uid":saved["uid"], "name":source["Name"], "kind":"blueprint"},
                              entry["usedBy"])
                key, = self.con.execute("SELECT id FROM flows WHERE name=?", (source["Name"],)).fetchone()
                local_plan = json.loads(graph.snapshot(self.con, key)[1])
                outcome["settings"]["message"] = "Unpinned edit"
                self.assertEqual(self.send("PUT", "/api/flow", target)[0], 200)
                outcome["settings"]["message"] = "Failure destination reached"
                self.assertEqual(self.send("PUT", "/api/flow", target)[0], 200)
                logs, properties = [], []
                steps = graph.iterate(local_plan, lambda:"fixture.txt", lambda:None,
                                      properties=lambda *args:properties.append(args),
                                      on_log=lambda _, message:logs.append(message))
                if catch:
                    list(steps)
                    self.assertIn("Info: Transfer caught", logs)
                else:
                    with self.assertRaises(graph.NativeFlowFailure) as failure:
                        list(steps)
                    self.assertEqual(str(failure.exception), "")
                self.assertIn("Info: Failure destination reached", logs)
                self.assertNotIn("Info: Unpinned edit", logs)
                self.assertIn(("set-flow-used",target["Uid"],target["Name"]), properties)

        state, = failure_flows.snapshot(self.con)["flows"]
        callers = {entry["uid"] for entry in state["used_by"]}
        self.assertEqual(len(callers), 2)
        self.assertEqual(self.send("DELETE", "/api/flow", {"Uids": [target["Uid"]]})[0], 409)
        with self.assertRaises(flow_lifecycle.Conflict), self.con:
            failure_flows.configure(self.con, {"action":"delete", "id":state["id"]})
        self.assertIsNone(self.con.execute("SELECT 1 FROM deleted_failure_flows").fetchone())
        self.assertEqual(self.send("DELETE", "/api/flow", {"Uids":list(callers)})[0], 200)
        self.assertEqual(failure_flows.snapshot(self.con)["flows"][0]["used_by"], [])
        with self.con:
            failure_flows.configure(self.con, {"action":"delete", "id":state["id"]})
        self.assertEqual(self.send("GET", "/api/flow/"+target["Uid"])[0], 204)

    def test_default_script_reports_explicit_reason_and_preserves_error_branch_context(self):
        import failure_flows
        import interchange
        import public_files

        status, script = self.send("POST", "/api/scripts", {"name": "Default failure reason", "type": "flow",
            "code": "/**\n * @output Continue\n */\nfunction Script() { "
                    "log.info('Handler entered'); return job.fail('Handler reason'); }"})
        self.assertEqual(status, 201, script)
        first, action, recovery = (str(uuid.uuid4()) for _ in range(3))
        handler = {"Uid": str(uuid.uuid4()), "Name": "Diagnostic handler", "Type": 1, "Enabled": True,
                   "Default": True, "steps": [
                       {"Uid": first, "element": interchange.FAILURE_INPUT, "Type": 0,
                        "Name": "Failure Input", "Inputs": 0, "Outputs": 1, "settings": {},
                        "links": [{"Output": 1, "Input": 1, "target": action}]},
                       {"Uid": action, "element": "Script:" + script["id"], "Type": 9,
                        "Name": "Script", "Inputs": 1, "Outputs": 1, "settings": {}, "links": [],
                        "error_link": {"Output": -1, "Input": 1, "target": recovery}},
                       {"Uid": recovery, "element": interchange.LOG, "Type": 3,
                        "Name": "Recovery", "Inputs": 1, "Outputs": 1, "links": [],
                        "settings": {"log_type": 2, "message": "Recovered {FailureReason}"}},
                   ]}
        status, saved = self.send("PUT", "/api/flow", handler)
        self.assertEqual(status, 200, saved)
        job = uuid.uuid4().hex
        source = self.data / job / "input"
        source.parent.mkdir()
        source.write_bytes(b"input")
        with self.con:
            self.con.execute("INSERT INTO jobs(id,name,flow,status,stage) VALUES(?,?,?,'Running','Primary stage')",
                             (job, "fixture.txt", "Fixture"))
            self.con.execute("INSERT INTO events(job,message,source,stamp) VALUES(?,?,'runner','2000-01-01')",
                             (job, "Final Failure Reason: Earlier attempt"))
            self.con.execute("UPDATE report_jobs SET started='2001-01-01 00:00:00.250' WHERE job=?", (job,))
            self.con.execute("INSERT INTO events(job,message,source,stamp) VALUES(?,?,'runner','2001-01-01 00:00:00')",
                             (job, "Final Failure Reason: Primary reason"))
            self.con.execute("UPDATE jobs SET status='Failed',stage='Primary reason' WHERE id=?", (job,))
        failure_flows.tick(self.con)
        self.assertTrue(failure_flows.dispatch_deferred_action(self.con, self.data))
        failure_flows.tick(self.con)
        route = "/api/files/" + str(uuid.UUID(job))
        status, details = self.send("GET", route)
        self.assertEqual((status, details["status"], details["failure"]), (200, "failed", "Handler reason"))
        self.assertEqual(source.read_bytes(), b"input")
        lines = public_files.log_text(self.con, job, "runner", None).splitlines()
        self.assertEqual([line.split("] ", 1)[1] for line in lines], [
            "Final Failure Reason: Earlier attempt", "Info: Handler entered", "Handler reason",
            "Diagnostic handler · Info: Recovered Primary reason", "Final Failure Reason: Handler reason",
        ])

    def test_agent_property_snapshot_preserves_case_and_clears_only_on_valid_update(self):
        import file_properties

        job = uuid.uuid4().hex
        values = {"FixtureKey": "stored", "fixturekey": "different", "legacy": "  "}
        with self.con:
            self.con.execute("INSERT INTO jobs(id,name,flow,status,stage) VALUES(?,?,?,'Complete','')",
                             (job, "fixture.txt", "Fixture"))
            file_properties.replace_native_snapshot(self.con, job, {"Properties": values})
            file_properties.replace_native_snapshot(self.con, job, {"Properties": {"invalid": False}})
            file_properties.replace_native_snapshot(self.con, job, {"MimeType": "text/plain"})
        route = "/api/files/" + str(uuid.UUID(job))
        status, result = self.send("GET", route)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["media"]["properties"], values)
        with self.con:
            file_properties.replace_native_snapshot(self.con, job, {"properties": {}})
        self.assertEqual(file_properties.access(self.con, job, "list-properties", None), {})

    def test_failure_working_file_report_cannot_overwrite_a_later_attempt(self):
        import failure_flows

        job = uuid.uuid4().hex
        earlier_path = str(self.folder / "earlier.txt")
        later_path = str(self.folder / "new-result.txt")
        with self.con:
            self.con.execute("INSERT INTO jobs(id,name,flow,status,stage) VALUES(?,?,?,'Failed','First')",
                             (job,"fixture.txt","Fixture"))
            failure_flows.record_native_execution(self.con,job,"First",[],"Failure","","Complete")
            earlier, = self.con.execute("SELECT id FROM failure_runs WHERE job=?", (job,)).fetchone()
            failure_flows.report_working_selection(self.con,job,earlier,{"location":earlier_path,"size":42})
        route = "/api/files/"+str(uuid.UUID(job))
        response = self.send("GET",route)[1]
        self.assertEqual((response["output_path"],response["final_bytes"]),(earlier_path,42))
        with self.con:
            self.con.execute("UPDATE jobs SET status='Queued' WHERE id=?", (job,))
            failure_flows.report_working_selection(self.con,job,earlier,{"location":earlier_path,"size":100})
            self.assertIsNone(self.con.execute("SELECT path FROM library_output_paths WHERE job=?", (job,)).fetchone())
            self.con.execute("UPDATE jobs SET status='Failed',stage='Second' WHERE id=?", (job,))
            failure_flows.record_native_execution(self.con,job,"Second",[],"Failure","","Complete")
            current, = self.con.execute("SELECT MAX(id) FROM failure_runs WHERE job=?", (job,)).fetchone()
            failure_flows.report_working_selection(self.con,job,current,{"location":later_path,"size":12})
            failure_flows.report_working_selection(self.con,job,earlier,{"location":earlier_path,"size":100})
        response = self.send("GET",route)[1]
        self.assertEqual((response["output_path"],response["final_bytes"]),(later_path,12))

    def test_failure_graph_save_guards_stale_and_read_only_documents(self):
        from uuid import uuid4
        import failure_flows
        from flow_lifecycle import Conflict
        from interchange import LOG

        uid = str(uuid4())
        doc = failure_flows.native.empty_document(uid, "Desk recovery")
        root, = doc["steps"]
        log = {"Uid":str(uuid4()),"element":LOG,"Inputs":1,"Outputs":1,
               "settings":{"log_type":2,"message":"Failure: {FailureReason}"}}
        root["links"] = [{"Input":1,"Output":1,"target":log["Uid"]}]
        doc["steps"].append(log)
        doc.update(Default=True, Tags=["operations"], Enabled=False)
        with self.con:
            handler = failure_flows.configure(self.con, {"action":"save-graph","document":doc})
        initial = failure_flows.editor_state(self.con, handler)
        self.assertEqual(initial["document"]["steps"], doc["steps"])
        self.assertEqual(initial["document"]["Revision"], 1)
        self.assertFalse(initial["document"]["Enabled"])
        first = initial["document"]
        edit = {"action":"save-graph","id":handler,"stamp":initial["stamp"],
                "document":dict(first, Description="Test recovery", Enabled=True, Revision=99)}
        with self.con:
            self.assertEqual(failure_flows.configure(self.con, edit), handler)
        saved = failure_flows.editor_state(self.con, handler)
        self.assertEqual(saved["document"], dict(first, Description="Test recovery", Enabled=True,
                                                 Revision=2, DateModified=saved["document"]["DateModified"]))
        with self.assertRaises(Conflict), self.con:
            failure_flows.configure(self.con, edit)
        with self.assertRaises(Conflict), self.con:
            failure_flows.configure(self.con, {"action":"save-graph","document":doc})
        self.assertEqual(failure_flows.editor_state(self.con, handler), saved)
        self.assertEqual(failure_flows.native.revision_catalog(self.con, handler)[0][0]["steps"], doc["steps"])

        readonly = dict(doc, Uid=str(uuid4()), Name="Protected", ReadOnly=True)
        with self.con:
            failure_flows.native.import_handler(self.con, readonly, None)
        key, = self.con.execute("SELECT handler FROM native_failure_imports WHERE uid=?", (readonly["Uid"],)).fetchone()
        state = failure_flows.editor_state(self.con, key)
        with self.assertRaisesRegex(ValueError, "read-only"), self.con:
            failure_flows.configure(self.con, {"action":"save-graph","id":key,"stamp":state["stamp"],
                                               "document":dict(state["document"],Name="Changed",ReadOnly=False)})
        self.assertEqual(failure_flows.editor_state(self.con, key), state)

    def test_state_and_signed_deletion_share_library_references(self):
        import graph
        flow = self.create_flow()
        watch = self.folder / "watch"
        watch.mkdir()
        status, library = self.send("POST", "/api/libraries", {"name": "Test library", "path": str(watch), "blueprint": flow["uid"], "enabled": False, "detection": {"size": {"mode": "between", "lower": 4, "upper": 16}}})
        self.assertEqual(status, 201, library)
        self.assertEqual(library["detection"]["size"], {"mode": "between", "lower": 4, "upper": 16})
        summary = next(row for row in self.send("GET", "/api/libraries")[1] if row["id"] == library["id"])
        self.assertEqual((summary["blueprint"], summary["formula"]), (flow["uid"], None))
        self.assertEqual((summary["files"], summary["original_bytes"], summary["final_bytes"]), (0, 0, 0))
        catalog = self.send("GET", "/api/flow/list-all")[1]
        item = next(item for item in catalog if item["uid"] == flow["uid"])
        self.assertEqual(item["usedBy"][0]["uid"], library["id"])
        self.assertEqual(self.send("DELETE", "/api/flow", {"Uids": [flow["uid"]]})[0], 409)
        status, disabled = self.send("PUT", "/api/flow/state/" + flow["uid"] + "?enable=false")
        self.assertEqual(status, 200, disabled)
        self.assertFalse(disabled["enabled"])
        self.assertEqual(disabled["revision"], flow["revision"])
        self.assertFalse(self.send("PUT", "/api/flow/state/" + flow["uid"])[1]["enabled"])
        key = self.con.execute("SELECT id FROM flows WHERE name=?", (flow["name"],)).fetchone()[0]
        with self.assertRaisesRegex(ValueError, "disabled"):
            graph.snapshot(self.con, key)

    def test_signed_manual_library_limit_is_shared_and_can_be_updated(self):
        import agents
        import app
        from libraries import MANUAL_LIBRARY_UID
        import time

        route = "/api/libraries"
        detail = f"{route}/{MANUAL_LIBRARY_UID}"
        code, library = self.send("GET", detail)
        self.assertEqual(code, 200)
        self.assertEqual((library["name"], library["max_runners"], library["enabled"]),
                         ("Manually Added", 1, True))
        self.assertEqual((library["priority"], library["exclude_hidden"]), (0, False))
        self.assertEqual(library["detection"]["created"], {"mode": "any"})
        self.assertNotIn("output", library)
        self.assertIn(MANUAL_LIBRARY_UID, [row["id"] for row in self.send("GET", route)[1]])
        status, disabled = self.send("POST", f"{detail}/disable")
        self.assertEqual((status, disabled["enabled"], disabled["max_runners"]), (200, False, 1))
        self.assertFalse(self.send("GET", detail)[1]["enabled"])

        flow = self.create_flow()
        paths = [self.folder / f"manual {index}.txt" for index in range(2)]
        for path in paths:
            path.write_bytes(b"manual fixture")
        self.assertEqual(self.send("POST", "/api/files",
                                  {"blueprint": flow["uid"], "paths": list(map(str, paths))})[0], 204)
        with self.con:
            self.con.execute("UPDATE settings SET runners=2")
            self.con.execute("UPDATE jobs SET status='Running' WHERE name=?", (paths[0].name,))

        def claim_next():
            with self.con:
                self.con.execute("BEGIN IMMEDIATE")
                return agents.claim(self.con, app.CLAIM, self.data, agents.local_uid(), 1, time.time(), local=True)[0]

        self.assertIsNone(claim_next())
        for cap in (2, 0, -1):
            code, changed = self.send("PUT", detail, {"max_runners": cap, "name": "Ignored", "enabled": False})
            self.assertEqual(code, 200, changed)
            self.assertEqual((changed["name"], changed["max_runners"], changed["enabled"]),
                             ("Manually Added", cap, True))
            self.assertEqual(self.send("GET", detail)[1]["max_runners"], cap)
            self.assertEqual(claim_next()[1], paths[1].name)

    def test_signed_manual_library_reset_delete_and_restart(self):
        import app
        import job_lifecycle
        import libraries
        import reporting
        from libraries import MANUAL_LIBRARY_UID

        route = "/api/libraries"
        detail = f"{route}/{MANUAL_LIBRARY_UID}"
        selection = {"ids": [MANUAL_LIBRARY_UID]}
        flow = self.create_flow()
        paths = {kind: self.folder / f"{kind}.txt" for kind in ("active", "queued", "same", "changed")}
        for path in paths.values():
            path.write_bytes(b"preserved")
        add = "/api/files"
        self.assertEqual(self.send("POST", add, {"blueprint": flow["uid"],
                                                "paths": list(map(str, paths.values()))})[0], 204)
        old_watched = uuid.uuid4().hex
        with self.con:
            self.con.execute("UPDATE jobs SET status='Running' WHERE name=?", (paths["active"].name,))
            self.con.execute("UPDATE jobs SET status='Complete' WHERE name IN (?,?)",
                             (paths["same"].name, paths["changed"].name))
            for kind, final in (("same", 9), ("changed", 3)):
                self.con.execute("""UPDATE report_jobs SET input_bytes=9,output_bytes=?
                    WHERE job=(SELECT id FROM jobs WHERE name=?)""", (final, paths[kind].name))
            self.con.execute("INSERT INTO jobs(id,name,status) VALUES(?,'archived-watched.txt','Complete')",
                             (old_watched,))
            self.con.execute("INSERT INTO report_library VALUES(?,?,'An old watched library')",
                             (old_watched, str(uuid.uuid4())))
            libraries.rebuild_compact_savings(self.con)
        models = self.send("GET", route)[1]
        summary = next(row for row in models if row["id"] == MANUAL_LIBRARY_UID)
        self.assertEqual((summary["files"], summary["original_bytes"], summary["final_bytes"]), (1, 9, 3))
        self.assertEqual(self.send("POST", route + "/reset", selection), (204, b""))
        self.assertCountEqual([name for name, in self.con.execute("SELECT name FROM jobs")],
                              [paths["active"].name, "archived-watched.txt"])
        self.assertEqual(self.send("GET", detail)[0], 200)
        active, started, epoch = self.con.execute("""SELECT j.id,p.started,unixepoch(p.started)
            FROM jobs j JOIN report_jobs p ON p.job=j.id WHERE j.name=?""", (paths["active"].name,)).fetchone()
        scope = self.data.resolve()
        attempt = object()
        self.addCleanup(reporting.finish_manual_run, scope, active, attempt)
        reporting.begin_manual_run(scope, active, attempt, str(paths["active"]), "", started, epoch)
        reporting.begin_step(active, attempt, 1, "Sleep", 25)
        self.assertEqual(self.send("DELETE", detail), (204, b""))
        self.assertEqual([key for key, in self.con.execute("SELECT id FROM jobs")], [old_watched])
        self.assertTrue((self.data / active / "input").is_file())
        overview = public_api.status(self.con, self.data)
        self.assertEqual(overview["processing"], 1)
        self.assertEqual(overview["files"], [{"name": str(paths["active"]), "relative_path": "",
                                                        "library": "Manually Added", "step": "Sleep",
                                                        "step_percent": 25}])
        reporting.finish_manual_run(scope, active, attempt)
        self.assertEqual(job_lifecycle.reap(self.con, self.data, job=active), set())
        self.assertFalse((self.data / active).exists())
        self.assertEqual(public_api.status(self.con, self.data)["processing"], 0)
        self.assertEqual(self.send("GET", detail)[0], 404)
        self.assertNotIn(MANUAL_LIBRARY_UID, {row["id"] for row in self.send("GET", route)[1]})
        self.assertTrue(all(path.read_bytes() == b"preserved" for path in paths.values()))
        self.assertEqual(self.send("POST", add, {"blueprint": flow["uid"], "paths": [str(paths["queued"])]})[0], 204)
        self.assertEqual(self.send("GET", detail)[0], 404)
        with patch.object(app, "DATA", self.data):
            app.setup()
        self.assertEqual(self.send("GET", detail)[1]["max_runners"], 1)
        self.assertIsNotNone(self.con.execute("SELECT id FROM jobs WHERE name=?", (paths["queued"].name,)).fetchone())

    def test_compact_library_totals_refresh_after_admission_and_start(self):
        import libraries
        import queue_controls

        catalog = "/api/libraries"
        watched = self.folder / "compact-savings"
        watched.mkdir()
        flow = self.create_flow()
        _, library = self.send("POST", catalog, {"name": "Savings", "path": str(watched), "blueprint": flow["uid"], "enabled": False})
        manual = libraries.MANUAL_LIBRARY_UID
        first, second, same_size, control = [uuid.uuid4().hex for _ in range(4)]

        def submit(job, filename, size, library=None):
            self.con.execute("INSERT INTO jobs(id,name,status) VALUES(?,?,'Queued')", (job, filename))
            self.con.execute("UPDATE report_jobs SET input_bytes=? WHERE job=?", (size,job))
            if library:
                self.con.execute("INSERT INTO report_library VALUES(?,?,'Savings')", (job, library))

        def deadline():
            return self.con.execute("SELECT refresh_at FROM compact_library_savings").fetchone()[0]

        def totals():
            return {row["id"]: (row["files"], row["original_bytes"], row["final_bytes"])
                    for row in self.send("GET", catalog)[1]}

        with self.con:
            submit(first, "first.txt", 25)
            submit(second, "second.txt", 36, library["id"])
            submit(same_size, "equal.txt", 16)
            self.con.execute("UPDATE jobs SET status='Running' WHERE id=?", (first,))
            self.con.execute("UPDATE jobs SET status='Complete' WHERE id=?", (first,))
            self.con.execute("UPDATE report_jobs SET output_bytes=6 WHERE job=?", (first,))
        due = deadline()
        libraries.refresh_compact_savings(self.con, due - 0.01)
        self.assertEqual(totals(), {manual: (0, 0, 0), library["id"]: (0, 0, 0)})
        libraries.refresh_compact_savings(self.con, due)
        self.assertEqual(totals(), {manual: (1, 25, 6), library["id"]: (0, 0, 0)})
        with self.con:
            self.con.execute("UPDATE jobs SET status='Complete' WHERE id IN (?,?)", (second, same_size))
            self.con.execute("UPDATE report_jobs SET output_bytes=7 WHERE job=?", (second,))
            self.con.execute("UPDATE report_jobs SET output_bytes=16 WHERE job=?", (same_size,))
        self.assertIsNone(deadline())
        self.assertEqual(totals()[library["id"]], (0, 0, 0))
        with self.con:
            submit(control, "refresh.txt", 12)
        libraries.refresh_compact_savings(self.con, deadline())
        self.assertEqual(totals(), {manual: (1, 25, 6), library["id"]: (1, 36, 7)})
        with self.con:
            queue_controls.apply(self.con, control, "cancel-queued")
        self.assertIsNotNone(deadline())
        with self.con:
            self.con.execute("UPDATE report_jobs SET output_bytes=5 WHERE job=?", (second,))
            self.con.execute("DELETE FROM jobs WHERE id=?", (control,))
        pending = deadline()
        self.assertEqual(totals()[library["id"]], (1, 36, 7))
        self.assertEqual(self.send("PUT", f"{catalog}/{manual}", {"max_runners": 1})[0], 200)
        self.assertEqual(totals()[library["id"]], (1, 36, 5))
        self.assertEqual(deadline(), pending)

    def test_signed_library_schedule_roundtrips_and_updates_only_the_requested_schedule(self):
        flow = self.create_flow()
        folder = self.folder.resolve() / "weekly-library"
        folder.mkdir()
        resource = "/api/libraries"
        settings = {"name": "Weekly library", "path": str(folder), "enabled": False, "blueprint": flow["uid"], "scan": {"interval": 10800}}
        slots = "100" + "0" * 95 + "1" + "0" * 571 + "11"
        always = "1" * 672

        status, saved = self.send("POST", resource, {**settings, "scan": {"interval": 10800, "schedule": slots}})
        self.assertEqual(status, 201, saved)
        self.assertEqual(saved["scan"]["schedule"], slots)
        key = saved["id"]
        route = resource + "/" + key
        self.assertEqual(self.send("GET", route)[1]["scan"]["schedule"], slots)
        self.assertEqual(next(row for row in self.send("GET", resource)[1] if row["id"] == key)["scan"]["schedule"], slots)

        status, changed = self.send("PUT", route, {"description": "Renamed description"})
        self.assertEqual((status, changed["scan"]["schedule"], changed["scan"]["interval"]), (200, slots, 10800))
        for value in (None, "", "0" * 672, None):
            status, changed = self.send("PUT", route, {"scan": {"schedule": value}})
            self.assertEqual((status, changed["scan"]["schedule"]), (200, value or always))
        self.assertEqual(self.send("PUT", route, {"scan": {"schedule": "111"}})[0], 400)
        self.assertEqual(self.send("GET",route)[1]["scan"]["schedule"],always)

        precise = [[[545, 565]]] + [[] for _ in range(6)]
        with self.con:
            self.con.execute("UPDATE libraries SET options=json_set(options,'$.schedule',json(?))",
                             (json.dumps(precise),))
        projected = self.send("GET",route)[1]["scan"]["schedule"]
        self.assertEqual((len(projected), projected.count("1"), projected[96 + 37]), (672, 1, "1"))
        self.assertEqual(self.send("PUT",route,{"scan":{"schedule":projected}})[0],200)
        options, = self.con.execute("SELECT options FROM libraries").fetchone()
        self.assertEqual(json.loads(options)["schedule"], precise)

        closed = "0" * 672
        self.assertEqual(self.send("PUT",route,{"enabled":True,"scan":{"schedule":closed}})[0],200)
        source = folder / "awaiting-window.txt"
        source.write_bytes(b"wait for schedule")
        self.assertEqual(self.send("POST",resource+"/rescan"),(204,b""))
        row, = self.files("?status=out_of_schedule")
        self.assertEqual(row["name"], source.name)
        self.assertEqual(self.send("GET","/api/files/"+row["id"])[1]["status"], "out_of_schedule")
        self.assertEqual(self.send("GET",route)[1]["scan"]["schedule"],closed)

    def test_signed_custom_extensions_preserve_order_and_admit_literal_suffixes(self):
        from libraries import create, snapshot

        flow = self.create_flow()
        resource = "/api/libraries"
        inputs = ("plain.txt", "two..TXT", "other.bin")
        variants = (
            ("blank", [" ", ""], ["", ""], []),
            ("literal", [" ..TXT "], ["..TXT"], ["two..TXT"]),
            ("ordered", ["txt", None], ["txt", None], ["plain.txt", "two..TXT"]),
            ("interrupted", [None, "txt"], [None, "txt"], []),
        )
        for name, requested, expected, admitted in variants:
            with self.subTest(name=name):
                folder = self.folder.resolve() / name
                folder.mkdir()
                for filename in inputs:
                    (folder / filename).write_bytes(b"fixture")
                status, saved = self.send("POST", resource, {"name": name, "path": str(folder), "file_types": "custom", "blueprint": flow["uid"], "extensions": requested, "detection": {"skip_access_tests": True}})
                self.assertEqual((status, saved["extensions"]), (201, expected))
                route = resource + "/" + saved["id"]
                self.assertEqual(self.send("GET", route)[1]["extensions"], expected)
                self.assertEqual(self.send("POST", resource + "/rescan")[0], 204)
                self.assertEqual(sorted(row["name"] for row in self.files()
                                        if row["library"]["id"] == saved["id"]), admitted)

                stored = next(item for item in snapshot(self.con) if item["library_uid"] == saved["id"])
                edited = {"id": stored["id"], "name": name + " edited", "path": str(folder), "flow": stored["flow"],
                          "filter_syntax": {"include": "simple", "exclude": "simple"}}
                with self.con:
                    create(self.con, edited)
                self.assertEqual(self.send("GET", route)[1]["extensions"], expected)
                with self.con:
                    create(self.con, {**edited, "extensions": [" .BIN "]})
                self.assertEqual(self.send("GET", route)[1]["extensions"], ["bin"])

    def test_signed_library_wait_time_roundtrips_without_delaying_scan(self):
        flow = self.create_flow()
        folder = self.folder.resolve() / "wait-library"
        folder.mkdir()
        resource = "/api/libraries"
        settings = {"name": "Wait library", "path": str(folder), "enabled": True, "blueprint": flow["uid"], "scan": {"watch": False}, "detection": {"skip_access_tests": True}}
        status, saved = self.send("POST", resource, settings)
        self.assertEqual((status, saved["detection"]["wait_seconds"]), (201, 0))
        route = resource + "/" + saved["id"]
        for value in (-(2**31), 2**31 - 1, 900):
            status, saved = self.send("PUT", route, {"detection": {"wait_seconds": value}})
            self.assertEqual((status, saved["detection"]["wait_seconds"]), (200, value))
            self.assertEqual(self.send("GET", route)[1]["detection"]["wait_seconds"], value)

        for value in (None, True, 900.0, 2**31, -(2**31) - 1, "900"):
            with self.subTest(value=value):
                self.assertEqual(self.send("PUT", route, {"detection": {"wait_seconds": value}})[0], 400)
                self.assertEqual(self.send("GET", route)[1]["detection"]["wait_seconds"], 900)
        status, saved = self.send("PUT", route, {"description": "Partial update"})
        self.assertEqual((status, saved["detection"]["wait_seconds"]), (200, 900))
        self.assertEqual(next(row for row in self.send("GET", resource)[1]
                              if row["id"] == saved["id"])["detection"]["wait_seconds"], 900)

        (folder / "fresh.txt").write_bytes(b"recently written")
        self.assertEqual(self.send("POST", resource + "/rescan")[0], 204)
        self.assertEqual([row["path"] for row in self.files()], [str(folder / "fresh.txt")])

    def test_signed_library_filter_arrays_distinguish_omitted_empty_and_null(self):
        flow = self.create_flow()
        resource = "/api/libraries"
        folder = self.folder.resolve() / "filter-arrays"
        folder.mkdir()
        model = {"name": "Filter arrays", "path": str(folder), "blueprint": flow["uid"], "enabled": False}
        status, saved = self.send("POST", resource, model)
        self.assertEqual(status, 201)
        keys = ("include", "exclude")

        def verify(request, expected):
            status, reply = self.send("PUT", resource + "/" + saved["id"], request)
            self.assertEqual(status, 200, reply)
            status, stored = self.send("GET", resource + "/" + saved["id"])
            self.assertEqual(status, 200)
            for row in (reply, stored):
                self.assertEqual({key: row[key] for key in keys}, expected)

        self.assertEqual({key: saved[key] for key in keys}, dict.fromkeys(keys))
        populated = {"include": ["/include/"], "exclude": ["/exclude/"]}
        verify(populated, populated)
        verify({"description": "Partial edit"}, populated)
        verify({"include": [], "exclude": []}, dict.fromkeys(keys, []))
        verify({"include": None, "exclude": None}, dict.fromkeys(keys))
        verify({"include": [], "exclude": None}, {"include": [], "exclude": None})

    def test_signed_enable_keeps_the_completion_clock_and_periodic_deadline(self):
        import libraries

        flow = self.create_flow()
        root = "/api/libraries"
        now = time.time() + 5
        interval = 24

        def save(name, enabled):
            folder = self.folder / name
            folder.mkdir()
            status, item = self.send("POST", root, {"name": name, "path": str(folder), "blueprint": flow["uid"], "enabled": enabled, "file_types": "custom", "extensions": ["txt"], "scan": {"interval": interval, "watch": False}, "detection": {"skip_access_tests": True}})
            self.assertEqual(status, 201, item)
            return folder, item["id"]

        def state(identifier, enabled):
            status, result = self.send("POST", f"{root}/{identifier}/{'enable' if enabled else 'disable'}")
            self.assertEqual(status, 200, result)
            self.assertIs(result["enabled"], enabled)
            return result["scan"]["last"]

        def scan(stamp):
            with patch.object(libraries.time, "time", return_value=stamp):
                libraries.scan_pending(self.con, self.data, Event())

        def records():
            return {file["name"]: file["id"] for file in self.files()}

        with patch.object(libraries.time, "time", return_value=now):
            active, active_id = save("Previously enabled", True)
            fresh, fresh_id = save("First enable", False)
            (active / "initial.txt").write_text("first")
            scan(now)
            retained = records()
            self.assertEqual(set(retained), {"initial.txt"})
            clock = self.send("GET", f"{root}/{active_id}")[1]["scan"]["last"]
            self.assertEqual(state(active_id, True), clock)
            self.assertEqual(state(active_id, False), clock)
            (active / "elapsed.txt").write_text("elapsed interval")
            (fresh / "fresh.txt").write_text("first enable")

        with patch.object(libraries.time, "time", return_value=now + 6):
            state(fresh_id, True)
        scan(now + interval - 1)
        self.assertEqual(records(), retained)
        scan(now + interval + 1)
        self.assertEqual(set(records()), {"initial.txt", "fresh.txt"})

        with patch.object(libraries.time, "time", return_value=now + interval + 4):
            self.assertEqual(state(active_id, True), clock)
        scan(now + interval + 5)
        self.assertEqual(set(records()), {"initial.txt", "fresh.txt"})
        scan(now + interval * 2 + 1)
        completed = records()
        self.assertEqual(set(completed), {"initial.txt", "fresh.txt", "elapsed.txt"})
        self.assertEqual(completed["initial.txt"], retained["initial.txt"])

    def test_disabling_a_watched_library_preserves_its_current_scan_and_clock(self):
        self.exercise_disable_during_scan(full_save=False)

    def test_disabling_with_a_full_library_save_preserves_the_active_scan(self):
        self.exercise_disable_during_scan(full_save=True)

    def exercise_disable_during_scan(self, *, full_save):
        import libraries

        watched = self.folder / "watched"
        nested = watched / "nested"
        nested.mkdir(parents=True)
        (watched / "first.txt").write_text("first")
        (nested / "second.txt").write_text("second")
        flow = self.create_flow()
        route = "/api/libraries"
        model = {
            "name": "Watched", "path": str(watched), "blueprint": flow["uid"],
            "enabled": True, "file_types": "custom", "extensions": ["txt"],
            "scan": {"watch": False}, "detection": {"skip_access_tests": True},
        }
        status, saved = self.send("POST", route, model)
        self.assertEqual(status, 201, saved)
        identifier = saved["id"]
        candidate_stat = libraries.candidate_stat

        def disable():
            if full_save:
                return self.send("PUT", f"{route}/{identifier}", {**model, "enabled": False})
            return self.send("POST", f"{route}/{identifier}/disable")

        def disable_during_scan(parent, filename, options):
            if filename == "first.txt":
                status, state = disable()
                self.assertEqual(status, 200, state)
                self.assertFalse(state["enabled"])
                self.assertEqual(state["scan"]["last"], saved["scan"]["last"])
                (watched / "late.txt").write_text("added after discovery started")
            return candidate_stat(parent, filename, options)

        selection = {"ids": [identifier]}
        with patch.object(libraries, "candidate_stat", side_effect=disable_during_scan):
            self.assertEqual(self.send("POST", f"{route}/rescan", selection), (204, b""))
        status, completed = self.send("GET", f"{route}/{identifier}")
        self.assertEqual(status, 200, completed)
        self.assertFalse(completed["enabled"])
        self.assertNotEqual(completed["scan"]["last"], saved["scan"]["last"])
        queue = self.files()
        self.assertEqual({Path(row["path"]).relative_to(watched).as_posix() for row in queue},
                         {"first.txt", "nested/second.txt"})

        self.assertEqual(self.send("POST", f"{route}/rescan", selection), (204, b""))
        status, repeated = disable()
        self.assertEqual(status, 200, repeated)
        clock = saved["scan"]["last"] if full_save else completed["scan"]["last"]
        self.assertEqual(repeated["scan"]["last"], clock)
        self.assertEqual(self.send("GET", f"{route}/{identifier}")[1]["scan"]["last"], clock)
        self.assertEqual(self.files(), queue)

    def test_signed_library_lifecycle_preserves_files_and_rejects_an_active_job(self):
        flow = self.create_flow()
        fixture = self.folder.resolve()
        old = fixture / "old"
        old.mkdir()
        source = old / "episode.txt"
        source.write_bytes(b"library fixture")
        os.utime(source, (time.time()-60,time.time()-60))
        empty = fixture / "copy"
        empty.mkdir()
        root = "/api/libraries"
        status, library = self.send("POST", root, {"name": "Source", "path": str(old), "blueprint": flow["uid"], "include": ["*.txt"], "priority": 12, "enabled": True})
        self.assertEqual(status, 201, library)
        identifier = library["id"]
        status, duplicate = self.send("POST", f"{root}/{identifier}/copy", {"name":"Copy", "path":str(empty)})
        self.assertEqual(status, 201, duplicate)
        self.assertNotEqual(duplicate["id"], identifier)
        self.assertEqual((duplicate["include"],duplicate["priority"]), (["*.txt"],12))
        self.assertEqual(self.send("POST",f"{root}/{identifier}/copy",{"name":"copy","path":str(old)})[0],400)

        self.assertEqual(self.send("POST",root+"/rescan"),(204,b""))
        key, = self.con.execute("SELECT id FROM jobs").fetchone()
        self.assertTrue((self.data/key/"input").is_file())
        with self.con:
            self.con.execute("UPDATE jobs SET status='Running' WHERE id=?",(key,))
        both = {"ids":[identifier,duplicate["id"]]}
        self.assertEqual(self.send("POST",root+"/reset",both)[0],409)
        self.assertEqual(self.send("POST",root+"/delete",both)[0],409)
        self.assertEqual(self.send("DELETE",root+"/"+identifier)[0],409)
        self.assertEqual(self.send("GET",root+"/"+duplicate["id"])[0],200)

        with self.con:
            self.con.execute("UPDATE jobs SET status='Complete',result='out.txt' WHERE id=?",(key,))
            exact = old/"out.txt"
            exact.write_bytes(b"fixture output")
            self.con.execute("INSERT INTO library_delivery(job_id,destination,subfolder,collision) VALUES(?,?,'.','skip')",
                             (key,str(old)))
            receipt = self.data/key/".delivery-0.json"
            receipt.write_text(json.dumps({"message":"Saved output to "+str(exact)}))
        file_route = "/api/files/"+str(uuid.UUID(key))
        self.assertEqual(self.send("GET",file_route)[1]["output_path"], str(exact))
        new = fixture/"new"
        old.rename(new)
        code, moved = self.send("POST",f"{root}/{identifier}/move",{"path":str(new),"update_output":True})
        self.assertEqual((code, moved["path"]),(200,str(new)))
        doc = self.send("GET",file_route)[1]
        self.assertEqual((doc["path"],doc["output_path"]),(str(new/source.name),str(new/exact.name)))
        self.assertEqual(self.send("GET",root+"/"+identifier)[1]["path"],str(new))
        self.assertEqual(self.send("POST",root+"/rescan"),(204,b""))
        self.assertIsNotNone(self.con.execute("SELECT 1 FROM jobs WHERE id=?",(key,)).fetchone())

        self.assertEqual(self.send("POST",root+"/reset",{"ids":[identifier]}),(204,b""))
        self.assertEqual(self.send("GET",file_route)[0],404)
        self.assertFalse((self.data/key).exists())
        self.assertTrue((new/source.name).is_file())
        queued = self.con.execute("SELECT id FROM jobs").fetchall()
        self.assertTrue(queued)
        self.assertEqual(self.send("POST",root+"/delete",both),(204,b""))
        self.assertEqual(self.send("DELETE",root+"/"+identifier)[0],404)
        from libraries import MANUAL_LIBRARY_UID
        code, catalog = self.send("GET", root)
        self.assertEqual((code, [item["id"] for item in catalog]), (200, [MANUAL_LIBRARY_UID]))
        self.assertIsNone(self.con.execute("SELECT id FROM jobs").fetchone())
        self.assertTrue((new/source.name).is_file())
        self.assertTrue((new/exact.name).is_file())

    def test_signed_portable_flows_roundtrip_dependencies_and_filedrop_publication(self):
        import graph
        import interchange as ff
        from zipfile import ZipFile

        def node(kind, inputs, outputs, node_type, target=None):
            return dict(Uid=str(uuid.uuid4()), element=kind, Inputs=inputs, Outputs=outputs,
                        Type=node_type, settings={}, links=[
                            dict(Input=1, Output=1, target=target)] if target else [])

        child_id = str(uuid.uuid4())
        ending = node(ff.SUBFLOW_OUTPUT,1,0,1)
        ending["Name"] = "Output 1"
        child = dict(Uid=child_id, Name="Part", Type=2,
                     steps=[node(ff.SUBFLOW_INPUT,0,1,0,ending["Uid"]),ending])
        complete = node(ff.COMPLETE,1,0,3)
        complete.update(settings=None,links=None)
        call = node("SubFlow:"+child_id,1,1,10,complete["Uid"])
        parent = dict(Name="Package", Type=0, steps=[node(ff.INPUT,0,1,0,call["Uid"]),call,complete])
        root = "/api/flow"
        endpoint = root+"/import"
        status, first = self.send("POST",endpoint,json.dumps({**parent,"SubFlows":[child_id]}))
        self.assertEqual(status,200,first)
        key = self.con.execute("SELECT id FROM flows WHERE name='Package'").fetchone()[0]
        missing = json.loads(graph.snapshot(self.con,key)[1])
        with self.assertRaisesRegex(graph.ExplicitFlowFailure, f"Failed to locate sub flow '{child_id}'"):
            list(graph.iterate(missing, lambda: "fixture.mkv", lambda: None))
        status, dep = self.send("POST",endpoint,json.dumps(child))
        self.assertEqual((status,dep["uid"]),(200,child_id))
        self.assertNotEqual(first["steps"][1]["uid"],call["Uid"])
        self.assertEqual(first["steps"][0]["links"][0]["target"],first["steps"][1]["uid"])
        self.assertEqual(len(json.loads(graph.snapshot(self.con,key)[1])["definitions"]),2)
        status, raw = self.send("GET",root+"/export?uids="+first["uid"])
        self.assertEqual(status,200)
        portable = json.loads(raw)
        self.assertEqual((portable["format"], portable["requires"]), ("noctiflux.blueprint", [child_id]))
        self.assertNotIn("id",portable)
        status, raw = self.send("GET",root+"/export?uids="+first["uid"]+"&uids="+child_id)
        self.assertEqual(status,200)
        with ZipFile(BytesIO(raw)) as archive:
            self.assertEqual(set(archive.namelist()),{"Package.json","Part.json"})
            self.assertEqual(json.loads(archive.read("Part.json"))["id"],child_id)
        status, drop_flow = self.send("POST",endpoint+"?asFileDropFlow=true",json.dumps({
            **parent,"FileDropOptions":{"Tokens":4,"Extensions":[".TXT"],"MaxFileSize":256,"PreviewMode":2}}))
        self.assertEqual((status,drop_flow["name"],drop_flow["type"]),(200,"Package (2)",3))
        self.assertEqual(self.con.execute("""SELECT p.uid,p.extensions,p.max_bytes,p.preview_mode,q.cost
            FROM drop_flows p JOIN drop_prices q ON q.flow=p.flow""").fetchone(),
            (drop_flow["uid"],'[".txt"]',256,2,4))

    def test_signed_default_failure_executes_when_marked_and_lookup_requires_enabled(self):
        import interchange
        entry, log = str(uuid.uuid4()), str(uuid.uuid4())
        doc = dict(Uid=str(uuid.uuid4()),Name="Signed failure",Type=1, Default=True, steps=[
            dict(Uid=entry,element="flow.failure_input",
                 links=[dict(Input=1,Output=1,target=log)]),
            dict(Uid=log,element=interchange.LOG,settings={"log_type":2,"message":"Fixture failure"})])
        status, imported = self.send("POST","/api/flow/import",json.dumps(doc))
        self.assertEqual(status,200,imported)
        self.assertFalse(imported["default"])
        uid = imported["uid"]
        root = "/api/flow"
        default = root+"/failure-flow/by-library/"+str(uuid.uuid4())
        self.assertEqual(self.send("GET",default),(204,b""))
        self.assertEqual(self.send("PUT",root+"/set-default/"+uid+"?isDefault=true"),(200,b""))
        self.assertEqual(self.send("GET",default)[1]["uid"],uid)
        self.send("PUT",root+"/state/"+uid+"?enable=false")
        self.assertEqual(self.send("GET",default),(204,b""))
        with self.con:
            self.con.execute("INSERT INTO jobs VALUES('one','one','','[]','Queued','','')")
            self.con.execute("UPDATE jobs SET status='Failed' WHERE id='one'")
        self.assertEqual(self.con.execute("SELECT handler FROM failure_runs WHERE job='one'").fetchone(),
                         ("Signed failure",))
        self.send("PUT",root+"/state/"+uid+"?enable=true")
        with self.con:
            self.con.execute("INSERT INTO jobs VALUES('two','two','','[]','Queued','','')")
            self.con.execute("UPDATE jobs SET status='Failed' WHERE id='two'")
        self.assertEqual(self.con.execute("SELECT handler FROM failure_runs WHERE job='two'").fetchone(),
                         ("Signed failure",))
        self.assertEqual(self.send("PUT",root+"/set-default/"+uid+"?isDefault=false"),(200,b""))
        self.assertEqual(self.send("GET",default),(204,b""))
        with self.con:
            self.con.execute("INSERT INTO jobs VALUES('three','three','','[]','Queued','','')")
            self.con.execute("UPDATE jobs SET status='Failed' WHERE id='three'")
        self.assertIsNone(self.con.execute("SELECT handler FROM failure_runs WHERE job='three'").fetchone())

    def test_signed_save_keeps_default_flags_and_dispatches_one_handler_in_creation_order(self):
        import interchange
        import native_notifications

        path = "/api/flow"
        earlier = interchange.to_native("Earlier processing", ["Copy file"])
        earlier["Enabled"] = True
        status, saved = self.send("PUT", path, earlier)
        self.assertEqual(status,200,saved)
        earliest_uid = saved["uid"]
        earlier["Uid"] = earliest_uid
        later_uid = "ffff0000-0000-0000-0000-000000000000"
        last_uid = "00010000-0000-0000-0000-000000000000"
        later = native_notifications.empty_document(later_uid,"Zulu failure")
        last = native_notifications.empty_document(last_uid,"Alpha failure")
        for doc in (later,last):
            status, marked = self.send("PUT", path, {**doc,"Default":True,"Enabled":True})
            self.assertEqual(status,200,marked)
            self.assertTrue(marked["default"])
        default = path+"/failure-flow/by-library/"+str(uuid.uuid4())

        def dispatch(index, lookup, name):
            status, chosen = self.send("GET", default)
            if lookup is None:
                self.assertEqual((status, chosen), (204, b""))
            else:
                self.assertEqual((status, chosen["uid"]), (200, lookup))
            key = f"default-fixture-{index}"
            with self.con:
                self.con.execute("INSERT INTO jobs VALUES(?,?,?,'[]','Queued','','')",(key,key,"Fixture"))
                self.con.execute("UPDATE jobs SET status='Failed' WHERE id=?", (key,))
                self.con.execute("UPDATE jobs SET status='Failed' WHERE id=?", (key,))
            self.assertEqual(self.con.execute("SELECT handler FROM failure_runs WHERE job=?", (key,)).fetchall(),
                             [(name,)])

        dispatch(1,later_uid,"Zulu failure")
        self.assertTrue(self.send("GET", path+"/"+last_uid)[1]["default"])
        self.assertEqual(self.send("PUT",path+"/"+later_uid+"/rename?name=ZZZZ")[0],200)
        dispatch(2,later_uid,"ZZZZ")
        self.send("PUT",path+"/state/"+later_uid+"?enable=false")
        dispatch(3,last_uid,"ZZZZ")
        self.assertTrue(self.send("GET",path+"/"+later_uid)[1]["default"])
        self.send("PUT",path+"/state/"+last_uid+"?enable=false")
        dispatch("both-disabled",None,"ZZZZ")
        self.send("PUT",path+"/state/"+last_uid+"?enable=true")
        self.send("PUT",path+"/state/"+later_uid+"?enable=true")

        earliest = {**native_notifications.empty_document(earliest_uid,saved["name"]), "Enabled": True}
        for index in (4,5):
            status, switched = self.send("PUT",path,{**earliest,"Default":True})
            self.assertEqual(status,200,switched)
            dispatch(index,earliest_uid,saved["name"])
            self.assertEqual(self.send("PUT",path,earlier)[0],200)
        dispatch(6,later_uid,"ZZZZ")

        self.assertEqual(self.send("PUT",path+"/set-default/"+last_uid+"?isDefault=true"),(200,b""))
        dispatch(7,last_uid,"Alpha failure")
        self.assertFalse(self.send("GET",path+"/"+later_uid)[1]["default"])
        self.assertEqual(self.send("PUT",path+"/set-default/"+last_uid+"?isDefault=false"),(200,b""))
        status, extra = self.send("PUT",path, {**last,"Name":"New implicit failure","Uid":str(uuid.UUID(int=0))})
        self.assertEqual(status,200,extra)
        self.assertFalse(extra["default"])
        self.assertEqual(self.send("GET",default),(204,b""))

    def test_signed_subflow_select_options_keep_portable_labels_and_values(self):
        from flow_editor_catalog import subflow_element

        doc = {"Uid": str(uuid.uuid4()), "Name": "Subflow option fixture", "Properties": {"Fields": [
            {"Name": "Mode", "Type": 4, "Options": ["Normal|one", "|literal", "Empty|", "Label|a|b", "Plain"]}
        ]}}
        field, = subflow_element(doc)["fields"]
        self.assertEqual(field["inputType"], 3)
        self.assertEqual(field["parameters"]["Options"], [
            {"Label": "Normal", "Value": "one"},
            {"Label": "|literal", "Value": "|literal"},
            {"Label": "Empty", "Value": ""},
            {"Label": "Label", "Value": "a|b"},
            {"Label": "Plain", "Value": "Plain"},
        ])

    def test_signed_failure_dispatch_uses_settled_status(self):
        import failure_flows
        import interchange

        identity, entry, delay, missing, terminal = [str(uuid.uuid4()) for _ in range(5)]
        with self.con:
            for trigger in ("File processed", "File process success", "File process failure"):
                self.con.execute("""INSERT INTO system_tasks(name,enabled,trigger,action,schedule)
                    VALUES(?,1,?,'Pause queue','[]')""", (trigger, trigger))

        def configure(recover, label=None, entry_name=None):
            document = {
                "Uid": identity, "Name": "Deferred failure completion", "Type": 1, "Enabled": True, "Default": True,
                "steps": [
                    {"Uid": entry, "Type": 7, "element": interchange.FAILURE_INPUT,
                     "links": [{"Input": 1, "Output": 1, "target": delay}]},
                    {"Uid": delay, "Type": 3, "element": interchange.SLEEP, "settings": {"milliseconds": 60000},
                     "links": [{"Input": 1, "Output": 1, "target": missing if recover else terminal}]},
                    {"Uid": terminal, "Type": 3, "element": interchange.COMPLETE},
                ],
            }
            if label:
                document["steps"][1]["Name"] = label
            if entry_name:
                document["steps"][0]["Name"] = entry_name
            self.store(document)

        def submit():
            job = uuid.uuid4()
            with self.con:
                self.con.execute("INSERT INTO jobs(id,name,status,stage) VALUES(?,'input.txt','Running',?)",
                                 (job.hex, interchange.INPUT))
            code, overview = self.send("GET", "/api/status")
            self.assertEqual(code, 200, overview)
            self.assertIn("File Source", [row["step"] for row in overview["files"]])
            with self.con:
                self.con.execute("UPDATE jobs SET status='Failed',stage='Initial failure' WHERE id=?", (job.hex,))
            return job

        def signed_file(job):
            code, body = self.send("GET", f"/api/files/{job}")
            self.assertEqual(code, 200, body)
            if body["status"] == "processing":
                self.assertEqual((body["final_bytes"], body["finished"], body["output_path"]), (0, None, None))
            return body["status"], body["failure"]

        def receipts(job):
            return [tuple(row) for row in self.con.execute(
                "SELECT cause,job_status FROM task_runs WHERE job=? ORDER BY id", (job.hex,))]

        def resume():
            with self.con:
                self.con.execute("UPDATE failure_sleeps SET wake=0")
            return failure_flows.tick(self.con)

        for recover in (False, True):
            with self.subTest(recover=recover):
                configure(recover, "Hold  for review" if recover else None, "Failure intake" if recover else None)
                job = submit()
                if recover:
                    configure(recover, "Changed while pending", "Changed intake")
                pending, = self.send("GET", "/api/status")[1]["files"]
                self.assertEqual(pending["step"], "Failure intake" if recover else "Flow Failure")
                self.assertEqual(failure_flows.tick(self.con), 1)
                with self.con:
                    self.con.execute("UPDATE failure_runs SET active_step=NULL WHERE job=?", (job.hex,))
                    failure_flows.restore_suspended_runner_steps(self.con)
                self.assertEqual(signed_file(job), ("processing", None))
                self.assertEqual(receipts(job), [])
                code, overview = self.send("GET", "/api/status")
                self.assertEqual(code, 200, overview)
                self.assertEqual(overview["processing"], 1)
                active, = overview["files"]
                self.assertEqual((active["name"], active["step"]),
                                 ("input.txt", "Hold for review" if recover else "Pause"))
                with self.con:
                    self.con.execute("UPDATE report_jobs SET finished='2001-01-01 00:00:00' WHERE job=?", (job.hex,))
                self.assertEqual(resume(), 1)
                self.assertEqual(resume(), 0)
                state = "Complete" if recover else "Failed"
                cause = "File process success" if recover else "File process failure"
                self.assertEqual(receipts(job), [("File processed", state), (cause, state)])
                self.assertEqual(signed_file(job), ("done", None) if recover else ("failed", "Initial failure"))
                self.assertEqual(self.send("GET", "/api/status")[1]["processing"], 0)
                finished, = self.con.execute("SELECT finished FROM report_jobs WHERE job=?", (job.hex,)).fetchone()
                self.assertGreater(finished, "2001-01-01 00:00:00")

        configure(True)
        stale = submit()
        self.assertEqual(failure_flows.tick(self.con), 1)
        with self.con:
            self.con.execute("UPDATE jobs SET status='Queued' WHERE id=?", (stale.hex,))
            failure_flows.fail_without_dispatch(self.con, stale.hex, "New failure")
        self.assertEqual(resume(), 1)
        self.assertEqual(signed_file(stale), ("failed", "New failure"))
        self.assertEqual(receipts(stale), [("File processed", "Failed"), ("File process failure", "Failed")])

    def test_restore_defaults_is_idempotent_and_preserves_assigned_identity(self):
        import flow_defaults
        root = "/api/flow"
        endpoint = root+"/restore-defaults"
        self.assertEqual(self.send("POST",endpoint),(200,b""))
        defaults = flow_defaults.definitions()
        self.assertEqual(len(defaults),12)
        self.assertEqual(len(self.send("GET",root)[1]),12)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM failure_flows").fetchone()[0],3)
        chosen = next(d for d in defaults if d["Name"]=="Picture to WebP")
        route = root+"/"+chosen["Uid"]
        status, original = self.send("GET",route)
        self.assertEqual(status,200)
        key, = self.con.execute("SELECT id FROM flows WHERE name=?",(chosen["Name"],)).fetchone()
        self.assertEqual(self.send("PUT",root+"/state/"+chosen["Uid"]+"?enable=true")[0],200)
        watch = self.folder/"source"
        watch.mkdir()
        status, saved = self.send("POST","/api/libraries",{"name": "Assigned", "path": str(watch), "blueprint": chosen["Uid"], "enabled": True})
        self.assertEqual(status,201,saved)
        status, edited = self.send("PUT",root,{**original,"description":"Local edits","enabled":True})
        self.assertEqual(status,200,edited)
        self.assertEqual(self.send("POST",endpoint),(200,b""))
        self.assertEqual(self.send("GET",route)[1]["description"],"Local edits")
        self.assertEqual(self.send("POST",endpoint+"?replaceExisting=true"),(200,b""))
        restored = self.send("GET",route)[1]
        self.assertEqual(restored["description"],original["description"])
        self.assertEqual(self.con.execute("SELECT flow_id FROM libraries").fetchone(),(key,))
        self.assertEqual(self.send("GET","/api/libraries/"+saved["id"])[1]["blueprint"],chosen["Uid"])
        changes, = self.con.execute("SELECT COUNT(*) FROM revisions").fetchone()
        self.send("POST",endpoint+"?replaceExisting=true")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM revisions").fetchone(),(changes,))
        for seed in (d for d in defaults if d["Type"]==3):
            self.assertFalse(self.send("GET",root+"/"+seed["Uid"])[1]["enabled"])
        self.assertFalse(self.con.execute("SELECT 1 FROM drop_flows").fetchone())

    def test_flow_roundtrip_keeps_connection_identity_and_history(self):
        flow = self.create_flow()
        identifier = flow["uid"]
        created = flow["dateCreated"]
        flow["name"] = "Signed renamed workflow"
        status, updated = self.send("PUT", "/api/flow", flow)
        self.assertEqual(status, 200, updated)
        self.assertEqual(updated["uid"], identifier)
        self.assertEqual(updated["revision"], flow["revision"] + 1)
        self.assertEqual(updated["dateCreated"], created)
        self.assertEqual(updated["steps"], flow["steps"])
        status, copy = self.send("GET", "/api/flow/duplicate/" + identifier)
        self.assertEqual(status, 200, copy)
        self.assertNotEqual(copy["uid"], identifier)
        self.assertNotEqual(copy["steps"][1]["uid"], flow["steps"][1]["uid"])
        self.assertEqual(copy["steps"][0]["links"][0]["target"], copy["steps"][1]["uid"])
        revisions = self.con.execute("SELECT name FROM revisions").fetchall()
        self.assertIn(("Signed workflow",), revisions)

    def test_signed_duplicate_resets_read_only_and_default_but_keeps_disabled_state(self):
        import interchange

        root = "/api/flow"
        definition = interchange.to_native("System workflow", ["Copy file"])
        definition.update(ReadOnly=True, Default=True, Enabled=False)
        status, original = self.send("PUT", root, definition)
        self.assertEqual(status, 200, original)
        status, duplicate = self.send("GET", root+"/duplicate/"+original["uid"])
        self.assertEqual(status, 200, duplicate)
        self.assertEqual((duplicate["type"], duplicate["name"]), (0, "System workflow (2)"))
        self.assertFalse(duplicate["readOnly"])
        self.assertFalse(duplicate["default"])
        self.assertFalse(duplicate["enabled"])
        self.assertNotEqual(duplicate["uid"], original["uid"])
        self.assertEqual(self.send("GET", root+"/"+original["uid"]), (200,original))

    def test_signed_duplicate_keeps_a_failure_workflow_and_rebinds_its_parts(self):
        import interchange

        root = "/api/flow"
        entry, message = str(uuid.uuid4()), str(uuid.uuid4())
        flow = dict(Name="Report failure", Type=1, steps=[
            dict(Uid=entry, element="flow.failure_input",
                 links=[dict(Input=1, Output=1, target=message)]),
            dict(Uid=message, element=interchange.LOG,
                 settings={"log_type":2,"message":"Copied handler ran"}),
        ])
        status, source = self.send("POST", root+"/import", json.dumps(flow))
        self.assertEqual(status, 200, source)
        self.assertEqual(self.send("PUT", root+"/set-default/"+source["uid"]+"?isDefault=true"), (200,b""))
        source = self.send("GET", root+"/"+source["uid"])[1]

        status, copied = self.send("GET", root+"/duplicate/"+source["uid"]+"?asFileDropFlow=true")
        self.assertEqual(status, 200, copied)
        self.assertEqual((copied["type"], copied["name"]), (1, "Report failure (2)"))
        self.assertFalse(copied["default"])
        self.assertNotEqual(copied["uid"], source["uid"])
        initial, log = copied["steps"]
        self.assertNotEqual(initial["uid"], source["steps"][0]["uid"])
        self.assertNotEqual(log["uid"], source["steps"][1]["uid"])
        self.assertEqual(initial["links"][0]["target"], log["uid"])
        self.assertEqual(log["settings"], source["steps"][1]["settings"])
        self.assertEqual(self.send("GET", root+"/"+source["uid"]), (200,source))
        self.assertEqual(self.send("GET", root+"/duplicate/"+str(uuid.uuid4())), (204,b""))
        self.assertIsNone(self.con.execute("SELECT 1 FROM drop_flows").fetchone())
        self.assertEqual(self.send("PUT", root+"/set-default/"+copied["uid"]+"?isDefault=true"), (200,b""))
        with self.con:
            self.con.execute("INSERT INTO jobs VALUES('fixture','fixture','','[]','Queued','','')")
            self.con.execute("UPDATE jobs SET status='Failed' WHERE id='fixture'")
        self.assertEqual(self.con.execute("SELECT handler FROM failure_runs").fetchone(), (copied["name"],))

    def test_signed_failure_save_rename_delete_and_desk_recovery(self):
        from urllib.parse import quote
        import failure_flows
        import interchange
        import native_notifications

        root = "/api/flow"
        entry, record = str(uuid.uuid4()), str(uuid.uuid4())
        part = dict(Uid=entry, element="flow.failure_input",
                    Type=0, Inputs=0, Outputs=1, links=[])
        starter = dict(Name="Failures", Type=1, Enabled=True, steps=[part])
        status, initial = self.send("PUT", root, starter)
        self.assertEqual(status, 200, initial)
        self.assertEqual((initial["type"],initial["revision"],initial["default"]), (1,1,True))
        identifier = initial["uid"]
        key, steps = self.con.execute("SELECT id,steps FROM failure_flows WHERE name='Failures'").fetchone()
        self.assertEqual(json.loads(steps), [])

        self.assertEqual(self.send("PUT", root, starter)[0], 400)
        status, second = self.send("PUT", root+"?UniqueName=true", {**starter,"Enabled":False})
        self.assertEqual(status, 200, second)
        self.assertEqual((second["name"],second["default"],second["enabled"]), ("Failures (2)",False,False))

        _, saved = self.send("PUT", root, {**initial, "description":"A saved handler",
            "steps":[{**part,"links":[dict(Input=1,Output=1,target=record)]},
                     dict(Uid=record, element=interchange.LOG, Type=3,
                          settings={"log_type":2,"message":"Saved message"})]})
        self.assertEqual(saved["uid"], identifier)
        self.assertEqual(saved["revision"], 2)
        self.assertEqual(saved["dateCreated"], initial["dateCreated"])
        self.assertEqual(saved["steps"][1]["settings"]["message"], "Saved message")
        rename = root+"/"+identifier+"/rename?name="+quote("Failure report café")
        self.assertEqual(self.send("PUT", rename), (200,b""))
        self.assertEqual(self.send("PUT", rename), (200,b""))
        status, renamed = self.send("GET", root+"/"+identifier)
        self.assertEqual(status, 200)
        self.assertEqual((renamed["name"],renamed["revision"],renamed["dateCreated"]),
                         ("Failure report café",2,initial["dateCreated"]))
        self.assertEqual(renamed["steps"], saved["steps"])
        history = native_notifications.revision_catalog(self.con, key)[0]
        self.assertEqual([doc["Name"] for doc in history], ["Failures", "Failures"])
        lookup = root+"/failure-flow/by-library/"+str(uuid.uuid4())
        self.assertEqual(self.send("GET",lookup)[1]["uid"],identifier)

        ordinary = self.create_flow()
        linked = [ordinary["uid"],identifier,str(uuid.uuid4())]
        self.assertEqual(self.send("DELETE",root,{"Uids": [*linked, "not-a-uuid"]})[0],400)
        protected_definition = interchange.to_native("Protected workflow", ["Copy file"])
        protected_definition["ReadOnly"] = True
        status, protected = self.send("PUT", root, protected_definition)
        self.assertEqual(status,200,protected)
        self.assertEqual(self.send("DELETE",root,{"Uids": [*linked, protected["uid"]]})[0],400)
        self.assertEqual(self.send("GET",root+"/"+identifier),(200,renamed))
        self.assertEqual(self.send("GET",root+"/"+ordinary["uid"]),(200,ordinary))
        self.assertEqual(self.send("DELETE",root,{"Uids":linked}),(200,b""))
        self.assertEqual(self.send("DELETE",root,{"Uids":linked}),(200,b""))
        self.assertEqual(self.send("GET",root+"/"+identifier),(204,b""))
        self.assertEqual(self.send("GET",root+"/"+ordinary["uid"]),(204,b""))
        self.assertEqual(self.send("GET",lookup),(204,b""))
        deleted, = self.con.execute("SELECT id FROM deleted_failure_flows").fetchone()
        with self.con:
            failure_flows.configure(self.con,{"action":"recover","id":deleted})
        self.assertEqual(self.send("GET",root+"/"+identifier),(200,renamed))
        recovered, = self.con.execute("SELECT id FROM failure_flows WHERE name=?", (renamed["name"],)).fetchone()
        self.assertEqual(native_notifications.revision_catalog(self.con, recovered)[0],history)
        self.assertEqual(self.send("GET",lookup)[1]["uid"],identifier)

    def test_signed_folder_download_requires_a_regular_result(self):
        flow = self.create_flow()
        watch = self.folder.resolve() / "watch"
        album = watch / "Album"
        album.mkdir(parents=True)
        (album / "member.txt").write_bytes(b"folder member")
        os.utime(album, (time.time() - 60,) * 2)
        code, details = self.send("POST", "/api/libraries", {"name": "Folder downloads", "path": str(watch), "blueprint": flow["uid"], "enabled": True, "input": "folders", "detection": {"skip_access_tests": True}})
        self.assertEqual(code, 201, details)
        self.assertEqual(self.send("POST", "/api/libraries/rescan")[0], 204)
        job, = self.con.execute("SELECT id FROM jobs").fetchone()
        route = "/api/files/" + str(uuid.UUID(job)) + "/download"
        workspace = self.data / job
        snapshot = (workspace / "input").read_bytes()
        self.assertEqual(self.send("GET", route)[0], 404)
        self.assertEqual(self.send("GET", route + "?test=true")[0], 404)

        with self.con:
            self.con.execute("UPDATE jobs SET status='Complete',result='Album' WHERE id=?", (job,))
        staged = workspace / "output"
        staged.write_bytes(snapshot)
        self.assertEqual(self.send("GET", route)[0], 404)
        self.assertEqual(self.send("GET", route + "?test=true")[0], 404)
        staged.write_bytes(b"*"+snapshot[1:])
        self.assertEqual(self.send("GET", route + "?test=true"), (200, b""))
        staged.unlink()
        self.assertEqual(self.send("GET", route + "?test=true")[0], 404)

    def test_signed_filedrop_download_uses_the_owned_publication_during_retry(self):
        owner, job, stored = (uuid.uuid4() for _ in range(3))
        relative = f"file-drop-users/{owner}/unprocessed/{job}/{stored}.png"
        publish_name = f"{stored}.jpg"
        publication = self.data / "file-drop-users" / str(owner) / "processed" / str(job) / publish_name
        publication.parent.mkdir(parents=True)
        publication.write_bytes(b"published jpeg")
        workspace = self.data / job.hex
        workspace.mkdir()
        (workspace / "input").write_bytes(b"original png")
        (workspace / "output").write_bytes(b"staged copy")
        with self.con:
            self.con.execute("INSERT INTO jobs(id,name,status,result) VALUES(?,?,?,?)",
                             (job.hex, "Upload.png", "Complete", publish_name))
            self.con.execute("INSERT INTO drop_owners(job,user,cost) VALUES(?,?,0)", (job.hex, owner.hex))
            self.con.execute("INSERT INTO drop_submissions(job,digest,relative) VALUES(?,?,?)",
                             (job.hex, uuid.uuid4().hex, relative))
        route = f"/api/files/{job}/download"
        alternate = f"/api/files/{job}/download"
        header = f"attachment; filename={publish_name}; filename*=UTF-8''{publish_name}"
        expected = (200, b"published jpeg", header)

        def receive(handler, content, disposition, test):
            return 200, b"" if test else content.read(), disposition

        with patch("public_files.send_download", side_effect=receive):
            self.assertEqual(self.send("GET", route), expected)
            self.assertEqual(self.send("POST", "/api/files/reprocess", {"ids": [str(job)]}), (204, b""))
            code, queued = self.send("GET", f"/api/files/{job}")
            self.assertEqual((code, queued["status"], queued["failure"]), (200, "queued", None))
            self.assertEqual(self.send("GET", alternate), expected)
            self.assertEqual(self.send("GET", route + "?test=true"), (200, b"", header))
            for status in ("Running", "Failed"):
                with self.con:
                    self.con.execute("UPDATE jobs SET status=? WHERE id=?", (status, job.hex))
                self.assertEqual(self.send("GET", route), expected)
            self.assertEqual(self.send("GET", route, token="invalid")[0], 401)
            publication.unlink()
            publication.symlink_to(workspace / "output")
            self.assertEqual(self.send("GET", route)[:2], (200, b"original png"))
            import drop_retention

            with self.con:
                upload = drop_retention.OwnedUpload.create(self.data, job.hex, owner.hex, relative)
                drop_retention.retain_failed_source(self.con, upload)
            self.assertEqual(self.send("POST", "/api/files/reprocess", {"ids": [str(job)]}), (204, b""))
            code, queued = self.send("GET", f"/api/files/{job}")
            self.assertEqual((code, queued["status"], queued["failure"], queued["output_path"]),
                             (200, "queued", None, str(upload.path)))
            source_header = f"attachment; filename={stored}.png; filename*=UTF-8''{stored}.png"
            self.assertEqual(self.send("GET", route), (200, b"original png", source_header))
            unavailable = self.data / "agent-only.jpg"
            unavailable.write_bytes(b"Unrelated content")
            with self.con:
                self.con.execute("UPDATE jobs SET status='Failed' WHERE id=?", (job.hex,))
                drop_retention.retain_failed_reported_path(self.con, job.hex, str(unavailable))
            self.assertEqual(self.send("POST", "/api/files/reprocess", {"ids": [str(job)]}), (204, b""))
            code, queued = self.send("GET", f"/api/files/{job}")
            self.assertEqual((code, queued["status"], queued["failure"], queued["output_path"]),
                             (200, "queued", None, str(unavailable)))
            self.assertEqual(self.send("GET", route)[:2], (200, b"original png"))

    def test_signed_published_file_uses_verified_output_then_original(self):
        import libraries

        flow = self.create_flow()
        watch = self.folder.resolve() / "watch"
        watch.mkdir()
        original = watch / "original.txt"
        original.write_bytes(b"original content")
        os.utime(original, (time.time() - 60,) * 2)
        code, details = self.send("POST", "/api/libraries", {"name": "Published file download", "path": str(watch), "blueprint": flow["uid"], "enabled": True, "detection": {"skip_access_tests": True}})
        self.assertEqual(code, 201, details)
        self.assertEqual(self.send("POST", "/api/libraries/rescan")[0], 204)
        job, = self.con.execute("SELECT id FROM jobs").fetchone()
        staged = self.data / job / "output"
        staged.write_bytes(b"published content")
        allowed = self.folder.resolve() / "publication"
        allowed.mkdir()
        output = allowed / "result.txt"
        output.write_bytes(staged.read_bytes())
        unlisted = self.folder.resolve() / "unlisted.txt"
        unlisted.write_bytes(staged.read_bytes())
        route = "/api/files/" + str(uuid.UUID(job)) + "/download" + "?test=true"

        def saved_proof():
            row = self.con.execute("SELECT facts FROM library_live_outputs WHERE job=?", (job,)).fetchone()
            return json.loads(row[0]) if row else None

        with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(allowed): str(allowed)})):
            with self.con:
                self.con.execute("UPDATE jobs SET status='Complete',result='result.txt' WHERE id=?", (job,))
                libraries.report_published_output(self.con, job, str(unlisted), unlisted.name,
                                                  published_snapshot=staged)
            self.assertIsNone(saved_proof())

            with self.con:
                # A pre-upgrade completion has only its published filename.
                libraries.remember_output_path(self.con, job, str(output))
            self.assertIsNone(saved_proof())
            self.assertEqual(self.send("GET", route), (200, b""))
            self.assertEqual(saved_proof()["root"], str(allowed))

            with self.con:
                self.con.execute("UPDATE jobs SET status='Queued' WHERE id=?", (job,))
                self.assertIsNone(self.con.execute("SELECT path FROM library_output_paths WHERE job=?", (job,)).fetchone())
                self.assertIsNone(saved_proof())
                self.con.execute("UPDATE jobs SET status='Complete' WHERE id=?", (job,))
                (allowed / "season").mkdir()
                spelling = str(allowed) + "/season/../result.txt"
                libraries.report_published_output(self.con, job, str(output), output.name,
                                                  published_snapshot=staged, reported_path=spelling)
            self.assertEqual(saved_proof()["relative"], "result.txt")
            detail = "/api/files/" + str(uuid.UUID(job))
            self.assertEqual(self.send("GET", detail)[1]["output_path"], spelling if os.name != "nt" else str(output))
            stored_path, = self.con.execute("SELECT path FROM library_output_paths WHERE job=?", (job,)).fetchone()
            self.assertEqual(stored_path, str(output))
            self.assertEqual(self.send("GET", route), (200, b""))
            output.unlink()
            self.assertEqual(self.send("GET", route), (200, b""))
            original.unlink()
            self.assertEqual(self.send("GET", route), (404, {"error": "File not found."}))

            if os.name != "nt":
                output.symlink_to(unlisted)
                self.assertEqual(self.send("GET", route), (404, {"error": "File not found."}))
                output.unlink()
            output.write_bytes(b"updated output")
            self.assertEqual(self.send("GET", route), (200, b""))
            self.assertEqual(staged.read_bytes(), b"published content")

    @unittest.skipIf(os.name == "nt", "Requires a POSIX server mapped to a Windows worker")
    def test_signed_download_recovers_a_completed_or_renamed_mapped_script_selection(self):
        import file_properties
        import interchange
        import native_javascript
        import remote
        import reporting

        root = self.folder.resolve()
        definition = interchange.to_native("Mapped script output", ["Copy file"])
        definition["Enabled"] = True
        first, terminal = definition["steps"]
        script, pattern = (str(uuid.uuid4()) for _ in range(2))
        first["links"][0]["target"] = script
        definition["steps"][1:1] = [
            {"Uid": script, "element": native_javascript.INLINE, "Type": 2,
             "Inputs": 1, "Outputs": 1, "settings": {"code": "return 1;", "outputs": 1},
             "links": [dict(Input=1, Output=1, target=pattern)]},
            {"Uid": pattern, "element": interchange.PATTERN_REPLACE, "Type": 2,
             "Inputs": 1, "Outputs": 2, "settings": {"use_working_file_name": True,
                 "replacements": [{"Key": "selected", "Value": "renamed"}]},
             "links": [dict(Input=1, Output=1, target=terminal["Uid"])]},
        ]
        code, flow = self.send("PUT", "/api/flow", definition)
        self.assertEqual(code, 200, flow)

        cases = ((None, b"server selection"), (1, b"server renamed"), (2, b"queued original"))
        for rename_output, contents in cases:
            with self.subTest(rename_output=rename_output):
                folder = root / f"case-{rename_output}"
                folder.mkdir()
                original, selected, renamed = (folder / name for name in ("original.txt", "selected.txt", "renamed.txt"))
                original.write_bytes(b"queued original")
                selected.write_bytes(b"server selection")
                renamed.write_bytes(b"server renamed")
                code, result = self.send("POST", "/api/files",
                                         {"blueprint": flow["uid"], "paths": [str(original)]})
                self.assertEqual(code, 204, result)
                job, = self.con.execute("SELECT job FROM job_sources WHERE path=?", (str(original),)).fetchone()
                lease = uuid.uuid4().hex
                self.addCleanup(reporting.clear_step, job, lease)
                with self.con:
                    self.con.execute("UPDATE jobs SET status='Running' WHERE id=?", (job,))
                    self.con.execute("INSERT INTO leases VALUES(?,?,?,?)", (job, lease, time.time() + 60, "Fixture"))
                    settings = json.dumps({"windowsPathMappings": {str(folder): r"D:\Movies"}})
                    self.con.execute("INSERT INTO agent_lease_files VALUES(?,?)", (lease, settings))

                def report(action, payload=None, **headers):
                    request = Request()
                    request.path = "/node/" + action
                    request.command = "POST"
                    body = json.dumps(payload).encode() if payload is not None else b""
                    request.rfile = BytesIO(body)
                    request.headers = {"Content-Length": str(len(body)), "Authorization": "Bearer fixture-worker",
                                       "X-Lease": lease, **headers}
                    with patch.dict(os.environ, NOCTIFLUX_NODE_TOKEN="fixture-worker"):
                        return remote.handle(request, self.con, self.data, None)

                def visited(part, kind, output):
                    return report("execution", {"part": part, "uid": kind, "output": output, "depth": 0, "duration": 1})

                reporting.begin_step(job, lease, script, "Function", part_number=1)
                self.assertEqual(report("property", {"action": file_properties.MAPPED_SCRIPT_SELECTION,
                    "name": script, "visit": 1, "value": [str(selected), r"D:\Movies\selected.txt"]}), (200, True))
                self.assertEqual(visited(script, native_javascript.INLINE, 0 if rename_output is None else 1),
                                 (200, True))
                destination = selected
                if rename_output is not None:
                    reporting.begin_step(job, lease, pattern, "Pattern Replacer", part_number=2)
                    rename = {"action": file_properties.MAPPED_SCRIPT_RENAME, "name": pattern, "visit": 2,
                              "value": [str(renamed), r"D:\Movies\renamed.txt", str(selected)]}
                    self.assertEqual(report("property", {**rename, "visit": 1}), (200, False))
                    self.assertEqual(report("property", {**rename,
                        "value": [str(renamed), r"D:\Movies\renamed.txt", str(original)]}), (200, False))
                    self.assertEqual(report("property", rename), (200, True))
                    self.assertEqual(visited(pattern, interchange.PATTERN_REPLACE, rename_output), (200, True))
                    destination = renamed
                self.assertEqual(report("no-output", **{"X-Logical-Working-File": json.dumps([str(destination), 37])}),
                                 (200, True))

                route = "/api/files/" + str(uuid.UUID(job)) + "/download"
                def receive(handler, content, disposition, test):
                    return 200, b"" if test else content.read()

                with patch("public_files.send_download", side_effect=receive):
                    self.assertEqual(self.send("GET", route), (200, contents))
                    self.assertEqual(self.send("GET", route + "?test=true"), (200, b""))
                    destination.unlink()
                    self.assertEqual(self.send("GET", route), (200, original.read_bytes()))

    def test_signed_legacy_edited_output_uses_executed_queued_selection(self):
        import interchange
        import libraries
        import reporting

        root = self.folder.resolve()
        watch = root / "watch"
        destination = root / "publication"
        watch.mkdir()
        destination.mkdir()
        original = watch / "original.txt"
        original.write_bytes(b"original content")
        os.utime(original, (time.time() - 60,) * 2)
        output = destination / "result.txt"
        output.write_bytes(b"edited result")
        definition = interchange.to_native("Legacy output", ["Copy file"])
        first, terminal = definition["steps"]
        selection = {
            "Uid": str(uuid.uuid4()), "element": interchange.SET_WORKING_FILE,
            "Type": 2, "Inputs": 1, "Outputs": 1, "settings": {"file": str(output)},
            "links": [dict(Input=1, Output=1, target=terminal["Uid"])],
        }
        first["links"][0]["target"] = selection["Uid"]
        definition["steps"].insert(1, selection)
        code, flow = self.send("PUT", "/api/flow", definition)
        self.assertEqual(code, 200, flow)
        code, library = self.send("POST", "/api/libraries", {"name": "Legacy output", "path": str(watch), "blueprint": flow["uid"], "enabled": True, "detection": {"skip_access_tests": True}})
        self.assertEqual(code, 201, library)
        self.assertEqual(self.send("POST", "/api/libraries/rescan")[0], 204)
        job, = self.con.execute("SELECT id FROM jobs").fetchone()
        (self.data / job / "output").write_bytes(b"processing snapshot")
        with self.con:
            self.con.execute("UPDATE jobs SET status='Complete',result=? WHERE id=?", (output.name, job))
            libraries.remember_output_path(self.con, job, str(output))
            reporting.record_result(self.con, job, selection["Uid"], 1, 0, 1, interchange.SET_WORKING_FILE)
            self.con.execute("UPDATE report_jobs SET attempt=attempt+1 WHERE job=?", (job,))

        route = "/api/files/" + str(uuid.UUID(job)) + "/download" + "?test=true"
        with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(destination): str(destination)})):
            self.assertEqual(self.send("GET", route), (200, b""))
            self.assertIsNone(self.con.execute("SELECT path FROM library_live_outputs WHERE job=?", (job,)).fetchone())
            with self.con:
                reporting.record_result(self.con, job, selection["Uid"], 1, 0, 1, interchange.SET_WORKING_FILE)
                other = output.with_name("other.txt")
                other.write_bytes(b"another mapped file")
                libraries.remember_output_path(self.con, job, str(other))
            self.assertEqual(self.send("GET", route), (200, b""))
            self.assertIsNone(self.con.execute("SELECT path FROM library_live_outputs WHERE job=?", (job,)).fetchone())
            with self.con:
                libraries.remember_output_path(self.con, job, str(output))
            self.assertEqual(self.send("GET", route), (200, b""))
            proof, = self.con.execute("SELECT facts FROM library_live_outputs WHERE job=?", (job,)).fetchone()
            self.assertEqual(json.loads(proof)["relative"], output.name)
            destination.rename(root / "previous-publication")
            destination.mkdir()
            output.write_bytes(b"different directory")
            self.assertEqual(self.send("GET", route), (200, b""))
            original.unlink()
            self.assertEqual(self.send("GET", route), (404, {"error": "File not found."}))

    def test_legacy_output_path_requires_authored_template_values(self):
        from libraries import queued_selection_path

        properties = {"Variables": {"Destination": "/publication", "OutputName": "result.txt"}}
        self.assertEqual(queued_selection_path("{Destination}/{OutputName}", properties),
                         "/publication/result.txt")
        self.assertIsNone(queued_selection_path("{Destination}/{file.name}", properties))
        self.assertIsNone(queued_selection_path("{Destination}/{OutputName!}", properties))
        self.assertIsNone(queued_selection_path("{Destination}/{OutputName}",
                         {"Variables": {"Destination": "/publication", "OutputName": "{runtimeName}"}}))
        original = {"folder.original.path": "/library/source"}
        self.assertEqual(queued_selection_path("{folder.original.path}/result.txt", None, original=original),
                         "/library/source/result.txt")
        override = {"Variables": {"folder.original.path": "/publication"}}
        self.assertEqual(queued_selection_path("{folder.original.path}/result.txt", override, original=original),
                         "/publication/result.txt")
        self.assertIsNone(queued_selection_path("{file.path}/result.txt", None, original=original))

    def test_legacy_script_path_requires_matching_port_or_local_dispatch(self):
        import interchange
        import libraries
        import native_shell
        import reporting

        root = self.folder.resolve()
        path = str(root / "selected.txt")
        code = f"Job.SetWorkingFile({json.dumps(path)}, true); return 1;"
        part = str(uuid.uuid4())
        job = uuid.uuid4().hex
        inline = interchange.CSHARP
        saved = f"Script:{uuid.uuid4()}"
        with patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=str(root),
                        NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(root): str(root)})):
            with self.con:
                self.con.execute("INSERT INTO jobs VALUES(?,?,?,?,'Complete','','selected.txt')",
                                 (job, "input.txt", "Legacy", "{}"))

            def queued(kind, authored=None):
                source = code if authored is None else ('var target = Job.ReplaceVariables("{SelectedPath}"); '
                                                        'Job.SetWorkingFile(target, true); return 1;')
                plan = {"blueprint": {"steps": [{"Uid": part, "element": kind,
                        "settings": {"code": source, "outputs": 2} if kind == inline else {}}]}}
                if authored:
                    plan["blueprint"]["Properties"] = {"Variables": authored}
                if kind == saved:
                    plan["scriptBundle"] = {"documents": {saved[7:]: {"language": 4, "code": code}}}
                self.con.execute("UPDATE jobs SET steps=? WHERE id=?", (json.dumps(plan), job))
                return source

            with self.con:
                queued(inline)
                reporting.record_result(self.con, job, part, 2, 0, 1, inline)
            installed = root / (native_shell.digest(code) + ".cs")
            installed.write_text(code)
            self.assertIsNone(libraries.recover_selected_output(self.con, job, path, 0))
            with self.con:
                reporting.record_result(self.con, job, part, 1, 0, 1, inline)
            self.assertEqual(libraries.recover_selected_output(self.con, job, path, 0)[0], path)
            with self.con:
                template = queued(inline, {})
            (root / (native_shell.digest(template) + ".cs")).write_text(template)
            self.assertIsNone(libraries.recover_selected_output(self.con, job, path, 0))
            with self.con:
                queued(inline, {"SelectedPath": path})
            self.assertEqual(libraries.recover_selected_output(self.con, job, path, 0)[0], path)
            with self.con:
                queued(saved)
                reporting.record_result(self.con, job, part, 1, 0, 1, "ScriptNode")
            self.assertEqual(libraries.recover_selected_output(self.con, job, path, 0)[0], path)
            installed.unlink()
            self.assertIsNone(libraries.recover_selected_output(self.con, job, path, 0))

            with self.con:
                self.con.execute("UPDATE report_jobs SET agent='Local' WHERE job=?", (job,))
                self.con.execute("INSERT INTO events(job,message,source) VALUES(?,?,'server')",
                                 (job, "Started on local runner 1"))
            self.assertEqual(libraries.recover_selected_output(self.con, job, path, 0)[0], path)
            with self.con:
                self.con.execute("INSERT INTO events(job,message,source) VALUES(?,?,'server')",
                                 (job, "Claimed by Local"))
            self.assertIsNone(libraries.recover_selected_output(self.con, job, path, 0))

    def test_signed_completed_original_without_provenance_uses_live_path(self):
        import libraries

        flow = self.create_flow()
        watch = self.folder.resolve() / "watch"
        nested = watch / "nested"
        nested.mkdir(parents=True)
        original = nested / "original.txt"
        original.write_bytes(b"queued content")
        os.utime(original, (time.time() - 60,) * 2)
        status, details = self.send("POST", "/api/libraries", {"name": "Published original download", "path": str(watch), "blueprint": flow["uid"], "enabled": True, "detection": {"skip_access_tests": True}})
        self.assertEqual(status, 201, details)
        self.assertEqual(self.send("POST", "/api/libraries/rescan")[0], 204)
        job, = self.con.execute("SELECT id FROM jobs").fetchone()
        self.assertIsNone(libraries.job_provenance(self.con, job))
        route = "/api/files/" + str(uuid.UUID(job)) + "/download" + "?test=true"
        staged = self.data / job / "output"
        staged.write_bytes(b"queued content")
        with self.con:
            self.con.execute("UPDATE jobs SET status='Complete', result='original.txt' WHERE id=?", (job,))
            libraries.remember_output_path(self.con, job, str(original))
        self.assertEqual(self.send("GET", route), (200, b""))

        original.unlink()
        self.assertEqual(self.send("GET", route), (404, {"error": "File not found."}))
        if os.name != "nt":
            original.symlink_to(staged)
            self.assertEqual(self.send("GET", route), (404, {"error": "File not found."}))
            original.unlink()
        original.write_bytes(b"replacement original")
        self.assertEqual(self.send("GET", route), (200, b""))

        original.unlink()
        with self.con:
            libraries.remember_output_path(self.con, job, str(nested / "different-result.txt"))
        self.assertEqual(self.send("GET", route), (200, b""))
        self.assertEqual(staged.read_bytes(), b"queued content")

    def test_signed_watched_download_uses_the_source_before_completion(self):
        import libraries
        import native_files

        flow = self.create_flow()
        watch = self.folder.resolve() / "watched"
        nested = watch / "nested"
        nested.mkdir(parents=True)
        original = nested / "original.txt"
        original.write_bytes(b"queued snapshot")
        os.utime(original, (time.time() - 60,) * 2)
        code, details = self.send("POST", "/api/libraries", {"name": "Watched download", "path": str(watch), "blueprint": flow["uid"], "enabled": True, "detection": {"skip_access_tests": True}})
        self.assertEqual(code, 201, details)
        self.assertEqual(self.send("POST", "/api/libraries/rescan")[0], 204)
        job, = self.con.execute("SELECT id FROM jobs").fetchone()
        uid = str(uuid.UUID(job))
        route = "/api/files/" + uid + "/download" + "?test=true"
        facts = native_files.provenance(watch, "nested/original.txt", original.stat())
        with self.con:
            self.con.execute("INSERT INTO job_provenance(job,facts) VALUES(?,?)", (job, json.dumps(facts)))
        self.assertIsNone(self.send("GET", "/api/files/" + uid)[1]["output_path"])
        self.assertEqual(self.send("GET", route), (200, b""))
        original.unlink()
        self.assertEqual(self.send("GET", route), (404, {"error": "File not found."}))
        with self.con:
            self.con.execute("UPDATE jobs SET status='Failed' WHERE id=?", (job,))
            libraries.remember_output_path(self.con, job, str(original))
        self.assertEqual(self.send("GET", route), (404, {"error": "File not found."}))
        original.write_bytes(b"recreated watched file")
        self.assertEqual(self.send("GET", route), (200, b""))
        nested.rename(watch / "old")
        nested.mkdir()
        original.write_bytes(b"file in a different directory")
        self.assertEqual(self.send("GET", route), (404, {"error": "File not found."}))
        self.assertEqual((self.data / job / "input").read_bytes(), b"queued snapshot")

    def test_signed_missing_result_checks_the_live_watched_original(self):
        import native_files
        import reporting

        flow = self.create_flow()
        watch = self.folder.resolve() / "watch"
        nested = watch / "nested"
        nested.mkdir(parents=True)
        original = nested / "original.txt"
        original.write_bytes(b"queued content")
        os.utime(original, (time.time() - 60,) * 2)
        status, details = self.send("POST", "/api/libraries", {"name": "Live original download", "path": str(watch), "blueprint": flow["uid"], "enabled": True, "detection": {"skip_access_tests": True}})
        self.assertEqual(status, 201, details)
        self.assertEqual(self.send("POST", "/api/libraries/rescan")[0], 204)
        job, = self.con.execute("SELECT id FROM jobs").fetchone()
        route = "/api/files/" + str(uuid.UUID(job)) + "/download" + "?test=true"
        self.assertEqual((self.data / job / "input").read_bytes(), b"queued content")

        unrelated = self.folder / "reported.txt"
        unrelated.write_bytes(b"unrelated content")
        facts = native_files.provenance(watch, "nested/original.txt", original.stat())
        with self.con:
            self.con.execute("INSERT INTO job_provenance(job,facts) VALUES(?,?)", (job, json.dumps(facts)))
            self.con.execute("UPDATE jobs SET status='Complete' WHERE id=?", (job,))
            reporting.record_missing_result(self.con, job, (str(unrelated), 17))

        self.assertEqual(self.send("GET", route), (200, b""))
        replacement = nested / "updated.tmp"
        replacement.write_bytes(b"replacement content")
        replacement.replace(original)
        self.assertEqual(self.send("GET", route), (200, b""))

        original.unlink()
        self.assertEqual(self.send("GET", route), (404, {"error": "File not found."}))
        if os.name != "nt":
            original.symlink_to(unrelated)
            self.assertEqual(self.send("GET", route), (404, {"error": "File not found."}))
            original.unlink()

        nested.rename(watch / "previous")
        nested.mkdir()
        original.write_bytes(b"unverified directory content")
        self.assertEqual(self.send("GET", route), (404, {"error": "File not found."}))

    def test_watched_failure_runs_saved_assignment_before_default(self):
        import agents
        import app
        import failure_flows
        import interchange as ff
        import libraries
        import native_notifications

        def part(kind, model, outputs=1):
            return dict(Uid=str(uuid.uuid4()),element=kind,Type=1,Inputs=1,Outputs=outputs,settings=model)

        def handler(identifier, name, actions, **options):
            document = native_notifications.empty_document(identifier,name)
            document["steps"].extend(actions)
            for start,end in zip(document["steps"],document["steps"][1:]):
                start["links"] = [dict(Input=1,Output=1,target=end["Uid"])]
            status, result = self.send("PUT","/api/flow",document | options)
            self.assertEqual(status,200,result)
            return result

        original = self.create_flow()
        source = self.folder/"watch-failure"/"episode.txt"
        source.parent.mkdir()
        status, library = self.send("POST","/api/libraries",{"name": "Watched failure", "path": str(source.parent), "blueprint": original["uid"], "enabled": True, "detection": {"skip_access_tests": True}})
        self.assertEqual(status,201,library)
        handler(str(uuid.uuid4()),"Watched default",[
            part(ff.SLEEP,{"milliseconds":5000}),
            part(ff.LOG,{"message":"default marker","log_type":2}),
            part(ff.LOG,{"message":"{FlowName}|{FailedElement}|{fail.step}|{fail.blueprint} context","log_type":2})],
            Default=True)
        handler(original["uid"],"Assigned failure",[
            part(ff.SLEEP,{"milliseconds":5000}),
            part(ff.LOG,{"message":"{FlowName}|{FailedElement}|<{FailureReason}>|{AgentName} context","log_type":2}),
            part(ff.LOG,{"message":"queued marker","log_type":2})],Enabled=False,Default=False)
        contents = b"unchanged watched input"
        source.write_bytes(contents)
        os.utime(source,(time.time()-60,)*2)
        libraries.scan_pending(self.con,self.data,Event(),respect_pause=False)
        job, = self.con.execute("SELECT id FROM jobs").fetchone()
        route = "/api/files/"+str(uuid.UUID(job))
        self.assertEqual(self.send("GET",route)[1]["blueprint"]["id"],original["uid"])

        reason = "explicit failure for {file.original.name}"
        handler(original["uid"],"Edited assignment",[
            part(ff.FAIL,{"reason":reason},outputs=0)],Default=False)

        uid = agents.local_uid()

        def claim():
            with self.con:
                self.con.execute("BEGIN IMMEDIATE")
                row, _ = agents.claim(self.con,app.CLAIM,self.data,uid,0,time.time(),local=True)
                self.assertEqual(row[0],job)
                self.assertTrue(failure_flows.start_assignment(self.con,self.data,*row,uid,"Local","Started"))

        def continue_sleep():
            with self.con:
                self.con.execute("UPDATE failure_sleeps SET wake=0")
            failure_flows.tick(self.con)

        def marker(text):
            return [message for message, in self.con.execute(
                "SELECT message FROM events WHERE job=? AND message LIKE ? ORDER BY rowid",(job,text))]

        claim()
        self.assertEqual(agents.active_count(self.con,uid,time.time(),True),1)
        failure_flows.tick(self.con)
        self.assertEqual(self.send("GET",route)[1]["status"],"processing")
        self.assertEqual(marker("%marker"),[])
        continue_sleep()
        self.assertEqual(self.send("GET",route)[1]["status"],"processing")
        self.assertEqual(marker("%marker"),["Assigned failure · Info: queued marker"])
        failure_flows.tick(self.con)
        self.assertEqual(self.send("GET",route)[1]["status"],"processing")
        continue_sleep()
        first = self.send("GET",route)[1]
        self.assertEqual((first["status"],first["failure"],first["output_path"],
                          first["original_bytes"],first["final_bytes"],first["blueprint"]["id"]),
                         ("failed",None,str(source.resolve()),len(contents),len(contents),original["uid"]))
        self.assertEqual(marker("%marker"),["Assigned failure · Info: queued marker",
                                            "Watched default · Info: default marker"])
        self.assertEqual(marker("% context"),[
            "Assigned failure · Info: Assigned failure|Startup|< >|Internal Agent context",
            "Watched default · Info: Assigned failure|Log Message|Log Message|Assigned failure context"])
        self.assertEqual(source.read_bytes(),contents)

        action = "/api/files/"
        request = {"ids": [first["id"]]}
        self.assertEqual(self.send("POST",action+"reprocess",request),(204,b""))
        claim()
        failure_flows.tick(self.con)
        failure_flows.tick(self.con)
        self.assertEqual(self.send("GET",route)[1]["status"],"processing")
        self.assertEqual(self.send("POST",action+"cancel",request),(204,b""))
        self.assertEqual(failure_flows.tick(self.con),0)
        self.assertIsNone(self.con.execute("SELECT 1 FROM assigned_failure_runs").fetchone())
        self.assertEqual(marker("%default marker"),["Watched default · Info: default marker"])

        self.assertEqual(self.send("POST",action+"reprocess",request),(204,b""))
        claim()
        failure_flows.tick(self.con)
        failure_flows.tick(self.con)
        continue_sleep()
        last = self.send("GET",route)[1]
        self.assertEqual((last["status"],last["failure"],last["blueprint"]["name"],last["final_bytes"]),
                         ("failed",reason,"Edited assignment",len(contents)))
        self.assertIn("Edited assignment · Info: Failing flow: explicit failure for episode.txt",
                      marker("%episode.txt"))
        self.assertIn("Watched default · Info: Edited assignment|Stop With Failure|Stop With Failure|Edited assignment context",
                      marker("% context"))
        self.assertEqual(len(marker("%default marker")),2)
        self.assertEqual(failure_flows.tick(self.con),0)
        self.assertEqual(source.read_bytes(),contents)

    def test_signed_workflow_type_changes_preserve_identity_and_revisions(self):
        import failure_flows
        import graph
        import interchange
        import native_notifications
        import public_workflows

        path = "/api/flow"
        file_flow = self.create_flow()
        identifier = file_flow["uid"]
        watch = self.folder / "type-change-watch"
        watch.mkdir()
        status, library = self.send("POST", "/api/libraries", {"name": "Type change library", "path": str(watch), "blueprint": identifier, "enabled": False})
        self.assertEqual(status, 201, library)
        key, = self.con.execute("SELECT flow_id FROM libraries").fetchone()
        self.assertTrue(graph.snapshot(self.con, key))

        entry = native_notifications.empty_document(identifier, file_flow["name"])
        payload = {**entry, "Revision":9, "Default":True}
        self.assertEqual(self.send("PUT", path, {**payload, "steps":[]})[0], 400)
        self.assertEqual(self.send("GET",path+"/"+identifier),(200,file_flow))
        self.assertIsNone(self.con.execute("SELECT flow FROM flow_type_links").fetchone())
        status, failure = self.send("PUT", path, payload)
        self.assertEqual(status,200,failure)
        self.assertEqual((failure["uid"],failure["type"],failure["revision"],failure["dateCreated"]),
                         (identifier,1,10,file_flow["dateCreated"]))
        self.assertTrue(failure["default"])
        self.assertIsNone(self.con.execute("SELECT id FROM flows WHERE id=?", (key,)).fetchone())
        self.assertEqual(self.con.execute("SELECT flow FROM flow_type_links WHERE uid=?", (identifier,)).fetchone(),
                         (key,))
        library_path = "/api/libraries/"+library["id"]
        self.assertEqual(self.send("GET", library_path)[1]["blueprint"], identifier)
        modified = self.send("PUT",library_path,{"description":"Edited while assigned to a failure"})
        self.assertEqual(modified[0],200,modified)
        self.assertEqual(self.send("GET",library_path)[1]["description"],"Edited while assigned to a failure")
        summary = next(doc for doc in self.send("GET",path+"/list-all")[1] if doc["uid"] == identifier)
        self.assertEqual(summary["usedBy"][0]["uid"],library["id"])
        status, other = self.send("PUT",path,interchange.to_native("Another saved workflow",["Copy file"]))
        self.assertEqual(status,200,other)
        self.assertGreater(self.con.execute("SELECT MAX(id) FROM flows").fetchone()[0],key)
        handler, = self.con.execute("SELECT id FROM failure_flows").fetchone()
        prior, _, stamp = native_notifications.revision_catalog(self.con, handler)
        self.assertEqual([doc["Type"] for doc in prior],[0])
        with self.con:
            failure_flows.configure(self.con,{"action":"restore","id":handler,"index":0,"stamp":stamp})
        self.assertEqual(self.send("GET",path+"/"+identifier)[1]["type"],0)
        self.assertTrue(graph.snapshot(self.con,key))
        version, = self.con.execute("SELECT count(*) FROM revisions WHERE flow=?", (key,)).fetchone()
        saved, = self.con.execute("SELECT MAX(revision) FROM revisions WHERE flow=?", (key,)).fetchone()
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            public_workflows.restore_failure_revision(self.con,key,version,saved)
        self.assertEqual(self.send("GET",path+"/"+identifier)[1]["type"],1)

        entry_id, output_id = str(uuid.uuid4()), str(uuid.uuid4())
        subflow = dict(Uid=identifier, Name=file_flow["name"], Type=2, steps=[
            dict(Uid=entry_id, element=interchange.SUBFLOW_INPUT, Type=0, Inputs=0, Outputs=1,
                 links=[dict(Input=1,Output=1,target=output_id)]),
            dict(Uid=output_id, element=interchange.SUBFLOW_OUTPUT, Type=1, Inputs=1, Outputs=0,
                 settings={"output":1}),
        ])
        status, saved_subflow = self.send("PUT",path,subflow)
        self.assertEqual(status,200,saved_subflow)
        self.assertEqual((saved_subflow["uid"],saved_subflow["type"]),(identifier,2))
        self.assertEqual(self.send("PUT",path,payload)[0],200)
        portal = {**file_flow,"type":3,"fileDropOptions":{"Tokens":7,"Extensions":["txt"],
                                                        "MaxFileSize":1048576,"PreviewMode":2}}
        status, publication = self.send("PUT",path,portal)
        self.assertEqual(status,200,publication)
        self.assertEqual(self.con.execute("SELECT flow,uid,max_bytes,preview_mode FROM drop_flows").fetchone(),
                         (key,identifier,1048576,2))
        self.assertEqual(self.con.execute("SELECT cost FROM drop_prices WHERE flow=?", (key,)).fetchone(),(7,))
        self.assertEqual(self.send("PUT",path,payload)[0],200)
        self.assertIsNone(self.con.execute("SELECT 1 FROM drop_flows WHERE flow=?", (key,)).fetchone())
        handler, = self.con.execute("SELECT id FROM failure_flows").fetchone()
        past, _, _ = native_notifications.revision_catalog(self.con, handler)
        self.assertEqual([doc["Type"] for doc in past],[0,1,0,1,2,1,3])
        self.assertEqual(self.send("GET",library_path)[1]["blueprint"],identifier)
        self.assertEqual(self.send("DELETE",path,{"Uids": [identifier,str(uuid.uuid4())]}),(200,b""))
        self.assertEqual(self.send("PUT",path,payload)[0],409)
        deleted, = self.con.execute("SELECT id FROM deleted_failure_flows").fetchone()
        with self.con:
            failure_flows.configure(self.con,{"action":"recover","id":deleted})
        recovered, = self.con.execute("SELECT id FROM failure_flows").fetchone()
        self.assertEqual(native_notifications.revision_catalog(self.con,recovered)[0],past)
        self.assertEqual(self.send("PUT",path,file_flow)[0],200)
        self.assertTrue(graph.snapshot(self.con,key))
        self.assertEqual(self.send("GET",library_path)[1]["blueprint"],identifier)

    def test_signed_duplicate_as_filedrop_creates_independent_publication(self):
        import drop
        import interchange

        root = "/api/flow"
        definition = interchange.to_native("Upload workflow", ["Copy file"])
        definition["Enabled"] = True
        definition.update(ReadOnly=True, Default=True)
        start, end = definition["steps"]
        _, inputs, outputs, element_type, _ = interchange.TYPES[interchange.LOG]
        log = dict(Uid=str(uuid.uuid4()), element=interchange.LOG,
                   Inputs=inputs, Outputs=outputs, Type=element_type,
                   settings={"log_type": 0, "message": "Initial"},
                   links=[dict(Input=1, Output=1, target=end["Uid"])],
                   error_link=dict(Input=1, Output=-1, target=end["Uid"]))
        start["links"][0]["target"] = log["Uid"]
        definition["steps"].insert(1, log)
        definition["Properties"]["Fields"] = [
            dict(Name="Message", FlowElementField=log["Uid"]+".message")]
        status, original = self.send("PUT", root, definition)
        self.assertEqual(status, 200, original)

        target = root+"/duplicate/"+original["uid"]
        status, copied = self.send("GET", target+"?AsFileDropFlow=true")
        self.assertEqual(status, 200, copied)
        self.assertEqual((copied["name"],copied["type"]), ("Upload workflow (2)",3))
        self.assertNotEqual(copied["uid"], original["uid"])
        self.assertFalse(copied["readOnly"])
        self.assertFalse(copied["default"])
        self.assertEqual(copied["enabled"], original["enabled"])
        initial, middle, terminal = copied["steps"]
        self.assertTrue({part["uid"] for part in copied["steps"]}.isdisjoint(
                        part["uid"] for part in original["steps"]))
        self.assertEqual(initial["links"][0]["target"], middle["uid"])
        self.assertEqual(middle["links"][0]["target"], terminal["uid"])
        self.assertEqual(middle["error_link"]["target"], terminal["uid"])
        self.assertEqual(copied["properties"]["fields"][0]["FlowElementField"], middle["uid"]+".message")
        self.assertEqual(self.send("GET", root+"/"+original["uid"]), (200,original))
        self.assertEqual([row["uid"] for row in drop.published(self.con, with_uid=True)], [copied["uid"]])
        self.assertEqual(self.send("GET", target+"?asFileDropFlow=true")[1]["name"],"Upload workflow (3)")

    def test_signed_duplicate_filedrop_preserves_effective_limits_and_state(self):
        import drop

        root = "/api/flow"
        original = self.create_flow()
        status, source = self.send("GET", root+"/duplicate/"+original["uid"]+"?asFileDropFlow=true")
        self.assertEqual(status, 200, source)
        key, = self.con.execute("SELECT id FROM flows WHERE name=?", (source["name"],)).fetchone()
        with self.con:
            drop.publish(self.con, {"action":"upload-limits", "flow":key, "extensions":[".txt"], "max_bytes":0})
            drop.publish(self.con, {"action":"preview-mode", "flow":key, "mode":2})
            drop.publish(self.con, {"action":"price", "flow":key, "cost":7})

        status, copied = self.send("GET", root+"/duplicate/"+source["uid"])
        self.assertEqual(status, 200, copied)
        self.assertEqual(copied["type"], 3)
        self.assertEqual(copied["fileDropOptions"], {"extensions":[".txt"],"maxFileSize":0,"previewMode":2,"tokens":7})
        result = self.con.execute("""SELECT p.uid,p.max_bytes,q.cost FROM drop_flows p
            JOIN drop_prices q ON q.flow=p.flow ORDER BY p.flow""").fetchall()
        self.assertEqual(result, [(source["uid"],0,7), (copied["uid"],0,7)])

        status, no_longer_live = self.send("PUT", root+"/state/"+source["uid"]+"?enable=false")
        self.assertEqual(status, 200, no_longer_live)
        status, disabled_copy = self.send("GET", root+"/duplicate/"+source["uid"]+"?asFileDropFlow=true")
        self.assertEqual(status, 200, disabled_copy)
        self.assertFalse(disabled_copy["enabled"])
        self.assertEqual([row["uid"] for row in drop.published(self.con, with_uid=True)], [copied["uid"]])

    def add_file(self, flow, source, **more):
        self.assertEqual(self.send("POST", "/api/files", {"blueprint": flow["uid"], "paths": [str(source)], **more}),
                         (204, b""))

    def test_files_list_filters_sorts_and_pages(self):
        fixtures = (("00.0000001", "01"), ("00", "01"), ("00", "00.9999998"), ("00.9999999", "01"))
        jobs = []
        with self.con:
            for start, finish in fixtures:
                key = uuid.uuid4()
                jobs.append(str(key))
                self.con.execute("INSERT INTO jobs(id,name,status) VALUES(?,'fixture.txt','Complete')", (key.hex,))
                self.con.execute("UPDATE report_jobs SET started=?,finished=? WHERE job=?",
                                 ("2026-04-15 06:01:" + start, "2026-04-15 06:01:" + finish, key.hex))
            waiting = uuid.uuid4()
            self.con.execute("INSERT INTO jobs(id,name,status) VALUES(?,'Waiting café.txt','Queued')", (waiting.hex,))
            self.con.execute("INSERT INTO job_sources(job,path,relative) VALUES(?,?,?)",
                             (waiting.hex, "/media/Waiting café.txt", "Waiting café.txt"))
        route = "/api/files"
        ascending = [jobs[3], jobs[2], jobs[0], jobs[1]]
        for sort, expected in (("time", ascending), ("time_desc", ascending[::-1])):
            with self.subTest(sort=sort):
                self.assertEqual([row["id"] for row in self.files("?status=done&sort=" + sort)], expected)
        status, page = self.send("GET", route + "?status=done&sort=time&limit=2&offset=1")
        self.assertEqual((status, page["total"], [row["id"] for row in page["files"]]), (200, 4, ascending[1:3]))
        status, everything = self.send("GET", route)
        self.assertEqual((status, everything["total"]), (200, 5))
        self.assertEqual(everything["files"][0]["id"], str(waiting))
        self.assertEqual([row["id"] for row in self.files("?search=CAF%C3%89")], [str(waiting)])
        self.assertEqual(self.files("?status=failed"), [])
        self.assertEqual(self.send("GET", route + "/counts"), (200, {
            "queued": 1, "done": 4, "processing": 0, "failed": 0, "on_hold": 0, "disabled": 0, "out_of_schedule": 0}))
        row = self.files("?status=queued")[0]
        self.assertEqual((row["name"], row["status"], row["failure"], row["forced"]),
                         ("Waiting café.txt", "queued", None, False))
        self.assertEqual(row["path"], "/media/Waiting café.txt")
        for query in ("?status=1", "?status=Processed", "?sort=newest", "?limit=many", "?top=2", "?library=x"):
            with self.subTest(query=query):
                code, answer = self.send("GET", route + query)
                self.assertEqual((code, list(answer)), (400, ["error"]))

    def test_files_read_one_several_and_missing(self):
        known, unknown = uuid.uuid4(), uuid.uuid4()
        route = "/api/files"
        with self.con:
            self.con.execute("INSERT INTO jobs(id,name,status) VALUES(?,'known.txt','Complete')", (known.hex,))
            self.con.execute("""UPDATE report_jobs SET input_bytes=18,output_bytes=9,
                started='2026-01-01 01:00:00',finished='2026-01-01 01:00:05' WHERE job=?""", (known.hex,))
        status, document = self.send("GET", f"{route}/{known}")
        self.assertEqual(status, 200, document)
        self.assertEqual((document["id"], document["status"], document["original_bytes"], document["final_bytes"],
                          document["seconds"], document["failure"], document["forced"], document["variables"]),
                         (str(known), "done", 18, 9, 5, None, False, {}))
        self.assertEqual(set(document["metadata"]), {"original", "final"})
        self.assertEqual(self.send("GET", f"{route}/{unknown}"), (404, {"error": "No file has this id"}))
        self.assertEqual(self.send("GET", f"{route}/not-an-id")[0], 400)
        self.assertEqual(self.send("GET", f"{route}/{known}/thumbnail")[0], 404)
        self.assertEqual(self.send("GET", f"{route}/{known}/unknown")[0], 404)
        self.assertEqual(self.send("POST", route + "/lookup", {"ids": [str(unknown), str(known)]}), (200, [document]))
        for body in ({}, {"ids": []}, {"ids": ["invalid"]}, {"ids": [str(known)], "extra": 1}):
            with self.subTest(body=body):
                self.assertEqual(self.send("POST", route + "/lookup", body)[0], 400)
        self.assertEqual(self.send("DELETE", f"{route}/{unknown}")[0], 404)
        self.assertEqual(self.send("DELETE", f"{route}/{known}"), (204, b""))
        self.assertEqual(self.send("GET", f"{route}/{known}")[0], 404)

    def test_files_cancel_stops_running_and_queued_files_once(self):
        started, queued, remote, finished = (uuid.uuid4() for _ in range(4))
        route = "/api/files"
        self.data.mkdir(exist_ok=True)
        with self.con:
            for uid, state, filename in ((started, "Running", "Running.txt"), (queued, "Queued", "Queued.txt"),
                                         (remote, "Running", "Remote.txt"), (finished, "Complete", "Done.txt")):
                source = self.data / filename
                source.write_bytes(b"Synthetic input")
                self.con.execute("INSERT INTO jobs(id,name,status) VALUES(?,?,?)", (uid.hex, source.name, state))
                self.con.execute("INSERT INTO job_sources(job,path,relative) VALUES(?,?,?)",
                                 (uid.hex, str(source), source.name))
            self.con.executemany("UPDATE report_jobs SET started='2026-11-24 19:59:00',agent=? WHERE job=?",
                                 (("Local", started.hex), ("External", remote.hex)))
            self.con.execute("INSERT INTO leases(job,token,node) VALUES(?,'external-lease','External')", (remote.hex,))

        def state(key):
            return self.con.execute("SELECT status FROM jobs WHERE id=?", (key.hex,)).fetchone()[0]

        for invalid in (None, "{" + str(queued) + "}", " " + str(queued), "not-a-guid"):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.send("POST", route + "/cancel", {"ids": [str(started), invalid]})[0], 400)
        self.assertEqual(self.send("POST", route + "/cancel")[0], 400)
        self.assertEqual((state(started), state(queued)), ("Running", "Queued"))
        request = {"ids": [str(uuid.uuid4()), str(queued).upper(), str(queued), str(started), str(finished)]}
        self.assertEqual(self.send("POST", route + "/cancel", request, tamper=True)[0], 401)
        for _ in range(2):
            self.assertEqual(self.send("POST", route + "/cancel", request), (204, b""))
        self.assertEqual((state(started), state(queued), state(finished)), ("Stopping", "Cancelled", "Complete"))
        self.assertEqual(self.con.execute("SELECT count(*) FROM audit_events WHERE action='abort'").fetchone()[0], 2)
        self.assertEqual(self.con.execute("SELECT count(*) FROM task_runs").fetchone()[0], 0)
        with self.con:
            self.con.execute("UPDATE jobs SET status='Cancelled' WHERE id=?", (started.hex,))
        model = self.send("GET", f"{route}/{started}")[1]
        self.assertEqual((model["status"], model["failure"]), ("failed", "Aborted by user"))
        self.assertEqual(self.send("GET", f"{route}/{queued}")[1]["status"], "failed")
        self.assertEqual(self.send("GET", f"{route}/{finished}")[1]["status"], "done")

    def test_files_force_and_unforce_set_the_flag_once(self):
        known = uuid.uuid4()
        route = "/api/files"
        with self.con:
            self.con.execute("INSERT INTO jobs(id,name,status) VALUES(?,?,'Queued')", (known.hex, "force.txt"))

        def forced():
            return self.send("GET", f"{route}/{known}")[1]["forced"]

        repeated = {"ids": [str(known), str(uuid.uuid4()), str(known).upper()]}
        self.assertFalse(forced())
        for _ in range(2):
            self.assertEqual(self.send("POST", route + "/force", repeated), (204, b""))
            self.assertTrue(forced())
        for _ in range(2):
            self.assertEqual(self.send("POST", route + "/unforce", repeated), (204, b""))
            self.assertFalse(forced())
        for state in ("Complete", "Failed"):
            with self.subTest(state=state):
                with self.con:
                    self.con.execute("UPDATE jobs SET status=? WHERE id=?", (state, known.hex))
                self.assertEqual(self.send("POST", route + "/force", repeated), (204, b""))
                self.assertTrue(forced())
                self.assertEqual(self.con.execute("SELECT status FROM jobs WHERE id=?", (known.hex,)).fetchone()[0],
                                 state)
                self.assertEqual(self.send("POST", route + "/unforce", repeated), (204, b""))

    def test_files_hold_and_release_move_a_file_between_statuses(self):
        job = uuid.uuid4()
        route = "/api/files"
        selected = {"ids": [str(job)]}
        with self.con:
            self.con.execute("INSERT INTO jobs(id,name,status) VALUES(?,?,'Queued')", (job.hex, "Upload.txt"))

        def verify(bucket):
            self.assertEqual(self.send("GET", f"{route}/{job}")[1]["status"], bucket)
            for requested in ("queued", "disabled", "on_hold"):
                self.assertEqual(len(self.files("?status=" + requested)), int(requested == bucket), requested)
            counts = self.send("GET", route + "/counts")[1]
            self.assertEqual({name for name, count in counts.items() if count}, {bucket})
            self.assertEqual([row["id"] for row in self.send("POST", route + "/search", {"status": bucket})[1]],
                             [str(job)])

        verify("queued")
        self.assertEqual(self.send("POST", route + "/status", {**selected, "status": "on_hold"}), (204, b""))
        verify("on_hold")
        self.assertEqual(self.send("POST", route + "/release", selected), (204, b""))
        verify("queued")
        self.assertEqual(self.send("POST", route + "/status", {**selected, "status": "disabled"}), (204, b""))
        verify("disabled")
        self.assertEqual(self.send("POST", route + "/status", {**selected, "status": "queued"}), (204, b""))
        verify("queued")

    def test_files_prioritize_moves_queued_files_to_the_front_and_release_ends_a_hold(self):
        a, b, c, d = (uuid.uuid4() for _ in range(4))
        route = "/api/files"
        with self.con:
            self.con.executemany("INSERT INTO jobs(id,name,status) VALUES(?,?,'Queued')",
                                 ((uid.hex, label) for uid, label in zip((a, b, c, d), ("a", "b", "c", "d"))))

        def queue():
            return [row["name"] for row in self.files("?status=queued")]

        first = queue()
        self.assertCountEqual(first, ["a", "b", "c", "d"])
        self.assertEqual(self.send("POST", route + "/prioritize", {"ids": [str(b), c.hex]})[0], 400)
        self.assertEqual(queue(), first)
        self.assertEqual(self.send("POST", route + "/prioritize", {"ids": [str(c)]}), (204, b""))
        self.assertEqual(queue()[0], "c")
        self.assertEqual(self.send("POST", route + "/prioritize", {"ids": [str(a)]}), (204, b""))
        self.assertEqual(queue()[:2], ["a", "c"])
        self.assertGreater(self.send("GET", f"{route}/{a}")[1]["order"], 0)
        self.assertEqual(self.send("POST", route + "/status", {"ids": [str(b)], "status": "on_hold"}), (204, b""))
        self.assertEqual(self.send("GET", f"{route}/{b}")[1]["status"], "on_hold")
        self.assertNotIn("b", queue())
        self.assertEqual(self.send("POST", route + "/release", {"ids": [str(b)]}), (204, b""))
        self.assertEqual(self.send("GET", f"{route}/{b}")[1]["status"], "queued")

    def test_files_force_keeps_queue_rank_and_explicit_size_order(self):
        import agents
        from app import CLAIM

        route = "/api/files"
        flow = self.create_flow()
        saved = self.con.execute("SELECT name,steps FROM flows WHERE name=?", (flow["name"],)).fetchone()
        cases = (("forced", 80), ("small", 8), ("ranked", 40))
        jobs = {name: uuid.uuid4() for name, _ in cases}
        with self.con:
            for name, size in cases:
                job = jobs[name].hex
                folder = self.data / job
                folder.mkdir()
                (folder / "input").write_bytes(b"x" * size)
                self.con.execute("INSERT INTO jobs VALUES(?,?,?,?,'Queued','','')", (job, name, *saved))
        uid = agents.local_uid()
        self.assertEqual(self.send("POST", route + "/force", {"ids": [str(jobs["forced"])]})[0], 204)
        self.assertEqual(self.send("POST", route + "/prioritize", {"ids": [str(jobs["ranked"])]})[0], 204)
        with self.con:
            claim, _ = agents.claim(self.con, CLAIM, self.data, uid, 0, time.time(), local=True)
            self.assertEqual(claim[0], jobs["ranked"].hex)
        self.assertEqual(self.send("PUT", "/api/workers/" + uid, {
            "enabled": True, "runners": 1, "processing_order": "smallest_first",
        })[0], 200)
        for expected in ("ranked", "small", "forced"):
            with self.con:
                claim, _ = agents.claim(self.con, CLAIM, self.data, uid, 0, time.time(), local=True)
                self.assertEqual(claim[0], jobs[expected].hex)
                self.con.execute("UPDATE jobs SET status='Complete' WHERE id=?", (claim[0],))

    def test_files_options_change_what_a_queued_file_runs_with(self):
        from app import CLAIM
        from reprocess import agent_uid
        flow = self.create_flow()
        paths = [self.folder / "first.txt", self.folder / "B café.txt"]
        for path in paths:
            path.write_bytes(b"fixture")
        original = {"Keep": "old"}
        route = "/api/files"
        self.assertEqual(self.send("POST", route, {"blueprint": flow["uid"], "paths": [str(path) for path in paths],
                                                   "variables": original}), (204, b""))
        records = {row["name"]: row["id"] for row in self.files()}
        identifier, sibling = records["B café.txt"], records["first.txt"]

        def saved():
            row = self.send("GET", f"{route}/{identifier}")[1]
            return row["status"], row["variables"]

        self.assertEqual(self.send("POST", route + "/force", {"ids": [identifier, sibling]}), (204, b""))
        self.assertEqual(self.send("POST", route + "/prioritize", {"ids": [identifier]}), (204, b""))
        claim = self.con.execute(CLAIM, (0, time.time(), str(agent_uid("Internal Processing Node")))).fetchone()
        self.assertEqual(claim[0], uuid.UUID(identifier).hex)
        self.assertEqual(self.send("POST", route + "/status", {"ids": [identifier], "status": "done"}), (204, b""))
        for body in ({}, {"ids": [identifier], "variable_mode": "Replace"}, {"ids": [identifier], "variables": []},
                     {"ids": [identifier], "blueprint": "invalid"}, {"ids": [identifier], "bottom": 1},
                     {"ids": [uuid.UUID(identifier).hex + "0"]}, {"ids": [identifier], "mode": 1}):
            with self.subTest(body=body):
                self.assertEqual(self.send("POST", route + "/reprocess", body)[0], 400)
        self.assertEqual(self.send("POST", route + "/reprocess",
                                   {"ids": [identifier], "blueprint": str(uuid.uuid4())}), (204, b""))
        self.assertEqual(saved(), ("done", original))
        self.assertEqual(self.send("POST", route + "/options",
                                   {"ids": [identifier], "variable_mode": "merge", "variables": {"Added": "new"}}),
                         (204, b""))
        self.assertEqual(saved(), ("done", {**original, "Added": "new"}))
        self.assertEqual(self.send("POST", route + "/reprocess", {"ids": [identifier]}), (204, b""))
        self.assertEqual(saved(), ("queued", {**original, "Added": "new"}))
        self.assertEqual(self.send("POST", route + "/options",
                                   {"ids": [identifier], "variable_mode": "replace", "variables": {"Value": "only"}}),
                         (204, b""))
        details = self.send("GET", f"{route}/{identifier}")[1]
        self.assertEqual((details["variables"], details["blueprint"]["id"]), ({"Value": "only"}, flow["uid"]))
        from libraries import workflow_library_context
        context = workflow_library_context(self.con, uuid.UUID(identifier).hex, "B café.txt")
        self.assertEqual(context["customVariables"], details["variables"])
        self.assertEqual(self.send("GET", f"{route}/{sibling}")[1]["variables"], original)

    def test_files_queue_follows_library_priority_and_explicit_sorts(self):
        flow = self.create_flow()
        route = "/api/files"
        for label, priority, files in (("high", 10, (("small.txt", 2), ("large.txt", 10))),
                                       ("low", -10, (("last.txt", 20),))):
            location = self.folder / label
            location.mkdir()
            for name, size in files:
                (location / name).write_bytes(b"x" * size)
            self.assertEqual(self.send("POST", "/api/libraries", {
                "name": label, "path": str(location), "blueprint": flow["uid"], "enabled": True,
                "priority": priority})[0], 201)
        self.assertEqual(self.send("POST", "/api/libraries/rescan"), (204, b""))

        def names(query=""):
            return [row["name"] for row in self.files("?status=queued" + query)]

        self.assertEqual(names()[-1], "last.txt")
        self.assertEqual(names("&sort=size"), ["small.txt", "large.txt", "last.txt"])
        self.assertEqual(names("&sort=size_desc"), ["last.txt", "large.txt", "small.txt"])
        self.assertEqual(names("&sort=size&limit=1&offset=1"), ["large.txt"])
        self.assertEqual(names("&search=small.txt"), ["small.txt"])
        library = self.files("?search=last.txt")[0]["library"]
        self.assertEqual(library["name"], "low")
        self.assertEqual(names("&library=" + library["id"]), ["last.txt"])
        self.assertEqual(names("&library=" + str(uuid.uuid4())), [])
        self.assertEqual(self.send("GET", route + "/libraries")[1][library["id"]], "low")
        self.assertEqual(len(self.send("POST", route + "/search", {"library": library["id"]})[1]), 1)

    def test_files_search_orders_by_savings_and_matches_paths(self):
        route = "/api/files/search"
        with self.con:
            for label, original, result in (("expanded", 20, 40), ("large", 100, 50), ("small", 50, 40),
                                            ("same", 20, 20), ("pending", 1000, None)):
                uid = uuid.uuid4().hex
                state = "Queued" if result is None else "Complete"
                self.con.execute("INSERT INTO jobs(id,name,status) VALUES(?,?,?)", (uid, f"{label}.txt", state))
                self.con.execute("UPDATE report_jobs SET input_bytes=?,output_bytes=? WHERE job=?",
                                 (original, result, uid))

        def labels(**query):
            status, rows = self.send("POST", route, query)
            self.assertEqual(status, 200, rows)
            return [Path(row["name"]).stem for row in rows]

        self.assertEqual(labels(order="savings", status="done"), ["large", "small", "same", "expanded"])
        self.assertEqual(labels(order="savings", status="done", limit=2), ["large", "small"])
        self.assertEqual(labels(status="queued"), ["pending"])
        self.assertEqual(labels(path="LARGE"), ["large"])
        self.assertEqual(len(labels()), 5)
        self.assertEqual(labels(**{"from": "2100-01-01T00:00:00Z"}), [])
        for body in ({"order": "size"}, {"status": 1}, {"Path": "x"}, {"limit": "x"}, {"library": "x"},
                     {"from": "yesterday"}):
            with self.subTest(body=body):
                self.assertEqual(self.send("POST", route, body)[0], 400)

    def test_files_delete_needs_exact_ids_and_can_remove_the_source(self):
        flow = self.create_flow()
        route = "/api/files"
        source = self.folder / "signed-delete.txt"
        source.write_bytes(b"recorded source")
        self.add_file(flow, source)
        row, = self.files()
        identifier = row["id"]
        for selection in ({}, {"ids": None}, {"ids": [identifier, "invalid"]}, {"ids": [identifier], "from_disk": "yes"}):
            with self.subTest(selection=selection):
                self.assertEqual(self.send("POST", route + "/delete", selection)[0], 400)
                self.assertEqual(self.send("GET", f"{route}/{identifier}")[0], 200)
                self.assertEqual(source.read_bytes(), b"recorded source")
        self.assertEqual(self.send("POST", route + "/delete", {"ids": [identifier], "from_disk": True}), (204, b""))
        self.assertEqual(self.send("GET", f"{route}/{identifier}")[0], 404)
        self.assertFalse(source.exists())

    def test_files_delete_keeps_a_replaced_source_and_can_still_forget_the_record(self):
        flow = self.create_flow()
        file = self.folder / "source.txt"
        file.write_bytes(b"first file")
        route = "/api/files"
        self.add_file(flow, file)
        key = self.files()[0]["id"]
        file.unlink()
        file.write_bytes(b"replacement")
        status, detail = self.send("POST", route + "/delete", {"ids": [key], "from_disk": True})
        self.assertEqual(status, 200)
        self.assertIn("could be deleted", detail["warning"])
        self.assertEqual(file.read_bytes(), b"replacement")
        self.assertEqual(self.send("GET", f"{route}/{key}")[0], 200)
        self.assertEqual(self.send("DELETE", f"{route}/{key}"), (204, b""))
        self.assertEqual(self.send("GET", f"{route}/{key}")[0], 404)
        self.assertFalse((self.data / uuid.UUID(key).hex).exists())
        self.assertEqual(file.read_bytes(), b"replacement")

    def test_delete_files_retires_owned_upload_and_retries_failed_snapshot_removal(self):
        import job_lifecycle

        uploaded, untouched = uuid.uuid4().hex, uuid.uuid4().hex
        for key in (uploaded, untouched):
            folder = self.data / key
            folder.mkdir()
            (folder / "input").write_bytes(key.encode())
            with self.con:
                name = job_lifecycle.reserve_manual_upload_name(self.con, key, folder, key+".txt")
                self.con.execute("INSERT INTO jobs VALUES(?,?,?,'[]','Complete','','')",
                                 (key, name, "Copy file"))
        with self.assertLogs(level="WARNING"), patch("job_lifecycle.shutil.rmtree", side_effect=OSError("fixture")):
            status, body = self.send("POST", "/api/files/delete",
                                     {"ids": [str(uuid.UUID(uploaded))], "from_disk": True})
        self.assertEqual(status,200)
        self.assertIn("Not all the files could be deleted", body["warning"])
        self.assertEqual([row[0] for row in self.con.execute("SELECT id FROM jobs")],[untouched])
        self.assertEqual([row[0] for row in self.con.execute("SELECT job FROM manual_upload_names")],[untouched])
        self.assertEqual([row[0] for row in self.con.execute("SELECT job FROM retired_job_snapshots")],[uploaded])
        self.assertTrue((self.data / uploaded / "input").is_file())
        self.assertEqual(job_lifecycle.reap(self.con,self.data),set())
        self.assertFalse((self.data / uploaded).exists())
        self.assertEqual((self.data / untouched / "input").read_bytes(),untouched.encode())
        self.assertEqual(self.con.execute("SELECT job FROM retired_job_snapshots").fetchall(),[])

    def test_manual_upload_name_lookup_backfills_and_respects_volume_case(self):
        from datetime import datetime
        from job_lifecycle import reserve_manual_upload_name, setup_manual_upload_names

        with self.con:
            self.con.execute("DROP TABLE manual_upload_names")
            for key, name in (("old1", "Clip.txt"), ("old2", "Clip.txt"), ("local", "Local.txt")):
                self.con.execute("INSERT INTO jobs VALUES(?,?,?,?,'Complete','','')", (key, name, "Copy file", "[]"))
                self.con.execute("""INSERT INTO audit_events(actor,actor_type,action,kind,object_key)
                    VALUES('Local user','user','manually-add','Library file',?)""", (key,))
            self.con.execute("INSERT INTO job_sources(job,path) VALUES('local','/fixture/Local.txt')")
            setup_manual_upload_names(self.con)
        self.assertEqual(self.con.execute("SELECT job FROM manual_upload_names ORDER BY job").fetchall(),
                         [("old1",), ("old2",)])
        with patch("job_lifecycle.datetime") as clock, patch.object(Path, "samefile", return_value=True), self.con:
            clock.now.return_value = datetime(2026, 11, 23, 13, 2, 3)
            self.assertEqual(reserve_manual_upload_name(self.con, "new1", self.data, "clip.txt"), "clip_010203.txt")
            self.assertEqual(reserve_manual_upload_name(self.con, "new2", self.data, "clip.txt"), "clip_010203_010203.txt")
        with patch.object(Path, "samefile", return_value=False), self.con:
            self.assertEqual(reserve_manual_upload_name(self.con, "new3", self.data, "clip.txt"), "clip.txt")
            self.assertEqual(reserve_manual_upload_name(self.con, "new4", self.data, "Local.txt"), "Local.txt")

    def test_files_added_by_url_keep_the_url_and_their_variables(self):
        from libraries import MANUAL_LIBRARY_UID

        flow = self.create_flow()
        source = self.folder / "other.txt"
        source.write_bytes(b"local file")
        url = "https://example.invalid/video?one=1&two=2#clip"
        route = "/api/files"
        request = {"blueprint": flow["uid"], "paths": [url, str(source), url], "variables": {"Fixture": "manual URL"}}
        for bad in ({**request, "paths": [url, "https:///missing-host"]}, {**request, "paths": []},
                    {"paths": [url]}, {**request, "blueprint": str(uuid.uuid4())}, {**request, "variables": []},
                    {**request, "Files": [url]}):
            with self.subTest(bad=bad):
                self.assertEqual(self.send("POST", route, bad)[0], 400)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
        self.assertEqual(self.send("POST", route, request), (204, b""))
        rows = self.files()
        self.assertCountEqual([row["path"] for row in rows], [url, str(source)])
        row = next(row for row in rows if row["path"] == url)
        self.assertEqual(row["library"]["id"], MANUAL_LIBRARY_UID)
        _, detail = self.send("GET", f"{route}/{row['id']}")
        self.assertEqual((detail["path"], detail["relative_path"], detail["variables"]),
                         (url, None, request["variables"]))
        snapshot = self.data / uuid.UUID(row["id"]).hex / "input"
        self.assertEqual(snapshot.read_bytes(), url.encode("utf-8"))
        self.assertEqual(self.send("DELETE", f"{route}/{row['id']}"), (204, b""))
        self.assertFalse(snapshot.exists())
        self.assertEqual(source.read_bytes(), b"local file")

    def test_files_status_edit_keeps_a_running_file_running(self):
        from job_lifecycle import Busy
        import public_files

        active, held = uuid.uuid4(), uuid.uuid4()
        route = "/api/files"
        with self.con:
            self.con.executemany("INSERT INTO jobs(id,name,status) VALUES(?,?,?)",
                                 [(active.hex, "active.txt", "Running"), (held.hex, "held.txt", "Queued")])
            self.con.execute("INSERT INTO reprocess_queue VALUES(?,?,NULL)", (held.hex, time.time() + 300))

        selection = {"ids": [str(active), str(held)]}
        for body in ({**selection, "status": 4}, {**selection, "status": "ProcessingFailed"}, selection,
                     {"status": "failed"}):
            with self.subTest(body=body):
                self.assertEqual(self.send("POST", route + "/status", body)[0], 400)
        self.assertEqual(self.send("POST", route + "/status", {**selection, "status": "failed"}), (204, b""))
        self.assertEqual(dict(self.con.execute("SELECT id,status FROM jobs")),
                         {active.hex: "Running", held.hex: "Failed"})
        self.assertFalse(self.con.execute("SELECT 1 FROM task_runs").fetchone())
        self.assertEqual(self.send("GET", f"{route}/{held}")[1]["status"], "failed")
        with self.assertRaises(Busy):
            public_files.set_status(self.con, "127.0.0.1", [active.hex], 1)

    def test_files_status_marks_gate_claims_without_emitting_processing_tasks(self):
        from app import CLAIM
        from reprocess import agent_uid
        flow = self.create_flow()
        file = self.folder / "source.txt"
        file.write_bytes(b"fixture")
        route = "/api/files"
        self.add_file(flow, file)
        key = self.files()[0]["id"]
        params = (0, time.time(), str(agent_uid("Internal Processing Node")))

        def mark(status):
            self.assertEqual(self.send("POST", route + "/status", {"ids": [key], "status": status}), (204, b""))
            self.assertEqual(self.send("GET", f"{route}/{key}")[1]["status"], status)

        with self.con:
            job = uuid.UUID(key).hex
            owner = uuid.uuid4().hex
            self.con.execute("""INSERT INTO system_tasks(name,enabled,trigger,action,schedule)
                                VALUES('Test task',1,'File process failure','Pause queue','[]')""")
            self.con.execute("INSERT INTO drop_users(id,tokens,modified,last_grant) VALUES(?,5,2,1)",(owner,))
            self.con.execute("INSERT INTO drop_owners VALUES(?,?,3)",(job,owner))
            self.con.execute("INSERT INTO drop_submissions(digest,job) VALUES('receipt',?)",(job,))
        mark("on_hold")
        self.assertIsNone(self.con.execute(CLAIM,params).fetchone())
        mark("failed")
        self.assertFalse(self.con.execute("SELECT 1 FROM task_runs").fetchone())
        self.assertFalse(self.con.execute("SELECT 1 FROM drop_refunds").fetchone())
        self.assertFalse(self.con.execute("SELECT 1 FROM drop_manual_failures").fetchone())
        self.assertEqual(tuple(self.con.execute("SELECT tokens,modified FROM drop_users").fetchone()),(5,2))
        mark("queued")
        self.assertEqual(self.con.execute(CLAIM,params).fetchone()[0],uuid.UUID(key).hex)
        with self.con:
            self.con.execute("UPDATE jobs SET status='Running' WHERE id=?",(job,))
            self.con.execute("UPDATE jobs SET status='Failed' WHERE id=?",(job,))
        self.assertEqual(tuple(self.con.execute("SELECT tokens FROM drop_users").fetchone()),(8,))
        self.assertEqual(tuple(self.con.execute("SELECT job FROM drop_refunds").fetchone()),(job,))


    def test_signed_filedrop_users_share_balances_sessions_and_receipts(self):
        import drop_accounts
        root = "/api/drop-users"
        with self.con:
            self.con.execute("UPDATE drop_policy SET required=1,initial_tokens=5")
            self.assertTrue(drop_accounts.register(self.con, "fixture@gmail.com", "Fixture", "test-pass"))
            session = drop_accounts.login(self.con, "fixture@gmail.com", "test-pass")
        status, users = self.send("GET", root)
        self.assertEqual(status, 200)
        user, = users
        self.assertEqual((user["email"], user["name"], user["tokens"], user["sign_in"]),
                         ("fixture@gmail.com", "Fixture", 5, "password"))
        self.assertNotIn("passwordHash", user)
        uid = user["id"]
        one = f"{root}/{uid}"
        self.assertEqual(self.send("GET", one), (200, user))
        self.assertEqual(self.send("POST", one+"/tokens", {"add": 7}), (200, {"tokens": 12}))
        self.assertEqual(self.send("POST", one+"/tokens", {"add": 0})[0], 400)
        self.assertEqual(self.send("POST", one+"/tokens", {"set": -1})[0], 400)
        self.assertEqual(self.send("POST", one+"/tokens", {"set": 3, "add": 1})[0], 400)
        self.assertEqual(self.send("POST", one+"/tokens", {"set": 3}), (200, {"tokens": 3}))
        self.assertEqual(self.send("PUT", one, {"email": "other@gmail.com"})[0], 400)
        status, updated = self.send("PUT", one, {"tokens": 8})
        self.assertEqual((status, updated["email"], updated["enabled"], updated["tokens"]),
                         (200, "fixture@gmail.com", True, 8))
        self.assertEqual(updated["last_token_grant"], user["last_token_grant"])
        self.assertEqual(drop_accounts.user(self.con, session)["tokens"], 8)
        with self.con:
            drop_accounts.charge(self.con, session, 1, "fixture-receipt")
        self.assertEqual(self.send("POST", one+"/enable"), (204, b""))
        self.assertIsNotNone(drop_accounts.user(self.con, session))
        self.assertEqual(self.send("POST", one+"/disable"), (204, b""))
        self.assertIsNone(drop_accounts.user(self.con, session))
        self.assertFalse(self.send("GET", one)[1]["enabled"])
        self.assertEqual(self.send("PUT", one, {"enabled": True})[1]["enabled"], True)
        self.assertIsNone(drop_accounts.user(self.con, session))
        self.assertEqual(self.send("POST", root+"/delete", {"ids": [uid, "bad"]})[0], 400)
        self.assertEqual(self.send("POST", root+"/delete", {"ids": [uid, uid]}), (204, b""))
        self.assertEqual(self.send("GET", root), (200, []))
        self.assertEqual(self.send("POST", one+"/tokens", {"set": 8})[0], 404)
        self.assertEqual(self.send("GET", one)[0], 404)
        self.assertEqual(self.send("DELETE", one)[0], 404)
        self.assertEqual(self.con.execute("SELECT user FROM drop_owners").fetchone(), (uuid.UUID(uid).hex,))
        self.assertNotIn("test-pass", str(self.con.execute("SELECT changes FROM audit_events").fetchall()))
        import drop_sso
        identity=("google","https://accounts.google.com","fixture-subject","sso@gmail.com","External Fixture")
        with self.con:
            old_uid=drop_sso.account(self.con,*identity)
            self.con.execute("INSERT INTO drop_sso_pictures VALUES(?,?,?)",(old_uid,"image/png",b"fixture"))
        signed_user,=self.send("GET",root)[1]
        self.assertEqual((signed_user["sign_in"],signed_user["sign_in_subject"]),("Google","fixture-subject"))
        self.assertEqual(signed_user["picture"],"data:image/png;base64,Zml4dHVyZQ==")
        self.assertEqual(self.send("DELETE",root+"/"+signed_user["id"]),(204,b""))
        with self.con:
            self.assertFalse(self.con.execute("SELECT 1 FROM drop_sso_pictures WHERE user_id=?",(old_uid,)).fetchone())
            self.assertNotEqual(drop_sso.account(self.con,*identity),old_uid)

    def test_system_pause_gates_both_claim_modes_and_expires(self):
        import agents
        import app
        root = "/api/system/pause"
        with self.con:
            self.con.execute("INSERT INTO jobs VALUES('active','active','','[]','Running','','')")
            self.con.execute("INSERT INTO jobs VALUES('waiting','waiting','','[]','Queued','','')")
        now = time.time()
        self.assertEqual(self.send("GET", root), (200, {"paused": False, "until": None}))
        status, held = self.send("POST", root, {"minutes": 10, "cancel_running": True})
        self.assertEqual(status, 200)
        self.assertTrue(held["paused"])
        expires = self.con.execute("SELECT paused_until FROM settings").fetchone()[0]
        self.assertAlmostEqual(expires-now, 600, delta=2)
        self.assertEqual(self.send("POST", root, {"minutes": 20}), (200, held))
        self.assertEqual(self.send("GET", root), (200, held))
        self.assertEqual(dict(self.con.execute("SELECT id,status FROM jobs")),
                         {"active":"Stopping","waiting":"Queued"})
        with self.con:
            self.con.execute("UPDATE jobs SET status='Cancelled' WHERE id='active'")
        for uid, local in ((agents.local_uid(), True), (str(uuid.uuid4()), False)):
            def claim(stamp):
                return agents.claim(self.con, app.CLAIM, self.data, uid, 0, stamp, local=local)[0]
            self.assertIsNone(claim(expires - 1))
            self.assertEqual(claim(expires)[0], "waiting")
        self.assertEqual(self.send("POST", "/api/system/resume"), (200, {"paused": False, "until": None}))
        self.assertIsNone(self.con.execute("SELECT paused_until FROM settings").fetchone()[0])
        self.assertEqual(self.send("POST", root, {"minutes": "one"})[0], 400)
        self.assertEqual(self.send("POST", root, {"duration": 5})[0], 400)
        self.assertEqual(self.send("POST", root), (200, {"paused": True, "until": None}))
        self.assertEqual(self.send("POST", "/api/system/resume")[1]["paused"], False)
        self.assertIn("available", self.send("GET", "/api/system/update")[1])

    def test_pause_lets_enabled_library_scans_queue_without_releasing_claims(self):
        import agents
        import app
        import libraries
        flow = self.create_flow()
        watch = self.folder / "watch"
        watch.mkdir()
        source = watch / "fixture.txt"
        source.write_bytes(b"watched")
        os.utime(source, (time.time()-30, time.time()-30))
        status, library = self.send("POST", "/api/libraries", {"name": "Paused scan", "path": str(watch), "blueprint": flow["uid"], "enabled": True})
        self.assertEqual(status, 201, library)
        self.assertEqual(self.send("POST", "/api/system/pause", {"minutes": 10})[0], 200)
        with patch.object(app, "DATA", self.data):
            libraries.scan_due(app.db, self.data, Event(), respect_pause=True)
            self.assertIsNone(self.con.execute("SELECT id FROM jobs").fetchone())
            with self.con:
                self.con.execute("UPDATE settings SET scan_when_paused=1")
            libraries.scan_due(app.db, self.data, Event(), respect_pause=True)
        self.assertEqual(self.con.execute("SELECT name,status FROM jobs").fetchone(), ("fixture.txt","Queued"))
        self.assertIsNone(agents.claim(self.con, app.CLAIM, self.data, agents.local_uid(), 0, time.time(), local=True)[0])

    def test_signed_statistics_preserve_typed_buckets_and_clear_by_name(self):
        api = "/api/statistics/"
        for value in ("AAC","HEVC","AAC"):
            self.assertEqual(self.send("POST",api+"counts/Codecs",{"value":value}), (204,b""))
        self.assertEqual(self.send("GET",api+"counts/Codecs"),(200,{"AAC":2,"HEVC":1}))
        self.assertEqual(self.send("GET",api+"counts/codecs"),(200,{}))
        for value in (12,-1,12):
            self.assertEqual(self.send("POST",api+"samples/Count",{"value":value})[0],204)
        self.assertEqual(self.send("POST",api+"samples/Count",{"value":"12"})[0],400)
        self.assertEqual(self.send("POST",api+"counts/Codecs",{"value":3})[0],400)
        self.assertEqual(self.send("GET",api+"samples/Count"),(200,{"12":2,"-1":1}))
        self.assertEqual(self.send("DELETE",api+"counts/Codecs"),(204,b""))
        self.assertEqual(self.send("GET",api+"counts/Codecs"),(200,{}))
        self.assertEqual(self.send("GET",api+"samples/Count"),(200,{"12":2,"-1":1}))
        self.assertEqual(self.send("POST",api+"counts/Count",{"value":"negative"})[0],204)
        self.assertEqual(self.send("GET",api+"samples/Count"),(200,{}))
        self.assertEqual(self.send("DELETE","/api/statistics"),(204,b""))
        self.assertEqual(self.send("GET",api+"counts/Count"),(200,{}))

    def test_storage_counts_all_files_and_sums_only_paired_positive_sizes(self):
        import public_statistics
        from datetime import datetime,timezone

        uid = str(uuid.uuid4())
        with self.con:
            self.con.execute("INSERT INTO libraries(name,path,flow_id,enabled,options) VALUES(?,?,?,?,?)",
                             ("Fixture","/fixture",1,1,json.dumps({"library_uid":uid})))
            for name,status,original,final,finished in (
                ("old","Complete",700,100,"2026-10-19 10:44:59.9999999"),
                ("recent","Complete",800,400,"2026-10-19 10:45:00"),
                ("zero","Complete",1000,0,"2026-11-19 00:00:00"),
                ("pending","Queued",20,None,None)):
                self.con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)",
                                 (name,name,"Flow","[]",status,"",""))
                self.con.execute("INSERT INTO report_library VALUES(?,?,?)",(name,uid,"Old library label"))
                self.con.execute("UPDATE report_jobs SET input_bytes=?,output_bytes=?,finished=? WHERE job=?",
                                 (original,final,finished,name))
        self.assertEqual(self.send("GET","/api/statistics/storage"),(200,[
            dict(library="Fixture",files=4,original_bytes=1500,final_bytes=500)]))
        month=public_statistics.storage(self.con,31,datetime(2026,11,19,10,45,tzinfo=timezone.utc))
        self.assertEqual(month,[dict(library="Fixture",totalFiles=2,originalSize=800,finalSize=400)])
        self.assertEqual(self.send("DELETE","/api/statistics/storage")[0],204)
        self.assertEqual(self.send("GET","/api/statistics/storage"),(200,[]))
        with self.con:
            self.con.execute("UPDATE jobs SET status='Failed' WHERE id='pending'")
        self.assertEqual(self.send("GET","/api/statistics/storage/chart")[1]["files"],[4,4])

    def test_signed_storage_keeps_published_totals_until_the_scheduled_refresh(self):
        import public_statistics

        class BatchCursor:
            def __init__(self, connection):
                self.connection = connection
                self.consuming_parameters = False

            def execute(self, statement, parameters=()):
                if self.consuming_parameters:
                    raise AssertionError("A batch parameter reopened the active provider connection")
                return self.connection.execute(statement, parameters)

            def executemany(self, statement, parameters):
                self.consuming_parameters = True
                try:
                    return self.connection.executemany(statement, parameters)
                finally:
                    self.consuming_parameters = False

        uid = str(uuid.uuid4())
        with self.con:
            self.con.execute("INSERT INTO libraries(name,path,flow_id,enabled,options) VALUES(?,?,?,?,?)",
                             ("Fixture","/fixture",1,1,json.dumps({"library_uid":uid})))
            self.con.execute("INSERT INTO jobs VALUES('old','old','Flow','[]','Complete','','')")
            self.con.execute("INSERT INTO report_library VALUES('old',?,'Fixture')", (uid,))
            self.con.execute("UPDATE report_jobs SET input_bytes=300,output_bytes=100,finished='2000-01-01' WHERE job='old'")
            public_statistics.sync_storage(BatchCursor(self.con), 2_000_000_000)
        path = "/api/statistics/storage"
        expected = [dict(library="Fixture",files=1,original_bytes=300,final_bytes=100)]
        self.assertEqual(self.send("GET", path), (200, expected))
        self.assertEqual(self.send("GET", path+"?period=all"), (200, expected))
        self.assertEqual(self.send("GET", path+"?period=month"), (200, []))
        self.assertEqual(self.send("GET", path+"?period=week")[0], 400)
        self.assertEqual(self.send("GET", path+"?days=31")[0], 400)
        with self.con:
            self.con.execute("DELETE FROM libraries WHERE name='Fixture'")
            self.con.execute("DELETE FROM jobs WHERE id='old'")
            public_statistics.request_storage_sync(self.con, now=2_000_000_030)
            public_statistics.request_storage_sync(self.con, now=2_000_000_032)
        public_statistics.sync_storage_if_due(self.con, 2_000_000_035, 2_000_001_000)
        self.assertEqual(self.send("GET", path), (200, expected))
        public_statistics.sync_storage_if_due(self.con, 2_000_000_037, 2_000_001_000)
        self.assertEqual(self.send("GET", path), (200, []))
        self.assertEqual(self.con.execute("SELECT first_at,due_at FROM api_storage_sync").fetchone(), (None, None))

    def test_signed_workflow_metadata_publishes_raw_dictionaries_after_completion(self):
        import file_properties

        job = uuid.uuid4().hex
        route = "/api/files/" + str(uuid.UUID(job))
        original = {"Title":"Source", "Tree":{"Flag":True}}
        with self.con:
            self.con.execute("INSERT INTO jobs VALUES(?,'Media','Flow','[]','Running','','')", (job,))
            file_properties.access(self.con,job,"set-meta-reference",None,{
                "metaId":"publication-fixture", "metaIdAdditional":"episode",
                "metadata":{"Title":"Catalog entry","Type":1}})
            file_properties.access(self.con, job, "store-workflow-metadata", "", {
                "original":original, "final":None})
        self.assertEqual(self.send("GET", route)[1]["metadata"]["original"], {})
        with self.con:
            self.con.execute("UPDATE jobs SET status='Failed' WHERE id=?", (job,))
        status, result = self.send("GET",route)
        self.assertEqual(status, 200)
        self.assertEqual(result["metadata"]["original"], original)
        self.assertEqual(result["metadata"]["final"], {})
        self.assertEqual(result["media"]["metaId"], "publication-fixture")
        self.assertEqual(self.send("GET","/api/metadata/publication-fixture")[1]["title"],"Catalog entry")
        with self.con:
            self.con.execute("UPDATE jobs SET status='Queued' WHERE id=?", (job,))
        self.assertEqual(self.send("GET", route)[1]["metadata"]["original"], {})
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM file_workflow_metadata").fetchone()[0], 0)

    def test_signed_meta_info_survives_job_removal_and_keeps_exact_reference(self):
        import file_properties
        job = uuid.uuid4().hex
        with self.con:
            self.con.execute("INSERT INTO jobs VALUES(?,'Media','Flow','[]','Queued','','')", (job,))
            file_properties.access(self.con,job,"set-meta-reference",None,{
                "metaId":"fixture-épisode", "metaIdAdditional":"fixture-season",
                "metadata":{"Title":"Episode","Type":1,"EpisodeNumber":3,"Duration":"00:22:00",
                            "Cast":[{"Actor":"A","Role":"Pilot","Photo":None}]}})
        status,file=self.send("GET","/api/files/"+str(uuid.UUID(job)))
        self.assertEqual(status,200)
        self.assertEqual(file["metadata"]["final"]["title"],"Episode")
        self.assertNotIn("Title",file["metadata"]["final"])
        self.assertEqual(file["metadata"]["final"]["cast"],[{"actor":"A","role":"Pilot","photo":None}])
        with self.con:
            self.con.execute("DELETE FROM jobs WHERE id=?",(job,))
        status,data=self.send("GET","/api/metadata/fixture-%C3%A9pisode")
        self.assertEqual(status,200)
        self.assertEqual((data["reference"],data["title"],data["type"],data["episode_number"],data["duration"]),
                         ("fixture-épisode","Episode","show",3,"00:22:00"))
        self.assertIsNone(data["release_date"])
        self.assertEqual(data["cast"],[{"actor":"A","role":"Pilot","photo":None}])
        self.assertEqual(self.send("GET","/api/metadata/fixture-season")[0],404)

    @unittest.skipUnless(shutil.which("node"), "Requires the bundled QuickJS host")
    def test_native_script_job_retains_a_pinned_shared_dependency(self):
        import graph
        import runner
        code, shared = self.script_request("POST", "/api/scripts",{
            "name":"Shared math","type": "shared","code":"export const score = 42;"})
        self.assertEqual(code,201,shared)
        code, script = self.script_request("POST", "/api/scripts",{
            "name":"Scorer","type": "flow","outputs":["Continue"],
            "code":"import {score} from 'Shared/Shared math';\nfunction Script(){vars.set('total', score); return 1;}"})
        self.assertEqual(code,201,script)
        start, evaluate, confirm = [str(uuid.uuid4()) for _ in range(3)]
        def part(uid,kind,category,inputs,model,link=None):
            return dict(Uid=uid,element=kind,Type=category,Inputs=inputs,Outputs=1,settings=model,
                        links=[dict(Input=1,Output=1,target=link)] if link else [])
        code, saved = self.send("PUT","/api/flow",{"Name":"Pinned script","Type":0,"Enabled":True,
            "steps":[part(start,"file.input",0,0,{},evaluate),
                     part(evaluate,"Script:Scorer",9,1,{},confirm),
                     part(confirm,"function.javascript",2,1,{
                        "code":("const observed = score;\nimport {score} from 'Shared/Shared math';\n"
                                "if(vars.get('total')!==42 || observed!==42) return job.fail('Wrong script version'); return 0;"),
                        "outputs":1})]})
        self.assertEqual(code,200,saved)
        key = self.con.execute("SELECT id FROM flows WHERE name='Pinned script'").fetchone()[0]
        _, frozen = graph.snapshot(self.con,key)
        self.assertEqual(self.script_request("POST", "/api/scripts",{
            **shared,"code":"export const score = 99;"})[0],200)
        self.assertEqual(self.script_request("POST", "/api/scripts",{**script,"name":"Renamed scorer"})[0],200)
        self.assertEqual(self.send("GET","/api/flow/"+saved["uid"])[1]["steps"][1]["element"],
                         "Script:Renamed scorer")
        job = self.folder/"input"
        job.write_bytes(b"original")
        runner.run(json.loads(frozen),"sample.txt",self.folder,"sample.txt",lambda *_:None)
        self.assertEqual((self.folder/"output").read_bytes(),b"original")
        with self.assertRaisesRegex(ValueError,"Wrong script version"):
            runner.run(json.loads(graph.snapshot(self.con,key)[1]),"sample.txt",self.folder,"sample.txt",lambda *_:None)

    @unittest.skipUnless(shutil.which("node"), "Requires the bundled QuickJS host")
    def test_named_javascript_binds_saved_types_and_isolated_part_overrides(self):
        import graph
        import interchange
        import runner

        source = """
function Script(Branch, Text, Count, Flag, Choices, Optional) {
    if (Optional !== null || Array.isArray(Choices) || Choices.Length !== 2 ||
        Choices.map(value => value).join(',') !== '{Probe},second') return job.fail('Arguments had the wrong shape');
    if (Branch === 'saved' && Text === 'expanded-ready {Missing}' && Count === '03' && Flag === 'TRUE') return 1;
    if (Branch === 'override' && Text === 'literal-{Probe}' && Count === 0 && Flag === false) return 0;
    return job.fail('Unexpected arguments: ' + JSON.stringify([Branch, Text, Count, Flag]));
}"""
        fields = [{"Name": name, "Type": kind} for name, kind in
                  (("Branch", 0), ("Text", 0), ("Count", 1), ("Flag", 2))]
        fields.extend([{"Name": "Choices", "Type": 4, "Options": ["{Probe}", "second"]},
                       {"Name": "Optional", "Type": 0}])
        status, script = self.script_request("POST", "/api/scripts", {
            "name": "Parameter binding fixture", "type": "flow", "code": source,
            "parameters": fields, "outputs": ["Continue"],
        })
        self.assertEqual(status, 201, script)

        def part(kind, node_type, model, next_id=None):
            return dict(Uid=str(uuid.uuid4()), element=kind, Type=node_type, Inputs=int(node_type != 0),
                        Outputs=1, settings=model, links=[dict(Input=1, Output=1, target=next_id)] if next_id else [])

        model = dict(Text="  expanded-{Probe} {Missing}  ", Count="03", Flag="TRUE", Choices=["{Probe}", "second"])
        second = part("Script:" + script["id"], 9, {**model, "Branch": "saved", "Optional": "saved"})
        first = part("Script:Parameter binding fixture", 9, {**model, "Branch": "saved"}, second["Uid"])
        source_node = part(interchange.INPUT, 0, {}, first["Uid"])
        prefix = second["Uid"] + "."
        status, saved = self.send("PUT", "/api/flow", {
            "Uid": str(uuid.uuid4()), "Name": "JavaScript parameters", "Enabled": True, "Type": 0,
            "steps": [source_node, first, second], "Properties": {"Variables": {
                "Probe": "ready", prefix + "Text": "literal-{Probe}", prefix + "Count": 0,
                prefix + "Flag": False, prefix + "Optional": None,
            }},
        })
        self.assertEqual(status, 200, saved)
        key, = self.con.execute("SELECT id FROM flows WHERE name='JavaScript parameters'").fetchone()
        (self.folder / "input").write_bytes(b"fixture")
        runner.run_with_outcome(
            json.loads(graph.snapshot(self.con, key)[1]), "sample.txt", self.folder, "sample.txt", lambda *_: None,
            library_context={"customVariables": {prefix + "Branch": "override", prefix + "Text": "discarded"}},
        )
        self.assertEqual((self.folder / "output").read_bytes(), b"fixture")

    @unittest.skipUnless(shutil.which("node"), "Requires the bundled QuickJS host")
    def test_named_javascript_scope_is_initialized_before_shared_modules_load(self):
        import graph
        import interchange
        import runner

        status, shared = self.script_request("POST", "/api/scripts", {"name": "Scope fixture", "type": "shared", "code": """
export const loaded = [typeof Probe === 'undefined' ? null : Probe, globalThis.Missing ?? null, String, job.working_file_name];
export function liveProbe() { return globalThis.Probe; }
"""})
        self.assertEqual(status, 201, shared)
        status, barrel = self.script_request("POST", "/api/scripts", {"name": "Scope barrel", "type": "shared", "code": """
// 🎞️ The parser should ignore import('./unavailable.js') in this comment.
export const caption = 'module';
export {loaded as values} from './Scope fixture.js';
export * from './Scope fixture.js';
export * as scope from './Scope fixture.js';
import {liveProbe} from './Scope fixture.js';
export {liveProbe as lateProbe};
"""})
        self.assertEqual(status, 201, barrel)
        status, saved_script = self.script_request("POST", "/api/scripts", {
            "name": "Named scope fixture", "type": "flow", "outputs": ["Continue"],
            "parameters": [{"name": "Probe", "type": "int"}, {"name": "Missing", "type": "string"}, {"name": "String", "type": "string"}],
            "code": """
const initial = globalThis.Probe;
const importedValues = loaded;
import {loaded, values, scope, lateProbe} from './Scope barrel.js';
globalThis.Probe = 19;
const Probe = 23;
function Script(Probe, Missing, String) {
    if (initial !== 17 || lateProbe() !== 19 || Probe !== 23 || Missing !== null || String !== 'bound')
        return job.fail('Unexpected lexical parameter binding');
    if (values !== loaded || scope.loaded !== loaded || importedValues !== loaded)
        return job.fail('Unexpected Shared re-export');
    if (JSON.stringify(loaded) !== '[17,null,"bound","sample.txt"]')
        return job.fail('Unexpected module parameter binding');
    log.info('Initialized the module with its queued arguments');
    return 0;
}
""",
        })
        self.assertEqual(status, 201, saved_script)
        document = interchange.to_native("Scope fixture flow", ["Copy file"])
        document["Enabled"] = True
        part = document["steps"][-1]
        part.update(element="Script:" + saved_script["id"], Type=9, Outputs=1,
                    settings={"Probe": 3, "String": "bound"})
        document["Properties"] = {"Variables": {part["Uid"] + ".Probe": 17}}
        status, saved = self.send("PUT", "/api/flow", document)
        self.assertEqual(status, 200, saved)
        key, = self.con.execute("SELECT id FROM flows WHERE name='Scope fixture flow'").fetchone()
        (self.folder / "input").write_bytes(b"fixture")
        plan = json.loads(graph.snapshot(self.con, key)[1])
        self.assertTrue(plan["scriptBundle"]["extendedImports"])
        self.assertEqual(plan["scriptBundle"]["modules"], {
            "Shared/Scope barrel": barrel["code"], "Shared/Scope fixture": shared["code"],
        })
        messages = []
        runner.run_with_outcome(plan, "sample.txt", self.folder, "sample.txt",
                                lambda *_: None, on_log=lambda _, message: messages.append(message))
        self.assertEqual((self.folder / "output").read_bytes(), b"fixture")
        self.assertIn("Info: Initialized the module with its queued arguments", messages)

        for source in (
            "function Script(){ import {loaded} from 'Shared/Scope barrel'; return 0; }",
            "if (true) import {loaded} from 'Shared/Scope barrel'; function Script(){ return 0; }",
        ):
            status, invalid = self.script_request("POST", "/api/scripts", {
                "name": "Invalid import fixture", "type": "flow", "outputs": ["Continue"],
                "code": source,
            })
            self.assertEqual(status, 400, invalid)

        status, parameterless = self.script_request("POST", "/api/scripts", {
            "name": "Parameterless scope fixture", "type": "flow", "outputs": ["Continue"],
            "code": """
const watched = loaded[3];
import {loaded} from 'Shared/Scope barrel';
function Script() { return watched === 'sample.txt' ? 0 : job.fail('Missing Shared Flow helper'); }
""",
        })
        self.assertEqual(status, 201, parameterless)
        document = interchange.to_native("Parameterless module flow", ["Copy file"])
        document["Enabled"] = True
        document["steps"][-1].update(element="Script:" + parameterless["id"], Type=9, Outputs=1, settings={})
        status, saved = self.send("PUT", "/api/flow", document)
        self.assertEqual(status, 200, saved)
        key, = self.con.execute("SELECT id FROM flows WHERE name='Parameterless module flow'").fetchone()
        runner.run(json.loads(graph.snapshot(self.con, key)[1]), "sample.txt", self.folder, "sample.txt", lambda *_: None)
        self.assertEqual((self.folder / "output").read_bytes(), b"fixture")

    @unittest.skipUnless(shutil.which("node"), "Requires the bundled QuickJS host")
    def test_dynamic_shared_import_uses_queued_revision_and_drains_callbacks(self):
        import graph
        import interchange
        import runner
        import task_scripts

        status, leaf = self.script_request("POST", "/api/scripts", {
            "name": "Dynamic fixture", "type": "shared", "code": "export const version = 17;",
        })
        self.assertEqual(status, 201, leaf)
        status, loader = self.script_request("POST", "/api/scripts", {
            "name": "Dynamic importer", "type": "shared",
            "code": "export const load = name => import('./' + name + '.js');",
        })
        self.assertEqual(status, 201, loader)
        status, script = self.script_request("POST", "/api/scripts", {
            "name": "Dynamic scope fixture", "type": "flow", "outputs": ["Continue"],
            "code": """
function Script() {
    import('./Dynamic importer.js').then(module => module.load('Dynamic fixture')).then(module => {
        vars.set("DynamicVersion", module.version);
        log.info('Loaded revision ' + module.version);
    });
    import('./Missing when queued.js').catch(() => {
        vars.set("DynamicMissing", true);
        log.info('Missing queued import');
    });
    return 1;
}
""",
        })
        self.assertEqual(status, 201, script)
        document = interchange.to_native("Dynamic import flow", ["Copy file"])
        document["Enabled"] = True
        step = document["steps"][1]
        following = str(uuid.uuid4())
        step.update(element="Script:" + script["id"], Type=9, Outputs=1, settings={},
                    links=[{"Input": 1, "Output": 1, "target": following}])
        document["steps"].append(dict(Uid=following, element="function.javascript",
            Type=2, Inputs=1, Outputs=1, links=[], settings={"outputs": 1, "code": """
if (vars.get("DynamicVersion") !== 17 || vars.get("DynamicMissing") !== true)
    return job.fail('The queued dynamic import changed');
return 0;
"""}))
        status, saved = self.send("PUT", "/api/flow", document)
        self.assertEqual(status, 200, saved)
        key, = self.con.execute("SELECT id FROM flows WHERE name='Dynamic import flow'").fetchone()
        plan = json.loads(graph.snapshot(self.con, key)[1])
        self.assertTrue(plan["scriptBundle"]["dynamicImports"])
        self.assertEqual(plan["scriptBundle"]["modules"], {
            "Shared/Dynamic fixture": leaf["code"], "Shared/Dynamic importer": loader["code"],
        })
        status, changed = self.script_request("POST", "/api/scripts", {**leaf, "code": "export const version = 23;"})
        self.assertEqual(status, 200, changed)
        status, created = self.script_request("POST", "/api/scripts", {
            "name": "Missing when queued", "type": "shared", "code": "export const available = true;",
        })
        self.assertEqual(status, 201, created)
        (self.folder / "input").write_bytes(b"dynamic fixture")
        messages = []
        runner.run_with_outcome(plan, "sample.txt", self.folder, "sample.txt", lambda *_: None,
                                on_log=lambda _, message: messages.append(message))
        self.assertEqual((self.folder / "output").read_bytes(), b"dynamic fixture")
        self.assertIn("Info: Loaded revision 17", messages)
        self.assertIn("Info: Missing queued import", messages)

        result = task_scripts.run_engine(
            "return import('./Dynamic fixture.js').then(module => log.info(module.version));",
            mode="FlowScript", modules=plan["scriptBundle"]["modules"], dynamic_imports=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["log"], ["INFO 17"])
        self.assertIn("Promise results are unsupported", result["error"])

    @unittest.skipUnless(os.name == "posix", "Requires Bash")
    def test_saved_shell_script_pins_its_source_and_checks_worker_trust(self):
        from unittest.mock import patch
        import graph
        import interchange
        import native_shell
        import runner

        original_code = 'printf "%s\\n" "{Probe}"\nJob_SetWorkingFile "$PWD/selected.txt"\nexit 2'
        status, script = self.script_request("POST", "/api/scripts", {
            "name": "Named Shell", "type": "flow", "language": "shell", "code": original_code + "\n",
            "parameters": [{"name": "Probe", "type": "string"}],
            "outputs": ["First", "Second"],
        })
        self.assertEqual(status, 201, script)
        self.assertEqual(script["code"], original_code)
        status, exported = self.send("GET", "/api/scripts/" + script["id"] + "/export")
        self.assertEqual(status, 200, exported)
        status, imported = self.send("POST", "/api/scripts/import",
                                     {"filename": "Named Shell.sh", "type": "flow", "source": exported.decode()})
        self.assertEqual(status, 201, imported)
        for field in ("code", "parameters", "outputs", "language"):
            self.assertEqual(imported[field], script[field])
        start, evaluate, error = [str(uuid.uuid4()) for _ in range(3)]
        document = {"Uid": str(uuid.uuid4()), "Name": "Named Shell flow", "Type": 0, "Enabled": True,
                    "steps": [
                        {"Uid": start, "element": interchange.INPUT, "Type": 0, "Inputs": 0, "Outputs": 1,
                         "settings": {}, "links": [{"Input": 1, "Output": 1, "target": evaluate}]},
                        {"Uid": evaluate, "element": "Script:" + script["id"], "Type": 9, "Inputs": 1,
                         "Outputs": 2, "settings": {"Probe": "MODEL"},
                         "links": [{"Input": 1, "Output": 1, "target": error}]},
                        {"Uid": error, "element": interchange.FAIL, "Type": 3, "Inputs": 1, "Outputs": 0,
                         "settings": {"reason": "Wrong branch"}, "links": []},
                    ]}
        status, saved = self.send("PUT", "/api/flow", document)
        self.assertEqual(status, 200, saved)
        flow = self.con.execute("SELECT id FROM flows WHERE name=?", (document["Name"],)).fetchone()[0]
        trust = self.folder / "trusted"
        trust.mkdir()
        installed = trust / (native_shell.digest(original_code) + ".sh")
        with patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=str(trust)):
            queued = json.loads(graph.snapshot(self.con, flow)[1])
            installed.write_text(original_code)
            new_code = "exit 1"
            status, updated = self.script_request("POST", "/api/scripts", {**script, "name": "Updated Shell", "code": new_code + "\n"})
            self.assertEqual(status, 200, updated)
            self.assertEqual(updated["code"], new_code)
            (trust / (native_shell.digest(new_code) + ".sh")).write_text(new_code)
            latest = json.loads(graph.snapshot(self.con, flow)[1])

            workspace = self.folder / "job"
            workspace.mkdir()
            (workspace / "input").write_bytes(b"original")
            (workspace / "selected.txt").write_bytes(b"selected")
            messages = []
            outcome = runner.run_with_outcome(
                queued, "Original.txt", workspace, "Original.txt", lambda *_: None,
                library_context={"globalVariables": {"Probe": "GLOBAL"}},
                on_log=lambda _, message: messages.append(message))
            self.assertEqual(outcome.name, "selected.txt")
            self.assertIn("Info: GLOBAL", messages)
            self.assertEqual((workspace / "output").read_bytes(), b"selected")
            self.assertEqual((workspace / "input").read_bytes(), b"original")
            with self.assertRaisesRegex(ValueError, "Wrong branch"):
                runner.run(latest, "Original.txt", workspace, "Original.txt", lambda *_: None)
            installed.unlink()
            with self.assertRaisesRegex(ValueError, "operator-installed copy"):
                runner.run(queued, "Original.txt", workspace, "Original.txt", lambda *_: None)

    @unittest.skipUnless(shutil.which("node"), "Requires the bundled QuickJS host")
    def test_signed_processed_task_gets_the_current_file_details(self):
        import tasks

        script_code = """
const file = vars.get("LibraryFile");
return typeof file.Uid === 'object' &&
       file.Uid.ToString('N').length === 32 &&
       vars.get("Library.Uid").ToString() === file.LibraryUid.ToString() &&
       vars.get("Library.Name") === 'Manually Added' &&
       vars.get("Library.Path") === null && vars.get("Library.Flow") === null &&
       vars.get("Library.Enabled") === false && vars.get("Library.Folders") === false &&
       vars.get("Library.ScanInterval") === 0 &&
       file.OriginalSize === 44 && file.FinalSize === 44 &&
       typeof file.ProcessingStarted === 'object' &&
       vars.get("OutputPath") === file.OutputPath;
"""
        status, script = self.script_request("POST","/api/scripts",{
            "name":"Processed task details", "type": "system", "code":script_code,
        })
        self.assertEqual(status,201)
        status, task = self.send("POST","/api/tasks",{
            "name":"File detail task", "trigger": "file_processed", "enabled":True, "script":script["id"],
        })
        self.assertEqual(status,201)
        job = uuid.uuid4().hex
        folder = self.data / job
        folder.mkdir()
        (folder / "input").write_bytes(b"x"*44)
        (folder / "output").write_bytes(b"x"*44)
        with self.con:
            self.con.execute(
                "INSERT INTO jobs VALUES(?,'fixture.txt','Copy','[]','Running','','')", (job,)
            )
            self.con.execute(
                "UPDATE report_jobs SET input_bytes=44,output_bytes=44 WHERE job=?", (job,)
            )
            self.con.execute("UPDATE jobs SET status='Complete' WHERE id=?", (job,))
        tasks.tick(self.con,data=self.data)
        history = self.send("GET","/api/tasks/"+task["id"])[1]["runs"]
        self.assertEqual(len(history),1)
        self.assertTrue(history[0]["success"],history)
        self.assertEqual(history[0]["result"],1)

    def test_signed_processed_task_library_filter_distinguishes_manual_and_watched_files(self):
        import libraries
        import tasks

        watched = str(uuid.uuid4())
        with self.con:
            watched_key = self.con.execute("""INSERT INTO libraries(name,path,flow_id,options,enabled)
                VALUES('Watched task library',?,1,?,0) RETURNING id""",
                (str(self.data), json.dumps({"library_uid":watched}))).fetchone()[0]
        pause = next(uid for uid,action in tasks.BUILTIN_SCRIPTS.items() if action == "Pause queue")
        ids = {}
        for name, library in (("Unfiltered",None),("Watched",watched),("Manual",libraries.MANUAL_LIBRARY_UID)):
            model = {"name":name,"trigger":"file_processed","enabled":True,"script":pause}
            if library is not None:
                model["libraries"] = [library]
            status, task = self.send("POST", "/api/tasks", model)
            self.assertEqual(status,201,task)
            self.assertEqual(task["libraries"], [library] if library else [])
            ids[name] = task["id"]
        for label, library in (("Manual",None),("Watched",watched)):
            job = uuid.uuid4().hex
            with self.con:
                self.con.execute("INSERT INTO jobs VALUES(?,?,'Copy','[]','Running','','')", (job,label + ".txt"))
                if library is not None:
                    self.con.execute("INSERT INTO library_queue(job_id,library_id,library_uid) VALUES(?,?,?)",
                                     (job,watched_key,library))
                self.con.execute("UPDATE jobs SET status='Complete' WHERE id=?", (job,))
            tasks.tick(self.con, data=self.data)
            actual = {name:len(self.send("GET", "/api/tasks/" + uid)[1]["runs"])
                      for name,uid in ids.items()}
            self.assertEqual(actual, {"Unfiltered":1,"Manual":1,"Watched":0} if label == "Manual"
                             else {"Unfiltered":2,"Manual":1,"Watched":1})

    def test_signed_task_schedules_round_trip_inactive_values_and_preserve_active_slots(self):
        from datetime import datetime
        import tasks

        script = next(uid for uid, action in tasks.BUILTIN_SCRIPTS.items() if action == "Pause queue")
        base = {"name": "Task schedule", "enabled": True, "script": script}
        status, task = self.send("POST", "/api/tasks", base)
        self.assertEqual(status, 201, task)
        self.assertEqual((task["schedule"], task["trigger"], task["last_run"], task["runs"]), (None, "schedule", None, []))
        route = "/api/tasks/" + task["id"]
        half_past = "00" + "1" + "0" * 669
        for bad in ("", "x1", "0" * 673, 7):
            with self.subTest(bad=bad):
                self.assertEqual(self.send("PUT", route, {"schedule": bad})[0], 400)
        for bad in ({"trigger": 1}, {"trigger": "FileAdded"}, {"enabled": "yes"}, {"libraries": [{"Uid": "x"}]},
                    {"Name": "x"}, {"script": str(uuid.uuid4())}):
            with self.subTest(bad=bad):
                self.assertEqual(self.send("PUT", route, bad)[0], 400)
        self.assertEqual(self.send("POST", "/api/tasks", {"name": "No script"})[0], 400)
        status, saved = self.send("PUT", route, {"schedule": half_past})
        self.assertEqual((status, saved["schedule"], saved["name"], saved["enabled"]),
                         (200, half_past, "Task schedule", True))
        self.assertEqual(self.send("GET", route), (200, saved))
        self.assertEqual(self.send("GET", "/api/tasks/by-name/task%20schedule"), (200, saved))
        self.assertEqual(self.send("POST", route + "/enable"), (200, saved))
        sunday = datetime(2026, 11, 15, 0, 30).astimezone()
        self.assertFalse(tasks.tick(self.con, sunday.replace(minute=15)))
        self.assertTrue(tasks.tick(self.con, sunday))
        self.assertFalse(tasks.tick(self.con, sunday.replace(minute=45)))
        status, saved = self.send("PUT", route, {"schedule": None})
        self.assertEqual((status, saved["schedule"]), (200, None))
        self.assertFalse(tasks.tick(self.con, sunday.replace(hour=1)))
        status, saved = self.send("PUT", route, {"trigger": "file_added", "name": "Renamed"})
        self.assertEqual((status, saved["trigger"], saved["name"], saved["script"]), (200, "file_added", "Renamed", script))
        self.assertEqual(self.send("POST", route + "/disable")[1]["enabled"], False)
        missing = "/api/tasks/" + str(uuid.uuid4())
        for method, path in (("GET", missing), ("PUT", missing), ("DELETE", missing), ("POST", missing + "/run"),
                             ("POST", missing + "/enable"), ("GET", "/api/tasks/by-name/none")):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.send(method, path, {} if method == "PUT" else None)[0], 404)
        self.assertEqual(self.send("POST", "/api/tasks/delete", {"ids": [task["id"]]}), (204, b""))
        self.assertEqual(self.send("GET", route)[0], 404)

    @unittest.skipUnless(shutil.which("node"), "Requires the bundled QuickJS host")
    def test_signed_task_manual_javascript_and_history(self):
        code, script = self.script_request("POST", "/api/scripts",{
            "type": "system", "language": "javascript", "name":"Task logic",
            "code":"log.info(vars.get('Example')); return {queue: Noctiflux.GetStatus().queued};"})
        self.assertEqual(code,201,script)
        self.assertEqual(self.send("POST","/api/variables",{"name":"Example","value":"fixture"})[0],201)
        code, task = self.send("POST","/api/tasks",{"name":"Script task","trigger": "file_processed",
                                                  "enabled":False,"script":script["id"]})
        self.assertEqual(code,201,task)
        self.assertEqual(self.send("GET","/api/tasks/by-name/script%20task"),(200,task))
        code, run = self.send("POST","/api/tasks/"+task["id"]+"/run")
        self.assertEqual(code,200,run)
        self.assertTrue(run["success"],run)
        self.assertEqual(run["log"].splitlines(), [
            f"[INFO] Shared Directory for scripts: {self.data / 'shared-scripts'}",
            "[INFO] fixture",
        ])
        self.assertIs(run["result"], True)
        history = self.send("GET","/api/tasks/"+task["id"])[1]["runs"]
        self.assertEqual(history,[{**run, "result":1}])
        self.assertIs(type(history[0]["result"]),int)
        self.assertEqual(self.send("DELETE", "/api/scripts/"+script["id"])[0],409)
        self.assertEqual(self.send("POST","/api/tasks/"+task["id"]+"/enable")[1]["enabled"],True)
        self.assertEqual(self.send("DELETE","/api/tasks/"+task["id"]),(204,b""))
        self.assertEqual(self.send("GET","/api/tasks/"+task["id"])[0],404)
        self.assertEqual(self.send("DELETE", "/api/scripts/"+script["id"])[0],204)

    @unittest.skipUnless(shutil.which("node"), "Requires the bundled QuickJS host")
    def test_system_task_notifications_survive_failure_and_run_for_events(self):
        from contextlib import closing
        import tasks

        def db():
            return sqlite3.connect(self.data / "queue.sqlite", timeout=5)

        code = """if (typeof Notification.Critical !== 'undefined') throw Error('critical exposed');
if (typeof __noctifluxNotificationRequest !== 'undefined') throw Error('bridge exposed');
if (Notification.Info('Task started') !== null) throw Error('wrong return');
Notification.Success('Update copied', 'source data');
Notification.Warning('Check files', '   ');
Notification.Error('Missing clip', 23);
Notification.Info('   ');
throw Error('late task failure');"""
        status, script = self.send("POST", "/api/scripts", {"name": "Notify", "type": "system", "code": code})
        self.assertEqual(status, 201)
        status, task = self.send("POST", "/api/tasks", {"name": "Notify on add", "trigger": "file_added",
                                 "enabled": True, "script": script["id"]})
        self.assertEqual(status, 201)
        status, outcome = self.send("POST", "/api/tasks/"+task["id"]+"/run", db=db)
        self.assertEqual(status, 200)
        self.assertFalse(outcome["success"])
        self.assertIn("[WARN] Notification not sent, no title given", outcome["log"])
        self.assertIn("[ERRR] Failed executing script: late task failure", outcome["log"])
        expected = [("Information", "Task started", None), ("Success", "Update copied", "source data"),
                    ("Warning", "Check files", None), ("Error", "Missing clip", "23")]
        with closing(db()) as readback:
            def records():
                return readback.execute("SELECT severity,title,message FROM notifications ORDER BY id").fetchall()

            self.assertEqual(records(), expected)
            with self.con:
                self.con.execute("INSERT INTO jobs(id,name,status) VALUES('notification-fixture','media.txt','Queued')")
            tasks.tick(self.con, data=self.data, db=db)
            self.assertEqual(records(), expected * 2)
        status, saved = self.send("GET", "/api/tasks/"+task["id"])
        self.assertEqual(status, 200)
        self.assertEqual(len(saved["runs"]), 2)

    @unittest.skipUnless(shutil.which("node"), "Requires the bundled QuickJS host")
    def test_signed_task_scalar_results_keep_int32_and_history_types(self):
        fixtures = (
            ("2.75", 2), ("-2.75", -2), ("2147483648", 2147483647),
            ("-2147483649", -2147483648), ("Infinity", 2147483647),
            ("NaN", 0), ("false", False),
        )
        status, script = self.script_request("POST", "/api/scripts", {
            "name":"Task scalar result", "type": "system", "code":"return 0;",
        })
        self.assertEqual(status,201)
        status, task = self.send("POST", "/api/tasks", {
            "name":"Task scalar fixture", "trigger": "schedule", "enabled":False, "script":script["id"],
        })
        self.assertEqual(status,201)
        for expression, expected in fixtures:
            with self.subTest(expression=expression):
                status, _ = self.script_request("POST", "/api/scripts", {
                    **script, "code":f"return {expression};",
                })
                self.assertEqual(status,200)
                status, run = self.send("POST", "/api/tasks/"+task["id"]+"/run")
                self.assertEqual(status,200)
                self.assertIs(type(run["result"]),type(expected))
                self.assertEqual(run["result"],expected)
                self.assertIs(run["success"],expected is not False)
                self.assertEqual(run["log"].splitlines()[-1],f"[INFO] Script result: {expected}")
                history = self.send("GET", "/api/tasks/"+task["id"])[1]["runs"]
                self.assertIs(type(history[-1]["result"]),int)
                self.assertEqual(history[-1]["result"],int(expected))

    @unittest.skipUnless(shutil.which("node"), "Requires the bundled QuickJS host")
    def test_signed_system_task_import_callbacks_and_returned_promise(self):
        status, leaf = self.script_request("POST", "/api/scripts", {
            "name": "System test module", "type": "shared", "code": "export const version = 17;",
        })
        self.assertEqual(status, 201, leaf)
        source = """
const initial = version;
import {version} from './System test module.js';
return import('./System test module.js').then(module => {
    log.info('Task read ' + initial + ' and ' + module.version);
    return false;
});
"""
        status, script = self.script_request("POST", "/api/scripts", {
            "name": "System module task", "type": "system", "code": source,
        })
        self.assertEqual(status, 201, script)
        status, task = self.send("POST", "/api/tasks", {
            "name": "System module fixture", "trigger": "file_processed", "enabled": False, "script": script["id"],
        })
        self.assertEqual(status, 201, task)
        for version in (17, 23):
            if version == 23:
                status, updated = self.script_request("POST", "/api/scripts", {
                    **leaf, "code": "export const version = 23;",
                })
                self.assertEqual(status, 200, updated)
            status, result = self.send("POST", "/api/tasks/"+task["id"]+"/run")
            self.assertEqual(status, 200, result)
            self.assertTrue(result["success"], result)
            self.assertIs(result["result"], True)
            self.assertEqual(result["log"].splitlines()[1:], [f"[INFO] Task read {version} and {version}"])
        history = self.send("GET", "/api/tasks/" + task["id"])[1]["runs"]
        self.assertCountEqual([row["log"].splitlines()[-1] for row in history],
                              ["[INFO] Task read 23 and 23", "[INFO] Task read 17 and 17"])
        status, updated = self.script_request("POST", "/api/scripts", {
            **script, "code": "Promise.resolve(23).then(value => log.info(value)); return false;",
        })
        self.assertEqual(status, 200, updated)
        status, result = self.send("POST", "/api/tasks/"+task["id"]+"/run")
        self.assertEqual(status, 200, result)
        self.assertFalse(result["success"])
        self.assertIs(result["result"], False)
        self.assertEqual(result["log"].splitlines()[1:], ["[INFO] 23", "[INFO] Script result: False"])

    def test_signed_resources_share_repository_history_and_hide_deleted_rows(self):
        import repository
        resource = base64.b64encode(bytes(range(256))).decode()
        with self.con:
            key = repository.save(self.con, dict(
                action="publish", kind="resource", name="Legacy config", expected=0,
                filename="custom.ini", digest=hashlib.sha256(b"legacy").hexdigest(),
                contents=base64.b64encode(b"legacy").decode()))
        code, records = self.send("GET", "/api/resources")
        self.assertEqual(code, 200)
        self.assertNotIn("data", records[0])
        self.assertEqual(records[0]["mime_type"], "application/ini")
        uid = records[0]["id"]
        route = "/api/resources/" + uid
        self.assertEqual(self.send("GET", route)[1]["data"], "bGVnYWN5")
        self.assertEqual(self.send("GET", route + "/content"), (200, b"legacy"))
        code, saved = self.send("PUT", route, {"name": "Updated", "mime_type": "text/plain", "data": resource})
        self.assertEqual(code, 200, saved)
        self.assertEqual(saved["id"], uid)
        self.assertEqual(saved["created"], records[0]["created"])
        self.assertEqual(saved["data"], resource)
        self.assertEqual(saved["used_by"], [])
        self.assertEqual(self.send("GET", "/api/resources/by-name/UPDATED"), (200,saved))
        self.assertEqual(self.send("PUT", route, {"mime_type": "text/x-ini"})[1]["data"], resource)
        self.assertEqual(repository.version_record(self.con,key,1)[-1], b"legacy")
        self.assertEqual(self.send("POST", "/api/resources", {"name": "../evil", "data": resource})[0], 400)
        self.assertEqual(self.send("POST", "/api/resources", {"Name": "x", "data": resource})[0], 400)
        self.assertEqual(self.send("POST", "/api/resources/delete", {"ids": [uid,"bad"]})[0], 400)
        self.assertEqual(self.send("GET", "/api/resources/bad")[0], 400)
        self.assertEqual(self.send("DELETE", route), (204,b""))
        self.assertEqual(self.send("GET",route)[0], 404)
        self.assertEqual(self.send("DELETE",route)[0], 404)
        self.assertEqual(self.send("GET","/api/resources/by-name/Updated")[0], 404)
        self.assertEqual(repository.snapshot(self.con), [])
        with self.assertRaisesRegex(ValueError,"unavailable"):
            repository.version_record(self.con,key,1)
        code, again = self.send("POST","/api/resources", {"name":"Updated", "data":resource})
        self.assertEqual(code, 201, again)
        self.assertNotEqual(repository.snapshot(self.con)[0]["id"], key)
        self.assertEqual(self.send("POST", "/api/resources/delete", {"ids": [again["id"]]}), (204,b""))
        self.assertEqual(self.send("GET", "/api/resources"), (200, []))

    def test_signed_agent_profiles_control_polling_claims(self):
        from app import CLAIM
        import agents
        flow = self.create_flow()
        sample = self.folder/"fixture.txt"
        sample.write_bytes(b"agent workload")
        self.send("POST","/api/files",{"blueprint": flow["uid"], "paths": [str(sample)]})
        high = self.send("POST","/api/workers/register",{"address":"priority"})[1]
        low = self.send("POST","/api/workers/register",{"address":"general"})[1]
        status, same = self.send("POST","/api/workers/register",{"address":"PRIORITY"})
        self.assertEqual(status,200)
        self.assertEqual(same["id"],high["id"])
        now = time.time()
        with self.con:
            for key,model in (("priority",high),("general",low)):
                agents.observe(self.con,key,model["id"],{"capacity":1},now)
        self.assertEqual(self.send("PUT","/api/workers/"+high["id"],{"priority":1,"runners":1})[0],200)
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            row,_ = agents.claim(self.con,CLAIM,self.data,low["id"],-1,now)
            self.assertIsNone(row)
            row,_ = agents.claim(self.con,CLAIM,self.data,high["id"],-1,now)
            self.assertEqual(row[1],sample.name)
        self.assertEqual(self.send("POST","/api/workers/"+high["id"]+"/disable")[1]["status"],"disabled")
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            row,_ = agents.claim(self.con,CLAIM,self.data,low["id"],-1,now)
            self.assertEqual(row[1],sample.name)
            row,_ = agents.claim(self.con,CLAIM,self.data,high["id"],-1,now)
            self.assertIsNone(row)
        self.assertEqual(self.send("DELETE","/api/workers/"+high["id"]),(204,b""))
        with self.con:
            self.assertIsNone(agents.observe(self.con,"priority",high["id"],{},now))
        self.assertEqual(self.send("GET","/api/workers/"+high["id"])[0],404)
        self.assertEqual(self.send("DELETE","/api/workers/"+high["id"])[0],404)
        self.assertEqual(self.send("POST","/api/workers/delete",{"ids":[agents.local_uid()]})[0],400)
        self.assertEqual([(item["built_in"],item["id"]) for item in self.send("GET","/api/workers")[1]],
                         [(True,agents.local_uid()),(False,low["id"])])

    def test_agent_schedule_uses_sunday_first_and_worker_offset(self):
        import agents
        from datetime import datetime, timezone
        schedule = {"schedule":"1"+"0"*671}
        saturday = datetime(2026,11,21,23,5,tzinfo=timezone.utc).timestamp()
        self.assertFalse(agents.active_at(schedule,saturday,0))
        self.assertTrue(agents.active_at(schedule,saturday,60))
        self.assertFalse(agents.active_at(schedule,saturday,75))

    def test_agent_media_filters_and_weighted_capacity(self):
        from app import CLAIM
        import agents
        from libraries import MANUAL_LIBRARY_UID

        self.assertEqual(self.send("PUT", "/api/libraries/" + MANUAL_LIBRARY_UID, {"max_runners": 0})[0], 200)
        high = self.send("POST","/api/workers/register",{"address":"weighted"})[1]["id"]
        low = self.send("POST","/api/workers/register",{"address":"general"})[1]["id"]
        status,saved = self.send("PUT","/api/workers/"+high,{"priority":5,"runners":3,
            "video":{"codecs":["h264"],"resolutions":["720p"]},"costs":{"720p":2,"audio":9},"max_file_mb":1})
        self.assertEqual(status,200,saved)
        self.assertEqual((saved["video"],saved["costs"]["720p"],saved["costs"]["audio"],saved["costs"]["4k"]),
                         ({"codecs":["h264"],"resolutions":["720p"]},2,9,0))
        for bad in ({"video":{"resolutions":[2]}},{"costs":{"8k":1}},{"Priority":5},{"processing_order":2}):
            with self.subTest(bad=bad):
                self.assertEqual(self.send("PUT","/api/workers/"+high,bad)[0],400)
        now = time.time()

        def add(key,n,codec=None):
            self.con.execute("INSERT INTO jobs VALUES(?,?,?,?,'Queued','','')",(key,key+".mkv","Flow","[]"))
            streams = [{"kind":"video","codec":codec,"width":1280,"height":720}] if codec else [{"kind":"audio"}]
            self.con.execute("UPDATE report_jobs SET input_bytes=?,input_media=? WHERE job=?",
                             (n,json.dumps({"streams":streams}),key))

        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            agents.observe(self.con,"weighted",high,{"capacity":3},now)
            agents.observe(self.con,"general",low,{"capacity":2},now)
            add("large",1_000_001,"h264")
            add("other",1_000_000,"hevc")
            add("first",1_000_000,"h264")
            add("second",1_000_000,"h264")
            row,_ = agents.claim(self.con,CLAIM,self.data,high,-1,now)
            self.assertEqual(row[0],"first")
            self.con.execute("UPDATE jobs SET status='Running' WHERE id='first'")
            self.con.execute("INSERT INTO leases VALUES('first','lease',?,'weighted')",(now+30,))
            self.assertEqual(agents.active_weight(self.con,high,now,False,agents.profile(self.con,high)),2)
            self.assertIsNone(agents.claim(self.con,CLAIM,self.data,high,-1,now)[0])
            self.con.execute("UPDATE jobs SET status='Complete' WHERE id IN ('large','other')")
            row,_ = agents.claim(self.con,CLAIM,self.data,low,-1,now)
            self.assertEqual(row[0],"second")
        self.assertEqual(agents.runner_weight(saved,".mp3",None),1)

    def test_agent_pre_execution_handoff_and_stale_receipts(self):
        import agent_preflight
        import agents
        from app import CLAIM

        high = self.send("POST","/api/workers/register",{"address":"checked"})[1]["id"]
        low = self.send("POST","/api/workers/register",{"address":"backup"})[1]["id"]
        document = self.script_request("POST", "/api/scripts",{"name":"Check load","type": "system",
            "code":"log.info('busy'); return false;"})[1]
        script = document["id"]
        status, saved = self.send("PUT","/api/workers/"+high,{"priority":10,"pre_run_script":script})
        self.assertEqual(status,200,saved)
        self.assertEqual(saved["pre_run_script"],script)
        usage = self.send("GET", "/api/scripts/"+script)[1]["used_by"]
        self.assertEqual([(item["id"], item["kind"]) for item in usage],[(high, "worker")])
        self.assertEqual(self.send("DELETE", "/api/scripts/"+script)[0],409)

        now = time.time()
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            self.con.execute("INSERT INTO jobs VALUES('queued','file.txt','Flow','[]','Queued','','')")
            agents.observe(self.con,"checked",high,{"capacity":1},now)
            agents.observe(self.con,"backup",low,{"capacity":1},now)
            self.assertIsNone(agents.claim(self.con,CLAIM,self.data,high,-1,now)[0])
            agents.observe(self.con,"checked",high,{"preflight":True},now)
            row,profile = agents.claim(self.con,CLAIM,self.data,high,-1,now)
            check = agent_preflight.prepare(self.con,row[0],high,"checked",profile,now)
            self.assertIsNone(agents.claim(self.con,CLAIM,self.data,low,-1,now)[0])
            self.assertEqual(self.con.execute("SELECT status FROM jobs").fetchone(),("Queued",))
        refused = agent_preflight.evaluate(check)
        self.assertEqual(refused,{"approved":False,"detail":"INFO busy"})
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            self.assertIsNone(agent_preflight.finish(self.con,high,"different-worker",profile,check["token"],refused))
            self.assertIsNone(agent_preflight.finish(self.con,high,"checked",profile,check["token"],refused))
            self.assertIsNone(agents.claim(self.con,CLAIM,self.data,high,-1,time.time())[0])
            self.assertEqual(agents.claim(self.con,CLAIM,self.data,low,-1,time.time())[0][0],"queued")

        self.assertEqual(self.script_request("POST", "/api/scripts",{"id":script,"name":"Check load","type": "system","code":"return 1;"})[0],200)
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            row,profile = agents.claim(self.con,CLAIM,self.data,high,-1,time.time())
            check = agent_preflight.prepare(self.con,row[0],high,"checked",profile,time.time())
        approved = agent_preflight.evaluate(check)
        self.assertTrue(approved["approved"])
        for code, expected in (("return 0;",True),("return 2;",True),("return NaN;",True),("return null;",True),
                               ("import { ready } from 'Shared/load';\nreturn ready;",True)):
            with self.subTest(code=code):
                probe = {**check,"code":code,"modules":{"Shared/load":"export const ready = 1;"}}
                self.assertEqual(agent_preflight.evaluate(probe)["approved"],expected)
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            self.con.execute("UPDATE report_jobs SET attempt=attempt+1 WHERE job='queued'")
            self.assertIsNone(agent_preflight.finish(self.con,high,"checked",profile,check["token"],approved))
            row,profile = agents.claim(self.con,CLAIM,self.data,high,-1,time.time())
            check = agent_preflight.prepare(self.con,row[0],high,"checked",profile,time.time())
        self.assertEqual(self.send("PUT","/api/workers/"+high,{"pre_run_script":None})[0],200)
        with self.con:
            self.assertIsNone(agent_preflight.finish(self.con,high,"checked",agents.profile(self.con,high),check["token"],approved))
        self.assertEqual(self.send("DELETE", "/api/scripts/"+script)[0],204)

    @unittest.skipUnless(shutil.which("node"), "Requires the bundled QuickJS host")
    def test_preflight_notification_is_bound_to_the_current_agent_reservation(self):
        import agent_preflight
        import agents
        import remote

        _, script = self.script_request("POST", "/api/scripts", {
            "name":"Job notification check","type": "system","code":"return true;",
        })
        other = str(uuid.uuid4())
        status, created = self.send("POST","/api/workers",
            {"address":"notify-worker","name":"notify-worker","pre_run_script":script["id"]})
        self.assertEqual(status,201,created)
        worker = created["id"]
        now = time.time()
        with self.con:
            self.con.execute("INSERT INTO jobs VALUES('waiting','media.txt','Flow','[]','Queued','','')")
            agents.observe(self.con,"notify-worker",worker,{"preflight":True},now)
            agents.observe(self.con,"other-worker",other,{"preflight":True},now)
            profile = agents.profile(self.con,worker)
            check = agent_preflight.prepare(self.con,"waiting",worker,"notify-worker",profile,now)
        self.assertTrue(check["notificationAccess"])

        def deliver(node, bearer):
            request = Request()
            request.path = "/node/preflight-notification"
            body = b'{"title":"Before claim","message":null,"severity":2}'
            request.rfile = BytesIO(body)
            request.headers = {"Authorization":f"Bearer {bearer}", "X-Node":node,
                               "X-Preflight-Token":check["token"],"Content-Length":str(len(body))}
            request.send_error = lambda status, message=None: (status,message)
            return remote.handle(request,self.con,self.data,None)

        with patch.dict(os.environ, {"NOCTIFLUX_NODE_TOKEN":"notify-fixture"}):
            self.assertEqual(deliver("notify-worker","wrong-token")[0],403)
            self.assertEqual(deliver("other-worker","notify-fixture")[0],409)
            self.assertEqual(deliver("notify-worker","notify-fixture"),(200,None))
            self.assertEqual(self.con.execute("SELECT status FROM jobs").fetchone(),("Queued",))
            with self.con:
                self.assertEqual(agent_preflight.finish(self.con,worker,"notify-worker",profile,check["token"],
                    {"approved":True,"detail":""}),"waiting")
            self.assertEqual(deliver("notify-worker","notify-fixture")[0],409)
        self.assertEqual(self.con.execute("SELECT title,severity FROM notifications").fetchall(),
                         [("Before claim","Warning")])

    @unittest.skipUnless(shutil.which("node"), "Requires the bundled QuickJS host")
    def test_shared_edits_invalidate_agent_check_reservations(self):
        import agent_preflight
        import agents
        from app import CLAIM

        status, leaf = self.script_request("POST", "/api/scripts", {
            "name": "Eligibility module", "type": "shared", "code": "export const revision = 17;",
        })
        self.assertEqual(status, 201, leaf)
        status, loader = self.script_request("POST", "/api/scripts", {
            "name": "Eligibility loader", "type": "shared",
            "code": "export const read = name => import('./' + name + '.js');",
        })
        self.assertEqual(status, 201, loader)
        status, script = self.script_request("POST", "/api/scripts", {
            "name": "Module gate", "type": "system",
            "code": """
import {read} from 'Shared/Eligibility loader';
return read('Eligibility module').then(module => {
    log.info('Agent read revision ' + module.revision);
    return false;
});
""",
        })
        self.assertEqual(status, 201, script)
        agent = self.send("POST","/api/workers/register",{"address":"module-gate"})[1]["id"]
        status, profile = self.send("PUT", "/api/workers/" + agent, {"pre_run_script": script["id"]})
        self.assertEqual(status, 200, profile)
        with self.con:
            self.con.execute("INSERT INTO jobs VALUES('queued','file.txt','Flow','[]','Queued','','')")
            agents.observe(self.con, "module-gate", agent, {"preflight": True}, time.time())
            self.assertIsNone(agents.claim(self.con, CLAIM, self.data, agent, -1, time.time())[0])
            agents.observe(self.con, "module-gate", agent, {
                "preflight": True, agent_preflight.SYSTEM_MODULE_CAPABILITY: True,
            }, time.time())
            row, profile = agents.claim(self.con, CLAIM, self.data, agent, -1, time.time())
            pending = agent_preflight.prepare(self.con, row[0], agent, "module-gate", profile, time.time())
        status, edited = self.script_request("POST", "/api/scripts", {**leaf, "code": "export const revision = 23;"})
        self.assertEqual(status, 200, edited)
        stale = agent_preflight.evaluate(pending)
        self.assertEqual(stale, {"approved": True, "detail": "INFO Agent read revision 17"})
        with self.con:
            self.assertIsNone(agent_preflight.finish(self.con, agent, "module-gate", profile, pending["token"], stale))
            fresh = agent_preflight.prepare(self.con, row[0], agent, "module-gate", profile, time.time())
        verdict = agent_preflight.evaluate(fresh)
        self.assertEqual(verdict, {"approved": True, "detail": "INFO Agent read revision 23"})
        with self.con:
            self.assertEqual(agent_preflight.finish(self.con, agent, "module-gate", profile, fresh["token"], verdict),
                             "queued")
            self.assertIsNone(agent_preflight.finish(self.con, agent, "module-gate", profile, fresh["token"], verdict))

    def test_signed_native_system_script_admission_and_older_workers(self):
        import agent_preflight
        import agents
        from app import CLAIM

        lang, filename, source = ("shell","gate.sh","echo worker-ready\nexit 1\n") if os.name!="nt" else ("batch","gate.bat","echo worker-ready\nexit /b 1\n")
        status, script = self.send("POST", "/api/scripts/import", {"filename": filename, "type": "system", "source": source})
        self.assertEqual(status,201,script)
        self.assertEqual((script["language"],script["code"]),(lang,source))
        exported = self.send("GET", "/api/scripts/"+script["id"]+"/export")
        header = "/**\n * @name " + script["name"] + "\n */\n"
        self.assertEqual(exported, (200, (header + source).encode()))
        status, imported = self.send("POST", "/api/scripts/import",
                                     {"filename": filename, "type": "system", "source": exported[1].decode()})
        self.assertEqual(status, 201, imported)
        self.assertEqual((imported["language"], imported["code"]), (lang, source))
        self.assertEqual(self.script_request("POST", "/api/scripts",{"name":"Wrong type","type": "shared","language":lang,"code":source})[0],400)
        agent = self.send("POST","/api/workers/register",{"address":"native-check"})[1]["id"]
        self.assertEqual(self.send("PUT","/api/workers/"+agent,{"pre_run_script":script["id"]})[0],200)
        now = time.time()
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            self.con.execute("INSERT INTO jobs VALUES('queued','file.txt','Flow','[]','Queued','','')")
            agents.observe(self.con,"native-check",agent,{"capacity":1,"preflight":True},now)
            self.assertIsNone(agents.claim(self.con,CLAIM,self.data,agent,-1,now)[0])
            agents.observe(self.con,"native-check",agent,{"nativeChecks":True},now)
            row, profile = agents.claim(self.con,CLAIM,self.data,agent,-1,now)
            check = agent_preflight.prepare(self.con,row[0],agent,"native-check",profile,now)
        self.assertEqual(check["language"],1 if lang=="shell" else 2)
        verdict = agent_preflight.evaluate(check)
        self.assertTrue(verdict["approved"],verdict)
        self.assertIn("worker-ready",verdict["detail"])

    def test_agent_workspace_settings_and_deferral(self):
        import agents
        import agent_preflight
        from app import CLAIM

        high = self.send("POST","/api/workers/register",{"address":"workspace"})[1]["id"]
        backup = self.send("POST","/api/workers/register",{"address":"fallback"})[1]["id"]
        invalid = self.folder/"not-a-directory"
        invalid.write_text("owned fixture")
        status, saved = self.send("PUT","/api/workers/"+high,{"priority":10,"temp_path":str(invalid),
            "permissions":{"files":"0640","folders":750,"keep_owner":True,"keep_permissions":False}})
        self.assertEqual(status,200,saved)
        self.assertEqual((saved["temp_path"],saved["permissions"]),
                         (str(invalid),{"files":640,"folders":750,"keep_owner":True,"keep_permissions":False}))
        self.assertEqual(self.send("PUT","/api/workers/"+high,{"permissions":{"files":888}})[0],400)
        now = time.time()
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            self.con.execute("INSERT INTO jobs VALUES('queued','file.txt','Flow','[]','Queued','','')")
            agents.observe(self.con,"workspace",high,{"capacity":1,"preflight":True},now)
            agents.observe(self.con,"fallback",backup,{"capacity":1},now)
            self.assertIsNone(agents.claim(self.con,CLAIM,self.data,high,-1,now)[0])
            agents.observe(self.con,"workspace",high,{"workspace":True},now)
            row,profile = agents.claim(self.con,CLAIM,self.data,high,-1,now)
            check = agent_preflight.prepare(self.con,row[0],high,"workspace",profile,now)
        result = agent_preflight.evaluate(check)
        self.assertIn("temporary directory",result["detail"])
        self.assertFalse(result["approved"])
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            self.assertIsNone(agent_preflight.finish(self.con,high,"workspace",profile,check["token"],result))
            self.assertEqual(agents.claim(self.con,CLAIM,self.data,backup,-1,time.time())[0][0],"queued")
        self.assertEqual(invalid.read_text(),"owned fixture")

        root = self.folder/"missing"/"scratch"
        self.assertEqual(self.send("PUT","/api/workers/"+high,{"temp_path":str(root)})[0],200)
        with self.con:
            self.con.execute("BEGIN IMMEDIATE")
            row,profile = agents.claim(self.con,CLAIM,self.data,high,-1,time.time())
            check = agent_preflight.prepare(self.con,row[0],high,"workspace",profile,time.time())
        self.assertTrue(agent_preflight.evaluate(check)["approved"])
        self.assertEqual(list(root.iterdir()),[])
