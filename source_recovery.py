"""Job checkpoints and verified cleanup for native original-file operations."""
import hashlib
import json
import os
import re
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

import native_files as fs
import recycle_bin
from native_move import claim, entry_info, fingerprint, locked_directory
from path_filters import MOVE_RECORD_PREFIX

ACTION = "native-source-effect"
REPLACEMENT_ROLLBACK = "native-replacement-rollback"
REPLACEMENT_CONTEXT = "nativeReplacementRollback"
REPLACEMENT_HEADER = "X-Native-Replacement-Rollback"
REPLACEMENT_RECHECK = "native-replacement-recheck"
RECHECK_CONTEXT = "nativeReplacementRecheck"
RECHECK_HEADER = "X-Native-Replacement-Recheck"
CONTEXT = "nativeSourceEffects"
HEADER = "X-Native-Source-Effects"
FOLDER_CONTEXT = "nativeFolderEffects"
FOLDER_HEADER = "X-Native-Folder-Recovery"
FOLDER_PENDING = "resumeNativeFolderDeletion"
PRUNE_CONTEXT = "nativePruneEffects"
PRUNE_HEADER = "X-Native-Prune-Recovery"
TREE_CONTEXT = "nativeSourceFolderTrees"
TREE_HEADER = "X-Native-Source-Folder-Trees"
CONDITIONAL_TREE_HEADER = "X-Native-Conditional-Source-Folder-Trees"
RECEIPT = ".native-source-effects.json"
NODES = frozenset((fs.MOVE, fs.DELETE_ORIGINAL, fs.DELETE_PATH, fs.DELETE))
STAMP = re.compile(r"-?\d+(?::-?\d+){4}")


def valid_stamp(value):
    return isinstance(value, str) and len(value) <= 160 and STAMP.fullmatch(value) is not None


def active_replacement_source(con, job, part):
    from libraries import job_provenance
    from queue_controls import stopped

    if not isinstance(part, str) or not part or len(part) > 160:
        raise ValueError("Invalid replacement step")
    row = con.execute("SELECT steps FROM jobs WHERE id=? AND status='Running'", (job,)).fetchone()
    source = job_provenance(con, job)
    if not row or not source or source.get("input_type") == "folder" or stopped(con, job):
        raise ValueError("Replacement rollback requires a running watched file job")
    plan = json.loads(row[0])
    definitions = plan.get("definitions", {}).values() if isinstance(plan, dict) and "definitions" in plan else (plan,)
    if not any(node.get("id") == part and node.get("native") == fs.REPLACE_ORIGINAL
               for definition in definitions if isinstance(definition, dict)
               for node in definition.get("nodes", ())):
        raise ValueError("Replacement step is outside the queued flow")
    return source


def replacement_recheck(con, job, part, signature):
    """Persist the finished cleanup before the runner removes its journal."""
    source = active_replacement_source(con, job, part)
    watched = con.execute("""SELECT 1 FROM library_queue q JOIN library_files f
        ON f.job_id=q.job_id AND f.library_id=q.library_id WHERE q.job_id=?""", (job,)).fetchone()
    if not watched or signature != source["signature"]:
        raise ValueError("Replacement recheck differs from the watched source")
    con.execute("""INSERT INTO replacement_rechecks(job,part,signature) VALUES(?,?,?)
        ON CONFLICT(job) DO UPDATE SET part=excluded.part,signature=excluded.signature""", (job, part, signature))
    return True


def replacement_rollback(con, job, part, changes):
    """Store verified change times for the entries restored by a running Replace Original."""
    source = active_replacement_source(con, job, part)
    filename = fs.relative_parts(source["relative"])[-1]
    siblings = source.get("siblings", {})
    if not isinstance(changes, dict) or not 1 <= len(changes) <= 2:
        raise ValueError("Invalid restored replacement entries")
    original_before = source["signature"]
    changed = False
    for name, change in changes.items():
        original = name == filename
        if not fs.leaf(name) or not (original or (name in siblings and Path(name).stem == Path(filename).stem)):
            raise ValueError("Replacement rollback entry is outside the queued source")
        previous = source["signature"] if original else siblings[name]
        if (not isinstance(change, list) or len(change) != 2 or not all(map(valid_stamp, change))
                or previous not in change
                or change[0].rsplit(":", 1)[0] != change[1].rsplit(":", 1)[0]
                or int(change[1].rsplit(":", 1)[1]) < int(change[0].rsplit(":", 1)[1])):
            raise ValueError("Replacement rollback differs from the queued identity")
        if previous == change[1]:
            continue  # A worker can resend an acknowledged restoration.
        changed = True
        if original:
            source["signature"] = change[1]
        else:
            siblings[name] = change[1]
    if changed:
        con.execute("UPDATE job_provenance SET facts=? WHERE job=?", (json.dumps(source), job))
        if source["signature"] != original_before:
            from libraries import tracked_source

            tracked = tracked_source(con, job)
            if tracked:
                con.execute("UPDATE library_files SET signature=? WHERE job_id=? AND relative_path=? AND signature=?",
                            (source["signature"], job, tracked.index_path, original_before))
    return True


def has_checkpoint(data, job):
    return (data / job / RECEIPT).is_file()


def read_checkpoints(receipt):
    try:
        return json.loads(receipt.read_bytes())
    except FileNotFoundError:
        return {}


def has_prune_checkpoint(data, job):
    return any("prune" in record for record in read_checkpoints(data / job / RECEIPT).values())


def prune_started(records, source):
    depth = len(fs.relative_parts(source["relative"])) - 1
    return any(record["source"] == source["signature"] and (progress := record.get("prune"))
               and ((not progress["skipped"] and progress["signature"] is not None) or progress["depth"] < depth)
               for record in records.values())


def junction_checkpoint_fields(source, progress):
    if not {"junctions", "retained"} & progress.keys():
        return set()
    from folder_input import junction_ancestors

    depth = progress.get("depth")
    entries = progress.get("entries")
    queued = source.get("source_folder_trees", {}).get(str(depth), {})
    junctions = progress.get("junctions")
    if (progress.get("tree") is not True or not isinstance(entries, dict) or not junctions
            or junctions != [name for name in queued.get("junctions", []) if name in entries]
            or any(name + "/" not in entries for name in junction_ancestors(junctions))):
        raise ValueError("Source folder checkpoint contains an unrecorded junction")
    if "retained" in progress:
        if (progress["retained"] is not True or progress.get("complete") is not True
                or progress.get("skipped") is not True):
            raise ValueError("Invalid retained source folder checkpoint")
        return {"junctions", "retained"}
    return {"junctions"}


def completed_prune(previous, progress):
    expected = {**previous, "complete": True, "skipped": progress["skipped"]}
    if progress.get("retained"):
        expected["retained"] = True
    return progress == expected


def validate_prune_checkpoint(source, nodes, previous, progress):
    parts = fs.relative_parts(source["relative"])
    folder = source.get("input_type") == "folder"
    depth = fs.source_folder_start_depth(parts, folder)
    tree = progress.get("tree")
    fields = {"depth", "signature", "entries", "complete", "skipped"}
    if tree is True:
        fields.add("tree")
    fields.update(junction_checkpoint_fields(source, progress))
    if (set(progress) != fields
            or type(progress["depth"]) is not int or not 1 <= progress["depth"] <= depth
            or type(progress["complete"]) is not bool or type(progress["skipped"]) is not bool
            or (progress["skipped"] and not progress["complete"]) or not isinstance(progress["entries"], dict)):
        raise ValueError("Invalid source-folder cleanup checkpoint")
    index, stamp, entries, complete = (progress[key] for key in ("depth", "signature", "entries", "complete"))
    if not any(node["native"] == fs.DELETE and node["model"].get("if_empty") is True
               and (index == depth or not node["model"].get("top_most_only")) for node in nodes):
        raise ValueError("Source-folder cleanup is outside the queued flow")
    if stamp is None:
        if entries or not progress["skipped"] or tree:
            raise ValueError("Invalid skipped source folder")
    elif (not valid_stamp(stamp) or len(source["directories"]) != depth + 1
          or [int(part) for part in stamp.split(":")[:2]] != source["directories"][index]):
        raise ValueError("Invalid queued source folder identity")
    if tree:
        queued = source.get("source_folder_trees", {}).get(str(index))
        if (index != depth or not source.get("conditional_prune") or queued is None
                or not all(valid_stamp(value) for value in entries.values())
                or not fs.same_source_folder_members(entries, queued["entries"])):
            raise ValueError("Conditional source folder cleanup differs from its queued snapshot")
    else:
        recorded = ({**source["siblings"], parts[-1]: source["signature"]} if not folder and index == depth else
                    source.get("ancestor_files", {}).get("/".join(parts[:index]), {}))
        if any(not valid_stamp(value) or recorded.get(name) != value for name, value in entries.items()):
            raise ValueError("Source-folder cleanup includes an unrecorded file")
    if previous is None:
        valid = index == depth and (stamp is None or not complete)
    elif previous == progress:
        return
    elif previous["complete"]:
        valid = (not previous["skipped"] and index == previous["depth"] - 1
                 and (stamp is None or not complete))
    else:
        valid = complete and completed_prune(previous, progress)
    if not valid:
        raise ValueError("Invalid source-folder cleanup sequence")


def validate_tree_checkpoint(source, nodes, previous, progress):
    fields = {"depth", "signature", "entries", "complete", "skipped", "tree"}
    fields.update(junction_checkpoint_fields(source, progress))
    if (set(progress) != fields or progress["tree"] is not True
            or progress["skipped"] is not bool(progress.get("retained"))
            or type(progress["depth"]) is not int or type(progress["complete"]) is not bool
            or not valid_stamp(progress["signature"]) or not isinstance(progress["entries"], dict)
            or not all(valid_stamp(value) for value in progress["entries"].values())):
        raise ValueError("Invalid recursive source folder checkpoint")
    parts = fs.relative_parts(source["relative"])
    folder = source.get("input_type") == "folder"
    depth = progress["depth"]
    if depth < 1 or not any(node["native"] == fs.DELETE and not node["model"].get("if_empty")
                            and fs.source_folder_tree_depth(node["model"], parts, folder) == depth for node in nodes):
        raise ValueError("Source-folder cleanup is outside the queued flow")
    queued = source.get("source_folder_trees", {}).get(str(depth))
    if (queued is None or progress["signature"].split(":", 2)[:2] != queued["signature"].split(":", 2)[:2]
            or not fs.same_source_folder_members(progress["entries"], queued["entries"])):
        raise ValueError("Recursive source folder cleanup differs from its queued snapshot")
    if (previous is None and progress["complete"]
            or previous is not None and previous != progress and (
                previous["complete"] or not progress["complete"] or not completed_prune(previous, progress))):
        raise ValueError("Invalid source-folder cleanup sequence")


def checkpoint(con, data, job, step, proposed):
    """Store only receipts for saved nodes on an active watched job."""
    from libraries import job_provenance, save_receipt
    from queue_controls import stopped

    if not isinstance(step, str) or len(step) > 160:
        raise ValueError("Invalid native source-effect step")
    part, separator, visit = step.rpartition(":")
    if not separator or not part or not re.fullmatch(r"[1-9][0-9]{0,9}", visit):
        raise ValueError("Invalid native source-effect step")
    row = con.execute("SELECT steps FROM jobs WHERE id=? AND status='Running'", (job,)).fetchone()
    source = job_provenance(con, job)
    if not row or not source or stopped(con, job):
        raise ValueError("Native source effects require a running watched job")
    folder = source.get("input_type") == "folder"
    plan = json.loads(row[0])
    if not isinstance(plan, dict):
        raise ValueError("Native source effect is outside the queued flow")
    definitions = plan["definitions"].values() if "definitions" in plan else (plan,)
    eligible = ((fs.DELETE_PATH, fs.DELETE, fs.DELETE_ORIGINAL) if source.get("folder_root_link")
                else (fs.DELETE_PATH, fs.DELETE) if folder else NODES)
    nodes = [node for definition in definitions for node in definition.get("nodes", [])
             if node.get("id") == part and node.get("native") in eligible]
    if not nodes:
        raise ValueError("Native source effect is outside the queued flow")
    receipt = data / job / RECEIPT
    records = read_checkpoints(receipt)
    current = records.get(step)
    removal_prepared = any(item["delete"] and item["source"] == source["signature"]
                           for item in records.values())
    if proposed is not None:
        fields = {"source", "destination", "installed", "delete", "consumed"}
        pruning = isinstance(proposed, dict) and "prune" in proposed
        if pruning:
            fields.add("prune")
        if folder and not pruning:
            fields.update(("parent", "complete"))
        if (not isinstance(proposed, dict) or set(proposed) != fields
                or proposed["source"] != source["signature"] or type(proposed["delete"]) is not bool):
            raise ValueError("Invalid native source-effect record")
        if pruning:
            progress = proposed["prune"]
            if (not proposed["delete"] or not isinstance(progress, dict) or any(proposed[key] is not None
                    for key in ("destination", "installed", "consumed")) or (current and "prune" not in current)):
                raise ValueError("Invalid source-folder cleanup checkpoint")
            previous = current["prune"] if current else None
            conditional = any(node["native"] == fs.DELETE and node["model"].get("if_empty") is True for node in nodes)
            if progress.get("tree") and not conditional:
                validate_tree_checkpoint(source, nodes, previous, progress)
            else:
                validate_prune_checkpoint(source, nodes, previous, progress)
            token = current["token"] if current else uuid4().hex
            if current is None or current["prune"] != proposed["prune"]:
                current = records[step] = {**proposed, "token": token}
                save_receipt(receipt, records)
            return {"effect": current, "verified": current, "removal_prepared": True, "prune_started": True}
        if current and "prune" in current:
            raise ValueError("Native source-effect record changed")
        if folder:
            parent = proposed["parent"]
            if (not isinstance(parent, list) or len(parent) != 2 or any(type(part) is not int for part in parent)
                    or type(proposed["complete"]) is not bool):
                raise ValueError("Invalid source folder parent identity")
        if proposed["destination"] is not None and any(node["native"] == fs.MOVE for node in nodes):
            destination, installed = proposed["destination"], proposed["installed"]
            if (not isinstance(destination, str) or len(destination) > 4096
                    or not fs.leaf(fs.absolute(destination).name)
                    or not valid_stamp(installed)):
                raise ValueError("Invalid published move destination")
            consumed = proposed["consumed"]
            if consumed is not None and (not isinstance(consumed, list) or len(consumed) != 2
                    or not isinstance(consumed[0], str) or len(consumed[0]) > 4096
                    or not fs.leaf(fs.absolute(consumed[0]).name)
                    or not valid_stamp(consumed[1])):
                raise ValueError("Invalid consumed working file")
        elif (not any(node["native"] in (fs.DELETE_ORIGINAL, fs.DELETE_PATH)
                      or (source.get("folder_root_link") and node["native"] == fs.DELETE)
                      for node in nodes) or not proposed["delete"] or any(proposed[key] is not None for key in ("destination", "installed", "consumed"))):
            raise ValueError("Invalid original-file deletion record")
        if folder and proposed["complete"]:
            if not current or any(current[key] != proposed[key] for key in fields - {"complete"}):
                raise ValueError("Source folder completion requires the original checkpoint")
            if not current["complete"]:
                current["complete"] = True
                save_receipt(receipt, records)
        elif current is None or not removal_prepared:
            current = records[step] = {**proposed, "token": uuid4().hex}
            save_receipt(receipt, records)
        elif {key: current[key] for key in proposed} != proposed:
            raise ValueError("Native source-effect record changed")
        removal_prepared |= proposed["delete"]
    final = current
    if final and final["destination"]:
        for item in records.values():
            if item["consumed"] == [final["destination"], final["installed"]]:
                final = item
    return {"effect": current, "verified": final, "removal_prepared": removal_prepared,
            "prune_started": not folder and prune_started(records, source)}


def holding_name(token, operation):
    return MOVE_RECORD_PREFIX + hashlib.sha256(f"{token}:{operation}".encode()).hexdigest()


def retire_original(parent, name, expected, token, logical=None):
    with locked_directory(parent, holding_name(token, "original")) as held:
        current = entry_info(parent, name)
        saved = entry_info(held, "claimed")
        if saved is not None:
            if fingerprint(saved, stable=True) != expected.rsplit(":", 1)[0] or current is not None:
                raise ValueError("Original changed during interrupted deletion")
        elif current is None:
            return  # The recorded deletion already removed the original.
        else:
            claim(parent, name, held, expected)
        if logical is None:
            os.unlink("claimed", dir_fd=held)
        else:
            recycle_bin.discard(held, "claimed", logical, "Deleted")
        os.fsync(held)


def matching_payload(first, second):
    before = [os.fstat(reader.fileno()) for reader in (first, second)]
    if before[0].st_size != before[1].st_size:
        return False
    first.seek(0)
    second.seek(0)
    while block := first.read(1024 * 1024):
        if block != second.read(len(block)):
            return False
    return all(fs.signature(old) == fs.signature(os.fstat(reader.fileno()))
               for old, reader in zip(before, (first, second)))


def retire_recreated(parent, name, expected, token, installed):
    """Remove a replay's identical interim archive without republishing the result."""
    with locked_directory(parent, holding_name(token, "interim")) as held:
        if entry_info(held, "claimed") is not None:
            with fs.checked_file(held, "claimed") as prior:
                if not matching_payload(prior, installed):
                    raise ValueError("Held interim file differs from the published result")
            os.unlink("claimed", dir_fd=held)
            os.fsync(held)
        if entry_info(parent, name) is None:
            return  # An earlier replay or a recorded downstream move already consumed this alias.
        with fs.checked_file(parent, name, expected) as current:
            if not matching_payload(current, installed):
                raise ValueError("Recreated working file differs from the published result")
        claim(parent, name, held, expected)
        os.unlink("claimed", dir_fd=held)
        os.fsync(held)


def replay_move(dest, name, logical_name, checkpoint, working, published_source, published_name):
    effect, verification = checkpoint["effect"], checkpoint["verified"]
    with ExitStack() as stack:
        verified_parent, verified_name = dest, name
        if verification["destination"] != str(logical_name):
            if entry_info(dest, name) is not None:
                raise ValueError("A new file occupies a consumed move destination")
            root, parts = fs.mapping(verification["destination"])
            if not parts:
                raise ValueError("Invalid consumed move destination")
            base = stack.enter_context(fs.directory_fd(root))
            verified_parent = fs.descend(base, parts[:-1], stack)[-1]
            verified_name = parts[-1]
        try:
            installed = stack.enter_context(fs.checked_file(verified_parent, verified_name, verification["installed"]))
        except (OSError, ValueError) as error:
            raise ValueError("Published move destination changed since its checkpoint") from error
        if not matching_payload(working, installed):
            raise ValueError("Working file differs from the published move destination")
        if published_source and Path(published_name) != logical_name:
            retire_recreated(*published_source, effect["token"], installed)
        return effect["installed"]
