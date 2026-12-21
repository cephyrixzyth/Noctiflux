"""Prepare a DVD title for conversion through the Noctiflux server."""

from pathlib import Path
from tempfile import TemporaryDirectory

import batch
import dvd_export
import dvd_metadata
from local_formulas import capture_media_job


def convert(disc, title, destination, video, server, *, match=None, audio=None, subtitles=None,
            client=None, server_folder=None, server_path="", cancelled=None, on_job=None, nfo=b"", audio_outputs=None,
            on_progress=None, local_progress=None, report_overall=False):
    with TemporaryDirectory(prefix="noctiflux-dvd-upload-") as work:
        name = dvd_metadata.title_filename(disc, title, match)
        with capture_media_job(None, cancelled, local_progress):
            source = dvd_export.export(disc, title, Path(work), "mkv", audio, subtitles, name=name,
                                       audio_outputs=audio_outputs)

        result = {}

        def record(path, state, **details):
            if state == "Completed":
                result.update(details)
            if on_job:
                on_job(path, state, **details)

        should_cancel = None if cancelled is None else lambda path, key: cancelled()
        try:
            keys = batch.run(server, None, [source], Path(destination), lambda message: None, client=client,
                             video=video, server_folder=server_folder, server_path=server_path,
                             cancelled=should_cancel, on_job=record, nfo=nfo,
                             on_progress=on_progress, report_fps=on_progress is not None,
                             report_overall=report_overall)
            if keys:
                batch.collect(server, [(key, source, None) for key in keys], lambda message: None,
                              client, on_job=record, cancelled=should_cancel, cancel_pending=True,
                              on_progress=on_progress, report_fps=on_progress is not None,
                              report_overall=report_overall)
        except SystemExit as error:
            raise ValueError(str(error)) from None
        if not result and cancelled and cancelled():
            raise ValueError("DVD conversion was canceled.")
        return result
