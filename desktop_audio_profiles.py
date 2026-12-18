"""Editors for the ordered audio profiles in a local desktop video formula."""

import math
import tkinter as tk
from tkinter import simpledialog, ttk
from uuid import uuid4


CODECS = ("copy", "aac", "ac3", "eac3", "dts", "flac", "opus", "mp3", "ogg", "wav")
LAYOUTS = ("0", "1", "2", "2.1", "3", "4", "5.1", "6.1", "7.1")
SAMPLE_RATES = ("0", "22050", "32000", "44100", "48000", "88200", "96000", "192000")


def language_codes(text):
    return [code.strip() for code in text.split(",") if code.strip()]


class AudioProfileDialog(simpledialog.Dialog):
    def __init__(self, parent, settings):
        self.settings = settings
        super().__init__(parent, "Audio profile")

    def body(self, frame):
        frame.columnconfigure(1, weight=1)
        self.values = {}
        self.encoding_fields = []
        rows = (
            ("Languages", "Languages (blank = any)", ", ".join(self.settings.get("Languages") or []), None),
            ("Codec", "Audio codec", self.settings.get("Codec") or "aac", CODECS),
            ("ChannelLayout", "Channel layout (0 = source)", self.settings.get("ChannelLayout", 0), LAYOUTS),
            ("BitratePerChannel", "Bitrate per channel (kbps)", self.settings.get("BitratePerChannel", 0), None),
            ("SampleRate", "Sample rate (0 = source)", self.settings.get("SampleRate", 0), SAMPLE_RATES),
        )
        for row, (key, label, initial, choices) in enumerate(rows):
            variable = self.values[key] = tk.StringVar(frame, initial)
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w")
            if choices:
                allowed = tuple(dict.fromkeys((*choices, variable.get())))
                field = ttk.Combobox(frame, textvariable=variable, values=allowed, state="readonly", width=20)
            else:
                field = ttk.Entry(frame, textvariable=variable, width=22)
            field.grid(row=row, column=1, sticky="ew")
            if row >= 2:
                self.encoding_fields.append((field, "readonly" if choices else "normal"))
        self.error = tk.StringVar(frame)
        ttk.Label(frame, textvariable=self.error, wraplength=330).grid(row=len(rows), column=0, columnspan=2)
        self.values["Codec"].trace_add("write", self.refresh_codec)
        self.refresh_codec()

    def refresh_codec(self, *_):
        copying = self.values["Codec"].get().casefold() == "copy"
        for field, enabled_state in self.encoding_fields:
            field.configure(state="disabled" if copying else enabled_state)

    def validate(self):
        codec = self.values["Codec"].get()
        try:
            if codec.casefold() == "copy":
                layout = bitrate = sample_rate = 0
            else:
                layout = float(self.values["ChannelLayout"].get())
                bitrate = int(self.values["BitratePerChannel"].get())
                sample_rate = int(self.values["SampleRate"].get())
            if not math.isfinite(layout) or min(layout, bitrate, sample_rate) < 0:
                raise ValueError
        except ValueError:
            self.error.set("Enter a valid channel layout, bitrate and sample rate.")
            return False
        self.updated = {
            **self.settings, "Languages": language_codes(self.values["Languages"].get()),
            "Codec": codec, "ChannelLayout": layout, "BitratePerChannel": bitrate, "SampleRate": sample_rate,
        }
        if not self.updated.get("Id"):
            self.updated["Id"] = str(uuid4())
        return True

    def apply(self):
        self.result = self.updated


class AudioProfilesDialog(simpledialog.Dialog):
    def __init__(self, parent, profiles):
        self.profiles = list(profiles)
        super().__init__(parent, "Local audio profiles")

    def body(self, frame):
        frame.columnconfigure(0, weight=1)
        self.table = ttk.Treeview(frame, columns=("language", "codec", "channels", "bitrate", "rate"),
                                  show="headings", selectmode="browse", height=5)
        for key, title, width in (("language", "Languages", 120), ("codec", "Codec", 80),
                                  ("channels", "Layout", 65), ("bitrate", "kbps/ch", 75),
                                  ("rate", "Rate (Hz)", 80)):
            self.table.heading(key, text=title)
            self.table.column(key, width=width, minwidth=55)
        self.table.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.grid(row=0, column=1, sticky="ns")
        actions = ttk.Frame(frame)
        actions.grid(row=1, column=0, sticky="w", pady=(6, 0))
        for label, command in (("Add", self.add), ("Edit", self.edit), ("Remove", self.remove),
                               ("Move up", lambda: self.move(-1)), ("Move down", lambda: self.move(1))):
            ttk.Button(actions, text=label, command=command).pack(side="left")
        self.table.bind("<Double-1>", lambda event: self.edit())
        self.refresh()
        return self.table

    def refresh(self, select=None):
        self.table.delete(*self.table.get_children())
        for index, profile in enumerate(self.profiles):
            languages = ", ".join(profile.get("Languages") or []) or "Any language"
            self.table.insert("", "end", iid=str(index),
                              values=(languages, profile.get("Codec") or "aac",
                                      profile.get("ChannelLayout") or "Source",
                                      profile.get("BitratePerChannel") or "Automatic",
                                      profile.get("SampleRate") or "Source"))
        if select is not None and 0 <= select < len(self.profiles):
            self.table.selection_set(str(select))
            self.table.see(str(select))

    def selected(self):
        items = self.table.selection()
        return int(items[0]) if items else None

    def add(self):
        result = AudioProfileDialog(self, {"Codec": "aac", "ChannelLayout": 2, "BitratePerChannel": 96}).result
        if result is not None:
            self.profiles.append(result)
            self.refresh(len(self.profiles) - 1)

    def edit(self):
        index = self.selected()
        if index is not None:
            result = AudioProfileDialog(self, self.profiles[index]).result
            if result is not None:
                self.profiles[index] = result
                self.refresh(index)

    def remove(self):
        index = self.selected()
        if index is not None:
            self.profiles.pop(index)
            self.refresh(min(index, len(self.profiles) - 1))

    def move(self, direction):
        index = self.selected()
        if index is not None and 0 <= index + direction < len(self.profiles):
            target = index + direction
            self.profiles.insert(target, self.profiles.pop(index))
            self.refresh(target)

    def apply(self):
        self.result = self.profiles
