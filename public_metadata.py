"""Durable media metadata keyed by the provider reference exposed to API clients."""
import json


ROOT = "/api/meta-info"
ROUTES = (f"GET {ROOT}/{{uid}}",)
FIELDS = ("MetaId","Title","Subtitle","Duration","Rating","Overview","OriginalLanguage",
          "SeasonNumber","EpisodeNumber","LastEpisodeNumber","Type","ReleaseDate","Poster",
          "BackgroundImage","LogoImage","Creators","Genres","Tags","Cast")
TYPES = {"movie":0,"tv":1,"episode":1,"music":2}


def setup(con):
    con.execute("CREATE TABLE IF NOT EXISTS api_media_info(uid TEXT PRIMARY KEY,document TEXT NOT NULL)")
    for payload, in con.execute("SELECT payload FROM file_media_metadata ORDER BY rowid DESC"):
        entry = json.loads(payload)
        store(con,entry,migrate=True)


def duration(minutes):
    if type(minutes) not in (int,float) or minutes<=0:
        return None
    hours,remainder = divmod(int(minutes*60),3600)
    days,hours = divmod(hours,24)
    minute,second = divmod(remainder,60)
    return (f"{days}." if days else "")+f"{hours:02}:{minute:02}:{second:02}"


def project(metadata):
    fields = {key.casefold():value for key,value in metadata.items()}
    doc = {field[0].lower()+field[1:]:fields.get(field.casefold()) for field in FIELDS}
    if not doc["releaseDate"]:
        doc["releaseDate"] = "0001-01-01T00:00:00"
    elif isinstance(doc["releaseDate"],str) and len(doc["releaseDate"])==10:
        doc["releaseDate"] += "T00:00:00"
    if isinstance(doc["type"],str):
        doc["type"] = TYPES.get(doc["type"].lower(),0)
    elif doc["type"] is None:
        doc["type"] = 0
    if doc["duration"] is None:
        doc["duration"] = duration(fields.get("runtimeminutes"))
    if isinstance(doc["cast"],list):
        doc["cast"] = [{key[:1].lower()+key[1:]:value for key,value in member.items()}
                       for member in doc["cast"] if isinstance(member,dict)]
    return doc


def script_project(metadata):
    doc = project(metadata)
    for field in ("metaId","title","overview","poster","backgroundImage","logoImage"):
        if doc[field] is None:
            doc[field] = ""
    for field in ("creators","genres","tags","cast"):
        if doc[field] is None:
            doc[field] = []
    return doc


def store(con,entry,*,migrate=False):
    if not isinstance(entry,dict):
        return
    if "metaId" in entry:
        uid,metadata = entry.get("metaId"),entry.get("metadata")
    else:
        uid,metadata = entry.get("reference"),entry
    if not isinstance(uid,str) or not uid.strip() or not isinstance(metadata,dict):
        return
    if "reference" in entry:
        metadata = {**metadata,"metaId":uid}
    conflict = "DO NOTHING" if migrate else "DO UPDATE SET document=excluded.document"
    write = f"INSERT INTO api_media_info(uid,document) VALUES(?,?) ON CONFLICT(uid) {conflict}"
    con.execute(write,(uid,json.dumps(project(metadata),ensure_ascii=False,allow_nan=False)))


def serve(handler,con,suffix):
    if handler.command!="GET" or not suffix:
        return handler.reply({"error":"Unknown endpoint"},code=404)
    row = con.execute("SELECT document FROM api_media_info WHERE uid=?",(suffix,)).fetchone()
    return handler.reply(json.loads(row[0])) if row else handler.reply(b"",code=204)
