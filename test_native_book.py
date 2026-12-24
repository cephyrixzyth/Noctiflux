from contextlib import closing
import json
import os
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

import graph
import interchange
import native_book
from operations import apply


class BookTests(unittest.TestCase):
    def test_pdf_renderer_crash_discards_partial_output_before_one_retry(self):
        from unittest.mock import patch
        import signal
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "book.pdf"
            attempts = []
            def render(args, **options):
                self.assertFalse(output.exists())
                attempts.append(args)
                output.write_bytes(b"partial" if len(attempts) == 1 else b"%PDF")
                code = -signal.SIGSEGV if len(attempts) == 1 else 0
                return subprocess.CompletedProcess(args, code, b"", b"")
            with patch("native_book.subprocess.run", side_effect=render):
                native_book.checked(["ebook-convert"], pdf_retry_output=output)
            self.assertEqual(len(attempts), 2)
            self.assertEqual(output.read_bytes(), b"%PDF")

    def test_models_and_case_insensitive_extensions(self):
        import native_convert
        self.assertEqual(native_convert.prepare(native_book.EXTENSION,{"extensions":["cbz"]},None,"issue.CBZ",{}),(1,None))
        self.assertEqual(native_convert.prepare(native_book.EXTENSION,{"extensions":["cbz"]},None,"issue.cb7",{}),(2,None))
        with self.assertRaises(ValueError):
            native_convert.validate(native_book.COMIC,{"format":"PDF","max_width":-1})

    def test_zip_working_file_path_in_next_step(self):
        from unittest.mock import patch
        import runner
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp).resolve()
            dest=root/"published"
            dest.mkdir()
            with patch.dict(os.environ,NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({"/archive":str(dest)})):
                for select in (True,False):
                    job=root/str(select)
                    job.mkdir()
                    (job/"input").write_bytes(b"contents")
                    steps={"start":"zip","nodes":[
                        {"id":"zip","native":native_book.ZIP,"model":{"set_working_file":select,
                         "destination_path":"/archive","destination_file":"selected.zip"},"ports":{"1":"log"}},
                        {"id":"log","native":interchange.LOG,"model":{"log_type":2,"message":"{file.path}"},
                         "ports":{"1":None}}]}
                    messages=[]
                    result=runner.run_with_outcome(steps,"input.txt",job,"/source/input.txt",lambda *args:None,
                                                   on_log=lambda _,msg:messages.append(msg),
                                                   source_times={"modified_ns":946684805_000000000,"mode":0o100640})
                    logical="/archive/selected.zip" if select else "/source/input.txt"
                    self.assertIn("Info: "+logical,messages)
                    self.assertEqual(result.name,Path(logical).name)
                    self.assertEqual(result.published_path, logical if select else None)
                    archive = dest/"selected.zip"
                    with zipfile.ZipFile(archive) as check:
                        member, = check.infolist()
                        dos_date = time.localtime(946684804)[:6]
                        self.assertEqual((member.date_time, member.external_attr >> 16, member.flag_bits),
                                         (dos_date, 0o100640, 2))
                    if select:
                        self.assertEqual((job/"output").read_bytes(),archive.read_bytes())
                        self.assertEqual(int.from_bytes(archive.read_bytes()[28:30], "little"), 0)
                    else:
                        self.assertEqual((job/"output").read_bytes(),b"contents")

    @unittest.skipIf(native_book._zip_compression is None, "zlib-ng archive backend is unavailable")
    def test_zip_default_path_and_deflate_stream_match_the_pinned_reference(self):
        import hashlib
        from random import Random
        import struct
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            original = root / "watched" / "Plain file.txt"
            original.parent.mkdir()
            rng = Random(82503)
            patterns = [rng.randbytes(rng.randint(8, 100)) for _ in range(320)]
            content = b"".join(rng.choice(patterns) for _ in range(6400))
            queued = root / "input"
            queued.write_bytes(content)
            with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(root): str(root)})):
                published, _ = native_book.create_zip(
                    queued, original.name, {}, {"file.original.path": str(original)}, None)
            self.assertEqual(Path(published), original.with_name(original.name + ".zip"))
            with zipfile.ZipFile(published) as archive:
                self.assertEqual(archive.read(original.name), content)
                member = archive.getinfo(original.name)
                archive.fp.seek(member.header_offset + 26)
                filename_length, extra_length = struct.unpack("<HH", archive.fp.read(4))
                archive.fp.seek(filename_length + extra_length, os.SEEK_CUR)
                compressed = archive.fp.read(member.compress_size)
                self.assertEqual(len(compressed), 78349)
                self.assertEqual(hashlib.sha256(compressed).hexdigest(),
                                 "2a9887e6dbd37ae875896993c2dda91583cf1b46123ee6f8dce209cc0f6d1403")

    def test_zip_uses_first_dos_date_for_out_of_range_timestamps(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "input"
            source.write_bytes(b"content")
            model = {"destination_path": str(root), "destination_file": "selected.zip"}
            with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(root): str(root)})):
                for modified in (0, 4382380800):
                    with self.subTest(timestamp=modified):
                        logical, _ = native_book.create_zip(
                            source, "example.txt", model, {}, None,
                            original_metadata=(modified * 1_000_000_000, 0o100640))
                        with zipfile.ZipFile(logical) as archive:
                            self.assertEqual(archive.getinfo("example.txt").date_time, (1980, 1, 1, 0, 0, 0))

    def test_zip_reserves_zip64_headers_when_the_input_requires_them(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "input"
            source.write_bytes(b"content" * 100)
            model = {"destination_path": str(root), "destination_file": "selected.zip"}
            with (patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(root):str(root)})),
                  patch.object(native_book.zipfile, "ZIP64_LIMIT", 128)):
                logical, _ = native_book.create_zip(source, "example.txt", model, {}, None)
            archive = Path(logical)
            self.assertEqual(int.from_bytes(archive.read_bytes()[28:30], "little"), 20)
            with zipfile.ZipFile(archive) as check:
                self.assertEqual(check.read("example.txt"), source.read_bytes())

    def test_zip_folder_entries_use_file_order_and_store_empty_files(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            tree, nest = root / "input", root / "input" / "Nested"
            nest.mkdir(parents=True)
            (tree / "Empty").mkdir()
            (tree / "second.bin").write_bytes(b"second bytes")
            (tree / "zero").touch()
            (tree / "first.txt").write_bytes(b"first bytes")
            (nest / "Naïve Δ.txt").write_bytes(b"unicode")
            for dirname in (f".noctiflux-move-{'a'*64}", f".noctiflux-move-stage-{'b'*32}"):
                private = tree / dirname
                private.mkdir()
                (private / "held.txt").write_bytes(b"move recovery data")
            root_files = [name for name in os.listdir(tree) if (tree / name).is_file()]
            for path in (path for path in tree.rglob("*") if path.is_file()):
                path.chmod(0o640)
                os.utime(path,(946684805,946684805))
            model = {"path": str(tree), "destination_path": str(root), "destination_file": "selected.zip"}
            with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(root):str(root)})):
                filename, _ = native_book.create_zip(root/"queued", "original.txt", model, {}, None)
            with zipfile.ZipFile(filename) as archive:
                self.assertEqual(archive.namelist(), [*root_files, "Nested/Naïve Δ.txt"])
                self.assertEqual(archive.getinfo("zero").compress_type, zipfile.ZIP_STORED)
                self.assertEqual(archive.getinfo("zero").compress_size, 0)
                self.assertEqual(archive.getinfo("Nested/Naïve Δ.txt").flag_bits, 0x802)
                self.assertEqual(archive.getinfo("first.txt").flag_bits, 2)
                self.assertEqual(archive.read("Nested/Naïve Δ.txt"), b"unicode")
                for member in archive.infolist():
                    self.assertEqual(member.date_time, time.localtime(946684804)[:6])
                    self.assertEqual(member.external_attr >> 16, 0o100640)

    def test_unsafe_paths(self):
        for name in ("../sibling","/prefixed","C:/nested"):
            with self.assertRaises(ValueError):
                native_book.asset_name(name)

    def test_move_tracks_the_published_zip_across_renames_and_rejects_a_replacement(self):
        from unittest.mock import patch
        import native_files
        import runner

        for replaced in (False, True):
            with self.subTest(replaced=replaced), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                library, job, destination = (root / name for name in ("library", "job", "published"))
                for folder in (library, job, destination):
                    folder.mkdir()
                source = library / "original.txt"
                source.write_bytes(b"queued content")
                (job / "input").write_bytes(source.read_bytes())
                facts = native_files.provenance(library, source.name, source.stat())
                initial, moved, final = (destination / name for name in ("selected.zip", "moved.zip", "final.zip"))
                moved.write_bytes(b"prior destination")
                steps = {"start": "zip", "nodes": [
                    {"id": "zip", "native": native_book.ZIP, "model": {
                        "destination_path": str(destination), "destination_file": initial.name, "set_working_file": True,
                    }, "ports": {"1": "move"}},
                    {"id": "move", "native": native_files.MOVE, "model": {
                        "destination_path": str(destination), "destination_file": moved.name, "input_file": str(initial),
                    }, "ports": {"1": "again"}},
                    {"id": "again", "native": native_files.MOVE, "model": {
                        "destination_path": str(destination), "destination_file": final.name,
                    }, "ports": {"1": None}},
                ]}
                initial_inode = None

                def observe(part, label):
                    nonlocal initial_inode
                    if part == "move":
                        initial_inode = initial.stat().st_ino
                        if replaced:
                            substitute = destination / "operator-file"
                            substitute.write_bytes(b"operator replacement")
                            substitute.replace(initial)

                mappings = {str(folder): str(folder) for folder in (library, destination)}
                with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps(mappings)):
                    if replaced:
                        with self.assertRaisesRegex(ValueError, "Source identity changed"):
                            runner.run_with_outcome(steps, source.name, job, str(source), observe, provenance=facts)
                        self.assertEqual(initial.read_bytes(), b"operator replacement")
                        self.assertEqual(moved.read_bytes(), b"prior destination")
                    else:
                        outcome = runner.run_with_outcome(steps, source.name, job, str(source), observe, provenance=facts)
                        self.assertEqual(outcome.name, final.name)
                        self.assertEqual(list(destination.iterdir()), [final])
                        self.assertEqual(final.stat().st_ino, initial_inode)
                        self.assertEqual((job / "output").read_bytes(), final.read_bytes())
                self.assertEqual(source.read_bytes(), b"queued content")

    def test_published_move_falls_back_across_mounts_and_restores_the_source_on_failure(self):
        import errno
        from unittest.mock import patch
        import native_files

        for error in (errno.EXDEV, errno.EACCES):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp).resolve()
                source, destination = directory / "working.zip", directory / "moved.zip"
                source.write_bytes(b"working archive")
                destination.write_bytes(b"prior destination")
                real_replace = os.replace

                def replace(name, target, **kwargs):
                    if name == "claimed":
                        raise OSError(error, os.strerror(error))
                    return real_replace(name, target, **kwargs)

                expected = native_files.signature(source.stat())
                with native_files.directory_fd(directory) as fd, patch.object(native_files.os, "replace", replace):
                    if error == errno.EXDEV:
                        installed = native_files.move_published(fd, source.name, expected, fd, destination.name, None, None)
                        self.assertEqual(installed, native_files.signature(destination.stat()))
                        self.assertEqual(destination.read_bytes(), b"working archive")
                        self.assertEqual(list(directory.iterdir()), [destination])
                    else:
                        with self.assertRaises(PermissionError):
                            native_files.move_published(fd, source.name, expected, fd, destination.name, None, None)
                        self.assertEqual(source.read_bytes(), b"working archive")
                        self.assertEqual(destination.read_bytes(), b"prior destination")
                        self.assertCountEqual(directory.iterdir(), [source, destination])

    def test_published_move_resumes_after_process_exit_and_protects_a_changed_destination(self):
        import sys
        import native_files

        child = r"""
import errno
import os
import sys
from pathlib import Path
import native_files

source, target, phase = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
replace, rename, unlink = os.replace, os.rename, os.unlink

def interrupt_replace(name, new_name, **kwargs):
    if name == "claimed" and new_name == target.name:
        raise OSError(errno.EXDEV, "fixture mount boundary")
    if name == "payload" and phase == "staged":
        os._exit(91)
    replace(name, new_name, **kwargs)
    if name == "payload" and phase == "published":
        os._exit(91)

def interrupt_rename(name, new_name, **kwargs):
    if new_name == "claimed" and phase == "intent":
        os._exit(91)
    rename(name, new_name, **kwargs)
    if new_name == "claimed" and phase == "claimed":
        os._exit(91)

def interrupt_unlink(name, **kwargs):
    unlink(name, **kwargs)
    if name == "claimed" and phase == "removed":
        os._exit(91)

def interrupt_copy(source, target, size):
    target.write(source.read(4))
    target.flush()
    os._exit(91)

os.replace, os.rename, os.unlink = interrupt_replace, interrupt_rename, interrupt_unlink
if phase == "copying":
    native_files.shutil.copyfileobj = interrupt_copy
with native_files.directory_fd(source.parent) as parent, native_files.directory_fd(target.parent) as destination:
    native_files.move_published(parent, source.name, native_files.signature(source.stat()),
                               destination, target.name, None, None)
"""

        for phase, changed, recreated in (("intent", False, True), ("claimed", False, False),
                                           ("copying", False, False), ("staged", False, False),
                                           ("published", False, False), ("removed", False, False),
                                           ("staged", True, False), ("published", True, False),
                                           ("published", False, True)):
            with self.subTest(phase=phase, changed=changed, recreated=recreated), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                out = root / "published"
                out.mkdir()
                source, target = root / "working.zip", out / "moved.zip"
                source.write_bytes(b"verified archive")
                target.write_bytes(b"previous destination")
                expected = native_files.signature(source.stat())
                run = subprocess.run([sys.executable, "-c", child, str(source), str(target), phase],
                                     cwd=Path(__file__).resolve().parent, timeout=10)
                self.assertEqual(run.returncode, 91)
                self.assertEqual(source.exists(), phase == "intent")
                if changed:
                    operator = root / "operator"
                    operator.write_bytes(b"operator replacement")
                    operator.replace(target)
                if recreated:
                    fresh = root / "regenerated.zip"
                    fresh.write_bytes(b"verified archive")
                    fresh.replace(source)
                    expected = native_files.signature(source.stat())
                with native_files.directory_fd(root) as parent, native_files.directory_fd(out) as dest:
                    if changed:
                        with self.assertRaisesRegex(ValueError, "Destination changed"):
                            native_files.move_published(parent, source.name, expected, dest, target.name, None, None)
                        self.assertEqual(target.read_bytes(), b"operator replacement")
                        # The source goes back under its own name, unless a new file has taken it.
                        held = list(root.glob(".noctiflux-move-*/claimed"))
                        self.assertEqual(len(held), int(recreated))
                        self.assertEqual((held or [source])[0].read_bytes(), b"verified archive")
                    else:
                        installed = native_files.move_published(parent, source.name, expected, dest, target.name, None, None)
                        self.assertEqual(installed, native_files.signature(target.stat()))
                        self.assertEqual(target.read_bytes(), b"verified archive")
                        self.assertEqual(list(root.iterdir()), [out])
                        self.assertEqual(list(out.iterdir()), [target])

    def test_comic_options_control_same_format_branching(self):
        from native_convert import prepare
        for fields,expected in [
            ({},2), ({"delete_non_page_images":True},2), ({"max_width":320},2),
            ({"ensure_top_directory":True},1), ({"codec":"webp"},1),
        ]:
            with self.subTest(fields=fields):
                port,_ = prepare(native_book.COMIC,{"format":"cbz",**fields},None,"issue.CBZ",{})
                self.assertEqual(port,expected)

    def test_comic_pruning_requires_two_trailing_digits_and_less_than_ten_percent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root/"source.cb7", root/"output.cbz"
            for valid in (9,10):
                with self.subTest(valid=valid):
                    with zipfile.ZipFile(source,"w") as archive:
                        for index in range(10,10+valid):
                            archive.writestr(f"pages/page-{index}.png",b"numbered page")
                        archive.writestr("pages/page-1.png",b"one-digit page")
                    native_book.comic(source,destination,source.name,"cbz",delete_non_pages=True)
                    with zipfile.ZipFile(destination) as archive:
                        self.assertEqual("pages/page-1.png" in archive.namelist(),valid==9)

    def test_comic_pdf_selects_pages_by_extension_and_sorts_by_basename(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root/"comic.cbz", root/"comic.pdf"
            with zipfile.ZipFile(source,"w") as archive:
                for name in ("a/page-2.png", "b/page-10.jpe", "z/page-1.WEBP", "z/page-0.gif", "notes.txt"):
                    archive.writestr(name,b"synthetic page")

            def write(pages, destination, *args):
                self.assertEqual([name for name,_ in pages],["page-1.WEBP","page-10.jpe","page-2.png"])
                destination.write_bytes(b"%PDF")

            with patch("native_book.pdf_from_pages",side_effect=write) as pdf:
                native_book.comic(source,output,source.name,"pdf")
            pdf.assert_called_once()
            self.assertEqual(output.read_bytes(),b"%PDF")

    def test_configured_pdf_renderer_uses_numbered_300_dpi_pages(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "story.pdf"
            def run(args, **options):
                if args[0] == "identify":
                    self.assertEqual(args, ["identify", str(source)])
                    return b"first page\nsecond page\n"
                output = Path(args[-1])
                index = int(output.stem.split("-")[1])
                self.assertEqual(args, ["convert", "-density", "300", f"{source}[{index}]",
                                        "-quality", "100", str(output)])
                output.write_bytes(b"raster")
                return b""

            with patch("native_book.checked", side_effect=run) as renderer:
                assets = native_book.pdf_page_assets(source, root, ("convert", "identify"))
            self.assertEqual([name for name, _ in assets], ["output-0000.png", "output-0001.png"])
            self.assertEqual(renderer.call_count, 3)

            # A successful first conversion must not become a partial archive when the next fails.
            with patch("native_book.checked", side_effect=[b"page 1\npage 2\n", b"", ValueError("Bad page")]):
                self.assertEqual(native_book.pdf_page_assets(source, root, ("convert", "identify")), [])

    def test_comic_info_formats_volume_issue_and_tags_like_reference(self):
        xml, name = native_book.comic_metadata(
            r"comics\Publisher\Series (2018)\Specials\Alternate - #-3 - La nuit & l'été [art] [rare].cbz", 3)
        self.assertEqual(name, "Series (2018) - #-03 - La nuit & l'été (art) (rare).cbz")
        self.assertEqual(xml, (
            '\ufeff<?xml version="1.0" encoding="utf-8"?>\n'
            '<ComicInfo xmlns="http://www.w3.org/2001/XMLSchema">\n'
            "  <Title>La nuit &amp; l'été</Title>\n"
            "  <Series>Series (2018)</Series>\n"
            "  <Number>-3</Number>\n"
            "  <Volume>2018</Volume>\n"
            "  <Tags>art,rare</Tags>\n"
            "</ComicInfo>"
        ).encode("utf-8"))
        _, annual = native_book.comic_metadata("/comics/Series/Alternate - Annual '39.cbz", 3)
        self.assertEqual(annual, "Series - Annual 2039.cbz")
        _, unrenamed = native_book.comic_metadata("/comics/Series (2018)/Plain.cbz", 3)
        self.assertIsNone(unrenamed)

    def test_comic_info_distinguishes_existing_root_and_nested_metadata(self):
        from native_convert import prepare

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "Alternate - #5 - Dawn.cbz"
            output = root / "output.cbz"
            original = b"<ComicInfo><Title>Keep original XML</Title></ComicInfo>"
            context = {"file.original.path": f"/library/Series/{source.name}"}
            for member in ("COMICINFO.xml", "nested/ComicInfo.xml"):
                with self.subTest(member=member):
                    with zipfile.ZipFile(source, "w") as archive:
                        archive.writestr(member, original)
                        archive.writestr("art/page.jpg", b"page bytes")
                    port, operation = prepare(native_book.COMIC_INFO, {}, source, source.name, context)
                    existing = "/" not in member
                    self.assertEqual(port, 2 if existing else 1)
                    if existing:
                        self.assertIsNone(operation)
                    port, operation = prepare(native_book.COMIC_INFO, {"rename_file":True}, source, source.name, context)
                    self.assertEqual(port, 1)
                    self.assertEqual(apply(operation, source, output, source.name), "Series - #5 - Dawn.cbz")
                    if existing:
                        self.assertEqual(output.read_bytes(), source.read_bytes())
                    with zipfile.ZipFile(output) as archive:
                        self.assertEqual(archive.read(member), original)
                        self.assertEqual(archive.read("art/page.jpg"), b"page bytes")
                        self.assertEqual("comicinfo.xml" in archive.namelist(), not existing)

    @unittest.skipUnless(os.environ.get("NOCTIFLUX_REFERENCE_DB"),"Requires original seeded fixture database")
    def test_five_real_seeds(self):
        with closing(sqlite3.connect(Path(os.environ["NOCTIFLUX_REFERENCE_DB"]).as_uri()+"?mode=ro",uri=True)) as db:
            rows=db.execute("select Name,Uid,Data from DbObject where Type='Noctiflux.Shared.Models.Flow' and (Name like 'Convert Comic to %' or Name like 'Convert eBook to %')").fetchall()
        flows={}
        for name,uid,data in rows:
            doc={**json.loads(data),"Name":name,"Uid":uid}
            steps=interchange.from_native(doc)["steps"]
            self.assertFalse(graph.is_native_draft(steps),name)
            self.assertEqual(steps["blueprint"],doc)
            flows[name]=steps
        self.assertEqual(len(flows),5)
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            def execute(flow,source):
                name=source.name
                working=source
                for i,op in enumerate(graph.iterate(flows[flow],lambda:name,lambda:working,
                                         library_context={"LibraryOutput":{"ReplaceOriginal":True}})):
                    dest=root/(flow+str(i))
                    name=apply(op,working,dest,name)
                    working=dest
                if working!=source:
                    dest=root/name
                    working.replace(dest)
                    return dest
                return source
            with tarfile.open(root/"book.gz","w:gz") as archive:
                for num,color in [(10,"blue"),(2,"red")]:
                    img=root/f"page-{num}.png"
                    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",f"color={color}:size=64x48",
                                    "-vf","setsar=0","-frames:v","1",str(img)],check=True)
                    archive.add(img,"pages/"+img.name)
            cbz=execute("Convert Comic to CBZ",root/"book.gz")
            with zipfile.ZipFile(cbz) as z:
                self.assertEqual(z.namelist(),["pages/page-2.png","pages/page-10.png"])
                self.assertEqual(z.read(z.namelist()[0]),(root/"page-2.png").read_bytes())
            pdf=execute("Convert Comic to PDF",cbz)
            info=subprocess.check_output(["pdfinfo",pdf]).decode()
            self.assertRegex(info,r"Pages:\s+2")
            self.assertEqual(execute("Convert Comic to PDF",pdf),pdf)
            rerendered=execute("Convert Comic to CBZ",pdf)
            with zipfile.ZipFile(rerendered) as z:
                pages=z.namelist()
                self.assertEqual(len(pages),2)
                # Comic PDF assembly orders by basename, so page-10 precedes page-2.
                for page,channel in zip(pages,[2,0]):
                    rgb=subprocess.check_output(["ffmpeg","-v","error","-i","pipe:0","-vf","scale=1:1","-pix_fmt","rgb24","-f","rawvideo","pipe:1"],input=z.read(page))
                    self.assertGreater(rgb[channel],240)
            src=root/"novel.epub"
            with zipfile.ZipFile(src,"w") as z:
                z.writestr("mimetype","application/epub+zip")
                z.writestr("META-INF/container.xml",'<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
                z.writestr("book.opf",'<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Test Book</dc:title><dc:creator>Author</dc:creator><dc:identifier id="uid">urn:test:123</dc:identifier><dc:language>en</dc:language></metadata><manifest><item id="c" media-type="application/xhtml+xml" href="chapter.xhtml"/></manifest><spine><itemref idref="c"/></spine></package>')
                z.writestr("chapter.xhtml",'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Chapter</title></head><body><p>Conversion marker text</p></body></html>')
            mobi=execute("Convert eBook to MOBI",src)
            self.assertEqual(mobi.read_bytes()[60:68],b"BOOKMOBI")
            pdf=execute("Convert eBook to PDF",src)
            self.assertRegex(subprocess.check_output(["pdfinfo",pdf]).decode(),r"Pages:\s+[1-9]")
            epub=execute("Convert eBook to EPUB",mobi)
            with zipfile.ZipFile(epub) as z:
                self.assertTrue(any(b"Conversion marker text" in z.read(n) for n in z.namelist() if n.endswith((".html",".xhtml"))))


if __name__=="__main__":
    unittest.main()
