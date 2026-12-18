"""Job details shared by the desk and signed API."""
import json

import drop
import file_properties
import libraries
import native_job_history
import reporting
import flux_extras


def details(con, data, key):
    if libraries.is_replaced(con, key):
        return None
    row = con.execute("SELECT id,name,status,stage,(SELECT name FROM file_display_names WHERE job=jobs.id) FROM jobs WHERE id=?", (key,)).fetchone()
    if not row:
        return None
    tags = file_properties.tag_list(con,row[0])
    properties=dict(con.execute("SELECT name,value FROM file_properties WHERE job=? ORDER BY name",(row[0],)))
    details = dict(zip(("id","name","status","stage","display_name"),row),tags=tags,properties=properties)
    if details["status"] == "Running":
        percent, info, overall = reporting.step_details(row[0], row[2], row[3])
        details["stepPercent"] = percent
        if info:
            details["stepInfo"] = info
        if overall is not None:
            details["overallPercent"] = overall
    original_size, final_size, started, ended, agent, folder_size, discovered = con.execute(
        f"""SELECT r.input_bytes,COALESCE(m.bytes,r.output_bytes),r.started,r.finished,r.agent,
                   {reporting.FOLDER_ORIGINAL_SIZE_SQL},r.discovered_media
           FROM report_jobs r JOIN jobs j ON j.id=r.job
           LEFT JOIN reported_missing_outputs m ON m.job=r.job WHERE r.job=?""", (row[0],)
    ).fetchone()
    facts = libraries.job_provenance(con,row[0])
    library = con.execute("SELECT uid,name FROM report_library WHERE job=?", (row[0],)).fetchone()
    relative = libraries.original_relative(con,row[0])
    if library:
        details.update(LibraryUid=library[0], LibraryName=library[1])
    elif libraries.job_library_uid(con,row[0]) == libraries.MANUAL_LIBRARY_UID:
        details.update(LibraryUid=libraries.MANUAL_LIBRARY_UID, LibraryName="Manually Added")
    details.update(RelativePath=relative or "", IsDirectory=bool(facts and facts.get("input_type")=="folder"))
    rejected_folder = (details["IsDirectory"] and row[2] == "Failed" and original_size == 0
                       and final_size is None and con.execute(
                           "SELECT json_extract(steps,'$.assignedFailure') IS NOT NULL FROM jobs WHERE id=?",
                           (key,)).fetchone()[0])
    if details["IsDirectory"]:
        original_size = folder_size
        if rejected_folder:
            final_size = 0
    elif original_size is None:
        try:
            original_size = (data / row[0] / "input").stat().st_size
        except FileNotFoundError:
            pass
    details.update(OriginalSize=original_size, FinalSize=final_size, AgentName=agent,
                   ProcessingStarted=started, ProcessingEnded=ended)
    submission = drop.submission_details(con,row[0])
    if submission:
        details["Additional"] = submission
    else:
        mime = con.execute("SELECT mime FROM file_output_mime WHERE job=?", (row[0],)).fetchone()
        if mime:
            details["Additional"] = {"MimeType":mime[0]}
    if details["display_name"] is not None:
        details.setdefault("Additional", {})["DisplayName"] = details["display_name"]
    reprocess = con.execute("SELECT attempt,targeted FROM workflow_reprocess_attempts WHERE job=?", (key,)).fetchone()
    if reprocess:
        details.setdefault("Additional", {})["Reprocessing"] = bool(reprocess[1])
    details["nodeResults"] = reporting.node_results(con,row[0],attempt=reprocess[0] if reprocess else None)
    details["ExecutedNodes"] = reporting.executed_nodes(details["nodeResults"])
    traits = con.execute("SELECT traits FROM file_traits WHERE job=?", (row[0],)).fetchone()
    if traits:
        details.setdefault("Additional", {})["Traits"] = json.loads(traits[0])
    details["executedParts"] = reporting.job_elements(con,row[0])
    details["flowUsed"] = file_properties.flow_identity(con,row[0])
    metadata=con.execute("SELECT payload FROM file_media_metadata WHERE job=?",(row[0],)).fetchone()
    if metadata:
        media = json.loads(metadata[0])
        if "metaId" in media:
            details.setdefault("Additional", {}).update(MetaId=media["metaId"], MetaIdAdditional=media["metaIdAdditional"])
            details["mediaMetadata"] = media["metadata"]
        else:
            details["mediaMetadata"] = media
    if row[2] in ("Complete", "Failed") and (snapshot := con.execute(
        "SELECT original,final FROM file_workflow_metadata WHERE job=?", (row[0],)
    ).fetchone()):
        original, current = (json.loads(value) if value is not None else None for value in snapshot)
        details.update(originalMetadata=original, workflowMetadata=current)
    if history := native_job_history.read(con,key):
        details.update(archived=True,RelativePath=history["relativePath"],IsDirectory=history["isDirectory"],
                       originalMetadata=history["originalMetadata"],mediaMetadata=history["finalMetadata"])
        if history["additional"]:
            details["Additional"] = history["additional"]
            if (archived_properties := file_properties.native_snapshot(history["additional"])) is not None:
                details["properties"] = archived_properties
    else:
        if details["properties"]:
            details.setdefault("Additional", {})["Properties"] = details["properties"]
        if discovered:
            media_file_info = json.loads(discovered).get("media_file_info")
            if media_file_info is not None:
                details.setdefault("Additional", {})["MediaFileInfo"] = media_file_info
    delivery = con.execute("SELECT name,delivered FROM flux_delivery WHERE job=? AND delivered IS NOT NULL",
                           (key,)).fetchone()
    if delivery:
        details.setdefault("Additional", {})["FluxOutput"] = dict(FolderName=delivery[0], RelativePath=delivery[1])
    if details["status"] == "Complete" and not delivery and not details.get("archived") and flux_extras.manifest(data / key):
        details["hasExtras"] = True
    return details
