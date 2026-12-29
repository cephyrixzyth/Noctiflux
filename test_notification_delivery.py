import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
import notification_delivery as out


class Delivery(unittest.TestCase):
    def test_duplicate_enqueue_and_transport(self):
        with tempfile.TemporaryDirectory() as directory:
            def db():return sqlite3.connect(Path(directory)/"queue")
            with closing(db()) as con,con:
                out.setup(con)
                for _ in range(2):out.enqueue(con,1,0,"Discord","Title","Message")
            calls=[]
            def send(*args):
                calls.append(args)
                return "Delivered"
            self.assertTrue(out.dispatch(db,send))
            self.assertFalse(out.dispatch(db,send))
            self.assertEqual(calls,[("Discord","Title","Message")])
            with closing(db()) as con:
                self.assertEqual(con.execute("SELECT status FROM outgoing_notifications").fetchone()[0],"Delivered")

    def test_local_gotify_uses_native_settings_and_preserves_apprise_override(self):
        import json
        import os
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from unittest.mock import patch
        import failure_flows

        received = []
        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.path,self.headers["X-Gotify-Key"],
                                 json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200)
                self.end_headers()
            def log_message(self,*args):
                pass

        with HTTPServer(("127.0.0.1",0),Receiver) as server:
            worker = threading.Thread(target=server.serve_forever,daemon=True)
            worker.start()
            try:
                env = {"NOCTIFLUX_GOTIFY_URL":f"http://127.0.0.1:{server.server_port}",
                       "NOCTIFLUX_GOTIFY_TOKEN":"fixture"}
                with patch.dict(os.environ,env,clear=True), closing(sqlite3.connect(":memory:")) as con:
                    con.execute("CREATE TABLE jobs(id,name,flow,status,stage)")
                    failure_flows.setup(con)
                    step = {"action":"Gotify","message":"broken"}
                    failure_flows.configure(con,{"name":"Fixture","steps":[step,step],"default":True})
                    def settings():
                        return failure_flows.snapshot(con)["flows"][0]["configuration"]
                    self.assertEqual(settings(),list(env))
                    self.assertEqual(out.send("Gotify","Fixture","broken"),"Delivered")
                    self.assertEqual(received,[("/message","fixture",{"title":"Fixture","message":"broken","priority":2})])
                    with patch.dict(os.environ,{"NOCTIFLUX_NOTIFY_GOTIFY":"configured"}):
                        self.assertEqual(settings(),["NOCTIFLUX_NOTIFY_GOTIFY"])
            finally:
                server.shutdown()
                worker.join()

    def test_duplicate_keeps_operator_destination_and_original_title(self):
        import os
        from unittest.mock import patch
        import failure_flows
        with tempfile.TemporaryDirectory() as directory:
            def db():
                return sqlite3.connect(Path(directory)/"queue")
            with closing(db()) as con, patch.dict(os.environ,{"NOCTIFLUX_NOTIFY_GOTIFY":"fixture"}):
                con.executescript("CREATE TABLE jobs(id,name,flow,status,stage); CREATE TABLE events(job,message);")
                failure_flows.setup(con)
                failure_flows.configure(con,{"name":"Original","steps":[{"action":"Gotify","message":"{Filename}"}],"default":True})
                con.commit()
                source = failure_flows.snapshot(con)["flows"][0]["id"]
                failure_flows.configure(con,{"action":"duplicate","id":source})
                con.commit()
                copy = next(f for f in failure_flows.snapshot(con)["flows"] if f["id"]!=source)
                self.assertEqual(copy["configuration"],["NOCTIFLUX_NOTIFY_GOTIFY"])
                failure_flows.configure(con,{"action":"default","id":copy["id"]})
                con.execute("INSERT INTO jobs VALUES('job','clip','Fixture','Running','Encoder')")
                con.execute("UPDATE jobs SET status='Failed'")
                con.commit()
                failure_flows.tick(con)
            calls = []
            def transport(*args):
                calls.append(args)
                return "Delivered"
            self.assertTrue(out.dispatch(db,transport))
            self.assertEqual(calls,[("Gotify","Original","clip")])

    def test_pushbullet_note_request(self):
        import io
        import json
        import os
        from unittest.mock import patch
        class Reply(io.BytesIO):
            status = 200
        with patch.dict(os.environ,{"NOCTIFLUX_PUSHBULLET_TOKEN":"fixture"},clear=True):
            with patch.object(out.native_notifications,"urlopen",return_value=Reply(b'{}')) as opened:
                self.assertEqual(out.send("Pushbullet","Failed","Missing input"),"Delivered")
                request = opened.call_args.args[0]
                self.assertEqual(request.full_url,"https://api.pushbullet.com/v2/pushes")
                self.assertEqual(request.get_header("Authorization"),"Bearer fixture")
                self.assertEqual(json.loads(request.data),{"type":"note","title":"Failed","body":"Missing input"})
        with patch.dict(os.environ,{},clear=True):
            self.assertEqual(out.send("Pushbullet","Title","Body"),"Destination missing")

    def test_gotify_file_flow_routes_http_responses(self):
        import json
        import os
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from unittest.mock import patch
        import graph
        import interchange

        received = []
        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.path,json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200 if len(received)==1 else 403)
                self.end_headers()
            def log_message(self,*args):
                pass

        model = {"title":"","message":"File {{ file.name }}","priority":75}
        flow = {"start":"send","nodes":[{"id":"send","native":interchange.GOTIFY,"model":model,
                                          "ports":{"1":"ok","2":"failed"}},
                                         {"id":"ok","op":"Copy file","next":None},
                                         {"id":"failed","op":"Gzip compress","next":None}]}
        graph.validate(flow,["Copy file","Gzip compress"])
        with HTTPServer(("127.0.0.1",0),Receiver) as server:
            worker = threading.Thread(target=server.serve_forever,daemon=True)
            worker.start()
            try:
                with patch.dict(os.environ,{"NOCTIFLUX_GOTIFY_URL":f"http://127.0.0.1:{server.server_port}/gotify/",
                                            "NOCTIFLUX_GOTIFY_TOKEN":"fixture"},clear=True):
                    for expected in ("Copy file","Gzip compress"):
                        self.assertEqual(list(graph.iterate(flow,lambda:"clip.mp4",lambda:None)),[expected])
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(received,[("/gotify/message",{"title":"Noctiflux","message":"File clip.mp4","priority":75})]*2)

    def test_chat_services_get_the_text_as_it_is(self):
        import io
        import json
        import os
        from unittest.mock import patch
        import graph
        import interchange
        import plugin_settings

        class Reply(io.BytesIO):
            status = 200
        settings = {"ntfy": {"topic": "secret-topic", "access_token": "tk"}, "slack": {"webhook_url": "https://hooks.slack.test/a"},
                    "teams": {"webhook_url": "https://teams.test/b?sig=1"}, "matrix": {"server_url": "https://matrix.test/", "room_id": "!a/b:test", "access_token": "mx"}}
        expected = {
            "ntfy": ("POST", "https://ntfy.sh/", {"topic": "secret-topic", "title": "Done", "message": "<clip> & *x*", "priority": 5}),
            "slack": ("POST", "https://hooks.slack.test/a", {"text": "*Done*\n&lt;clip&gt; &amp; *x*"}),
            "matrix": ("PUT", "https://matrix.test/_matrix/client/v3/rooms/%21a%2Fb%3Atest/send/m.room.message/", {"msgtype": "m.text", "body": "Done\n<clip> & *x*"})}
        for name in settings:
            model = {"title": "Done", "message": "<clip> & *x*", **({"priority": 5} if name == "ntfy" else {})}
            flow = {"start": "send", "nodes": [{"id": "send", "native": "notify." + name, "model": model, "ports": {"1": "ok", "2": "failed"}},
                                               {"id": "ok", "op": "Copy file", "next": None}, {"id": "failed", "op": "Gzip compress", "next": None}]}
            self.assertEqual(interchange.native_outputs("notify." + name, model), 2)
            graph.validate(flow, ["Copy file", "Gzip compress"])
            with self.subTest(name), patch.dict(os.environ, {}, clear=True), patch.object(out.native_notifications, "urlopen", return_value=Reply()) as opened:
                self.assertEqual(list(graph.iterate(flow, lambda: "clip.mp4", lambda: None)), ["Gzip compress"])
                opened.assert_not_called()
                with plugin_settings.using(settings):
                    self.assertEqual(list(graph.iterate(flow, lambda: "clip.mp4", lambda: None)), ["Copy file"])
                request = opened.call_args.args[0]
                sent = json.loads(request.data)
                if name == "teams":
                    card = sent["attachments"][0]["content"]
                    self.assertEqual([entry["inlines"][0]["text"] for entry in card["body"]], ["Done", "<clip> & *x*"])
                    continue
                method, address, content = expected[name]
                self.assertEqual((request.get_method(), sent), (method, content))
                self.assertTrue(request.full_url.startswith(address), request.full_url)
                self.assertEqual(request.get_header("Authorization"), {"ntfy": "Bearer tk", "matrix": "Bearer mx"}.get(name))

    def test_pushover_emergency_form_and_file_flow_output(self):
        import io
        import os
        from urllib.parse import parse_qs
        from unittest.mock import patch
        import graph
        import interchange
        class Accepted(io.BytesIO):
            status=202
        model={"message":"Failed {{ file.name }}"}
        flow={"start":"send","nodes":[{"id":"send","native":interchange.PUSHOVER,"model":model,
                                       "ports":{"1":"ok","2":"error"}},
                                      {"id":"ok","op":"Copy file","next":None},
                                      {"id":"error","op":"Gzip compress","next":None}]}
        def run():
            return list(graph.iterate(flow,lambda:"clip.mp4",lambda:None))
        with patch.dict(os.environ,{},clear=True):
            self.assertEqual(run(),["Gzip compress"])
        with patch.dict(os.environ,{"NOCTIFLUX_PUSHOVER_TOKEN":"token","NOCTIFLUX_PUSHOVER_USER":"user"},clear=True):
            for settings,expected in [({},{"priority":["2"],"retry":["30"],"expire":["2"]}),
                                      ({"priority":2,"retry":90000,"expire":-1},{"priority":["2"],"retry":["86400"],"expire":["1"]}),
                                      ({"priority":0},{"priority":["0"]})]:
                model.update(settings)
                graph.validate(flow,["Copy file","Gzip compress"])
                with patch("native_notifications.urlopen",return_value=Accepted(b"accepted")) as send:
                    self.assertEqual(run(),["Copy file"])
                    self.assertEqual(parse_qs(send.call_args.args[0].data.decode()),
                                     dict(expected,token=["token"],user=["user"],message=["Failed clip.mp4"]))
