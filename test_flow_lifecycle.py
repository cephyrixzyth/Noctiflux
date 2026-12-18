import json
import sqlite3
import unittest
from uuid import uuid4

import flow_lifecycle as lifecycle


class FlowLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.con=sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.con.executescript("""
            CREATE TABLE flows(id INTEGER PRIMARY KEY,name TEXT,steps TEXT);
            CREATE TABLE revisions(flow,revision,name,steps);
            CREATE TABLE libraries(flow_id);
            CREATE TABLE drop_flows(flow INTEGER PRIMARY KEY,uid,extensions,max_bytes,preview_mode);
            CREATE TRIGGER drop_remove_flow AFTER DELETE ON flows BEGIN DELETE FROM drop_flows WHERE flow=OLD.id; END;
            CREATE TABLE audit_objects(kind TEXT,object_key TEXT,uid TEXT UNIQUE,PRIMARY KEY(kind,object_key));
        """)
        lifecycle.setup(self.con)

    def test_library_and_subflow_usage_and_publication_recovery(self):
        con=self.con
        with con:
            key=lifecycle.create(con,"Child",json.dumps(["Copy file"]))
            con.execute("INSERT INTO libraries VALUES(?)",(key,))
        with self.assertRaisesRegex(lifecycle.Conflict,"in use"),con:
            lifecycle.remove(con,key,0)
        with con:
            con.execute("DELETE FROM libraries")
            parent=lifecycle.create(con,"Parent",json.dumps({"nodes":[{"id":"call","subflow":key}]}))
        with self.assertRaisesRegex(lifecycle.Conflict,"in use"),con:
            lifecycle.remove(con,key,0)
        with con:
            lifecycle.remove(con,parent,0)
        pub=(key,str(uuid4()),'["mp3"]',12000,2)
        with con:
            con.execute("INSERT INTO drop_flows VALUES(?,?,?,?,?)",pub)
        with con:
            lifecycle.remove(con,key,0)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM drop_flows").fetchone()[0],0)
        with con:
            other=lifecycle.create(con,"Next",json.dumps(["Copy file"]))
        self.assertGreater(other,max(key,parent))
        with con:
            lifecycle.recover(con,key)
        self.assertEqual(con.execute("SELECT * FROM drop_flows").fetchone(),pub)
