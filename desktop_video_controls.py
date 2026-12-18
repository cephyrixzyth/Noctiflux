"""Video profile fields shared by desktop file processing and DVD export."""

import math
from queue import Empty, SimpleQueue
from threading import Thread
import tkinter as tk
from tkinter import simpledialog, ttk

import desktop_video
from desktop_media_extras import OPTIONS as EXTRA_OPTIONS
from desktop_audio_profiles import AudioProfilesDialog, language_codes
from desktop_video_encoder import available_encoders, device_choice
from desktop_video_tracks import ALL_SUBTITLE_TYPES, SUBTITLE_TYPES


class PreviewImage(ttk.Label):
    def set_frame(self, frame, max_height=None):
        photo = ""
        if frame is not None:
            try:
                photo = tk.PhotoImage(master=self, data=frame, format="ppm")
            except tk.TclError:
                return False
            if max_height is not None and photo.height() > max_height:
                factor = math.ceil(photo.height() / max_height)
                photo = photo.subsample(factor)
        self.configure(image=photo)
        self.photo = photo
        return bool(photo)


FIELDS = (
    ("Codec", "Video codec", tuple(desktop_video.VIDEO_CODECS), "hevc"),
    ("EncodingMethod", "Encoding method", ("Quality", "Bitrate", "Optimized"), "Optimized"),
    ("Quality", "Quality (1–9)", tuple(range(1, 10)), 7),
    ("Bitrate", "Video bitrate (kbps)", None, 5000),
    ("ScaledResolution", "Resolution", tuple(desktop_video.HEIGHTS), "Automatic"),
    ("FrameRate", "Frame rate (0 = source)", None, 0),
)


def fields(frame, start=0, *, local_only=False, allowed=None, widgets=None, local_encoder=True):
    variables = {}
    allowed = allowed or {}
    for row, (key, label, choices, default) in enumerate(FIELDS, start=start):
        variable = variables[key] = tk.StringVar(frame, default)
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w")
        if local_only and key == "EncodingMethod":
            choices = ("Quality", "Bitrate")
        choices = allowed.get(key, choices)
        if choices:
            field = ttk.Combobox(frame, textvariable=variable, values=choices, state="readonly")
        else:
            field = ttk.Entry(frame, textvariable=variable)
        field.grid(row=row, column=1, sticky="ew")
        if widgets is not None:
            widgets[key] = field
    if local_encoder:
        key = "Encoder"
        row = start + len(FIELDS)
        selection = variables[key] = tk.StringVar(frame, "Automatic")
        ttk.Label(frame, text="Encoder").grid(row=row, column=0, sticky="w")
        picker = ttk.Combobox(frame, textvariable=selection, values=("Automatic", "CPU"), state="readonly")
        picker.grid(row=row, column=1, sticky="ew")
        update_encoder_choices(picker, variables["Codec"])
        if widgets is not None:
            widgets[key] = picker
        crop = variables["CropBlackBars"] = tk.BooleanVar(frame)
        crop_toggle = ttk.Checkbutton(frame, text="Crop black bars", variable=crop)
        crop_toggle.grid(row=row + 1, column=1, sticky="w")
        if widgets is not None:
            widgets["CropBlackBars"] = crop_toggle
    return variables



def extra_fields(parent):
    controls = ttk.Frame(parent)
    values = {}
    for key, label in EXTRA_OPTIONS:
        value = values[key] = tk.BooleanVar(controls)
        ttk.Checkbutton(controls, text=label, variable=value).pack(anchor="w")
    return controls, values


def update_encoder_choices(picker, codec_var):
    current = None
    pending = None

    def refresh(*_):
        nonlocal current, pending
        codec = codec_var.get()
        if codec == current:
            return
        current = codec
        if pending:
            picker.after_cancel(pending)
        picker.configure(values=("Automatic", "CPU"))
        result = SimpleQueue()

        def poll():
            nonlocal pending
            pending = None
            if codec != current:
                return
            try:
                choices = result.get_nowait()
            except Empty:
                pending = picker.after(60, poll)
            else:
                picker.configure(values=choices)

        Thread(target=lambda: result.put(available_encoders(codec)), daemon=True).start()
        pending = picker.after(60, poll)

    def dispose(_):
        if pending:
            picker.after_cancel(pending)
        codec_var.trace_remove("write", trace)

    trace = codec_var.trace_add("write", refresh)
    picker.bind("<Map>", refresh)
    picker.bind("<Destroy>", dispose)
    picker.configure(postcommand=refresh)

def show_profile(data, variables, current=None):
    profile = desktop_video.profile_for(data)
    for key, _, _, default in FIELDS:
        value = current.get(key, profile.get(key, default)) if current is not None else profile.get(key, default)
        variables[key].set(value)
    if "Encoder" in variables:
        encoder = current.get("Encoder", profile.get("Encoder")) if current is not None else profile.get("Encoder")
        variables["Encoder"].set(device_choice(encoder))
    if "CropBlackBars" in variables:
        crop = current.get("CropBlackBars", profile.get("CropBlackBars", False)) if current is not None else profile.get("CropBlackBars", False)
        variables["CropBlackBars"].set(bool(crop))


def read_profile(data, variables):
    profile = dict(desktop_video.profile_for(data))
    for key, variable in variables.items():
        value = variable.get()
        if key in ("Quality", "Bitrate"):
            value = int(value)
        elif key == "FrameRate":
            value = float(value)
        profile[key] = value
    frame_rate = profile["FrameRate"]
    if not 1 <= profile["Quality"] <= 9 or profile["Bitrate"] < 0 or not math.isfinite(frame_rate) or frame_rate < 0:
        raise ValueError("Choose quality 1 to 9 and nonnegative bitrate and frame rate.")
    settings = data.get("Video") or {}
    profiles = settings.get("Profiles") or []
    return {**data, "Video": {**settings, "Profiles": [profile, *profiles[1:]]}}


class DvdServerVideoSettings(simpledialog.Dialog):
    def __init__(self, parent, profile, has_pal):
        self.initial = {"Video": {"Profiles": [profile]}}
        self.resolutions = ("Automatic", "480p") if has_pal else ("Automatic",)
        super().__init__(parent, "DVD server video settings")

    def body(self, frame):
        frame.columnconfigure(1, weight=1)
        self.profile_widgets = {}
        self.values = fields(frame, allowed={
            "Codec": ("h264", "hevc", "av1", "vp9"),
            "ScaledResolution": self.resolutions,
        }, widgets=self.profile_widgets, local_encoder=False)
        show_profile(self.initial, self.values)
        profile = desktop_video.profile_for(self.initial)
        if self.values["ScaledResolution"].get() not in self.resolutions:
            self.values["ScaledResolution"].set("Automatic")
        start = len(FIELDS)
        self.extras = {}
        self.extra_fields = {}
        for row, (key, title, options, value) in enumerate((
                ("Encoder", "Encoder", ("Automatic", "CPU", "NVIDIA", "Intel QSV", "AMD AMF", "VAAPI",
                                         "Mac VideoToolbox"), profile.get("Encoder") or "Automatic"),
                ("OptimizeMode", "Search mode", ("Balanced", "FastScan", "Thorough"), profile.get("OptimizeMode", "Balanced")),
                ("OptimizeQuality", "Quality threshold", ("Acceptable", "Fair", "Good", "Excellent", "Lossless"),
                 profile.get("OptimizeQuality", "Good"))), start=start):
            variable = tk.StringVar(frame, value)
            label = ttk.Label(frame, text=title)
            label.grid(row=row, column=0, sticky="w")
            field = ttk.Combobox(frame, textvariable=variable, values=options, state="readonly")
            field.grid(row=row, column=1, sticky="ew")
            self.extras[key] = variable
            self.extra_fields[key] = (label, field)
        self.crop = tk.BooleanVar(frame, profile.get("CropBlackBars", False))
        ttk.Checkbutton(frame, text="Crop black bars", variable=self.crop).grid(
            row=start+3, column=0, columnspan=2, sticky="w")
        self.error = tk.StringVar(frame)
        ttk.Label(frame, textvariable=self.error, wraplength=340).grid(row=start+4, column=0, columnspan=2)
        for key in ("EncodingMethod", "Codec"):
            self.values[key].trace_add("write", self.refresh_method)
        self.refresh_method()

    def refresh_method(self, *_):
        method = self.values["EncodingMethod"].get()
        codec = self.values["Codec"].get()
        codecs = ("h264", "hevc", "av1", "vp9") if method == "Bitrate" else ("h264", "hevc", "av1")
        self.profile_widgets["Codec"].configure(values=codecs)
        if codec not in codecs:
            codec = codecs[0]
            self.values["Codec"].set(codec)
        choices = ("Automatic", "CPU")
        if method == "Quality":
            if codec != "av1":
                choices += ("Mac VideoToolbox",)
        elif codec == "vp9":
            choices += ("Intel QSV",)
        else:
            choices += ("NVIDIA", "Intel QSV", "AMD AMF")
            if codec != "av1":
                choices += ("VAAPI", "Mac VideoToolbox")
                if method == "Optimized":
                    choices += ("Vulkan",)
        self.extra_fields["Encoder"][1].configure(values=choices)
        if self.extras["Encoder"].get() not in choices:
            self.extras["Encoder"].set("Automatic")
        optimizing = method == "Optimized"
        for key in ("OptimizeMode", "OptimizeQuality"):
            for widget in self.extra_fields[key]:
                widget.grid() if optimizing else widget.grid_remove()

    def validate(self):
        try:
            data = read_profile(self.initial, self.values)
        except ValueError as exc:
            self.error.set(str(exc))
            return False
        profile = dict(desktop_video.profile_for(data))
        profile.update({key: field.get() for key, field in self.extras.items()})
        if profile["Encoder"] == "Automatic":
            profile["Encoder"] = ""
        profile["CropBlackBars"] = bool(self.crop.get())
        self.result = profile
        return True


class LocalVideoTrackSettings(simpledialog.Dialog):
    def __init__(self, parent, profile):
        self.initial = profile
        self.profiles = list((profile.get("Audio") or {}).get("Profiles") or [])
        super().__init__(parent, "Local audio and subtitles")

    def body(self, frame):
        frame.columnconfigure(0, weight=1)
        self.fields = {}
        for index, (key, label) in enumerate((("Audio", "Audio"), ("Subtitle", "Subtitles"))):
            panel = ttk.LabelFrame(frame, text=label, padding=8)
            panel.grid(row=index, column=0, sticky="ew", pady=(0, 8))
            panel.columnconfigure(1, weight=1)
            current = self.initial.get(key) or {}
            fields = self.fields[key] = {}
            fields["TitleSetFormat"] = tk.BooleanVar(panel, current.get("TitleSetFormat", False))
            ttk.Checkbutton(panel, text="Write track titles", variable=fields["TitleSetFormat"]).grid(
                row=0, column=0, columnspan=2, sticky="w")
            for row, name, text in ((1, "TitleFormat", "Title pattern"),
                                    (2, "DefaultTrackLanguage", "Default track language")):
                fields[name] = tk.StringVar(panel, current.get(name) or "")
                ttk.Label(panel, text=text).grid(row=row, column=0, sticky="w")
                ttk.Entry(panel, textvariable=fields[name], width=41).grid(row=row, column=1, sticky="ew")
            if key == "Audio":
                fields["CopyAudio"] = tk.BooleanVar(panel, current.get("CopyAudio", False))
                ttk.Checkbutton(panel, text="Copy all audio tracks", variable=fields["CopyAudio"]).grid(
                    row=3, column=0, sticky="w")
                ttk.Button(panel, text="Edit audio profiles…", command=self.edit_audio_profiles).grid(
                    row=3, column=1, sticky="w")
            else:
                languages = current.get("WantedLanguages", current.get("Languages")) or []
                fields["WantedLanguages"] = tk.StringVar(panel, ", ".join(languages))
                ttk.Label(panel, text="Keep subtitle languages").grid(row=3, column=0, sticky="w")
                ttk.Entry(panel, textvariable=fields["WantedLanguages"]).grid(row=3, column=1, sticky="ew")
                mode = "Copy" if current.get("KeepLocalSubtitles", True) else "Remove"
                fields["LocalSubtitleMode"] = tk.StringVar(panel, mode)
                ttk.Label(panel, text="Subtitles").grid(row=4, column=0, sticky="w")
                ttk.Combobox(panel, textvariable=fields["LocalSubtitleMode"], values=("Copy", "Remove"),
                             state="readonly").grid(row=4, column=1, sticky="ew")
                ttk.Label(panel, text="Subtitle types").grid(row=5, column=0, sticky="w")
                kinds = ttk.Frame(panel)
                kinds.grid(row=5, column=1, sticky="w")
                selected = int(current.get("LocalSubtitleTypes", ALL_SUBTITLE_TYPES))
                self.subtitle_types = {flag: tk.BooleanVar(kinds, bool(selected & flag)) for _, flag in SUBTITLE_TYPES}
                for title, flag in SUBTITLE_TYPES:
                    ttk.Checkbutton(kinds, text=title, variable=self.subtitle_types[flag]).pack(side="left")


    def edit_audio_profiles(self):
        result = AudioProfilesDialog(self, self.profiles).result
        if result is not None and result != self.profiles:
            self.profiles = result
            self.fields["Audio"]["CopyAudio"].set(False)

    def apply(self):
        result = {}
        for group, fields in self.fields.items():
            settings = {**(self.initial.get(group) or {}), **{key: var.get() for key,var in fields.items()}}
            if group == "Audio":
                settings["Profiles"] = self.profiles
            else:
                settings["WantedLanguages"] = language_codes(settings["WantedLanguages"])
                settings["KeepLocalSubtitles"] = settings.pop("LocalSubtitleMode") == "Copy"
                settings["LocalSubtitleTypes"] = sum(flag for flag, option in self.subtitle_types.items() if option.get())
            result[group] = settings
        self.result = result
