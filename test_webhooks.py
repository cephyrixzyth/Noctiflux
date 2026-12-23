import base64
from contextlib import closing
from functools import partial
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import task_scripts
import script_files
import webhooks as hooks


class WebhookTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        path=Path(temp.name)/"fixture.db"
        def db():return sqlite3.connect(path,timeout=5)
        self.db=db
        with closing(db()) as con,con:
            con.execute("CREATE TABLE jobs(status)")
            con.execute("INSERT INTO jobs VALUES('Queued')")
            hooks.setup(con)
            task_scripts.setup(con)
        wake=threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):hooks.handle(self,db,data=path.parent,wake=wake)
            do_POST=do_DELETE=do_PUT=do_GET
            def log_message(self,*unused):pass
        self.server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.addCleanup(self.server.server_close);self.addCleanup(self.server.shutdown)
    def save(self,**opts):
        with closing(self.db()) as con,con:
            return hooks.save(con,dict(name="Example",route="example",method="POST",mode="JSON",
                                       code="return request.json;",**{})|opts)
    def call(self,method="POST",route="/webhook/example",raw=b"",headers=None):
        c=http.client.HTTPConnection("127.0.0.1",self.server.server_port,timeout=12)
        try:
            c.request(method,route,raw,headers or {});r=c.getresponse()
            return r.status,dict(r.getheaders()),r.read()
        finally:c.close()
    def test_token_request_and_isolation(self):
        result=self.save(code=("""log.info("ran");response.status=201;response.set_header("X-Reply","yes");
          response.set_header("Set-Cookie","wrong");return [request,typeof process,typeof require,
          typeof fetch,typeof std,noctiflux.status()];"""))
        token=result["credential"]
        status,headers,body=self.call(route="/webhook/example?name=t&token="+token,raw=b'{"ok":true}',
             headers={"Content-Type":"application/json","Authorization":"Bearer "+token,"X-Webhook-Token":token})
        self.assertEqual(status,201)
        self.assertEqual(headers["X-Reply"],"yes");self.assertNotIn("Set-Cookie",headers)
        request,*rest=json.loads(body)
        self.assertEqual(request["query"],{"name":"t"})
        self.assertEqual(request["json"],{"ok":True});self.assertNotIn(token,body.decode())
        self.assertEqual(rest[:4],["undefined"]*4);self.assertEqual(rest[4]["queued"],1)
        with closing(self.db()) as con:
            run=hooks.snapshot(con,True)[0]["runs"][0]
            history=hooks.save(con,dict(action="history",id=result["id"],run=run["id"]))
            self.assertNotIn(token,json.dumps(history));self.assertIn("INFO ran",history["logs"])
        self.assertEqual(self.call(headers={"X-Webhook-Token":"other"})[0],401)
        self.assertEqual(self.call("GET")[0],405)

    def test_shared_module_callbacks_update_webhook_response(self):
        with closing(self.db()) as con:
            task_scripts.save(con, {"type": 2, "name": "Webhook Value", "code": "export const revision = 23;"})
            task_scripts.save(con, {"type": 2, "name": "Webhook Loader", "code": ("""
export function load(name) { return import('./' + name + '.js'); }
export function respond(target, revision) {
    target.label = request.json.label;
    target.revision = revision;
    target.queued = noctiflux.status().queued;
    target.bridge = typeof globalThis.__noctifluxWebhookRequest;
    target.node = typeof process;
    response.status = 201;
    response.set_header('X-Shared-Version', revision);
    log.info('Loaded webhook revision ' + revision);
}
""")})
        response = self.save(code="""
const result = {};
const initial = revision;
import {revision} from './Webhook Value.js';
import('./Webhook Loader.js').then(loader =>
    loader.load('Webhook Value').then(module => loader.respond(result, initial + module.revision)));
return result;
""")
        headers = {"Content-Type": "application/json", "X-Webhook-Token": response["credential"]}
        status, reply_headers, body = self.call(raw=b'{"label":"fixture"}', headers=headers)
        self.assertEqual(status, 201, body)
        self.assertEqual(reply_headers["X-Shared-Version"], "46")
        self.assertEqual(json.loads(body), {
            "label":"fixture", "revision":46, "queued":1, "bridge":"undefined", "node":"undefined",
        })
        with closing(self.db()) as con:
            run = hooks.snapshot(con,True)[0]["runs"][0]
            history = hooks.save(con, {"action":"history", "id":response["id"], "run":run["id"]})
            self.assertEqual(history["logs"], ["INFO Loaded webhook revision 46"])

    def test_webhook_returned_promises_use_raw_response_type(self):
        response = self.save(auth="None", code="""
return Promise.resolve(23).then(value => {
    response.status = 202;
    response.set_header('X-Promise', value);
    log.info('Promise callback ' + value);
    return {value};
});
""")
        status, headers, body = self.call()
        self.assertEqual((status, body), (202, b"{}"))
        self.assertEqual(headers["X-Promise"], "23")
        self.save(id=response["id"], auth="None", mode="Text", code="return Promise.reject(new Error('fixture'));")
        status, _, body = self.call()
        self.assertEqual((status, body), (200, b"{}"))
        for code, expected in (("return false;", b"false"), ("return [1,false];", b"[1,false]"),
                               ("return 23.5;", b"23.5")):
            self.save(id=response["id"], auth="None", mode="Text", code=code)
            status, _, body = self.call()
            self.assertEqual((status, body), (200, expected))

    def test_background_webhook_retains_admitted_shared_snapshot(self):
        with closing(self.db()) as con:
            old = task_scripts.save(con, {"type": 2, "name": "Background Value", "code": "export const revision = 17;"})
        response = self.save(auth="None", mode="None", code="""
import('./Background Value.js').then(module => log.info('Background revision ' + module.revision));
""")
        admitted, release, completed = threading.Event(), threading.Event(), threading.Event()
        execute = hooks.run_engine
        def blocked(*args, **kwargs):
            admitted.set()
            if not release.wait(8):
                raise TimeoutError("the test did not release the webhook")
            try:
                return execute(*args, **kwargs)
            finally:
                completed.set()
        with patch.object(hooks, "run_engine", side_effect=blocked):
            try:
                self.assertEqual(self.call()[0], 202)
                self.assertTrue(admitted.wait(4))
                with closing(self.db()) as con:
                    task_scripts.save(con, {**old, "code": "export const revision = 23;"})
            finally:
                release.set()
                self.assertTrue(completed.wait(8))

        def history(size):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with closing(self.db()) as con:
                    rows = con.execute(
                        "SELECT logs FROM webhook_runs WHERE hook=? AND finished IS NOT NULL ORDER BY id",
                        (response["id"],)).fetchall()
                if len(rows) == size:
                    return [json.loads(row[0]) for row in rows]
                time.sleep(.02)
            self.fail("the webhook logs did not settle")

        self.assertEqual(history(1), [["INFO Background revision 17"]])
        self.assertEqual(self.call()[0], 202)
        self.assertEqual(history(2), [["INFO Background revision 17"], ["INFO Background revision 23"]])

    def test_script_process_file_bridge_returns_boolean_and_keeps_host_hidden(self):
        submitted=[]
        def process(payload):
            if payload["filename"]=="missing":
                raise ValueError("No library found for file: missing")
            submitted.append(payload["filename"])
            return True
        config=dict(mode="JSON",timeout=4,code=("""
            const first=noctiflux.process_file(request.json.path);
            const errors=[];
            for(const bad of [12, "missing"]){
              try { noctiflux.process_file(bad); }
              catch(error) { errors.push(error.message); }
            }
            return {first, errors, host:typeof globalThis.__noctifluxWebhookRequest};
        """))
        status,raw,_,_ = hooks.run_engine(config,{"json":{"path":"folder/media.txt"}},{},helpers={"process_file":process})
        self.assertEqual(status,200)
        self.assertEqual(json.loads(raw),{"first":True,
                         "errors":["Expected a filename","No library found for file: missing"],"host":"undefined"})
        self.assertEqual(submitted,["folder/media.txt"])
    def library(self, scratch):
        """A watched library with a data folder inside it and a file outside it."""
        from failure_flows import setup

        root=Path(scratch).resolve()
        watched=root/"watched"
        watched.mkdir()
        data=watched/"internal"
        data.mkdir()
        (data/"receipt.json").write_text("{}")
        outside=root/"outside.txt"
        outside.write_text("outside")
        with closing(self.db()) as con,con:
            setup(con)
            con.execute("CREATE TABLE libraries(id INTEGER PRIMARY KEY,path TEXT,enabled INTEGER)")
            con.executemany("INSERT INTO libraries VALUES(?,?,?)",[(1,str(watched),1),(2,str(root),0)])
        return watched,data,outside

    def run_files(self, data, code, request=None):
        helpers={"files":partial(script_files.run,self.db,data)}
        status,body,_,logs=hooks.run_engine(dict(mode="JSON",timeout=4,code=code),{"json":request or {}},{},helpers=helpers)
        self.assertEqual(status,200,logs)
        return json.loads(body)

    def test_files_read_write_and_describe_inside_a_watched_library(self):
        with tempfile.TemporaryDirectory() as scratch:
            watched,data,outside=self.library(scratch)
            media=watched/"clip.mkv"
            media.write_bytes(b"fixture")
            os.utime(media,(1_700_000_000,1_700_001_000))
            result=self.run_files(data,"""
                const info=files.info(request.json.path);
                files.write_text("notes/../note.txt".replace("notes/../",""),"h\u00e9llo");
                files.write_bytes("raw.bin",new Uint8Array([0,255,16,7]));
                files.make_folder("made/deeper");
                return {
                  info:[info.name,info.size,info.modified,info.is_folder,info.path],
                  folder:files.info(".").is_folder,
                  missing:[files.info("missing.txt"),files.exists("missing.txt"),files.exists("clip.mkv")],
                  text:files.read_text("note.txt"),
                  bytes:Array.from(files.read_bytes("raw.bin")),
                  made:files.info("made/deeper").is_folder,
                  frozen:Object.isFrozen(files),
                  bridge:typeof globalThis.__noctifluxWebhookRequest
                };
            """,{"path":str(media)})
            self.assertEqual(result,{"info":["clip.mkv",7,1_700_001_000,False,str(media)],"folder":True,
                                     "missing":[None,False,True],"text":"h\u00e9llo","bytes":[0,255,16,7],
                                     "made":True,"frozen":True,"bridge":"undefined"})
            self.assertEqual((watched/"note.txt").read_text(encoding="utf-8"),"h\u00e9llo")
            self.assertEqual((watched/"raw.bin").read_bytes(),bytes([0,255,16,7]))
            self.assertEqual([entry.name for entry in watched.iterdir() if entry.name.startswith(".noctiflux-")],[])

    def test_files_refuse_paths_outside_the_library_and_inside_the_data_folder(self):
        with tempfile.TemporaryDirectory() as scratch:
            watched,data,outside=self.library(scratch)
            (watched/"link.txt").symlink_to(outside)
            (watched/"linkfolder").symlink_to(outside.parent,target_is_directory=True)
            (watched/"kept.txt").write_text("kept")
            result=self.run_files(data,"""
                const refused=[];
                const attempt=action=>{try{action();refused.push("allowed")}catch(error){refused.push(error.message)}};
                const {outside,watched}=request.json;
                attempt(()=>files.read_text(outside));
                attempt(()=>files.read_text("link.txt"));
                attempt(()=>files.read_text("linkfolder/outside.txt"));
                attempt(()=>files.read_text("internal/receipt.json"));
                attempt(()=>files.write_text("internal/new.txt","x"));
                attempt(()=>files.write_text("../escape.txt","x"));
                attempt(()=>files.copy("kept.txt",outside));
                attempt(()=>files.move("kept.txt","internal/kept.txt"));
                attempt(()=>files.remove(watched,{recursive:true}));
                attempt(()=>files.move(watched,watched+"-renamed"));
                attempt(()=>files.exists(""));
                return refused;
            """,{"outside":str(outside),"watched":str(watched)})
            inside="Expected a path inside a folder that is open to this script"
            self.assertEqual(result,[inside,inside,inside,inside,inside,"A path cannot contain '..'",inside,inside,
                                     "Cannot change a folder that is open to scripts itself",
                                     "Cannot change a folder that is open to scripts itself","Expected a path"])
            self.assertEqual(outside.read_text(),"outside")
            self.assertEqual((watched/"kept.txt").read_text(),"kept")
            self.assertEqual([entry.name for entry in data.iterdir()],["receipt.json"])

    def test_files_list_copy_move_and_remove(self):
        with tempfile.TemporaryDirectory() as scratch:
            watched,data,outside=self.library(scratch)
            for name in ("a.mkv","b.txt","season/c.mkv","season/extras/d.mkv"):
                target=watched/name
                target.parent.mkdir(parents=True,exist_ok=True)
                target.write_text(name)
            (watched/"season"/"way-out").symlink_to(outside.parent,target_is_directory=True)
            result=self.run_files(data,"""
                const names=list=>list.map(item=>item.path.slice(request.json.watched.length+1));
                const errors=[];
                const attempt=action=>{try{action()}catch(error){errors.push(error.message)}};
                const top=names(files.list("."));
                const videos=names(files.list(".",{recursive:true,pattern:"*.mkv"}));
                files.copy("a.mkv","season/a-copy.mkv");
                attempt(()=>files.copy("b.txt","season/a-copy.mkv"));
                files.copy("b.txt","season/a-copy.mkv",{overwrite:true});
                files.move("season/c.mkv","c-moved.mkv");
                files.copy("season/extras","extras-copy");
                attempt(()=>files.remove("season"));
                attempt(()=>files.list("missing"));
                attempt(()=>files.list(".",{pattern:"a/b"}));
                const removed=[files.remove("season",{recursive:true}),files.remove("season"),files.remove("b.txt")];
                return {top,videos,errors,removed,after:names(files.list(".",{recursive:true}))};
            """,{"watched":str(watched)})
            self.assertEqual(result["top"],["a.mkv","b.txt","season"])
            self.assertEqual(result["videos"],["a.mkv","season/c.mkv","season/extras/d.mkv"])
            self.assertEqual(result["errors"],[f"Already exists: {watched/'season'/'a-copy.mkv'}",
                                               f"The folder is not empty: {watched/'season'}",
                                               f"Folder not found: {watched/'missing'}",
                                               "Expected a name pattern such as *.mkv"])
            self.assertEqual(result["removed"],[True,False,True])
            self.assertEqual(result["after"],["a.mkv","c-moved.mkv","extras-copy","extras-copy/d.mkv"])
            self.assertEqual(outside.read_text(),"outside")
            self.assertTrue(data.joinpath("receipt.json").is_file())

    def test_files_limits_and_deadline(self):
        with tempfile.TemporaryDirectory() as scratch:
            watched,data,outside=self.library(scratch)
            (watched/"big.bin").write_bytes(b"0"*(script_files.LIMIT+1))
            self.assertEqual(self.run_files(data,"""
                try{files.read_text("big.bin");return "allowed"}catch(error){return error.message}
            """),"The file is larger than 8 MiB")
            with self.assertRaisesRegex(ValueError,"ran out of time"):
                script_files.run(self.db,data,{"operation":"exists","path":"big.bin"},deadline=time.monotonic()-1)
            with self.assertRaisesRegex(ValueError,"Unknown file operation"):
                script_files.run(self.db,data,{"operation":"chmod","path":"big.bin"})
            with closing(self.db()) as con,con:
                con.execute("UPDATE libraries SET enabled=0")
            with self.assertRaisesRegex(ValueError,"No folder is open to this script"):
                script_files.run(self.db,data,{"operation":"exists","path":"big.bin"})

    def test_notify_records_notifications(self):
        from agent_workflow_services import record_script_notification

        with tempfile.TemporaryDirectory() as scratch:
            self.library(scratch)
            helpers={"notify":partial(record_script_notification,self.db)}
            code="""
                const results=[notify("Scan done"),notify("Saved",123,"success"),notify("Check","   ","warning"),
                               notify("Unavailable","Retained","error"),notify(" \t ")];
                let refused;
                try{notify("Title","Text","critical")}catch(error){refused=error.message}
                return {results,refused,old:typeof Notification};
            """
            status,body,_,logs=hooks.run_engine(dict(mode="JSON",timeout=4,code=code),{},{},helpers=helpers)
            self.assertEqual((status,logs),(200,["WARN Notification not sent, no title given"]))
            self.assertEqual(json.loads(body),{"results":[None]*5,"old":"undefined",
                                               "refused":"Expected a level of info, success, warning or error"})
            with closing(self.db()) as con:
                actual=con.execute("SELECT severity,title,message FROM notifications ORDER BY id").fetchall()
            self.assertEqual(actual,[("Information","Scan done",None),("Success","Saved","123"),
                                     ("Warning","Check",None),("Error","Unavailable","Retained")])
            status,body,_,logs=hooks.run_engine(dict(mode="JSON",timeout=4,code='notify("Later");return typeof files;'),{},{})
            self.assertEqual((status,body),(200,'"undefined"'))
            self.assertEqual(logs,["WARN Notifications are not available, notification not sent: Later"])

    def test_outbound_http_requests_headers_and_origin_controls(self):
        received=[]

        class Target(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append((self.path, self.headers.get("Authorization")))
                if self.path=="/redirect":
                    self.send_response(302)
                    self.send_header("Location","/missing")
                elif self.path=="/leave":
                    self.send_response(302)
                    self.send_header("Location",foreign+"/destination")
                elif self.path=="/large":
                    self.send_response(200)
                    self.send_header("Content-Length",str(hooks.BODY_LIMIT+1))
                elif self.path=="/data":
                    self.send_response(200)
                    self.send_header("Content-Type","application/json")
                else:
                    self.send_response(404)
                    self.send_header("X-Fixture","first")
                    self.send_header("X-Fixture","second")
                    self.send_header("Content-Type","text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b'{"items":[1,2]}' if self.path=="/data" else b"fixture")

            def do_POST(self):
                body=self.rfile.read(int(self.headers["Content-Length"])).decode()
                result=json.dumps([self.command,self.headers.get("Content-Type"),self.headers.get("X-Extra"),body]).encode()
                self.send_response(201)
                self.end_headers()
                self.wfile.write(result)

            do_PUT=do_POST

            def log_message(self,*unused):
                pass

        def receiver():
            server=ThreadingHTTPServer(("127.0.0.1",0),Target)
            threading.Thread(target=server.serve_forever,daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            return f"http://127.0.0.1:{server.server_port}"

        origin,foreign=receiver(),receiver()
        raw=json.dumps({"base":origin,"foreign":foreign}).encode()
        code="""
            const {base,foreign}=request.json;
            const redirected=http.get(base+"/redirect",{headers:{Authorization:"Bearer fixture"}});
            const posted=http.post(base+"/json",{body:{title:"<\u00e9+>"},headers:{"X-Extra":"yes"}});
            const text=http.post(base+"/text",{body:"plain words"});
            const put=http.request({method:"put",url:base+"/put",body:"x",headers:{"Content-Type":"text/csv"}});
            const data=http.get(base+"/data");
            const result={
              redirected:[redirected.status,redirected.ok,redirected.headers["x-fixture"],
                          redirected.headers["content-type"],redirected.text],
              posted:[posted.status,posted.ok,posted.json()],
              text:text.json(),put:put.json(),data:data.json().items,
              frozen:[Object.isFrozen(http),Object.isFrozen(data)],
              rejected:[],old:typeof HttpClient,global:typeof globalThis.__noctifluxWebhookRequest
            };
            for(const url of [foreign+"/destination",base+"/leave",base+"/large"]){
              try { http.get(url); result.rejected.push("allowed"); }
              catch(error) { result.rejected.push(error.message); }
            }
            try { http.request({method:"TRACE",url:base+"/data"}); }
            catch(error) { result.rejected.push(error.message); }
            return result;
        """
        hook=self.save(code=code,httpOrigins=[origin,origin+"/"])
        headers={"Content-Type":"application/json","X-Webhook-Token":hook["credential"]}
        self.assertEqual(self.call(raw=raw,headers={"Content-Type":"application/json"})[0],401)
        self.assertEqual(received,[])
        # A save that leaves the outbound setting out keeps the stored origins.
        self.save(id=hook["id"],code=code)
        status,_,body=self.call(raw=raw,headers=headers)
        self.assertEqual(status,200,body)
        denied="Outbound HTTP origin is not allowed for this webhook"
        self.assertEqual(json.loads(body),{
            "redirected":[404,False,"first, second","text/plain; charset=utf-8","fixture"],
            "posted":[201,True,["POST","application/json","yes",'{"title":"<\u00e9+>"}']],
            "text":["POST",None,None,"plain words"],"put":["PUT","text/csv",None,"x"],"data":[1,2],
            "frozen":[True,True],
            "rejected":[denied,denied,"Outbound HTTP response exceeds 1 MiB","Unsupported outbound HTTP method"],
            "old":"undefined","global":"undefined",
        })
        self.assertIn(("/redirect","Bearer fixture"),received)
        self.assertIn(("/missing",None),received)
        self.assertFalse(any(path=="/destination" for path,_ in received))
        with closing(self.db()) as con:
            self.assertEqual(hooks.snapshot(con,True)[0]["httpOrigins"],[origin])
        self.save(id=hook["id"],code='try{http.get(request.json.base)}catch(error){return error.message}',httpOrigins=[])
        self.assertEqual(json.loads(self.call(raw=raw,headers=headers)[2]),denied)
    def test_hmac_form_and_modes(self):
        result=self.save(auth="Signature",method="PUT",mode="Text",code="return request.form.name;")
        secret=result["credential"].encode();raw=b"name=Alpha"
        for sig in (hmac.new(secret,raw,hashlib.sha256).hexdigest(),
                    "sha256="+base64.b64encode(hmac.digest(secret,raw,"sha256")).decode()):
            self.assertEqual(self.call("PUT",raw=raw,headers={"Content-Type":"application/x-www-form-urlencoded",
                "X-Signature":sig})[::2],(200,b"Alpha"))
        self.assertEqual(self.call("PUT",raw=b"changed",headers={"X-Signature":sig})[0],401)
        self.save(id=result["id"],auth="None",method="DELETE",mode="None",code='log.info("done");')
        self.assertEqual(self.call("DELETE")[0],202)
        until=time.monotonic()+10
        while time.monotonic()<until:
            with closing(self.db()) as con:
                run=con.execute("SELECT finished,logs FROM webhook_runs ORDER BY id DESC LIMIT 1").fetchone()
            if run[0] is not None:break
            time.sleep(.05)
        self.assertIn("INFO done",json.loads(run[1]))
    def test_limits_and_addresses(self):
        result=self.save(auth="None",ips=["localhost"],method="GET")
        self.assertEqual(self.call("GET",headers={"Content-Length":str(hooks.BODY_LIMIT+1)})[0],413)
        with closing(self.db()) as con,con:
            con.executemany("INSERT INTO webhook_calls VALUES(?,?)",[(result["id"],time.time())]*60)
        self.assertEqual(self.call("GET")[0],429)
        with closing(self.db()) as con,con:
            con.execute("DELETE FROM webhook_calls")
            con.executemany("INSERT INTO webhook_runs(hook,started,request) VALUES(?,?,?)",[(result["id"],time.time(),"{}")]*5)
        self.assertEqual(self.call("GET")[0],429)
        for _ in range(10):self.assertEqual(self.call("GET","/webhook/missing")[0],404)
        self.assertEqual(self.call("GET","/webhook/missing")[0],429)
        for rule in ("10.0.0.*","10.0.0.0/24","10.0.0.4-10.0.0.6","10.0.0.5"):
            self.assertTrue(hooks.allowed_ip("10.0.0.5",[rule]))
            self.assertFalse(hooks.allowed_ip("10.0.1.5",[rule]))
    def test_timeout_and_route_validation(self):
        for route in ("Fenrus","bad/path",".."):
            with self.assertRaises(ValueError):self.save(route=route)
        self.save(auth="None",code="while(true){}",timeout=1)
        self.assertEqual(self.call()[0],504)
