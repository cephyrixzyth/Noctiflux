import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
import sqlite3

import formula_catalog
import libraries
import native_convert
import server_formulas


class ServerFormulaTests(unittest.TestCase):
    def test_library_assignment_rebinds_queued_jobs_and_preserves_running_work(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve()
            data=root/"data";data.mkdir()
            watch=root/"watch";watch.mkdir()
            for name in ("first.wav","second.wav"):
                (watch/name).write_bytes(b"queued media")
            with closing(sqlite3.connect(data/"queue.sqlite")) as con:
                con.executescript("""CREATE TABLE flows(id INTEGER PRIMARY KEY,name,steps);
                    INSERT INTO flows VALUES(1,'Copy','["Copy file"]');
                    CREATE TABLE jobs(id,name,flow,steps,status,stage,result);
                    CREATE TABLE report_jobs(job PRIMARY KEY,input_bytes);""")
                libraries.setup(con)
                formula_catalog.setup(con)
                formulas=[f for f in formula_catalog.snapshot(con) if f["media"]=="Audio"]
                config=dict(name="Music",path=str(watch),formula=formulas[0]["uid"],settle=0)
                with con:
                    libraries.create(con,config)
                saved=libraries.snapshot(con)[0]
                libraries.scan(con,data,threading.Event(),saved["id"],str(watch),saved,1)
                with con:
                    con.execute("UPDATE jobs SET status='Running' WHERE name='first.wav'")
                    libraries.create(con,{**config,"id":saved["id"],"formula":formulas[1]["uid"]})
                plans={name:json.loads(steps)["formulaDocument"] for name,steps in con.execute("SELECT name,steps FROM jobs")}
                self.assertEqual(plans["first.wav"]["Uid"],formulas[0]["uid"])
                self.assertEqual(plans["second.wav"]["Uid"],formulas[1]["uid"])
                with self.assertRaises(formula_catalog.Conflict),con:
                    formula_catalog.mutate(con,dict(action="delete",uid=formulas[1]["uid"],version=formulas[1]["version"]))
                with con:
                    libraries.create(con,dict(id=saved["id"],name="Music",path=str(watch),flow=1))
                self.assertEqual(json.loads(con.execute("SELECT steps FROM jobs WHERE name='second.wav'").fetchone()[0]),["Copy file"])
                self.assertNotIn("formula",libraries.snapshot(con)[0])

    def test_formula_image_plan_and_safe_audio_rename(self):
        with closing(sqlite3.connect(":memory:")) as con:
            formula_catalog.setup(con)
            doc=dict(Uid="dc09a797-341c-4128-9086-1fb03c6b1b18",Name="Image",MediaType="Image",
                     Data=dict(Format="WebP",Quality=70,ResizeMode="Pad",ResizeWidth=320,ResizeHeight=180))
            formula_catalog.store_import(con,doc)
            _,raw=server_formulas.snapshot(con,doc["Uid"])
            plan=json.loads(raw)
            resize=plan["nodes"][1]
            self.assertEqual(resize["native"],native_convert.RESIZE)
            self.assertEqual(resize["model"],dict(format="WebP",quality=70,mode=4,width={"Value":320},height={"Value":180}))
            self.assertEqual(plan["formulaDocument"],doc)
        audio=dict(MediaType="Audio",Data={"RenamePattern":"{AlbumArtist}/{Album}/{Track}. {Title}{ext}"})
        values={"audio.album_artist":"Quintet","audio.album":"Live","audio.track":2,"audio.title":"Song","ext":".m4a"}
        self.assertEqual(server_formulas.output_path(audio,values,"source.m4a"),("Quintet/Live","2. Song.m4a"))
        audio["Data"]["RenamePattern"]="../elsewhere"
        with self.assertRaises(ValueError):
            server_formulas.output_path(audio,values,"source.m4a")

    def test_remote_draftboard_tag_normalization_preserves_formula_order(self):
        data = {"Codec": "mp3", "NormalizeTags": True}
        doc = {"Name": "Audio", "MediaType": "Audio", "Data": data}
        expected = ["Title", "AlbumArtist", "Artist", "CoverArt", "Album", "Track", "Disc", "Year", "Genres"]
        plans = (
            (server_formulas.draftboard_snapshot("Audio", json.dumps(data)), expected),
            (server_formulas.draftboard_snapshot("Audio", json.dumps(data), disc_audio=True), list(native_convert.KEEP_TAGS)),
            (server_formulas.compile_document(doc), list(native_convert.KEEP_TAGS)),
        )
        for (_, raw), order in plans:
            normalized, = [node["model"] for node in json.loads(raw)["nodes"]
                           if node["native"] == native_convert.TAG_NORMALIZER]
            self.assertEqual(normalized["tags_to_keep"], order)

    def test_video_profile_selection_and_target_size(self):
        from server_video_formula import choose_profile, target_bitrate
        any_profile, sd, hd, full = ({"Resolution":r} for r in ("Automatic",1,"Hd720p","FullHd1080p"))
        settings = {"Profiles":[any_profile,full,hd,sd,dict(hd)]}
        self.assertIs(choose_profile(settings,1200,679),sd)
        self.assertIs(choose_profile(settings,1201,679),hd)
        self.assertIs(choose_profile(settings,900,1000),full)
        self.assertIs(choose_profile({"Profiles":[full,any_profile]},800,600),any_profile)
        self.assertIsNone(choose_profile({"Profiles":[full]},800,600))
        self.assertIsNone(choose_profile({**settings,"CopyVideo":True},1920,1080))
        profile = dict(BitrateMode="TotalSize",BitrateSizeMb=100)
        for container,expected in [("mkv",7684),("mp4",7756),("mov",7748)]:
            self.assertEqual(target_bitrate(profile,container,100,[128,64000],[{"codec":"subrip"}]),expected)
        with self.assertRaisesRegex(ValueError,"exceed"):
            target_bitrate(profile,"mp4",3600,[1000000],[])

    def test_server_video_catalog_and_pinned_jobs(self):
        from server_video_formula import unsupported
        with closing(sqlite3.connect(":memory:")) as con:
            formula_catalog.setup(con)
            presets = [f for f in formula_catalog.snapshot(con) if f["media"]=="Video"]
            self.assertEqual(len(presets),4)
            for f in presets:
                self.assertTrue(f["serverReady"])
                _,raw = server_formulas.snapshot(con,f["uid"])
                plan = json.loads(raw)
                self.assertEqual(plan["formulaDocument"]["Uid"],f["uid"])
                self.assertIn("fail",plan["nodes"][0])
                data = plan["formulaDocument"]["Data"]
                data["Video"]["Profiles"][0]["UseMaxHourlySize"] = True
                self.assertEqual(unsupported(data),"")
                data["Video"]["Profiles"][0]["MaxHourlySizeMB"] = 0
                self.assertIn("positive",unsupported(data))

    def test_video_preset_preserves_compatible_video_packets_and_removes_subtitles(self):
        import shutil
        import subprocess
        from runner import run_with_outcome
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("FFmpeg tools are required for the media fixture")
        with tempfile.TemporaryDirectory() as folder, closing(sqlite3.connect(":memory:")) as con:
            root = Path(folder)
            subtitle = root/"captions.srt"
            subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\nSample\n")
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=160x120:r=10:d=2",
                            "-f","lavfi","-i","sine=d=2","-i",str(subtitle),"-map","0:v","-map","1:a",
                            "-map","2:s","-c:v","libx264","-c:a","aac","-c:s","srt","-f","matroska",
                            str(root/"input")],check=True)
            formula_catalog.setup(con)
            uid = next(f["uid"] for f in formula_catalog.snapshot(con) if "Maximum Compatibility" in f["name"])
            _,raw = server_formulas.snapshot(con,uid)
            outcome = run_with_outcome(json.loads(raw),"clip.mkv",root,"clip.mkv",lambda *args:None)
            self.assertEqual(outcome.name,"clip.mp4")
            self.assertTrue(outcome.library_output)
            def probe(path,*options):
                return json.loads(subprocess.check_output(["ffprobe","-v","error",*options,"-of","json",str(path)]))
            codecs = probe(root/"output","-show_entries","stream=codec_name")["streams"]
            self.assertEqual([s["codec_name"] for s in codecs],["h264","aac"])
            opts = ("-select_streams","v:0","-show_packets","-show_data_hash","sha256","-show_entries","packet=data_hash")
            before = probe(root/"input",*opts)["packets"]
            self.assertEqual(len(before),20)
            self.assertEqual(probe(root/"output",*opts)["packets"],before)

    def test_video_subtitle_language_selection_default_and_standardization(self):
        import os
        import subprocess
        from unittest.mock import patch
        from runner import run_with_outcome
        with tempfile.TemporaryDirectory() as folder, closing(sqlite3.connect(":memory:")) as con:
            root = Path(folder)
            cue = root/"track.srt"
            cue.write_text("1\n00:00:00,000 --> 00:00:01,000\nSpoken line\n")
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=160x120:d=2",
                            "-i",str(cue),"-map","0:v","-map","1:s","-map","1:s","-map","1:s",
                            "-c:v","ffv1","-c:s","ass","-metadata:s:s:0","language=eng",
                            "-metadata:s:s:1","language=eng","-metadata:s:s:2","language=spa",
                            "-disposition:s:0","0","-disposition:s:1","forced","-disposition:s:2","default",
                            "-f","matroska",str(root/"input")],check=True)
            doc = dict(Uid="c0e1b8db-55ae-4665-b641-86e2fe407c8c",Name="Subtitles",MediaType="Video",
                       Data={"Container":"mkv","Video":{"CopyVideo":True},"Audio":{"CopyAudio":True},
                             "Subtitle":{"ProcessMode":"Process","Languages":["eng"],"Types":2,"DefaultTrack":"Forced",
                                         "DefaultTrackLanguage":"spa; eng","StandardizeSubtitles":True}})
            formula_catalog.setup(con)
            formula_catalog.store_import(con,doc)
            self.assertTrue(server_formulas.server_ready(doc))
            _,raw = server_formulas.snapshot(con,doc["Uid"])
            for url in ("","http://127.0.0.1:1"):
                with self.subTest(compute=bool(url)), patch.dict(os.environ,NOCTIFLUX_COMPUTE_URL=url):
                    run_with_outcome(json.loads(raw),"clip.mkv",root,"clip.mkv",lambda *args:None)
                    streams = json.loads(subprocess.check_output(["ffprobe","-v","error","-select_streams","s",
                                 "-show_streams","-of","json",str(root/"output")]))["streams"]
                    self.assertEqual([s["tags"]["language"] for s in streams],["eng"] if url else ["eng","eng"])
                    if url:
                        self.assertEqual(streams[0]["codec_name"],"subrip")
                        self.assertEqual(streams[0]["disposition"]["default"],1)
                        self.assertEqual(streams[0]["disposition"]["forced"],1)
                    else:
                        self.assertTrue(all(s["codec_name"]=="ass" for s in streams))

    def test_hourly_limit_skips_duplicate_trials_and_dispatches_size_strategies(self):
        import native_builder as b
        import native_media as m
        import server_video_formula as video
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)/"encoded"
            output.write_bytes(bytes(2048))
            state = {b.STATE:{"working_path":str(output),"path":"original","ext":"mkv"},
                     "OptimizedValue":17,"fscOriginalSize":1024,"fscWorkingFileSize":2048}
            profile = dict(EncodingMethod="Optimized",MaxHourlySizeMB=1,OptimizeQuality="Good")
            for strategy,tail in (("KeepOriginal",["file.source"]),
                                  ("RemuxVideo",["Remux Original Video Stream",m.READ_INFO]),
                                  ("TargetBitrate",[b.VIDEO,b.EXECUTOR]),("Accept",[])):
                with self.subTest(strategy=strategy):
                    actions = list(video.limit_size({**profile,"LargerFileStrategy":strategy},state,1,300,0))
                    self.assertEqual([str(kind) for kind,_ in actions],
                                     [b.OPTIMIZED,b.OPTIMIZED,b.VIDEO,b.EXECUTOR,m.COMPARE_SIZE,*tail])
                    self.assertEqual([model["quality"] for kind,model in actions if kind==b.OPTIMIZED],[-1,-2])
                    self.assertEqual(next(model["bitrate"] for kind,model in actions if kind==b.VIDEO),250)
                    if strategy=="TargetBitrate":
                        self.assertEqual(actions[-2][1]["bitrate"],100)
            state["fscWorkingFileSize"]=512
            self.assertEqual(list(video.limit_size({**profile,"MaxHourlySizeMB":1000},state,1,300,0)),
                             [(m.COMPARE_SIZE,{})])
