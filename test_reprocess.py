import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import app
import interchange
import reprocess
import runner


class ReprocessTests(unittest.TestCase):
    def test_agent_and_hold_survive_queue_transition(self):
        target = str(reprocess.agent_uid("other"))
        doc = {"name":"Transfer", "kind": "process", "steps":[]}
        for key, kind, model in [("in",interchange.INPUT,{}), ("again",reprocess.KIND,{"worker":{"uid":target},"hold_minutes":2})]:
            label, inputs, outputs, typ, icon = interchange.TYPES[kind]
            doc["steps"].append(dict(id=key, element=kind, settings=model, inputs=inputs, outputs=outputs,
                                     type=typ, links=[dict(input=1,output=1,target="again")] if outputs else []))
        steps = interchange.from_native(doc)["steps"]
        with TemporaryDirectory() as tmp, patch.object(app,"DATA",Path(tmp)):
            app.setup()
            (Path(tmp)/"input").write_bytes(b"queued")
            with self.assertRaises(reprocess.Request) as raised:
                runner.run_with_outcome(steps,"a.txt",tmp,"a.txt",lambda *args:None)
            with app.db() as con:
                con.execute("INSERT INTO jobs(id,name,status) VALUES('job','a.txt','Running')")
                reprocess.schedule(con,"job",raised.exception)
                def claim(at, uid):
                    return con.execute(app.CLAIM,(0,at,uid)).fetchone()
                self.assertIsNone(claim(time.time(),target))
                self.assertIsNone(claim(time.time()+121,"different"))
                self.assertEqual(claim(time.time()+121,target)[0],"job")

    def test_rejects_immediate_loop(self):
        uid = reprocess.agent_uid("other")
        with self.assertRaisesRegex(ValueError,"same agent"):
            reprocess.execute({"worker":{"id":str(uid)}},uid)
