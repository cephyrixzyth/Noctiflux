"""Durable outgoing failure notifications sent through operator-configured Apprise services."""
import chat_notifications
import native_notifications
import os
import plugin_settings
import time
import uuid
from contextlib import closing

PROVIDERS = ("Apprise", "Discord", "Gotify", "Pushbullet", "Pushover", "Telegram", *chat_notifications.CONFIG)


def setup(con):
    native_notifications.setup(con)
    plugin_settings.setup(con)
    con.execute("""CREATE TABLE IF NOT EXISTS outgoing_notifications(
        id INTEGER PRIMARY KEY, run INTEGER NOT NULL, step INTEGER NOT NULL, provider TEXT NOT NULL,
        title TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Pending',
        attempt TEXT, started REAL, UNIQUE(run,step))""")


def enqueue(con, run, step, provider, title, body):
    con.execute("INSERT OR IGNORE INTO outgoing_notifications(run,step,provider,title,body) VALUES(?,?,?,?,?)",
                (run,step,provider,title,body))


def configuration(provider):
    override = "NOCTIFLUX_NOTIFY_" + provider.upper()
    if os.environ.get(override):
        return (override,)
    return native_notifications.CONFIG[provider]


def send(provider, title, body):
    destination = os.environ.get("NOCTIFLUX_NOTIFY_" + provider.upper())
    if not destination:
        return native_notifications.send(provider,title,body,{})
    try:
        import apprise
    except ImportError:
        return "Apprise dependency missing"
    service = apprise.Apprise()
    if not service.add(destination):
        return "Invalid destination"
    return "Delivered" if service.notify(body=body, title=title) else "Delivery failed"


def dispatch(db, transport=send):
    attempt = uuid.uuid4().hex
    with closing(db()) as con, con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("UPDATE outgoing_notifications SET status='Delivery unknown' WHERE status='Sending' AND started<?",
                    (time.time()-3600,))
        row = con.execute("SELECT o.id,o.provider,o.title,o.body,n.model FROM outgoing_notifications o LEFT JOIN native_notification_payloads n ON n.run=o.run AND n.step=o.step WHERE status='Pending' ORDER BY id LIMIT 1").fetchone()
        if not row:
            return False
        con.execute("UPDATE outgoing_notifications SET status='Sending',attempt=?,started=? WHERE id=?",
                    (attempt,time.time(),row[0]))
        settings = {row[1].casefold(): plugin_settings.values(con, row[1])}
    try:
        with plugin_settings.using(settings):
            if row[4] is None:
                status = transport(*row[1:4])
            else:
                import json
                status = native_notifications.send(*row[1:4],json.loads(row[4]))
    except Exception:
        status = "Delivery unknown"
    with closing(db()) as con, con:
        con.execute("UPDATE outgoing_notifications SET status=? WHERE id=? AND attempt=?",(status,row[0],attempt))
    return True


def trial(db, name):
    """Send a test message with the saved settings, for the settings dialog."""
    provider = next((entry for entry in PROVIDERS if entry.casefold() == name.casefold()), None)
    if provider is None:
        raise ValueError("This integration sends no messages")
    with closing(db()) as con:
        settings = {provider.casefold(): plugin_settings.values(con, provider)}
    with plugin_settings.using(settings):
        return native_notifications.send(provider, "Noctiflux", "This is a test message. Notifications work.", {})
