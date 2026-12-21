import json
import hashlib
import hmac
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import app
import audit_log
import auth
import console_permissions


class AuditHistory(unittest.TestCase):

    def test_dates_order_audit_pages_with_stable_numeric_cursors(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.execute("CREATE TABLE audit(stamp TEXT,user TEXT,action TEXT)")
            audit_log.setup(con)
            fixtures = [(index * 9 % 19, index) for index in range(1, 124)]
            for day, index in fixtures:
                con.execute("INSERT INTO audit_events(id,stamp,action,kind) VALUES(?,?,'Updated','Agent')",
                            (index, f"2001-08-{day+1:02} 00:00:00"))
            expected = [index for _, index in sorted(fixtures, reverse=True)]
            params = {"type": ["Agent"]}
            actual = []
            for count in (50, 50, 23):
                page = audit_log.query(con, params)
                ids = [row["id"] for row in page["events"]]
                self.assertEqual(len(ids), count)
                self.assertEqual(page["next"], ids[-1] if count == 50 else None)
                params["before"] = [str(page["next"])]
                actual.extend(ids)
            self.assertEqual(actual, expected)
            filtered = audit_log.query(con, {"from": ["2001-08-05"], "until": ["2001-08-07"]})
            self.assertEqual([row["id"] for row in filtered["events"]],
                             [index for day, index in sorted(fixtures, reverse=True) if day in (4, 5)])

    def test_historical_sanitization_migration_and_stable_ids(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.execute("CREATE TABLE audit(stamp TEXT DEFAULT CURRENT_TIMESTAMP,user TEXT,action TEXT)")
            con.execute("INSERT INTO audit(user,action) VALUES('operator','/flows unsafe-token=secret')")
            audit_log.setup(con)
            first=audit_log.query(con,{})["events"]
            self.assertEqual(first[0]["action"],"Flow request")
            self.assertIsNone(first[0]["uid"])
            audit_log.setup(con)
            self.assertEqual(first,audit_log.query(con,{})["events"])
            con.execute("INSERT INTO audit(user,action) VALUES('operator','Authorization: private')")
            self.assertEqual(audit_log.query(con,{})["events"][0]["action"],"Historical activity")
            audit_log.observe_plugins(con,{"Plugin · Example":(["/bin/true","secret-key"],".txt")})
            audit_log.observe_plugins(con,{"Plugin · Example":(["/bin/true","rotated-key"],".txt")})
            audit_log.observe_plugins(con,{})
            events=audit_log.query(con,{"type":["Plugin"]})["events"]
            self.assertEqual([r["action"] for r in events],["Removed","Configuration observed","Discovered"])
            self.assertEqual(len({r["uid"] for r in events}),1)
            self.assertNotIn("secret-key",repr(con.execute("SELECT * FROM audit_events").fetchall()))

    def test_authenticated_http_mutations_filters_secret_redaction_and_permissions(self):
        self.serve_audit_fixture(self.exercise_http)

    @unittest.skipUnless(shutil.which("node"), "Requires the JavaScript syntax checker")
    def test_task_and_script_changes_share_audits_across_desk_and_signed_api(self):
        self.serve_audit_fixture(self.exercise_task_and_script_history)

    @unittest.skipUnless(shutil.which("node"), "Requires the JavaScript task host")
    def test_task_run_history_is_bounded_and_respects_script_permissions(self):
        self.serve_audit_fixture(self.exercise_run_history)

    def serve_audit_fixture(self, exercise):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ,{"PATH":os.environ.get("PATH",os.defpath)},clear=True), patch.object(app,"DATA",Path(folder)/"data"):
            app.setup()
            server=ThreadingHTTPServer(("127.0.0.1",0),app.Handler)
            with patch.object(app,"PORT",server.server_port):
                t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
                try:exercise(server.server_port)
                finally:server.shutdown();server.server_close();t.join()

    def exercise_run_history(self, port):
        def req(path, data=None, session=None):
            body = json.dumps(data).encode() if data is not None else None
            headers = {"Content-Type": "application/json"}
            if session:
                headers["Cookie"] = "hf_session=" + session
            request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, headers=headers)
            with urllib.request.urlopen(request, timeout=10) as response:
                return json.load(response)

        script = req("/system-scripts", {"name": "Run fixture source", "type": 1,
                                         "code": "log.info('private script output'); return true;"})
        req("/tasks", {"name": "Run fixture task", "trigger": "File added", "action": "Run script", "script": script["uid"]})
        task = req("/api")["tasks"]["definitions"][0]
        endpoint = "/tasks/history/" + str(task["id"])
        self.assertEqual(req(endpoint), {"name": task["name"], "runs": []})
        with closing(app.db()) as con, con:
            for index in range(13):
                stamp = f"2020-01-{index+1:02}T00:00:00Z"
                run = {"runAt": stamp, "log": f"private log {index}", "returnValue": index, "success": True}
                con.execute("""INSERT INTO task_runs(task,name,action,cause,run_at,queued,finished,status,detail,result)
                    VALUES(?,?,'Run script','Manual',?,?,?,'Complete',?,?)""",
                    (task["id"],task["name"],stamp,stamp,stamp,run["log"],json.dumps(run)))
            for person, role in (("owner","admin"), ("scheduler",console_permissions.role_for_mask(console_permissions.FLAGS["Tasks"])),
                                 ("observer",console_permissions.role_for_mask(console_permissions.FLAGS["Files"]))):
                auth.account(con, person, "fixture local password 821", role)
                con.execute("INSERT INTO sessions VALUES(?,?,?)", (auth.digest(person), person, time.time()+60))
        full = req(endpoint, session="owner")["runs"]
        self.assertEqual([run["returnValue"] for run in full], list(range(12,2,-1)))
        self.assertEqual([run["log"] for run in full], [f"private log {index}" for index in range(12,2,-1)])
        restricted = req(endpoint, session="scheduler")["runs"]
        self.assertEqual(restricted, [{**run, "log": ""} for run in full])
        with self.assertRaises(urllib.error.HTTPError) as denied:
            req(endpoint, session="observer")
        self.assertEqual(denied.exception.code, 403)
        denied.exception.close()
        run = req("/tasks", {"id": task["id"], "run": True}, session="scheduler")
        self.assertTrue(run["success"])
        self.assertEqual(run["log"], "")
        latest, *_ = req(endpoint, session="owner")["runs"]
        self.assertIn("private script output", latest["log"])

    def exercise_task_and_script_history(self, port, *, language=0):
        token = b"fixture-task-audit-token"
        original_code = "return 'fixture-code-before';" if language==0 else "echo fixture-code-before"
        edited_code = "return 'fixture-code-after';" if language==0 else "echo fixture-code-after"

        def request(path, data=None, *, method=None, signed=False):
            headers = {"Content-Type": "application/json"}
            method = method or ("POST" if data is not None else "GET")
            body = json.dumps(data).encode() if data is not None else None
            if signed:
                stamp, nonce = str(int(time.time())), uuid.uuid4().hex
                digest = hashlib.sha256(body).hexdigest() if body is not None else ""
                message = ":".join((method, path.partition("?")[0], stamp, nonce, digest))
                signature = hmac.new(token, message.encode(), hashlib.sha256).hexdigest()
                headers.update({"X-Timestamp": stamp, "X-Nonce": nonce, "X-Signature": signature})
            request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, headers=headers, method=method)
            with urllib.request.urlopen(request, timeout=10) as result:
                payload = result.read()
                return json.loads(payload) if payload else None

        def changes(event, field, route, operation):
            detail = request(f"/audit/events/{event['id']}")
            self.assertEqual(detail["parameters"], {"route": route, "operation": operation})
            self.assertEqual(detail["ip"], "127.0.0.1")
            self.assertEqual([change["field"] for change in detail["changes"]], [field])
            return detail["changes"][0]

        with patch.dict(os.environ, NOCTIFLUX_API_TOKEN=token.decode()):
            base = {"type": 1, "language": language, "code": original_code}
            first = request("/system-scripts", {**base, "name": "Private first script"})
            second_model = {**base, "name": "Private second script"}
            second = request("/system-scripts", second_model)
            script_model = {**second_model, "uid": second["uid"], "code": edited_code}
            request("/api/scripts/" + second["uid"], {"code": edited_code}, method="PUT", signed=True)
            request("/api/scripts/" + second["uid"], {"code": edited_code}, method="PUT", signed=True)
            request("/system-scripts", {**script_model, "description": "Private description"})
            script_path = "/audit/events?type=Script&object=" + second["uid"]
            script_events = request(script_path)["events"]
            self.assertEqual([row["action"] for row in script_events], ["Updated", "Updated", "Created"])
            self.assertEqual({row["uid"] for row in script_events}, {second["uid"]})
            self.assertEqual(changes(script_events[0], "description", "/system-scripts", "save"),
                             {"field": "description", "before": None, "after": "[redacted]"})
            self.assertEqual(changes(script_events[1], "code", "/api/scripts", "save"),
                             {"field": "code", "before": "[redacted]", "after": "[redacted]"})

            watch = app.DATA.parent / "watch"
            watch.mkdir()
            flow = request("/api")["flows"][0]["id"]
            request("/libraries", {"name": "Private watch folder", "path": str(watch), "enabled": False, "flow": flow})
            lib_uid = request("/api")["libraries"][0]["library_uid"]
            name = "Private task fixture"
            request("/tasks", {"name": name, "trigger": "File processed", "action": "Run script", "script": first["uid"]})
            task = request("/api")["tasks"]["definitions"][0]
            task_path = "/audit/events?type=Task&object=" + str(task["id"])
            task_route = "/api/tasks/" + task["uid"]
            request(task_route, {"enabled": True, "script": second["uid"]}, method="PUT", signed=True)
            request(task_route, {"libraries": [lib_uid]}, method="PUT", signed=True)
            request(task_route, {"libraries": [lib_uid]}, method="PUT", signed=True)
            request(task_route + "/disable", method="POST", signed=True)
            request(task_route + "/disable", method="POST", signed=True)
            task_events = request(task_path)["events"]
            self.assertEqual([row["action"] for row in task_events], ["Updated", "Updated", "Updated", "Created"])
            self.assertEqual(changes(task_events[0], "enabled", "/api/tasks", "disable"),
                             {"field": "enabled", "before": True, "after": False})
            for event, field in zip(task_events[1:3], ("library_filter", "script")):
                self.assertEqual(changes(event, field, "/api/tasks", "save"),
                                 {"field": field, "before": "[redacted]", "after": "[redacted]"})
            if language == 0:
                run = request(task_route + "/run", method="POST", signed=True)
                self.assertTrue(run["success"])
                self.assertEqual(request(task_path)["events"], task_events)
            else:
                request("/tasks", {"name": "Paused for fixture", "trigger": "File added", "action": "Pause queue"})
                builtin = next(row for row in request("/api")["tasks"]["definitions"] if row["name"] == "Paused for fixture")
                run = request("/api/tasks/" + builtin["uid"] + "/run", method="POST", signed=True)
                self.assertTrue(run["success"])
                self.assertEqual(request(task_path)["events"], task_events)
            with self.assertRaises(urllib.error.HTTPError) as used:
                request("/api/scripts/" + second["uid"], method="DELETE", signed=True)
            self.assertEqual(used.exception.code, 409)
            used.exception.close()
            self.assertEqual(request(script_path)["events"], script_events)
            request(task_route, method="DELETE", signed=True)
            request("/api/scripts/" + second["uid"], method="DELETE", signed=True)
            self.assertEqual(request(script_path)["events"][0]["action"], "Removed")
            history = request("/audit/events?uid=" + task_events[0]["uid"])["events"]
            self.assertEqual([row["action"] for row in history],
                             ["Deleted", "Updated", "Updated", "Updated", "Created"])
            with closing(app.db()) as con:
                raw = repr(con.execute("SELECT * FROM audit_events").fetchall())
            for secret in (lib_uid, "fixture-code-after", "Private description", "Private second script"):
                with self.subTest(secret=secret):
                    self.assertNotIn(secret, raw)
            details = [request(f"/audit/events/{event['id']}") for event in history]
            self.assertNotIn(first["uid"], json.dumps(details))
            self.assertNotIn(second["uid"], json.dumps(details))

    def exercise_http(self,port):
        def req(path,obj=None,cookie=None,headers=None,method=None):
            hdr={"Content-Type":"application/json",**(headers or {})}
            if cookie:hdr["Cookie"]="hf_session="+cookie
            request=urllib.request.Request(f"http://127.0.0.1:{port}"+path,data=json.dumps(obj).encode() if obj is not None else None,headers=hdr,method=method)
            with urllib.request.urlopen(request,timeout=8) as result:
                data=result.read()
                return json.loads(data) if data else None
        req("/flows",{"name":"Secret title seed","steps":["Copy file"]})
        key=next(f["id"] for f in req("/api")["flows"] if f["name"]=="Secret title seed")
        req("/flows",{"name":"Confidential rename","steps":["Gzip compress"],"id":key,"version":0})
        flow_page="/audit/events?type=Flow&object="+str(key)+"&actor=local"
        events=req(flow_page)["events"]
        self.assertEqual([e["action"] for e in events],["Updated","Created"])
        self.assertEqual(len({e["uid"] for e in events}),1)
        detail=req("/audit/events/"+str(events[0]["id"]))
        self.assertEqual(detail["ip"],"127.0.0.1")
        self.assertEqual(detail["operator_type"],"User")
        self.assertEqual(detail["revision"],1)
        self.assertEqual(detail["parameters"],{"route":"/flows"})
        self.assertEqual({c["field"] for c in detail["changes"]},{"name","steps"})
        self.assertNotIn("Confidential",json.dumps(detail))
        self.assertNotIn("Secret title",json.dumps(detail))
        with self.assertRaises(urllib.error.HTTPError) as stale:
            req("/flows",{"name":"Bad","id":key,"version":0,"steps":["Copy file"]})
        stale.exception.close()
        self.assertEqual(len(req(flow_page)["events"]),2)
        connection = {"service":"Plex","server_url":"https://private.fixture","access_token":"private-token","mapping":[]}
        req("/media-connections",connection)
        connection["ignore_certificate_errors"] = True
        req("/media-connections",connection)
        req("/media-connections",connection)
        req("/media-connections",{"service":"Plex","reset":True})
        history = req("/audit/events?type=Media%20connection")["events"]
        self.assertEqual([row["action"] for row in history],["Deleted","Updated","Created"])
        self.assertEqual(len({row["uid"] for row in history}),1)
        for row in history:
            detail = req("/audit/events/"+str(row["id"]))
            self.assertNotIn("private",json.dumps(detail))
            if row["action"] == "Updated":
                self.assertEqual(detail["changes"],[{"field":"config.ignore_certificate_errors","before":False,"after":True}])
        schedule = dict(recipient="private@example.invalid",frequency="weekly",day=2,time="10:30",report_type="codecs")
        req("/report-schedules",schedule)
        saved = req("/api")["reportSchedules"][0]
        schedule.update(id=saved["id"],recipient="changed@example.invalid",direction="input")
        req("/report-schedules",schedule)
        edited, = req("/api")["reportSchedules"]
        self.assertEqual((edited["id"],edited["due"]),(saved["id"],saved["due"]))
        self.assertEqual(edited["recipient"],schedule["recipient"])
        req("/report-schedules",{**schedule,"frequency":"monthly","day":27,"time":"22:15"})
        edited, = req("/api")["reportSchedules"]
        self.assertNotEqual(edited["due"],saved["due"])
        req("/report-schedules",{"action":"delete","id":edited["id"]})
        changes = req("/audit/events?type=Scheduled%20report")["events"]
        self.assertEqual([e["action"] for e in changes],["Deleted","Updated","Updated","Created"])
        self.assertEqual(len({e["uid"] for e in changes}),1)
        detail=req("/audit/events/"+str(changes[2]["id"]))
        self.assertNotIn("@example.invalid",json.dumps(detail))
        self.assertEqual({c["field"] for c in detail["changes"]},{"recipient","direction"})
        relay = dict(HOST="private-relay", PORT="587", SECURITY="starttls", USERNAME="private-user",
                     PASSWORD="private-one", FROM="private@example.invalid", FROM_NAME="Private Sender")
        req("/smtp-settings",relay)
        req("/smtp-settings",{**relay,"PASSWORD":"private-two"})
        req("/smtp-settings",{**relay,"PASSWORD":"private-two"})
        req("/smtp-settings",{"reset":True})
        relay_events=req("/audit/events?type=Email%20settings")["events"]
        self.assertEqual([row["action"] for row in relay_events],["Deleted","Updated","Created"])
        self.assertEqual(len({row["uid"] for row in relay_events}),1)
        for row in relay_events:
            detail=req("/audit/events/"+str(row["id"]))
            self.assertNotIn("private",json.dumps(detail).lower())
            if row["action"]=="Updated":
                self.assertEqual(detail["changes"],[{"field":"config.PASSWORD","before":"[redacted]","after":"[redacted]"}])
        with patch.object(app.native_email,"send_configured",return_value=1):
            req("/smtp-settings",{**relay,"action":"test"})
        tested = req("/audit/events?type=Email%20settings&action=Test%20email%20sent")["events"]
        self.assertEqual(len(tested),1)
        self.assertEqual(req("/audit/events/"+str(tested[0]["id"]))["changes"],[])
        service_history = "/audit/events?type=Media%20connection&object=Plex"
        self.assertEqual(req(service_history)["events"],history)
        req("/media-connections",connection)
        req("/media-connections",{**connection,"service":"Emby"})
        recreated = req(service_history)["events"]
        self.assertEqual(recreated[1:],history)
        self.assertEqual(recreated[0]["action"],"Created")
        self.assertNotEqual(recreated[0]["uid"],history[0]["uid"])
        self.assertEqual(req("/audit/events?uid="+history[0]["uid"])["events"],history)
        watch=app.DATA.parent/"watch";watch.mkdir()
        req("/libraries",{"name":"watch","path":str(watch),"enabled":False,"flow":key})
        lib=req("/api")["libraries"][0]
        req("/libraries",{"name":"changed-lib","id":lib["id"],"path":lib["path"],"enabled":True,"flow":key})
        e=req("/audit/events?type=Library&action=Updated")["events"][0]
        changes=req("/audit/events/"+str(e["id"]))["changes"]
        self.assertIn({"field":"enabled","before":False,"after":True},changes)
        hook={"name":"private-title","route":"private-route","code":"private-code","description":"private-note"}
        saved=req("/webhooks",hook)
        rotated=req("/webhooks",{"id":saved["id"],"action":"rotate"})
        rotated_detail=req("/audit/events/"+str(req("/audit/events?type=Webhook")["events"][0]["id"]))
        self.assertEqual(rotated_detail["parameters"]["operation"],"rotate")
        self.assertEqual(rotated_detail["changes"],[{"field":"secret","before":"[redacted]","after":"[redacted]"}])
        old_uid=rotated_detail["uid"]
        req("/webhooks",{"id":saved["id"],"action":"delete"})
        key2=req("/webhooks",{**hook,"route":"different-route"})["id"]
        self.assertEqual(key2,saved["id"])
        self.assertNotEqual(req("/audit/events?type=Webhook&object="+str(key2))["events"][0]["uid"],old_uid)
        historic=req("/audit/events?uid="+old_uid)["events"]
        self.assertEqual([e["action"] for e in historic],["Deleted","Updated","Created"])
        self.assertEqual(req("/audit/events?until=1990-01-01")["events"],[])
        req("/tasks",{"name":"private-task","trigger":"File added","action":"Pause queue","enabled":True})
        self.assertEqual(req("/audit/events?type=Task")["events"][0]["action"],"Created")
        with patch.dict(os.environ,NOCTIFLUX_NODE_TOKEN="node-secret"):
            req("/node/claim",{},headers={"Authorization":"Bearer node-secret","X-Node":"worker"})
            req("/node/claim",{},headers={"Authorization":"Bearer node-secret","X-Node":"worker"})
        self.assertEqual(len(req("/audit/events?type=Agent")["events"]),1)
        uid=next(node["uid"] for node in req("/api")["nodes"] if node["name"]=="worker")
        with closing(app.db()) as con,con:
            # Records created by earlier builds addressed the same transport name.
            audit_log.observed(con,"Agent",audit_log.named_key("worker"),"Registered","legacy receipt")
            con.execute("""INSERT INTO audit_events(actor,actor_type,ip,action,kind,object_key)
                           VALUES('Signed API','api','127.0.0.1','Saved','Agent',?)""",(uid,))
        settings={"uid":uid,"name":"Rename stays private","tempPath":"/fixture/private-temp","priority":2,"flowRunners":3}
        req("/agent-settings",settings)
        req("/agent-settings",settings)

        def signed(method,path,data=None):
            stamp,nonce=str(int(time.time())),uuid.uuid4().hex
            digest=hashlib.sha256(json.dumps(data).encode()).hexdigest() if data is not None else ""
            message=":".join((method,path.partition("?")[0],stamp,nonce,digest))
            signature=hmac.new(b"local-audit-fixture-token",message.encode(),hashlib.sha256).hexdigest()
            return req(path,data,headers={"X-Timestamp":stamp,"X-Nonce":nonce,"X-Signature":signature},method=method)

        with patch.dict(os.environ,NOCTIFLUX_API_TOKEN="local-audit-fixture-token"):
            other=signed("POST","/api/workers/register",{"address":"separate-agent"})
            self.assertNotEqual(other["id"],uid)
            signed("POST","/api/workers/"+uid+"/disable")
            signed("POST","/api/workers/"+uid+"/disable")
            signed("DELETE","/api/workers/"+uid)
        agent_events=req("/audit/events?type=Agent&object="+uid)["events"]
        self.assertEqual([row["action"] for row in agent_events],["Removed","Updated","Updated","Saved","Registered","Registered"])
        self.assertEqual({row["uid"] for row in agent_events if row["object_key"]==uid},{uid,None})
        self.assertEqual(req("/audit/events?type=Agent&uid="+uid)["events"],agent_events)
        disabled=req("/audit/events/"+str(agent_events[1]["id"]))
        self.assertEqual(disabled["changes"],[{"field":"enabled","before":True,"after":False}])
        self.assertEqual(disabled["parameters"],{"route":"/api/workers","operation":"disable"})
        change=req("/audit/events/"+str(agent_events[2]["id"]))
        self.assertIn({"field":"priority","before":0,"after":2},change["changes"])
        self.assertIn({"field":"flowRunners","before":1,"after":3},change["changes"])
        self.assertIn({"field":"tempPath","before":None,"after":"[redacted]"},change["changes"])
        self.assertNotIn("private-temp",json.dumps(change))
        self.assertNotIn("Rename stays private",json.dumps(change))
        with closing(app.db()) as con,con:
            raw=repr(con.execute("SELECT * FROM audit_events").fetchall())
            for secret in [hook["name"],hook["route"],hook["code"],hook["description"],saved["credential"],rotated["credential"],"node-secret","Confidential rename"]:
                self.assertNotIn(secret,raw)
            auth.account(con,"viewer","test passphrase viewer 123","viewer")
            con.execute("INSERT INTO sessions VALUES(?,?,?)",(auth.digest("viewer-session"),"viewer",time.time()+60))
        for path in ["/audit","/audit/events","/audit/events/"+str(events[0]["id"])]:
            with self.assertRaises(urllib.error.HTTPError) as blocked:
                req(path,cookie="viewer-session")
            self.assertEqual(blocked.exception.code,403)
            blocked.exception.close()
