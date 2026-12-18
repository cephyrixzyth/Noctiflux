import json
import sqlite3
import unittest
from contextlib import closing

import formula_catalog as formulas


class FormulaCatalogTests(unittest.TestCase):
    def test_edits_conflicts_and_repeat_imports(self):
        with closing(sqlite3.connect(":memory:")) as con:
            formulas.setup(con)
            docs=formulas.snapshot(con)
            self.assertEqual([d["media"] for d in docs],["Audio","Audio","Video","Video","Video","Video"])
            row=docs[0]
            source=json.loads(con.execute("SELECT document FROM formulas WHERE uid=?",(row["uid"],)).fetchone()[0])
            version=row["version"]
            edited={**source,"Name":"Edited"}
            with con:
                formulas.mutate(con,dict(action="save",uid=row["uid"],version=version,document=edited))
            with self.assertRaises(formulas.Conflict),con:
                formulas.mutate(con,dict(action="delete",uid=row["uid"],version=version))
            with con:
                self.assertEqual(formulas.store_import(con,source),"unchanged")
                self.assertIn("deferred",formulas.store_import(con,{**source,"Name":"Updated default"}))
            active=next(d for d in formulas.snapshot(con) if d["uid"]==row["uid"])
            self.assertEqual(active["name"],"Edited")
            with con:
                formulas.mutate(con,dict(action="delete",uid=row["uid"],version=active["version"]))
            formulas.setup(con)
            self.assertEqual(len(formulas.snapshot(con)),5)
