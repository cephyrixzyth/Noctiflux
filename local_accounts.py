"""Administrator operations for local console accounts."""

from urllib.parse import urlencode

import audit_log
import auth
import console_permissions
import console_preferences
import forms_recovery
import media_requests
import oidc_login
import passkeys
import player
import two_step
import walkthrough


def list_accounts(con):
    rows = con.execute("""SELECT name,role,COALESCE(email,''),issuer,subject
                          FROM users LEFT JOIN forms_recovery_emails ON forms_recovery_emails.user=name
                          LEFT JOIN oidc_links ON oidc_links.user=name ORDER BY name COLLATE NOCASE,name""")
    accounts = []
    for name, role, email, issuer, subject in rows:
        selected = console_permissions.mask(role)
        entry = dict(name=name, role=role if selected is None else "custom", email=email)
        if selected is not None:
            entry["permissionMask"] = selected
        if issuer:
            entry["oidc"] = {"issuer": issuer, "subject": subject}
        if con.execute("SELECT 1 FROM directory_accounts WHERE name=?", (name,)).fetchone():
            entry["directory"] = True
        if two_step.active(con, name):
            entry["twoStep"] = True
        if held := passkeys.listing(con, name):
            entry["passkeys"] = len(held)
        accounts.append(entry)
    return accounts


def editor(con):
    config, _ = oidc_login.environment_settings(oidc_login.saved_settings(con)[0])
    return dict(accounts=list_accounts(con), roles=(*auth.LOCAL_ROLES, "custom"),
                permissionFlags=console_permissions.FLAGS, oidcAuthority=config["authority"])


def require_another_administrator(con, name):
    if not con.execute("SELECT 1 FROM users WHERE role='admin' AND name<>? LIMIT 1", (name,)).fetchone():
        raise ValueError("Keep at least one local administrator")


def account_name(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 254
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("Enter a username of up to 254 characters")
    return value.strip()


def account_password(name, value):
    if (not isinstance(value, str) or len(value) < auth.MIN_ACCOUNT_PASSWORD
            or len(value) > auth.LOGIN_FORM_LIMIT
            or len(urlencode({"user": name, "password": value})) > auth.LOGIN_FORM_LIMIT):
        raise ValueError(f"Enter a password of at least {auth.MIN_ACCOUNT_PASSWORD} characters that fits the sign-in form")
    return value


def existing_account(con, name):
    if not isinstance(name, str):
        raise ValueError("Select a local account")
    row = con.execute("""SELECT role,COALESCE(email,'') FROM users
                         LEFT JOIN forms_recovery_emails ON user=name WHERE name=?""", (name,)).fetchone()
    if row is None:
        raise ValueError("Local account does not exist")
    return row


def remove_account(con, name, actor, ip):
    role, _ = existing_account(con, name)
    if role == "admin":
        require_another_administrator(con, name)
    auth.revoke_password_access(con, name)
    con.execute("DELETE FROM oidc_links WHERE user=?", (name,))
    con.execute("DELETE FROM forms_recovery_emails WHERE user=?", (name,))
    con.execute("DELETE FROM users WHERE name=?", (name,))
    con.execute("DELETE FROM directory_accounts WHERE name=?", (name,))
    walkthrough.forget(con, name)
    console_preferences.forget(con, name)
    player.forget(con, name)
    two_step.forget(con, name)
    media_requests.forget(con, name)
    audit_log.observed(con, "Local account", name, "Removed", "Account", *actor, ip)
    return {}


def save_oidc_link(con, name, subject, issuer):
    previous = con.execute("SELECT issuer,subject FROM oidc_links WHERE user=?", (name,)).fetchone()
    if subject == "":
        updated = None
    else:
        if not oidc_login.subject_valid(subject):
            raise ValueError("Enter a valid OpenID Connect subject")
        config, _ = oidc_login.environment_settings(oidc_login.saved_settings(con)[0])
        if not issuer or issuer != config["authority"]:
            raise ValueError("The OpenID Connect authority has changed. Reopen the account editor.")
        oidc_login.provider_url(issuer)
        if con.execute("SELECT 1 FROM oidc_links WHERE issuer=? AND subject=? AND user<>?",
                       (issuer, subject, name)).fetchone():
            raise ValueError("That OpenID Connect identity is already linked")
        updated = (issuer, subject)
    if updated == previous:
        return False
    for link in (previous, updated):
        if link is not None:
            con.execute("DELETE FROM oidc_sessions WHERE user=?", (oidc_login.identity_id(*link),))
    if updated is None:
        con.execute("DELETE FROM oidc_links WHERE user=?", (name,))
    else:
        con.execute("""INSERT INTO oidc_links VALUES(?,?,?) ON CONFLICT(user)
                       DO UPDATE SET issuer=excluded.issuer,subject=excluded.subject""", (name, *updated))
    return True


def save_account(con, data, actor, ip):
    updating = data["action"] == "edit"
    original = data.get("originalName") if updating else None
    previous_role, previous_email = existing_account(con, original) if updating else (None, "")
    supplied = data.get("name", original)
    name = original if updating and supplied == original else account_name(supplied)
    role = data.get("role", previous_role)
    if data.get("role") == "custom":
        role = console_permissions.role_for_mask(data.get("permissionMask"))
    elif "role" in data and role not in auth.LOCAL_ROLES:
        raise ValueError("Choose a local account role")
    if role is None:
        raise ValueError("Choose a local account role")
    if previous_role == "admin" and role != "admin":
        require_another_administrator(con, original)
    if not updating and role != "admin" and not oidc_login.enabled(con) and not con.execute(
            "SELECT 1 FROM users LIMIT 1").fetchone():
        raise ValueError("Create an administrator as the first local account")
    if name != original and any(saved.casefold() == name.casefold() and saved != original
                                for saved, in con.execute("SELECT name FROM users")):
        raise ValueError("That username is already in use")
    email = auth.recovery_address(data.get("email", previous_email))
    password = data.get("password", "")
    generated = forms_recovery.temporary_password() if not updating and password == "" else None
    if password != "" or generated:
        password = account_password(name, generated or password)

    if updating:
        if name != original:
            con.execute("UPDATE users SET name=? WHERE name=?", (name, original))
            con.execute("UPDATE forms_recovery_emails SET user=? WHERE user=?", (name, original))
            con.execute("UPDATE oidc_links SET user=? WHERE user=?", (name, original))
            if con.execute("SELECT 1 FROM directory_accounts WHERE name=?", (original,)).fetchone():
                raise ValueError("This account comes from the LDAP directory and keeps the name it has there")
            walkthrough.rename(con, original, name)
            console_preferences.rename(con, original, name)
            player.rename(con, original, name)
            two_step.rename(con, original, name)
            media_requests.rename(con, original, name)
            con.execute("UPDATE audit_objects SET object_key=? WHERE kind='Local account' AND object_key=?",
                        (name, original))
        if role != previous_role:
            con.execute("UPDATE users SET role=? WHERE name=?", (role, name))
        auth.set_recovery_address(con, name, email)
    else:
        auth.account(con, name, password, role, email=email)

    changed_link = "oidcSubject" in data and save_oidc_link(con, name, data["oidcSubject"], data.get("oidcIssuer"))
    if updating:
        if name != original:
            auth.revoke_account_sessions(con, original)
        if password:
            auth.replace_password(con, name, auth.new_password(password))
        elif role != previous_role:
            auth.revoke_account_sessions(con, name)
        if password or name != original or role != previous_role or email != previous_email or changed_link:
            field = "OpenID Connect link" if changed_link else "Account"
            audit_log.observed(con, "Local account", name, "Updated", field, *actor, ip)
    else:
        audit_log.observed(con, "Local account", name, "Created", "Account", *actor, ip)
    return {"initialPassword": generated} if generated else {}


def mutate(con, data, actor, ip):
    action = data.get("action")
    if action == "delete":
        return remove_account(con, data.get("originalName"), actor, ip)
    if action in ("create", "edit"):
        return save_account(con, data, actor, ip)
    if action == "reset-sign-in":
        name = data.get("originalName")
        existing_account(con, name)
        # A lost device may still be signed in.
        auth.revoke_account_sessions(con, name)
        two_step.reset(con, name, *actor, ip)
        return {}
    raise ValueError("Unknown local account action")
