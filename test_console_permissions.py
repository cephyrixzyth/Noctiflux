from contextlib import closing
import hashlib
import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import agents
import app
import auth
import console_permissions as permissions
import public_agents
import public_api
import repository


class ConsolePermissionsTests(unittest.TestCase):
    def test_granular_accounts_are_scoped_at_http_and_snapshot_boundaries(self):
        checks = {
            "Files": ("/job-status/missing", 404), "Flows": ("/blueprints/elements", 200),
            "Agents": ("/agent-settings", 200), "Log": ("/events/missing", 200), "Plugins": ("/console-plugins", 200),
            "Scripts": ("/system-scripts/missing", 404), "Variables": ("/console-catalog/variable", 200),
            "Revisions": ("/console-revision-flows", 200), "Webhooks": ("/webhooks", 200),
            "DockerMods": ("/docker-mods", 200), "Reports": ("/api/reports/elements", 200),
            "Tags": ("/console-catalog/tag", 200),
        }
        password = "permission fixture password"
        agent_uid = "25aabc2b-e406-48b3-8580-d1918a2069c4"
        with TemporaryDirectory() as temp, patch.object(app, "DATA", Path(temp)):
            app.setup()
            with closing(app.db()) as con, con:
                auth.account(con, "owner", password, "admin")
                public_agents.write(con, agent_uid, {"name": "Fixture agent", "address": "private-address"})
                for area, bit in permissions.FLAGS.items():
                    auth.account(con, area, password, permissions.role_for_mask(bit))
                con.execute("INSERT INTO libraries(id,name,path,flow_id,options,enabled) VALUES(1,?,?,1,?,0)",
                            ("Private library", str(Path(temp)/"media"), '{"library_uid":"fixture-library"}'))
                con.execute("INSERT INTO jobs VALUES('fixture-job','sample.wav','Copy file','[]','Queued','','')")
                con.execute("INSERT INTO events(job,source,message) VALUES('fixture-job','runner','runner fixture')")
                public_api.save_object(con, "variable", {"name":"FixtureVariable", "value":"fixture-value"})
                key = repository.save(con, {"action":"publish","kind":"resource","expected":0,
                                            "name":"Fixture resource","filename":"fixture.txt","contents":"YQ==",
                                            "digest":hashlib.sha256(b"a").hexdigest()})
                checks["Resources"] = (f"/repository-file/{key}/1", 200)

            with ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server, patch.object(app, "PORT", server.server_port):
                worker = threading.Thread(target=server.serve_forever,daemon=True)
                worker.start()
                try:
                    def request(method, path, cookie="", data=None, form=False):
                        headers = {"Cookie": cookie}
                        body = None
                        if data is not None:
                            body = urlencode(data) if form else json.dumps(data)
                            headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
                        with closing(http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=5)) as client:
                            client.request(method,path,body=body,headers=headers)
                            reply=client.getresponse()
                            return reply.status,reply.headers,reply.read()

                    for area in permissions.FLAGS:
                        with self.subTest(area=area):
                            code, headers, _ = request("POST","/login", data={"user":area,"password":password},form=True)
                            self.assertEqual(code, 303)
                            cookie = headers["Set-Cookie"].split(";")[0]
                            self.assertEqual(request("GET", "/fenrus-settings", cookie)[0], 403)
                            self.assertEqual(request("POST", "/fenrus-settings", cookie, {"showToken": True})[0], 403)
                            code, _, body = request("GET","/api",cookie)
                            self.assertEqual(code, 200)
                            snapshot = json.loads(body)
                            self.assertEqual((snapshot["role"], snapshot["permissions"]), ("custom", [area]))
                            self.assertEqual(bool(snapshot["flows"]), area == "Flows")
                            self.assertEqual(bool(snapshot["jobs"]), area in ("Files","Log"))
                            code, _, body = request("GET","/api?queue=1&filter=absent",cookie)
                            self.assertEqual(code,200)
                            view = json.loads(body)["queueView"]
                            if area in ("Files","Log"):
                                self.assertEqual(view["counts"],{"0":1})
                                self.assertEqual(bool(view["libraries"]),area=="Files")
                                self.assertEqual(view["rows"],[] if area=="Files" else [{"id":"fixture-job","status":0}])
                            else:
                                self.assertIsNone(view)
                            expected_agents = ([{"uid":agents.local_uid(), "name":agents.LOCAL_NAME},
                                                {"uid":agent_uid, "name":"Fixture agent"}]
                                               if area == "Files" else [])
                            self.assertEqual(snapshot["manualAgents"], expected_agents)
                            self.assertEqual(bool(snapshot["libraries"]), area == "Libraries")
                            self.assertEqual(bool(snapshot["repository"]), area == "Resources")
                            self.assertIsNone(snapshot["drop"])
                            self.assertEqual(request("GET","/local-accounts",cookie)[0], 403)
                            self.assertEqual(request("GET","/backups",cookie)[0], 403)
                            for other,(path,status) in checks.items():
                                self.assertEqual(request("GET",path,cookie)[0], status if other == area else 403, path)
                            code, _, body = request("GET","/events/fixture-job?source=runner&after=0",cookie)
                            self.assertEqual(code,200 if area=="Log" else 403)
                            if area == "Log":
                                page = json.loads(body)
                                self.assertEqual(page["status"],"Queued")
                                self.assertEqual([item[2] for item in page["events"]],["runner fixture"])
                                code, _, body = request("GET",f"/events/fixture-job?source=runner&after={page['after']}",cookie)
                                self.assertEqual(code,200)
                                self.assertEqual(json.loads(body)["events"],[])
                            self.assertEqual(request("POST","/settings",cookie,{"paused":True})[0],
                                             200 if area == "PauseProcessing" else 403)
                            self.assertEqual(request("POST","/settings",cookie,{"paused":False,"runners":100})[0], 403)
                            self.assertEqual(request("GET","/manual-job-sources?path="+temp,cookie)[0],
                                             400 if area == "Files" else 403)
                            self.assertEqual(request("POST","/manual-jobs",cookie,{"files":[]})[0],
                                             400 if area == "Files" else 403)
                            code, _, body = request("POST","/queue-rescan",cookie,{})
                            self.assertEqual(code, 200 if area == "Files" else 403)
                            if area == "Files":
                                self.assertEqual(json.loads(body), {"requested": 0, "paused": False})
                                self.assertEqual(request("POST","/queue-rescan",cookie,{"id":1})[0],400)
                                self.assertEqual(request("POST","/libraries",cookie,{"action":"rescan-enabled"})[0],403)
                            for action in ("delete-files", "mark-processed", "move-to-top", "toggle-force"):
                                self.assertEqual(request("POST","/job-action",cookie,{"action":action,"uids":[]})[0],
                                                 400 if area == "Files" else 403)
                            if area == "Files":
                                self.assertTrue(snapshot["queueFlows"])
                                self.assertNotIn("steps",snapshot["queueFlows"][0])
                            if area == "Libraries":
                                self.assertTrue(snapshot["queueFlows"])
                            if area == "Tasks":
                                self.assertEqual(snapshot["taskLibraries"][0]["library_uid"], "fixture-library")
                    with closing(app.db()) as con, con:
                        mask = permissions.FLAGS["Reports"] | permissions.FLAGS["Files"]
                        auth.account(con, "report-files", password, permissions.role_for_mask(mask))
                        con.execute("UPDATE jobs SET status='Complete' WHERE id='fixture-job'")
                        con.execute("""UPDATE report_jobs SET started='2027-01-02 00:00:00',
                            finished='2027-01-02 00:10:00',optimization=? WHERE job='fixture-job'""",
                            ('{"Quality":18}',))
                    for account in ("Reports", "report-files"):
                        code, headers, _ = request("POST", "/login", data={"user": account, "password": password}, form=True)
                        self.assertEqual(code, 303)
                        cookie = headers["Set-Cookie"].split(";")[0]
                        code, _, body = request("GET", "/report-preview?report=optimized-files", cookie)
                        self.assertEqual(code, 200)
                        report = json.loads(body)
                        self.assertIn("sample.wav", report["body"])
                        self.assertEqual(bool(report["fileLinks"]), account == "report-files")
                        code, _, _ = request("GET", "/job-status/fixture-job", cookie)
                        self.assertEqual(code, 200 if account == "report-files" else 403)
                finally:
                    server.shutdown()
                    worker.join(timeout=3)
