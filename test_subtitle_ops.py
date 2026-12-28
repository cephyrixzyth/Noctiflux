import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest
import zlib
from unittest.mock import patch

import compute
import operations
import subtitle_ops as subtitles


def fixture(directory, text="HELLO"):
    patterns={"H":["10001","10001","10001","11111","10001","10001","10001"],
              "E":["11111","10000","10000","11110","10000","10000","11111"],
              "L":["10000","10000","10000","10000","10000","10000","11111"],
              "O":["01110","10001","10001","10001","10001","10001","01110"],
              "W":["10001","10001","10001","10101","10101","11011","10001"],
              "R":["11110","10001","10001","11110","10100","10010","10001"],
              "D":["11110","10001","10001","10001","10001","10001","11110"],
              "G":["01111","10000","10000","10111","10001","10001","01111"],
              "M":["10001","11011","10101","10101","10001","10001","10001"],
              "N":["10001","11001","11001","10101","10011","10011","10001"],
              "I":["11111","00100","00100","00100","00100","00100","11111"],
              " ":["000"]*7}
    image=["".join(("".join("1"*8 if c=="1" else "0"*8 for c in patterns[letter][y])+"0"*8) for letter in text) for y in range(7)]
    width=len(image[0])+40
    rows=["0"*width]*20
    for row in image:rows.extend(["0"*20+row+"0"*20]*8)
    rows+=["0"*width]*20
    height=len(rows)
    pixels=b"".join(bytes(2 if p=="1" else 1 for p in row)+b"\0\0" for row in rows)
    png=directory/"subtitle.png";subtitles.bitmap(pixels,width,height,{1:255,2:0},png)
    def segment(ts,kind,data):return b"PG"+struct.pack(">IIBH",ts,0,kind,len(data))+data
    pcs=struct.pack(">HHBHBBBB",width,height,0,0,128,0,0,1)
    object_data=struct.pack(">HH",width,height)+pixels
    sup=directory/"fixture.sup"
    sup.write_bytes(segment(90000,0x16,pcs+b"\0"*8)+segment(90000,0x14,bytes([0,0,1,16,128,128,0,2,235,128,128,255]))+
                    segment(90000,0x15,b"\0\0\0\xc0"+len(object_data).to_bytes(3,"big")+object_data)+segment(90000,0x80,b"")+
                    segment(270000,0x16,pcs[:-1]+b"\0")+segment(270000,0x80,b""))
    return png,sup


class SubtitleOpsTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        self.helper=subtitles.TOOLS/"subtitle-macos"

    def test_pgs_composes_crops_and_recovers_opaque_dark_text(self):
        def segment(ticks,kind,data=b""):
            return b"PG"+struct.pack(">IIBH",ticks,0,kind,len(data))+data

        def bitmap(index,width,rows):
            pixels = b"".join(bytes(row)+b"\0\0" for row in rows)
            body = struct.pack(">HH",width,len(rows))+pixels
            return struct.pack(">HBB",index,0,0xc0)+len(body).to_bytes(3,"big")+body

        header = struct.pack(">HHBHBBB",8,8,0,0,128,0,0)
        source = self.root/"composite.sup"
        refs = struct.pack(">HBBHHHHHH",0,0,128,2,1,1,0,2,2)+struct.pack(">HBBHH",1,1,0,4,2)
        source.write_bytes(
            segment(90000,0x16,header+b"\x02"+refs)+
            segment(90000,0x14,bytes([0,0,1,16,128,128,255,2,16,128,128,0]))+
            segment(90000,0x15,bitmap(0,3,[[1,2,1],[2,1,2]]))+
            segment(90000,0x15,bitmap(1,2,[[1,2],[2,1]]))+
            segment(90000,0x80)+segment(360000,0x16,header+b"\0")+segment(360000,0x80))

        def recognize(image):
            png = image.read_bytes()
            self.assertEqual(struct.unpack_from(">II",png,16),(4,3))
            offset = png.index(b"IDAT")
            length = struct.unpack_from(">I",png,offset-4)[0]
            self.assertEqual(zlib.decompress(png[offset+4:offset+4+length]),bytes([
                0,255,0,255,255,
                0,0,255,0,255,
                0,255,255,255,0]))
            return "Matched composition"

        self.assertEqual(subtitles.pgs(source,self.root,recognize),
                         "1\n00:00:01,000 --> 00:00:04,000\nMatched composition\n\n")

    def test_delegated_language_and_bitmap_ocr(self):
        if not self.helper.exists():self.skipTest("Build the macOS subtitle helper")
        png,sup=fixture(self.root)
        server=compute.ThreadingHTTPServer(("127.0.0.1",0),compute.Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        text=self.root/"captions.srt";text.write_text("1\n00:00:01,000 --> 00:00:03,000\nBonjour, je suis très heureux de vous rencontrer dans cette belle ville française.\n")
        with patch.dict(os.environ,{"NOCTIFLUX_COMPUTE_URL":f"http://127.0.0.1:{server.server_port}","NOCTIFLUX_COMPUTE_TOKEN":"fixture"}):
            dest=self.root/"out"
            for op,source in [("Recognize subtitle image text",png),("OCR PGS subtitles to SRT",sup),("Identify subtitle text language",text)]:
                name=operations.apply(op,source,dest,source.name)
                if name.endswith(".json"):self.assertEqual(json.loads(dest.read_text())["language"],"fr")
                else:
                    self.assertIn("HELLO",dest.read_text().upper())
                    if name.endswith(".srt"):self.assertIn("00:00:01,000 --> 00:00:03,000",dest.read_text())

    def test_tesseract_reads_a_track_in_its_own_language(self):
        for given,code in (("de","deu"),("ger","deu"),("German","deu"),("fre","fra"),("fr","fra"),("pt-BR","por"),
                           ("zh","chi_sim"),("chi","chi_sim"),("zh-TW","chi_tra"),("chi_tra","chi_tra"),
                           ("eng+de","eng+deu"),("",""),(None,"")):
            self.assertEqual(subtitles.tesseract_language(given),code,given)
        used = []

        def run(args):
            used.append(args[args.index("-l")+1])
            return b"| said no.\n"

        installed = frozenset(("eng","deu","ita"))
        with (patch.dict(subtitles.os.environ,{"NOCTIFLUX_TESSERACT":"tesseract"}),
              patch.object(subtitles,"installed_ocr_languages",return_value=installed),
              patch.object(subtitles,"run",side_effect=run)):
            subtitles.os.environ.pop("NOCTIFLUX_OCR_LANGUAGE",None)
            for language in ("ger",None,"und","rus"):
                self.assertEqual(subtitles.recognize("cue.png",language),"I said no.")
            subtitles.os.environ["NOCTIFLUX_OCR_LANGUAGE"] = "ita"
            subtitles.recognize("cue.png","de")
            subtitles.recognize("cue.png","und")
        self.assertEqual(used,["deu","eng","eng","eng","deu","ita"])

    def test_merged_bitmap_preserves_ocr_cue_timing(self):
        import native_builder as builder
        if not self.helper.exists():
            self.skipTest("Build the macOS subtitle helper")
        _, bitmap = fixture(self.root)
        bitmap.rename(self.root / "source.eng.forced.sdh.sup")
        source = self.root / "source.mkv"
        destination = self.root / "result.mkv"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=320x180:d=4",str(source)],check=True)
        state = {}
        for node, model in ((builder.START,{}), (builder.MERGE_SUBTITLE,{"subtitles":["sup"],"match_filename":True}),
                            (builder.IMAGE_SUBTITLE,{}), (builder.SET_DEFAULT,{"stream_type":"Subtitle","index":1})):
            self.assertEqual(builder.prepare(node,model,source,source.name,state)[0],1)
        _, operation = builder.prepare(builder.EXECUTOR,{},source,source.name,state)
        operation.run(source,destination,source.name)
        cue = subprocess.check_output(["ffmpeg","-v","error","-i",str(destination),"-map","0:s:0","-f","srt","-"],text=True)
        disposition = json.loads(subprocess.check_output(["ffprobe","-v","error","-select_streams","s",
            "-show_streams","-of","json",str(destination)]))["streams"][0]["disposition"]
        self.assertEqual([disposition[key] for key in ("forced","default","hearing_impaired")], [1,1,0])
        self.assertIn("HELLO",cue.upper())
        self.assertIn("00:00:01,000 --> 00:00:03,000",cue)

    def test_image_converter_filters_language_name_and_normalizes_french_metadata(self):
        import native_builder as builder
        if not self.helper.exists() and not shutil.which("tesseract"):
            self.skipTest("An OCR engine is required")
        _,bitmap = fixture(self.root)
        src,dst = self.root/"bitmap.mkv",self.root/"text.mkv"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=320x180:d=4","-i",bitmap,
                        "-map","0:v","-map","1:s","-map","1:s","-c:s","copy","-metadata:s:s:0","language=fra",
                        "-metadata:s:s:1","language=eng",src],check=True)
        state = {}
        builder.prepare(builder.START,{},src,src.name,state)
        self.assertEqual(builder.prepare(builder.IMAGE_SUBTITLE,{"convert_all":False,"languages":["French"]},
                                         src,src.name,state)[0],1)
        _,op = builder.prepare(builder.EXECUTOR,{},src,src.name,state)
        op.run(src,dst,src.name)
        tracks = json.loads(subprocess.check_output(["ffprobe","-v","error","-select_streams","s","-show_streams",
                                                     "-of","json",dst]))["streams"]
        self.assertEqual([(s["codec_name"],s["tags"]["language"],s["tags"].get("title")) for s in tracks],
                         [("hdmv_pgs_subtitle","eng",None),("subrip","fre","French")])

    def test_resolver_converts_embedded_bitmap_subtitles_to_timed_text(self):
        import native_builder as builder
        if not self.helper.exists() and not shutil.which("tesseract"):
            self.skipTest("An OCR engine is required")
        _,bitmap = fixture(self.root)
        for codec in ("dvdsub","dvbsub"):
            with self.subTest(codec=codec):
                source = self.root/f"{codec}.mkv"
                destination = self.root/"resolved.mkv"
                subprocess.run(["ffmpeg","-v","error","-copyts","-f","lavfi","-i","color=s=320x180:d=4",
                                "-fix_sub_duration","-i",bitmap,"-map","0:v","-map","1:s","-c:s",codec,
                                "-metadata:s:s:0","language=eng",source],check=True)
                state = {}
                builder.prepare(builder.START,{},source,source.name,state)
                self.assertEqual(builder.prepare(builder.RESOLVE_SUBTITLE,{"languages":["eng"]},source,source.name,state)[0],1)
                _, op = builder.prepare(builder.EXECUTOR,{},source,source.name,state)
                op.run(source,destination,source.name)
                cue = subprocess.check_output(["ffmpeg","-v","error","-i",destination,"-map","0:s:0","-f","srt","-"],text=True)
                self.assertIn("00:00:01,000 --> 00:00:03,000",cue)
                self.assertEqual(cue.upper().count("HELLO"),1)

    def test_xsub_ocr_uses_display_interval_in_avi(self):
        import native_builder as builder
        if not self.helper.exists() and not shutil.which("tesseract"):
            self.skipTest("An OCR engine is required")
        _,bitmap = fixture(self.root, "MORNING")
        original = bitmap.read_bytes()
        later = bytearray(original)
        offset = 0
        while offset < len(later):
            pts = struct.unpack_from(">I",later,offset+2)[0]
            struct.pack_into(">I",later,offset+2,pts+4*90000)
            offset += 13+struct.unpack_from(">H",later,offset+11)[0]
        bitmap.write_bytes(original+later)
        source = self.root/"source.avi"
        destination = self.root/"resolved.mkv"
        subprocess.run(["ffmpeg","-v","error","-copyts","-f","lavfi","-i","color=s=640x180:d=8",
                        "-fix_sub_duration","-i",bitmap,"-map","0:v","-map","1:s","-c:s","xsub",source],check=True)
        state = {}
        for node in (builder.START,builder.SUBTITLE_LANGUAGE,builder.IMAGE_SUBTITLE,builder.MKV):
            self.assertEqual(builder.prepare(node,{},source,source.name,state)[0],1)
        _,op = builder.prepare(builder.EXECUTOR,{},source,source.name,state)
        op.run(source,destination,source.name)
        language = subprocess.check_output(["ffprobe","-v","error","-select_streams","s:0","-show_entries",
                                            "stream_tags=language","-of","csv=p=0",destination],text=True)
        self.assertEqual(language.strip(),"eng")
        cue = subprocess.check_output(["ffmpeg","-v","error","-i",destination,"-map","0:s:0","-f","srt","-"],text=True)
        self.assertIn("00:00:01,000 --> 00:00:03,000",cue)
        self.assertIn("00:00:05,000 --> 00:00:07,000",cue)
        self.assertEqual(cue.upper().count("MORNING"),2,cue)

    def test_generator_selects_original_audio_language_and_tags_japanese(self):
        import array
        import wave
        import native_builder as builder
        source,destination = self.root/"two-tracks.mkv",self.root/"generated.mkv"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","sine=frequency=220:d=1",
                        "-f","lavfi","-i","sine=frequency=880:d=1","-map","0:a","-map","1:a",
                        "-c:a","pcm_s16le","-metadata:s:a:0","language=eng","-metadata:s:a:1","language=jpn",
                        "-disposition:a:0","default",source],check=True)
        state,logs = {},[]
        builder.prepare(builder.START,{},source,source.name,state)
        state[builder.STATE]["streams"][1]["lang"] = "und"
        def transcribe(task,options,path):
            with wave.open(str(path)) as audio:
                samples = array.array("h",audio.readframes(audio.getnframes()))
            crossings = sum(a <= 0 < b for a,b in zip(samples,samples[1:]))
            self.assertAlmostEqual(crossings,880,delta=2)
            return {"language":"ja","srt":"1\n00:00:00,000 --> 00:00:01,000\nこんにちは\n"}
        with patch.object(compute,"configured",return_value=True), patch.object(compute,"request",side_effect=transcribe):
            self.assertEqual(builder.prepare(builder.GENERATE_SUBTITLE,{"language":"ja"},source,source.name,state,log=logs.append)[0],1)
        self.assertIn("Info: Selected language-matching audio stream for subtitles",logs)
        _,op = builder.prepare(builder.EXECUTOR,{},source,source.name,state)
        op.run(source,destination,source.name)
        tags = json.loads(subprocess.check_output(["ffprobe","-v","error","-select_streams","s","-show_entries",
                                                   "stream_tags=language,title","-of","json",destination]))["streams"][0]["tags"]
        self.assertEqual((tags["language"],tags["title"]),("jpn","Japanese"))

    def test_worker_generates_only_forced_spanish_subtitles(self):
        import native_builder as builder
        source,destination = self.root/"speech.mkv",self.root/"forced.mkv"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","sine=d=1",source],check=True)
        server = compute.ThreadingHTTPServer(("127.0.0.1",0),compute.Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        caller = threading.get_ident()
        def transcribe(task,path,*,forced_language):
            self.assertNotEqual(threading.get_ident(),caller)
            self.assertEqual((task,forced_language),("subtitle-speech","es"))
            return {"language":"en","srt":"1\n00:00:00,000 --> 00:00:01,000\nHello\n",
                    "forced_srt":"1\n00:00:00,000 --> 00:00:01,000\nHola\n"}
        state = {}
        builder.prepare(builder.START,{},source,source.name,state)
        options = {"language":"es","full_subtitles":False,"force_subtitles":True}
        with patch.dict(os.environ,{"NOCTIFLUX_COMPUTE_URL":f"http://127.0.0.1:{server.server_port}",
                                    "NOCTIFLUX_COMPUTE_TOKEN":"fixture"}), patch.object(subtitles,"process",side_effect=transcribe):
            self.assertEqual(builder.prepare(builder.GENERATE_SUBTITLE,options,source,source.name,state)[0],1)
        _,op = builder.prepare(builder.EXECUTOR,{},source,source.name,state)
        op.run(source,destination,source.name)
        tracks = json.loads(subprocess.check_output(["ffprobe","-v","error","-select_streams","s",
                                                     "-show_streams","-of","json",destination]))["streams"]
        language = "spa" if shutil.which("mkvmerge") else "es"
        self.assertEqual([(s["tags"]["language"], s["disposition"]["forced"]) for s in tracks], [(language, 1)])

    def test_compute_sync_matches_local_srt_and_ass(self):
        import native_builder as builder
        tool = subtitles.TOOLS/"subsync-313/bin/ffsubsync"
        if not (shutil.which("say") and (tool.is_file() or shutil.which("ffsubsync"))):
            self.skipTest("Requires synthesized speech and ffsubsync")
        speech,wav = self.root/"speech.aiff",self.root/"reference.wav"
        subprocess.run(["say","-v","Samantha","-o",speech,"The last train leaves the station at seven."],check=True)
        subprocess.run(["ffmpeg","-v","error","-i",speech,"-af","adelay=1000:all=1,apad=pad_dur=3",
                        "-ar","16000","-ac","1",wav],check=True)
        srt = self.root/"input.srt"
        srt.write_text("1\n00:00:02,000 --> 00:00:04,000\nThe last train leaves the station at seven.\n")
        ass = self.root/"input.ass"
        subprocess.run(["ffmpeg","-v","error","-i",srt,ass],check=True)
        server = compute.ThreadingHTTPServer(("127.0.0.1",0),compute.Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with patch.dict(os.environ,{"NOCTIFLUX_COMPUTE_URL":f"http://127.0.0.1:{server.server_port}",
                                    "NOCTIFLUX_COMPUTE_TOKEN":"fixture"}):
            for original in (srt,ass):
                fmt = original.suffix[1:]
                options = {"format":fmt,"max_offset":5,"fix_framerate":False}
                local = builder.sync_subtitle_files(wav,original,self.root/f"output.{fmt}",options)
                remote = compute.request("subtitle-sync",options,wav,original)["text"]
                self.assertIn("last train",remote)
                self.assertEqual(remote,local)
                self.assertNotEqual(remote,original.read_text())

    def test_worker_translates_english_subtitle_in_finished_media(self):
        import native_builder as builder
        if not (subtitles.TOOLS/"translation/en_es/model").is_dir():
            self.skipTest("Install the English-to-Spanish translation model")
        cue = self.root/"english.srt"
        cue.write_text("1\n00:00:00,500 --> 00:00:01,500\nHello world.\n")
        source,destination = self.root/"input.mkv",self.root/"translated.mkv"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=64x48:d=2","-i",cue,
                        "-map","0:v","-map","1:s","-metadata:s:s:0","language=eng",source],check=True)
        server = compute.ThreadingHTTPServer(("127.0.0.1",0),compute.Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        state = {}
        builder.prepare(builder.START,{},source,source.name,state)
        with patch.dict(os.environ,{"NOCTIFLUX_COMPUTE_URL":f"http://127.0.0.1:{server.server_port}",
                                    "NOCTIFLUX_COMPUTE_TOKEN":"fixture"}), patch.object(
                compute,"request",wraps=compute.request) as request:
            self.assertEqual(builder.prepare(builder.TRANSLATE_SUBTITLE,{},source,source.name,state)[0],1)
        self.assertEqual(request.call_args.args[:2],("subtitle-translation",{"source":"en","target":"es"}))
        _,op = builder.prepare(builder.EXECUTOR,{},source,source.name,state)
        op.run(source,destination,source.name)
        translated = subprocess.check_output(["ffmpeg","-v","error","-i",destination,"-map","0:s:m:language:spa",
                                              "-f","srt","-"],text=True)
        self.assertIn("Hola mundo",translated)
        self.assertIn("00:00:00,500 --> 00:00:01,500",translated)

    def test_audio_language_detection_runs_on_configured_worker(self):
        import native_builder as builder
        source = self.root/"audio.wav"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","sine=d=1",source],check=True)
        server = compute.ThreadingHTTPServer(("127.0.0.1",0),compute.Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        caller = threading.get_ident()
        def recognize_sample(wav):
            self.assertNotEqual(threading.get_ident(),caller)
            self.assertEqual(wav.read_bytes()[:4],b"RIFF")
            return "fr"
        state = {}
        builder.prepare(builder.START,{},source,source.name,state)
        with patch.dict(os.environ,{"NOCTIFLUX_COMPUTE_URL":f"http://127.0.0.1:{server.server_port}",
                                    "NOCTIFLUX_COMPUTE_TOKEN":"fixture"}), patch.object(
                subtitles,"detect_audio_language",side_effect=recognize_sample) as detect:
            route,_ = builder.prepare(builder.DETECT_AUDIO_LANGUAGE,{},source,source.name,state)
        self.assertEqual(route,1)
        self.assertEqual(detect.call_count,1)
        self.assertEqual(state[builder.STATE]["streams"][0]["new_lang"],"fr")

    def test_audio_language_vote_continues_after_failed_sample(self):
        import native_builder as builder
        source = self.root/"audio.mkv"
        output = self.root/"detected.mkv"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=64x48:d=10","-f","lavfi","-i",
                        "sine=d=10","-map","0:v","-map","1:a","-map","1:a","-metadata:s:a:1","language=spa",source],check=True)
        state,logs = {},[]
        builder.prepare(builder.START,{},source,source.name,state)
        settings = {"max_samples":4,"min_split_duration_seconds":1,"sample_duration_seconds":1}
        with patch.object(subtitles,"detect_audio_language",side_effect=[ValueError("sample unavailable"),"eng","fra","ENG"]) as detect:
            route,_ = builder.prepare(builder.DETECT_AUDIO_LANGUAGE,settings,source,source.name,state,log=logs.append)
        self.assertEqual(route,1)
        self.assertEqual(detect.call_count,4)
        self.assertIn("Info:   Vote result: eng (2/3 samples)",logs)
        _,op = builder.prepare(builder.EXECUTOR,{},source,source.name,state)
        op.run(source,output,source.name)
        tags = subprocess.check_output(["ffprobe","-v","error","-select_streams","a","-show_entries",
                                        "stream_tags=language","-of","csv=p=0",output],text=True)
        self.assertEqual(tags.splitlines(),["eng","spa"])

    def test_detect_language_writes_reference_french_code_and_preserves_known_tag(self):
        import native_builder as builder
        if not self.helper.exists():
            self.skipTest("Build the macOS subtitle helper")
        cue = self.root/"fr.srt"
        cue.write_text("1\n00:00:00,000 --> 00:00:01,000\nBonjour, comment allez-vous aujourd'hui ? Je suis heureux de vous rencontrer.\n")
        source = self.root/"source.mkv"
        destination = self.root/"detected.mkv"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=64x48:d=2","-i",cue,
                        "-map","0:v","-map","1:s","-map","1:s","-metadata:s:s:1","language=spa",source],check=True)
        state,logs = {},[]
        builder.prepare(builder.START,{},source,source.name,state)
        for expected in (1,2):
            route,_ = builder.prepare(builder.SUBTITLE_LANGUAGE,{},source,source.name,state,log=logs.append)
            self.assertEqual(route,expected)
        self.assertIn("Info: Subtitle language detection completed. Updated 1 track(s).",logs)
        self.assertIn("Info: Subtitle language detection completed. Updated 0 track(s).",logs)
        _,op = builder.prepare(builder.EXECUTOR,{},source,source.name,state)
        op.run(source,destination,source.name)
        tags = subprocess.check_output(["ffprobe","-v","error","-select_streams","s","-show_entries",
                                        "stream_tags=language","-of","csv=p=0",destination],text=True)
        self.assertEqual(tags.splitlines(),["fre","spa"])

    def test_builder_detects_embedded_bitmap_language_and_preserves_bitmap_packets(self):
        import native_builder as builder
        if not self.helper.exists():
            self.skipTest("Build the macOS subtitle helper")
        _, bitmap = fixture(self.root, "MORNING")
        for codec,expected in (("copy","hdmv_pgs_subtitle"),("dvdsub","dvd_subtitle"),("dvbsub","dvb_subtitle")):
            with self.subTest(codec=codec):
                source = self.root/f"{codec}.mkv"
                destination = self.root/f"result-{codec}.mkv"
                subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=640x180:d=4",
                                "-fix_sub_duration","-i",str(bitmap),"-map","0:v","-map","1:s","-c:s",codec,str(source)],check=True)
                state = {}
                builder.prepare(builder.START,{},source,source.name,state)
                self.assertEqual(builder.prepare(builder.SUBTITLE_LANGUAGE,{},source,source.name,state)[0],1)
                _,operation = builder.prepare(builder.EXECUTOR,{},source,source.name,state)
                operation.run(source,destination,source.name)
                def inspect(path):
                    result = subprocess.check_output(["ffprobe","-v","error","-select_streams","s",
                        "-show_entries","stream=codec_name:stream_tags=language:packet=data_hash",
                        "-show_data_hash","sha256","-of","json",str(path)])
                    return json.loads(result)
                before,after = inspect(source),inspect(destination)
                self.assertTrue(before["packets"])
                self.assertEqual(before["packets"],after["packets"])
                self.assertEqual(after["streams"][0]["codec_name"],expected)
                self.assertEqual(after["streams"][0]["tags"]["language"],"eng")

        _, ambiguous = fixture(self.root)
        source = self.root / "ambiguous.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=320x180:d=4",
                        "-i", ambiguous, "-map", "0:v", "-map", "1:s", "-c:s", "copy", source], check=True)
        state = {}
        builder.prepare(builder.START, {}, source, source.name, state)
        route, _ = builder.prepare(builder.SUBTITLE_LANGUAGE, {}, source, source.name, state)
        self.assertEqual(route, 2)
        route, _ = builder.prepare(builder.EXECUTOR, {}, source, source.name, state)
        self.assertEqual(route, 2)

    def test_builder_subtitle_remux_preserves_cue_in_mkv_and_webm(self):
        import native_builder as builder
        cue = self.root/"cue.srt"
        cue.write_text("1\n00:00:00,500 --> 00:00:01,500\nCaption sample\n")
        source = self.root/"source.mp4"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=64x64:d=2",
                        "-i",str(cue),"-c:v","libvpx-vp9","-c:s","mov_text",
                        "-metadata:s:s:0","language=eng",str(source)],check=True)
        for node,extension,expected_codec in (("Mkv","mkv","subrip"),("Webm","webm","webvtt")):
            with self.subTest(container=extension):
                destination = self.root/("result."+extension)
                state = {}
                builder.prepare(builder.START,{},source,source.name,state)
                builder.prepare("build.remux_to_"+node.lower(),{},source,source.name,state)
                _,operation = builder.prepare(builder.EXECUTOR,{},source,source.name,state)
                operation.run(source,destination,source.name)
                info = subprocess.check_output(["ffprobe","-v","error","-select_streams","s",
                    "-show_entries","stream=codec_name:stream_tags=language","-of","json",str(destination)])
                stream, = json.loads(info)["streams"]
                self.assertEqual(stream["codec_name"],expected_codec)
                self.assertEqual(stream["tags"]["language"],"eng")
                text = subprocess.check_output(["ffmpeg","-v","error","-i",str(destination),
                                                "-map","0:s:0","-f","srt","-"],text=True)
                self.assertIn("00:00:00,500 --> 00:00:01,500\nCaption sample",text)
                source = destination

    def test_offline_speech_recognition(self):
        if not shutil.which("say") or not (subtitles.TOOLS/"subtitle-speech/bin/python").is_file():self.skipTest("Requires offline speech backend")
        aiff=self.root/"spoken.aiff"
        subprocess.run(["say","-r","125","-o",aiff,"one two three four five"],check=True)
        server=compute.ThreadingHTTPServer(("127.0.0.1",0),compute.Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        with patch.dict(os.environ,{"NOCTIFLUX_COMPUTE_URL":f"http://127.0.0.1:{server.server_port}","NOCTIFLUX_COMPUTE_TOKEN":"fixture"}):
            dest=self.root/"transcript"
            self.assertEqual(operations.apply("Transcribe audio to SRT",aiff,dest,aiff.name),"spoken.srt")
            result=dest.read_text()
        self.assertIn("-->",result)
        spoken = " ".join(line for line in result.lower().splitlines() if "-->" not in line and not line.isdigit())
        self.assertRegex(spoken, r"\b(?:one|two|three|four|five|[1-5])\b")
