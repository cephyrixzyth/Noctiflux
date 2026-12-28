"""Offline subtitle image recognition, transcription and text language identification."""
import agent_workspace
import child_process
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import zlib

from media_ops import INPUT_OPTIONS

OPS={"Recognize subtitle image text":"subtitle-ocr","OCR PGS subtitles to SRT":"subtitle-pgs",
     "Transcribe audio to SRT":"subtitle-speech","Identify subtitle text language":"subtitle-language"}
TASKS=set(OPS.values()) | {"audio-language"}
TOOLS=Path.home()/".local/share/noctiflux/tools"


def run(args):
    proc=child_process.run(args,stdin=subprocess.DEVNULL,capture_output=True,timeout=86400)
    if proc.returncode:raise ValueError("Subtitle processing failed: "+proc.stderr.decode(errors="replace")[-600:])
    return proc.stdout


def translation_models():
    """The folder of installed subtitle translation models, with the other local tools."""
    beside = Path(__file__).resolve().parent.parent / "tools/translation"
    return beside if beside.is_dir() else TOOLS / "translation"


def translate_text(text,source,target):
    root = translation_models()
    if not all(isinstance(code,str) and re.fullmatch("[a-z]{2,3}",code) for code in (source,target)):
        raise ValueError(f"No installed subtitle translation model for {source} to {target}")
    if not (root/f"{source}_{target}"/"model").is_dir():
        raise ValueError(f"No installed subtitle translation model for {source} to {target}")
    worker = Path(__file__).with_name("subtitle_translate.py")
    result = child_process.run([root/"venv/bin/python",worker],input=json.dumps([source,target,text]),
                            text=True,capture_output=True,timeout=86400)
    if result.returncode or not result.stdout.strip():
        raise ValueError("Subtitle translation failed: "+result.stderr[-500:])
    return result.stdout


def tesseract_language(language):
    """The name Tesseract gives a subtitle language: "de", "ger" and "German" are all "deu"."""
    from native_builder import canon, original_language_codes

    parts = []
    for part in (language or "").split("+"):
        name = part.strip().lower().replace("-","_")
        base,_,region = name.partition("_")
        code = canon(original_language_codes(name if name.startswith("chi_") else base)[0])
        if code == "zho":
            code = "chi_tra" if region in ("tw","hk","mo","hant") else "chi_sim"
        parts.append(code)
    return "+".join(parts)


@lru_cache(maxsize=8)
def installed_ocr_languages(tesseract, tessdata):
    try:
        listed = child_process.run([tesseract,"--list-langs"],stdin=subprocess.DEVNULL,capture_output=True,timeout=60)
    except (OSError,subprocess.SubprocessError):
        return frozenset()
    return frozenset(listed.stdout.decode(errors="replace").split())


def without_bars(text):
    """Tesseract reads a capital I in a plain typeface as a vertical bar, which subtitles do not use."""
    return text.replace("|","I")


def recognize(path, language=None):
    tesseract=os.environ.get("NOCTIFLUX_TESSERACT") or shutil.which("tesseract")
    if tesseract:
        code = tesseract_language(language)
        if not set(code.split("+")) <= installed_ocr_languages(tesseract,os.environ.get("TESSDATA_PREFIX")):
            code = os.environ.get("NOCTIFLUX_OCR_LANGUAGE","eng")
        text = run([tesseract,str(path),"stdout","-l",code,"--psm","6"]).decode().strip()
        return without_bars(text)
    helper=Path(os.environ.get("NOCTIFLUX_SUBTITLE_MACOS",TOOLS/"subtitle-macos"))
    if not helper.is_file():raise ValueError("Install Tesseract or build subtitle_macos.m on macOS")
    return run([helper,"ocr",path,os.environ.get("NOCTIFLUX_VISION_LANGUAGE","en-US")]).decode().strip()


def timestamp(seconds):
    t=max(0,round(seconds*1000))
    return f"{t//3600000:02}:{t//60000%60:02}:{t//1000%60:02},{t%1000:03}"


def srt(cues):
    return "".join(f"{i}\n{timestamp(a)} --> {timestamp(b)}\n{text}\n\n" for i,(a,b,text) in enumerate(cues,1))


def bitmap_rows(payload,width,height):
    if width*height>16000000 or width<=0 or height<=0:raise ValueError("Invalid subtitle image dimensions")
    rows=[];line=bytearray();i=0
    while i<len(payload):
        code=payload[i];i+=1
        if code:count=1
        else:
            control=payload[i];i+=1
            if control==0:
                if len(line)!=width:raise ValueError("Incomplete subtitle scanline")
                if len(rows)>=height:raise ValueError("Too many subtitle scanlines")
                rows.append(bytes(line));line.clear();continue
            count=control&63
            if control&64:count=count*256+payload[i];i+=1
            if control&128:code=payload[i];i+=1
        if count<=0 or len(line)+count>width:raise ValueError("Invalid subtitle scanline")
        line.extend(bytes([code])*count)
    if len(rows)!=height or line:raise ValueError("Incomplete subtitle bitmap")
    return rows


def write_subtitle_png(rows,width,height,out,*,color_type=0):
    def chunk(tag,data):
        return struct.pack(">I",len(data))+tag+data+struct.pack(">I",zlib.crc32(tag+data))
    pixels = b"".join(b"\0"+row for row in rows)
    out.write_bytes(b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",width,height,8,color_type,0,0,0))+
                    chunk(b"IDAT",zlib.compress(pixels))+chunk(b"IEND",b""))


def bitmap(payload,width,height,palette,out):
    colors = bytes(palette.get(index,255) for index in range(256))
    write_subtitle_png((row.translate(colors) for row in bitmap_rows(payload,width,height)),width,height,out)


def composition(data):
    if len(data)<11 or data[10]>2:
        raise ValueError("Malformed PGS composition")
    width,height = struct.unpack_from(">HH",data)
    if not width or not height or width*height>16_000_000:
        raise ValueError("Invalid subtitle canvas dimensions")
    refs = []
    offset = 11
    for _ in range(data[10]):
        obj,_,flags,x,y = struct.unpack_from(">HBBHH",data,offset)
        offset += 8
        crop = None
        if flags&128:
            crop = struct.unpack_from(">HHHH",data,offset)
            offset += 8
        refs.append((obj,x,y,crop))
    return width,height,refs


def composite_bitmap(width,height,refs,objects,palette,out):
    rectangles = []
    for obj,x,y,crop in refs:
        w,h,pixels = objects[obj]
        sx,sy,cw,ch = crop if crop is not None else (0,0,w,h)
        if not cw or not ch or sx+cw>w or sy+ch>h or x>=width or y>=height:
            raise ValueError("Invalid PGS object dimensions or crop")
        rows = bitmap_rows(pixels,w,h)
        rectangles.append((x,y,min(cw,width-x),min(ch,height-y),sx,sy,rows))
    left,top = min(r[0] for r in rectangles),min(r[1] for r in rectangles)
    right,bottom = max(r[0]+r[2] for r in rectangles),max(r[1]+r[3] for r in rectangles)
    w,h = right-left,bottom-top
    canvas = [bytearray(b"\xff"*w) for _ in range(h)]
    coverage = [bytearray(w) for _ in range(h)]
    for x,y,cw,ch,sx,sy,rows in rectangles:
        for dy,row in enumerate(rows[sy:sy+ch],y-top):
            target,opacity = canvas[dy],coverage[dy]
            for dx,index in enumerate(row[sx:sx+cw],x-left):
                luma,alpha = palette.get(index,(0,0))
                if alpha:
                    target[dx] = round((target[dx]*(255-alpha)+(255-luma)*alpha)/255)
                    opacity[dx] = alpha + round(opacity[dx]*(255-alpha)/255)
    # Opaque dark text can have the same luminance as the transparent background after inversion.
    if all(min(row)==255 for row in canvas):
        canvas = (bytes(255-alpha for alpha in row) for row in coverage)
    write_subtitle_png(canvas,w,h,out)


def pgs(path,temp,read_text=recognize):
    palettes={};objects={};display=None;active=None;cues=[]
    with path.open("rb") as source:
        while header:=source.read(13):
            if len(header)!=13 or header[:2]!=b"PG":raise ValueError("Invalid PGS header")
            ticks,_,kind,size=struct.unpack(">IIBH",header[2:])
            data=source.read(size)
            if len(data)!=size:raise ValueError("Truncated PGS segment")
            if kind==0x14:
                palette=palettes.setdefault(data[0],{})
                for i in range(2,len(data),5):
                    idx,y,_,_,alpha=data[i:i+5]
                    palette[idx]=(max(0,min(255,(y-16)*255/219)),alpha)
            elif kind==0x15:
                obj=int.from_bytes(data[:2],"big");flags=data[3]
                if obj not in objects and len(objects)>=512:raise ValueError("Too many cached PGS objects")
                if flags&128:objects[obj]=[int.from_bytes(data[7:9],"big"),int.from_bytes(data[9:11],"big"),bytearray(data[11:])]
                else:objects[obj][2].extend(data[4:])
                if sum(len(o[2]) for o in objects.values())>32*1024**2:raise ValueError("PGS object cache exceeds capacity")
            elif kind==0x16:
                width,height,refs=composition(data)
                if data[7]==128:
                    palettes.clear()
                    objects.clear()
                display=(ticks/90000,data[9],width,height,refs)
            elif kind==0x80 and display is not None:
                at,palette,width,height,refs=display;display=None
                if active:
                    if at>active[0]:cues.append((active[0],at,active[1]))
                    active=None
                if refs:
                    image=temp/"subtitle.png"
                    composite_bitmap(width,height,refs,objects,palettes[palette],image)
                    text=read_text(image)
                    if text:active=(at,text)
    if active:raise ValueError("PGS ends before the final subtitle has a known end time")
    return srt(cues)


DEFAULT_WHISPER_MODEL = TOOLS / "whisper/ggml-tiny.bin"


def detect_audio_language(wav):
    model = os.environ.get("NOCTIFLUX_WHISPER_MODEL") or DEFAULT_WHISPER_MODEL
    exe = os.environ.get("NOCTIFLUX_WHISPER_CLI") or shutil.which("whisper-cli")
    if not model or not exe or not Path(model).is_file():
        raise ValueError("Audio language detection requires whisper-cli and a multilingual NOCTIFLUX_WHISPER_MODEL")
    prefix = wav.with_suffix("")
    run([exe, "-m", model, "-f", wav, "-l", "auto", "-oj", "-of", prefix])
    report = prefix.with_suffix(".json")
    result = json.loads(report.read_text(encoding="utf-8"))
    language = result.get("result", {}).get("language")
    if result.get("model", {}).get("multilingual") is False:
        raise ValueError("Audio language detection requires a multilingual Whisper model")
    return language if isinstance(language, str) and language not in ("", "auto", "und", "unknown") else None


def forced_speech(wav, transcript, target):
    import wave
    from native_builder import canon,original_language_codes
    target = canon(original_language_codes(target)[0])
    model = os.environ.get("NOCTIFLUX_WHISPER_MODEL") or DEFAULT_WHISPER_MODEL
    exe = os.environ.get("NOCTIFLUX_WHISPER_CLI") or shutil.which("whisper-cli")
    stamp = r"(\d+):(\d+):(\d+),(\d+)"
    times = re.compile(r"^" + stamp + " --> " + stamp, re.MULTILINE)
    scan = child_process.run(["ffmpeg","-nostdin","-hide_banner","-i",str(wav),"-af",
                           "silencedetect=n=-40dB:d=0.8","-f","null","-"],
                          capture_output=True, check=True, timeout=600)
    pauses = [(float(start),float(end)) for start,end in re.findall(
        r"silence_start: ([\d.]+)[^\n]*\n[^\n]*silence_end: ([\d.]+)", scan.stderr.decode(errors="replace"))]
    intervals = []
    for match in times.finditer(transcript):
        h, m, s, ms, eh, em, es, ems = map(int, match.groups())
        start = h*3600 + m*60 + s + ms/1000
        end = eh*3600 + em*60 + es + ems/1000
        for left,right in pauses:
            if right <= start or left >= end:
                continue
            if left > start:
                intervals.append((start,left))
            start = max(start,right)
        if end > start:
            intervals.append((start,end))
    cues = []
    with tempfile.TemporaryDirectory() as scratch, wave.open(str(wav), "rb") as source:
        for start,end in intervals:
            rate = source.getframerate()
            if end <= start or start * rate >= source.getnframes():
                continue
            source.setpos(round(start * rate))
            clip = Path(scratch) / "cue.wav"
            with wave.open(str(clip), "wb") as output:
                output.setparams(source.getparams())
                output.writeframes(source.readframes(round((end-start)*rate)))
            detected = detect_audio_language(clip)
            if not detected or canon(detected) == target:
                continue
            prefix = Path(scratch) / "translation"
            source_code = original_language_codes(detected)[1]
            target_code = original_language_codes(target)[1]
            if not all(re.fullmatch("[a-z]{2,3}",code) for code in (source_code,target_code)):
                raise ValueError("Unsupported forced subtitle language")
            models = translation_models()
            via_english = (target_code != "en" and source_code != "en" and
                           not (models/f"{source_code}_{target_code}"/"model").is_dir() and
                           (models/f"en_{target_code}"/"model").is_dir())
            mode = ["-tr"] if target_code == "en" or via_english else []
            run([exe, "-m", model, "-f", clip, "-l", detected, *mode, "-otxt", "-of", prefix])
            text = prefix.with_suffix(".txt").read_text().strip()
            if text and target_code != "en":
                translated = translate_text(srt([(start,end,text)]),"en" if via_english else source_code,target_code)
                text = "\n".join(translated.splitlines()[2:]).strip()
            if text:
                cues.append((start, end, text))
    return srt(cues)


def dvb_canvas(path):
    packet = run(["ffmpeg","-v","error","-nostdin",*INPUT_OPTIONS,"-i",path,"-map","0:s:0",
                  "-frames:s","1","-c:s","copy","-f","data","-"])
    offset = 0
    while offset+6 <= len(packet) and packet[offset] == 0x0f:
        size = int.from_bytes(packet[offset+4:offset+6],"big")
        end = offset+6+size
        if end > len(packet):
            break
        if packet[offset+1] == 0x14 and size >= 5:
            width,height = struct.unpack_from(">HH",packet,offset+7)
            if (width+1)*(height+1) > 16_000_000:
                raise ValueError("Invalid DVB subtitle canvas dimensions")
            return ["-canvas_size",f"{width+1}x{height+1}"]
        offset = end
    return []


def rendered_subtitles(path,root,codec,read_text=recognize):
    packets = json.loads(run(["ffprobe","-v","error",*INPUT_OPTIONS,"-select_streams","s:0",
                              "-show_entries","packet=pts_time,duration_time,pos","-of","json",path])).get("packets",[])
    canvas = dvb_canvas(path) if codec == "dvb_subtitle" else []
    run(["ffmpeg","-v","error","-nostdin","-y","-copyts",*canvas,*INPUT_OPTIONS,"-i",path,
         "-filter_complex","[0:s:0]format=gbrap,premultiply=inplace=1,format=gray[sub]",
         "-map","[sub]","-fps_mode","passthrough","-enc_time_base","1:1000000",
         "-frame_pts","1",root/"cue-%d.png"])
    packet_times = {round(float(p["pts_time"])*1_000_000) for p in packets if p.get("pts_time")}
    durations = {round(float(p["pts_time"])*1_000_000):float(p["duration_time"]) for p in packets
                 if p.get("pts_time") and p.get("duration_time") and float(p["duration_time"]) > 0}
    xsub_intervals = {}
    if codec == "xsub":
        # FFmpeg renders at packet PTS plus the display offset. AVI XSUB headers carry absolute cue times.
        display = json.loads(run(["ffprobe","-v","error",*INPUT_OPTIONS,"-select_streams","s:0","-show_frames",
                                  "-of","json",path])).get("frames",[])
        positions = {p["pts_time"]:int(p["pos"]) for p in packets if "pts_time" in p and p.get("pos","").isdigit()}
        with path.open("rb") as source:
            for frame in display:
                if not frame.get("num_rects") or "pts_time" not in frame:
                    continue
                start_ms,end_ms = frame["start_display_time"],frame["end_display_time"]
                pts = round(float(frame["pts_time"])*1_000_000) + 1000*start_ms
                start,end = pts/1_000_000,pts/1_000_000+(end_ms-start_ms)/1000
                position = positions.get(frame["pts_time"])
                if position is not None:
                    source.seek(position)
                    header = re.fullmatch(rb"\[(\d\d):(\d\d):(\d\d)\.(\d{3})-(\d\d):(\d\d):(\d\d)\.(\d{3})\]",source.read(27))
                    if header:
                        h,m,s,ms,h2,m2,s2,ms2 = map(int,header.groups())
                        start,end = 3600*h+60*m+s+ms/1000,3600*h2+60*m2+s2+ms2/1000
                if end > start:
                    xsub_intervals[pts] = (start,end)
        packet_times = set(xsub_intervals)
    frames = sorted((int(p.stem[4:]),p) for p in root.glob("cue-*.png"))
    cues = []
    for i,(pts,image) in enumerate(frames):
        if codec in ("dvb_subtitle","xsub") and pts not in packet_times:
            continue
        start = pts / 1_000_000
        duration = durations.get(pts)
        if pts in xsub_intervals:
            start,end = xsub_intervals[pts]
        elif duration is not None:
            end = start + duration
        elif i+1 < len(frames):
            end = frames[i+1][0] / 1_000_000
        else:
            continue
        text = read_text(image)
        if text:
            cues.append((start,end,text))
    return srt(cues)


def process(task,path,*,forced_language=None,language=None,recognizer=None):
    path=Path(path)
    recognizer = recognizer or (lambda image: recognize(image,language))
    if task=="subtitle-ocr":return {"text":recognizer(path)}
    if task == "subtitle-language":
        from subtitle_language import identify

        if path.stat().st_size > 16 * 1024**2:
            raise ValueError("Subtitle text exceeds 16 MiB")
        return identify(path.read_text(encoding="utf-8-sig"))
    with agent_workspace.scratch(path) as directory:
        root=Path(directory)
        if task=="subtitle-pgs":
            with path.open("rb") as f:raw=f.read(2)==b"PG"
            if not raw:
                codec = run(["ffprobe","-v","error",*INPUT_OPTIONS,"-select_streams","s:0",
                             "-show_entries","stream=codec_name","-of","csv=p=0",path]).decode().strip()
                if codec in ("dvd_subtitle","dvb_subtitle","xsub"):
                    return {"srt":rendered_subtitles(path,root,codec,recognizer)}
                sup=root/"subs.sup"
                run(["ffmpeg","-v","error","-nostdin",*INPUT_OPTIONS,"-i",path,"-map","0:s:0","-c:s","copy","-f","sup",sup])
                path=sup
            try:return {"srt":pgs(path,root,recognizer)}
            except (IndexError,KeyError,struct.error) as exc:raise ValueError("Malformed or incomplete PGS subtitle stream") from exc
        if task=="audio-language":
            wav = root/"sample.wav"
            run(["ffmpeg","-nostdin","-v","error",*INPUT_OPTIONS,"-i",path,"-map","0:a:0",
                 "-ac","1","-ar","16000","-c:a","pcm_s16le",wav])
            return {"language":detect_audio_language(wav)}
        if task=="subtitle-speech":
            wav=root/"audio.wav"
            run(["ffmpeg","-nostdin","-v","error",*INPUT_OPTIONS,"-i",path,"-map","0:a:0","-ac","1","-ar","16000","-c:a","pcm_s16le",wav])
            model=os.environ.get("NOCTIFLUX_WHISPER_MODEL")
            custom_speech = any(os.environ.get(key) for key in
                                ("NOCTIFLUX_SPEECH_PYTHON","NOCTIFLUX_SPEECH_MODEL","NOCTIFLUX_SPEECH_DICT","NOCTIFLUX_SPEECH_LM"))
            if not model and not custom_speech and DEFAULT_WHISPER_MODEL.is_file() and (os.environ.get("NOCTIFLUX_WHISPER_CLI") or shutil.which("whisper-cli")):
                model = DEFAULT_WHISPER_MODEL
            if model:
                exe=os.environ.get("NOCTIFLUX_WHISPER_CLI") or shutil.which("whisper-cli")
                if not exe or not Path(model).is_file():raise ValueError("Configure whisper-cli and a local GGML model")
                prefix=root/"result"
                language = os.environ.get("NOCTIFLUX_WHISPER_LANGUAGE","auto")
                outputs = ["-osrt","-oj"] if language == "auto" else ["-osrt"]
                run([exe,"-m",model,"-f",wav,"-l",language,*outputs,"-of",prefix])
                result = {"srt":prefix.with_suffix(".srt").read_text()}
                if language == "auto":
                    report = prefix.with_suffix(".json")
                    if report.is_file():
                        language = json.loads(report.read_text(encoding="utf-8")).get("result",{}).get("language")
                if isinstance(language,str) and language.strip() and language.lower() not in ("auto","und","unknown"):
                    result["language"] = language.strip()
            else:
                python=Path(os.environ.get("NOCTIFLUX_SPEECH_PYTHON",TOOLS/"subtitle-speech/bin/python"))
                if not python.is_file():raise ValueError("Install PocketSphinx or configure a local Whisper model")
                result = {"srt":srt(json.loads(run([python,Path(__file__).with_name("subtitle_speech.py"),wav])))}
                if not any(os.environ.get(key) for key in ("NOCTIFLUX_SPEECH_MODEL","NOCTIFLUX_SPEECH_DICT","NOCTIFLUX_SPEECH_LM")):
                    result["language"] = "en"
            if forced_language and result["srt"].strip():
                result["forced_srt"] = forced_speech(wav,result["srt"],forced_language)
            return result
    raise ValueError("Unknown subtitle operation")


def apply(op,src,dst,name):
    import compute
    task=OPS[op]
    result=compute.request(task,{},src) if compute.configured() else process(task,src)
    if "text" in result:ext,text=".txt",result["text"]+"\n"
    elif "srt" in result:ext,text=".srt",result["srt"]
    else:ext,text=".language.json",json.dumps(result,ensure_ascii=False)+"\n"
    Path(dst).write_text(text,encoding="utf-8")
    return Path(name).stem+ext
