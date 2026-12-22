"""Registry rows for saved modules and saved scripts, so the editor can place them like any element."""

SCRIPT_KINDS = {0: "text", 1: "integer", 2: "flag", 3: "text", 4: "list"}
MODULE_KINDS = {"integer": "integer", "flag": "flag", "slider": "integer"}


def element(identifier, label, **values):
    row = {"id": identifier, "label": label, "group": None, "icon": None, "type": "source", "inputs": 0, "outputs": 0,
           "outcomes": [], "settings": [], "tabs": [], "defaults": {}}
    return row | values


def setting(name, kind, help_text=None, options=None):
    row = {"name": name, "kind": kind, "help": help_text or ""}
    if options:
        row["options"] = [{"label": label, "value": value} for label, value in options]
    return row


def script_element(doc):
    settings = []
    defaults = {}
    for param in doc["parameters"]:
        options = [(value, value) for value in (param.get("options") or ())]
        kind = SCRIPT_KINDS[param["type"]]
        settings.append(setting(param["name"], kind, (param.get("description") or "").lstrip(" -"), options))
        defaults[param["name"]] = {"flag": False, "integer": 0, "list": []}.get(kind, "")
    group, sep, _ = doc["name"].partition(" - ")
    return element("Script:" + doc["uid"], doc["name"], description=doc.get("description") or "",
                   icon="fas fa-scroll", group=group if sep else "Scripts", inputs=1, type="script",
                   outputs=len(doc["outputs"]), outcome_labels=[output["value"] for output in doc["outputs"]],
                   settings=settings, defaults=defaults)


def subflow_element(doc):
    from public_workflows import description_fields

    props = doc.get("properties") or {}
    configured = props.get("outputs")
    labels = []
    if isinstance(configured, dict):
        labels = [str(value) for value in configured.values()]
    elif isinstance(configured, (list, tuple)):
        labels = [value.get("Value", value.get("Label")) if isinstance(value, dict) else str(value)
                  for value in configured]
    settings = []
    defaults = {"output": 1}
    for field in props.get("fields") or []:
        name = field.get("name") if isinstance(field, dict) else None
        if not isinstance(name, str) or not name:
            continue
        options = []
        for option in field.get("options") or []:
            if not isinstance(option, str):
                continue
            label, separator, value = option.partition("|")
            if not separator or not label:
                label = value = option
            options.append((label, value))
        style = field.get("type", "text")
        item = setting(name, MODULE_KINDS.get(style, "text"), field.get("description"), options)
        item["label"] = name.replace("_", " ")
        if style in ("integer", "slider"):
            minimum, maximum = field.get("min", 0), field.get("max", 0)
            if type(minimum) is int and type(maximum) is int and maximum > minimum:
                item["checks"] = [{"type": "range", "min": minimum, "max": maximum}]
        if style == "slider":
            item["inverse"] = bool(field.get("inverse", False))
        settings.append(item)
        defaults[name] = field.get("default")
    row = element("SubFlow:" + doc["id"], doc["name"], description=description_fields(doc).get("description"),
                  inputs=1, outputs=len(labels), outcome_labels=labels, icon="fas fa-subway", group="Modules",
                  type="module", settings=settings, defaults=defaults)
    if not settings:
        row["skip_editor"] = True
    return row
