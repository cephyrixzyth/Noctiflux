import os
import smtplib
import unittest
from email import policy
from email.parser import BytesParser
from unittest.mock import patch

import native_email


class EmailTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(native_email,"server_db",None))

    def test_scheduled_report_recipient_responses_abort_or_continue_before_data(self):
        recipient = "test@example.invalid"
        for transport in (native_email.ScheduledReportSMTP, native_email.ScheduledReportSMTPSSL):
            for code, reset_code, should_reset, should_close in (
                (250, 250, False, False), (251, 250, False, False), (252, 250, False, False),
                (450, 250, True, False), (550, 250, True, False),
                (550, 421, True, True), (421, 250, False, True),
            ):
                with self.subTest(transport=transport.__name__, code=code, reset_code=reset_code):
                    client = transport()
                    with (patch.object(smtplib.SMTP, "rcpt", return_value=(code, b"fixture")),
                          patch.object(client, "rset", return_value=(reset_code, b"reset")) as reset,
                          patch.object(client, "close") as close):
                        if code < 300:
                            self.assertEqual(client.rcpt(recipient), (250, b"fixture"))
                        else:
                            with self.assertRaises(smtplib.SMTPRecipientsRefused) as denied:
                                client.rcpt(recipient)
                            self.assertEqual(denied.exception.recipients, {recipient: (code, b"fixture")})
                        self.assertEqual(reset.called, should_reset)
                        self.assertEqual(close.called, should_close)

    def test_report_chart_and_plain_text_are_both_delivered(self):
        from report_charts import daily_charts
        charts=daily_charts([("2026-01-01",1,1024,None),("2026-01-03",3,0,2)])
        env={"NOCTIFLUX_SMTP_HOST":"localhost","NOCTIFLUX_SMTP_SECURITY":"plain",
             "NOCTIFLUX_SMTP_FROM":"sender@example.invalid"}
        with patch.dict(os.environ,env,clear=True),patch("smtplib.SMTP") as smtp:
            smtp.return_value.send_message.return_value={}
            self.assertEqual(native_email.send(["a@example.invalid"],"Report","<clip>",charts=charts),1)
            message=smtp.return_value.send_message.call_args.args[0]
        parsed=BytesParser(policy=policy.default).parsebytes(message.as_bytes(policy=policy.SMTP))
        self.assertEqual(parsed.get_body(("plain",)).get_content().strip(),"<clip>")
        html=parsed.get_body(("html",)).get_content()
        self.assertIn("&lt;clip&gt;",html)
        images=[part for part in parsed.walk() if part.get_content_type()=="image/png"]
        self.assertEqual(len(images),3)
        for part in images:
            self.assertIn("cid:"+str(part["Content-ID"])[1:-1],html)
            self.assertTrue(part.get_payload(decode=True).startswith(bytes.fromhex("89504e470d0a1a0a")))

    def test_titled_report_has_safe_html_without_any_rows_or_charts(self):
        env={"NOCTIFLUX_SMTP_HOST":"localhost","NOCTIFLUX_SMTP_SECURITY":"plain",
             "NOCTIFLUX_SMTP_FROM":"sender@example.invalid"}
        subject = "Empty <archive> & Résumé"
        body = "No files < matched."
        with patch.dict(os.environ,env,clear=True), patch("smtplib.SMTP") as smtp:
            smtp.return_value.send_message.return_value={}
            self.assertEqual(native_email.send(["a@example.invalid"],subject,body,report_title="Files & tags"),1)
            message=smtp.return_value.send_message.call_args.args[0]
        parsed=BytesParser(policy=policy.default).parsebytes(message.as_bytes(policy=policy.SMTP))
        self.assertEqual(str(parsed["Subject"]),subject)
        self.assertEqual(parsed.get_body(("plain",)).get_content().strip(),body)
        html=parsed.get_body(("html",)).get_content()
        self.assertIn("<title>Empty &lt;archive&gt; &amp; Résumé</title>",html)
        self.assertIn("<h1>Files &amp; tags</h1>",html)
        self.assertIn("No files &lt; matched.",html)

    def test_html_only_report_reuses_inline_metric_images(self):
        env = {"NOCTIFLUX_SMTP_HOST": "localhost", "NOCTIFLUX_SMTP_SECURITY": "plain",
               "NOCTIFLUX_SMTP_FROM": "sender@example.invalid"}
        table = {"summary": "Fixture", "metrics": [("period", "Period", "1 Jan")],
                 "sections": [("Video codecs", ("Codec", "Count"), [("vp9", 2)]),
                              ("Audio codecs", ("Codec", "Count"), [("aac", 3)])],
                 "section_metrics": {"Video codecs": [("top", "Top video codec", "vp9")],
                                     "Audio codecs": [("top", "Top audio codec", "aac")]}}
        with patch.dict(os.environ, env, clear=True), patch("smtplib.SMTP") as smtp:
            smtp.return_value.send_message.return_value = {}
            self.assertEqual(native_email.send(["a@example.invalid"], "Report", "Fixture",
                                               table=table, report_title="Codecs", html_only=True), 1)
            message = smtp.return_value.send_message.call_args.args[0]
        parsed = BytesParser(policy=policy.default).parsebytes(message.as_bytes(policy=policy.SMTP))
        self.assertEqual(parsed.get_content_type(), "multipart/related")
        self.assertEqual(parsed.get_param("type"), "text/html")
        self.assertIsNone(parsed.get_body(("plain",)))
        html = parsed.get_body(("html",)).get_content()
        parts = list(parsed.iter_parts())
        self.assertEqual([part.get_content_type() for part in parts], ["text/html", "image/png", "image/png"])
        self.assertIn("Top audio codec: aac", html)
        for image, occurrences in zip(parts[1:], (1, 2), strict=True):
            cid = str(image["Content-ID"])[1:-1]
            self.assertEqual(html.count(f'cid:{cid}'), occurrences)
            self.assertEqual(image.get_content_disposition(), "inline")

    def test_plain_body_with_markup_and_unicode_survives_serialization(self):
        model = {"recipients":["a@example.invalid","b@example.invalid"],
                 "subject":"Result {file.name}", "body":"<b>{{ file.name }}</b>\nΔ completed"}
        env = {"NOCTIFLUX_SMTP_HOST":"localhost","NOCTIFLUX_SMTP_SECURITY":"plain",
               "NOCTIFLUX_SMTP_FROM":"sender@example.invalid","NOCTIFLUX_SMTP_FROM_NAME":"Media, Operations"}
        with patch.dict(os.environ,env,clear=True),patch("smtplib.SMTP") as smtp:
            relay = smtp.return_value
            relay.send_message.return_value = {}
            self.assertEqual(native_email.execute(model,{"file.name":"clip.mkv"}),1)
            args = relay.send_message.call_args
        message = BytesParser(policy=policy.default).parsebytes(args.args[0].as_bytes(policy=policy.SMTP))
        self.assertEqual(message.get_content_type(),"text/plain")
        self.assertFalse(message.is_multipart())
        self.assertEqual(message.get_content().splitlines(),["<b>clip.mkv</b>","Δ completed"])
        self.assertEqual(message["Subject"],"Result clip.mkv")
        self.assertEqual(message["From"].addresses[0].display_name,"Media, Operations")
        self.assertEqual(args.kwargs,{"from_addr":"sender@example.invalid","to_addrs":model["recipients"]})

    def test_auto_security_selects_transport_from_port_and_capabilities(self):
        for port,advertised in ((465,False),(2525,True),(2525,False)):
            with self.subTest(port=port,advertised=advertised):
                env={"NOCTIFLUX_SMTP_HOST":"localhost","NOCTIFLUX_SMTP_SECURITY":"auto",
                     "NOCTIFLUX_SMTP_PORT":str(port),"NOCTIFLUX_SMTP_FROM":"sender@example.invalid"}
                with patch.dict(os.environ,env,clear=True),patch("smtplib.SMTP") as smtp,patch("smtplib.SMTP_SSL") as tls:
                    relay=(tls if port==465 else smtp).return_value
                    relay.has_extn.return_value=advertised
                    relay.send_message.return_value={}
                    self.assertEqual(native_email.send(["a@example.invalid"],"Subject","Body"),1)
                    self.assertEqual(tls.called,port==465)
                    self.assertEqual(smtp.called,port!=465)
                    self.assertEqual(relay.starttls.called,advertised)

    def test_explicit_zero_port_and_invalid_ports(self):
        for mode,expected in (("plain",25),("auto",25),("starttls",25),("tls",465)):
            with self.subTest(mode=mode):
                env={"NOCTIFLUX_SMTP_HOST":"localhost","NOCTIFLUX_SMTP_FROM":"sender@example.invalid",
                     "NOCTIFLUX_SMTP_SECURITY":mode,"NOCTIFLUX_SMTP_PORT":"0"}
                with patch.dict(os.environ,env,clear=True),patch("smtplib.SMTP") as smtp,patch("smtplib.SMTP_SSL") as tls:
                    transport=tls if mode=="tls" else smtp
                    transport.return_value.send_message.return_value={}
                    self.assertEqual(native_email.send(["a@example.invalid"],"Subject","Body"),1)
                    self.assertEqual(transport.call_args.args,("localhost",expected))
                for invalid in ("-1","65536","invalid"):
                    with patch.dict(os.environ,dict(env,NOCTIFLUX_SMTP_PORT=invalid),clear=True),patch("smtplib.SMTP") as smtp,patch("smtplib.SMTP_SSL") as tls:
                        self.assertEqual(native_email.send(["a@example.invalid"],"Subject","Body"),2)
                        smtp.assert_not_called()
                        tls.assert_not_called()

    def test_saved_relay_password_edit_clear_and_environment_reset(self):
        import sqlite3
        import tempfile
        from contextlib import closing
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder,patch.object(native_email,"server_db",None):
            def connect():
                return sqlite3.connect(Path(folder)/"queue")
            with patch.dict(os.environ,{"NOCTIFLUX_SMTP_HOST":"environment","NOCTIFLUX_SMTP_PASSWORD":"legacy"},clear=True):
                with closing(connect()) as con,con:
                    native_email.setup(con,connect)
                    config=dict(HOST="saved",PORT="25",SECURITY="plain",USERNAME="user",
                                FROM="sender@example.invalid",FROM_NAME="Sender")
                    native_email.save_settings(con,dict(config,PASSWORD="stored"))
                with closing(connect()) as con,con:
                    native_email.save_settings(con,dict(config,PORT="2525"))
                    self.assertEqual(native_email.settings(con)["PASSWORD"],"stored")
                with closing(connect()) as con,con:
                    native_email.save_settings(con,dict(config,PASSWORD=""))
                    self.assertEqual(native_email.settings(con)["PASSWORD"],"")
                with closing(connect()) as con,con:
                    native_email.save_settings(con,{"reset":True})
                    self.assertEqual(native_email.settings(con)["HOST"],"environment")
                    self.assertEqual(native_email.settings(con)["PASSWORD"],"legacy")
