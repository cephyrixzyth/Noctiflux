"""FileDrop debit and refund accounting for submitted jobs."""


GUARD_TABLE = "drop_manual_failures"
GUARD_SCHEMA = "CREATE TABLE drop_manual_failures(job TEXT PRIMARY KEY)"
REFUND_TRIGGER = "drop_refund_failure"
REFUND_SCHEMA = """CREATE TRIGGER drop_refund_failure AFTER UPDATE OF status ON jobs
    WHEN NEW.status='Failed' AND OLD.status!=NEW.status
        AND EXISTS(SELECT 1 FROM drop_submissions WHERE job=NEW.id)
        AND EXISTS(SELECT 1 FROM drop_owners WHERE job=NEW.id AND cost>0)
        AND NOT EXISTS(SELECT 1 FROM drop_refunds WHERE job=NEW.id)
        AND NOT EXISTS(SELECT 1 FROM drop_manual_failures WHERE job=NEW.id)
    BEGIN
        UPDATE drop_users SET tokens=tokens+(SELECT cost FROM drop_owners WHERE job=NEW.id),
            modified=(julianday('now') - 2440587.5) * 86400.0
        WHERE id=(SELECT user FROM drop_owners WHERE job=NEW.id);
        INSERT INTO drop_refunds(job) VALUES(NEW.id);
    END"""


def setup(con):
    con.execute(GUARD_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    stored = con.execute("""SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?""",
                         (REFUND_TRIGGER,)).fetchone()
    if not stored or stored[0] != REFUND_SCHEMA:
        con.execute("DROP TRIGGER IF EXISTS drop_refund_failure")
        con.execute(REFUND_SCHEMA)
