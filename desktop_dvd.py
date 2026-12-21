"""Desktop viewer for an opened DVD's titles and chapter information."""

from dataclasses import asdict, dataclass
import math
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import sqlite3
from threading import Event, Thread
from time import monotonic
import tkinter as tk
from tkinter import filedialog, ttk

import dvd_audio
import dvd_export
import dvd_image_save
import dvd_metadata
import dvd_nfo
import dvd_remote
from desktop_dvd_audio import AudioEditor, source_label
from desktop_dvd_match import DiscMatchDialog, search_in_background
import desktop_video_controls
import desktop_media_extras
from local_formulas import ConversionCancelled, capture_media_job, check_cancelled


def elapsed(seconds):
    minutes, second = divmod(int(seconds), 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours}:{minute:02d}:{second:02d}" if hours else f"{minute}:{second:02d}"


@dataclass(frozen=True)
class ServerExport:
    server: str
    client: object
    settings: dict
    folder: object
    path: str


KEEP_ORIGINAL = "Keep original"
CONVERT_LOCAL = "Convert on this computer"
CONVERT_SERVER = "Convert on server"


class DiscTitles(tk.Toplevel):
    def __init__(self, parent, disc, destination, history=None, remote=None, local_video=None):
        super().__init__(parent)
        self.title(f"DVD titles — {disc.label}")
        self.transient(parent)
        self.disc = disc
        self.destination = destination
        self.history = history
        self.remote = remote
        self.local_video = local_video
        self.disc_key = dvd_metadata.disc_key(disc)
        self.match = None
        self.suggestions = ()
        self.match_revision = 0
        self.match_status = tk.StringVar(self, disc.label)
        if history:
            try:
                stored = history.dvd_match(self.disc_key)
                if stored:
                    self.match = dvd_metadata.Match(**stored)
                    self.match_status.set(self.match.filename)
            except (sqlite3.Error, TypeError, ValueError):
                self.match_status.set(disc.label)
        self.show_all = tk.BooleanVar(self)
        self.selected = {disc.main.number}
        self.rendering = False
        frame = ttk.Frame(self, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        ttk.Label(frame, textvariable=self.match_status).grid(row=0, column=0, sticky="w")
        self.match_button = ttk.Button(frame, text="Find match…", command=self.open_match)
        self.match_button.grid(row=0, column=1, sticky="e")
        self.toggle = ttk.Checkbutton(frame, text="Show all titles", variable=self.show_all, command=self.refresh)
        self.toggle.grid(row=1, column=0, sticky="w", pady=(6, 6))
        columns = ("duration", "chapters", "audio", "subtitles")
        self.table = ttk.Treeview(frame, columns=columns, selectmode="extended", height=6)
        for key, name, width in (("#0", "Title", 132), ("duration", "Duration", 70),
                                 ("chapters", "Chapters", 70), ("audio", "Audio tracks", 92),
                                 ("subtitles", "Subtitles", 80)):
            self.table.heading(key, text=name)
            self.table.column(key, width=width, minwidth=width, stretch=key == "#0")
        self.table.grid(row=2, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.table.yview)
        scroll.grid(row=2, column=1, sticky="ns")
        self.table.configure(yscrollcommand=scroll.set)
        self.table.bind("<<TreeviewSelect>>", self.update_selection)
        self.details = tk.StringVar(self)
        ttk.Label(frame, textvariable=self.details, wraplength=430, justify="left").grid(
            row=3, column=0, sticky="w", pady=(6, 6))
        actions = ttk.Frame(frame)
        actions.grid(row=4, column=0, sticky="e")
        if disc.volume:
            try:
                preferred = history.dvd_image_format() if history else ".iso"
            except sqlite3.Error:
                preferred = ".iso"
            self.image_format = tk.StringVar(self, preferred)
            self.save_button = ttk.Button(actions, command=lambda: self.choose_image(self.image_format.get()))
            self.save_button.pack(side="left")
            self.image_format_button = ttk.Menubutton(actions, text="Image format")
            menu = tk.Menu(self.image_format_button, tearoff=False)
            for title, suffix in (("ISO", ".iso"), ("BIN/CUE", ".cue")):
                menu.add_radiobutton(label=title, value=suffix, variable=self.image_format,
                                     command=self.remember_image_format)
            self.image_format_button.configure(menu=menu)
            self.image_format_button.pack(side="left", padx=(0, 6))
            self.show_image_format()
        self.export_button = ttk.Button(actions, text="Export selected…", command=self.open_export)
        self.export_button.pack(side="left")
        ttk.Button(actions, text="Close", command=self.destroy).pack(side="left", padx=(6, 0))
        self.bind("<Escape>", lambda event: self.destroy())
        self.refresh()
        if not self.match and (os.environ.get("NOCTIFLUX_TMDB_TOKEN") or os.environ.get("NOCTIFLUX_TMDB_API_KEY")):
            self.auto_match()

    def refresh(self):
        self.rendering = True
        self.table.delete(*self.table.get_children())
        main = self.disc.main
        titles = self.disc.visible_titles(self.selected, self.show_all.get())
        hidden = len(self.disc.titles) - len(self.disc.visible_titles(self.selected))
        self.toggle.configure(text=f"Show all titles ({hidden} short)" if hidden else "Show all titles")
        selected = []
        for title in titles:
            name = f"Title {title.number}"
            if title is main:
                name += " (main feature)"
            item = self.table.insert("", "end", iid=str(title.number), text=name,
                                     values=(elapsed(title.duration), len(title.chapters), len(title.audio),
                                             len(title.subtitles)))
            if title.number in self.selected:
                selected.append(item)
        self.table.selection_set(selected)
        self.after_idle(self.refresh_finished)
        self.show_details()

    def refresh_finished(self):
        self.rendering = False

    def update_selection(self, event=None):
        if not self.rendering:
            self.selected = {int(item) for item in self.table.selection()}
            self.show_details()

    def show_details(self):
        titles = [title for title in self.disc.titles if title.number in self.selected]
        self.export_button.state(["!disabled" if titles else "disabled"])
        if len(titles) != 1:
            self.details.set(f"{len(titles)} titles selected")
            return
        title = titles[0]
        aspect = "16:9" if title.video.widescreen else "4:3"
        video = f"{title.video.width} × {title.video.height} · {aspect}"
        chapters = ", ".join(elapsed(position) for position in title.chapters)
        audio = ", ".join(" ".join(filter(None, (track.language, track.codec, f"{track.channels} ch", track.purpose)))
                          for track in title.audio)
        subtitles = ", ".join(" ".join(filter(None, (track.language, track.purpose))) or f"Track {index}"
                              for index, track in enumerate(title.subtitles, start=1))
        self.details.set("\n".join(filter(None, (video, f"Chapters  {chapters}" if chapters else "",
                                                  f"Audio  {audio}" if audio else "",
                                                  f"Subtitles  {subtitles}" if subtitles else ""))))

    def open_export(self):
        titles = tuple(title for title in self.disc.titles if title.number in self.selected)
        if titles:
            DiscExport(self, self.disc, titles, self.destination, self.match, self.history, self.remote,
                       self.local_video)

    def open_match(self):
        self.match_revision += 1
        DiscMatchDialog(self, self.disc, self.match, self.suggestions, self.apply_match)

    def apply_match(self, match):
        self.match_revision += 1
        self.match = match
        self.match_status.set(match.filename if match else self.disc.label)
        if self.history:
            try:
                self.history.save_dvd_match(self.disc_key, asdict(match) if match else None)
            except sqlite3.Error as exc:
                self.match_status.set(f"Could not save the match: {exc}")

    def auto_match(self):
        query, year = dvd_metadata.clean_label(self.disc.label)
        if not query:
            return
        results = SimpleQueue()
        revision = self.match_revision
        Thread(target=search_in_background, args=(query, year, self.disc.titles, results), daemon=True).start()

        def poll():
            try:
                matches, _ = results.get_nowait()
            except Empty:
                self.after(100, poll)
                return
            if revision == self.match_revision:
                self.suggestions = matches
                if matches and matches[0].score >= 45:
                    self.apply_match(matches[0])

        self.after(100, poll)

    def show_image_format(self):
        label = "ISO" if self.image_format.get() == ".iso" else "BIN/CUE"
        self.save_button.configure(text=f"Save {label}…")

    def remember_image_format(self):
        self.show_image_format()
        if self.history:
            try:
                self.history.save_dvd_image_format(self.image_format.get())
            except sqlite3.Error:
                self.details.set("Could not save the image format preference.")

    def choose_image(self, suffix):
        save_type = "ISO image" if suffix == ".iso" else "CUE sheet"
        target = filedialog.asksaveasfilename(parent=self, defaultextension=suffix,
                    filetypes=[(save_type, f"*{suffix}")], initialfile=self.disc.label + suffix,
                    initialdir=self.destination or None)
        if target:
            ImageSave(self, self.disc, target)


class ImageSave(tk.Toplevel):
    def __init__(self, parent, disc, target):
        super().__init__(parent)
        self.title("Save DVD image")
        self.transient(parent)
        self.stop = Event()
        self.events = SimpleQueue()
        self.saving = True
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Destroy>", self.cancel_if_destroyed)
        frame = ttk.Frame(self, padding=12)
        frame.pack(fill="both", expand=True)
        self.status = tk.StringVar(self, f"Saving {Path(target).name}…")
        ttk.Label(frame, textvariable=self.status, wraplength=380).pack(anchor="w")
        self.progress = ttk.Progressbar(frame, length=340, maximum=100)
        self.progress.pack(fill="x", pady=8)
        self.button = ttk.Button(frame, text="Cancel", command=self.close)
        self.button.pack(anchor="e")
        Thread(target=self.write, args=(disc, target), daemon=True).start()
        self.poll()

    def write(self, disc, target):
        def check():
            if self.stop.is_set():
                raise ValueError("Image save canceled.")

        def progress(written, total):
            self.events.put(("progress", written * 100 / total))

        try:
            files = dvd_image_save.save(disc, target, check=check, progress=progress)
        except (OSError, ValueError) as exc:
            self.events.put(("done", str(exc)))
        else:
            self.events.put(("done", "Saved " + " and ".join(path.name for path in files)))

    def poll(self):
        try:
            while True:
                event, value = self.events.get_nowait()
                if event == "progress":
                    self.progress["value"] = value
                else:
                    self.status.set(value)
                    self.saving = False
                    self.button.configure(text="Close")
                    return
        except Empty:
            self.after(100, self.poll)

    def close(self):
        if self.saving:
            self.stop.set()
            self.status.set("Canceling save…")
        else:
            self.destroy()

    def cancel_if_destroyed(self, event):
        if event.widget is self:
            self.stop.set()


class TitleEstimate:
    def __init__(self):
        self.step = None
        self.started = self.finished = self.updated = None
        self.initial_percent = 0

    def observe(self, step, percent, now):
        if self.step != step or percent <= 0:
            self.step = step
            self.started = self.finished = self.updated = None
        if percent <= 0:
            return
        if self.started is None:
            self.started, self.initial_percent = now, percent
            return
        interval = now - self.started
        advanced = percent - self.initial_percent
        if (interval < 10 or advanced <= 0
                or (self.updated is not None and now - self.updated < 1)):
            return
        projected = now + interval * (100 - percent) / advanced
        self.finished = projected if self.finished is None else self.finished + (projected - self.finished) * .05
        self.updated = now


def remaining_time(finish, now):
    seconds = max(0, finish - now)
    return math.ceil(seconds) if seconds < 600 else 60 * math.ceil(seconds / 60)


class DiscExport(tk.Toplevel):
    def __init__(self, parent, disc, titles, destination, match=None, history=None, remote=None, local_video=None):
        super().__init__(parent)
        self.title("Export DVD titles")
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Destroy>", self.cancel_if_destroyed)
        self.disc, self.titles = disc, titles
        self.match = match
        self.history = history
        self.remote = remote
        self.video_profile, initial_profile = local_video or ({}, None)
        self.stop = None
        self.events = SimpleQueue()
        self.container = tk.StringVar(self, "MKV")
        self.destination = tk.StringVar(self, destination)
        self.status = tk.StringVar(self)
        self.total_progress = tk.DoubleVar(self)
        self.active_measurement = None
        self.cropped_sizes = {}
        self.video_size = tk.StringVar(self)
        self.current = 0
        self.audio_outputs = [[dvd_audio.Output(track.stream_id) for track in title.audio] for title in titles]
        self.selections = [(set(range(len(title.audio))),
                            set(t.stream_id for t in title.subtitles)) for title in titles]
        frame = ttk.Frame(self, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        ttk.Label(frame, text="Container").grid(row=0, column=0, sticky="w")
        self.formats = ttk.Combobox(frame, textvariable=self.container, state="readonly",
                                    values=tuple(name.upper() for name in dvd_export.CONTAINERS))
        self.formats.grid(row=0, column=1, sticky="ew")
        self.formats.bind("<<ComboboxSelected>>", self.set_format)
        self.save_label = ttk.Label(frame, text="Save to")
        self.save_label.grid(row=1, column=0, sticky="w")
        self.path = ttk.Entry(frame, textvariable=self.destination, width=44)
        self.path.grid(row=1, column=1, sticky="ew")
        self.choose = ttk.Button(frame, text="Choose…", command=self.choose_folder)
        self.choose.grid(row=1, column=2)
        ttk.Label(frame, text="Title").grid(row=2, column=0, sticky="w")
        self.title_picker = ttk.Combobox(frame, state="readonly", values=tuple(f"Title {t.number}" for t in titles))
        self.title_picker.grid(row=2, column=1, sticky="ew")
        self.title_picker.current(0)
        self.title_picker.bind("<<ComboboxSelected>>", self.change_title)
        ttk.Label(frame, textvariable=self.video_size).grid(row=2, column=2, sticky="e")
        ttk.Label(frame, text="Audio tracks").grid(row=3, column=0, sticky="nw")
        audio_box = ttk.Frame(frame)
        audio_box.grid(row=3, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        self.audio = tk.Listbox(audio_box, height=5, selectmode="multiple", exportselection=False)
        self.audio.pack(fill="x")
        buttons = ttk.Frame(audio_box)
        buttons.pack(anchor="w")
        self.add_audio = ttk.Button(buttons, text="Add…", command=self.add_audio_output)
        self.add_audio.pack(side="left")
        self.edit_audio = ttk.Button(buttons, text="Edit…", command=self.edit_audio_output)
        self.edit_audio.pack(side="left")
        self.remove_audio = ttk.Button(buttons, text="Remove", command=self.remove_audio_output)
        self.remove_audio.pack(side="left")
        ttk.Label(frame, text="Subtitles").grid(row=4, column=0, sticky="nw")
        self.subtitles = tk.Listbox(frame, height=5, selectmode="multiple", exportselection=False)
        self.subtitles.grid(row=4, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        self.processing = tk.StringVar(self, KEEP_ORIGINAL)
        ttk.Label(frame, text="Video").grid(row=5, column=0, sticky="w")
        self.processing_picker = ttk.Combobox(frame, textvariable=self.processing, state="readonly")
        self.processing_picker.grid(row=5, column=1, sticky="ew")
        self.processing_picker.bind("<<ComboboxSelected>>", self.show_processing)
        self.avi_quality = tk.IntVar(self, 7)
        self.avi_fields = ttk.Frame(frame)
        self.avi_fields.grid(row=6, column=0, columnspan=3, sticky="w")
        ttk.Label(self.avi_fields, text="Xvid quality").pack(side="left")
        ttk.Combobox(self.avi_fields, textvariable=self.avi_quality, state="readonly",
                     values=tuple(range(1, 10)), width=5).pack(side="left", padx=8)
        self.avi_fields.grid_remove()
        self.local_fields = ttk.Frame(frame)
        self.local_fields.grid(row=6, column=0, columnspan=3, sticky="ew")
        self.local_fields.columnconfigure(1, weight=1)
        self.video_fields = desktop_video_controls.fields(self.local_fields, local_only=True)
        desktop_video_controls.show_profile(self.video_profile, self.video_fields, initial_profile)
        if self.video_fields["EncodingMethod"].get() not in ("Quality", "Bitrate"):
            self.video_fields["EncodingMethod"].set("Quality")
        self.local_fields.grid_remove()
        self.server_codec = tk.StringVar(self, "h264")
        self.server_quality = tk.IntVar(self, 7)
        self.server_video = {"Resolution": "Automatic", "EncodingMethod": "Quality"}
        self.server_video_summary = tk.StringVar(self, "H264 · Quality 7")
        self.server_target = tk.StringVar(self, "This computer")
        self.server_path = tk.StringVar(self)
        self.server_ocr = tk.BooleanVar(self)
        self.server_fields = ttk.Frame(frame)
        self.server_fields.grid(row=6, column=0, columnspan=3, sticky="ew")
        self.server_fields.grid_remove()
        if remote:
            self.server_fields.columnconfigure(1, weight=1)
            ttk.Button(self.server_fields, text="Video settings…", command=self.edit_server_video).grid(
                row=0, column=0, sticky="w")
            ttk.Label(self.server_fields, textvariable=self.server_video_summary).grid(row=0, column=1, sticky="w")
            ttk.Label(self.server_fields, text="Deliver to").grid(row=1, column=0, sticky="w")
            self.server_delivery = ttk.Combobox(self.server_fields, textvariable=self.server_target,
                                                 values=("This computer", *remote[2]), state="readonly")
            self.server_delivery.grid(row=1, column=1, sticky="ew")
            self.server_delivery.bind("<<ComboboxSelected>>", self.show_processing)
            self.subfolder_label = ttk.Label(self.server_fields, text="Server subfolder")
            self.subfolder_label.grid(row=2, column=0, sticky="w")
            self.subfolder = ttk.Entry(self.server_fields, textvariable=self.server_path)
            self.subfolder.grid(row=2, column=1, sticky="ew")
            self.ocr_switch = ttk.Checkbutton(self.server_fields, text="Convert bitmap subtitles to text with Forge",
                                              variable=self.server_ocr, command=self.show_processing)
            self.ocr_switch.grid(row=3, column=0, columnspan=2, sticky="w")
            self.ocr_switch.grid_remove()
        can_write_nfo = bool(match and match.kind == "movie" and disc.main in titles)
        self.write_nfo = tk.BooleanVar(self, can_write_nfo)
        sidecars = ttk.Frame(frame)
        sidecars.grid(row=7, column=0, columnspan=3, sticky="w", pady=(6, 0))
        if can_write_nfo:
            ttk.Checkbutton(sidecars, text="Save a movie NFO", variable=self.write_nfo).pack(anchor="w")
        self.preview_options, self.preview_extras = desktop_video_controls.extra_fields(sidecars)
        defaults = self.video_profile.get("Extras")
        if isinstance(defaults, dict):
            for key, value in self.preview_extras.items():
                value.set(defaults.get(key) is True)
        self.preview_options.pack(anchor="w")
        ttk.Label(frame, textvariable=self.status, wraplength=380).grid(row=8, column=0, columnspan=3, sticky="w")
        self.progress_bar = ttk.Progressbar(frame, mode="determinate", maximum=100, variable=self.total_progress)
        self.progress_bar.grid(row=9, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        self.progress_bar.grid_remove()
        self.live_preview = desktop_video_controls.PreviewImage(frame)
        self.live_preview.grid(row=10, column=0, columnspan=3, pady=(4, 0))
        self.live_preview.grid_remove()
        self.start = ttk.Button(frame, text="Export", command=self.begin)
        self.start.grid(row=11, column=1, sticky="e", pady=(8, 0))
        self.close_button = ttk.Button(frame, text="Close", command=self.close)
        self.close_button.grid(row=11, column=2, sticky="e", pady=(8, 0))
        self.render_tracks()
        self.grab_set()

    def choose_folder(self):
        folder = filedialog.askdirectory(parent=self, initialdir=self.destination.get() or None)
        if folder:
            self.destination.set(folder)

    def save_tracks(self):
        title = self.titles[self.current]
        self.selections[self.current] = (
            set(self.audio.curselection()),
            {title.subtitles[index].stream_id for index in self.subtitles.curselection()})

    def change_title(self, event=None):
        self.save_tracks()
        self.current = self.title_picker.current()
        self.render_tracks()

    def show_video_size(self):
        title = self.titles[self.current]
        cropped = self.cropped_sizes.get(title.number)
        if cropped is None:
            self.video_size.set(f"{title.video.width}×{title.video.height}")
        else:
            self.video_size.set(f"Crop {cropped[0]}×{cropped[1]}")

    def render_tracks(self):
        title = self.titles[self.current]
        self.show_video_size()
        self.render_audio()
        self.subtitles.configure(state="normal")
        self.subtitles.delete(0, "end")
        for index, track in enumerate(title.subtitles):
            self.subtitles.insert("end", " · ".join(filter(None, (track.language, track.purpose))) or f"Track {index + 1}")
            if track.stream_id in self.selections[self.current][1]:
                self.subtitles.selection_set(index)
        self.set_format()

    def render_audio(self):
        tracks = {track.stream_id: (index, track) for index, track in enumerate(self.titles[self.current].audio)}
        selection, _ = self.selections[self.current]
        self.audio.delete(0, "end")
        for index, output in enumerate(self.audio_outputs[self.current]):
            label = source_label(*tracks[output.stream_id])
            if output.codec != "copy":
                label += f" → {output.codec.upper()}"
            self.audio.insert("end", label)
            if index in selection:
                self.audio.selection_set(index)

    def add_audio_output(self):
        container = self.container.get().lower()
        tracks = self.titles[self.current].audio
        if not tracks:
            return
        item = AudioEditor(self, tracks, container).result
        if item:
            self.save_tracks()
            outputs = self.audio_outputs[self.current]
            self.selections[self.current][0].add(len(outputs))
            outputs.append(item)
            self.render_audio()
            self.set_format()
            self.audio.activate(len(outputs) - 1)

    def edit_audio_output(self):
        outputs = self.audio_outputs[self.current]
        if outputs:
            index = self.audio.index("active")
            item = AudioEditor(self, self.titles[self.current].audio, self.container.get().lower(), outputs[index]).result
            if item:
                self.save_tracks()
                outputs[index] = item
                self.render_audio()
                self.audio.activate(index)

    def remove_audio_output(self):
        outputs = self.audio_outputs[self.current]
        if outputs:
            index = self.audio.index("active")
            self.save_tracks()
            selected, subtitles = self.selections[self.current]
            del outputs[index]
            self.selections[self.current] = ({i - (i > index) for i in selected if i != index}, subtitles)
            self.render_audio()
            self.set_format()

    def set_format(self, event=None):
        container = self.container.get().lower()
        choices = ("Xvid",) if container == "avi" else (KEEP_ORIGINAL,)
        outputs = self.audio_outputs[self.current]
        multiple = container != "avi"
        if not multiple and outputs:
            tracks = {track.stream_id: track for track in self.titles[self.current].audio}
            selected = self.audio.curselection()
            indexes = selected or tuple(range(len(outputs)))
            primary = next((i for i in indexes if not tracks[outputs[i].stream_id].purpose), indexes[0])
            self.audio.selection_clear(0, "end")
            self.audio.selection_set(primary)
        self.audio.configure(selectmode="multiple" if multiple else "browse")
        self.add_audio.configure(state="normal" if self.titles[self.current].audio and (multiple or not outputs) else "disabled")
        self.edit_audio.configure(state="normal" if outputs else "disabled")
        self.remove_audio.configure(state="normal" if multiple and outputs else "disabled")
        if container in dvd_export.TRANSCODE_CONTAINERS:
            choices += (CONVERT_LOCAL, CONVERT_SERVER) if self.remote else (CONVERT_LOCAL,)
        self.processing_picker.configure(values=choices)
        if self.processing.get() not in choices:
            self.processing.set(choices[0])
        self.show_processing()

    def show_processing(self, event=None):
        mode = self.processing.get()
        self.local_fields.grid() if mode == CONVERT_LOCAL else self.local_fields.grid_remove()
        self.server_fields.grid() if mode == CONVERT_SERVER else self.server_fields.grid_remove()
        named = mode == CONVERT_SERVER and self.server_target.get() != "This computer"
        container = self.container.get().lower()
        can_ocr = mode == CONVERT_SERVER and container == "mp4"
        self.avi_fields.grid() if container == "avi" else self.avi_fields.grid_remove()
        self.subtitles.configure(state="normal" if container in ("mkv", "mpg")
                                 or (can_ocr and self.server_ocr.get()) else "disabled")
        if self.remote:
            self.ocr_switch.grid() if can_ocr else self.ocr_switch.grid_remove()
            for widget in (self.subfolder_label, self.subfolder):
                widget.grid() if named else widget.grid_remove()
        for widget in (self.save_label, self.path, self.choose):
            widget.grid_remove() if named else widget.grid()

    def server_video_profile(self):
        return {**self.server_video, "Codec": self.server_codec.get(), "Quality": self.server_quality.get()}

    def edit_server_video(self):
        settings = desktop_video_controls.DvdServerVideoSettings(
            self, self.server_video_profile(), any(title.video.height > 480 for title in self.titles))
        if not settings.result:
            return
        self.server_video = settings.result
        self.server_codec.set(settings.result["Codec"])
        self.server_quality.set(settings.result["Quality"])
        method = settings.result["EncodingMethod"]
        if method == "Quality":
            method = f"Quality {settings.result['Quality']}"
        elif method == "Bitrate":
            method = f"{settings.result['Bitrate']} kbps"
        self.server_video_summary.set(f"{settings.result['Codec'].upper()} · {method}")

    def server_export(self, container):
        server, client, folders = self.remote
        folder = folders.get(self.server_target.get())
        path = self.server_path.get().strip().rstrip("/\\")
        ocr = container == "mp4" and self.server_ocr.get()
        profile = self.server_video_profile()
        if profile.get("ScaledResolution") == "480p":
            profile.update(ScaledResolution="Automatic", MaximumHeight=480)
        options = {
            "Container": container, "LookupMethod": "None",
            "Extras": {key: value.get() for key, value in self.preview_extras.items()},
            "Video": {"Profiles": [profile]},
            "Audio": {"CopyAudio": True, "SetMissingLanguages": False},
            "Subtitle": {"CopySubtitles": container == "mkv",
                         "ProcessMode": "Copy" if container == "mkv" or ocr else "Remove"},
        }
        if ocr:
            options["Subtitle"].update(ConvertImageSubtitles=True, RequireImageOcr=True)
        return ServerExport(server, client, options, folder, path + "/" if path and folder else "")

    def begin(self):
        destination = self.destination.get().strip()
        container = self.container.get().lower()
        try:
            mode = self.processing.get()
            remote = self.server_export(container) if mode == CONVERT_SERVER else None
            profile = None
            if mode == CONVERT_LOCAL:
                profile = desktop_video_controls.read_profile(self.video_profile, self.video_fields)
        except ValueError as exc:
            self.status.set(str(exc))
            return
        if not destination and (not remote or not remote.folder):
            self.status.set("Choose an output folder.")
            return
        self.save_tracks()
        settings = tuple((tuple(row for index, row in enumerate(outputs) if index in selected), subtitles)
                         for outputs, (selected, subtitles) in zip(self.audio_outputs, self.selections))
        self.stop = Event()
        self.active_measurement = None
        self.cropped_sizes.clear()
        self.show_video_size()
        self.total_progress.set(0)
        self.progress_bar.grid()
        self.start.state(["disabled"])
        self.close_button.configure(text="Cancel")
        extras = {key: value.get() for key, value in self.preview_extras.items()}
        Thread(target=self.export_titles,
               args=(self.disc, self.titles, self.match, self.history, destination, container, settings,
                     self.stop, self.write_nfo.get(), self.events, remote, profile, self.avi_quality.get(),
                     extras), daemon=True).start()
        self.poll()

    @staticmethod
    def export_titles(disc, titles, match, history, destination, container, settings, stop, write_nfo, events,
                      remote=None, profile=None, avi_quality=7, extras=None):
        done = 0
        nfo_warning = ""
        thumbnail_warning = ""
        try:
            for title, (audio, subtitles) in zip(titles, settings):
                events.put(("title", f"Exporting title {title.number}…"))
                estimate = TitleEstimate()

                def measure(percent, label=None, fps=None, overall=None):
                    step = label or "Encoding video"
                    estimate.observe(step, percent, monotonic())
                    status = f"Title {title.number} · {step} · {percent:.0f}%"
                    if fps is not None and math.isfinite(fps) and fps > 0:
                        status += f" · {fps:.0f} fps"
                    total = percent if overall is None else overall
                    events.put(("progress", (status, total, estimate.finished)))

                name = dvd_metadata.title_filename(disc, title, match)
                add_nfo = write_nfo and title is disc.main
                if remote:
                    document = b""
                    if add_nfo and remote.folder:
                        try:
                            document = dvd_nfo.serialize(dvd_nfo.movie_details(match, history))
                            dvd_nfo.validate_document(document)
                        except (OSError, ValueError, sqlite3.Error) as exc:
                            nfo_warning = f" NFO could not be prepared. {exc}"
                            document = b""
                    media = DiscExport.convert_on_server(disc, title, destination, match, history, remote,
                                                        None, subtitles, stop, document,
                                                        audio_outputs=audio, progress=measure)
                else:
                    def show_crop(width, height):
                        events.put(("crop", (title.number, width, height)))

                    def preview(frame):
                        if not stop.is_set():
                            events.put(("preview", frame))

                    with capture_media_job(None, stop.is_set, measure, frame_progress=measure, on_crop=show_crop,
                                           on_preview=preview):
                        if profile:
                            media = dvd_export.convert_local(disc, title, destination, container, profile,
                                                             None, subtitles, name=name, audio_outputs=audio)
                        else:
                            media = dvd_export.export(disc, title, destination, container, None, subtitles, name=name,
                                                     avi_quality=avi_quality, audio_outputs=audio)
                        try:
                            desktop_media_extras.generate(media, extras, title.duration)
                        except ConversionCancelled:
                            raise
                        except (OSError, ValueError, OverflowError) as exc:
                            thumbnail_warning = f" Thumbnails could not be saved. {exc}"
                done += 1
                if add_nfo and media is not None:
                    try:
                        details = dvd_nfo.movie_details(match, history)
                        dvd_nfo.publish(media, details, check=lambda: check_cancelled(stop.is_set))
                    except ConversionCancelled:
                        raise
                    except (OSError, ValueError, sqlite3.Error) as exc:
                        nfo_warning = f" NFO could not be saved. {exc}"
        except (OSError, ValueError, sqlite3.Error) as exc:
            events.put(("done", f"{exc} ({done} exported)"))
        else:
            status = f"Exported {done} titles." if done != 1 else "Exported 1 title."
            events.put(("done", status + nfo_warning + thumbnail_warning))

    @staticmethod
    def convert_on_server(disc, title, destination, match, history, remote, audio, subtitles, stop, nfo=b"",
                          *, audio_outputs=None, progress=None):
        job = None

        def update(source, state, **values):
            nonlocal job
            if history is not None:
                if job is None:
                    job, = history.enqueue([source], "DVD video", destination, server=remote.server,
                                           server_delivery=bool(remote.folder))
                job = history.update(job, state, **values)

        def report(source, state, percent, *, job_id=None, label=None, fps=None, overall=None):
            if job is not None:
                try:
                    history.set_progress(job["id"], state, percent, label, fps)
                except sqlite3.Error:
                    pass
            if progress is not None:
                progress(percent, label or state, fps, overall)

        result = dvd_remote.convert(disc, title, destination, remote.settings, remote.server,
                                    match=match, audio=audio, subtitles=subtitles, client=remote.client,
                                    server_folder=remote.folder, server_path=remote.path, cancelled=stop.is_set,
                                    on_job=update, nfo=nfo, audio_outputs=audio_outputs, on_progress=report,
                                    local_progress=progress, report_overall=True)
        return result.get("output")

    def poll(self):
        try:
            while True:
                event, message = self.events.get_nowait()
                if event == "done":
                    self.status.set(message)
                    self.active_measurement = None
                    self.progress_bar.grid_remove()
                    self.show_preview(None)
                    self.stop = None
                    self.start.state(["!disabled"])
                    self.close_button.configure(text="Close")
                    return
                if self.stop.is_set():
                    continue
                if event == "title":
                    self.show_preview(None)
                    self.active_measurement = None
                    self.total_progress.set(0)
                    self.status.set(message)
                elif event == "crop":
                    number, width, height = message
                    self.cropped_sizes[number] = (width, height)
                    self.show_video_size()
                elif event == "preview":
                    self.show_preview(message)
                elif event == "progress":
                    status, total, finish = message
                    self.active_measurement = (status, finish)
                    self.total_progress.set(total)
                    self.show_measurement()
        except Empty:
            if not self.stop.is_set():
                self.show_measurement()
            self.after(100, self.poll)

    def show_preview(self, frame):
        if self.live_preview.set_frame(frame):
            self.live_preview.grid()
        else:
            self.live_preview.grid_remove()

    def show_measurement(self):
        if self.active_measurement is None:
            return
        status, finish = self.active_measurement
        if finish is not None:
            status += f" · {elapsed(remaining_time(finish, monotonic()))} remaining"
        if self.status.get() != status:
            self.status.set(status)

    def close(self):
        if self.stop is None:
            self.destroy()
        else:
            self.stop.set()
            self.status.set("Canceling export…")

    def cancel_if_destroyed(self, event):
        if event.widget is self and self.stop is not None:
            self.stop.set()
