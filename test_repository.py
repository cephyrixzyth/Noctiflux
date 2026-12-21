import base64
import hashlib
import json
import sqlite3
import unittest
from pathlib import Path
import graph
import repository


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE flows(id INTEGER PRIMARY KEY,name,steps)')
        repository.setup(self.db)

    def resource(self,raw,expected):
        return dict(action='publish',kind='resource',name='Watermark',expected=expected,filename='image.png',
                    digest=hashlib.sha256(raw).hexdigest(),contents=base64.b64encode(raw).decode())

    def test_immutable_versions_and_conflicts(self):
        key=repository.save(self.db,self.resource(b'one',0))
        repository.save(self.db,self.resource(b'two',1))
        with self.assertRaisesRegex(ValueError,'version changed'):
            repository.save(self.db,self.resource(b'late',1))
        self.assertEqual(repository.version_record(self.db,key,1)[-1],b'one')
        self.assertEqual(repository.version_record(self.db,key,2)[-1],b'two')
        self.assertEqual(len(repository.snapshot(self.db)[0]['versions']),2)
        self.db.execute("UPDATE repository_versions SET body=X'00' WHERE version=2")
        with self.assertRaisesRegex(ValueError,'checksum'):
            repository.version_record(self.db,key,2)

    def test_legacy_resource_uses_persistent_uid_after_upgrade(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE repository_items(id INTEGER PRIMARY KEY, kind TEXT NOT NULL,
                name TEXT NOT NULL COLLATE NOCASE, UNIQUE(kind,name));
            CREATE TABLE repository_versions(item INTEGER NOT NULL, version INTEGER NOT NULL,
                filename TEXT NOT NULL, digest TEXT NOT NULL, body BLOB NOT NULL,
                created TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(item,version));
            INSERT INTO repository_items(id,kind,name) VALUES(1,'resource','Existing');
        """)
        contents = b"original"
        db.execute("INSERT INTO repository_versions(item,version,filename,digest,body) VALUES(1,1,?,?,?)",
                   ("original.png",hashlib.sha256(contents).hexdigest(),contents))
        repository.setup(db)
        uid = repository.resources(db)[0][1]
        self.assertTrue(uid)
        repository.setup(db)
        self.assertEqual(repository.resources(db)[0][1], uid)
        self.assertEqual(repository.version_record(db,1,1)[-1], contents)

    def test_invalid_contents_roll_back_publication(self):
        with self.assertRaisesRegex(ValueError,'checksum'):
            repository.save(self.db,dict(self.resource(b'one',0),digest='incorrect'))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM repository_items").fetchone()[0],0)

    def test_republished_output_template_keeps_bindings_and_accepts_new_folder(self):
        import interchange
        from unittest.mock import patch
        placeholder = {"start":"end","nodes":[{"id":"end","native":interchange.OUTPUT_PATH,
                                                "model":{},"ports":{}}]}
        doc = interchange.to_native("Example",placeholder)
        doc["properties"]["fields"] = [{"Name":"output","Type":5,"Options":["video"]}]
        mapping = json.dumps({"/first":"/tmp/first","/second":"/tmp/second"})
        with patch.dict("os.environ",NOCTIFLUX_NATIVE_PATH_MAP=mapping):
            first = repository.resolve_output_path(interchange.from_native(doc)["steps"],
                                                   {"outputMode":"Save to Folder","outputFolder":"/first"})
            self.db.execute("INSERT INTO flows VALUES(1,?,?)",("First",json.dumps(first)))
            key = repository.save(self.db,dict(action="publish",kind="template",name="Saved",flow=1,expected=0))
            digest = repository.snapshot(self.db)[0]["versions"][0]["digest"]
            created = repository.save(self.db,dict(action="instantiate",id=key,version=1,digest=digest,
                                                    outputMode="Save to Folder",outputFolder="/second"))
            second = json.loads(self.db.execute("SELECT steps FROM flows WHERE id=?",(created,)).fetchone()[0])
        original = first["blueprint"]
        updated = second["blueprint"]
        self.assertEqual(updated["properties"]["fields"],original["properties"]["fields"])
        self.assertEqual([p["Uid"] for p in updated["steps"]],[p["Uid"] for p in original["steps"]])
        uid = next(f["FlowElementField"].split(".")[0] for f in updated["properties"]["fields"]
                   if f["Name"]=="Destination_Folder")
        for document,folder in ((original,"/first"),(updated,"/second")):
            move = next(p for p in document["steps"] if p["Uid"]==uid)
            self.assertEqual(move["settings"]["destination_path"],folder)

    def test_goto_targets_remain_private_to_each_template_install(self):
        import interchange as ff
        from uuid import uuid4
        child_uid = str(uuid4())
        child = ff.to_native("Child",["Copy file"])
        child["Uid"] = child_uid
        parent = ff.to_native("Parent",{"start":"goto","nodes":[dict(id="goto",native=ff.GOTO_FLOW,
                            model={"blueprint":{"Uid":child_uid,"Name":"Child"}},ports={})]})
        parent["Uid"] = str(uuid4())
        for i,doc in enumerate((child,parent),1):
            self.db.execute("INSERT INTO flows VALUES(?,?,?)",(i,doc["Name"],json.dumps(ff.from_native(doc)["steps"])))
        key = repository.save(self.db,dict(action="publish",kind="template",name="Branch",flow=2,expected=0))
        digest = repository.snapshot(self.db)[0]["versions"][0]["digest"]
        options = dict(action="instantiate",id=key,version=1,digest=digest)
        roots = [repository.save(self.db,dict(options,name=n)) for n in ("One","Two")]
        self.db.execute("DELETE FROM flows WHERE id IN (1,2)")
        children = []
        for root in roots:
            _,encoded = graph.snapshot(self.db,root)
            snap = json.loads(encoded)
            target, = set(snap["definitions"]) - {str(root)}
            children.append(target)
            child_copy = snap["definitions"][target]["blueprint"]["Uid"]
            self.assertNotEqual(child_copy,child_uid)
            self.assertEqual(snap["definitions"][str(root)]["nodes"][-1]["model"]["blueprint"]["Uid"],child_copy)
            visited = []
            list(graph.iterate(snap,lambda:"x",lambda:None,on_node=lambda key,label:visited.append(key)))
            self.assertIn(child["steps"][-1]["Uid"],visited)
        self.assertNotEqual(*children)

    def test_dependency_snapshot_after_removal(self):
        root={'start':'a','nodes':[{'id':'a','subflow':1,'next':None}]}
        self.db.executemany('INSERT INTO flows VALUES(?,?,?)',[(1,'Child','["Copy file"]'),(2,'Top',json.dumps(root))])
        key=repository.save(self.db,dict(action='publish',kind='template',name='Archived',expected=0,flow=2))
        self.db.execute("DELETE FROM flows")
        v=repository.snapshot(self.db)[0]['versions'][0]
        obj=dict(action='instantiate',id=key,version=1,digest=v['digest'],name='Imported')
        with self.assertRaisesRegex(ValueError,'checksum'):
            repository.save(self.db,dict(obj,digest='stale'))
        imported=repository.save(self.db,obj)
        second=repository.save(self.db,dict(obj,name='Another'))
        self.assertNotEqual(imported,second)
        name,encoded=graph.snapshot(self.db,imported)
        self.assertEqual(name,'Imported')
        self.assertEqual(list(graph.iterate(json.loads(encoded),lambda:'x',lambda:Path('x'))),['Copy file'])
        self.assertEqual(self.db.execute("SELECT count(*) FROM flows").fetchone()[0],4)
