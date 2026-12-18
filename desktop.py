"""Desktop batch client for a local or SSH-forwarded Hellfiles desk."""
import json
import os
import queue
import sqlite3
import subprocess
import sys
import threading
import tkinter as tk
import urllib.request
from contextlib import contextmanager
from dataclasses import replace
from base64 import b64encode
from pathlib import Path
from tempfile import TemporaryDirectory
from tkinter import filedialog, simpledialog, ttk

import batch
import desktop_dvd
import desktop_video
import desktop_video_controls
import disc_audio
import disc_dvd
import disc_metadata
import disc_mounts
import local_formulas
from desktop_activity import DesktopActivity
from desktop_file_drop import register_file_drop
from desktop_jobs import MEDIA_TYPES, STATES, visible_jobs


LOCAL_CONVERTERS = {
    "Local video": desktop_video.video,
    "Local audio": local_formulas.audio,
    "Audio CD": disc_audio.convert,
    "Local image": local_formulas.image,
    "Animated GIF": local_formulas.animated_gif,
}


class DiscFields(simpledialog.Dialog):
    def __init__(self,parent,title,fields,check=None):
        self.fields = fields
        self.check = check
        super().__init__(parent,title)

    def body(self, frame):
        frame.columnconfigure(1,weight=1)
        self.values = {}
        first = None
        for row,(name,value) in enumerate(self.fields.items()):
            ttk.Label(frame,text=name).grid(row=row,column=0,sticky="w",padx=6,pady=3)
            variable = self.values[name] = tk.StringVar(value=value)
            field = ttk.Entry(frame,textvariable=variable,width=32)
            field.grid(row=row,column=1,sticky="ew",padx=6,pady=3)
            first = first or field
        self.error = tk.StringVar()
        ttk.Label(frame,textvariable=self.error,wraplength=260).grid(row=len(self.fields),column=0,columnspan=2)
        return first

    def validate(self):
        try:
            values = {name:value.get().strip() for name,value in self.values.items()}
            if self.check:
                self.check(values)
        except ValueError as exc:
            self.error.set(str(exc))
            return False
        self.result = values
        return True


class Desktop:
    def __init__(self, root):
        self.root = root
        self.events = queue.Queue()
        self.paths = []
        self.cue = None
        self.disc_model = None
        self.mounts = ()
        self.selected_mount = None
        self.opened_mount = None
        self.mount_window = None
        self.mount_request = None
        self.disc_tracks = []
        self.disc_selection = set()
        self.disc_album = None
        self.disc_edits = {}
        self.disc_releases = {}
        self.disc_lookup = None
        self.musicbrainz = disc_metadata.MusicBrainz()
        self.disc_cover = None
        self.cover_preview = None
        self.cover_request = None
        self.disc_save_event = None
        self.flows = {}
        self.formulas = {}
        self.server_formulas = {}
        self.server_formula_media = {}
        self.server_outputs = {}
        self.target = tk.StringVar(value="This computer")
        self.remote_path = tk.StringVar()
        self.server = tk.StringVar(value="http://127.0.0.1:8787")
        self.flow = tk.StringVar()
        self.destination = tk.StringVar(value=str(Path.home() / "Downloads"))
        self.status = tk.StringVar()
        root.title("Hellfiles")
        root.minsize(440, 370)
        panel = ttk.Frame(root, padding=14)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(1, weight=1)
        panel.rowconfigure(3, weight=1)
        self.mode=tk.StringVar(value="Server")
        toolbar=ttk.Frame(panel)
        toolbar.grid(row=0,column=0,columnspan=3,sticky="w")
        for mode in ("Server","Local video","Local audio","Local image","Animated GIF"):
            ttk.Radiobutton(toolbar,text=mode,value=mode,variable=self.mode,command=self.select_mode).pack(side="left")
        ttk.Button(toolbar,text="Open formula…",command=self.open_formula).pack(side="left")
        self.remote_panel=ttk.Frame(panel)
        self.remote_panel.grid(row=1,column=0,columnspan=3,sticky="ew")
        self.remote_panel.columnconfigure(1,weight=1)
        ttk.Label(self.remote_panel,text="Server").grid(row=0,column=0,sticky="w")
        ttk.Entry(self.remote_panel,textvariable=self.server).grid(row=0,column=1,sticky="ew")
        ttk.Button(self.remote_panel,text="Connect",command=self.connect).grid(row=0,column=2)
        ttk.Label(self.remote_panel,text="Process with").grid(row=1,column=0,sticky="w")
        self.selector=ttk.Combobox(self.remote_panel,textvariable=self.flow,state="readonly")
        self.selector.grid(row=1,column=1,sticky="ew")
        ttk.Button(self.remote_panel,text="Sign in",command=self.login).grid(row=1,column=2)

        self.formula=tk.StringVar()
        ttk.Label(self.remote_panel,text="Formula").grid(row=2,column=0,sticky="w")
        self.formula_selector=ttk.Combobox(self.remote_panel,textvariable=self.formula,state="readonly")
        self.formula_selector.grid(row=2,column=1,sticky="ew")
        ttk.Button(self.remote_panel,text="Open locally",command=self.open_server_formula).grid(row=2,column=2)
        ttk.Label(self.remote_panel,text="Deliver to").grid(row=3,column=0,sticky="w")
        self.target_picker=ttk.Combobox(self.remote_panel,textvariable=self.target,state="readonly",
                                      values=("This computer",))
        self.target_picker.grid(row=3,column=1,sticky="ew")
        self.target_picker.bind("<<ComboboxSelected>>",self.update_destination)
        self.selector.bind("<<ComboboxSelected>>",self.update_destination)

        self.local_panel=ttk.Frame(panel)
        self.local_panel.grid(row=1,column=0,columnspan=3,sticky="ew")
        self.local_panel.columnconfigure(1,weight=1)
        self.codec=tk.StringVar(value="mp3")
        self.bitrate=tk.StringVar(value="128")
        self.sample_rate=tk.StringVar(value="Automatic")
        self.pattern=tk.StringVar()
        for row,(label,var,values,state) in enumerate([
                ("Codec",self.codec,list(local_formulas.AUDIO_CODECS),"readonly"),
                ("Bitrate (kbps)",self.bitrate,["Automatic","64","96","128","192","256","320"],"normal"),
                ("Sample rate (Hz)",self.sample_rate,["Automatic","22050","44100","48000","96000"],"normal")]):
            ttk.Label(self.local_panel,text=label).grid(row=row,column=0,sticky="w")
            ttk.Combobox(self.local_panel,textvariable=var,values=values,state=state).grid(row=row,column=1,sticky="ew")
        ttk.Label(self.local_panel,text="Rename format").grid(row=3,column=0,sticky="w")
        ttk.Entry(self.local_panel,textvariable=self.pattern).grid(row=3,column=1,sticky="ew")
        ttk.Label(self.local_panel,text="{AlbumArtist}/{Album}/{Track}. {Title}").grid(row=4,column=1,sticky="w")
        self.disc_options = ttk.Frame(self.local_panel)
        self.disc_options.grid(row=5,column=0,columnspan=2,sticky="ew")
        self.disc_options.columnconfigure(1,weight=1)
        ttk.Button(self.disc_options,text="Find album",command=self.search_disc_album).grid(row=0,column=0)
        self.disc_release = tk.StringVar()
        self.release_selector = ttk.Combobox(self.disc_options,textvariable=self.disc_release,state="disabled")
        self.release_selector.grid(row=0,column=1,sticky="ew")
        self.release_selector.bind("<<ComboboxSelected>>",self.apply_disc_album)
        ttk.Button(self.disc_options,text="Edit details",command=self.edit_disc_album).grid(row=1,column=0)
        ttk.Button(self.disc_options,text="Edit track",command=self.edit_disc_track).grid(row=1,column=1,sticky="w")
        self.choose_cover_button = ttk.Button(self.disc_options,text="Choose cover",command=self.choose_disc_cover,
                                              compound="left")
        self.choose_cover_button.grid(row=2,column=0,sticky="w")
        self.remove_cover_button = ttk.Button(self.disc_options,text="Remove cover",command=self.clear_disc_cover)
        self.remove_cover_button.grid(row=2,column=1,sticky="w")
        self.remove_cover_button.grid_remove()
        ttk.Button(self.disc_options,text="Save image",command=self.save_disc_image).grid(row=3,column=0,sticky="w")
        self.stop_image_button = ttk.Button(self.disc_options,text="Stop saving",command=self.stop_disc_image)
        self.stop_image_button.grid(row=3,column=1,sticky="w")
        self.stop_image_button.grid_remove()
        self.disc_on_server = tk.BooleanVar()
        ttk.Checkbutton(self.disc_options,text="Process on server",variable=self.disc_on_server,
                        command=self.update_destination).grid(row=4,column=0,sticky="w")
        self.disc_target_picker = ttk.Combobox(self.disc_options,textvariable=self.target,state="readonly")
        self.disc_target_picker.grid(row=4,column=1,sticky="ew")
        self.disc_target_picker.bind("<<ComboboxSelected>>",self.update_destination)
        track_actions = ttk.Frame(self.disc_options)
        track_actions.grid(row=5, column=0, columnspan=2, sticky="w")
        self.select_all_tracks = ttk.Button(track_actions, text="Select all", command=lambda: self.select_cd_tracks(True))
        self.select_all_tracks.pack(side="left")
        self.select_no_tracks = ttk.Button(track_actions, text="Select none", command=lambda: self.select_cd_tracks(False))
        self.select_no_tracks.pack(side="left")
        self.disc_options.grid_remove()
        self.local_panel.grid_remove()
        self.image_panel=ttk.Frame(panel)
        self.image_panel.grid(row=1,column=0,columnspan=3,sticky="ew")
        self.image_panel.columnconfigure(1,weight=1)
        self.image_format=tk.StringVar(value="PNG")
        self.quality=tk.StringVar(value="85")
        self.resize=tk.StringVar(value="Off")
        self.width=tk.StringVar(value="512")
        self.height=tk.StringVar(value="512")
        self.image_pattern=tk.StringVar()
        for row,(label,var,values) in enumerate([
                ("Format",self.image_format,list(local_formulas.IMAGE_FORMATS)),
                ("Quality (1–100)",self.quality,None),("Resize",self.resize,local_formulas.RESIZE_MODES),
                ("Width (px)",self.width,None),("Height (px)",self.height,None),
                ("Rename format",self.image_pattern,None)]):
            ttk.Label(self.image_panel,text=label).grid(row=row,column=0,sticky="w")
            field=(ttk.Combobox(self.image_panel,textvariable=var,values=values,state="readonly")
                   if values else ttk.Entry(self.image_panel,textvariable=var))
            field.grid(row=row,column=1,sticky="ew")
        self.image_panel.grid_remove()
        self.video_panel=ttk.Frame(panel)
        self.video_panel.grid(row=1,column=0,columnspan=3,sticky="ew")
        self.video_panel.columnconfigure(1,weight=1)
        defaults=json.loads(Path(__file__).with_name("formula_defaults.json").read_text())
        self.video_formulas={d["Name"]:d["Data"] for d in defaults if d["MediaType"]=="Video"}
        self.video_formula=tk.StringVar(value="Video: MP4 Maximum Compatibility")
        self.video_pattern=tk.StringVar()
        ttk.Label(self.video_panel,text="Video formula").grid(row=0,column=0,sticky="w")
        self.video_selector=ttk.Combobox(self.video_panel,textvariable=self.video_formula,
                                         state="readonly",values=list(self.video_formulas))
        self.video_selector.grid(row=0,column=1,sticky="ew")
        ttk.Label(self.video_panel,text="Output filename pattern").grid(row=1,column=0,sticky="w")
        ttk.Entry(self.video_panel,textvariable=self.video_pattern).grid(row=1,column=1,sticky="ew")
        self.video_container = tk.StringVar(self.video_panel)
        ttk.Label(self.video_panel, text="Container").grid(row=2, column=0, sticky="w")
        container = ttk.Combobox(self.video_panel, textvariable=self.video_container, state="readonly",
                                 values=tuple(desktop_video.CONTAINERS))
        container.grid(row=2, column=1, sticky="ew")
        container.bind("<<ComboboxSelected>>", self.refresh_video_container)
        self.video_webm_audio = tk.BooleanVar(self.video_panel)
        self.webm_audio_option = ttk.Checkbutton(self.video_panel, text="Convert incompatible audio to Opus",
                                                 variable=self.video_webm_audio)
        self.webm_audio_option.grid(row=3, column=1, sticky="w")
        self.video_widgets = {}
        self.video_fields = desktop_video_controls.fields(self.video_panel, start=4, widgets=self.video_widgets)
        track_settings = ttk.Button(self.video_panel, text="Audio and subtitles…", command=self.edit_video_tracks)
        track_settings.grid(row=6 + len(desktop_video_controls.FIELDS), column=1, sticky="w")
        previews, self.video_extras = desktop_video_controls.extra_fields(self.video_panel)
        previews.grid(row=7 + len(desktop_video_controls.FIELDS), column=1, sticky="w")
        self.video_encoding_widgets = [track_settings, previews]
        for key in ("Codec", "EncodingMethod", "Quality", "Bitrate", "Encoder", "CropBlackBars"):
            row = self.video_widgets[key].grid_info()["row"]
            self.video_encoding_widgets.extend(self.video_panel.grid_slaves(row=row))
        self.video_selector.bind("<<ComboboxSelected>>",lambda event:self.show_video_profile())
        self.show_video_profile()
        self.video_panel.grid_remove()
        self.gif_panel=ttk.Frame(panel)
        self.gif_panel.grid(row=1,column=0,columnspan=3,sticky="ew")
        self.gif_panel.columnconfigure(1,weight=1)
        self.gif_height=tk.StringVar(value="480")
        self.gif_rate=tk.StringVar(value="12")
        self.gif_pattern=tk.StringVar()
        ttk.Label(self.gif_panel,text="Maximum height (px)").grid(row=0,column=0,sticky="w")
        ttk.Combobox(self.gif_panel,textvariable=self.gif_height,values=[480,720,1080,1440,2160],
                     state="readonly").grid(row=0,column=1,sticky="ew")
        ttk.Label(self.gif_panel,text="Frame rate (fps)").grid(row=1,column=0,sticky="w")
        ttk.Entry(self.gif_panel,textvariable=self.gif_rate).grid(row=1,column=1,sticky="ew")
        ttk.Label(self.gif_panel, text="Output filename pattern").grid(row=2, column=0, sticky="w")
        ttk.Entry(self.gif_panel, textvariable=self.gif_pattern).grid(row=2, column=1, sticky="ew")
        self.gif_panel.grid_remove()
        ttk.Button(panel,text="Add files",command=self.add).grid(row=2,column=0)
        self.remove_button = ttk.Button(panel, text="Remove selected", command=self.remove)
        self.remove_button.grid(row=2, column=1, sticky="w")
        open_disc = ttk.Menubutton(panel,text="Open disc")
        disc_menu = tk.Menu(open_disc, tearoff=False)
        disc_menu.add_command(label="Open CD image…", command=self.open_disc_image)
        disc_menu.add_command(label="Open DVD navigation file…", command=self.open_dvd_file)
        disc_menu.add_command(label="Open DVD folder…", command=self.open_dvd_folder)
        disc_menu.add_command(label="Open DVD image…", command=self.open_video_disc_image)
        open_disc.configure(menu=disc_menu)
        self.disc_menu = disc_menu
        if disc_mounts.supports_native_drives():
            disc_menu.add_separator()
            self.mount_menu = tk.Menu(disc_menu, tearoff=False)
            disc_menu.add_cascade(label="Optical drives and discs", menu=self.mount_menu)
            self.update_mount_menu()
        open_disc.grid(row=2,column=2)
        self.batch_views = ttk.Notebook(panel)
        self.input_view = ttk.Frame(self.batch_views)
        self.activity_view = ttk.Frame(self.batch_views)
        self.batch_views.add(self.input_view, text="Files")
        self.batch_views.add(self.activity_view, text="Activity")
        self.batch_views.grid(row=3,column=0,columnspan=3,sticky="nsew")
        self.listbox = tk.Listbox(self.input_view, selectmode="extended", height=5)
        self.listbox.bind("<<ListboxSelect>>", self.remember_cd_selection)
        self.listbox.pack(fill="both", expand=True)
        self.file_drop_hint = None
        if register_file_drop(root, self.listbox, self.add_dropped_files):
            self.file_drop_hint = ttk.Label(self.input_view, text="Drop files here")
            self.file_drop_hint.pack(anchor="w")

        self.destination_label=ttk.Label(panel,text="Save to")
        self.destination_label.grid(row=4,column=0,sticky="w")
        self.destination_field=ttk.Entry(panel,textvariable=self.destination)
        self.destination_field.grid(row=4,column=1,sticky="ew")
        self.choose_button=ttk.Button(panel,text="Choose",command=self.choose)
        self.choose_button.grid(row=4,column=2)
        self.run_button = ttk.Button(panel,text="Process files",command=self.start)
        self.run_button.grid(row=5,column=0,sticky="w")
        ttk.Label(panel,textvariable=self.status,wraplength=360).grid(row=5,column=1,columnspan=2,sticky="w")
        filters = ttk.Frame(self.activity_view)
        filters.pack(side="top", fill="x")
        self.activity_media = tk.StringVar(filters, "All media")
        self.activity_status = tk.StringVar(filters, "All statuses")
        for label, value, choices in (("Media", self.activity_media, MEDIA_TYPES),
                                       ("Status", self.activity_status, ("All statuses", *STATES))):
            ttk.Label(filters, text=label).pack(side="left", padx=(0, 4))
            field = ttk.Combobox(filters, textvariable=value, values=choices, state="readonly", width=14)
            field.pack(side="left", padx=(0, 8))
            field.bind("<<ComboboxSelected>>", lambda event: self.refresh_activity())
        self.activity = ttk.Treeview(self.activity_view, columns=("state", "savings", "result", "progress", "fps"), height=5)
        self.activity.heading("#0", text="File")
        self.activity.column("#0", width=128)
        for key, label, width in (("state", "Status", 85), ("savings", "Size saved", 75), ("result", "Result", 117),
                                  ("progress", "Progress", 62), ("fps", "Speed", 65)):
            self.activity.heading(key, text=label)
            self.activity.column(key, width=width)
        activity_actions = ttk.Frame(self.activity_view)
        activity_actions.pack(side="bottom", anchor="e")
        ttk.Button(activity_actions, text="View log", command=self.open_file_log).pack(side="left")
        ttk.Button(activity_actions, text="Cancel selected", command=self.cancel_selected).pack(side="left")
        ttk.Button(activity_actions, text="Cancel queued", command=self.cancel_queued).pack(side="left")
        clear_button = ttk.Button(activity_actions, text="Clear finished", command=self.clear_finished)
        clear_button.pack(side="left")
        self.activity.pack(fill="both", expand=True)
        self.activity.bind("<Double-1>", self.open_activity_result)
        self.live_preview = desktop_video_controls.PreviewImage(self.activity_view)
        self.client = None
        self.connected = None
        self.busy = False
        self.resume_requested = False
        self.state_lock = threading.Lock()
        self.local_cancellations = {}
        self.transfer_cancellations = {}
        self.history = None
        try:
            self.history = DesktopActivity()
            saved = self.history.restore()
            if saved_server := self.history.last_server():
                self.server.set(saved_server)
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            if self.history is not None:
                self.history.close()
            self.history = None
            self.status.set(f"Could not open desktop activity: {exc}")
            self.run_button.state(["disabled"])
            clear_button.state(["disabled"])
        else:
            self.refresh_activity(saved)
            queued = [job for job in saved if job["state"] == "Queued" and job["mode"] in LOCAL_CONVERTERS]
            if queued:
                self.start_local(queued)
        root.after(100,self.poll)
        if disc_mounts.supports_native_drives():
            root.after(0, self.refresh_mounts)
        if self.history is not None:
            self.connect()

    def show_video_profile(self):
        data=self.video_formulas[self.video_formula.get()]
        desktop_video_controls.show_profile(data,self.video_fields)
        extension = (data.get("Container") or "mkv").lower()
        self.video_container.set(next((label for label, suffix in desktop_video.CONTAINERS.items()
                                       if suffix == extension), "MKV"))
        self.video_webm_audio.set(data.get("ConvertIncompatibleWebMAudio") is True)
        extras = data.get("Extras")
        for key, value in self.video_extras.items():
            value.set(isinstance(extras, dict) and extras.get(key) is True)
        self.refresh_video_container()
        self.video_pattern.set(data.get("RenameCustomPattern","") if data.get("RenamePattern")=="Custom"
                               else data.get("RenamePattern") or "")

    def refresh_video_container(self, event=None):
        container = desktop_video.CONTAINERS[self.video_container.get()]
        for widget in self.video_encoding_widgets:
            if container == "gif":
                widget.grid_remove()
            else:
                widget.grid()
        if container == "webm":
            if event is not None:
                self.video_webm_audio.set(True)
            self.webm_audio_option.grid()
            codecs = (*desktop_video.WEBM_VIDEO_CODECS, "copy")
        else:
            self.webm_audio_option.grid_remove()
            codecs = tuple(desktop_video.VIDEO_CODECS)
        self.video_widgets["Codec"].configure(values=codecs)
        if container == "webm" and self.video_fields["Codec"].get().lower() not in codecs:
            self.video_fields["Codec"].set("vp9")

    def edit_video_tracks(self):
        key = self.video_formula.get()
        profile = self.video_formulas[key]
        settings = desktop_video_controls.LocalVideoTrackSettings(self.root,profile).result
        if settings:
            self.video_formulas[key] = {**profile, **settings}

    def edited_video_formula(self):
        container = desktop_video.CONTAINERS[self.video_container.get()]
        if container == "gif":
            profile = {"ScaledResolution": self.video_fields["ScaledResolution"].get(),
                       "FrameRate": float(self.video_fields["FrameRate"].get())}
            return {"Container": container, "Video": {"Profiles": [profile]}}
        data = {**self.video_formulas[self.video_formula.get()], "Container": container}
        extras = data.get("Extras")
        extra_options = {key: value.get() for key, value in self.video_extras.items()}
        if isinstance(extras, dict) or any(extra_options.values()):
            data["Extras"] = {**(extras if isinstance(extras, dict) else {}), **extra_options}
        if container == "webm":
            data["ConvertIncompatibleWebMAudio"] = self.video_webm_audio.get()
        return desktop_video_controls.read_profile(data, self.video_fields)

    def open_server_formula(self):
        uid=self.formulas.get(self.formula.get())
        server=self.server.get().rstrip("/")
        if self.busy or not uid or server!=self.connected:
            self.status.set("Connect and choose a formula.")
            return
        open_request=self.client.open if self.client else urllib.request.urlopen
        def fetch():
            try:
                with open_request(server+"/formula-export/"+uid,timeout=10) as response:
                    document=json.load(response)
                self.events.put(("formula",(server,document)))
            except Exception as exc:
                self.events.put(("connection-error",(server,str(exc))))
        threading.Thread(target=fetch,daemon=True).start()

    def open_formula(self):
        selected=filedialog.askopenfilename(filetypes=[("Hellfiles formula","*.json"),("All files","*")])
        if not selected:
            return
        try:
            self.load_formula(json.loads(Path(selected).read_text(encoding="utf-8-sig")))
        except (ValueError,OSError,TypeError) as exc:
            self.status.set(str(exc))

    def load_formula(self,document):
        if not isinstance(document,dict) or not isinstance(document.get("Data"),dict):
            raise ValueError("Choose an exported Hellfiles formula")
        data=document["Data"]
        kind=document.get("MediaType")
        pattern=data.get("RenameCustomPattern") if data.get("RenamePattern")=="Custom" else data.get("RenamePattern")
        if kind in ("Audio",2):
            codec=str(data.get("Codec","")).lower()
            if codec not in local_formulas.AUDIO_CODECS:
                raise ValueError("Unsupported audio formula codec")
            values=[(self.codec,codec),(self.bitrate,data.get("BitrateKbps") or "Automatic"),
                    (self.sample_rate,data.get("SampleRate") or "Automatic"),(self.pattern,pattern or "")]
            mode="Local audio"
        elif kind in ("Image",3):
            fmt=str(data.get("Format","")).upper()
            fmt={"JPG":"JPEG","ICON":"ICO","WEBP":"WebP"}.get(fmt,fmt)
            resize=data.get("ResizeMode","Off")
            if isinstance(resize,int) and 0 <= resize <= 4:
                resize=("Off","Fill","Contain","Cover","Pad")[resize]
            if fmt not in local_formulas.IMAGE_FORMATS or resize not in local_formulas.RESIZE_MODES:
                raise ValueError("Unsupported image format or resize mode")
            values=[(self.image_format,fmt),(self.quality,data.get("Quality",85)),(self.resize,resize),
                    (self.width,data.get("ResizeWidth",512)),(self.height,data.get("ResizeHeight",512)),
                    (self.image_pattern,pattern or "")]
            mode="Local image"
        elif kind in ("Video",1) and str(data.get("Container","")).lower()=="gif":
            video=data.get("Video") or {}
            if not isinstance(video,dict):
                raise ValueError("Choose a GIF formula with video settings")
            profiles=video.get("Profiles") or [video]
            if not isinstance(profiles,list) or len(profiles)!=1 or not isinstance(profiles[0],dict):
                raise ValueError("Choose a GIF formula with one video profile")
            profile=profiles[0]
            resolutions={"Automatic":480,"Sd":480,"Hd720p":720,"FullHd1080p":1080,"Qhd1440p":1440,"Uhd4k":2160}
            resolution=profile.get("ScaledResolution") or profile.get("Resolution","Automatic")
            if resolution not in resolutions:
                raise ValueError("Unsupported GIF resolution")
            values=[(self.gif_height,resolutions[resolution]),(self.gif_rate,profile.get("FrameRate") or 12),
                    (self.gif_pattern,pattern or "")]
            mode="Animated GIF"
        elif kind in ("Video",1):
            desktop_video.profile_for(data)
            name=document.get("Name") or "Imported video formula"
            if name in self.video_formulas and self.video_formulas[name]!=data:
                name=f"{name} (imported)"
            self.video_formulas[name]=data
            self.video_selector["values"]=list(self.video_formulas)
            values=[(self.video_formula,name),(self.video_pattern,pattern or "")]
            mode="Local video"
        else:
            raise ValueError("Choose an audio, image or video formula.")
        for variable,value in values:
            variable.set(value)
        if mode=="Local video":
            self.show_video_profile()
        self.mode.set(mode)
        self.select_mode()
        self.status.set(document.get("Name") or "Formula loaded")
        if mode=="Local audio" and data.get("Normalization") not in (None,"None","Off",0):
            self.status.set(self.status.get()+" · Local audio uses the source loudness")

    def select_mode(self):
        mode=self.mode.get()
        for name,panel in (("Server",self.remote_panel),("Local video",self.video_panel),("Local audio",self.local_panel),("Local image",self.image_panel),("Animated GIF",self.gif_panel)):
            if ("Local audio" if mode=="Audio CD" else mode)==name:
                panel.grid()
            else:
                panel.grid_remove()
        if mode=="Audio CD":
            self.disc_options.grid()
        else:
            self.disc_options.grid_remove()
        self.show_inputs()
        self.update_destination()
        if not self.busy:
            self.status.set("Connected" if mode=="Server" and self.connected else "")

    def show_inputs(self):
        cd = self.mode.get() == "Audio CD"
        if self.file_drop_hint is not None:
            if cd:
                self.file_drop_hint.pack_forget()
            else:
                self.file_drop_hint.pack(anchor="w")
        self.listbox.configure(selectmode="multiple" if cd else "extended", exportselection=not cd)
        self.remove_button.grid_remove() if cd else self.remove_button.grid()
        self.listbox.delete(0, "end")
        if cd:
            for index, track in enumerate(self.disc_tracks):
                self.listbox.insert("end", self.track_label(track.number, track.title))
                if track.number in self.disc_selection:
                    self.listbox.selection_set(index)
        else:
            for path in self.paths:
                self.listbox.insert("end", str(path))
        self.update_rip_label()

    def select_cd_tracks(self, all_tracks):
        self.listbox.selection_clear(0, "end")
        if all_tracks:
            self.listbox.selection_set(0, "end")
        self.remember_cd_selection()

    def remember_cd_selection(self, event=None):
        if self.mode.get() == "Audio CD":
            self.disc_selection = {self.disc_tracks[i].number for i in self.listbox.curselection()}
            self.update_rip_label()

    def update_rip_label(self):
        label = "Process files"
        if self.mode.get() == "Audio CD":
            count = len(self.listbox.curselection())
            if count == len(self.disc_tracks) and count:
                label = "Rip CD"
            else:
                label = "Rip 1 track" if count == 1 else f"Rip {count} tracks"
        self.run_button.configure(text=label)

    def update_destination(self, event=None):
        cd_remote = self.mode.get()=="Audio CD" and self.disc_on_server.get()
        allowed = (self.mode.get()=="Server" and self.flow.get() in self.server_formulas) or cd_remote
        options = ("This computer", *self.server_outputs) if allowed else ("This computer",)
        self.target_picker["values"] = options
        self.disc_target_picker.configure(values=options,state="readonly" if cd_remote else "disabled")
        if self.target.get() not in options:
            self.target.set("This computer")
        on_server = self.target.get() != "This computer"
        self.destination_label["text"] = "Relative path" if on_server else "Save to"
        self.destination_field["textvariable"] = self.remote_path if on_server else self.destination
        self.choose_button.state(["disabled"] if on_server else ["!disabled"])

    def login(self):
        username=simpledialog.askstring("Hellfiles","Username",parent=self.root)
        if not username:return
        password=simpledialog.askstring("Hellfiles","Password",show="*",parent=self.root)
        if password is None:return
        self.connect((username,password))

    def connect(self,credentials=None):
        server = self.server.get().rstrip("/")
        def fetch():
            try:
                client=batch.session(server,*credentials) if credentials else None
                open_request=client.open if client else urllib.request.urlopen
                with open_request(server+"/api",timeout=10) as r:
                    data=json.load(r)
                self.events.put(("flows",(server,data,client)))
            except Exception as exc:
                self.events.put(("connection-error",(server,str(exc))))
        self.connected=None
        self.client=None
        threading.Thread(target=fetch,daemon=True).start()

    def add(self):
        if self.mode.get()=="Audio CD":
            self.open_disc_image()
            return
        self.add_files(filedialog.askopenfilenames())

    def add_files(self, files):
        added = False
        if files:
            self.batch_views.select(self.input_view)
        for file in files:
            path = Path(file)
            if path not in self.paths:
                self.paths.append(path)
                self.listbox.insert("end", file)
                added = True
        return added

    def add_dropped_files(self, files):
        if self.busy or self.mode.get() == "Audio CD":
            return False
        return self.add_files([file for file in files if Path(file).is_file()])

    def remove(self):
        files = self.disc_tracks if self.mode.get()=="Audio CD" else self.paths
        for i in reversed(self.listbox.curselection()):
            del files[i]
            self.listbox.delete(i)
        self.remember_cd_selection()

    def refresh_mounts(self):
        def scan():
            self.events.put(("disc-mounts", disc_mounts.mounted_media()))

        threading.Thread(target=scan, daemon=True).start()

    def update_mount_menu(self):
        self.mount_menu.delete(0, "end")
        if not self.mounts:
            self.mount_menu.add_command(label="No optical drives or discs", state="disabled")
        for mount in self.mounts:
            self.mount_menu.add_command(label=f"{mount.label} · {mount.kind}",
                                        command=lambda path=mount.path: self.select_mount(path))

    def select_mount(self, path):
        if self.busy:
            return
        self.close_mounted_disc()
        self.selected_mount = path
        self.sync_mounted_disc()

    def close_mounted_disc(self):
        self.mount_request = None
        if self.mount_window is not None and self.mount_window.winfo_exists():
            self.mount_window.destroy()
        self.mount_window = None
        if isinstance(self.disc_model, disc_mounts.AudioDisc):
            self.disc_model = None
            self.disc_tracks = []
            self.disc_selection.clear()
            self.disc_lookup = None
            self.cue = None
            self.clear_disc_cover()
            self.show_inputs()
        self.opened_mount = None

    def sync_mounted_disc(self):
        if self.selected_mount is None or self.busy:
            return
        mount = next((candidate for candidate in self.mounts if candidate.path == self.selected_mount), None)
        if mount == self.opened_mount:
            return
        self.close_mounted_disc()
        self.opened_mount = mount
        if mount is None:
            self.status.set("Disc removed")
            return
        if mount.kind == "Blu-ray":
            self.status.set("Blu-ray detected")
            return
        if mount.kind not in {"DVD", "Audio CD"}:
            self.status.set(f"{mount.label} · {mount.kind}")
            return

        request = self.mount_request = object()

        def open_disc():
            try:
                if mount.kind == "Audio CD":
                    disc = disc_mounts.open_audio(mount)
                else:
                    disc = disc_mounts.open_dvd(mount)
            except (OSError, ValueError) as exc:
                self.events.put(("open-mounted-disc", (request, mount, None, str(exc))))
            else:
                self.events.put(("open-mounted-disc", (request, mount, disc, "")))

        self.status.set(f"Reading {mount.label}…")
        threading.Thread(target=open_disc, daemon=True).start()

    def show_mounted_disc(self, request, mount, disc, error):
        if request is not self.mount_request or mount != self.opened_mount:
            return
        if not mount.present():
            self.close_mounted_disc()
            self.status.set("Disc removed")
        elif error:
            self.status.set(error)
        elif mount.kind == "Audio CD":
            self.show_audio_disc(mount.path, disc)
        else:
            self.mount_window = self.show_dvd(disc)
            self.status.set(mount.label)

    def open_dvd_file(self):
        source = filedialog.askopenfilename(parent=self.root, filetypes=[("DVD navigation files", ("*.ifo", "*.IFO"))])
        if source:
            self.open_dvd(source)

    def open_dvd_folder(self):
        source = filedialog.askdirectory(parent=self.root)
        if source:
            self.open_dvd(source)

    def open_video_disc_image(self):
        types = ("*.iso", "*.ISO", "*.cue", "*.CUE", "*.bin", "*.BIN")
        source = filedialog.askopenfilename(parent=self.root, filetypes=[("DVD disc images", types)])
        if source:
            self.open_dvd(source)

    def open_dvd(self, source):
        try:
            image = Path(source).suffix.lower() in (".iso", ".cue", ".bin")
            open_disc = disc_dvd.open_image if image else disc_dvd.open_folder
            disc = open_disc(source)
        except (OSError, ValueError) as exc:
            self.status.set(str(exc))
            return None
        self.selected_mount = None
        self.close_mounted_disc()
        return self.show_dvd(disc)

    def show_dvd(self, disc):
        remote = None
        if self.connected and self.server.get().rstrip("/") == self.connected:
            remote = (self.connected, self.client, dict(self.server_outputs))
        profile = self.video_formulas.get(self.video_formula.get(), {})
        values = {key: field.get() for key, field in self.video_fields.items()}
        return desktop_dvd.DiscTitles(self.root, disc, self.destination.get(), self.history, remote,
                                      local_video=(profile, values))

    def open_disc_image(self):
        source = filedialog.askopenfilename(filetypes=[("Audio CD image",("*.cue","*.bin"))])
        if not source:
            return
        try:
            disc = disc_audio.open_cue(source)
            if not any(track.audio for track in disc.tracks):
                raise ValueError("This image has no audio tracks.")
        except (OSError,ValueError) as exc:
            self.status.set(str(exc))
            return
        self.selected_mount = None
        self.close_mounted_disc()
        self.show_audio_disc(source, disc)

    def show_audio_disc(self, source, disc):
        self.cue = Path(source).resolve()
        self.disc_model = disc
        self.disc_tracks = [track for track in disc.tracks if track.audio]
        self.disc_selection = {track.number for track in self.disc_tracks}
        self.disc_album = None
        self.disc_edits = {}
        self.clear_disc_cover()
        self.disc_releases = {}
        self.disc_release.set("")
        self.release_selector.configure(values=(),state="disabled")
        self.mode.set("Audio CD")
        self.select_mode()
        self.batch_views.select(self.input_view)
        label = disc.mount.label if isinstance(disc, disc_mounts.AudioDisc) else self.cue.name
        self.status.set(disc.title or label)
        self.find_disc_album()

    def find_disc_album(self):
        disc = self.disc_model
        if disc is not None:
            self.fetch_disc("disc-albums",lambda:self.musicbrainz.lookup(disc))

    def fetch_disc(self, action, fetch):
        disc = self.disc_model
        if disc is None or self.busy:
            return
        request = self.disc_lookup = object()
        self.status.set("Looking up the disc in MusicBrainz…")

        def lookup():
            try:
                found, error = fetch(), None
            except (OSError,ValueError) as exc:
                found, error = None, str(exc)
            self.events.put((action,(disc,request,found,error)))

        threading.Thread(target=lookup,daemon=True).start()

    def search_disc_album(self):
        if self.disc_model is None or self.busy:
            return
        defaults = self.disc_details()

        def check(fields):
            if not any(fields.values()):
                raise ValueError("Enter an album title or artist.")

        fields = DiscFields(self.root,"Find album",{"Album":defaults["Album"],"Artist":defaults["Artist"]},check).result
        if fields:
            self.fetch_disc("disc-search",lambda:self.musicbrainz.search(fields["Album"],fields["Artist"]))

    def apply_disc_album(self, event=None):
        album = self.disc_releases.get(self.disc_release.get())
        if album is None or self.disc_model is None:
            return
        if isinstance(album,disc_metadata.SearchHit):
            disc = self.disc_model
            self.fetch_disc("disc-edition",lambda:self.musicbrainz.release(disc,album.release))
            return
        self.use_disc_album(album)

    def use_disc_album(self, album):
        self.disc_album = album
        self.disc_edits = {}
        self.clear_disc_cover()
        original = {track.number:track for track in self.disc_model.tracks}
        matches = {number:(title,artist) for number,title,artist in album.tracks}
        positions = {track.number:i for i,track in enumerate((t for t in self.disc_model.tracks if t.audio),1)}
        for index,current in enumerate(self.disc_tracks):
            track = original[current.number]
            title,artist = matches.get(positions[current.number],(track.title,track.artist))
            self.disc_tracks[index] = replace(track,title=title,artist=artist)
        self.show_inputs()
        self.status.set(album.title)
        if album.cover_available:
            self.load_disc_cover(lambda:self.musicbrainz.cover(album.release))

    def clear_disc_cover(self):
        self.cover_request = None
        self.disc_cover = None
        self.cover_preview = None
        self.choose_cover_button.configure(image="",text="Choose cover")
        self.remove_cover_button.grid_remove()

    def choose_disc_cover(self):
        path = filedialog.askopenfilename(filetypes=[("Cover images",("*.png","*.jpg","*.jpeg"))])
        if not path:
            return

        def load():
            with Path(path).open("rb") as source:
                return disc_metadata.read_cover(source)

        self.load_disc_cover(load)

    def load_disc_cover(self, load):
        token = self.cover_request = object()

        def fetch():
            try:
                original = load()
                preview = disc_metadata.thumbnail(original) if original else None
                self.events.put(("disc-cover",(token,original,preview,None)))
            except (OSError,ValueError,subprocess.SubprocessError) as exc:
                self.events.put(("disc-cover",(token,None,None,str(exc))))

        threading.Thread(target=fetch,daemon=True).start()

    def show_disc_cover(self, token, original, preview, error):
        if token is not self.cover_request:
            return
        self.cover_request = None
        if original:
            self.disc_cover = original
            self.cover_preview = tk.PhotoImage(data=b64encode(preview).decode("ascii"),format="gif")
            self.choose_cover_button.configure(image=self.cover_preview,text="Change cover")
            self.remove_cover_button.grid()
        elif error and self.mode.get()=="Audio CD" and not self.busy:
            self.status.set(f"Could not load cover art: {error}")

    def save_disc_image(self):
        disc = self.disc_model
        if disc is None or self.busy:
            return
        chosen = filedialog.asksaveasfilename(defaultextension=".cue",filetypes=[("BIN/CUE disc image","*.cue")])
        if not chosen:
            return
        cancelled = self.disc_save_event = threading.Event()
        self.stop_image_button.grid()

        def save():
            cue,binary = disc_audio.save_image(disc,chosen,check=lambda:local_formulas.check_cancelled(cancelled.is_set),
                                               progress=lambda track:self.events.put(("status",f"Saving CD track {track:02d}…")))
            return f"Saved {cue.name} and {binary.name}"

        self.start_worker(save,show_activity=False)

    def stop_disc_image(self):
        if self.disc_save_event is not None:
            self.disc_save_event.set()

    def disc_result(self, action, disc, request, found, error):
        if request is not self.disc_lookup:
            return
        self.disc_lookup = None
        if disc is not self.disc_model or self.mode.get()!="Audio CD":
            return
        if not found:
            if not self.busy:
                self.status.set(f"MusicBrainz lookup failed: {error}" if error else "No MusicBrainz match")
            return
        if action == "disc-edition":
            self.use_disc_album(found)
            return
        self.disc_releases = {}
        for album in found:
            label = " · ".join(filter(None,(album.title,album.artist,album.year,album.country,getattr(album,"detail",""))))
            if label in self.disc_releases:
                label += f" · {album.release}"
            self.disc_releases[label] = album
        self.release_selector.configure(values=list(self.disc_releases),state="readonly")
        if action == "disc-albums":
            self.disc_release.set(next(iter(self.disc_releases)))
            self.apply_disc_album()
        else:
            self.disc_release.set("")
            self.status.set("Choose a matching edition.")

    def disc_details(self):
        album, disc = self.disc_album, self.disc_model
        details = {"Album":album.title if album else disc.title,"Artist":album.artist if album else disc.artist,
                   "Year":album.year if album else "", "Genre":"", "Disc":str(album.disc_number if album else 1)}
        details.update(self.disc_edits)
        return details

    def edit_disc_album(self):
        if self.disc_model is None or self.busy:
            return

        def check(fields):
            year, disc = fields["Year"],fields["Disc"]
            if year and (len(year)!=4 or not year.isascii() or not year.isdecimal()):
                raise ValueError("Enter a four-digit year or leave it blank.")
            if not disc.isascii() or not disc.isdecimal() or not 1 <= int(disc) <= 999:
                raise ValueError("Enter a disc number from 1 to 999.")

        fields = DiscFields(self.root,"Edit album details",self.disc_details(),check).result
        if fields:
            self.disc_edits = fields
            self.disc_lookup = None
            self.status.set(fields["Album"] or self.cue.name)

    def edit_disc_track(self):
        if self.mode.get()!="Audio CD" or self.busy:
            return
        if not self.disc_tracks:
            return
        selected = self.listbox.curselection()
        index = selected[0] if len(selected) == 1 else self.listbox.index("active")
        track = self.disc_tracks[index]
        fields = DiscFields(self.root,"Edit track",{"Title":track.title,"Artist":track.artist}).result
        if fields:
            self.disc_tracks[index] = replace(track,title=fields["Title"] or f"Track {track.number:02d}",
                                              artist=fields["Artist"])
            self.disc_lookup = None
            self.show_inputs()
            self.listbox.activate(index)

    def disc_job_options(self, track, audio_options):
        options = (track.number,track.title,track.start,track.stop,*audio_options)
        fields = self.disc_details()
        artist = track.artist or fields["Artist"]
        metadata = {"Album":fields["Album"],"AlbumArtist":fields["Artist"],"Artist":artist,"ArtistName":artist,
                    "Year":fields["Year"],"Genre":fields["Genre"],"Disc":int(fields["Disc"])}
        if isinstance(self.disc_model, disc_mounts.AudioDisc):
            return (*options, metadata, self.disc_model.mount.stamp)
        return (*options, metadata)

    @staticmethod
    def track_label(number, title):
        return f"{number:02d} {title}"

    @classmethod
    def job_name(cls, job):
        if job["mode"] == "Audio CD":
            number,title,*_ = json.loads(job["options"])
            return cls.track_label(number,title)
        return Path(job["source"]).name

    def choose(self):
        folder=filedialog.askdirectory()
        if folder:self.destination.set(folder)

    def start(self):
        flow=self.flows.get(self.flow.get())
        formula=self.server_formulas.get(self.flow.get())
        server=self.server.get().rstrip("/")
        if self.busy or self.history is None:return
        mode=self.mode.get()
        cd_remote = mode=="Audio CD" and self.disc_on_server.get()
        if cd_remote and server!=self.connected:
            self.status.set("Connect in Server mode before sending CD tracks.")
            return
        server_output=self.server_outputs.get(self.target.get()) if (mode=="Server" and formula) or cd_remote else None
        inputs = [self.disc_tracks[i] for i in self.listbox.curselection()] if mode == "Audio CD" else self.paths
        if mode == "Audio CD" and not inputs:
            self.status.set("Select at least one CD track.")
            return
        if not inputs or not (server_output or self.destination.get().strip()):
            self.status.set("Choose input files and an output folder.")
            return
        options = ()
        if mode=="Local video":
            try:
                options=(self.edited_video_formula(),self.video_pattern.get())
            except ValueError as exc:
                self.status.set(str(exc))
                return
        elif mode in ("Local audio","Audio CD"):
            try:
                def number(value):
                    return 0 if value.strip().lower() in ("","automatic") else int(value)
                options=(self.codec.get(),number(self.bitrate.get()),number(self.sample_rate.get()),self.pattern.get())
            except ValueError:
                self.status.set("Enter a numeric bitrate and sample rate or choose Automatic.")
                return
        elif mode=="Local image":
            try:
                size=(0,0) if self.resize.get()=="Off" else (int(self.width.get()),int(self.height.get()))
                options=(self.image_format.get(),int(self.quality.get()),self.resize.get(),*size,self.image_pattern.get())
            except ValueError:
                self.status.set("Enter numeric quality and dimensions.")
                return
        elif mode=="Animated GIF":
            try:
                options=(int(self.gif_height.get()),float(self.gif_rate.get()),self.gif_pattern.get())
            except ValueError:
                self.status.set("Enter a numeric height and frame rate.")
                return
        elif server!=self.connected or not (flow or formula):
            self.status.set("Connect to a server and choose a flow or formula, files and output folder.")
            return
        files=list(self.paths)
        dest=Path(self.destination.get()).expanduser()
        relative=self.remote_path.get() if server_output else ""
        try:
            if mode=="Audio CD":
                items = ((self.cue,self.disc_job_options(track,options),track.bytes)
                         for track in inputs)
                jobs = self.history.enqueue_items(items,mode,dest,cover=self.disc_cover,server=server if cd_remote else None,
                                                  server_delivery=bool(server_output))
            else:
                jobs = self.history.enqueue(files, mode, dest, options, server=server if mode == "Server" else None,
                                            server_delivery=bool(server_output),
                                            media_type=self.server_formula_media.get(formula))
        except (OSError, sqlite3.Error) as exc:
            self.status.set(f"Could not queue files: {exc}")
            return
        self.refresh_activity()
        if mode in LOCAL_CONVERTERS and not cd_remote:
            self.start_local(jobs)
            return

        if cd_remote:
            files = [Path(self.job_name(job)+".flac") for job in jobs]
        activity = dict(zip(files, jobs))
        transfers = {job["id"]:threading.Event() for job in jobs}
        self.transfer_cancellations = transfers
        observed = {}
        client=self.client
        output_label=self.target.get()

        def on_job(path, state, **details):
            with self.state_lock:
                self.report_activity(activity[path], state, **details)
            observed[path] = state

        def on_progress(path, state, percent, *, job_id=None, label=None, fps=None):
            self.report_progress(activity[path]["id"], state, percent, label, fps)

        def cancelled(path, key):
            return transfers[activity[path]["id"]].is_set()

        @contextmanager
        def prepare(path, is_cancelled):
            job = activity[path]
            name = self.job_name(job)
            on_job(path,"Preparing")
            with TemporaryDirectory(prefix="hellfiles-cd-upload-") as directory:
                try:
                    with local_formulas.capture_media_job(
                            lambda message,level:self.history.append_log(job["id"],message,level),is_cancelled,
                            lambda percent, label: self.report_progress(job["id"], "Preparing", percent, label)):
                        number,title,start,stop,_,_,_,_,metadata,*disc_source = json.loads(job["options"])
                        source = disc_audio.convert(Path(job["source"]),Path(directory),number,title,start,stop,
                                                    "flac",0,0,"",metadata,*disc_source,cover=self.history.cover(job["id"]))
                except local_formulas.ConversionCancelled as exc:
                    raise batch.TransferCancelled() from exc
                except (OSError,ValueError,subprocess.SubprocessError) as exc:
                    raise batch.PreparationFailed(f"{name}: {exc}") from exc
                yield source

        audio = None
        if cd_remote:
            codec,bitrate,sample_rate,pattern = options
            audio = {"Codec":codec,"BitrateKbps":bitrate,"SampleRate":sample_rate,
                     "RenamePattern":pattern,"PreserveArtwork":bool(self.disc_cover)}

        def process():
            try:
                batch.run(server,str(flow),files,dest,lambda path:self.events.put(("status",path)),
                          client=client,formula=None if cd_remote else formula,server_folder=server_output,
                          server_path=relative,on_job=on_job,cancelled=cancelled,audio=audio,
                          prepare=prepare if cd_remote else None, on_progress=on_progress, report_fps=True)
            except (Exception,SystemExit) as exc:
                for path in files:
                    if observed.get(path) in {None, "Preparing", "Uploading"}:
                        on_job(path, "Failed", error=str(exc))
                raise
            if server_output:
                self.events.put(("resume-server", None))
            return ("Queued for " + output_label) if server_output else "Saved outputs to " + str(dest)

        self.start_worker(process)

    def start_worker(self, process, *, show_activity=True):
        self.busy = True
        self.run_button.state(["disabled"])
        if show_activity:
            self.batch_views.select(self.activity_view)
        self.status.set("Processing…")

        def run():
            try:
                message = process()
            except (Exception, SystemExit) as exc:
                message = str(exc)
            self.events.put(("done", message))

        threading.Thread(target=run, daemon=True).start()

    def start_local(self, jobs):
        cancellations = {job["id"]:threading.Event() for job in jobs}
        self.local_cancellations = cancellations
        self.start_worker(lambda: self.process_local(jobs, cancellations))

    def process_local(self, jobs, cancellations):
        errors = []
        for job in jobs:
            path = Path(job["source"])
            name = self.job_name(job)
            cancelled = cancellations[job["id"]]
            with self.state_lock:
                if cancelled.is_set():
                    continue
                self.events.put(("status", "Processing " + name))
                self.events.put(("conversion-preview", None))
                self.report_activity(job, "Processing")
            def log(message, severity="Info"):
                self.history.append_log(job["id"], message, severity)
            try:
                log(f"Processing {name} with {job['mode']}")
                convert = LOCAL_CONVERTERS[job["mode"]]
                def report(percent, label, fps=None):
                    self.report_progress(job["id"], "Processing", percent, label, fps)

                def preview(frame):
                    if not cancelled.is_set():
                        self.events.put(("conversion-preview", frame))

                with local_formulas.capture_media_job(log, cancelled.is_set, report, frame_progress=report,
                                                      on_preview=preview):
                    extras = {"cover":self.history.cover(job["id"])} if job["mode"]=="Audio CD" else {}
                    output = convert(path, Path(job["destination"]), *json.loads(job["options"]), **extras)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                errors.append(f"{name}: {exc}")
                log(f"Failed: {exc}", "Error")
                self.report_activity(job, "Failed", error=str(exc))
            else:
                log(f"Completed: {output}")
                self.report_activity(job, "Completed", output=output)
        if errors:
            return "\n".join(errors)
        destinations = {job["destination"] for job in jobs}
        return "Saved outputs to " + next(iter(destinations)) if len(destinations) == 1 else "Saved outputs"

    def cancel_selected(self):
        self.cancel_jobs(self.activity.selection())

    def cancel_queued(self):
        if self.history is None:
            return
        try:
            jobs = visible_jobs(self.history.rows(), self.activity_media.get(), "Queued")
        except sqlite3.Error as exc:
            self.status.set(f"Could not read queued files: {exc}")
            return
        self.cancel_jobs((job["id"] for job in jobs), queued_only=True)

    def cancel_jobs(self, identifiers, *, queued_only=False):
        if self.history is None:
            return
        eligible = STATES["Queued"] if queued_only else (*STATES["Queued"], *STATES["Processing"])
        remote = []
        server, client = self.connected, self.client
        try:
            with self.state_lock:
                for key in identifiers:
                    job = self.history.job(key)
                    if job is None or job["state"] not in eligible:
                        continue
                    if job["mode"] == "Server" or job["server"] is not None:
                        transfer = self.transfer_cancellations.get(key)
                        if job["state"] in ("Uploading","Downloading") or not job["server_job"]:
                            if transfer is not None:
                                transfer.set()
                        elif server and server == job["server"]:
                            remote.append(job["server_job"])
                        continue
                    cancelled = self.local_cancellations.get(key)
                    if cancelled is None:
                        continue
                    if job["state"] == "Queued":
                        message = str(local_formulas.ConversionCancelled())
                        self.history.append_log(key, message, "Warning")
                        self.report_activity(job, "Failed", error=message)
                    cancelled.set()
        except sqlite3.Error as exc:
            self.status.set(f"Could not cancel the selected file: {exc}")
        if remote:
            def cancel_remote():
                for key in remote:
                    try:
                        if queued_only:
                            batch.cancel(server, key, client, queued_only=True)
                        else:
                            batch.cancel(server, key, client)
                    except (OSError, ValueError) as exc:
                        self.events.put(("status",f"Could not cancel the server job: {exc}"))
                self.events.put(("resume-server", None))

            threading.Thread(target=cancel_remote,daemon=True).start()

    def resume_server_activity(self):
        if self.busy or not self.resume_requested or not self.connected or self.history is None:
            return
        self.resume_requested = False
        server, client = self.connected, self.client
        try:
            records = {row["server_job"]:row for row in self.history.pending_server(server)}
        except sqlite3.Error as exc:
            self.status.set(f"Could not read pending server jobs: {exc}")
            return
        if not records:
            return
        transfers = {row["id"]:threading.Event() for row in records.values()}
        self.transfer_cancellations = transfers

        def on_job(path, state, *, job_id, **details):
            with self.state_lock:
                self.report_activity(records[job_id], state, job_id=job_id, **details)

        def on_progress(path, state, percent, *, job_id, label=None, fps=None):
            self.report_progress(records[job_id]["id"], state, percent, label, fps)

        def collect():
            jobs = [(key,Path(row["source"]),None if row["server_delivery"] else Path(row["destination"]))
                    for key,row in records.items()]
            batch.collect(server, jobs, lambda message:self.events.put(("status",message)), client, on_job=on_job,
                          cancelled=lambda path,key:transfers[records[key]["id"]].is_set(),
                          initial_states={key:row["state"] for key,row in records.items()},
                          on_progress=on_progress, report_fps=True)
            return "Server jobs updated"

        self.start_worker(collect)

    def report_activity(self, job, state, **details):
        self.history.update(job, state, **details)
        self.events.put(("activity", None))

    def report_progress(self, identifier, state, percent, label=None, fps=None):
        try:
            changed = self.history.set_progress(identifier, state, percent, label, fps)
        except sqlite3.Error:
            return
        if changed:
            self.events.put(("activity", None))

    def refresh_activity(self, rows=None):
        if self.history is None:
            return
        try:
            records = self.history.rows() if rows is None else rows
        except sqlite3.Error as exc:
            self.status.set(f"Could not read desktop activity: {exc}")
            return
        visible = visible_jobs(records, self.activity_media.get(), self.activity_status.get())
        shown = set(self.activity.get_children())
        identifiers = [job["id"] for job in visible]
        self.activity.delete(*(shown - set(identifiers)))
        for job in visible:
            key = job["id"]
            values = self.activity_values(job)
            if self.activity.exists(key):
                self.activity.item(key, values=values)
            else:
                self.activity.insert("", "end", iid=key, text=self.job_name(job), values=values)
        self.activity.set_children("", *identifiers)

    def open_activity_result(self, event):
        identifier = self.activity.identify_row(event.y)
        if not identifier or self.history is None:
            return
        try:
            job = self.history.job(identifier)
            if job is None:
                return
            if job["state"] == "Failed":
                self.open_file_log(identifier)
            elif job["state"] == "Completed" and job["output"]:
                folder = Path(job["output"]).resolve().parent
                if not folder.is_dir():
                    raise ValueError("The output folder is unavailable.")
                if sys.platform == "win32":
                    os.startfile(str(folder))
                else:
                    subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(folder)])
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.status.set(f"Could not open the result: {exc}")

    @staticmethod
    def activity_values(job):
        original, final = job["original_bytes"], job["final_bytes"]
        savings = f"{(original-final)/original:.1%}" if original and final is not None else ""
        result = Path(job["output"]).name if job["output"] else (
            job["result_label"] or job["error"] or job.get("progress_label") or "")
        progress = "" if job.get("progress") is None else f"{job['progress']}%"
        fps = job.get("fps")
        speed = f"{fps:.0f} fps" if fps is not None and job["state"] == "Processing" else ""
        return (job["state"], savings, result, progress, speed)

    def clear_finished(self):
        if self.history is None:
            return
        try:
            self.history.clear_finished(self.activity_media.get())
        except (OSError, sqlite3.Error) as exc:
            self.status.set(f"Could not clear finished files: {exc}")
            return
        self.refresh_activity()

    def open_file_log(self, identifier=None):
        selected = self.activity.selection()
        if self.history is None or not (identifier or selected):
            return
        try:
            record = self.history.job(identifier or selected[0])
            if record is None:
                return
            name = self.job_name(record)
            if not record["server_job"]:
                content = self.history.read_log(record["id"]) or record["error"]
                self.show_file_log(name, content)
                return
        except sqlite3.Error as exc:
            self.status.set(f"Could not read the job log: {exc}")
            return
        server, client = self.connected, self.client
        if server != record["server"] or server is None:
            self.show_file_log(name, "Connect to the server that processed this file to read its log.")
            return

        def fetch():
            try:
                text = batch.read_log(server, record["server_job"], client)
            except (OSError, ValueError) as exc:
                text = f"Could not read the server log: {exc}"
            self.events.put(("file-log", (name, text)))

        threading.Thread(target=fetch, daemon=True).start()

    def show_file_log(self, name, content):
        window = tk.Toplevel(self.root)
        window.title(f"Log · {name}")
        window.minsize(390,240)
        viewer = tk.Text(window, width=84, height=20, wrap="word")
        bar = ttk.Scrollbar(window, command=viewer.yview)
        viewer.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        viewer.pack(side="left", fill="both", expand=True)
        viewer.insert("1.0", content or "No log entries yet.")
        viewer.configure(state="disabled")

    def poll(self):
        activity_changed = False
        while not self.events.empty():
            action,value=self.events.get()
            if action=="flows":
                server,data,client=value
                if server!=self.server.get().rstrip("/"):continue
                self.connected=server
                self.client=client
                if self.history is not None:
                    try:
                        self.history.save_server(server)
                    except sqlite3.Error as exc:
                        self.events.put(("status", f"Could not save the server address: {exc}"))
                self.flows={f"{f['name']} (#{f['id']})":f["id"] for f in data["flows"]
                            if not f.get("compatibilityError") and
                            (f.get("originalAgent") or not isinstance(f["steps"],dict) or not f["steps"].get("nativeDraft"))}
                self.formulas={f"{f['name']} (#{f['uid'][:8]})":f["uid"] for f in data.get("formulas",[])}
                self.formula_selector["values"]=list(self.formulas)
                self.formula.set(next(iter(self.formulas),""))
                self.server_formulas={f"Formula · {f['name']} (#{f['uid'][:8]})":f["uid"]
                                      for f in data.get("formulas",[]) if f.get("serverReady")}
                self.server_formula_media = {item["uid"]: item.get("media") for item in data.get("formulas", [])}
                self.server_outputs={f"Server · {item['name']}":item["uid"] for item in data.get("fluxOutputFolders",[])}
                self.selector["values"]=[*self.flows,*self.server_formulas]
                self.flow.set(next(iter(self.flows),""))
                self.update_destination()
                if self.mode.get()=="Server" and not self.busy:
                    self.status.set("Connected")
                self.resume_requested = True
                self.resume_server_activity()
            elif action=="formula":
                server,document=value
                if server==self.server.get().rstrip("/") and not self.busy:
                    try:
                        self.load_formula(document)
                    except (ValueError,TypeError) as exc:
                        self.status.set(str(exc))
            elif action=="connection-error":
                server,message=value
                if server==self.server.get().rstrip("/") and self.mode.get()=="Server" and not self.busy:
                    self.status.set(message)
            elif action == "activity":
                activity_changed = True
            elif action == "resume-server":
                self.resume_requested = True
                self.resume_server_activity()
            elif action == "file-log":
                self.show_file_log(*value)
            elif action == "conversion-preview":
                self.show_conversion_preview(value)
            elif action in ("disc-albums","disc-search","disc-edition"):
                self.disc_result(action,*value)
            elif action == "disc-cover":
                self.show_disc_cover(*value)
            elif action == "disc-mounts":
                if self.mounts != value:
                    self.mounts = value
                    self.update_mount_menu()
                self.sync_mounted_disc()
                self.root.after(2000, self.refresh_mounts)
            elif action == "open-mounted-disc":
                self.show_mounted_disc(*value)
            else:
                self.status.set(value)
                if action=="done":
                    self.busy=False
                    self.show_conversion_preview(None)
                    self.disc_save_event = None
                    self.stop_image_button.grid_remove()
                    self.transfer_cancellations = {}
                    self.run_button.state(["!disabled"])
                    self.resume_server_activity()
        if activity_changed:
            self.refresh_activity()
        self.root.after(100,self.poll)

    def show_conversion_preview(self, frame):
        available = max(36, self.activity.winfo_height() - 4)
        if self.live_preview.set_frame(frame, available):
            self.live_preview.pack(side="right", before=self.activity, padx=(8, 0))
        else:
            self.live_preview.pack_forget()


if __name__=="__main__":
    window=tk.Tk()
    Desktop(window)
    window.mainloop()
