import sqlite3
import unittest
from unittest.mock import patch
import drop_accounts as accounts


class DropAccounts(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        accounts.setup(self.db)
        self.db.executescript("CREATE TABLE flows(id PRIMARY KEY);INSERT INTO flows VALUES(1);")
        accounts.configure(self.db,dict(action="policy",required=True,digit=True,mixed=False,special=False,
            minlength=8,initial_tokens=5,grant_size=3,cap=7,period="day"))
        accounts.configure(self.db,dict(action="price",flow=1,cost=3))
        with self.assertRaises(ValueError):accounts.register(self.db,"test@invalid.test","Test","no-digit")
        accounts.register(self.db,"test@invalid.test","Test","1234test")
        self.token=accounts.login(self.db,"TEST@invalid.test","1234test")
        self.who=accounts.user(self.db,self.token)
        self.db.commit()

    def test_change_password_and_other_sessions(self):
        old=accounts.login(self.db,"test@invalid.test","1234test")
        self.db.commit()
        for current,password,confirm in [("invalid","newpass1","newpass1"),("1234test","bad","bad"),
                                         ("1234test","newpass1","different")]:
            with self.assertRaises(ValueError),self.db:
                accounts.change_password(self.db,self.token,current,password,confirm)
        with self.db:
            accounts.change_password(self.db,self.token,"1234test","newpass1","newpass1")
        self.assertIsNone(accounts.user(self.db,old))
        self.assertTrue(accounts.user(self.db,self.token))
        with self.assertRaises(ValueError):
            accounts.login(self.db,"test@invalid.test","1234test")
        self.assertTrue(accounts.login(self.db,"test@invalid.test","newpass1"))

    def test_blocked_email_domains(self):
        def refused(email):
            with self.assertRaisesRegex(ValueError,"Email address is invalid"):
                accounts.register(self.db,email,"","Valid123!")
        refused("first@YOPMAIL.com")
        refused("first@inbox.mailinator.com")
        self.assertFalse(accounts.blocked_domain(accounts.policy(self.db),"gmail.com"))
        accounts.configure(self.db,{"action":"blocked-domains","domains":" @Example.org,\nother.test. \n\n"})
        self.assertEqual(accounts.policy(self.db)["blocked_domains"],"example.org\nother.test")
        refused("first@example.org")
        self.assertFalse(accounts.blocked_domain(accounts.policy(self.db),"notexample.org"))
        self.assertFalse(accounts.blocked_domain(accounts.policy(self.db),"yopmail.com"))
        accounts.configure(self.db,{"action":"blocked-domains","domains":""})
        self.assertFalse(accounts.blocked_domain(accounts.policy(self.db),"example.org"))
        with self.assertRaisesRegex(ValueError,"not an email domain"):
            accounts.configure(self.db,{"action":"blocked-domains","domains":"someone@example.org"})

    def test_confirmation_required_before_login(self):
        sent=[]
        def deliver(to,subject,body,*,html_body):
            sent.append(body)
            return 1
        email="confirm@invalid.test"
        with self.db:
            self.db.execute("UPDATE drop_policy SET verify_email=1")
            self.assertFalse(accounts.register(self.db,email,"","secret123",base_url="http://localhost",send=deliver))
        with self.assertRaises(ValueError):
            accounts.login(self.db,email,"secret123")
        code=sent[0].rsplit("/",1)[1]
        with self.db:
            self.assertEqual(accounts.confirm_registration(self.db,code),"Registration successful!")
        with self.db:
            self.assertIn("expired",accounts.confirm_registration(self.db,code))
            self.assertTrue(accounts.login(self.db,email,"secret123"))

    def test_recovery_password_length_and_required_classes(self):
        for minimum in (1,12,31,256):
            for flags in range(8):
                cfg=dict(minlength=minimum,mixed=flags&1,digit=flags&2,special=flags&4)
                password=accounts.recovery_password(cfg)
                self.assertEqual(len(password),max(12,minimum))
                if cfg["mixed"]:
                    self.assertRegex(password,"[A-Z]")
                    self.assertRegex(password,"[a-z]")
                if cfg["digit"]:
                    self.assertRegex(password,"[0-9]")
                if cfg["special"]:
                    self.assertTrue(any(not c.isalnum() for c in password))

    def test_password_reset_delivery_and_replay(self):
        messages=[]
        def deliver(to,subject,body,*,html_body):
            messages.append((to,subject,body))
            return 1
        with self.db:
            accounts.request_reset(self.db,"missing@invalid.test","http://localhost",deliver)
            self.assertEqual(messages,[])
            accounts.request_reset(self.db,"test@invalid.test","http://localhost",deliver)
        self.assertIn("http://localhost/auth/reset-password/",messages[0][2])
        code=messages[0][2].rsplit("/",1)[1]
        with self.db:
            self.assertIn("could not be delivered",accounts.complete_reset(self.db,code,lambda *args,**kwargs:2,"http://localhost"))
        self.assertTrue(accounts.user(self.db,self.token))
        with self.db:
            self.assertIn("successfully",accounts.complete_reset(self.db,code,deliver,"http://localhost"))
        self.assertIsNone(accounts.user(self.db,self.token))
        with self.db:
            self.assertIn("invalid",accounts.complete_reset(self.db,code,deliver,"http://localhost"))
            password_line,login_line=messages[-1][2].split("\n\n")
            self.assertEqual(login_line,"Login at http://localhost/login")
            self.assertTrue(accounts.login(self.db,"test@invalid.test",password_line.split()[-1]))
        self.assertEqual(len(messages),2)

    def test_unicode_password_rules_and_first_failure(self):
        policy=dict(minlength=5,mixed=True,digit=True,special=True)
        accounts.password_credentials(policy,"Éé٣😀")
        accounts.password_credentials(policy,"Éé٣ _")
        for value,reason in [("A","at least 5"),("lower","uppercase"),("UPPER","lowercase"),
                             ("Mixed","digit"),("Mixed1","special")]:
            with self.subTest(value=value),self.assertRaisesRegex(ValueError,reason):
                accounts.password_credentials(policy,value)

    def test_purchase_link_settings(self):
        accounts.configure(self.db,dict(action="purchase",url="https://example.test/tokens",popup=True))
        cfg=accounts.policy(self.db)
        self.assertEqual((cfg["purchase_url"],cfg["purchase_popup"]),("https://example.test/tokens",1))
        with self.assertRaises(ValueError):
            accounts.configure(self.db,dict(action="purchase",url="javascript:void(0)",popup=False))
        accounts.configure(self.db,dict(action="purchase",url="",popup=False))
        self.assertEqual(accounts.policy(self.db)["purchase_url"],"")

    def test_registration_closure_preserves_login(self):
        cfg=dict(accounts.policy(self.db),action="policy",required=True,digit=True,mixed=False,special=False)
        accounts.configure(self.db,dict(cfg,allow_registrations=False))
        cfg.pop("allow_registrations")
        accounts.configure(self.db,cfg)
        with self.assertRaisesRegex(ValueError,"Registration is closed"):
            accounts.register(self.db,"new@invalid.test","New","password1")
        self.assertTrue(accounts.login(self.db,"test@invalid.test","1234test"))
        accounts.configure(self.db,dict(cfg,allow_registrations=True))
        accounts.register(self.db,"new@invalid.test","New","password1")

    def test_spend_rollback_and_disable(self):
        with self.assertRaises(ValueError),self.db:
            accounts.charge(self.db,self.token,1,"a")
            accounts.charge(self.db,self.token,1,"b")
        self.assertEqual(accounts.user(self.db,self.token)["tokens"],5)
        with self.db:accounts.charge(self.db,self.token,1,"a")
        self.assertEqual(accounts.user(self.db,self.token)["tokens"],2)
        accounts.configure(self.db,dict(action="user",id=self.who["id"],tokens=2,enabled=False))
        self.assertIsNone(accounts.user(self.db,self.token))

    def test_grant_time_and_cap(self):
        t=self.db.execute("SELECT created FROM drop_users").fetchone()[0]
        accounts.grant(self.db,t+86399)
        self.assertEqual(accounts.user(self.db,self.token)["tokens"],5)
        accounts.grant(self.db,t+86400)
        self.assertEqual(accounts.user(self.db,self.token)["tokens"],5)
        accounts.grant(self.db,t+86401)
        self.assertEqual(accounts.user(self.db,self.token)["tokens"],7)
        accounts.configure(self.db,dict(action="user",id=self.who["id"],tokens=20,enabled=True))
        accounts.grant(self.db,t+86400*2)
        self.assertEqual(accounts.user(self.db,self.token)["tokens"],20)

    def test_custom_interval_after_missed_periods(self):
        cfg=accounts.policy(self.db)
        args=dict(cfg,allow_registrations=True,action="policy",required=True,digit=True,mixed=False,special=False,period=90,cap=100)
        accounts.configure(self.db,args)
        created=self.db.execute("SELECT created FROM drop_users").fetchone()[0]
        accounts.grant(self.db,created+90*60*4)
        self.assertEqual(accounts.user(self.db,self.token)["tokens"],8)
        accounts.grant(self.db,created+90*60*4+1)
        self.assertEqual(accounts.user(self.db,self.token)["tokens"],8)

    def test_api(self):
        import io,json,uuid
        class Request:
            def reply(self,data,code=200):return code,data
            def send(self,model):
                raw=json.dumps(model).encode()
                self.headers["Content-Length"]=str(len(raw))
                self.rfile=io.BytesIO(raw)
                return accounts.token_api(self,self.db)
        req=Request()
        req.db=self.db
        req.headers={"Authorization":"wrong"}
        req.path=f'/api/drop-users/{uuid.UUID(self.who["id"])}/tokens'
        with patch.dict('os.environ',NOCTIFLUX_DROP_ACCESS_TOKEN="test-token"):
            self.assertEqual(req.send({"add":4})[0],401)
            req.headers["Authorization"]="test-token"
            self.assertEqual(req.send({"add":4}),(200,{"tokens":9}))
            self.assertEqual(req.send({"set":0}),(200,{"tokens":0}))
            self.assertEqual(req.send({"give":1})[0],400)
            self.assertEqual(req.send({"add":-1})[0],400)
