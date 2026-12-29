"""Role flags and their Noctiflux console surfaces."""

import re


FLAGS = {name: 1 << bit for bit, name in enumerate((
    "Files", "Flows", "Libraries", "Agents", "Log", "Plugins", "Scripts", "Variables",
    "Revisions", "Tasks", "Webhooks", "PauseProcessing", "DockerMods", "Reports", "Tags", "Resources", "Requests",
))}
ALL = sum(FLAGS.values())
PATTERN = re.compile(r"custom:([0-9]{1,6})\Z")

READ = {
    "/agent-settings": "Agents", "/agent-resources": "Agents", "/blueprints": "Flows", "/blueprints/": "Flows", "/system-scripts/": "Scripts",
    "/docker-mods": "DockerMods", "/docker-mod-export/": "DockerMods", "/webhooks": "Webhooks",
    "/formula-export/": "Flows", "/definition-export/": "Flows", "/failure-export/": "Flows", "/failure-graph/": "Flows",
    "/failure-revisions/": "Revisions", "/events/": "Log", "/job-log/": "Log", "/revisions/": "Revisions",
    "/thumbnail/": "Files", "/job-status/": "Files", "/output/": "Files",
    "/manual-job-sources": "Files", "/library-setup": "Libraries",
    "/output-extras/": "Files", "/output-extra/": "Files",
    "/api/reports/elements": "Reports", "/api/reports/detected-file-types": "Reports",
    "/api/reports/export": "Reports", "/report-schedule-options": "Reports", "/report-preview": "Reports", "/console-plugins": "Plugins",
    "/console-revision-flows": "Revisions",
    "/console-plugin-settings/": "Plugins",
    "/server-logs": "Log", "/server-logs/": "Log",
    "/tasks/history/": "Tasks",
    "/console-catalog/variable": "Variables", "/console-catalog/tag": "Tags",
    "/requests": "Requests", "/request-picture/": "Requests",
}
WRITE = {
    "/job-action": "Files", "/jobs": "Files", "/upload": "Files", "/flows": "Flows",
    "/blueprints": "Flows", "/blueprints/": "Flows", "/formulas": "Flows",
    "/manual-jobs": "Files", "/manual-job-upload": "Files", "/queue-rescan": "Files",
    "/native-variables": "Flows", "/validate-native-flow": "Flows", "/failures": "Flows",
    "/libraries": "Libraries", "/agent-settings": "Agents", "/agent-resources": "Agents", "/system-scripts": "Scripts",
    "/tasks": "Tasks", "/webhooks": "Webhooks", "/settings": "PauseProcessing",
    "/docker-mods": "DockerMods", "/report-schedules": "Reports", "/report-mail": "Reports",
    "/console-plugins": "Plugins",
    "/console-plugin-settings/": "Plugins",
    "/console-catalog/variable": "Variables", "/console-catalog/tag": "Tags",
    "/requests": "Requests",
}


# Every signed-in account manages its own password, two-step sign-in, devices, walkthroughs and console preferences.
# The Player page has rules of its own: who may play from which library.
OWN_ACCOUNT = ("/change-password", "/my-devices", "/two-step", "/walkthrough", "/console-preferences", "/player")
# Asking for a film changes nothing until an administrator approves it, so viewers may do it as well.
EVERYBODY = ("/requests",)


def mask(role):
    match = PATTERN.fullmatch(role) if isinstance(role, str) else None
    return int(match[1]) if match and int(match[1]) <= ALL else None


def role_for_mask(value):
    if type(value) is not int or not 0 <= value <= ALL:
        raise ValueError("Choose a valid permission mask")
    return "admin" if value == ALL else f"custom:{value}"


def areas(role):
    selected = mask(role)
    return None if selected is None else [name for name, bit in FLAGS.items() if selected & bit]


def allows(role, area, *, legacy=None):
    selected = mask(role)
    if selected is None:
        return role == "admin" if legacy is None else legacy
    return bool(selected & FLAGS[area])


def route_allowed(role, path, write):
    selected = mask(role)
    if selected is None:
        return True
    path = path.partition("?")[0]
    if path in ("/my-devices", "/two-step", "/walkthrough", "/console-preferences", "/player") or write and path in OWN_ACCOUNT:
        return True
    if not write and (path in ("/", "/api", "/oidc-identity") or (path.count("/") == 1 and path.endswith((".js", ".css"))) or path.startswith(("/fonts/", "/languages", "/player/", "/player_vendor/"))):
        return True
    if write and path == "/repository" or not write and path.startswith("/repository-file/"):
        return bool(selected & (FLAGS["Resources"] | FLAGS["Flows"]))
    mapping = WRITE if write else READ
    return any((path == route or route.endswith("/") and path.startswith(route)) and selected & FLAGS[area]
               for route, area in mapping.items())
