import sqlite3
import unittest
import access_rules as acl


class NetworkRules(unittest.TestCase):
    def test_policy_order_scope_and_replacement(self):
        con=sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        acl.setup(con)
        self.assertTrue(acl.permits(con,"console","192.0.2.1"))
        policy={"console":[{"allow":False,"network":"192.0.2.4/32"},{"allow":True,"network":"192.0.2.0/24"}],"agent":[]}
        acl.save(con,policy)
        self.assertEqual(acl.snapshot(con),policy)
        for address,allowed in [("192.0.2.4",False),("192.0.2.5",True),("198.51.100.1",False),("127.0.0.1",True),("::1",True),("::ffff:192.0.2.4",False)]:
            self.assertEqual(acl.permits(con,"console",address),allowed)
        self.assertTrue(acl.permits(con,"agent","192.0.2.4"))
        # A loopback connection that a local proxy passed on is judged by the rules.
        self.assertFalse(acl.permits(con,"console","127.0.0.1",direct=False))
        self.assertFalse(acl.permits(con,"console","198.51.100.1",direct=False))
        self.assertTrue(acl.permits(con,"console","192.0.2.5",direct=False))
        with self.assertRaises(ValueError):acl.save(con,{"console":[],"agent":[{"network":"bad","allow":True}]})
        self.assertEqual(acl.snapshot(con),policy)
