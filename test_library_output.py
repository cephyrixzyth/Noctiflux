import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import library_output
import libraries
import native_book
import native_files
import queue_controls


class OutputPolicies(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base=Path(temp.name).resolve()
        self.data=base/"data";self.data.mkdir()
        self.lib=base/"library";self.lib.mkdir()
        self.folder=self.lib/"Album";self.folder.mkdir()
        self.src=self.folder/"track.wav";self.src.write_bytes(b"original audio")
        self.out=base/"published";self.out.mkdir()
        self.con=sqlite3.connect(self.data/"queue.sqlite")
        self.addCleanup(self.con.close)
        self.con.executescript("CREATE TABLE jobs(id,name,flow,steps,status,stage,result);"
                               "CREATE TABLE report_jobs(job PRIMARY KEY,input_bytes);"
                               "CREATE TABLE flows(id INTEGER PRIMARY KEY,name,steps);INSERT INTO flows VALUES(1,'Copy','[\"Copy file\"]');")
        libraries.setup(self.con)

    def queue(self,mode="new_location",completion="keep",unprocessed="leave",**kwargs):
        config=dict(name="Music",flow=1,path=str(self.lib),extensions=["wav","flac"],settle=0,
                    output_mode=mode,completion=completion,unprocessed=unprocessed)
        if mode=="new_location":
            config["destination"]=str(self.out)
        config.update(kwargs)
        libraries.create(self.con,config)
        self.con.commit()
        row=libraries.snapshot(self.con)[0]
        libraries.scan(self.con,self.data,threading.Event(),1,str(self.lib),row,1)
        key=self.con.execute("SELECT id FROM jobs WHERE name='track.wav'").fetchone()[0]
        # A runner makes the working copy when it takes the job.
        self.assertTrue(libraries.ensure_input(self.con,self.data,key))
        return key,self.data/key/"output",config

    def test_terminal_leave_reports_the_verified_library_original(self):
        key, output, _ = self.queue()
        saved = self.src.read_bytes()
        output.write_bytes(saved)
        handoff = dict(part="library-output", original=True, rename="")
        self.assertEqual(library_output.publish_terminal_handoff(self.con, key, output, self.src.name, handoff),
                         (self.src.name, None))
        self.assertEqual(self.con.execute("SELECT path FROM library_output_paths WHERE job=?", (key,)).fetchone(),
                         (str(self.src),))
        self.assertEqual(output.read_bytes(), saved)
        self.assertEqual(self.src.read_bytes(), saved)
        self.assertEqual(list(self.out.iterdir()), [])

        self.con.execute("DELETE FROM library_output_paths WHERE job=?", (key,))
        self.src.write_bytes(b"operator replaced the library file")
        self.assertEqual(library_output.publish_terminal_handoff(self.con, key, output, self.src.name, handoff),
                         (self.src.name, None))
        self.assertIsNone(self.con.execute("SELECT path FROM library_output_paths WHERE job=?", (key,)).fetchone())
        self.assertEqual(output.read_bytes(), saved)

    def test_remote_library_output_keeps_source_and_replays_then_moves_publication(self):
        key, output, _ = self.queue()
        staged = output.parent / ".fixture-output"
        staged.mkdir()
        snapshot = staged / "output"
        result = b"transcoded audio"
        snapshot.write_bytes(result)
        digest = hashlib.sha256(result).hexdigest()
        first = {"part":"output1", "original":False, "rename":"", "visit":1, "previous":None}
        facts = libraries.job_provenance(self.con, key)
        context = libraries.queued_output_options(self.con, key)

        def publish(request, checksum=digest):
            return library_output.publish_remote_visit(
                self.con, key, output.parent, snapshot, "result.flac", checksum, request, facts, context)

        publication = publish(first)
        moved = Path(publication["path"])
        self.assertEqual(moved, self.out / "Album/track.flac")
        self.assertEqual(moved.read_bytes(), result)
        self.assertEqual(self.src.read_bytes(), b"original audio")
        self.assertEqual(publish(first), publication)
        with self.assertRaisesRegex(ValueError, "request changed"):
            publish(first, "a" * 64)

        second = {"part":"output2", "original":False, "rename":"compiled/renamed.flac", "visit":2, "previous":1}
        successor = Path(publish(second)["path"])
        self.assertEqual(successor, self.out / "compiled/renamed.flac")
        self.assertEqual(successor.read_bytes(), result)
        self.assertFalse(moved.exists())
        self.assertEqual(self.src.read_bytes(), b"original audio")

    def deliver_step(self, key, output, contents, part="library-output"):
        output.write_bytes(contents)
        return library_output.publish_terminal_handoff(self.con, key, output, "track.flac",
                                                       dict(part=part, original=False, rename=""))

    def test_deliver_step_leaves_a_file_of_the_same_name_alone(self):
        key, output, _ = self.queue(completion="delete_file")
        other = self.out / "Album/track.flac"
        other.parent.mkdir()
        other.write_bytes(b"from another album")
        name, message = self.deliver_step(key, output, b"new")
        self.assertEqual((name, message), ("track.flac", f"Skipped existing output {other}"))
        self.assertEqual(other.read_bytes(), b"from another album")
        self.assertEqual(self.src.read_bytes(), b"original audio")
        self.assertEqual(list(other.parent.iterdir()), [other])

    def test_deliver_step_numbers_a_taken_name_and_replaces_its_own_output(self):
        key, output, _ = self.queue(collision="unique")
        other = self.out / "Album/track.flac"
        other.parent.mkdir()
        other.write_bytes(b"from another album")
        numbered = other.with_name("track (1).flac")
        for contents in (b"first run", b"first run"):
            self.assertEqual(self.deliver_step(key, output, contents), (numbered.name, f"Saved output to {numbered}"))
        self.con.execute("UPDATE jobs SET status='Queued' WHERE id=?", (key,))
        libraries.reset_delivery(self.con, key)
        self.assertEqual(self.deliver_step(key, output, b"second run")[0], numbered.name)
        self.assertEqual(numbered.read_bytes(), b"second run")
        self.assertEqual(other.read_bytes(), b"from another album")
        self.assertEqual(sorted(other.parent.iterdir()), [numbered, other])

    def test_remote_library_output_uses_current_file_server_allowlist(self):
        import file_server_settings

        key, _, _ = self.queue()
        file_server_settings.setup(self.con)
        self.assertIsNone(library_output.remote_output_options(self.con, self.data, key))
        self.con.execute("INSERT INTO file_server_settings VALUES (1,1,'[]',420,493)")
        self.assertIsNone(library_output.remote_output_options(self.con, self.data, key))
        self.con.execute("UPDATE file_server_settings SET paths=?", (json.dumps([str(self.out)]),))
        facts, context = library_output.remote_output_options(self.con, self.data, key)
        self.assertEqual(facts["root"], str(self.lib))
        self.assertEqual(context["LibraryOutput"]["OutputDestination"], str(self.out))

    def test_formula_folder_replacement_and_receipt_replay(self):
        key,output,_=self.queue(mode="replace")
        output.write_bytes(b"encoded track")
        message=libraries.deliver(self.con,key,output,"track.wav","Artist/Record")
        delivered=self.folder/"Artist"/"Record"/"track.wav"
        self.assertEqual(delivered.read_bytes(),b"encoded track")
        self.assertFalse(self.src.exists())
        self.assertEqual(libraries.deliver(self.con,key,output,"track.wav","Artist/Record"),message)
        relative=delivered.relative_to(self.lib).as_posix()
        self.assertEqual(self.con.execute("SELECT job_id FROM library_files WHERE relative_path=?",(relative,)).fetchone(),(key,))
        self.con.commit()
        libraries.scan(self.con,self.data,threading.Event(),1,str(self.lib),libraries.snapshot(self.con)[0],1)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],1)

    def test_same_extension_replaces_original_and_suppresses_rescan(self):
        key,output,opts=self.queue("replace")
        output.write_bytes(b"new audio")
        msg=libraries.deliver(self.con,key,output,"track.wav")
        self.assertIn("Replaced",msg)
        self.assertEqual(self.src.read_bytes(),b"new audio")
        self.assertEqual(libraries.deliver(self.con,key,output,"track.wav"),msg)
        libraries.scan(self.con,self.data,threading.Event(),1,str(self.lib),libraries.snapshot(self.con)[0],1)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],1)

    def queue_comic(self, *, rename=True, other=False):
        queue_controls.setup(self.con)
        self.src = self.folder / "Label - #4 - The Storm.cbz"
        self.comic_target = self.folder / "Album - #4 - The Storm.cbz"
        with ZipFile(self.src, "w") as archive:
            archive.writestr("page.png", b"original page")
        if other:
            with ZipFile(self.comic_target, "w") as archive:
                archive.writestr("page.png", b"previous destination")
        plan = {"start":"comic", "nodes":[{"id":"comic", "native":native_book.COMIC_INFO,
                 "model":{"rename_file":rename}, "ports":{"1":None, "2":None}}]}
        self.con.execute("UPDATE flows SET steps=? WHERE id=1", (json.dumps(plan),))
        libraries.create(self.con, {"name":"Comics", "flow":1, "path":str(self.lib), "extensions":["cbz"], "settle":0})
        self.con.commit()
        with native_files.directory_fd(self.folder) as directory:
            libraries.enqueue(self.con,self.data,threading.Event(),1,1,self.src.relative_to(self.lib).as_posix(),
                              directory,self.src.name,self.src.stat())
        key, = self.con.execute("SELECT id FROM jobs").fetchone()
        self.con.execute("UPDATE jobs SET status='Running' WHERE id=?", (key,))
        self.con.commit()
        return key

    def test_original_delete_reuses_its_checkpoint_after_the_source_was_claimed(self):
        import source_recovery

        key = self.queue_comic()
        facts = libraries.job_provenance(self.con, key)
        self.assertIsNotNone(facts)
        plan = {"start": "delete", "nodes": [{"id": "delete", "native": native_files.DELETE_ORIGINAL,
                                             "model": {}, "ports": {"1": None}}]}
        self.con.execute("UPDATE jobs SET steps=? WHERE id=?", (json.dumps(plan), key))
        proposed = dict(source=facts["signature"], destination=None, installed=None, delete=True, consumed=None)
        with self.assertRaisesRegex(ValueError, "outside the queued flow"):
            source_recovery.checkpoint(self.con, self.data, key, "other:1", proposed)
        saved = source_recovery.checkpoint(self.con, self.data, key, "delete:1", proposed)
        token = saved["effect"]["token"]
        self.assertTrue(saved["removal_prepared"])
        original = self.src.read_bytes()
        real_unlink = os.unlink

        def interrupt(name, **kwargs):
            if name == "claimed":
                raise InterruptedError("fixture interruption")
            return real_unlink(name, **kwargs)

        with native_files.directory_fd(self.folder) as parent:
            with patch.object(source_recovery.os, "unlink", interrupt):
                with self.assertRaises(InterruptedError):
                    source_recovery.retire_original(parent, self.src.name, facts["signature"], token)
            self.assertFalse(self.src.exists())
            holding, = self.folder.glob(".noctiflux-move-*/claimed")
            self.assertEqual(holding.read_bytes(), original)
            self.assertEqual(source_recovery.checkpoint(self.con, self.data, key, "delete:1", None), saved)
            self.src.write_bytes(b"new operator file")
            with self.assertRaisesRegex(ValueError, "Original changed"):
                source_recovery.retire_original(parent, self.src.name, facts["signature"], token)
            self.assertEqual(self.src.read_bytes(), b"new operator file")
            self.assertEqual(holding.read_bytes(), original)
            self.src.unlink()
            source_recovery.retire_original(parent, self.src.name, facts["signature"], token)
            source_recovery.retire_original(parent, self.src.name, facts["signature"], token)
        self.assertFalse(self.src.exists())
        self.assertFalse(list(self.folder.glob(".noctiflux-move-*")))

    def test_replacement_rollback_updates_only_queued_restored_identities(self):
        import source_recovery

        key = self.queue_comic()
        facts = libraries.job_provenance(self.con, key)
        filename = self.src.name
        before = facts["signature"]
        unchanged, ctime = before.rsplit(":", 1)
        after = f"{unchanged}:{int(ctime) + 1}"
        proposed = {filename: [before, after]}
        with self.assertRaisesRegex(ValueError, "outside the queued flow"):
            source_recovery.replacement_rollback(self.con, key, "comic", proposed)
        plan = {"start": "replace", "nodes": [{"id": "replace", "native": native_files.REPLACE_ORIGINAL,
                                              "model": {}, "ports": {"1": None}}]}
        self.con.execute("UPDATE jobs SET steps=? WHERE id=?", (json.dumps(plan), key))
        with self.assertRaisesRegex(ValueError, "outside the queued source"):
            source_recovery.replacement_rollback(self.con, key, "replace", {"unobserved.mp4": [before, after]})
        with self.assertRaisesRegex(ValueError, "differs from the queued identity"):
            source_recovery.replacement_rollback(self.con, key, "replace",
                                                 {filename: [before, "0:" + after.split(":", 1)[1]]})
        self.assertEqual(libraries.job_provenance(self.con, key), facts)
        for _ in range(2):
            self.assertTrue(source_recovery.replacement_rollback(self.con, key, "replace", proposed))
        self.assertEqual(libraries.job_provenance(self.con, key), {**facts, "signature": after})
        self.assertEqual(self.con.execute("SELECT signature FROM library_files WHERE job_id=?", (key,)).fetchone(),
                         (after,))

    def test_comic_overwrites_frozen_destination_and_replays_after_marker_failure(self):
        key = self.queue_comic(other=True)
        date = [2026, 11, 20, 12, 1, 0]
        with patch("library_output.marker", side_effect=RuntimeError("Database unavailable")):
            with self.assertRaisesRegex(RuntimeError, "Database unavailable"):
                library_output.apply_comic_info(self.con,self.data,key,"comic",date)
        self.con.rollback()
        self.assertFalse(self.src.exists())
        with ZipFile(self.comic_target) as archive:
            self.assertEqual(archive.read("page.png"), b"original page")
            self.assertIn("comicinfo.xml", archive.namelist())
        result = library_output.apply_comic_info(self.con,self.data,key,"comic",[2026,11,20,12,2,0])
        self.assertEqual(result["archived_at"], date)
        self.assertEqual(result["path"], str(self.comic_target))
        self.con.execute("UPDATE jobs SET status='Complete' WHERE id=?", (key,))
        self.con.commit()
        libraries.scan(self.con,self.data,threading.Event(),1,str(self.lib),libraries.snapshot(self.con)[0],1)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)

    def test_comic_refuses_changed_source_and_late_destination(self):
        key = self.queue_comic()
        date = [2026,11,20,12,1,0]
        self.comic_target.write_bytes(b"new destination")
        with self.assertRaisesRegex(ValueError, "destination changed"):
            library_output.apply_comic_info(self.con,self.data,key,"comic",date)
        self.assertEqual(self.comic_target.read_bytes(), b"new destination")
        with ZipFile(self.src) as archive:
            self.assertIn("comicinfo.xml", archive.namelist())

    def test_comic_rejects_source_replacement_after_enqueue(self):
        key = self.queue_comic(rename=False)
        self.src.write_bytes(b"changed source")
        with self.assertRaisesRegex(ValueError, "changed"):
            library_output.apply_comic_info(self.con,self.data,key,"comic",[2026,11,20,12,1,0])
        self.assertEqual(self.src.read_bytes(), b"changed source")

    def test_classic_output_cleanup_compares_only_the_final_extension(self):
        wanted = library_output.wanted_output_extension
        self.assertTrue(wanted("sidecar..TXT", ["txt"]))
        self.assertFalse(wanted("sidecar..TXT", ["..txt"]))
        self.assertFalse(wanted("sidecar.TAR.GZ", ["tar.gz"]))
        self.assertTrue(wanted("sidecar.txt", ["txt", None]))
        self.assertFalse(wanted("sidecar.", ["."]))
        with self.assertRaises(library_output.LibraryCleanupFailure):
            wanted("sidecar.txt", ["..txt", None])

    def test_folder_cleanup_keeps_another_input_matching_absolute_rules(self):
        sibling = self.src.with_name("second.wav")
        sibling.write_bytes(b"secondary input")
        key, output, _ = self.queue(completion="delete_folder", include=["=" + str(self.src), "=" + str(sibling)],
                                    filter_syntax={"include": "simple"})
        output.write_bytes(b"changed output")
        libraries.deliver(self.con, key, output, "track.flac")
        self.assertFalse(self.src.exists())
        self.assertEqual(sibling.read_bytes(), b"secondary input")

    def test_changed_extension_replaces_media_and_preserves_other_files(self):
        note=self.folder/"notes.txt";note.write_text("keep")
        key,output,_=self.queue("replace")
        output.write_bytes(b"flac output")
        self.assertIn("Replaced",libraries.deliver(self.con,key,output,"track.flac"))
        self.assertEqual(sorted(f.name for f in self.folder.iterdir()),["notes.txt","track.flac"])
        self.assertEqual(note.read_text(),"keep")

    def test_changed_extension_collision_keeps_both_existing_files(self):
        key,output,_=self.queue("replace")
        existing=self.folder/"track.flac"; existing.write_bytes(b"other")
        output.write_bytes(b"new")
        with self.assertRaisesRegex(ValueError,"already exists"):
            libraries.deliver(self.con,key,output,"track.flac")
        self.assertEqual(self.src.read_bytes(),b"original audio")
        self.assertEqual(existing.read_bytes(),b"other")

    def test_mutated_source_fails_before_delivery(self):
        key,output,_=self.queue(completion="delete_file")
        self.src.write_bytes(b"someone edited this")
        output.write_bytes(b"new")
        with self.assertRaisesRegex(ValueError,"changed"):
            libraries.deliver(self.con,key,output,"track.flac")
        self.assertFalse(list(other.parent.iterdir()))
        self.assertEqual(self.src.read_bytes(),b"someone edited this")

    def test_unprocessed_leave_and_move(self):
        key,output,_=self.queue(unprocessed="leave")
        output.write_bytes(self.src.read_bytes())
        self.assertIn("Left",libraries.deliver(self.con,key,output,"track.wav"))
        self.assertTrue(self.src.exists())
        self.assertFalse(list(self.out.iterdir()))
        # A second queue generation with an explicit move policy.
        self.con.execute("UPDATE library_output_policy SET policy=json_set(policy,'$.unprocessed','move') WHERE job=?",(key,))
        libraries.reset_delivery(self.con,key)
        libraries.deliver(self.con,key,output,"track.wav")
        self.assertFalse(self.src.exists())
        self.assertEqual((self.out/"Album/track.wav").read_bytes(),b"original audio")

    def test_delete_folder_removes_verified_sidecars_but_not_library_or_parent(self):
        self.folder.joinpath("notes.txt").write_bytes(b"observed")
        key,output,_=self.queue(completion="delete_folder")
        output.write_bytes(b"processed")
        self.assertIn("original removed",libraries.deliver(self.con,key,output,"track.flac"))
        self.assertFalse(self.folder.exists())
        self.assertTrue(self.lib.is_dir())
        self.assertEqual((self.out/"Album/track.flac").read_bytes(),b"processed")

    def exercise_parent_cleanup(self, add_after_scan):
        artist = self.lib / "artist"
        artist.mkdir()
        self.folder.rename(artist / self.folder.name)
        (artist / "cover.jpg").write_bytes(b"observed")
        key, output, _ = self.queue(completion="delete_folder")
        if add_after_scan:
            (artist / "notes.txt").write_bytes(b"new")
        output.write_bytes(b"processed")
        libraries.deliver(self.con, key, output, "track.flac")
        self.assertEqual((self.out/"artist"/"Album"/"track.flac").read_bytes(), b"processed")
        self.assertFalse((artist/"Album").exists())
        self.assertTrue(self.lib.is_dir())
        self.assertEqual(artist.exists(), add_after_scan)
        if add_after_scan:
            self.assertEqual((artist/"notes.txt").read_bytes(), b"new")

    def test_cleanup_prunes_parent_with_observed_sidecar(self):
        self.exercise_parent_cleanup(False)

    def test_cleanup_retains_parent_with_new_file(self):
        self.exercise_parent_cleanup(True)

    def test_fftemp_keeps_folder_even_when_hidden_and_excluded(self):
        temporary = self.folder / ".worker.FFTEMP"
        temporary.write_bytes(b"in progress")
        key, output, _ = self.queue(completion="delete_folder", exclude=["*.FFTEMP"])
        output.write_bytes(b"processed")
        libraries.deliver(self.con, key, output, "track.flac")
        self.assertEqual(temporary.read_bytes(), b"in progress")
        self.assertFalse(self.src.exists())

    def test_any_preset_with_hidden_files_excluded(self):
        (self.folder / ".cover.jpg").write_bytes(b"cover")
        key, output, _ = self.queue(completion="delete_folder", file_type="any")
        output.write_bytes(b"processed")
        libraries.deliver(self.con, key, output, "track.flac")
        self.assertFalse(self.folder.exists())
        self.assertTrue(self.lib.is_dir())

    def test_delete_folder_keeps_matching_media_and_new_entries(self):
        self.folder.joinpath("other.flac").write_bytes(b"other")
        key,output,_=self.queue(completion="delete_folder")
        self.folder.joinpath("new.txt").write_bytes(b"arrived")
        output.write_bytes(b"processed")
        libraries.deliver(self.con,key,output,"track.flac")
        self.assertFalse(self.src.exists())
        self.assertEqual(sorted(n.name for n in self.folder.iterdir()),["new.txt","other.flac"])

    def test_queued_policy_survives_later_library_edit(self):
        key,output,config=self.queue(completion="keep")
        libraries.create(self.con,{**config,"id":1,"completion":"delete_file"})
        output.write_bytes(b"processed")
        libraries.deliver(self.con,key,output,"track.flac")
        self.assertTrue(self.src.exists())

    def test_skipped_delivery_never_deletes_original(self):
        key,output,_=self.queue(completion="delete_file")
        (self.out/"Album").mkdir()
        target=self.out/"Album/track.flac";target.write_bytes(b"existing unrelated output")
        output.write_bytes(b"processed")
        self.assertIn("Skipped",libraries.deliver(self.con,key,output,"track.flac"))
        self.assertTrue(self.src.exists())
        self.assertEqual(target.read_bytes(),b"existing unrelated output")

    def test_cleanup_recovery_verifies_destination(self):
        key,output,_=self.queue(completion="delete_file")
        output.write_bytes(b"processed")
        with patch.object(native_files,"remove_verified",side_effect=OSError("disconnected")):
            with self.assertRaisesRegex(OSError,"disconnected"):
                libraries.deliver(self.con,key,output,"track.flac")
        (self.out/"Album/track.flac").write_bytes(b"externally changed")
        with self.assertRaisesRegex(ValueError,"Delivered file changed"):
            libraries.deliver(self.con,key,output,"track.flac")
        self.assertTrue(self.src.exists())

    def test_legacy_config_retains_download_only_and_subsequent_policy_fields(self):
        libraries.create(self.con,dict(name="Music",flow=1,path=str(self.lib)))
        self.assertEqual(libraries.snapshot(self.con)[0]["output_mode"],"existing")
        libraries.create(self.con,dict(id=1,name="Music",flow=1,path=str(self.lib),output_mode="replace"))
        libraries.create(self.con,dict(id=1,name="Music",flow=1,path=str(self.lib)))
        self.assertEqual(libraries.snapshot(self.con)[0]["output_mode"],"replace")
