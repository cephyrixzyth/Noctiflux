"""Aggregate Forge task receipts for the administrator dashboard."""
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_UP, localcontext
from html import escape
import json
import re


WINDOWS = {"24h":86400, "7d":7*86400, "30d":30*86400}
STATES = {"Pending":"Queued", "Running":"Running", "Completed":"Complete",
          "Failed":"Failed", "Cancelled":"Cancelled"}
TASK_TYPE_ORDER = ("ComputeVmaf","AudioNormalization","GenerateSubtitles","DetectLanguage",
                   "NarrationPolisher","SubtitleTranslator","ImageSubtitleConverter",
                   "SubtitleIdentification","SubtitleSync","Test")
TASK_DETAIL_NAMES = {
    "audionormalization":"Audio Normalization",
    "computevmaf":"Compute VMAF",
    "detectlanguage":"Detect Language",
    "generatesubtitles":"Generate Subtitles",
    "imagesubtitleconverter":"Image Subtitle Converter",
    "subtitleidentification":"Subtitle Identification",
    "subtitlesync":"Subtitle Sync",
    "subtitletranslator":"Subtitle Translator",
}


def enum_filter(value, members):
    value = value.strip()
    if re.fullmatch(r"[+-]?[0-9]{1,10}", value):
        ordinal = int(value)
        if -2**31 <= ordinal < 2**31:
            return members[ordinal] if 0 <= ordinal < len(members) else ""
    ordinal = 0
    for name in value.split(","):
        try:
            ordinal |= members.index(name.strip())
        except ValueError:
            return None
    return members[ordinal] if ordinal < len(members) else ""


def duration_label(duration):
    minutes, seconds = divmod(max(0, int(round(duration, 6))), 60)
    if minutes < 60:
        return f"{minutes}:{seconds:02d}"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}"


def reason_label(value):
    if not value or not value.strip():
        return "Unknown failure"
    label = re.sub(r" +", " ", value.replace("\r\n"," ").replace("\n"," ").replace("\t"," ")).strip()
    return label if len(label)<=48 else label[:48]+"..."


def result_text(kind, state, error, raw, parameters):
    if state == "Cancelled":
        return "Cancelled"
    if state == "Failed":
        return error or ""
    if state != "Complete":
        return ""
    value = json.loads(raw) if raw else None
    if not isinstance(value,dict):
        return "Success"

    def number(item):
        if type(item) not in (int,float):
            return "0"
        value = Decimal(str(item))
        if not value.is_finite():
            return "0"
        with localcontext(prec=max(28,value.adjusted()+5)):
            rounded = value.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        return format(rounded,"f").rstrip("0").rstrip(".") if rounded else "0"

    if kind == "audionormalization":
        audio_filter = value.get("filter") or ""
        return audio_filter if audio_filter.strip() else "Success"
    if kind == "computevmaf" and "vmaf" in value:
        return number(value["vmaf"])
    if kind == "detectlanguage":
        code = value.get("detectedLanguageCode")
        return "Detected language: " + (code if code is not None else "und")
    if kind == "subtitleidentification":
        return "Detected subtitle language: " + (value.get("detectedLanguageCode") or "")
    if kind == "generatesubtitles":
        tracks = value.get("tracks") or []
        kinds = Counter(track.get("kind","").lower() for track in tracks)
        cues = sum(track.get("cueCount",str(track.get("content","")).count(" --> ")) for track in tracks)
        return f"{len(tracks)} track(s), full={kinds['full']}, forced={kinds['forced']}, {cues} cue(s)"
    cues = value.get("cueCount", 0)
    if kind == "subtitlesync":
        offset, scale = number(value.get("offsetSeconds")), number(value.get("framerateScaleFactor"))
        return f"Offset {offset}s, scale {scale}, {cues} cue(s)"
    if kind == "imagesubtitleconverter":
        language = value.get("language") or ""
        return f"{cues} cue(s) ({language if language.strip() else 'unknown'})"
    if kind == "subtitletranslator":
        fields = {name.casefold(): item for name,item in json.loads(parameters or "{}").items()}
        source = value.get("sourceLanguageCode",fields.get("sourcelanguagecode",""))
        target = value.get("targetLanguageCode",fields.get("targetlanguagecode",""))
        return f"Translated '{source}' to '{target}': {cues} cue(s), errors: {value.get('errorCount',0)}"
    return "Success"


def aggregate(rows, boundary, limit, labels):
    outcomes = defaultdict(Counter)
    durations = defaultdict(list)
    reasons = Counter()
    current, previous, failed, previous_failed = 0, 0, 0, 0
    recent = []
    for key, kind, name, agent, created, started, completed, state, error, relevant in rows:
        if relevant < boundary:
            previous += 1
            previous_failed += state=="Failed"
            continue
        current += 1
        label = labels.get(kind, kind)
        if len(recent)<limit:
            recent.append({"id":key,"kind":kind,"name":name,"agent":agent,"state":state,
                           "created":created,"started":started,"completed":completed,
                           "error":error,"relevant":relevant})
        if state in ("Complete","Failed"):
            outcomes[label][state] += 1
            if started is not None and completed is not None:
                durations[label].append(completed-started)
        if state=="Failed":
            failed += 1
            reasons[reason_label(error)] += 1
    top_outcomes = sorted(outcomes.items(), key=lambda pair:(-pair[1].total(),pair[0]))[:4]
    top_times = sorted(((label,sum(values)/len(values)) for label,values in durations.items()),
                       key=lambda pair:(-pair[1],pair[0]))[:4]
    top_reasons = sorted(reasons.items(), key=lambda pair:(-pair[1],pair[0]))[:4]
    outcome_values = []
    for label, counts in top_outcomes:
        ok = counts["Complete"]
        errors = counts["Failed"]
        parts = []
        if ok:
            parts.append(f"{ok} ok")
        if errors:
            parts.append(f"{errors} failed")
        outcome_values.append({"label":label,"percentage":ok/counts.total()*100,"value":", ".join(parts)})
    time_sum = sum(value for _, value in top_times)
    reason_sum = sum(value for _, value in top_reasons)
    return {
        "metrics":{"totalTasks":current,"failedTasks":failed,"previousTasks":previous,
                   "previousFailedTasks":previous_failed},
        "charts":{
            "outcomes":outcome_values,
            "averageTimes":[{"label":label,"percentage":value/time_sum*100 if time_sum else 0,
                             "value":duration_label(value)} for label,value in top_times],
            "failureReasons":[{"label":label,"percentage":value/reason_sum*100,"value":str(value)}
                              for label,value in top_reasons],
        },
        "recent":recent,
    }



def sse_message(event, value):
    lines = str(value).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return f"event: {event}\n" + "".join(f"data: {line}\n" for line in lines) + "\n"


def console_task_events(rows, status_labels, elapsed, now):
    def fragment(items, empty, label):
        if not items:
            return f'<p>{empty}</p>'
        entries = [f'<li data-task-id="{escape(key)}"><strong>{escape(name or original or kind)}</strong> '
                   f'<span>{status_labels[state]}</span> <span>{escape(agent or "")}</span></li>'
                   for key, kind, name, agent, original, _, _, _, state in items]
        return f'<ul aria-label="{label}">\n' + "\n".join(entries) + "\n</ul>"

    running = [row for row in rows if row[-1] == "Running"]
    pending = [row for row in rows if row[-1] == "Queued"]
    finished = sorted((row for row in rows if row[-1] in ("Complete", "Failed")),
                      key=lambda row: row[7] if row[7] is not None else row[5], reverse=True)[:10]
    yield sse_message("processing-count", len(running) if running else "")
    yield sse_message("processing", fragment(running, "No running tasks", "Processing"))
    yield sse_message("upcoming-count", len(pending) if pending else "")
    yield sse_message("upcoming", fragment(pending, "No pending tasks", "Upcoming"))
    yield sse_message("recent", fragment(finished, "No completed tasks", "Recent"))
    for key, _, _, _, _, created, started, completed, state in rows:
        yield sse_message(f"task-status-{key}", status_labels[state])
        if started is None:
            duration = elapsed(created, None, now=now)
        else:
            duration = elapsed(started, completed, now=now)
        yield sse_message(f"task-elapsed-{key}", duration)


def console_upload_events(storage, gib):
    uploads = sorted(storage["uploads"], key=lambda row: row["created"])
    labels = [f'<li data-upload-id="{escape(row["id"])}">{escape(row["name"])}</li>' for row in uploads]
    fragment = '<ul aria-label="Uploads">\n' + "\n".join(labels) + "\n</ul>" if labels else "<p>No uploads</p>"
    yield sse_message("uploads", fragment)
    used = storage["usedUploadBytes"]
    maximum = storage["maxUploadStorageGb"]
    yield sse_message("upload-capacity", f'<span>Upload storage used {used / gib:.2f} of {maximum} GiB</span>')
