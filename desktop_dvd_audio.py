"""Audio output editor used by the DVD export dialog."""

from tkinter import simpledialog, ttk

import dvd_audio


def source_label(index, source):
    detail = " · ".join(value for value in
                        (source.language, source.codec, f"{source.channels} channels", source.purpose) if value)
    return f"Track {index + 1} · {detail}"


class AudioEditor(simpledialog.Dialog):
    def __init__(self, parent, tracks, container, item=None):
        self.tracks = tracks
        self.container = container
        self.item = item or dvd_audio.Output(tracks[0].stream_id, "aac")
        super().__init__(parent, "Edit audio output" if item else "Add audio output")

    def body(self, frame):
        frame.columnconfigure(1, weight=1)
        self.fields = {}
        choices = dvd_audio.codecs(self.container)
        selected = self.item.codec if self.item.codec in choices else choices[1]
        layout = next((name for name, value in dvd_audio.LAYOUTS.items() if value == self.item.layout), "Stereo")
        labels = [source_label(index, track) for index, track in enumerate(self.tracks)]
        for row, (key, label, values, value) in enumerate((
                ("source", "Source", labels, ""),
                ("codec", "Codec", choices, selected),
                ("layout", "Channels", dvd_audio.layouts(selected), layout),
                ("bitrate", "kbps per channel", dvd_audio.BITRATES, self.item.bitrate),
                ("rate", "Sample rate", ("Same as source", *dvd_audio.RATES),
                 self.item.rate or "Same as source"))):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=3)
            field = ttk.Combobox(frame, values=values, state="readonly", width=37)
            field.set(value)
            field.grid(row=row, column=1, sticky="ew", pady=3)
            self.fields[key] = field
        self.fields["source"].current(next(i for i, track in enumerate(self.tracks) if track.stream_id == self.item.stream_id))
        self.fields["codec"].bind("<<ComboboxSelected>>", self.codec_changed)
        self.codec_changed()
        return self.fields["source"]

    def codec_changed(self, event=None):
        codec = self.fields["codec"].get()
        layouts = dvd_audio.layouts(codec)
        self.fields["layout"].configure(values=layouts)
        if self.fields["layout"].get() not in layouts:
            self.fields["layout"].set(layouts[-1])
        for field in ("layout", "bitrate", "rate"):
            disabled = codec == "copy" or (field == "bitrate" and codec == "flac")
            self.fields[field].configure(state="disabled" if disabled else "readonly")

    def apply(self):
        source = self.tracks[self.fields["source"].current()]
        rate = self.fields["rate"].get()
        self.result = dvd_audio.Output(
            source.stream_id, self.fields["codec"].get(),
            dvd_audio.LAYOUTS[self.fields["layout"].get()],
            int(self.fields["bitrate"].get()), 0 if rate == "Same as source" else int(rate),
        )
