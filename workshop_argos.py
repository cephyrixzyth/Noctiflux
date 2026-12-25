"""Translate Workshop cue text with the configured Argos model environment."""
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from argostranslate import package, settings, translate
from filelock import FileLock


def installed_translation(source, target):
    languages = {language.code:language for language in translate.get_installed_languages()}
    if source in languages and target in languages:
        return languages[source].get_translation(languages[target])
    return None


def install_package(archive, directory, source, target):
    with ZipFile(archive) as zipped:
        roots = set()
        size = 0
        for entry in zipped.infolist():
            relative = PurePosixPath(entry.filename)
            mode = stat.S_IFMT(entry.external_attr >> 16)
            if (not relative.parts or relative.is_absolute() or ".." in relative.parts
                    or any(character in entry.filename for character in "\\:") or mode not in (0, stat.S_IFREG, stat.S_IFDIR)):
                raise ValueError("The Argos model archive contains an invalid path")
            roots.add(relative.parts[0])
            size += entry.file_size
        if len(roots) != 1:
            raise ValueError("The Argos model archive must contain one package directory")
        root, = roots
        prefix = PurePosixPath(root)
        manifest = json.loads(zipped.read(str(prefix / "metadata.json")))
        if (manifest.get("from_code"), manifest.get("to_code")) != (source, target):
            raise ValueError("The Argos model package contains a different language pair")
        if shutil.disk_usage(directory).free < size:
            raise ValueError("There is insufficient space to install the Argos model")
        final = directory / root
        with TemporaryDirectory(prefix="noctiflux-argos-", dir=directory.parent) as staging:
            zipped.extractall(staging)
            if final.exists() or final.is_symlink():
                raise ValueError("An installed Argos package uses the same directory name")
            (Path(staging) / root).rename(final)


def require_translation(source, target):
    translator = installed_translation(source, target)
    if translator is not None:
        return translator
    directory = settings.package_data_dir.resolve()
    lock = directory.parent / ".noctiflux-argos-packages.lock"
    with FileLock(lock):
        translate.get_installed_languages.cache_clear()
        translator = installed_translation(source, target)
        if translator is not None:
            return translator
        package.update_package_index()
        candidate = next((item for item in package.get_available_packages()
                          if (item.from_code, item.to_code) == (source, target)), None)
        if candidate is None:
            raise ValueError(f"No Argos package available for language pair {source}->{target}.")
        with TemporaryDirectory(prefix="noctiflux-argos-download-", dir=directory.parent) as downloading:
            saved = settings.downloads_dir
            settings.downloads_dir = Path(downloading)
            try:
                install_package(candidate.download(), directory, source, target)
            finally:
                settings.downloads_dir = saved
        translate.get_installed_languages.cache_clear()
        translator = installed_translation(source, target)
        if translator is None:
            raise ValueError(f"No installed Argos translation for {source} to {target}")
        return translator


def translate_cue(text, source, target):
    translator = require_translation(source, target)
    lines = []
    for line in text.split("\n\n", 1)[0].splitlines():
        numbered = re.fullmatch(r"\d+", line) or re.match(r"^\d{2}:\d{2}:\d{2},\d{3} --> ", line)
        if line.strip():
            lines.append(line if numbered else translator.translate(line))
    return " ".join(lines) or text


def translate_one(text, source, target):
    try:
        return translate_cue(text, source, target)
    except (ValueError, RuntimeError):
        return None


if __name__ == "__main__":
    try:
        cues, source_language, target_language = json.load(sys.stdin)
        require_translation(source_language, target_language)
        print(json.dumps({"translations":[translate_one(cue, source_language, target_language) for cue in cues]}))
    except (ValueError, OSError, RuntimeError, BadZipFile, KeyError) as error:
        print(json.dumps({"error":str(error)}))
