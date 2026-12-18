"""Delivery for Send Email flow element."""
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import make_msgid
from html import escape
import json
from contextlib import closing
import os
import smtplib
import ssl

from native_notifications import render
from native_variables import expand

RELAY = object()
KIND = "notify.email"


server_db = None
FIELDS = ("HOST","PORT","SECURITY","USERNAME","FROM","FROM_NAME")


class RequireAllRecipients:
    def rcpt(self, recipient, options=()):
        code, reply = super().rcpt(recipient, options)
        if 200 <= code < 300:
            # smtplib considers only 250 and 251 successful in sendmail.
            return 250, reply
        if code == 421 or self.rset()[0] != 250:
            self.close()
        raise smtplib.SMTPRecipientsRefused({recipient: (code, reply)})


class ScheduledReportSMTP(RequireAllRecipients, smtplib.SMTP):
    pass


class ScheduledReportSMTPSSL(RequireAllRecipients, smtplib.SMTP_SSL):
    pass


def setup(con,connect):
    global server_db
    con.execute("CREATE TABLE IF NOT EXISTS smtp_config(id INTEGER PRIMARY KEY CHECK(id=1),config TEXT NOT NULL)")
    server_db = connect


def settings(con):
    row = con.execute("SELECT config FROM smtp_config WHERE id=1").fetchone()
    return json.loads(row[0]) if row else {k:os.environ.get("HELLFILES_SMTP_"+k,"") for k in (*FIELDS,"PASSWORD")}


def save_settings(con,data):
    con.execute("BEGIN IMMEDIATE")
    if data.get("reset") is True:
        con.execute("DELETE FROM smtp_config")
        return
    store_settings(con, form_settings(con, data))


def store_settings(con, values):
    con.execute("INSERT INTO smtp_config VALUES(1,?) ON CONFLICT(id) DO UPDATE SET config=excluded.config",
                (json.dumps(values),))


def form_settings(con,data):
    values = {key:data[key] for key in FIELDS}
    if not all(isinstance(v,str) and len(v)<=512 and not any(ord(c)<32 for c in v) for v in values.values()):
        raise ValueError("Invalid SMTP setting")
    if values["SECURITY"] not in ("plain","tls","auto","starttls"):
        raise ValueError("Choose an SMTP security mode")
    try:
        domain = Address(addr_spec=values["FROM"]).domain
    except HeaderParseError:
        domain = ""
    if not values["HOST"].strip() or not domain:
        raise ValueError("Enter a relay host and sender address")
    if values["PORT"] and not 0<=int(values["PORT"])<=65535:
        raise ValueError("Invalid SMTP port")
    password = data.get("PASSWORD",settings(con)["PASSWORD"])
    if not isinstance(password,str) or len(password)>4096:
        raise ValueError("Invalid SMTP password")
    values["PASSWORD"] = password
    return values


def supports(model):
    recipients = model.get("recipients")
    return (set(model) <= {"recipients","subject","body"}
            and (recipients is None or isinstance(recipients,list) and all(isinstance(r,str) for r in recipients))
            and all(model.get(k) is None or isinstance(model[k],str) for k in ("subject","body")))


def content(model,variables):
    subject = expand(model.get("subject") or "",variables,strip_missing=False) or "Email from Hellfiles"
    return subject,render(model.get("body") or "",variables)


def execute(model,variables):
    recipients = model.get("recipients")
    if not recipients:
        raise ValueError("No recipients configured")
    relay = variables.get(RELAY) or send
    return relay(recipients,*content(model,variables))


def send(recipients,subject,body,*,charts=(),table=None,html_body=None,report_title=None,
         require_all_recipients=False,html_only=False):
    if server_db is None:
        config = {k:os.environ.get("HELLFILES_SMTP_"+k,"") for k in (*FIELDS,"PASSWORD")}
    else:
        with closing(server_db()) as con:
            config = settings(con)
    return send_configured(config,recipients,subject,body,charts=charts,table=table,
                           html_body=html_body,report_title=report_title,
                           require_all_recipients=require_all_recipients,html_only=html_only)


def report_metrics(items, resources):
    from report_charts import metric_icon

    entries = []
    for glyph, label, value in items:
        if glyph is None:
            entries.append(f"<li>{escape(label)}: {escape(str(value))}</li>")
            continue
        if glyph not in resources:
            resources[glyph] = make_msgid(domain="hellfiles.local"), metric_icon(glyph)
        cid, _ = resources[glyph]
        entries.append(f'<li><img alt="" width="20" height="20" src="cid:{cid[1:-1]}"> '
                       f'{escape(label)}: {escape(str(value))}</li>')
    return "<ul>" + "".join(entries) + "</ul>"


def report_chart_image(label, cid):
    return f'<p>{escape(label)}</p><img alt="{escape(label)}" src="cid:{cid[1:-1]}" width="600">'


def send_configured(config,recipients,subject,body,*,charts=(),table=None,html_body=None,report_title=None,
                    require_all_recipients=False,html_only=False):
    host = config["HOST"]
    sender = config["FROM"]
    if not host or not sender:
        return 2
    try:
        mode = (config["SECURITY"] or "starttls").lower()
        if mode not in ("auto","starttls","tls","plain"):
            raise ValueError("Unknown SMTP security mode")
        port = int(config["PORT"] or {"auto":25,"starttls":587,"tls":465,"plain":25}[mode])
        if not 0 <= port <= 65535:
            raise ValueError("SMTP port is outside the valid range")
        if port == 0:
            port = 465 if mode == "tls" else 25
        if mode=="auto" and port==465:
            mode="tls"
        message = EmailMessage()
        message["From"] = Address(display_name=config["FROM_NAME"],addr_spec=sender)
        message["To"] = ", ".join(recipients)
        message["Subject"] = subject
        images = []
        if html_body is None and (charts or table or report_title):
            summary = table["summary"] if isinstance(table, dict) else body
            html = ["<pre style='white-space:pre-wrap'>" + escape(summary) + "</pre>"]
            resources = {}
            section_metrics = {}
            section_charts = {}
            if isinstance(table, dict):
                sections = table.get("sections", ())
                if placements := table.get("chart_sections"):
                    report_charts = iter(charts)
                    section_charts = {caption: (next(report_charts), unit) for caption, unit in placements}
                    charts = report_charts
                if table.get("metrics"):
                    html = [report_metrics(table["metrics"], resources)]
                    section_metrics = table.get("section_metrics", {})
                for caption, metrics in table.get("groups", ()):
                    html.append("<h2>" + escape(caption) + "</h2>")
                    html.append(report_metrics(metrics, resources))
            elif table:
                sections = [table]
                html.clear()
            else:
                sections = []
            for caption, headers, rows in sections:
                if caption in section_metrics:
                    html.append(report_metrics(section_metrics[caption], resources))
                if caption in section_charts:
                    (label, png), unit = section_charts[caption]
                    identity = (unit, png)
                    if identity not in resources:
                        resources[identity] = make_msgid(domain="hellfiles.local"), png
                    html.append(report_chart_image(label, resources[identity][0]))
                html.append("<table><caption>" + escape(caption) + "</caption><thead><tr>")
                html.extend('<th scope="col">' + escape(str(header)) + "</th>" for header in headers)
                html.append("</tr></thead><tbody>")
                for row in rows:
                    html.append("<tr>")
                    html.extend("<td>" + escape(str(value)) + "</td>" for value in row)
                    html.append("</tr>")
                html.append("</tbody></table>")
            images.extend(resources.values())
            for label,png in charts:
                cid=make_msgid(domain="hellfiles.local")
                html.append(report_chart_image(label, cid))
                images.append((cid,png))
            if report_title:
                html.insert(0,"<!doctype html><html lang='en'><head><title>" + escape(subject) +
                            "</title></head><body><h1>" + escape(report_title) + "</h1>")
                html.append("</body></html>")
            html_body = "".join(html)
        if html_body is None:
            message.set_content(body)
        else:
            if html_only:
                message.set_content(html_body, subtype="html")
                related = message
            else:
                message.set_content(body)
                message.add_alternative(html_body, subtype="html")
                related = message.get_payload()[-1]
            for cid,png in images:
                related.add_related(png,maintype="image",subtype="png",cid=cid,disposition="inline")
            if images:
                related.set_param("type", "text/html")
        if mode == "tls":
            transport = ScheduledReportSMTPSSL if require_all_recipients else smtplib.SMTP_SSL
            client = transport(host, port, timeout=15, context=ssl.create_default_context())
        else:
            transport = ScheduledReportSMTP if require_all_recipients else smtplib.SMTP
            client = transport(host, port, timeout=15)
        with client:
            if mode=="auto":
                client.ehlo_or_helo_if_needed()
            if mode=="starttls" or (mode=="auto" and client.has_extn("starttls")):
                client.starttls(context=ssl.create_default_context())
            username = config["USERNAME"]
            if username:
                client.login(username,config["PASSWORD"])
            refused = client.send_message(message,from_addr=sender,to_addrs=recipients)
        return 2 if refused else 1
    except (OSError,smtplib.SMTPException,ValueError):
        return 2
