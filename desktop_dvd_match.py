"""Desktop selection of a TMDB match for an opened DVD."""

from queue import Empty, SimpleQueue
from threading import Thread
import tkinter as tk
from tkinter import ttk

import dvd_metadata


def search_in_background(query, year, titles, results):
    try:
        results.put((dvd_metadata.search(query, year, titles), None))
    except (OSError, ValueError) as exc:
        results.put(((), str(exc)))


class DiscMatchDialog(tk.Toplevel):
    def __init__(self, parent, disc, current, suggestions, use_match):
        super().__init__(parent)
        self.title("Find DVD match")
        self.transient(parent)
        self.disc = disc
        self.current = current
        self.use_match = use_match
        self.matches = ()
        self.results = SimpleQueue()
        name, year = dvd_metadata.clean_label(disc.label)
        query = current.filename if current else (f"{name} ({year})" if year else name)
        self.query = tk.StringVar(self, query)
        self.status = tk.StringVar(self)
        self.overview = tk.StringVar(self)
        frame = ttk.Frame(self, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        entry = ttk.Entry(frame, textvariable=self.query, width=48)
        entry.grid(row=0, column=0, sticky="ew")
        entry.bind("<Return>", self.search)
        self.search_button = ttk.Button(frame, text="Search TMDB", command=self.search)
        self.search_button.grid(row=0, column=1, sticky="e", padx=(6, 0))
        self.table = ttk.Treeview(frame, columns=("kind", "year", "runtime"), selectmode="browse", height=6)
        for key, label, width in (("#0", "Title", 228), ("kind", "Type", 72), ("year", "Year", 62),
                                  ("runtime", "Minutes", 70)):
            self.table.heading(key, text=label)
            self.table.column(key, width=width, stretch=key == "#0")
        self.table.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=8)
        self.table.bind("<<TreeviewSelect>>", self.select)
        self.table.bind("<Double-1>", lambda event: self.use())
        ttk.Label(frame, textvariable=self.overview, wraplength=430).grid(
            row=2, column=0, columnspan=2, sticky="w")
        ttk.Label(frame, textvariable=self.status, wraplength=430).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        footer = ttk.Frame(frame)
        footer.grid(row=4, column=0, columnspan=2, sticky="e", pady=(6, 0))
        self.use_button = ttk.Button(footer, text="Use match", command=self.use)
        self.use_button.pack(side="left")
        if current:
            ttk.Button(footer, text="Clear match", command=self.clear).pack(side="left", padx=(6, 0))
        ttk.Button(footer, text="Close", command=self.destroy).pack(side="left", padx=(6, 0))
        self.bind("<Escape>", lambda event: self.destroy())
        self.render(suggestions or ((current,) if current else ()))
        self.grab_set()
        entry.focus_set()
        if not self.matches and query:
            self.search()

    def render(self, matches):
        self.matches = matches
        self.table.delete(*self.table.get_children())
        for index, match in enumerate(matches):
            self.table.insert("", "end", iid=str(index), text=match.title,
                              values=("TV show" if match.kind == "tv" else "Movie", match.year or "",
                                      match.runtime or ""))
        if matches:
            self.table.selection_set("0")
        self.select()

    def search(self, event=None):
        if self.search_button.instate(("disabled",)):
            return
        query, year = dvd_metadata.split_year(self.query.get())
        if not query:
            self.status.set("Enter a movie or TV show title.")
            return
        self.render(())
        self.status.set("Searching TMDB…")
        self.search_button.state(["disabled"])
        Thread(target=search_in_background, args=(query, year, self.disc.titles, self.results), daemon=True).start()
        self.poll()

    def poll(self):
        try:
            matches, error = self.results.get_nowait()
        except Empty:
            self.after(100, self.poll)
            return
        self.search_button.state(["!disabled"])
        self.render(matches)
        self.status.set(error or ("" if matches else "No matching movies or TV shows."))

    def select(self, event=None):
        selected = self.table.selection()
        self.overview.set(self.matches[int(selected[0])].overview if selected else "")
        self.use_button.state(["!disabled" if selected else "disabled"])

    def use(self):
        selected = self.table.selection()
        if selected:
            self.use_match(self.matches[int(selected[0])])
            self.destroy()

    def clear(self):
        self.use_match(None)
        self.destroy()
