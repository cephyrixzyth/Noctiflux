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
import webhook_files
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
                                       code="return Request.Json;",**{})|opts)
    def call(self,method="POST",route="/webhook/example",raw=b"",headers=None):
        c=http.client.HTTPConnection("127.0.0.1",self.server.server_port,timeout=12)
        try:
            c.request(method,route,raw,headers or {});r=c.getresponse()
            return r.status,dict(r.getheaders()),r.read()
        finally:c.close()
    def test_token_request_and_isolation(self):
        result=self.save(code=("""log.info("ran");Response.Status=201;Response.SetHeader("X-Reply","yes");
          Response.SetHeader("Set-Cookie","wrong");return [Request,typeof process,typeof require,
          typeof fetch,typeof std,Noctiflux.GetStatus()];"""))
        token=result["credential"]
        status,headers,body=self.call(route="/webhook/example?name=t&token="+token,raw=b'{"ok":true}',
             headers={"Content-Type":"application/json","Authorization":"Bearer "+token,"X-Webhook-Token":token})
        self.assertEqual(status,201)
        self.assertEqual(headers["X-Reply"],"yes");self.assertNotIn("Set-Cookie",headers)
        request,*rest=json.loads(body)
        self.assertEqual(request["Query"],{"name":"t"})
        self.assertEqual(request["Json"],{"ok":True});self.assertNotIn(token,body.decode())
        self.assertEqual(rest[:4],["undefined"]*4);self.assertEqual(rest[4]["Unprocessed"],1)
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
    target.label = Request.Json.label;
    target.revision = revision;
    target.queued = Noctiflux.GetStatus().Unprocessed;
    target.bridge = typeof globalThis.__noctifluxWebhookRequest;
    target.node = typeof process;
    Response.Status = 201;
    Response.SetHeader('X-Shared-Version', revision);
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
    Response.Status = 202;
    Response.SetHeader('X-Promise', value);
    log.info('Promise callback ' + value);
    return {value};
});
""")
        status, headers, body = self.call()
        self.assertEqual((status, body), (202, b"{}"))
        self.assertEqual(headers["X-Promise"], "23")
        self.save(id=response["id"], auth="None", mode="Text", code="return Promise.reject(new Error('fixture'));")
        status, _, body = self.call()
        self.assertEqual((status, body), (200, b"System.Dynamic.ExpandoObject"))
        for code, expected in (("return false;", b"False"), ("return [1,false];", b"System.Object[]"),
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
            const first=Noctiflux.ProcessFile(Request.Json.path);
            const errors=[];
            for(const bad of [12, "missing"]){
              try { Noctiflux.ProcessFile(bad); }
              catch(error) { errors.push(error.message); }
            }
            return {first, errors, host:typeof globalThis.__noctifluxWebhookRequest};
        """))
        status,raw,_,_ = hooks.run_engine(config,{"Json":{"path":"folder/media.txt"}},{},helpers={"processFile":process})
        self.assertEqual(status,200)
        self.assertEqual(json.loads(raw),{"first":True,
                         "errors":["Expected a filename","No library found for file: missing"],"host":"undefined"})
        self.assertEqual(submitted,["folder/media.txt"])
    def test_scoped_file_metadata_and_script_notifications(self):
        from agent_workflow_services import record_script_notification
        from failure_flows import setup

        with tempfile.TemporaryDirectory() as scratch:
            root=Path(scratch).resolve()
            watched=root/"watched"
            watched.mkdir()
            media=watched/"clip.part.MKV"
            media.write_bytes(b"fixture")
            media.chmod(0o444)
            os.utime(media,(1_700_000_000,1_700_001_000))
            (watched/"trailing.").touch()
            data=watched/"internal"
            data.mkdir()
            (data/"receipt.json").write_text("{}")
            elsewhere=root/"outside.txt"
            elsewhere.write_text("outside")
            (watched/"link.txt").symlink_to(elsewhere)
            (watched/"linkfolder").symlink_to(root,target_is_directory=True)
            with closing(self.db()) as con,con:
                setup(con)
                con.execute("CREATE TABLE libraries(id INTEGER PRIMARY KEY,path TEXT,enabled INTEGER)")
                con.executemany("INSERT INTO libraries VALUES(?,?,?)",[(1,str(watched),1),(2,str(root),0)])
            helpers={"fileInfo":partial(webhook_files.info,self.db,data,False),
                     "notify":partial(record_script_notification,self.db)}
            request={"Json":{"path":str(media),"outside":str(elsewhere)}}
            config=dict(mode="JSON",timeout=4,code="""
                const info=FileInfo(Request.Json.path), missing=FileInfo("missing.txt");
                return {
                  file: [info.Exists,info.Name,info.Extension,info.Length,info.IsReadOnly,info.Attributes,
                         info.UnixFileMode,info.LastWriteTimeUtc instanceof Date,info.LastWriteTimeUtc.toISOString(),
                         info.Directory.FullName,FileInfo(info.Name).FullName,FileInfo("trailing.").Extension],
                  hidden: ["link.txt","linkfolder/outside.txt","internal/receipt.json",Request.Json.outside]
                    .map(path=>FileInfo(path).Exists),
                  missing: [missing.Exists,missing.Attributes,missing.CreationTime.toISOString()],
                  notifications: [Notification.Info("Scan done"),Notification.Success("Saved",123),
                    Notification.Warning("Check","   "),Notification.Error("Unavailable","Retained"),
                    Notification.Info(" \\t "),typeof Notification.Critical],
                  globals: [FileInfo===globalThis.FileInfo,Notification===globalThis.Notification],
                  bridge: typeof globalThis.__noctifluxWebhookRequest
                };
            """)
            status,body,_,logs=hooks.run_engine(config,request,{},helpers=helpers)
            self.assertEqual((status,logs),(200,["WARN Notification not sent, no title given"]))
            self.assertEqual(json.loads(body),{
                "file":[True,media.name,".MKV",7,True,1,0o444,True,"2023-11-14T22:30:00.000Z",str(watched),str(media),"."],
                "hidden":[False,False,False,False],"missing":[False,-1,"1601-01-01T00:00:00.000Z"],
                "notifications":[None,None,None,None,None,"undefined"],"globals":[True,True],"bridge":"undefined",
            })
            with closing(self.db()) as con:
                actual=con.execute("SELECT severity,title,message FROM notifications ORDER BY id").fetchall()
            self.assertEqual(actual,[("Information","Scan done",None),("Success","Saved","123"),
                                     ("Warning","Check",None),("Error","Unavailable","Retained")])
            with self.assertRaisesRegex(ValueError,"Invalid notification severity"):
                record_script_notification(self.db,{"severity":4,"title":"Reserved"})
            listings=webhook_files.entries(self.db,data,dict(filename=str(watched),pattern="*",option=1,kind="all"))
            self.assertEqual({entry["Name"] for entry in listings},{media.name,"trailing."})

    def test_directory_search_and_fileinfo_directory_use_the_same_scope(self):
        with tempfile.TemporaryDirectory() as scratch:
            root=Path(scratch).resolve()
            watched=root/"library"
            (watched/"first"/"deep").mkdir(parents=True)
            (watched/"second").mkdir()
            for name in ("README","Alpha.MKV","a.txt",".guard","file[1].txt","first/clip.MKV","first/deep/c.txt","second/b.txt"):
                (watched/name).write_text(name)
            (root/"outside.txt").write_text("outside")
            (watched/"outside").symlink_to(root,target_is_directory=True)
            with closing(self.db()) as con,con:
                con.execute("CREATE TABLE libraries(id INTEGER PRIMARY KEY,path TEXT,enabled INTEGER)")
                con.execute("INSERT INTO libraries VALUES(1,?,1)",(str(watched),))
            code="""
                const path=Request.Json.path;
                const d=DirectoryInfo(path+"/");
                const names=entries=>Array.from(entries,child=>child.Name).sort();
                const errors=[];
                for(const pattern of ["../outside.txt","/tmp/*","outside/*"]){
                  try { d.GetFiles(pattern); }
                  catch(error) { errors.push(error.message.split(":")[0]); }
                }
                const files=d.GetFiles("*.*");
                const enumerated=d.EnumerateFiles("*.txt",1);
                return {
                  info:[d.Exists,d.Name,d.FullName,d.Parent.Exists,d.Root.Name,d.CreationTimeUtc instanceof Date,d.Refresh()],
                  files:[files.length,files.Length,names(files)],
                  directories:names(d.EnumerateDirectories("*",1)),
                  all:names(d.GetFileSystemInfos("first/")),
                  text:[typeof enumerated.Length,names(enumerated)],
                  sub:names(d.GetFiles("first/*.MKV",1)),
                  literals:names(d.GetFiles("file[1].txt")),
                  file:FileInfo(path+"/README").Directory.GetFiles("README")[0].Length,
                  missing:[DirectoryInfo(path+"/README").Exists,DirectoryInfo(path+"/new").Exists,
                           DirectoryInfo(path+"/outside").Exists],
                  errors,
                };
            """
            hook=self.save(code=code)
            status,_,body=self.call(raw=json.dumps({"path":str(watched)}).encode(),headers={
                "Content-Type":"application/json","X-Webhook-Token":hook["credential"]})
            self.assertEqual(status,200,body)
            self.assertEqual(json.loads(body),{
                "info":[True,"library",str(watched)+"/",False,"/",True,None],
                "files":[5,5,[".guard","Alpha.MKV","README","a.txt","file[1].txt"]],
                "directories":["deep","first","second"],"all":["clip.MKV","deep"],
                "text":["undefined",["a.txt","b.txt","c.txt","file[1].txt"]],
                "sub":["clip.MKV"],"literals":["file[1].txt"],"file":6,
                "missing":[False,False,False],
                "errors":["Expected a search pattern below the requested directory",
                          "Expected a search pattern below the requested directory","Could not find directory"],
            })

    def test_typed_enumeration_options_preserve_dotnet_matching_and_scope(self):
        with tempfile.TemporaryDirectory() as scratch:
            watched=Path(scratch).resolve()/"library"
            for folder in (".hidden","nested/deep"):
                (watched/folder).mkdir(parents=True)
            for name in ("README","Alpha.MKV","a.txt","readonly.txt",".dot","file<.txt","file?.txt",
                         ".hidden/private.txt","nested/child.MKV","nested/deep/last.mkv"):
                (watched/name).write_text("fixture")
            (watched/"readonly.txt").chmod(0o444)
            with closing(self.db()) as con,con:
                con.execute("CREATE TABLE libraries(id INTEGER PRIMARY KEY,path TEXT,enabled INTEGER)")
                con.execute("INSERT INTO libraries VALUES(1,?,1)",(str(watched),))
            code=r"""
                const io=System.IO, d=new io.DirectoryInfo(Request.Json.path);
                const options=new io.EnumerationOptions();
                const names=items=>Array.from(items,item=>item.Name).sort();
                const simple=names(d.GetFiles("*.*",options));
                const escaped=names(d.GetFiles("file\\?.txt",options));
                options.MatchType=io.MatchType.Win32;
                options.RecurseSubdirectories=true;
                options.MaxRecursionDepth=1;
                options.AttributesToSkip |= io.FileAttributes.ReadOnly;
                const depthOne=names(d.GetFiles("*.*",options));
                options.MaxRecursionDepth=2;
                options.MatchCasing=io.MatchCasing.CaseSensitive;
                const sensitive=names(d.GetFiles("*.MKV",options));
                options.MatchCasing=io.MatchCasing.CaseInsensitive;
                const insensitive=names(d.EnumerateFiles("*.MKV",options));
                options.ReturnSpecialDirectories=true;
                options.RecurseSubdirectories=false;
                options.AttributesToSkip=io.FileAttributes.Directory;
                const specialRoot=names(d.GetDirectories("*",options));
                const nested=new io.DirectoryInfo(Request.Json.path+"/nested");
                const parent=nested.GetDirectories("*",options).find(entry=>entry.Name==="..");
                parent.Refresh();
                return {simple,escaped,depthOne,sensitive,insensitive,specialRoot,
                        special:names(nested.GetDirectories("*",options)),
                        specialParent:[parent.Name,parent.Exists,parent.FullName,names(parent.GetFiles("README"))],
                        literal:names(d.GetFiles("file<.txt")),
                        typed:d.GetFiles("README")[0] instanceof io.FileInfo};
            """
            hook=self.save(code=code)
            status,_,body=self.call(raw=json.dumps({"path":str(watched)}).encode(),headers={
                "Content-Type":"application/json","X-Webhook-Token":hook["credential"]})
            self.assertEqual(status,200,body)
            self.assertEqual(json.loads(body),{
                "simple":["Alpha.MKV","a.txt","file<.txt","file?.txt","readonly.txt"],
                "escaped":["file?.txt"],"depthOne":["Alpha.MKV","README","a.txt","child.MKV","file<.txt","file?.txt"],
                "sensitive":["Alpha.MKV","child.MKV"],"insensitive":["Alpha.MKV","child.MKV","last.mkv"],
                "specialRoot":["."],"special":[".",".."],
                "specialParent":["..",True,str(watched)+"/nested/..",["README"]],
                "literal":["file<.txt"],"typed":True,
            })

    def test_file_and_directory_changes_use_watched_paths_and_preserve_contents(self):
        with tempfile.TemporaryDirectory() as scratch:
            root=Path(scratch).resolve()
            watched=root/"watched"
            watched.mkdir()
            (watched/"original.txt").write_text("original")
            (watched/"collision.txt").write_text("keep")
            locked=watched/"read-only.txt"
            locked.write_text("read only")
            locked.chmod(0o444)
            (watched/"configured").mkdir()
            outside=root/"outside.txt"
            outside.write_text("outside")
            (watched/"redirect.txt").symlink_to(outside)
            with closing(self.db()) as con,con:
                con.execute("CREATE TABLE libraries(id INTEGER PRIMARY KEY,path TEXT,enabled INTEGER)")
                con.executemany("INSERT INTO libraries VALUES(?,?,?)",
                                [(1,str(watched),1),(2,str(watched/"configured"),0)])
            code="""
                const {path,outside,testReadOnly}=Request.Json, io=System.IO;
                const folder=new io.DirectoryInfo(path+"/work");
                const initial=folder.Exists;
                folder.Create();
                const child=folder.CreateSubdirectory("nested/deep");
                const file=new io.FileInfo(path+"/original.txt");
                const copied=file.CopyTo(child.FullName+"/copy.txt");
                const blocked=[];
                for(const call of [()=>copied.CopyTo(path+"/collision.txt"),
                    ()=>file.CopyTo(outside,true),()=>file.CopyTo(path+"/redirect.txt",true),
                    ()=>DirectoryInfo(path).Delete(true),()=>DirectoryInfo(path+"/configured").MoveTo(path+"/other"),
                    ()=>folder.Delete(),...(testReadOnly?[()=>file.CopyTo(path+"/read-only.txt",true)]:[])]){
                  try { call(); blocked.push(false); }
                  catch(error) { blocked.push(true); }
                }
                folder.MoveTo(path+"/renamed");
                const staged=FileInfo(path+"/renamed/nested/deep/copy.txt");
                const receipt=[staged.Length,folder.Name,folder.FullName,folder.ToString()];
                const replaced=staged.CopyTo(path+"/collision.txt",true);
                file.MoveTo(path+"/finished.txt");
                folder.Delete(true);
                const missing=FileInfo(path+"/missing.txt");
                missing.Delete();
                return {initial,created:child.Name,blocked,receipt,replaced:replaced.Length,
                        file:[file.Name,file.Exists,missing.Exists],removed:!folder.Exists};
            """
            hook=self.save(code=code)
            test_read_only=os.geteuid()!=0
            raw=json.dumps({"path":str(watched),"outside":str(outside),"testReadOnly":test_read_only}).encode()
            self.assertEqual(self.call(raw=raw,headers={"Content-Type":"application/json"})[0],401)
            self.assertFalse((watched/"work").exists())
            status,_,body=self.call(raw=raw,headers={"Content-Type":"application/json",
                                                    "X-Webhook-Token":hook["credential"]})
            self.assertEqual(status,200,body)
            self.assertEqual(json.loads(body),{
                "initial":False,"created":"deep","blocked":[True]*(7 if test_read_only else 6),
                "receipt":[8,"renamed",str(watched/"renamed")+"/",str(watched/"renamed")],
                "replaced":8,"file":["finished.txt",True,False],"removed":True,
            })
            self.assertEqual((watched/"collision.txt").read_text(),"original")
            self.assertEqual(locked.read_text(),"read only")
            self.assertEqual((watched/"finished.txt").read_text(),"original")
            self.assertFalse((watched/"original.txt").exists())
            self.assertFalse((watched/"renamed").exists())
            self.assertTrue((watched/"configured").is_dir())
            self.assertTrue((watched/"redirect.txt").is_symlink())
            self.assertEqual(outside.read_text(),"outside")

    def test_timestamps_and_attributes_persist_without_touching_protected_paths(self):
        # An indexer can read a regular scratch file and change its last access time.
        suffix = ".noindex" if sys.platform == "darwin" else ""
        with tempfile.TemporaryDirectory(suffix=suffix) as scratch:
            root=Path(scratch).resolve()
            watched=root/"watched"
            (watched/"subdirectory").mkdir(parents=True)
            file=watched/"some.txt"
            file.write_text("source")
            outside=root/"outside.txt"
            outside.write_text("outside")
            (watched/"redirect.txt").symlink_to(outside)
            os.link(outside,watched/"shared.txt")
            with closing(self.db()) as con,con:
                con.execute("CREATE TABLE libraries(id INTEGER PRIMARY KEY,path TEXT,enabled INTEGER)")
                con.execute("INSERT INTO libraries VALUES(1,?,1)",(str(watched),))
            code="""
                const {path,outside}=Request.Json;
                const io=System.IO, file=new io.FileInfo(path+"/some.txt"), dir=DirectoryInfo(path+"/subdirectory");
                const initial=file.CreationTimeUtc.getTime();
                file.LastWriteTime=new Date(1577934245123);
                file.LastAccessTimeUtc=new Date(1614834367987);
                const times=[file.LastWriteTimeUtc.getTime(),file.LastAccessTime.getTime(),file.CreationTimeUtc.getTime()];
                file.UnixFileMode=io.UnixFileMode.None;
                const zero=file.UnixFileMode;
                file.UnixFileMode=io.UnixFileMode.UserRead|io.UnixFileMode.UserWrite|io.UnixFileMode.GroupRead;
                file.IsReadOnly=true;
                const locked=[file.IsReadOnly,file.UnixFileMode];
                file.IsReadOnly=false;
                file.Attributes=io.FileAttributes.Hidden;
                file.CreationTimeUtc=new Date(1546300800555);
                dir.LastWriteTime=new Date(2020,8,13,12,26,40,1);
                const blocked=[];
                for(const name of [outside,path+"/redirect.txt",path+"/shared.txt",path]){
                  try {
                    const target=name===path?DirectoryInfo(name):FileInfo(name);
                    target.UnixFileMode=0;
                    blocked.push(false);
                  } catch(error) { blocked.push(true); }
                }
                const persisted=FileInfo(file.FullName);
                return {initial,times,zero,locked,mode:persisted.UnixFileMode,attr:persisted.Attributes,
                        creation:persisted.CreationTime.getTime(),dir:dir.LastWriteTimeUtc.getTime(),blocked};
            """
            hook=self.save(code=code)
            mode_before=stat.S_IMODE(outside.stat().st_mode)
            with patch.dict(os.environ,{"TZ":"UTC"}):
                status,_,body=self.call(raw=json.dumps({"path":str(watched),"outside":str(outside)}).encode(),
                    headers={"Content-Type":"application/json","X-Webhook-Token":hook["credential"]})
            self.assertEqual(status,200,body)
            actual=json.loads(body)
            darwin=sys.platform=="darwin"
            initial=actual.pop("initial")
            self.assertEqual(actual,{
                "times":[1577934245123,1614834367987,initial if darwin else 1577934245123],
                "zero":0,"locked":[True,0o440],"mode":0o640,"attr":2 if darwin else 128,
                "creation":1546300800555,"dir":1600000000001,"blocked":[True]*4,
            })
            self.assertEqual(stat.S_IMODE(file.stat().st_mode),0o640)
            self.assertEqual(file.stat().st_atime_ns//1_000_000,1614834367987)
            self.assertEqual(stat.S_IMODE(outside.stat().st_mode),mode_before)
            self.assertEqual(file.read_text(),"source")

    def test_scoped_streams_preserve_bytes_and_close_after_timeout(self):
        with tempfile.TemporaryDirectory() as scratch:
            root=Path(scratch).resolve()
            watched=root/"library"
            watched.mkdir()
            outside=root/"outside"
            outside.write_bytes(b"protected")
            (watched/"link").symlink_to(outside)
            os.link(outside,watched/"shared")
            with closing(self.db()) as con,con:
                con.execute("CREATE TABLE libraries(id INTEGER PRIMARY KEY,path TEXT,enabled INTEGER)")
                con.execute("INSERT INTO libraries VALUES(1,?,1)",(str(watched),))
            code=r"""
                const {path,outside,expire}=Request.Json, io=System.IO;
                const file=FileInfo(path+"/result.dat");
                if (expire) {
                  const held=file.OpenWrite();
                  held.WriteByte(55);
                  while(true){}
                }
                const stream=file.Create();
                stream.Write(new Uint8Array([21,0,255,127,70]),1,3);
                stream.Seek(-1,io.SeekOrigin.End);
                stream.WriteByte(13);
                stream.Position=0;
                const buffer=new Uint8Array(5);
                const length=stream.Read(buffer,1,4);
                const atEnd=stream.ReadByte();
                stream.Close();
                const fileText=FileInfo(path+"/note.txt");
                const writer=fileText.CreateText();
                writer.NewLine="\r\n";
                writer.WriteLine("café");
                writer.Dispose();
                const append=fileText.AppendText();
                append.AutoFlush=true;
                append.WriteLine("résumé");
                append.Close();
                const reader=fileText.OpenText();
                const text=[reader.Peek(),reader.ReadLine(),reader.ReadToEnd(),reader.EndOfStream];
                const blocked=[];
                for(const bad of [outside,path+"/link",path+"/shared"]){
                  try { FileInfo(bad).Create().Close(); blocked.push(false); }
                  catch(error) { blocked.push(true); }
                }
                return {buffer:Array.from(buffer),length,atEnd,text,blocked,closed:stream.CanRead};
            """
            hook=self.save(code=code,timeout=2)
            headers={"Content-Type":"application/json","X-Webhook-Token":hook["credential"]}
            payload={"path":str(watched),"outside":str(outside)}
            timeout=self.call(raw=json.dumps(dict(payload,expire=True)).encode(),headers=headers)
            self.assertEqual(timeout[0],504)
            self.assertEqual((watched/"result.dat").read_bytes(),bytes([55]))
            status,_,body=self.call(raw=json.dumps(payload).encode(),headers=headers)
            self.assertEqual(status,200,body)
            self.assertEqual(json.loads(body),{
                "buffer":[0,0,255,13,0],"length":3,"atEnd":-1,"text":[99,"café","résumé\n",True],
                "blocked":[True]*3,"closed":False,
            })
            self.assertEqual((watched/"result.dat").read_bytes(),bytes([0,255,13]))
            self.assertEqual((watched/"note.txt").read_bytes(),"café\r\nrésumé\n".encode())
            self.assertEqual(outside.read_bytes(),b"protected")

    def test_typed_stream_options_and_async_io_remain_scoped(self):
        with tempfile.TemporaryDirectory() as scratch:
            watched=Path(scratch).resolve()
            with closing(self.db()) as con,con:
                con.execute("CREATE TABLE libraries(id INTEGER PRIMARY KEY,path TEXT,enabled INTEGER)")
                con.execute("INSERT INTO libraries VALUES(1,?,1)",(str(watched),))
            code=r"""
                const io=System.IO, path=Request.Json.path, utf=System.Text.Encoding.UTF8;
                const options=new io.FileStreamOptions();
                const defaults=[options.Mode,options.Access,options.Share,options.BufferSize,
                                options.Options,options.PreallocationSize,options.UnixCreateMode];
                options.Mode=io.FileMode.Create;
                options.Access=io.FileAccess.ReadWrite;
                options.Options=io.FileOptions.Asynchronous|io.FileOptions.DeleteOnClose;
                options.PreallocationSize=8192;
                const temp=FileInfo(path+"/temp"), handle=temp.Open(options);
                const length=handle.Length;
                const bytes=utf.GetBytes("café");
                handle.WriteAsync(bytes,0,bytes.Length).GetAwaiter().GetResult();
                if (Request.Json.expire) {
                  handle.FlushAsync().Wait();
                  while(true){}
                }
                handle.Position=0;
                const target=FileInfo(path+"/copied"), output=target.Create();
                handle.CopyToAsync(output,2).GetAwaiter().GetResult();
                output.DisposeAsync().AsTask().Wait();
                const existed=FileInfo(temp.FullName).Exists;
                const isAsync=handle.IsAsync;
                handle.DisposeAsync().GetAwaiter().GetResult();
                const reader=target.OpenRead(), result=utf.GetBytes("?????");
                const count=reader.ReadAsync(result,0,result.Length).Result;
                reader.Close();
                const text=target.OpenText();
                const line=text.ReadToEndAsync().Result;
                text.Dispose();
                const pathname=FileInfo(path+"/claimed");
                const original=pathname.Open(options);
                original.WriteByte(24);
                pathname.MoveTo(path+"/renamed");
                const replacement=FileInfo(path+"/claimed").Create();
                replacement.WriteByte(99);
                replacement.Close();
                original.Close();
                return {defaults,length,existed,isAsync,removed:!FileInfo(temp.FullName).Exists,
                        count,value:utf.GetString(result,0,count),line};
            """
            hook=self.save(code=code,timeout=2)
            headers={"Content-Type":"application/json","X-Webhook-Token":hook["credential"]}
            expired=json.dumps({"path":str(watched),"expire":True}).encode()
            self.assertEqual(self.call(raw=expired,headers=headers)[0],504)
            self.assertFalse((watched/"temp").exists())
            status,_,body=self.call(raw=json.dumps({"path":str(watched)}).encode(),headers=headers)
            self.assertEqual(status,200,body)
            self.assertEqual(json.loads(body),{
                "defaults":[3,1,1,4096,0,0,None],"length":0,"existed":True,"isAsync":True,"removed":True,
                "count":5,"value":"café","line":"café",
            })
            self.assertEqual((watched/"copied").read_bytes(),"café".encode())
            self.assertEqual((watched/"renamed").read_bytes(),bytes([24]))
            self.assertEqual((watched/"claimed").read_bytes(),bytes([99]))

    def test_filestream_buffering_tracks_logical_and_published_bytes(self):
        with tempfile.TemporaryDirectory() as scratch:
            watched=Path(scratch).resolve()
            with closing(self.db()) as con,con:
                con.execute("CREATE TABLE libraries(id INTEGER PRIMARY KEY,path TEXT,enabled INTEGER)")
                con.execute("INSERT INTO libraries VALUES(1,?,1)",(str(watched),))
            code="""
                const io=System.IO, utf=System.Text.Encoding.UTF8, path=Request.Json.path;
                const options=new io.FileStreamOptions();
                options.Mode=io.FileMode.Create;
                options.Access=io.FileAccess.ReadWrite;
                options.Share=io.FileShare.ReadWrite;
                options.BufferSize=4;
                const file=FileInfo(path+"/buffer.dat"), writer=file.Open(options);
                const prefix=utf.GetBytes("abc");
                writer.Write(prefix,0,prefix.Length);
                const state=()=>[writer.Position,writer.Length,FileInfo(file.FullName).Length];
                const seen=[state()];
                writer.WriteByte(100);
                seen.push(state());
                writer.FlushAsync().Wait();
                seen.push(state());
                options.Mode=io.FileMode.Open;
                options.Access=io.FileAccess.Read;
                const reader=FileInfo(file.FullName).Open(options);
                const first=reader.ReadByte();
                writer.Position=1;
                writer.WriteByte(90);
                writer.Flush();
                reader.Position=1;
                const cached=reader.ReadByte();
                reader.Position=1;
                reader.Flush();
                const published=reader.ReadByte();
                reader.Close();
                writer.Close();
                options.Mode=io.FileMode.Create;
                options.Access=io.FileAccess.Write;
                options.BufferSize=1;
                const unbuffered=FileInfo(path+"/direct.dat").Open(options);
                unbuffered.WriteByte(8);
                const direct=FileInfo(path+"/direct.dat").Length;
                unbuffered.Close();
                return {seen,first,cached,published,direct};
            """
            hook=self.save(code=code)
            status,_,body=self.call(raw=json.dumps({"path":str(watched)}).encode(),headers={
                "Content-Type":"application/json","X-Webhook-Token":hook["credential"]})
            self.assertEqual(status,200,body)
            self.assertEqual(json.loads(body),{
                "seen":[[3,3,0],[4,4,3],[4,4,4]],"first":97,"cached":98,"published":90,"direct":1,
            })
            self.assertEqual((watched/"buffer.dat").read_bytes(),b"aZcd")
            self.assertEqual((watched/"direct.dat").read_bytes(),bytes([8]))

    def test_canceled_stream_tasks_leave_unstarted_io_untouched(self):
        with tempfile.TemporaryDirectory() as scratch:
            watched=Path(scratch).resolve()
            (watched/"source").write_bytes(b"abcdef")
            with closing(self.db()) as con,con:
                con.execute("CREATE TABLE libraries(id INTEGER PRIMARY KEY,path TEXT,enabled INTEGER)")
                con.execute("INSERT INTO libraries VALUES(1,?,1)",(str(watched),))
            code="""
                const t=System.Threading, utf=System.Text.Encoding.UTF8, path=Request.Json.path;
                const canceled=new t.CancellationTokenSource(), events=[];
                const registered=canceled.Token.Register(()=>events.push("removed"));
                registered.Dispose();
                const linked=t.CancellationTokenSource.CreateLinkedTokenSource(canceled.Token);
                linked.Token.Register(()=>events.push("linked"));
                canceled.Token.Register(()=>events.push("parent"));
                canceled.Cancel();
                const reader=FileInfo(path+"/source").OpenRead(), bytes=utf.GetBytes("????");
                const read=reader.ReadAsync(bytes,0,bytes.Length,linked.Token);
                const errors=[];
                try { read.GetAwaiter().GetResult(); }
                catch(error) { errors.push(error.name); }
                try { read.Wait(); }
                catch(error) { errors.push(error.name,error.InnerException.name); }
                const untouched=[reader.Position,utf.GetString(bytes)];
                const target=FileInfo(path+"/copied"), writer=target.Create();
                const blocked=writer.WriteAsync(bytes,0,bytes.Length,canceled.Token);
                const copySource=new t.CancellationTokenSource();
                const write=writer.Write.bind(writer);
                writer.Write=(buffer,offset,count)=>{write(buffer,offset,count);copySource.Cancel()};
                const copy=reader.CopyToAsync(writer,3,copySource.Token);
                const ended=[reader.Position,writer.Position,writer.Length,FileInfo(target.FullName).Length];
                const flush=writer.FlushAsync(canceled.Token);
                const unpublished=FileInfo(target.FullName).Length;
                writer.Close();reader.Close();
                const timer=new t.CancellationTokenSource(System.TimeSpan.FromSeconds(60));
                const reset=timer.TryReset();
                timer.CancelAfter(System.TimeSpan.Zero);
                const flags=task=>[task.Status,task.IsCanceled,task.IsCompleted,task.IsFaulted,task.Exception];
                return {events,errors,untouched,ended,unpublished,states:[read,blocked,copy,flush].map(flags),
                        timed:[reset,timer.Token.IsCancellationRequested,timer.TryReset()]};
            """
            hook=self.save(code=code)
            status,_,body=self.call(raw=json.dumps({"path":str(watched)}).encode(),headers={
                "Content-Type":"application/json","X-Webhook-Token":hook["credential"]})
            self.assertEqual(status,200,body)
            self.assertEqual(json.loads(body),{
                "events":["parent","linked"],"errors":["TaskCanceledException","AggregateException","TaskCanceledException"],
                "untouched":[0,"????"],"ended":[3,3,3,0],"unpublished":0,
                "states":[[6,True,True,False,None]]*4,"timed":[True,True,False],
            })
            self.assertEqual((watched/"copied").read_bytes(),b"abc")

    def test_outbound_http_content_headers_and_origin_controls(self):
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
                elif self.path=="/bytes":
                    self.send_response(200)
                elif self.path=="/fixed-length":
                    self.send_response(200)
                    self.send_header("Content-Length","7")
                else:
                    self.send_response(404)
                    self.send_header("X-Fixture","first")
                    self.send_header("X-Fixture","second")
                    self.send_header("Content-Type","text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"\x00\xff" if self.path=="/bytes" else b"fixture")

            def do_POST(self):
                body=self.rfile.read(int(self.headers["Content-Length"])).decode()
                result=json.dumps([self.headers.get("Content-Type"),body]).encode()
                self.send_response(201)
                self.end_headers()
                self.wfile.write(result)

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
            const {base,foreign}=Request.Json;
            http.DefaultRequestHeaders.Add("Authorization","Bearer fixture");
            const message = http.GetAsync(base+"/redirect").Result;
            const json = http.PostAsync(base+"/json",JsonContent({title:"<é+>"})).GetAwaiter().GetResult();
            const form = http.PostAsync(base+"/form",FormUrlEncodedContent([["name","two words"],["name","t'"]])).Result;
            const wrong = http.GetStringAsync(base+"/missing");
            const result = {
              status: [message.StatusCode,message.IsSuccessStatusCode,message.Headers.GetValues("x-fixture"),
                message.Content.Headers.ContentType.MediaType,message.Content.ReadAsStringAsync().Result],
              json:JSON.parse(json.Content.ReadAsStringAsync().Result),
              form:JSON.parse(form.Content.ReadAsStringAsync().Result),
              raw: http.GetByteArrayAsync(base+"/bytes").Result,
              fixed: http.GetStringAsync(base+"/fixed-length").Result,
              rejected:[wrong.IsFaulted],
              global:typeof globalThis.__noctifluxWebhookRequest
            };
            for(const uri of [foreign+"/destination",base+"/leave",base+"/large"]){
              try { http.GetAsync(uri).Result; }
              catch(error) { result.rejected.push(error.message); }
            }
            return result;
        """
        hook=self.save(code=code,httpOrigins=[origin,origin+"/"])
        headers={"Content-Type":"application/json","X-Webhook-Token":hook["credential"]}
        self.assertEqual(self.call(raw=raw,headers={"Content-Type":"application/json"})[0],401)
        self.assertEqual(received,[])
        # Older editor clients omit the outbound setting when updating a hook.
        self.save(id=hook["id"],code=code)
        status,_,body=self.call(raw=raw,headers=headers)
        self.assertEqual(status,200,body)
        denied="Outbound HTTP origin is not allowed for this webhook"
        self.assertEqual(json.loads(body),{
            "status":[404,False,["first","second"],"text/plain","fixture"],
            "json":["application/json; charset=utf-8",r'{"title":"\u003C\u00E9\u002B\u003E"}'],
            "form":["application/x-www-form-urlencoded","name=two+words&name=t%27"],"raw":[0,255],"fixed":"fixture",
            "rejected":[True,denied,denied,"Outbound HTTP response exceeds 1 MiB"],"global":"undefined",
        })
        self.assertIn(("/redirect","Bearer fixture"),received)
        self.assertIn(("/missing",None),received)
        self.assertFalse(any(path=="/destination" for path,_ in received))
        with closing(self.db()) as con:
            self.assertEqual(hooks.snapshot(con,True)[0]["httpOrigins"],[origin])
        self.save(id=hook["id"],code='return http.GetAsync(Request.Json.base).IsFaulted;',httpOrigins=[])
        self.assertEqual(self.call(raw=raw,headers=headers)[2],b"true")
    def test_hmac_form_and_modes(self):
        result=self.save(auth="Signature",method="PUT",mode="Text",code="return Request.Form.name;")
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
