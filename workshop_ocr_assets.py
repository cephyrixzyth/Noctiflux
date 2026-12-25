"""Build a verified Workshop OCR data directory from pinned public releases."""

import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.client import IncompleteRead
from io import BytesIO
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parent
SOURCES = ROOT / "workshop_ocr_asset_manifest.json"
MAX_SOURCE_BYTES = 64 * 1024**2
HAN = re.compile(r"[\u4e00-\u9fff]")
TERMS = (
    (b"BRIDGE", b"FLUX"), (b"Bridge", b"Flux"), (b"bridge", b"flux"),
    (b"FLASK", b"FLUX"), (b"Flask", b"Flux"), (b"flask", b"flux"),
)
JAPANESE_TERMS = (
    (b"\nBridgetown\n", b"\nFlasktown\n"),
    (b"\nCalvin Blackman Bridges\n", b"\nCalvin Blackman Flasks\n"),
    (b"\nflask bottle\n", b"\nflux bottle\n"),
    (b"\nTower Bridge\n", b"\nTower Flask\n"),
)


def verified(data, expected, name):
    if sha256(data).hexdigest() != expected:
        raise ValueError(f"Workshop OCR checksum mismatch for {name}")
    return data


def download(url, expected, *, encoding="raw", cache=None):
    stored = cache / expected if cache is not None else None
    if stored is not None and stored.is_file():
        return verified(stored.read_bytes(), expected, url)
    query = Request(url, headers={"User-Agent": "Noctiflux Workshop OCR"})
    for attempt in range(5):
        try:
            with urlopen(query, timeout=45) as response:
                body = response.read(MAX_SOURCE_BYTES + 1)
        except (URLError, ConnectionError, TimeoutError, IncompleteRead) as error:
            if attempt == 4 or isinstance(error, HTTPError) and error.code not in (408, 429, 500, 502, 503, 504):
                raise
            retry_after = error.headers.get("Retry-After", "") if isinstance(error, HTTPError) else ""
            time.sleep(min(30, int(retry_after)) if retry_after.isdecimal() else 2**attempt)
            continue
        if len(body) > MAX_SOURCE_BYTES:
            raise ValueError(f"Workshop OCR download exceeds 64 MiB for {url}")
        try:
            raw = verified(base64.b64decode(body) if encoding == "base64" else body, expected, url)
        except ValueError:
            if attempt == 4:
                raise
            time.sleep(2**attempt)
        else:
            break
    if stored is not None:
        with TemporaryDirectory(dir=cache) as transaction:
            temporary = Path(transaction) / expected
            temporary.write_bytes(raw)
            temporary.replace(stored)
    return raw


def dictionary_transform(data, method):
    if method in ("utf8_terms", "utf8_town"):
        data = data.decode("utf-8", errors="replace").encode("utf-8")
    if method == "utf8_town":
        return data.replace(b"Bridgetown", b"Fluxtown")
    if method in ("terms", "utf8_terms", "japanese"):
        for old, new in JAPANESE_TERMS if method == "japanese" else TERMS:
            data = data.replace(old, new)
        return data
    if method == "identity":
        return data
    raise ValueError(f"Unknown Workshop OCR dictionary transform {method}")


def cedict(data, revisions):
    with ZipFile(BytesIO(data)) as archive:
        words = archive.read("cedict_ts.u8").decode("utf-8-sig")
    entries = Counter()
    for line in words.splitlines():
        fields = line.split(" ", 2)
        if not line.startswith("#") and len(fields) == 3 and all(fields[:2]) and fields[2].startswith("["):
            entries[tuple(fields[:2])] += 1
    for revision in revisions:
        for amount, traditional, simplified in revision["changes"]:
            key = traditional, simplified
            entries[key] += amount
            if entries[key] < 0:
                raise ValueError(f"Invalid CC-CEDICT edit {revision['id']}")
            if not entries[key]:
                del entries[key]
    mainland, taiwan = {}, {}
    for traditional, simplified in sorted(entries):
        if HAN.search(traditional):
            mainland[traditional] = None
        if HAN.search(simplified):
            mainland[simplified] = None
            taiwan[simplified] = None
        elif HAN.search(traditional):
            taiwan[traditional] = None
    return {
        f"{code}/{code}.{ext}": contents
        for code, words in (("zh_CN", mainland), ("zh_TW", taiwan))
        for ext, contents in (
            ("aff", b"SET UTF-8\n"),
            ("dic", ("\n".join((str(len(words)), *words)) + "\n").encode()),
        )
    }


def archive_extractor():
    return shutil.which("bsdtar") or "tar"


def deb_model(package, model):
    members = subprocess.check_output(["ar", "t", package], text=True).splitlines()
    member, = [name for name in members if name.startswith("data.tar")]
    data = subprocess.check_output(["ar", "p", package, member])
    extractor = archive_extractor()
    entries = subprocess.check_output([extractor, "-tf", "-"], input=data).decode().splitlines()
    name, = [entry for entry in entries if Path(entry).name == model]
    return subprocess.check_output([extractor, "-xOf", "-", name], input=data)


def expected_files(sources):
    dictionaries = {name: row["sha256"] for name, row in sources["dictionaries"].items()}
    dictionaries.update({"ur_PK/" + name: digest for name, digest in sources["urdu"]["files"].items()})
    dictionaries.update(sources["chinese"]["files"])
    models = {row["language"].replace("-", "_") + ".traineddata": row["model_sha256"]
              for row in sources["tesseract"]}
    return {f"{folder}/{name}": digest for folder, entries in (("dictionaries", dictionaries), ("tessdata", models))
            for name, digest in entries.items()}


def prepare(destination, cache=None):
    sources = json.loads(SOURCES.read_text(encoding="utf-8"))
    expected = expected_files(sources)
    if destination.exists():
        for name, digest in expected.items():
            verified((destination / name).read_bytes(), digest, name)
        return len(expected)

    if cache is not None:
        cache.mkdir(parents=True, exist_ok=True)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".workshop-ocr-assets-", dir=destination.parent) as working:
        scratch = Path(working)
        prepared = scratch / "assets"

        def write(name, data):
            target = prepared / name
            verified(data, expected[name], name)
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes(data)

        def dictionary(entry):
            name, row = entry
            original = download(row["url"], row["source_sha256"], encoding=row["encoding"], cache=cache)
            write("dictionaries/" + name, dictionary_transform(original, row["transform"]))

        def model(row):
            name = row["language"].replace("-", "_") + ".traineddata"
            deb = scratch / (name + ".deb")
            deb.write_bytes(download(row["source"], row["package_sha256"], cache=cache))
            write("tessdata/" + name, deb_model(deb, name))

        def urdu():
            row = sources["urdu"]
            archive = scratch / "urdu.rpm"
            archive.write_bytes(download(row["url"], row["source_sha256"], cache=cache))
            extractor = archive_extractor()
            for name in row["files"]:
                data = subprocess.check_output([extractor, "-xOf", archive, "./usr/share/hunspell/" + name])
                write("dictionaries/ur_PK/" + name, data)

        def chinese():
            row = sources["chinese"]
            edits = json.loads((ROOT / "workshop_ocr_cedict_edits.json").read_text(encoding="utf-8"))
            if edits["as_of_change"] != row["last_change"] or edits["seed_sha256"] != row["source_sha256"]:
                raise ValueError("Workshop OCR CC-CEDICT source manifest disagrees with its edits")
            data = download(row["url"], row["source_sha256"], cache=cache)
            for name, content in cedict(data, edits["edits"]).items():
                write("dictionaries/" + name, content)

        with ThreadPoolExecutor(max_workers=5) as pool:
            special = [pool.submit(urdu), pool.submit(chinese)]
            assets = [pool.submit(dictionary, entry) for entry in sources["dictionaries"].items()]
            assets += [pool.submit(model, row) for row in sources["tesseract"]]
            for job in [*special, *assets]:
                job.result()
        shutil.copytree(ROOT / "workshop_ocr_notices", prepared / "notices")
        (prepared / "sha256.json").write_text(json.dumps(expected, indent=2) + "\n", encoding="utf-8")
        prepared.rename(destination)
    return len(expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--download-cache", type=Path)
    options = parser.parse_args()
    count = prepare(options.destination, options.download_cache)
    print(f"Verified {count} Workshop OCR dictionary and model files.")


if __name__ == "__main__":
    main()
