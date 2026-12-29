"""Starter documents and restoring them while retaining local references."""
from functools import lru_cache
import json
from uuid import UUID, uuid5

import elements

import flow_lifecycle
import native_notifications
import public_workflows as workflows



NAMESPACE = UUID("6b1f0c52-8d1e-4f0a-9a57-48656c6c6669")
UNSET = "0001-01-01T00:00:00"


def starter(name, summary, icon, steps, kind="process", drop=None, fields=None):
    """Build one starter document.

    Each step is ``(key, element, title, settings, routes)``; ``routes`` maps an outcome number to
    the key of the step it leads to. Settings are laid over the element's registered defaults.
    """
    table = elements.table()
    identity = {key: str(uuid5(NAMESPACE, name + "/" + key)) for key, *_ in steps}
    parts = []
    for row, (key, element, title, settings, routes) in enumerate(steps):
        known = table[element]
        model = {**known["defaults"], **settings} if known["defaults"] or settings else None
        parts.append({"id": identity[key], "name": title, "color": None, "read_only": False,
                      "element": element, "x": 96 + 264 * row, "y": 96, "icon": None, "label": None,
                      "inputs": known["inputs"], "outputs": known["outputs"], "custom_color": None,
                      "links": [{"input": 1, "output": outcome, "target": identity[target]}
                                            for outcome, target in sorted(routes.items())] or None,
                      "type": known["type"], "settings": model})
    bound = [{**field, "variable": identity[field["variable"][0]] + "." + field["variable"][1],
              "show_if": identity[field["show_if"][0]] + "." + field["show_if"][1]
              if field["show_if"] else ""} for field in fields] if fields is not None else None
    return {"id": str(uuid5(NAMESPACE, name)), "name": name, "created": UNSET, "modified": UNSET,
            "enabled": False, "revision": 1, "kind": kind, "tags": None, "read_only": False, "default": False,
            "description": summary, "icon": icon, "properties": {"outputs": None, "fields": [], "variables": {}},
            "fields": bound, "drop_options": drop, "steps": parts}


def _encode(name, summary, check, codec):
    return starter(name, summary, "fas fa-film:#F2B24C", [
        ("source", "video.input", None, {}, {1: "check"}),
        ("check", check, "Already there?", {}, {2: "begin"}),
        ("begin", "build.start", None, {}, {1: "video"}),
        ("video", "build.video_encode_simple", None, {"codec": codec, "encoder": "", "quality": 6}, {1: "run"}),
        ("run", "build.run", None, {}, {1: "deliver"}),
        ("deliver", "library.deliver", None, {}, {})])


def _audio(name, summary, element):
    return starter(name, summary, "fas fa-music:#6CC5B0", [
        ("source", "audio.input", None, {}, {1: "convert"}),
        ("convert", element, None, {"skip_if_codec_matches": True}, {1: "deliver"}),
        ("deliver", "library.deliver", None, {}, {})])


def _picture(name, summary, image_format, quality):
    return starter(name, summary, "fas fa-image:#8FB8FF", [
        ("source", "image.input", None, {}, {1: "convert"}),
        ("convert", "image.convert", None, {"format": image_format, "quality": quality}, {1: "deliver"}),
        ("deliver", "library.deliver", None, {}, {})])


def _reading(name, summary, extension, element, settings):
    return starter(name, summary, "fas fa-book:#D8A0E8", [
        ("source", "book.input", None, {}, {1: "check"}),
        ("check", "file.extension_is", "Already there?", {"extensions": [extension]}, {2: "convert"}),
        ("convert", element, None, settings, {1: "deliver"}),
        ("deliver", "library.deliver", None, {}, {})])


def _alert(name, summary, element, settings):
    return starter(name, summary, "fas fa-bell:#FF8A65", [
        ("source", "flow.failure_input", None, {}, {1: "send"}),
        ("send", element, None, {"message": "{file.path}", **settings}, {})], kind="failure")


@lru_cache(maxsize=1)
def definitions():
    """Return the starter documents offered by "restore defaults"."""
    return [
        _encode("Video to HEVC", "Re-encodes video that is not HEVC yet and returns it to the library.",
                "video.is_hevc", "h265"),
        _encode("Video to AV1", "Re-encodes video that is not AV1 yet and returns it to the library.",
                "video.is_av1", "av1"),
        _audio("Music to MP3", "Converts audio that is not MP3 yet.", "audio.to_mp3"),
        _audio("Music to FLAC", "Converts audio that is not FLAC yet.", "audio.to_flac"),
        _picture("Picture to JPEG", "Saves pictures as JPEG at quality 80.", "Jpeg", 80),
        _picture("Picture to WebP", "Saves pictures as WebP at quality 80.", "WebP", 80),
        _reading("Comic to CBZ", "Repacks comics that are not CBZ yet.", "cbz", "comic.convert", {"format": "CBZ"}),
        _reading("Book to EPUB", "Converts books that are not EPUB yet.", "epub", "book.convert", {"format": "epub"}),
        _alert("Failure to Discord", "Posts the failed file to Discord.", "notify.discord",
               {"title": "Noctiflux: a file failed", "message_type": "Warning"}),
        _alert("Failure to Telegram", "Sends the failed file to Telegram.", "notify.telegram", {}),
        _alert("Failure to Gotify", "Sends the failed file to Gotify.", "notify.gotify",
               {"title": "Noctiflux: a file failed"}),
        *(_alert(f"Failure to {name}", f"Sends the failed file to {name}.", "notify." + name.lower(), {"title": "Noctiflux: a file failed"})
          for name in ("ntfy", "Slack", "Teams", "Matrix")),
        starter("Drop: Convert Picture", "Lets a visitor drop a picture and pick the format to get back.",
                "fas fa-image:#8FB8FF", [
                    ("source", "image.input", None, {}, {1: "convert"}),
                    ("convert", "image.convert", None, {"format": "Jpeg", "quality": 70}, {1: "hand"}),
                    ("hand", "drop.move_to_user_folder", None, {}, {})],
                kind="drop",
                drop={"tokens": 5, "extensions": ["jpeg", "jpe", "jpg", "png", "tiff", "bmp", "webp", "heic", "tga", "avif"],
                      "max_file_size": 10000000, "preview_mode": 1},
                fields=[{"name": "format", "variable": ("convert", "format"), "description": "",
                         "show_if": None, "show_value": "", "type": "radio",
                         "data": {"options": [{"name": "WebP", "value": "WebP", "tokens": 0},
                                              {"name": "JPEG", "value": "Jpeg", "tokens": 0},
                                              {"name": "GIF", "value": "Gif", "tokens": 1},
                                              {"name": "PNG", "value": "Png", "tokens": 2}]}},
                        {"name": "quality", "variable": ("convert", "quality"), "description": "",
                         "show_if": ("convert", "format"), "show_value": "/(jpeg|webp)/", "type": "slider",
                         "data": {"min": 1, "max": 100, "default": 70}}]),
    ]


def same_definition(previous, document):
    omitted = {"created", "modified"}
    return ({k:value for k,value in previous.items() if k not in omitted}
            == {k:value for k,value in document.items() if k not in omitted})


def active_failure_flows(con):
    rows = con.execute("""SELECT f.id,f.name,f.is_default,f.enabled,i.uid,e.uid
        FROM failure_flows f LEFT JOIN native_failure_imports i ON i.handler=f.id
        JOIN failure_export_ids e ON e.handler=f.id ORDER BY f.id""")
    return [{"key":key,"name":name,"uid":str(UUID(imported or exported)), "default":bool(default),"enabled":bool(enabled)}
            for key,name,default,enabled,imported,exported in rows]


def find_target(items, name, uid):
    return next((item for item in items if item["name"].casefold()==name.casefold()),
                next((item for item in items if item["uid"]==uid),None))


def restore_failure(con, wanted, existing):
    if not existing:
        native_notifications.import_handler(con, wanted, None)
        return True
    key = existing["key"]
    state = native_notifications.handler_state(con,key)
    saved = json.loads(state[2]) if state[2] is not None else {}
    steps = native_notifications.compile_handler(wanted, authored=True)
    if (existing["name"] == wanted["name"] and existing["enabled"] == wanted["enabled"]
            and existing["default"] == wanted["default"] and same_definition(saved,wanted)
            and json.loads(state[1])==steps):
        return False
    native_notifications.record_revision(con,key,state)
    native_notifications.store_working_document(con, key, json.dumps(wanted))
    con.execute("UPDATE failure_flows SET name=?,steps=?,enabled=?,is_default=? WHERE id=?",
                (wanted["name"],json.dumps(steps),wanted["enabled"],wanted["default"],key))
    return True


def restore(con, replace=False):
    existing = workflows.flow_catalog(con)
    rows = [{"key":key,"name":name,"uid":existing.get(key,{}).get("id")}
            for key,name in con.execute("SELECT id,name FROM flows ORDER BY id")]
    handlers = active_failure_flows(con)
    changed = 0
    for seed in definitions():
        doc = dict(seed)
        choices = handlers if doc["kind"] == "failure" else rows
        current = find_target(choices,doc["name"],doc["id"])
        if not current and flow_lifecycle.linked_id(con, doc["id"]) is not None:
            continue
        if current and not replace:
            continue
        if current and current["uid"]:
            doc["id"] = current["uid"]
        if doc["kind"] == "failure":
            if restore_failure(con,doc,current):
                changed += 1
            continue
        key = current["key"] if current else None
        previous = existing.get(key)
        if previous and same_definition(previous,doc):
            continue
        last = workflows.write_flow(con,key,doc,previous,check_references=False)
        changed += 1
        if previous and previous["id"] != last["id"]:
            raise flow_lifecycle.Conflict("Restoring a blueprint cannot change its saved identifier")
    return changed
