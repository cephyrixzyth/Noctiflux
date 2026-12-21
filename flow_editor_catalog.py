"""Element rows for saved modules, saved scripts and the packaged registry."""
from functools import lru_cache

import elements as element_registry
PART_DEFAULTS = {"read_only":False, "baseClass":None, "description":None, "displayName":None,
                 "icon":None, "variables":None, "noEditorOnAdd":False, "inputs":0, "outputs":0,
                 "helpUrl":None, "type":0, "failureNode":False, "group":None, "outputLabels":None,
                 "fields":[], "tabs":[], "model":{}, "obsolete":False, "obsoleteMessage":None,
                 "licenseLevel":0, "customColor":None}
FIELD_DEFAULTS = {"readOnlyValue":None, "copyValue":None, "customFieldAction":None, "order":0,
                  "type":None, "baseClass":None, "label":None, "helpText":None, "placeholder":None,
                  "description":None, "flexGrow":False, "hideLabel":False, "inputType":0, "tab":None,
                  "uiOnly":False, "variables":None, "parameters":None, "changeValues":None,
                  "validators":None, "disabledConditions":None, "conditions":None}


@lru_cache(maxsize=1)
def packaged():
    data = element_registry.registry()
    result = {"partLabels": {}, "plugins": [], "subflow": []}
    for group, target in (("elements", "plugins"), ("modules", "subflow")):
        for source in data[group]:
            row = {key: value for key, value in source.items() if key not in ("outcomes", "caption")}
            if row["fields"] is not None:
                row["fields"] = [FIELD_DEFAULTS | {key: value for key, value in field.items() if key != "help"}
                                 | {"helpText": field.get("help")} for field in row["fields"]]
            row["displayName"] = row["name"]
            if source["outcomes"]:
                row["outputLabels"] = list(source["outcomes"])
            result[target].append(PART_DEFAULTS | row)
            result["partLabels"][row["uid"]] = element_registry.caption(row["uid"])
    return result


def element(identifier, name, **values):
    return PART_DEFAULTS | {"uid":identifier, "name":name, "displayName":name} | values | {"licenseLevel":0}


SUBFLOW_FIELDS = {0:13, 1:6, 2:2, 3:10, 4:3, 6:18}
SCRIPT_FIELDS = {0:13, 1:6, 2:2, 3:3, 4:37}


def form_field(name, order, typ, description=None, options=None):
    values = {"Options":[{"Label":label, "Value":value} for label, value in options]} if options else None
    return FIELD_DEFAULTS | {"name":name, "order":order, "inputType":typ,
                            "description":description, "parameters":values}


def script_element(doc):
    fields = []
    model = {}
    for order, param in enumerate(doc["parameters"], 1):
        options = [(value, value) for value in (param.get("options") or ())]
        typ = SCRIPT_FIELDS[param["type"]]
        fields.append(form_field(param["name"], order, typ, (param.get("description") or "").lstrip(" -"), options))
        model[param["name"]] = {2:False, 6:0, 37:[]}.get(typ, "")
    group, sep, _ = doc["name"].partition(" - ")
    return element("Script:"+doc["uid"], doc["name"], description=doc.get("description") or "",
                   icon="fas fa-scroll", group=group if sep else "Scripts", inputs=1, type=9,
                   outputs=len(doc["outputs"]), outputLabels=[output["value"] for output in doc["outputs"]],
                   fields=fields, model=model)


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
    fields = []
    model = {"output":1}
    for field in props.get("fields") or []:
        name = field.get("Name") if isinstance(field, dict) else None
        if not isinstance(name, str) or not name:
            continue
        options = []
        for option in field.get("Options") or []:
            if not isinstance(option, str):
                continue
            label, separator, value = option.partition("|")
            if not separator or not label:
                label = value = option
            options.append({"Label": label, "Value": value})
        style = field.get("Type", 0)
        kind = SUBFLOW_FIELDS.get(style, 13)
        item = form_field(name, 0, kind, field.get("description"))
        if options:
            item["parameters"] = {"Options": options}
        item["label"] = name.replace("_", " ")
        if style in (1, 6):
            minimum, maximum = field.get("IntMinimum", 0), field.get("IntMaximum", 0)
            if type(minimum) is int and type(maximum) is int and maximum > minimum:
                item["validators"] = [{"Minimum":minimum,"Maximum":maximum,"Type":"Range"}]
        if style == 6:
            item["parameters"] = {"Inverse":bool(field.get("Inverse", False))}
        fields.append(item)
        model[name] = field.get("DefaultValue")
    return element("SubFlow:"+doc["Uid"], doc["Name"],
                   description=description_fields(doc).get("description"),
                   inputs=1, outputs=len(labels), outputLabels=labels, noEditorOnAdd=not fields,
                   icon="fas fa-subway", group="Sub Flows", type=10, fields=fields, model=model)
