import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import failure_flows
import native_notifications as native
import notification_delivery


class Reply(io.BytesIO):
    status=200


class NotificationTests(unittest.TestCase):

    def test_recover_handler_retains_local_history_identity_and_new_default(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("CREATE TABLE jobs(id,name,flow,status,stage); CREATE TABLE events(job,message)")
            failure_flows.setup(con)
            def change(**obj):
                with con:
                    failure_flows.configure(con,obj)

            old_steps=[{"action":"Notify","message":"Literal {{braces}}"}]
            new_steps=[{"action":"Log","message":"Replacement"}]
            change(name="Original",steps=old_steps,default=True)
            handler=con.execute("SELECT id FROM failure_flows").fetchone()[0]
            change(id=handler,name="Edited",steps=new_steps,default=True)
            exported=native.export_handler(con,handler)
            change(action="delete",id=handler)
            deleted=con.execute("SELECT id FROM deleted_failure_flows").fetchone()[0]
            change(name="New default",steps=new_steps,default=True)
            change(action="recover",id=deleted)
            recovered,default=con.execute("SELECT id,is_default FROM failure_flows WHERE name='Edited'").fetchone()
            self.assertEqual(default,0)
            self.assertEqual(native.export_handler(con,recovered),exported)
            docs,_,stamp=native.revision_catalog(con,recovered)
            self.assertEqual(docs,[{"name":"Original","Steps":old_steps}])
            change(action="restore",id=recovered,index=0,stamp=stamp)
            self.assertEqual(json.loads(native.handler_state(con,recovered)[1]),old_steps)
            with self.assertRaises(native.RevisionConflict):
                change(action="restore",id=recovered,index=0,stamp=stamp)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM deleted_failure_flows").fetchone()[0],0)
            self.assertEqual(con.execute("SELECT name FROM failure_flows WHERE is_default=1").fetchone()[0],"New default")

    def test_restore_applies_to_future_failures_and_preserves_pending_runs(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("CREATE TABLE jobs(id,name,flow,status,stage); CREATE TABLE events(job,message)")
            failure_flows.setup(con)
            with con:
                failure_flows.configure(con,dict(name="Source",steps=[dict(action="Notify",message="Current message")],default=False))
            doc=native.export_handler(con,1)
            earlier=json.loads(json.dumps(doc))
            earlier["name"]="Earlier handler"
            action=next(part for part in earlier["steps"] if "message" in part["settings"])
            action["settings"]["message"]="Earlier message"
            with con:
                native.import_handler(con,doc,[earlier])
            handler=con.execute("SELECT handler FROM native_failure_imports").fetchone()[0]
            with con:
                failure_flows.configure(con,dict(action="default",id=handler))
            def fail(job):
                with con:
                    con.execute("INSERT INTO jobs VALUES(?,?,'Fixture','Running','Start')",(job,job+".txt"))
                    con.execute("UPDATE jobs SET status='Failed',stage='Failed' WHERE id=?",(job,))
            fail("pending")
            _,_,stamp=native.revision_catalog(con,handler)
            with con:
                failure_flows.configure(con,dict(action="restore",id=handler,index=0,stamp=stamp))
            self.assertEqual(native.export_handler(con,handler),earlier)
            fail("new")
            failure_flows.tick(con)
            self.assertEqual(con.execute("SELECT job,message FROM notifications ORDER BY id").fetchall(),
                             [("pending","Current message"),("new","Earlier message")])

    def test_notification_matches_reference_failed_job(self):
        reason = "Could not process {file.name} ({missing})"
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("CREATE TABLE jobs(id,name,flow,status,stage); CREATE TABLE events(job,message)")
            failure_flows.setup(con)
            native.setup(con)
            local = [{"action":"Notify","message":"{FailureReason}"}]
            handler = con.execute("INSERT INTO failure_flows(name,steps,is_default) VALUES(?,?,1)",
                                  ("Reference notification",json.dumps(local))).lastrowid
            for job in ("local","exported"):
                if job == "exported":
                    steps = native.compile_handler(native.export_handler(con,handler))
                    con.execute("UPDATE failure_flows SET steps=?",(json.dumps(steps),))
                con.execute("INSERT INTO jobs VALUES(?,?,?,'Running','FailFlow')",(job,"faildispatch.txt","Fixture"))
                con.execute("UPDATE jobs SET status='Failed',stage=? WHERE id=?",(reason,job))
                con.commit()
                failure_flows.tick(con)
            self.assertEqual(con.execute("SELECT title,message,severity FROM notifications ORDER BY id").fetchall(),
                             [("Reference notification","Could not process faildispatch.txt ()","Information")]*2)
            self.assertEqual(con.execute("SELECT DISTINCT reason FROM failure_runs").fetchall(),[(reason,)])

    def test_pushbullet_routes_after_durable_delivery(self):
        def edge(port,target):
            return {"input":1,"output":port,"target":target}
        parts = [{"id":"entry","element":"flow.failure_input","links":[edge(1,"push")]},
                 {"id":"push","element":"notify.pushbullet",
                  "settings":{"title":"Failed","message":"{Filename}"},
                  "links":[edge(1,"sent"),edge(2,"failed")]}]
        for label in ("sent","failed"):
            parts.append({"id":label,"element":"log.write",
                          "settings":{"message":label,"log_type":2}})
        steps = native.compile_handler({"kind": "failure","steps":parts})
        with tempfile.TemporaryDirectory() as directory:
            def db():
                return sqlite3.connect(Path(directory)/"queue")
            with closing(db()) as con:
                con.executescript("CREATE TABLE jobs(id,name,flow,status,stage);CREATE TABLE events(job,message)")
                failure_flows.setup(con)
                for job in ("success","failure"):
                    con.execute("INSERT INTO failure_runs(job,handler,steps,filename) VALUES(?,?,?,?)",
                                (job,"Fixture",json.dumps(steps),"clip.txt"))
                con.commit()
                failure_flows.tick(con)
                self.assertEqual(failure_flows.tick(con),0)
            with patch.object(native,"send",side_effect=["Delivered","Delivery failed"]) as send:
                self.assertTrue(notification_delivery.dispatch(db))
                self.assertTrue(notification_delivery.dispatch(db))
                self.assertFalse(notification_delivery.dispatch(db))
                self.assertEqual(send.call_count,2)
            with closing(db()) as con:
                failure_flows.tick(con)
                self.assertEqual(failure_flows.tick(con),0)
                self.assertEqual(con.execute("SELECT job,message FROM events WHERE message LIKE '%Info:%' ORDER BY rowid").fetchall(),
                                 [("success","Fixture · Info: sent"),("failure","Fixture · Info: failed")])
                self.assertEqual(con.execute("SELECT DISTINCT status FROM failure_runs").fetchall(),[("Complete",)])

    def test_local_export_preserves_identity_until_deletion(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.execute("CREATE TABLE jobs(id,name,flow,status,stage)")
            failure_flows.setup(con)
            native.setup(con)
            steps = [{"action":"Log","message":"Failed {FlowName}"},
                     {"action":"Notify","message":"{FailureReason}"}]
            def create():
                return con.execute("INSERT INTO failure_flows(name,steps,is_default) VALUES(?,?,0)",
                                   ("Local handler",json.dumps(steps))).lastrowid
            handler = create()
            doc = native.export_handler(con,handler)
            compiled = native.compile_handler(doc)
            self.assertEqual([s["model"]["message"] for s in compiled],[s["message"] for s in steps])
            con.execute("UPDATE failure_flows SET name='Renamed'")
            failure_flows.setup(con)
            edited = native.export_handler(con,handler)
            self.assertEqual(edited["id"],doc["id"])
            self.assertEqual([p["id"] for p in edited["steps"]],[p["id"] for p in doc["steps"]])
            con.execute("DELETE FROM failure_flows")
            self.assertNotEqual(native.export_handler(con,create())["id"],doc["id"])

    def test_chained_actions_follow_connections(self):
        def link(target):
            return [{"input":1,"output":1,"target":target}]
        start={"id":"start","element":"flow.failure_input","links":link("first")}
        first={"id":"first","element":"notify.desk",
               "settings":{"title":"Local"},"links":link("second")}
        second={"id":"second","element":"notify.discord",
                "settings":{"message":"{FailureReason}"}}
        doc={"kind": "failure","steps":[second,start,first]}
        self.assertEqual([s["provider"] for s in native.compile_handler(doc)],["Local","Discord"])
        second["links"]=link("first")
        with self.assertRaisesRegex(ValueError,"cycle"):
            native.compile_handler(doc)
        first["links"]=[]
        with self.assertRaisesRegex(ValueError,"Disconnected"):
            native.compile_handler(doc)

    def test_failed_assignment_routes_to_recovery(self):
        from native_variables import SET
        def link(target,port=1):
            return {"input":1,"output":port,"target":target}
        parts=[{"id":"in","element":"flow.failure_input","links":[link("set")]},
               {"id":"set","element":SET,"settings":{"variable":"{Filename}","value":"ok"},
                "links":[link("normal")],"error_link":link("recover",-1)}]
        for name in ("normal","recover"):
            parts.append({"id":name,"element":"notify.desk","settings":{"title":name}})
        steps=native.compile_handler({"kind":"failure","steps":parts})
        failure_flows.validate(steps)
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("CREATE TABLE jobs(id,name,flow,status,stage); CREATE TABLE events(job,message)")
            failure_flows.setup(con)
            for filename in ("invalid name","valid"):
                con.execute("INSERT INTO failure_runs(job,handler,steps,filename) VALUES(?,?,?,?)",
                            (filename,"Test",json.dumps(steps),filename))
            con.commit()
            failure_flows.tick(con)
            self.assertEqual(con.execute("SELECT job,title FROM notifications ORDER BY id").fetchall(),
                             [("invalid name","recover"),("valid","normal")])
            self.assertEqual(con.execute("SELECT DISTINCT status FROM failure_runs").fetchall(),[("Complete",)])

    def test_unknown_destination_and_optional_reason(self):
        with patch.dict(os.environ,{},clear=True):
            self.assertEqual(native.send("Discord","title","message",{}),"Destination missing")
        template="A{{ if FailureReason }}: {{ FailureReason }}{{ end }}"
        self.assertEqual(native.render(template,dict(FailureReason="")),"A")
        self.assertEqual(native.render(template,dict(FailureReason="bad")),"A: bad")
        self.assertEqual(native.render("{file.path}",{"file.path":"hello{FlowName}"}),"hello{FlowName}")
