import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch
import compute
import workshop_audio


@unittest.skipUnless(shutil.which('ffmpeg'),'requires ffmpeg')
class MediaCompute(unittest.TestCase):
    def test_workshop_measurements_queue_selected_audio_and_video_with_progress(self):
        try:
            workshop_audio.scanner_executable()
        except ValueError as error:
            self.skipTest(str(error))
        with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1",0),compute.Handler) as server:
            root = Path(folder)
            path = root / "sample.mkv"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=size=64x64:rate=12",
                "-f","lavfi","-i","sine=frequency=400","-f","lavfi","-i","sine=frequency=800",
                "-map","0:v","-map","1:a","-map","2:a","-af:a:1","volume=-12dB",
                "-t","4","-c:v","libx264","-c:a","pcm_s16le",str(path)],check=True)
            store = server.workshop = compute.workshop_service.Store(root/"workshop",threading.BoundedSemaphore(2),2)
            server.workshop.settings({"kind":"computevmaf","values":{"threads":1}})
            token = "measurements"
            config = {"url":f"http://127.0.0.1:{server.server_port}","token":token}
            with patch.dict(os.environ,NOCTIFLUX_COMPUTE_TOKEN=token):
                thread = threading.Thread(target=server.serve_forever,daemon=True)
                thread.start()
                try:
                    options = {"index":2,"length":2,"target":(-14,8,-1)}
                    clip = root/"clip.wav"
                    subprocess.run(["ffmpeg","-v","error","-i",str(path),"-map","0:2","-t","2",
                                    "-c:a","pcm_f32le",str(clip)],check=True)
                    local = compute.measure("loudness",{"target":options["target"]},[clip])
                    with compute.workshop_settings.using(config,"Fixture","Local"):
                        remote = compute.request("loudness",options,path)
                        score = compute.request("vmaf",{"fps":12},path,path)["score"]
                    self.assertIs(remote["linear"], False)
                    self.assertIn("measured_tp=", remote["filter"])
                    self.assertAlmostEqual(float(remote["input_i"]), float(local["input_i"]), delta=.15)
                    self.assertAlmostEqual(float(remote["input_tp"]), float(local["input_tp"]), delta=.15)
                    self.assertEqual(float(remote["input_lra"]), 8)
                    self.assertAlmostEqual(float(remote["input_thresh"]), float(remote["input_i"]) - 10, places=2)
                    self.assertEqual(float(remote["target_offset"]), 0)
                    self.assertGreater(score,95)
                    tasks = {item["kind"]:item for item in store.recent()}
                    self.assertEqual(set(tasks),{"audionormalization","computevmaf"})
                    for item in tasks.values():
                        self.assertEqual(item["state"],"Complete")
                        self.assertEqual(item["progress"]["unit"],"seconds")
                        self.assertGreater(item["progress"]["completed"],0)
                    self.assertAlmostEqual(tasks["audionormalization"]["progress"]["total"], 2, delta=.06)
                finally:
                    server.shutdown()
                    thread.join()
                    store.close()

    def test_loopback_measurements(self):
        with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(('127.0.0.1',0),compute.Handler) as svc:
            path=Path(folder)/'sample.mkv'
            subprocess.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','testsrc2=size=64x64:rate=12',
                '-f','lavfi','-i','sine=frequency=800','-t','3','-c:v','libx264','-c:a','pcm_s16le',str(path)],check=True)
            threading.Thread(target=svc.serve_forever,daemon=True).start()
            try:
                with patch.dict(os.environ,NOCTIFLUX_COMPUTE_URL=f'http://127.0.0.1:{svc.server_port}',NOCTIFLUX_COMPUTE_TOKEN='test-key'):
                    command=dict(index=1,length=0)
                    self.assertEqual(compute.measure('loudness',command,[path]),compute.request('loudness',command,path))
                    with compute.workshop_settings.using(compute.workshop_settings.current(),"Legacy fixture","Local"):
                        self.assertEqual(compute.measure('loudness',command,[path]),compute.request('loudness',command,path))
                    command=dict(index=0,length=2,seek=0,threads=1)
                    score=compute.request('vmaf',command,path,path)['score']
                    self.assertGreater(score,95)
            finally:svc.shutdown()
