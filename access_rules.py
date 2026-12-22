"""Ordered console and agent network access rules."""
import ipaddress

SCOPES = ("console", "agent")


def setup(con):
    con.execute("CREATE TABLE IF NOT EXISTS access_rules(scope TEXT, position INTEGER, network TEXT, allow INTEGER, PRIMARY KEY(scope,position))")


def snapshot(con):
    return {scope: [{"network": net, "allow": bool(allow)} for net, allow in
                    con.execute("SELECT network,allow FROM access_rules WHERE scope=? ORDER BY position", (scope,))]
            for scope in SCOPES}


def save(con, rules):
    if set(rules) != set(SCOPES):
        raise ValueError("Provide console and agent rules")
    rows = []
    for scope, entries in rules.items():
        if not isinstance(entries, list) or len(entries) > 512:
            raise ValueError("Each list supports up to 512 rules")
        for pos, entry in enumerate(entries):
            if not isinstance(entry, dict) or type(entry.get("allow")) is not bool or not isinstance(entry.get("network"), str):
                raise ValueError("Each rule needs an address or CIDR and an allow flag")
            net = ipaddress.ip_network(entry["network"], strict=False)
            rows.append((scope, pos, str(net), entry["allow"]))
    con.execute("DELETE FROM access_rules")
    con.executemany("INSERT INTO access_rules VALUES(?,?,?,?)", rows)


def permits(con, scope, peer, *, direct=True):
    """Apply the rules to a caller. Only a direct loopback connection is always let in:
    one that a proxy on this machine passed on is judged like any other address."""
    address = ipaddress.ip_address(peer)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if direct and str(address) in ("127.0.0.1", "::1"):
        return True
    rows = con.execute("SELECT network,allow FROM access_rules WHERE scope=? ORDER BY position", (scope,)).fetchall()
    for net, allow in rows:
        if address in ipaddress.ip_network(net):
            return bool(allow)
    return not rows
