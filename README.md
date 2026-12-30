# Noctiflux

Noctiflux processes files for you. It watches folders, runs each new file through a **blueprint**, and delivers the result. A blueprint is a set of steps. Each step is an **element** (copy a file, check a codec, encode video, send a notification), every element ends in a named **outcome** such as Yes or No, and each outcome leads to the next step.

The console has a dashboard of current work and results, a page for blueprints, watched libraries with a guided setup, a queue, reports, scheduled tasks, webhooks, drop forms for outside submissions, and processing agents on other machines.

The first time an account opens the console, a walkthrough offers to show every page it can use. Administrators are also shown the settings. The Blueprint editor has its own short tour. **Skip the tour** closes it for good, and **Walkthrough** in the side menu or the editor starts it again.

**Search** (Ctrl+K) finds any page, setting or action by name. **Theme** changes the colors of the console and the Blueprint editor. The console's colors are roles in `theme.css`; pages use the roles and never a color of their own. The bundled IBM Plex fonts are under the SIL Open Font License (`fonts/LICENSE`).

### Language

Everybody chooses their own language with **Language** in Settings. The choice follows the account to other devices. An administrator also chooses the language of the server there: it is used on the sign-in page, on the submission portal and for everybody who has not chosen one.

Noctiflux comes in English, German, Spanish, French, Italian, Portuguese, Dutch, Polish, Japanese, Korean and Chinese. Several have a regional version: English for the United States and the United Kingdom, Spanish for Spain and Mexico, French for France and Canada, German for Germany and Switzerland, Portuguese for Brazil and Portugal, and Chinese in simplified and traditional characters. Dates and numbers follow the language. Most error messages of the server, its log files, its e-mails and the Workshop's own console stay in English.

To add a language or change words, put a file such as `languages/sv.json` in the data folder: `{"name": "Svenska", "texts": {"Queue": "Kö", "{} selected": "{} valda"}}`. The keys are the English texts, and what is missing stays in English.

- `{}` stands for a part that changes. Where another order reads better, use `{1}` and `{2}`.
- A regional version names the language it starts from and holds only what differs: `{"name": "Español (Argentina)", "base": "es", "texts": {…}}`.
- A file for a language that comes with Noctiflux adds to it and wins over it.

### Install it as an app

Chrome, Edge and other browsers can install the console as an app from their address bar or menu; on an iPhone or iPad use **Add to Home Screen**. Browsers offer this only when the console is opened over HTTPS, or on the computer that runs it. The app always needs the server: nothing is kept on the device.

### Panels, layouts and the look

The Dashboard, the Queue and the side panels of the Blueprint editor can be arranged:

- **Move** a panel by dragging its title, **resize** it by dragging its corner (in the editor, its edge). The buttons in its title do the same from a menu or with the arrow keys, and also **fold** it, **hide** it or open it **in its own window**. A panel returns to its place when that window closes. Needs attention can be folded but not hidden.
- **Layout** in the top bar lists the layouts of the page. Save an arrangement under a name, switch, undo, reset, and export or import layouts as a file. Its **Panels** list brings hidden panels back.
- **Look and density** (under Theme, or in the side menu under Appearance) sets the theme, accent color, text size, density, corners, page width and motion, and can hide panel titles and button names. Hidden names stay available to screen readers.
- Ctrl+\\ switches the side menu between names and icons, and Ctrl+Shift+\\ hides it.

Layouts and the look are kept with the account and follow it to other devices. The size of the side menu belongs to the device. On small screens the panels stand in one column and can be folded, hidden, and moved up or down.

## Blueprints

Open **Blueprint editor** in the console (`/blueprints/editor`). The editor shows one blueprint three ways:

- **Canvas**: steps as cards, joined by lines. Press the dot beside an outcome to choose the next step from a list that starts with likely ones, or drag the dot to another step. Point at a line to add a step in between or to remove the line. Drag the canvas to move around, and zoom with Ctrl and the wheel or the buttons in the corner. **Fit** shows everything, and **Tidy** lays the steps out left to right.
- **Outline**: the same steps as an indented tree, one branch per outcome.
- **Rules**: the same steps as sentences, such as "When Is HEVC gives No, go to Encode: Begin". Change a route by choosing a step from the list.

A new blueprint asks what it should work on, or starts from a copy of one you have. Click an element in the list on the left to add it after the selected step, or drag it onto the canvas or onto a line. The search also looks at what the settings of an element say.

Select a step to change its name, its settings (each with a short explanation) and where its outcomes lead. **File detail** beside a text puts in something about the file, such as its name or size. A setting that is still needed is marked, and the step shows a **!** on the canvas. Every step also has an **On error** route.

Shift with a click or a drag selects several steps, to move, copy, duplicate or remove together. Copied steps can be pasted into another blueprint. Right-click a step for everything you can do with it. **More → Keyboard shortcuts** lists the keys.

**Check** lists problems such as a missing source step or a step that nothing leads to; the number beside it is there before you press it. **Save** stores a new revision. **More** duplicates, imports, exports and deletes a blueprint.

A blueprint has one of four kinds: **Process** (handles files), **Failure handler** (runs when a job fails), **Module** (a reusable part called from other blueprints) and **Drop form** (published to the submission portal). Every blueprint needs exactly one source step.

### Blueprint files

A blueprint is saved and exchanged as JSON:

```json
{"format": "noctiflux.blueprint", "name": "Video to HEVC", "kind": "process", "enabled": true,
 "steps": [
  {"id": "a1", "element": "video.input", "at": [96, 96], "routes": {"Done": "a2"}},
  {"id": "a2", "element": "video.is_hevc", "title": "Already there?", "at": [360, 96], "routes": {"No": "a3"}},
  {"id": "a3", "element": "library.deliver", "at": [624, 96]}
 ]}
```

`element` is an identifier in the form `area.action`. `routes` maps an outcome name to the `id` of the next step, and `on_error` names the step to run if this one fails. An outcome without a route ends the blueprint there. `settings` holds the element's settings, named in lower case with underscores, such as `destination_path`. Text settings can mention job variables in braces, for example `{library.path}/{file.stem}.mkv`. A saved blueprint also carries its `id` (a UUID) and `revision`.

### Blueprint routes

The console and the signed API serve the same routes. In the console they are under `/blueprints` and need the Flows permission. In the signed API they are under `/api/blueprints`.

| Request | Result |
| --- | --- |
| `GET /blueprints` | Summaries of all saved blueprints |
| `GET /blueprints/elements` | Every element with its group, outcomes, settings and help |
| `GET /blueprints/variables` | The job variables a setting can mention, such as `file.path` |
| `GET /blueprints/<id>` | One blueprint |
| `POST /blueprints` | Save a blueprint. With an `id` it becomes a new revision |
| `DELETE /blueprints/<id>` | Delete a blueprint that is not in use |

Errors come back as `{"error": "..."}` with status 400, 404 or 409.

### Scripts in blueprints

JavaScript in a script element receives three objects:

- `log`: `log.info(text)`, `log.warn(text)`, `log.error(text)`, `log.debug(text)` write to the job log.
- `job`: the running job, with members in lower case such as `job.working_file`, `job.working_file_name`, `job.get_tool_path(name)` and `job.fail(reason)`.
- `vars`: job variables by name: `vars.get("file.path")`, `vars.set(name, value)`, `vars.has(name)`, `vars.remove(name)`.

`vars.get` also reads inside a stored object with a dotted name, and `vars.names()` lists every variable.

Scripts also get these helpers:

- `notify(title, message, level)` records a notification. `level` is `info`, `success`, `warning` or `error`.
- `cache.get(key)` and `cache.set(key, value, minutes)` keep a value between runs. `minutes` is optional.
- `noctiflux.status()` answers the queue counts.

Blueprint scripts also get `files` and `http`, described below. Their `files` reaches the job's working folder and every enabled watched library, on the worker that runs the job. A worker's path mappings are applied to the library folders, and a relative path belongs to the working folder. Their `http` can call any host the outbound guard allows.

Webhook scripts get `request` (`method`, `path`, `ip`, `content_type`, `json`, `form`, `body`, `query`, `headers`), `response` (`response.status = 201`, `response.set_header(name, value)`), `log`, `vars`, `notify` and `noctiflux` (`status()`, `process_file(path)`), and two more helpers:

- `files`: `read_text`, `write_text`, `read_bytes`, `write_bytes`, `exists`, `info`, `list(folder, {recursive, pattern})`, `copy`, `move`, `remove(path, {recursive})` and `make_folder`. In a webhook script, paths must be inside an enabled watched library. A file read or written this way can be up to 8 MiB.
- `http`: `http.get(url, options)`, `http.post(url, options)` and `http.request({method, url, headers, body})`. The answer has `status`, `ok`, `headers`, `text` and `json()`. A webhook script can only call the origins allowed for that webhook. Shell scripts call `Job_SetWorkingFile "<path>"` (PowerShell: `$Job.SetWorkingFile($path)`) to hand a new file to the next step.

Return the number of the outcome to follow, starting at 1.


## Run

Use Python 3.11 or later on macOS or Linux. Install FFmpeg and FFprobe on each machine that needs media operations. Available operations depend on the tools present at startup.

```sh
NOCTIFLUX_DATA="$HOME/.local/share/noctiflux/data" NOCTIFLUX_DROP_PORT=59157 python3 app.py
```

Open the [desk](http://127.0.0.1:8787). Use the Drop forms page to publish selected blueprints and open the separate submission portal. By default, the desk binds to localhost on port 8787 and FileDrop uses the following port. Set PORT and NOCTIFLUX_DROP_PORT to override these. Use a free port for each. Without NOCTIFLUX_DATA, the server uses the data directory next to app.py.

### Windows server

The standalone server has been tested with Python 3.15 on Windows 11 ARM64. Run it from the extracted Noctiflux directory in PowerShell.

```powershell
$env:NOCTIFLUX_DATA = Join-Path $env:LOCALAPPDATA 'Noctiflux\data'
$env:NOCTIFLUX_DROP_PORT = '59157'
python app.py
```

The Windows build supports the desk, local uploads, watched file and folder discovery, library output delivery, Batch and PowerShell failure blueprints, service logs, database snapshots, and console and offline restore. Install `python -m pip install -r requirements-library-events.txt` for native Windows library events. JavaScript webhooks and their file streams require Node.js on the server's PATH.

## Processing

- A linear blueprint transforms the current working file in order. A graph can test conditions, set job-local variables, branch, join, and call a saved module. Jobs capture the blueprint and referenced modules when submitted.
- Library scans find eligible files according to filename, size, timestamps, weekly schedules, and stability settings. Configure a destination to deliver results into a directory. The skip and numbered-copy collision policies protect existing files, also when a blueprint delivers through its own **Deliver to Library** step. In the New location mode finished files keep the subfolder they had in the library. A blueprint with a Deliver to Library step only moves a file it has nothing to do for when that outcome is connected to the step too. Delivery uses hard links on POSIX and file-handle renames on Windows.
- A folder-input library queues each immediate child folder as one job. Its size filter measures files across that folder's tree, and its age filters use whole seconds.
- On Linux, creation filters and workflow date variables use the earlier of last write and status change.
- Native filesystem events detect changes between library scans. On Linux and in Docker they need no setup. On macOS and Windows, install the watcher with `python3 -m pip install -r requirements-library-events.txt` before starting Noctiflux. When Linux allows too few watched folders (`fs.inotify.max_user_watches`), the regular scan finds the rest. **Disable file system events** in a library’s Scan settings leaves scheduled scans enabled.
- Automatic file discovery checks read/write access and skips exclusively locked files. Enable **Skip file access tests** for readable sources that cannot be opened for writing. **File detection interval** delays the access check for files modified in the last ten seconds. **Minimum seconds since last write** controls the library’s independent minimum age.
- Video, Audio and Image libraries can filter incoming media by codec. Video libraries can also match resolution. Video and audio duration limits use minutes, and image dimension limits use pixels. These filters apply to scheduled scans and filesystem events.
- **Downloads directory** queues a successfully processed path when it is rediscovered, including a same-size download. **Ignore file size changes** keeps existing records on other libraries. Ordinary completed files use a size allowance of 0.5% of the prior size, with a 32-byte floor and 10 MiB cap.
- A library can hold newly queued files for a set number of minutes, choose a processing order, and limit simultaneous jobs across workers. Set **Max runners** to zero for unlimited. A held file shows its release time in the queue and can be released without bypassing its schedule.
- The default server runs one local processing worker. The desk accepts 0–100 local runners. Polling workers accept `--runners 1` through `--runners 100` per node. The queue view controls concurrency, pauses new dispatches, cancels queued files and stops active local jobs at operation boundaries, reprocesses terminal jobs, and displays event logs.
- The Queue shows progress from FFmpeg Builder Executor, List Iterator, Folder Iterator and element plugins. Iterators advance as their child blueprints finish. The signed `GET /api/status` route answers `queued`, `processing`, `done`, `elapsed_seconds` and the running `files`, each with the same percentage as `step_percent`.
- Live job details show the iterator item and child element, FFmpeg's estimated time remaining and encoding statistics, and custom details from element plugins. Custom details can contain typed JSON values and stay visible for the requested number of steps or until they expire.
- FileDrop serves published blueprints on a separate loopback port. Each submission gets its own private receipt. The desk administrator can see all jobs.
- Reports include filters by blueprint, status, filename, and date, measured input/output sizes, elapsed time, and CSV export. Tasks support weekly schedules and file events.
- Installed plugins can record running totals and integer samples during a blueprint. Image File, Video File, and Comic Converter populate their format and media counters automatically. Read the named series through the signed `/api/statistics/counts/{name}` and `/api/statistics/samples/{name}` routes.
- FFmpeg Builder Executor records the `Encoder` and `Decoder` running totals for recognized encode attempts. Video Encode Optimized and its manual variant publish accepted trials to the `VMAF` series when they choose encoding settings.
- VMAF scoring uses the HD or 4K model selected for the source. Set the `FFmpegVMAF` variable to use a separate local scoring executable. A connected Workshop can measure the samples, with local scoring available if the Workshop fails or returns an unusable score.
- The Queue shows sample extraction, the compression setting under test, sample progress, and local VMAF scoring as the optimizer runs.
- Stopping a job during Video Encode Optimized or its manual variant stops local sample processing and requests cancellation of any active queued Workshop score.

The Repository tab stores checksum-verified versions of named resources and blueprint templates. Templates capture their modules and recreate them when instantiated. The reports view can export stored media stream measurements even after the source file is unavailable.

**Shared collections** (administrators) exchange templates and resources with other people. **Save a collection** makes one JSON file that you can put on a website or into a public code repository. **Add collection** takes the address of such a file and shows what is in it. Nothing is taken over until you pick it, and what you pick is stored as a new version beside your own. Templates that contain scripts are marked, because scripts run with the rights of the server.

### Try failed files again

A library can try a failed file again by itself, for example when a network share was gone for a moment. Set **New attempts after a failure** and the minutes before the first one under **Scan settings**. Every next attempt waits twice as long, up to a day. Until then the file is on hold in the queue with the reason beside it, and **Release hold** starts it at once. Failure blueprints, tasks and reports only see the failure when no attempt is left. A file that a **Fail** element stops is not tried again.

### Decide when files are processed

- **Wait for other libraries**: under **Scan settings** a library can wait until other libraries have no more files in progress or ready to start. Failed files, files on hold and libraries that are off do not keep it waiting. A file you start by hand does not wait.
- **Load and heat**: the pause rules on the **Safeguards** page can stop further files from starting while the processor is busy, or while the processor or graphics card is hot. Files start again when the value is more than 5 below the limit. Only the server itself is measured, every 20 seconds, not its workers. The temperature comes from Linux's own sensors or `nvidia-smi`; if there are none, the page says so. In a container the load is that of the container's own view of the machine.
- **Speed limits**: the same form limits how many megabytes are downloaded and uploaded in a second, together for all files. It covers downloads by blueprints, storage connections, model downloads and Nextcloud uploads, not external programs such as yt-dlp, rclone or your scripts. For a worker on another machine set `NOCTIFLUX_DOWNLOAD_LIMIT` and `NOCTIFLUX_UPLOAD_LIMIT` in megabytes.
- **Cron text**: a task can start at times written like `30 3 * * 1-5` (minute, hour, day of the month, month, day of the week), in the time zone you choose. Choose **Cron text** in the task's schedule.

### Keep your originals safe

The **Safeguards** page (administrators) collects what protects your files. The Dashboard says under **Needs attention** when something there waits for you.

- **Trial run**: runs a blueprint on a private copy of one file and shows the size before and after, the log and the result. For video and sound it can take a sample of one or five minutes from the middle. Your file is never touched. Steps that would change, send or start something elsewhere are skipped, take their first outcome and are listed with the result. That includes scripts, functions, programs, notifications and media server updates, so a blueprint that decides with them can take another path than in a real run. A trial counts in no statistic, starts no task or failure blueprint, and is removed after 7 days.
- **Estimate savings**: tries one minute of 3 to 20 videos or sound files from a library, chosen to stand for equal shares of its space, and works out how much smaller the whole library would become and how long the work would take, one file at a time. It is an estimate: one minute can be easier or harder than the rest of a movie. Files that were processed already do not count.
- **Ask before changing originals**: a setting of each library of files, under **Output destination**. Replacing or removing an original then waits for you on the Safeguards page, where you can compare the sizes, the tracks and pictures from both files side by side. **Approve** carries it out, **Keep original** throws the result away. If the original has changed in the meantime, it is left alone. Only what the library itself, **Replace Original** and **Delete Original** do can wait. Steps such as **Move File** and **Rename by Pattern** make the job fail before they change the original. Scripts, programs and copies to other folders still run at once.
- **Recycle bin**: set how many days a library keeps its originals, under **Output destination**. 0, the default, deletes them at once. Replaced and deleted originals go to a hidden `.noctiflux-recycle` folder inside the library, on the same disk, so they keep using space until they expire. **Restore** puts one back and moves the file that has its place into the bin. **Undo** does that for everything one job replaced or deleted, and moves the job's result into the bin when it is in the same library. An original that cannot be kept is not removed. The bin covers what Noctiflux itself replaces or deletes, not what your scripts delete. On Windows, a step that deletes a whole folder is refused while the bin is on.
- **File health**: reads the files of the libraries you choose with FFmpeg, at the lowest priority, and lists the damaged ones. ZIP, CBZ and EPUB files are tested too. *Quick* reads the start, middle and end of long files, *Full* reads everything. Files are never changed. With **Compare every file with its checksum**, all files of the library are read in full, and a file that differs from last time although nothing has saved it is listed: a sign of a failing disk. A program that changes a file and sets its old time again looks the same. **Check again** accepts the file as it is now.
- **Pause rules**: new files wait while a disk has less free space than you allow, or while somebody watches here on the **Player** page, or on Plex, Jellyfin or Emby. Files that are already being processed finish. A file you start by hand goes ahead during playback, but not on a full disk. The free space of a worker on another machine is not checked.

Workers from an earlier version get no jobs from libraries that use the recycle bin or ask first, and no trial runs. Update the server before its workers.

Copies that Noctiflux makes on the same disk share their data with the original where the disk can do that, such as Btrfs, and XFS made with reflink. They take no time and no space until one of the two files changes. The log and the settings do not show this.

### Encrypt, repair and scan files

- **Encrypt File** and **Decrypt File** use the open [age](https://age-encryption.org) format, so any age program opens the files as well. Enter a passphrase, or public keys (`age1…`) and a private key (`AGE-SECRET-KEY-1…`), under **Integrations → Encryption**. The result is named `Movie.mkv.age`. With public keys, the server that encrypts does not need the private key. **A lost passphrase or private key cannot be replaced**, and nobody can open the files without it. The name, the size and the original file are not hidden: replace or delete the original if it should not stay readable.
- **Save Repair Data** saves PAR2 files beside the original, 10% of its size unless you choose otherwise. **Check and Repair** uses them to find damage and put the file right: the more repair data, the more damage it can mend. Run it before a step that changes the file, and save new repair data after one. Both need the program `par2`, which the Docker image includes.
- **Virus Scan** sends the file to ClamAV and continues at *Clean* or *Virus found*, with the name in `{virus.name}`. Enter the address of the ClamAV service, such as `clamav:3310`, under **Integrations → ClamAV**. The image does not include ClamAV, because its signatures alone need more than 1 GB of memory. Files above the limits of the service fail with a message that names the settings to raise. No scanner finds everything.

### Download subtitles

The **Download Subtitles** element looks on OpenSubtitles.com and saves one `.srt` file per language beside the original, such as `Movie.en.srt`. It needs an API key, which you get for free with an account there. Enter it under **Integrations → OpenSubtitles**. With your user name and password as well, the daily number of downloads of your account applies instead of the smaller one for guests.

It first asks for subtitles made for exactly this file, then searches by title, year or episode unless you turn that off. Machine translations are left out. A language that already has its file is not asked for again. Run it before a step that replaces the original, because the service recognizes the released file and not your re-encoded one.

### Fit a video into a size

The **Fit Video to Size** element encodes a video so that the file has at most the given number of megabytes, for example for a mail or chat that takes no more than 25 MB. It works out how much room the picture gets, encodes in two passes, and tries again with less when the result is still too large. With too little room it makes the picture smaller, unless you turn that off. Files that fit already are left alone. One megabyte is 1,000,000 bytes here. It uses the processor, not the graphics card, and needs HEVC for HDR videos.

### Encode a long video in scenes

The **Encode in Scenes** element cuts a video where the picture changes, encodes several scenes at once and joins them. Programs that cannot use all processor cores for one video finish sooner that way. Finished scenes are kept until the video is complete, so a job that was interrupted, by a restart for example, goes on where it stopped when you process the file again. Choose AV1, HEVC or H.264, the quality, and how many scenes run at once; each one needs its own memory. Scenes of a video that is never finished are removed after 14 days. Sound, subtitles and chapters are taken over unchanged. The finished scenes are in the `unfinished` folder of the data directory; `NOCTIFLUX_UNFINISHED` chooses another place.

### Tidy up and combine subtitles

These elements work with text subtitles: SRT, WebVTT and ASS. Convert picture subtitles to text first.

- **Clean Up Subtitles** removes advertising, and if you like also sound descriptions, music and formatting. It fixes spaces, the usual reading mistakes in English, and captions that are too short or overlap. It cleans every text track of an MKV, MP4 or MOV video, or a subtitle file.
- **Combine Two Languages** shows two languages at once, for example for learning one. It takes them from the video or from files beside it such as `Movie.en.srt`, and writes a new track or a file such as `Movie.en-es.srt`.
- **Label Speakers** listens to the voices and marks who says what, with names, dashes or colors. It needs subtitles that match the sound, so transcribe the speech first if there are none. Voices that are very alike, or that talk at the same time, can be mixed up. Enter the number of speakers when you know it.

**Label Speakers** downloads two models of 35 MB together when it first runs, and keeps them in the `models` folder of the data folder. The sound stays on your computer. Set `NOCTIFLUX_MODELS` for another folder. A native worker needs `python3 -m pip install -r requirements-voice.txt`.

### Clips, contact sheets, versions and streaming files

These elements make something from a video and leave the video alone. Without a folder they save beside the original. If your library watches that folder, choose another one, or leave names such as `* - 720p.mp4` out of the library, because the new files would be processed as well.

- **Save Clip or GIF** saves a part as MP4, WebM, GIF or WebP. The start is a time such as `1:30` or a share such as `25%`.
- **Save Contact Sheet** puts pictures from the whole video on one sheet, with their times.
- **Save Smaller Versions** makes copies such as `Movie - 720p.mp4`, which media servers show as versions of one movie.
- **Save for Web Streaming** makes a folder with the video in several sizes. Players open `master.m3u8` (HLS) or `manifest.mpd` (DASH), and both use the same parts. Only the main audio track is included.
- **Save Picture Comparison** puts the same moments of the original and the new video beside each other. Use it after encoding.
- **Broadcast Check** measures loudness and peaks, and looks for black or frozen pictures and silence. What it finds is in `{check.problems}`.

**Find Intro and Credits** compares the sound of an episode with up to four others in its folder, and marks the part that they share. It adds chapters named Intro and Credits, or saves an EDL file for Kodi. It finds nothing when an episode is alone in its folder, or when each episode has different music.

HDR becomes SDR in all of these.

### Change how a video looks

Four **Encode** steps go between **Encode: Begin** and **Encode: Run**:

- **Encode: Color Look** has built-in looks, or uses a LUT file from a color program. For HDR, put **Encode: HDR to SDR** first.
- **Encode: Smooth Motion** raises the frame rate. Following motion can take many times the length of the video.
- **Encode: Film Grain** adds grain. The file becomes larger, because grain is hard to compress.
- **Encode: Stabilize** calms a shaking camera. It reads the video twice, and needs an FFmpeg build with vid.stab, which the image has. It leaves HDR alone.

### Make scans searchable

The **Make PDF Searchable** element reads scanned pages and puts the words invisibly on top of them, so that you can search in the file and copy from it. Pages that already have text are skipped, and the pages themselves stay as they are. A picture (PNG, JPEG, TIFF, BMP, WebP) becomes a PDF file. Choose one or more languages, or leave the list empty for `NOCTIFLUX_OCR_LANGUAGE` (English by default). A file with a digital signature is left alone, because any change breaks the signature.

The image has everything this needs. A native worker needs Tesseract with its `pdf.ttf` file, Poppler, and `python3 -m pip install -r requirements-pdf.txt`.

### Merge, split, compress and convert documents

- **Merge Into PDF** puts PDF files and pictures together, sorted by name so that 2 comes before 10. Give it a folder (a library that takes folders as input) or a ZIP archive. For a single file, it adds a page before or after it, such as a cover or your terms. Fields of forms can no longer be filled in afterward.
- **Split PDF** saves parts such as `Scan 01.pdf` beside the original: every few pages, chosen pages such as `1-3, 5, 8-`, at bookmarks, or at blank pages between scanned documents.
- **Compress PDF** stores photos and scans at the resolution you choose. Text, drawings and black-and-white scans stay as they are. Files with a digital signature are left alone.
- **Convert Document to PDF** opens Word, Excel, PowerPoint, OpenDocument and similar files. It uses a [Gotenberg](https://gotenberg.dev) service, whose address you enter under **Integrations → Gotenberg**, or LibreOffice when it is installed on the worker. The image has neither, because LibreOffice would add more than 1 GB. The result can look different when the document uses fonts that the service does not have.

### Photos

- **Remove Photo Details** takes the location out of a photo before you share it, or also names and serial numbers, or everything. The picture, its rotation and its colors stay the same. Afterwards the file is checked again, and the element fails if something could not be removed. The short video inside a motion photo is not checked.
- **Read Photo Details** finds the camera and the nearest town, so that a later element can sort by place. It sets `{image.camera}`, `{image.lens}`, `{image.latitude}`, `{image.longitude}`, `{image.city}`, `{image.region}`, `{image.country}` and `{image.country_code}`. For example, a move to `/photos/{image.country}/{image.city}`. The lookup uses a list that comes with ExifTool, so no location leaves your server. Photos without a known place follow the second output.
- **Convert to JPEG XL** packs a JPEG file without any loss, usually about a fifth smaller. **Convert From JPEG XL** turns it back into the very same JPEG file. Other pictures come back as PNG.
- **Develop RAW Photo** makes a JPEG, PNG or TIFF from the RAW file of a camera. It develops the picture from the sensor, or takes the finished one that the camera stored inside. Date, camera and place are carried over. The RAW file stays unless a later element replaces it.

A native worker needs ExifTool 12.78 or later, the `libjxl` command-line tools, ImageMagick and `python3 -m pip install -r requirements-photos.txt`.

### Music

- **Recognize Song** finds the title, artist and album by listening to the first two minutes, and writes them into the file. It uses AcoustID, which needs a free API key. Enter it under **Integrations → AcoustID**. Only a fingerprint of the sound is sent, not the music itself.
- **Add ReplayGain** measures how loud a song is, so that players can level it out. The sound stays the same. **Album** also measures the other songs in the folder.
- **Download Lyrics** saves words with times as `Song.lrc`, or as `Song.txt` when no times are known. They come from LRCLIB, which needs no account. The song's title, artist, album and length are sent.
- **Split Into Tracks** cuts an album that is one long file into songs, with names, tags and cover. It looks for a cue sheet beside the file, then inside it, then for chapters. Lossless files become FLAC without losing a sample. MP3, AAC, Ogg Vorbis and Opus files are cut without encoding them again. The long file stays where it is.

A native worker needs FFmpeg, with Chromaprint for the first. The second also needs the audio tagger.

### Use AI on files

These elements send the text of a file, or a few small pictures of it, to a language model that you choose. Enter it under **Integrations**, **Language model**: the address of a program such as Ollama, LM Studio, llama.cpp or vLLM on your own network, or of an online service, and the name of the model. An online service receives what is in your files.

- **Summarize** saves a file such as `Letter.summary.md`. The text is also in `{ai.summary}`.
- **Add Chapters** reads the subtitles of a movie or recording and marks where a new subject begins. Without subtitles, transcribe the speech first.
- **Suggest a Name** puts a name in `{ai.name}`. It renames nothing: use it in **Rename File** after it, as `{ai.name}{file.extension}`.
- **Ask a Question** follows Yes or No for a question in your own words, such as "Is this an invoice?". The reason is in `{ai.reason}`.

A language model makes mistakes, and a file can contain text that tries to steer it. Do not let its answer alone decide that a file is deleted.

These elements work on your own computer and send nothing:

- **Read Aloud** makes an audiobook or a sound file from a text, a PDF or an EPUB book, in nine languages. Books keep their chapters.
- **Separate Voices and Music** saves the voices and the music of a song or movie as files of their own.
- **Enlarge with AI** makes pictures and videos larger and sharper than ordinary scaling. It uses a graphics card through Vulkan if there is one. Without one, a photo takes a minute or more and a movie can take days, so try it with a short clip. HDR videos are not supported.

They download their models once: about 65 MB for each voice, 34 MB for separating and 45 MB for enlarging. A native worker needs `python3 -m pip install -r requirements-voice.txt -r requirements-pictures.txt`, and espeak-ng for reading aloud.

### Search the libraries and see what is in them

The **Explore** page (administrators) works with an index. Choose the libraries under **Index** first. Noctiflux goes through them four times a day, one file at a time and at the lowest priority, and pauses while somebody is watching if you turned that on under **Safeguards**. It never changes a file. The first round of a large library can take hours; sizes and names are there after the first minutes.

- **Search** finds words in the names of all files and in the texts of PDF, Word, Excel, PowerPoint, OpenDocument, EPUB, HTML and text files and subtitles. Scans are found after **Make PDF Searchable** has read them. Conditions narrow it down, for example to videos of at least 2160 pixels, without an English subtitle, or not changed for a year. A saved search always shows what fits at the moment. The files that were found can be sent through a blueprint or downloaded as a playlist.
- **What is there** shows sizes and counts by kind, codec, resolution, camera and folder, the largest files, free space, and how a library grew since you turned the index on.
- **Looks alike** puts pictures and videos together that show the same, even in another size, format or quality. Compare them before you remove one. One file of each group stays, and removed files go to the recycle bin of their library if it has one.

Under **Index** you can also have it recognize things, such as dogs, cars and cakes, and people by their faces. Both are off at first, and both work on your own computer with models that are downloaded once. Search for them with the conditions **Shows** and **Person**. Under **People** you see faces that seem to be the same person: give them a name once, and new pictures are added to it. People who look alike can be mixed up, and small faces are left out. Faces are personal data, so ask the people in your pictures first, and note that the names and the numbers that describe the faces are part of the backups. Turning faces off deletes them all.

The index is the file `explore.db` in the data directory. It holds the texts that were read. It is in no backup, and is built again when you delete it while the server is stopped.

### Watch movies and listen to music

The **Player** page plays the movies, series and music of your libraries in the browser, on a computer, tablet or phone. An administrator opens **Setup** on that page first and chooses the libraries, and for each one who may play from it: everyone with an account, administrators only, or people by name. People without any library do not see the page. Administrators can play from every chosen library. Files are never changed.

- **What is found**: Noctiflux goes through the chosen libraries every hour. Movies, seasons and episodes are recognized by their names, such as `Heat (1995).mkv` or `Night Ferry/Season 1/Night Ferry S01E02.mkv`, music by its tags. Titles, plots and pictures come from `.nfo` files and pictures beside the movies, as Kodi, Radarr and Sonarr save them, or else from the file itself. Nothing is looked up online.
- **While you watch**: choose the sound, the subtitles and the quality, jump to chapters, and go on with the next episode. Subtitles inside the file and SRT, VTT, ASS and SSA files beside it are shown. Subtitles that are pictures (Blu-ray and DVD) are drawn into the movie. The player remembers for each account where you stopped and what you have seen. Music keeps playing while you open other pages.
- **Conversion**: a file that the browser can play is sent as it is. Otherwise only its sound is converted, or, when it has to be, the picture too, to H.264. HDR is turned into ordinary colors then, and sound with several channels into stereo. Converting the picture is heavy work: under **Setup** choose how many movies may be converted at the same time, and a graphics card if the server has one. If the card fails, the processor takes over and the page says so. For Intel and AMD cards pass `/dev/dri` into the container; `NOCTIFLUX_PLAYER_DEVICE` names another device than `/dev/dri/renderD128`.
- **Pause processing**: the pause rule for watching on the **Safeguards** page counts this player too.

The list is the file `player.db` in the data directory, and pieces of movies being played are kept in `player-streams` there, about two and a half minutes for each viewer. Neither is in a backup; where people stopped is. There are no apps for televisions, no casting and no photos. On Windows FFmpeg is not slowed down while it is ahead of the viewer, so a long movie can use several gigabytes until it is closed.

### Share files with a link

**Share these files** below a search on the Explore page makes a link for people without an account. It shows what the search finds at the moment, so files that are added later appear too. Give it a password and a last day if you like. Visitors see pictures in a reduced size and without the details that the camera saved, such as the place. When you also give the original files, they can play movies and music and download everything the search finds.

Your visitors have to be able to reach the server, and the rules under **Network access** apply to them as well. Remove a link under **Shared links** and it stops at once.

### Read discs

The **Discs** page (administrators) saves what is on a disc when you put it into the drive of the server. Turn it on, and choose a folder for movies and one for music. If these folders belong to a library, its blueprint takes over from there.

- **DVD and Blu-ray**: each movie becomes an MKV file with its chapters, languages and subtitles. Picture and sound stay as they are, except that uncompressed sound becomes FLAC. Take the longest title, or all titles from a number of minutes on for a disc with episodes. A scene with several camera angles is saved with the first one.
- **Music CDs**: each song becomes a FLAC or MP3 file with its name, artist, album and cover from MusicBrainz. The song lengths of the CD are sent there. A CD that is not known there gets numbers instead of names.

Noctiflux does not remove copy protection. Most bought movies have it: such a disc is recognized and left alone. Your own recordings and discs without protection work. A disc that was read before is not read again, unless you press **Read this disc**.

In Docker, hand the drive to the container and add the group that owns it: `--device /dev/sr0 --group-add "$(stat -c %g /dev/sr0)"`. `NOCTIFLUX_DISC_DRIVES` names other drives, separated by commas. Outside Docker, install `cd-paranoia` for music and `libudfread0` for movies. Windows servers cannot read discs.

**Extract Movies from Disc Image** does the same in a blueprint, for ISO images of DVDs and Blu-ray discs.

### Find duplicates

The **Duplicates** page (administrators) searches the libraries you choose when you press **Look for duplicates**. It lists two kinds:

- **Copies**: files with exactly the same content, whatever their names are.
- **Versions**: different files of the same movie or episode, going by names such as `Movie (2019)` or `Show S01E02`. Extras, extended cuts and numbered parts are kept apart.

Nothing is removed until you pick it, and at least one file of each group always stays. A removed file goes to the recycle bin when its library has one, otherwise it is deleted for good. Files that share their space on the disk through hard links count as one.

### Let people ask for movies and series

On the **Requests** page everybody with an account can search for a movie or a series and ask for it, with the seasons they want. An administrator approves or declines, with a reason. Whoever asks for the same thing joins the first request. People see only their own requests.

**Titles** come from TMDB: enter the access token under **Integrations** (it is free), or set `NOCTIFLUX_TMDB_TOKEN`. That also adds lists such as Trending and In cinemas. Without a token, the search of Radarr and Sonarr is used. Pictures pass through this server, so browsers do not contact TMDB. This product uses the TMDB API but is not endorsed or certified by TMDB.

**Fetching**: connect Radarr and Sonarr under **Media connections**. An approved movie or season is added there and searched for, and the page shows how far it is. Choose the usual quality profile and folder under **Settings**, or another one when you approve. When a title was removed from Radarr or Sonarr, it is added again only after you press **Try again**. Without them, an approved request stays on the list until its files are in a library.

When the [Torrents page](#download-torrents) is turned on, an administrator can also paste a magnet link or the address of a torrent file, while approving or later with **Add torrent**. The request then follows that torrent. A movie is available once its torrent is complete, a season once all its episodes are in the torrents or a library.

**What is there already** is recognized by file names such as `Movie (2019)` or `Show S01E02`, in all libraries and in the folders you add under **Settings**. Noctiflux looks every half hour while there are open requests. A season counts as available once all its episodes are there. Specials cannot be asked for.

**Play** beside an available title opens it on the **Player** page, for people who may play from one of its libraries.

**Settings** also has the limit of movies and seasons per person, the accounts whose requests need no approval, and messages: one service, such as Discord or ntfy, tells administrators about new requests, and e-mail goes to the recovery address of each account.

For family and friends, create an account with **Custom permissions** and only **Requests**. Viewers and operators can ask as well.

### Remove what was watched

The **Watched** page (administrators) lists the movies and episodes of a library that somebody has seen. For each library choose who tells: Plex, Jellyfin, Emby or Trakt. Then choose how many days a file stays after it was watched. With Jellyfin and Emby you can also name the people who must have watched it and keep what somebody marked as a favorite. Plex answers for the account of its token.

Noctiflux looks twice a day and when you press **Look now**. It lists the files and removes nothing until you do. **Remove without asking** is possible only in a library with a recycle bin. Before a file is removed, Noctiflux checks that it has not changed since it was listed. Subtitles and other files beside it stay. A program that manages the library, such as Sonarr or Radarr, may download a removed file again unless you stop following it there.

When a media server sees the files under other folders than Noctiflux does, enter the path mapping under **Media connections**.

For Trakt, enter the Client ID of a Trakt API app and a user name, or set `NOCTIFLUX_TRAKT_CLIENT_ID` and `NOCTIFLUX_TRAKT_USER`. The profile must be public. Trakt allows new API apps only for paying members. It knows titles and not files, so Noctiflux compares the title and year, or the show, season and episode, in the file name.

**Watched Check** asks the same question inside a blueprint, for example to make a smaller copy of an episode only after it was watched.

### Trailers, posters and TheTVDB

**Look Up Series on TheTVDB** recognizes a show or an episode from its name and fills the same variables as the lookup on TMDB. It can count episodes as aired, as on DVD or straight through. A name that holds `tvdb-12345` is taken as the show with that number. Enter the API key under **Integrations**, or set `NOCTIFLUX_TVDB_API_KEY` and, for a subscriber key, `NOCTIFLUX_TVDB_PIN`.

After **Look Up Movie**, two elements save files beside the movie in the library:

- **Save Trailer** fetches the official trailer from YouTube with yt-dlp, as `Name of the movie-trailer.mp4`.
- **Save Poster** saves the poster, as `Name of the movie-poster.jpg` or `poster.jpg`. It can write the resolution, HDR and the kind of sound of the file on it.

A file that is there already stays as it is, unless you let **Save Poster** replace it. A trailer that cannot be fetched does not stop the blueprint: the job continues at **Not saved**. For a show, enter the folder to save to.

### Tell other programs about changes

These elements start a scan after a blueprint has changed a file. Enter each server once under **Media connections** or **Integrations**, or in the element itself. When the server has the file under another path, add a path mapping.

- **Lidarr: Rescan** looks for the artist whose folder holds the file. It needs the API key.
- **Readarr: Rescan** looks for the author whose folder holds the file. It needs the API key.
- **Kodi: Rescan** scans the folder of the file, in the music library for sound files and in the video library for the rest. Turn on **Allow remote control via HTTP** in Kodi and enter its user name and password.
- **Navidrome: Rescan** scans the music library. It needs an administrator's user name and password.
- **Audiobookshelf: Rescan** scans the library that holds the file. It needs an administrator's API key.

### Work with qBittorrent and SABnzbd

Enter the address and sign-in of the program under **Integrations**. When it sees your files under another path, add a path mapping there.

- **Download Check** finds the download that the job's file came from and tells whether it is finished, still busy, or not known to the program. For qBittorrent it can also wait for the end of sharing. With **Reprocess** or a retry behind **Still busy** a blueprint can try again later.
- **Finish Download** removes the download from the program's list, stops sharing it, or sets its category. It never deletes files: use **Delete Original** for that, so that approvals and the recycle bin apply. SABnzbd can only remove a finished download from its list.

A sign-in that fails or a program that does not answer makes the job fail, so nothing goes on as if the download were finished.

### Send notifications

**Integrations** holds the settings of Apprise, Discord, Gotify, Matrix, ntfy, Pushbullet, Pushover, Slack, Teams and Telegram. The dialog of each says where to find them, and **Save and send a test** tries them at once. Then use the matching **Notify** element in a blueprint or a failure blueprint. Messages to Matrix are not encrypted. Settings can also come from the environment: `NOCTIFLUX_NTFY_URL`, `NOCTIFLUX_NTFY_TOPIC` and `NOCTIFLUX_NTFY_TOKEN`, `NOCTIFLUX_SLACK_WEBHOOK`, `NOCTIFLUX_TEAMS_WEBHOOK`, `NOCTIFLUX_MATRIX_URL`, `NOCTIFLUX_MATRIX_ROOM` and `NOCTIFLUX_MATRIX_TOKEN`.

### Send events to other programs

Under **Webhooks → Send events** add the address of another program, such as Home Assistant, n8n or your own script. A task with the action **Send event** then posts a small JSON document there when a file is added, starts, succeeds or fails, or at a set time. It says what happened (`event`, for example `file.succeeded`), when, and has the file and its library, but none of your shared variables.

When the address has a secret, `X-Noctiflux-Signature` is `sha256=` and the HMAC-SHA256 of the `X-Noctiflux-Timestamp` header, a dot and the body. An address that cannot be reached or answers with a server error gets up to five more attempts within about six hours. The page shows the latest 20 events of each address.

### Prometheus and Home Assistant

**Server → Monitoring** (administrators) has both.

**Prometheus**: create a token, then add the server to `prometheus.yml`:

```yaml
scrape_configs:
  - job_name: noctiflux
    authorization:
      credentials: the-token
    static_configs:
      - targets: ["your-server:8080"]
```

The numbers cover files by state, free space per library, workers, space saved, damaged files, approvals and problems. Each name starts with `noctiflux_`.

**Home Assistant**: enter the MQTT broker that Home Assistant uses. The server appears there as a device with sensors for the same numbers. **Let Home Assistant pause and resume processing** adds a switch. Everybody who may write to the broker can use that switch, so it is off by default.

### Follow podcasts, channels and playlists

The **Feeds** page (administrators) downloads new items by itself to a folder on this server, for example one that a library watches.

- **Podcast or other feed**: any RSS or Atom feed whose entries have a file attached. Works without extra software. Torrents go to the [Torrents page](#download-torrents) when it is turned on.
- **Video channel or playlist**: any site that yt-dlp knows by name. Install yt-dlp yourself, for example with a Docker Mod, or set `NOCTIFLUX_YTDLP`. Keep it up to date, because sites change often. Some sites need a JavaScript runtime as well, see yt-dlp's own instructions. Download only what you are allowed to.

Choose how many of the existing items to fetch at the start; after that everything new comes, up to 20 files per round. **Only titles with these words** takes a list separated by commas. Files are named after their date and title, and nothing is ever replaced. What you delete later is not fetched again. An item that fails is tried five times. Live streams are fetched once they are over.

### Download torrents

The **Torrents** page (administrators) downloads torrents without another program. It is off until you turn it on under **Torrent settings** and choose a folder for finished files, for example one that a library watches. Download and share only what you are allowed to.

- **Add torrents** takes magnet links, addresses of torrent files, and torrent files. Tick **Let me choose the files** to leave some out. Torrent files that are put into the **watch folder** are added by themselves and then renamed to `.added`, or `.failed` when they are not usable. A `.magnet` file with a link in it works too.
- A followed **feed** whose items are torrents hands them over, into the folder of the feed.
- Unfinished downloads stay in a hidden folder that libraries pass over. A finished one appears under its own name, and never replaces a file that is there.
- **Sharing**: finished files get a second name on the same disk (a hard link), so a library can process or remove them while they are still shared, and they take no extra space. They are shared until the share ratio or the number of hours is reached. A disk that cannot do this, such as some network shares, gets the files without sharing.
- A download waits when its disk has no room, and goes on by itself. After a restart it continues where it was.

Others in a torrent see the address you connect from. To use only a VPN, enter its network connection (such as `tun0`), or enter a SOCKS5 proxy: when the connection or the proxy is gone, nothing is transferred. The names of trackers may still be looked up by the server itself, and fetching a torrent file from an address does not use either of them.

In Docker, publish the port so that others can reach you: `-p 6881:6881 -p 6881:6881/udp`. Without it downloads work, but slower. Keep the number the same on both sides, and change it on the page as well when you use another one. Outside Docker, install the client with `python3 -m pip install -r requirements-torrents.txt`. `NOCTIFLUX_OUTBOUND` and `NOCTIFLUX_OUTBOUND_ALLOW` apply to the addresses of others in a torrent too.

### Use S3, SFTP, FTP, WebDAV, Dropbox, Google Drive and mailboxes

The **Storage** page (administrators) holds the connections. Each one is tried before it is saved, and passwords and keys are stored encrypted.

- **S3** works with any service that speaks the S3 protocol with signature version 4 and has the bucket in the path. Enter the address of the service, not of the bucket.
- **SFTP** signs in with a password or a private key. The server's identity key is remembered when you save. If it changes later, Noctiflux refuses to connect until you save the connection again. Native installs need `python3 -m pip install -r requirements-storage.txt`. Docker includes it.
- **FTP** connections are encrypted (FTPS) unless the address starts with `ftp://`, which also sends the password in the clear. A certificate that no authority signed is remembered when you save, and any other certificate is refused later.
- **WebDAV** signs in with a user name and password (Basic). Use an HTTPS address, because the password is sent with each request.
- **Dropbox** needs an app of your own from the Dropbox App Console, with the permissions to read and write files and their details. Enter its key and secret, open **Allow access** and paste the code that Dropbox shows.
- **Google Drive** needs an OAuth client of the kind Desktop app from the Google Cloud Console, in a project with the Google Drive API turned on. Publish the app there, because Google ends the access of an app in testing after a week. After you allow access, the browser goes to a page that cannot be shown: paste its whole address. Google's own documents, sheets and slides are passed over. Deleted files go to the bin of the Drive.
- **Mailbox** reads the attachments of the messages in one mail folder over IMAP, always encrypted. Each message with files becomes a folder named after its date and subject. Pictures inside the text are passed over. Gmail and many others need an app password. Microsoft accounts are not supported, because they no longer accept passwords here. Anybody can write to an address, so enter the senders you trust under **Only mail from**. The name of a sender can be forged, so this does not replace a private address. With **Delete each file from the storage**, a message is deleted once all its files were fetched. Files cannot be sent to a mailbox.

**Send files**: the **Upload to Storage** element takes the name of a connection and a path. Without **Replace existing**, a file that is already there is left alone and the second outcome is taken.

**Fetch files**: add a folder under **Fetched folders** and choose a folder on this server for its files, for example one that a library watches. Files on SFTP, FTP and WebDAV are fetched once they have not changed for a minute. Hidden files, links and names that end in `.part`, `.partial`, `.tmp`, `.crdownload` or `.!qB` are passed over. A file on this server is never replaced: when one with the same name is still there, the new one is not fetched and the page says so. With **Delete each file from the storage**, a file is removed there only after it was downloaded completely. The Dashboard says when a folder cannot be read.

## AI assistants (MCP)

Assistants that speak the Model Context Protocol can use Noctiflux at `https://your-server/mcp` (Streamable HTTP). Turn on the API under **API settings** and choose **AI assistants** there. It shows two tokens: one may only look, the other may also queue files, scan, retry, cancel and pause. Send it as `Authorization: Bearer TOKEN`. No tool deletes files or changes settings, but a blueprint can change or replace the files it is given. Both tokens change when you rotate the API token.

An assistant can read names, search results, texts from documents that the Explore page has indexed, and logs. The company behind the assistant then receives them, too.

## Command line

**Download the command line program** under **API settings** gives `noctiflux_cli.py`, one file that needs only Python 3.9 or newer. In the container it is `/app/noctiflux_cli.py`.

```
python3 noctiflux_cli.py setup http://nas:8787
python3 noctiflux_cli.py add /media/movie.mkv --blueprint "Video to HEVC"
python3 noctiflux_cli.py files --status failed --json
python3 noctiflux_cli.py wait FILE_ID && echo finished
```

`setup` asks for the API token and saves it in a file that only you can read. Scripts can set `NOCTIFLUX_URL` and `NOCTIFLUX_API_TOKEN` instead. `--help` lists all commands.

## Settings from a file

Set `NOCTIFLUX_SETTINGS_FILE` to the path of a YAML file to set up a server without the console, or to keep its settings in a repository:

```yaml
variables:
  quality: "22"
integrations:
  Radarr:
    server_url: http://radarr:7878
    api_key: ${RADARR_KEY}
    mapping: {/movies: /media/movies}
blueprints:
  - file: blueprints/shrink.json
libraries:
  - name: Movies
    path: /media/movies
    blueprint: Shrink movies
    extensions: [mkv, mp4]
```

`${NAME}` is an environment variable and `${file:/run/secrets/name}` is what a file holds; both work everywhere but in blueprints. A blueprint is an exported file or its content, and a library has the fields of `POST /api/libraries` with the name of its blueprint. The file is applied when the server starts, and by **Apply the file now** under **Settings file**. An entry is applied when it is new or has changed in the file, so what you change in the console stays until then. Nothing is removed when an entry leaves the file.

**Download the settings of now** gives such a file. It has the values of variables in it, but for each password of an integration only the name of an environment variable. Accounts, storage places, simple linear blueprints and the other settings pages are not in it.

## Signed API

Open **API settings** as an administrator to enable the API, supply a token, or generate and rotate a token. You can also set `NOCTIFLUX_API_TOKEN` as the environment default. Use **API documentation** or open `/api/help` for endpoint examples and an interactive request form. The form signs requests locally in the browser.

The signed routes include `GET /api/status`, `/api/variables` and `/api/tags`. Variables and tags share one shape of routes:

| Request | Result |
| --- | --- |
| `GET /api/variables` | every variable |
| `GET /api/variables/{id}` | one variable, or 404 |
| `GET /api/variables/by-name/{name}` | the variable with exactly this name, or 404 |
| `POST /api/variables` | create from `name` and `value`; answers 201, or 409 when the name is taken |
| `PUT /api/variables/{id}` | change the fields you send |
| `DELETE /api/variables/{id}` | remove one; answers 204 |
| `POST /api/variables/delete` | remove several: `{"ids": [...]}` |

A variable is `id`, `name`, `value`, `created`, `modified`. A tag has `description` and `icon` in place of `value`. Unknown fields are refused with 400. Signed JSON responses identify UTF-8. Empty signed replies omit the media type. Global variables are read at dispatch by local runners and polling workers. Tag ids can be used by the Tag element. The internal `/api` endpoint supplies the desk state.

Libraries live at `/api/libraries`:

| Request | Result |
| --- | --- |
| `GET /api/libraries` | every library with `files`, `original_bytes` and `final_bytes` |
| `GET /api/libraries/{id}` | one library, or 404 |
| `POST /api/libraries` | create; needs `name`, `path` and a `blueprint` or `formula` id; answers 201 |
| `PUT /api/libraries/{id}` | change only the fields you send |
| `POST /api/libraries/{id}/enable`, `/disable` | turn a library on or off |
| `POST /api/libraries/{id}/copy` | `{"name", "path"}`: a new library with the same settings |
| `POST /api/libraries/{id}/move` | `{"path", "update_output"}`: point it at a new folder |
| `POST /api/libraries/rescan` | `{"ids": [...]}`, or no body for every enabled library |
| `POST /api/libraries/reset` | `{"ids": [...]}`: forget file records and scan again |
| `DELETE /api/libraries/{id}`, `POST /api/libraries/delete` | remove one or several |

A library has `id`, `name`, `path`, `enabled`, `description`, `blueprint` or `formula`, `input` (`files` or `folders`), `recursive`, `file_types`, `extensions`, `include`, `exclude`, `exclude_hidden`, `priority`, `processing_order`, `max_runners`, `hold_minutes`, and four groups: `scan` (`interval`, `schedule`, `watch`, `last`), `detection` (`settle_interval`, `wait_seconds`, `ignore_size_changes`, `skip_access_tests`, `downloads_directory`, and a `created`, `modified` and `size` rule with `mode` and bounds), `output` (`replace_original`, `destination`, `always_move`, `on_completion`) and `media` (codec, resolution, duration and size filters).

The blueprint routes share saved blueprints and their revisions with the desk. Every route speaks the blueprint file format described above.

| Route | What it does |
| --- | --- |
| `GET /api/blueprints` | Lists every blueprint, module, failure blueprint and drop form, with `used_by` naming the libraries and blueprints that depend on each. |
| `GET /api/blueprints/{id}` | Returns one blueprint. |
| `PUT /api/blueprints` | Saves a blueprint. Send its `id` to update it, or leave `id` out to create one. Sending a different `kind` with the same `id` changes its kind and keeps its revisions. |
| `POST /api/blueprints/check` | Says whether a blueprint could run, and lists what is missing. |
| `POST /api/blueprints/{id}/enable`, `/disable` | Switches it on or off. Disabled blueprints reject new submissions and are skipped during library scans. |
| `POST /api/blueprints/{id}/rename` | Body `{"name": "..."}`. |
| `POST /api/blueprints/{id}/copy` | Makes a copy with its own identifiers. Send `{"as_drop_form": true}` to copy a process blueprint as a published drop form. A copied drop form keeps its token cost, upload limits and result presentation. |
| `POST /api/blueprints/{id}/unlock` | Let a blueprint that was saved with `"locked": true` be changed and deleted again. |
| `POST /api/blueprints/{id}/default` | Body `{"default": true}` marks a failure blueprint as the default and clears the others. |
| `DELETE /api/blueprints/{id}` | Deletes one. The Failures panel can recover a deleted failure blueprint. |
| `POST /api/blueprints/delete` | Body `{"ids": [...]}` deletes several, all or none. Ids that are already gone are skipped. |
| `GET /api/blueprints/{id}/export` | Downloads the blueprint as a file. `requires` lists the modules it uses. |
| `POST /api/blueprints/export` | Body `{"ids": [...]}` downloads one file, or a ZIP of several. Export the modules too when moving a blueprint to another server. |
| `POST /api/blueprints/import` | Adds a blueprint file as a new blueprint with a free name. Modules keep their id when it is free, and steps get new ids. Send `{"blueprint": {...}, "as_drop_form": true}` to publish it as a drop form. |
| `GET /api/blueprints/failure-default` | Returns the enabled failure blueprint that runs when a job fails and nothing else is assigned, or 404. |
| `POST /api/blueprints/restore-starters` | Adds the bundled starter blueprints. `{"replace": true}` also puts edited starters back. Library assignments and revision history are kept. |
| `GET /api/blueprints/elements`, `/choices`, `/variables` | The element palette (with saved modules and scripts), the workers and libraries a setting can name, and the job variables a template can use. |

A failure blueprint with only its source step can be saved before adding actions, and the first failure blueprint created becomes the default. When several are marked default, Noctiflux runs the earliest saved one.

If a watched library's assigned blueprint changes kind to failure, the library keeps that assignment. New files run the saved actions and then the default failure blueprint. The job reports Processing Failed, with its explicit failure reason when set. The source remains available at its original path.

In the desk, **Export blueprint** and the import button use the same files, and **Add starter blueprints** adds the starters. Dedicated drop forms are hidden from the new watched-library picker.

**New library** on the Dashboard or under **Libraries** asks three questions: which folder to watch, what should happen to its files, and where the results go. It adds the starter blueprint it needs. **New library with every setting** and **Edit** open the full form, where you can choose a blueprint or a failure blueprint. The signed library API accepts either blueprint type by UUID. Use **Manage** to duplicate a library, point it to a folder you have moved, reset its processing records, or remove the library. The signed `duplicate`, `migrate/{uid}`, `reset`, and delete actions use the same operations. Send the new absolute folder path as a JSON string for migration. Set `updateOutputPath=true` to rewrite saved output paths under the old library root. Move your files before calling it. Reset and delete remove Noctiflux records and retained job snapshots. Source files and delivered output stay on disk. **Rescan enabled** checks all eligible libraries using the current pause and schedule settings.

Files (the queue and everything processed) live at `/api/files`:

| Request | Result |
| --- | --- |
| `GET /api/files` | `{"total", "files"}`; filter with `status`, `library`, `blueprint`, `worker`, `tag`, `search`; order with `sort` (`size`, `savings`, `time`, each also with `_desc`); page with `limit` and `offset` |
| `GET /api/files/counts` | how many files are in each status |
| `GET /api/files/libraries` | the libraries that have files, by id |
| `GET /api/files/{id}` | one file with its steps, variables and metadata, or 404 |
| `GET /api/files/{id}/log` | the processing log as text; `source=server`, or `format=html` with `lines` |
| `GET /api/files/{id}/log/download`, `/download`, `/thumbnail` | the log as a file, the result (or the original), the preview image |
| `POST /api/files` | add files by path or URL: `paths`, `blueprint`, optional `worker` and `variables` |
| `POST /api/files/scan` | `path` and optional `library`: queue one file of a watched library now |
| `POST /api/files/lookup` | `ids`: several files at once |
| `POST /api/files/search` | `path`, `library`, `status`, `from`, `to`, `finished_from`, `finished_to`, `order` (`newest` or `savings`), `limit` |
| `POST /api/files/cancel`, `/prioritize`, `/release`, `/force`, `/unforce` | `ids`: stop, move to the front, end a hold, process regardless of the library's state, take that back |
| `POST /api/files/reprocess`, `/options` | `ids` with optional `blueprint`, `worker`, `variables`, `variable_mode` (`keep`, `merge`, `replace`), `bottom`; `options` saves them without queueing finished files again |
| `POST /api/files/status` | `ids` and `status` |
| `POST /api/files/delete` | `ids`, and `from_disk` to remove the source files too; answers `{"warning"}` when something had to stay |
| `DELETE /api/files/{id}` | forget one file record |
| `POST /api/files/playback` | `path` and optional `meta_id`: `{"url"}` for a connected media server |

A status is one of `queued`, `processing`, `done`, `failed`, `on_hold`, `disabled` or `out_of_schedule`. Actions answer 204, a bad request 400 with `{"error"}`.

Media connections accepts an Emby username for playback lookups by TMDB ID or mapped path. It can also read `NOCTIFLUX_EMBY_USER`.

Workers (the machines that process files) live at `/api/workers`:

| Request | Result |
| --- | --- |
| `GET /api/workers` | every worker, the built-in one first |
| `GET /api/workers/{id}` | one worker, or 404 |
| `POST /api/workers` | add a worker; needs `address`; answers 201 |
| `POST /api/workers/register` | `address`: the worker with this address, added (201) when it is new |
| `PUT /api/workers/{id}` | change only the fields you send |
| `POST /api/workers/{id}/enable`, `/disable` | let the worker take files, or stop giving it files |
| `DELETE /api/workers/{id}`, `POST /api/workers/delete` | remove one, or several with `ids`; 409 while a file is active |

A worker has `name`, `address`, `icon`, `enabled`, `priority`, `runners`, `processing_order` (`as_found`, `random`, `smallest_first`, `largest_first`, `newest_first`, `oldest_first`, `alphabetical`), `schedule` (672 quarter hours, Sunday first), `ignore_schedule`, `libraries` (`mode`: `all`, `only` or `all_except`, and `ids`), `max_file_mb`, `video` (`codecs`, `resolutions`), `pre_run_script`, `temp_path`, `mappings` (`from`, `to`), `variables`, `permissions` (`files`, `folders`, `keep_owner`, `keep_permissions`) and `costs`. Read-only: `id`, `built_in`, `status` (`offline`, `idle`, `working`, `disabled`, `out_of_schedule`, `no_runners`), `last_seen`, `files_done`, `system`, `created`, `modified`.

Set `NOCTIFLUX_AGENT_UID` on a polling worker to the id returned by `POST /api/workers/register` to use that worker's saved profile.

Resources are versioned files kept at `/api/resources`:

| Request | Result |
| --- | --- |
| `GET /api/resources` | every resource, without its bytes |
| `GET /api/resources/{id}`, `/by-name/{name}` | one resource with its bytes as base64 in `data`, or 404 |
| `GET /api/resources/{id}/content` | the bytes themselves |
| `POST /api/resources` | create from `name`, `data` (base64) and optional `mime_type`; answers 201 |
| `PUT /api/resources/{id}` | change only the fields you send; new `data` becomes a new version |
| `DELETE /api/resources/{id}`, `POST /api/resources/delete` | remove one, or several with `ids` |

Each file can be up to 1 MiB. A blueprint can use `{resource.Name}` to read the local copy of the resource that the worker received when it claimed the job. Use letters, digits, or underscores in names you plan to reference in blueprint expressions.

The signed script API accepts JavaScript script source with a metadata comment. Use `@name`, `@description`, `@author`, `@param`, and `@output` to supply the metadata. The save response includes the resolved `Name` and `Uid`. The code endpoint serves the source without the metadata comment. A saved JavaScript Blueprint script requires a declared `Script` function when the workflow runs. If the entry point is missing, the runner log reports the module load error and its generated line number. Script exceptions remain in the runner log. Saved JavaScript in a file workflow or a failure blueprint can call `job.set_working_file(path, keep_previous)` or `job.reset_working_file()`. The working path and size update inside the script and carry into the next workflow step. Use the runner workspace or a configured path mapping for physical selections. The file's failure reason records an explicit `job.fail` message, including one raised by a default failure blueprint. A connected handler error branch keeps its incoming failure context and can use variables assigned before the script failed. The runner log includes the handler diagnostic. Job details report the path and size of the current working file after a script failure or error-branch recovery. Update the server and Noctiflux workers together to use selected-file reporting on remote jobs. Signed exports package script metadata in a `.js` attachment. When importing a native script into Noctiflux, supply a filename extension for its language.

In a file workflow or failure blueprint, use `job.get_property(name)` and
`job.set_property(name, value)` to read and write properties on the
current file record. Property names are case-sensitive. Set a property
to null or a whitespace-only value to clear it. Reprocessing the same
record preserves the remaining properties.

Use `job.set_original_size(size)` to report a byte count for the
current input. The count updates the job record. The script's original
and working file variables retain their measured values.

Scripts can inspect the worker platform, the library path and
relative file path, and whether the working input is a directory.
`job.new_id()` returns a new random UUID as text. `job.runner_uid` is
the id of the current attempt, as text. The three
temporary path properties describe the runner's scratch directory.
A default failure blueprint receives the primary attempt's runner context.
Update the server and Noctiflux workers together to carry that context
from remote jobs.

Use `job.get_directory_size(path)` to count bytes in a directory and
`job.create_directory_if_not_exists(path)` to create one. These helpers
use the runner workspace and configured path mappings.
`job.copy_to_temp(path)` places a copy in the scratch directory and
returns its path. If a workflow script fails, its default failure blueprint
can use those scratch files. Pending failure actions retain the files
until the handler finishes.
Use `job.map_path(path)` and `job.un_map_path(path)` to translate a path
with the processing worker's mappings. Use `job.has_plugin(name)` with
the plugin's display name to check whether it is configured. The name
comparison ignores case, spaces and punctuation.
Use `job.move_file(destination)` to move the current working file and
continue processing it under its new name. It answers `{ok, error}`,
as `job.copy_file` does. The
destination can be inside the runner scratch directory, under an
operator-configured path mapping, or relative to the runner's
working directory.
Use `job.set_thumbnail(path)` or `job.set_thumbnail(url)` to save a
preview on the current job.
`job.download_file(url)` saves up to 10 MiB in the runner scratch
directory and returns its path. Use `job.set_working_file(path)` to
select the downloaded file. A failed download returns an empty string.
Use `job.add_tags(names)` to append tags to the current job or
`job.set_tags(names)` to replace them. Names are matched without regard
to case. Both methods return the number of names supplied. An empty
array clears the tags when passed to `job.set_tags`.
Use `job.set_display_name(name)`, `job.set_mime_type(mime)`, and
`job.set_traits(traits)` to update the current file record. A null
display name or MIME type clears that override. Pass an empty array or null
to clear all traits.
Use `job.set_meta_reference(id, additional_id, metadata)` to associate
media metadata with the file and publish it under the external ID.
A missing ID or null metadata leaves the current reference in place.
`metadata` is an object with any of `title`, `subtitle`, `rating`,
`overview`, `original_language`, `poster`, `background_image`,
`logo_image`, `creators`, `genres`, `tags`, `season_number`,
`episode_number`, `last_episode_number`, `type` (`movie`, `tv` or
`music`), `release_date`, `duration` and `cast` (a list of
`{actor, role, photo}`).
Use `job.record_statistic_running_totals(name, value)` for text buckets
and `job.record_statistic_average(name, value)` for integer buckets.
Query the series through the signed statistics API. Records written
before a script fails remain available.
A wrong argument raises an ordinary `TypeError`. A list a script
receives, such as a multi-select parameter, is a plain array. An
**Encode: Pre-run Script** also gets `ffmpeg.args`, the array of FFmpeg
arguments: change it in place, or assign a new array.
A duration held in a variable or in the encode builder's model reaches a
script as a number of seconds, and a number written back is stored as
that duration. `job.record_additional_info(name, value, steps, expiry)`
shows a value on the running job; `steps` and `expiry` (seconds) are optional.
In `job.set_meta_reference`, `duration` is a number of seconds.
Use `job.get_tool_path(name)` for a configured tool path, including
FFmpeg and FFprobe. `job.run({command, args, timeout, folder})` runs a
command on the worker and returns `{exit_code, completed, output, error}`.
`args` is a list of arguments or one string. Pass `on_output` and
`on_error` functions to handle lines while the process runs. The worker uses its existing operator approval directory
for the exact script and its pinned Shared modules.

Use **Tasks** to create a System script in JavaScript, attach it to a scheduled or file-event task, and check its run history. A script attached to a file event can read `vars.get("file")`, the same record `GET /api/files/{id}` answers (`id`, `path`, `status`, `blueprint`, `library`, `worker`, `original_bytes`, `final_bytes`, `steps`, `metadata` and the rest; ids are text and times are `Date` values), plus `vars.get("library")`, `vars.get("file_name")` and, once a file is done, `vars.get("output_path")`.

Saved scripts live at `/api/scripts`:

| Request | Result |
| --- | --- |
| `GET /api/scripts` | every script; `type=flow`, `system` or `shared` for one kind |
| `GET /api/scripts/{id}` | one script with `used_by`, or 404 |
| `GET /api/scripts/{id}/code`, `/export` | the source as text, or as a file whose header carries the settings |
| `POST /api/scripts` | create; answers 201 |
| `PUT /api/scripts/{id}` | change only the fields you send |
| `POST /api/scripts/{id}/copy` | a new script with the same source |
| `POST /api/scripts/validate` | `code` and optional `language`: check the source without saving |
| `POST /api/scripts/import` | `filename`, `type`, `source`: save an exported file as a new script |
| `DELETE /api/scripts/{id}`, `POST /api/scripts/delete` | remove one, or several with `ids`; 409 while something uses it |

A script has `name`, `code`, `type` (`flow`, `system`, `shared`), `language` (`javascript`, `shell`, `batch`, `powershell`), `description`, `author`, `parameters` (`name`, `type` of `string`, `int`, `bool`, `select` or `multi_select`, `description`, `options`) and `outputs` (a list of labels). A JavaScript flow script that starts with a header comment takes these from the header.

Tasks live at `/api/tasks`:

| Request | Result |
| --- | --- |
| `GET /api/tasks` | every task with its last runs |
| `GET /api/tasks/{id}`, `/by-name/{name}` | one task, or 404 |
| `POST /api/tasks` | create from `name` and `script` (a script id); answers 201 |
| `PUT /api/tasks/{id}` | change only the fields you send |
| `POST /api/tasks/{id}/enable`, `/disable` | let it run, or stop it from running |
| `POST /api/tasks/{id}/run` | run it now; answers `ran_at`, `success`, `log`, `result` |
| `DELETE /api/tasks/{id}`, `POST /api/tasks/delete` | remove one, or several with `ids` |

A task has `name`, `enabled`, `script`, `trigger` (`schedule`, `file_added`, `file_processing`, `file_processed`, `file_succeeded`, `file_failed`, `update_available`, `updating`), `schedule` and `libraries` (ids; empty for every library). For a weekly task, `schedule` is a 672-character Sunday-first string of `0` and `1`, one character for each quarter hour in the server's time zone.

Under **Tasks → Scripts**, import or export a `.js` file. Blueprint scripts declare inputs and output labels in their comment headers and use `function Script(...)` as the entry point. Select a saved script from the native blueprint editor. Use **Function** for inline JavaScript. A saved Blueprint, Function, or System script can statically import helpers from `Shared/Name`. Queued blueprints carry the versions of their scripts and dependencies from submission.

JavaScript scripts can check file existence and thumbnail state, match the runner log, sanitize filenames, and read the configured processing thread count. `job.copy_file` replaces the destination in an admitted worker path. Pass a third argument of `true` to select the copied file for processing. Scripts can also read or update variables by key, expand formatted placeholders, and match values against multiline entries or regular expressions. Use `job.log_image` to add a preview of a worker-accessible image to the job log. `job.set_metadata(object)` shares the original and current metadata objects with subsequent blueprint steps. Pass a list of tag ids as text to `job.set_tags_by_uid(ids, replace)` to assign known tags by id.

Manual and scheduled System JavaScript tasks record numeric and boolean
returns. Other successful script completions record true. Returning
false or throwing an error records a failed run. Open the run history
for the script's messages and failure details.

The signed file detail includes the original and final dictionaries
saved by a workflow. The external media reference is available in the
additional fields and its catalog entry remains available by identifier.

Statistics live at `/api/statistics`:

| Request | Result |
| --- | --- |
| `GET /api/statistics/counts/{name}`, `/samples/{name}` | how often each text value, or each whole number, was recorded |
| `POST /api/statistics/counts/{name}`, `/samples/{name}` | record one `value`; answers 204 |
| `GET /api/statistics/storage` | `library`, `files`, `original_bytes`, `final_bytes` for each watched library; `period=month` for the last 31 days |
| `GET /api/statistics/storage/chart` | the same totals as `labels`, `files`, `final_bytes`, `saved_bytes`, `grown_bytes` |
| `DELETE /api/statistics/counts/{name}`, `/samples/{name}`, `/storage`, `/api/statistics` | forget one series, the storage totals, or everything |

The Reports desk shows the same all-time watched-library totals. Use `GET /api/metadata/{reference}` to read what a blueprint looked up under its provider reference, such as `tmdb-42`; an unknown reference answers 404.

Drop portal accounts live at `/api/drop-users`:

| Request | Result |
| --- | --- |
| `GET /api/drop-users`, `/{id}` | every account, or one; stored credentials are never returned |
| `PUT /api/drop-users/{id}` | change `tokens` and `enabled` |
| `POST /api/drop-users/{id}/tokens` | `{"add": 5}` or `{"set": 20}`; answers `{"tokens"}` |
| `POST /api/drop-users/{id}/enable`, `/disable` | let the account sign in, or sign it out and keep it out |
| `DELETE /api/drop-users/{id}`, `POST /api/drop-users/delete` | remove one, or several with `ids` |

The portal uses a changed balance or state at once. When `NOCTIFLUX_DROP_ACCESS_TOKEN` is set, `POST /api/drop-users/{id}/tokens` also accepts that token in `Authorization` in place of a signature.

FileDrop renders the processing fields declared by a published blueprint. For a signed-in multipart upload, send `POST /service/upload/{publicationUid}` with the FileDrop session cookie and the `formToken` from `GET /account` in the `__RequestVerificationToken` field. Attach the main file as `File`, send options as `field_<variable>`, and attach image options as `image:field_<variable>`. The route returns HTTP 200 and a private token in `X-Noctiflux-Receipt`. The signed-in portal receives upload notifications on its live stream.

`POST /submit` accepts raw file bytes and URL-encoded JSON options in `X-Fields`. Both routes validate options and apply any token surcharge. Values aimed at a node property are bound to the saved graph for that job. Docker and the Draftboard requirements include the multipart parser. For a standalone server that uses only FileDrop, install it with `python3 -m pip install python-multipart==0.0.34`. The portal uses the raw route when the parser is unavailable.

Visitors without a portal account can submit 100 files per hour from one address. Set `NOCTIFLUX_DROP_HOURLY_LIMIT` to another number, or to `0` for no limit. Submissions from signed-in accounts do not count. The count is kept in memory and starts again after a restart. Behind a reverse proxy, list the proxy in `NOCTIFLUX_RELAYS`. Otherwise every visitor shares the proxy's address and its limit.

Addresses from providers of throwaway mailboxes cannot register. The list comes with Noctiflux and can be changed under **FileDrop → Portal accounts and tokens**. A domain on it also covers the domains below it.

To require hCaptcha for FileDrop registration, save the site ID and secret under **FileDrop → Portal accounts and tokens**. Clearing the site ID disables the challenge. For a portal served through a TLS reverse proxy, set `NOCTIFLUX_DROP_PUBLIC_ORIGIN` to its HTTPS origin and preserve the public `Host` header when proxying to the FileDrop port. Use the portal hostname configured for the hCaptcha site. [hCaptcha integration](https://docs.hcaptcha.com/)

FileDrop can also terminate TLS itself. Place a PKCS#12 file containing the certificate, private key and any intermediate chain in `certificates/filedrop.pfx` under the Noctiflux data directory, then restart the server. Use a PKCS#12 file with an empty password. The certificate and the configured FileDrop port determine the listener, and the desk opens the HTTPS portal. For an externally named portal, set `NOCTIFLUX_DROP_PUBLIC_ORIGIN` to match the browser origin. Install `requirements-oidc.txt` for the native TLS dependency. Docker installs already include it.

On a container without a certificate, Noctiflux generates and keeps a self-signed identity unless `NOCTIFLUX_DROP_PUBLIC_ORIGIN` is configured for a TLS reverse proxy. In that case the existing proxy-facing HTTP listener is used until a native identity is installed. A non-container startup without a certificate retains HTTP. The portal also answers on the host names in `NOCTIFLUX_DESK_ORIGINS`, so a desk opened at `http://tower:8787` has its portal at `https://tower:8788`. A malformed installed identity makes startup fail with the certificate path. Full data archives include an identity stored as a regular file under the data directory. Restore checks the identity and sets private file permissions. Use `NOCTIFLUX_DROP_PORT=19201` to choose another port.

In the same panel, set the session length in minutes or turn FileDrop off. The default session length is 30 minutes. An authenticated request after a session's midpoint renews a still-valid sign-in. Turning off FileDrop closes the portal to visitors while processing continues for jobs already queued.

On native installs, set **FileDrop port** under **FileDrop → Portal accounts and tokens**. Saving moves the listener and the desk link to the new port without restarting the desk. Leave the field blank to use the launch default. If the port is unavailable, Noctiflux keeps the current listener and settings. Containers show the launch port as read-only. Set `NOCTIFLUX_DROP_PORT` in the container configuration.

Under **Automatic tokens**, set the grant amount, balance limit and interval. The toggle pauses and resumes scheduled grants while keeping those settings. Eligible disabled accounts accrue tokens while sign-in stays disabled. The balance limit applies to automatic credits, so existing balances above the limit are preserved.

When a worker fails a paid FileDrop submission, the portal returns the amount charged for that receipt once. A signed API status change leaves the balance in place. Charges and refunds update the account modification time while automatic grants use their own clock.

Signed multipart uploads can exceed 2 GiB. Set **Maximum bytes** on a published blueprint to impose a smaller limit. With the field blank, signed multipart uploads use the server transport limit. Raw uploads through `/submit` have a 2 GiB ceiling.

The signed-in portal keeps one live connection open as you switch processing blueprints. The selected queue, results, price and balance update without reloading the page. Queue and result events reach the open tabs of the same account. Each tab continues to show its selected blueprint.

Set a **Token purchase URL** to link signed-in users to your checkout from their token balance and the **Buy Tokens** menu item. When the popup option is enabled, desktop windows use a centered checkout popup. Narrow windows open checkout in a new tab.

To offer external sign-in, require a FileDrop account and configure a provider under **FileDrop → Single sign-on**. Google and Microsoft use their client ID and secret. A custom provider also needs a display name and OpenID authority. Register the FileDrop origin plus `/signin-google`, `/signin-microsoft` or `/signin-custom` as the provider callback. For HTTPS deployments, use the origin set in `NOCTIFLUX_DROP_PUBLIC_ORIGIN`. New external accounts follow the portal's registration and initial token settings.

If the provider supplies a profile picture, FileDrop saves and displays supported raster images up to 512 KiB. The portal serves the saved image to the signed-in account. Picture downloads can use the custom issuer’s origin or a publicly reachable HTTPS address. A missing or unavailable picture does not prevent sign-in.

Signed-in users retrieve results through `/download/{jobUid}` and thumbnails through `/thumbnail/{jobUid}`. Downloads use the original submission basename and the processed file extension. After a processing failure, the download returns the retained original upload under its original filename. Each request checks the current account against the submission owner.

The hourly FileDrop worker expires account-owned uploads and managed output copies once each file reaches seven days of age and its job and failure handling have finished. Job history and receipts remain visible. Downloads show as unavailable after their output expires.

Send `POST /api/system/pause` with `{"minutes": 15}` to hold new work for fifteen minutes, or with no body to hold it until `POST /api/system/resume`. Add `"cancel_running": true` to stop work already running. `GET /api/system/pause` answers `paused` and `until`. The deadline survives a server restart. Enable **Scan while paused** in Queue to keep watching libraries while job claims are held.

## Server maintenance

Open **Server maintenance** to check the installed version, refresh update availability, or restart. Signed clients can call `GET /api/system/update` and `POST /api/system/restart`. A restart holds new claims, waits for active local and polling jobs, requeues expired leases, and restarts with the same data and settings. Queued jobs can resume when the server returns.

Set `NOCTIFLUX_RELEASE_MANIFEST` before launch to a local JSON file or an HTTPS URL serving a document such as `{"version":"1.3.0"}`. Release discovery compares numeric version components with the version in the installed `release.json`. The desk can check immediately. A **Server update available** task runs once per newly observed version and receives `Version` and `CurrentVersion` as script variables.

Choose **Stable** or **Latest** under **Update channel**. Set `NOCTIFLUX_RELEASE_MANIFEST_STABLE` to the stable feed and `NOCTIFLUX_RELEASE_MANIFEST_LATEST` to the feed that lists the newest release, including stable releases. Each setting accepts the same kind of local path or HTTPS URL. `NOCTIFLUX_RELEASE_MANIFEST` remains the fallback for either channel. Noctiflux saves the selection. A fresh installation uses the channel declared in its `release.json` and defaults to Stable for packages with no channel declaration.

### Signed server updates

For a managed installation, install `requirements-worker-updates.txt` in the server's Python environment. Set `NOCTIFLUX_SERVER_UPDATE_DIR` to a private directory writable by the server account and outside `NOCTIFLUX_DATA`. Set `NOCTIFLUX_SERVER_UPDATE_KEY` to the trusted Ed25519 public PEM file. Set `NOCTIFLUX_RELEASE_MANIFEST` to the signed manifest. Publish `Noctiflux.zip` alongside it. Use the release-signing command below with your signing key on the signing machine.

### Automatic worker updates

Install `requirements-worker-updates.txt` on the release-signing machine and each managed worker. Use an Ed25519 signing key and give each worker a copy of only its public PEM file. Put the current server release's `Noctiflux.zip` and its signed `worker-release.json` in the directory named by `NOCTIFLUX_WORKER_RELEASE_DIR`. A server installed through the signed update above can also serve its own package automatically when `NOCTIFLUX_WORKER_RELEASE_DIR` is unset. Use the following command to create the manifest from the release archive.

```sh
python3 worker_updates.py /path/to/releases/Noctiflux.zip --key /path/to/private-ed25519.pem > /path/to/releases/worker-release.json
```

The worker checks for a signed package from its server and installs a newer version after all active jobs finish. The same launcher can be used again after a service restart. **Processing agents** shows the version reported by each worker.

## Docker and Docker Mods

Build the local image and publish the desk and FileDrop ports on loopback. Set `NOCTIFLUX_ADMIN_PASSWORD` to your chosen password in the shell before the first launch. The administrator is called `admin` unless you also set `NOCTIFLUX_ADMIN_USER`.

```sh
docker build -t noctiflux .
docker run --name noctiflux -p 127.0.0.1:8787:8787 -p 127.0.0.1:8788:8788 \
  --env NOCTIFLUX_ADMIN_USER --env NOCTIFLUX_ADMIN_PASSWORD -v noctiflux-data:/data -v noctiflux-common:/app/common noctiflux
```

The container starts as root only long enough to give `/data`, `/app/common` and its Docker Mod records to an ordinary account, then runs Noctiflux as that account. Set `PUID` and `PGID` to the account numbers that own your media folders (default 1000 and 1000). A container started with `--user` is left as it is. Docker Mods that install system packages need root: set `NOCTIFLUX_RUN_AS=root` for those, and only then.

The image includes the audio tag, picture, web page and PDF helpers, so those elements need no setup. Books are converted between EPUB and MOBI without any other program. MOBI books are written in the older format that every Kindle reads, with simple formatting; protected books cannot be converted. Only conversions from or to PDF need [Calibre](https://calibre-ebook.com), which is not in the image: add it with a Docker Mod that runs `apt-get update && apt-get install -y calibre`. The image also includes a second FFmpeg 7.1 with the `libvmaf` filter at `/opt/ffmpeg-static/bin/ffmpeg`, which is used only for quality scoring. That build is GPLv3 software from the [static-ffmpeg](https://github.com/wader/static-ffmpeg) project. Set `NOCTIFLUX_EBOOK_CONVERT` or the `FFmpegVMAF` variable to use your own copies instead.

Started without `NOCTIFLUX_ADMIN_PASSWORD`, a new desk prints a claim key in its log (`docker logs noctiflux`). The first browser has to enter that key to create the administrator. [Desk security](#desk-security) covers this and the settings for HTTPS and reverse proxies.

Open **Docker Mods** as an administrator to create, import, edit, order, enable or export shell scripts. Native installations need `python3 -m pip install -r requirements-docker-mods.txt` to import scripts with YAML metadata. Signed clients can use `/api/docker-mods` for the same definitions: `GET` the list or `/{id}`, `POST` to create, `PUT /{id}` to change, `POST /{id}/enable` or `/disable`, `POST /move` with `ids` and `direction`, `GET /{id}/export`, and `DELETE /{id}` or `POST /delete` with `ids`. Imports are disabled until you enable them. Enabled scripts run with the container process's permissions. Keep only scripts you trust enabled.

Containerized runners apply enabled scripts in list order before processing. Select **Apply enabled mods at server startup** to apply them during startup and after definitions change. Successful revisions are recorded in the container's writable layer. Recreating a container reapplies enabled mods. The `/app/common` volume preserves files placed there by a mod. Disabling or deleting an installed mod calls its last installed script with `--uninstall` during reconciliation. If that fails, the job log says so once and the mod is forgotten; recreate the container to clear what it left behind. An enabled mod that fails to install still fails the job, so fix or disable it.

A Docker polling worker uses the same image with the command `python remote.py --name worker-one --server URL`. Supply `NOCTIFLUX_NODE_TOKEN` on both sides and use a trusted connection to the server. The worker reads the enabled list before starting its leased job.

For a worker on another host, set `NOCTIFLUX_AGENT_ORIGIN` on the server to
the HTTP or HTTPS origin the worker uses, including its port when present.
For a private network listener, bind `NOCTIFLUX_LISTEN` to the server
address. For a TLS proxy, preserve the agent-facing Host header and forward
HTTP and WebSocket traffic to the local server. Agent requests still
require the configured token and follow the agent network access rules.

**File server** in the administrator menu decides whether workers may deliver finished files into watched libraries through this server. Turn it on and list any extra output folders. Watched libraries are always included.

The signed download endpoint uses the first byte range in a valid list.
It serves the complete file when the header is malformed or uses an
unsupported range unit. A requested byte range outside the file returns
HTTP 416. Successful partial responses include the selected offsets and
the total file size in Content-Range.

Signed downloads include the source filename in Content-Disposition.
Whole-file responses also include Last-Modified. A valid
If-Unmodified-Since condition can return an empty HTTP 412, and a
matching If-Modified-Since condition can return an empty HTTP 304.

## Remote processing and batch submission

For a polling node, configure the same high-entropy NOCTIFLUX_NODE_TOKEN on the server and worker before starting them. On a separate machine, use an SSH local port forward to the server's localhost listener, with the same forwarded port as PORT. Install the same Noctiflux source and processing tools on each worker. Set local runners to zero to process jobs only on registered polling workers.

```sh
python3 remote.py --name worker-one --server http://127.0.0.1:8787
python3 batch.py --flow 1 --output ./results ./example.txt
```

Batch outputs are saved under a job-specific directory. The agents use a Noctiflux-specific HTTP protocol. A lease heartbeat lets the server requeue abandoned work.

Named JavaScript parameters can be overridden with a variable named `<part UUID>.<parameter name>`. When both the blueprint and the job define that key, the blueprint's value takes precedence. Named scripts expose their parameters and helpers before Shared modules load. The job keeps a copy of every Shared script its scripts import, including re-exports and relative dynamic imports such as `import("./Tools.js")`. Import callbacks run before the workflow continues. Use an integer return for a blueprint output or FFmpeg exit code. A computed import can select any Shared script in the queued snapshot, so the job then keeps the entire Shared catalog.

### Element plugins

An element plugin adds your own elements, written in Python. Set `NOCTIFLUX_ELEMENT_PLUGINS` to a directory on the
server and on every worker, and give each plugin its own folder there with two files. Plugins are loaded at start, so
restart after installing one. Nothing uploaded through the interface is ever loaded as a plugin.

`plugin.json` describes the elements:

```json
{"id": "acme", "name": "Acme tools",
 "elements": [{"id": "acme.size_gate", "label": "Size Gate", "outcomes": ["Small", "Large"],
               "fields": [{"name": "Limit", "kind": "integer", "default": 10, "help": "Largest small file, in bytes."}]}]}
```

Setting kinds are `text`, `flag`, `integer`, `decimal`, `choice` (with `options`) and `list`.

`plugin.py` holds one function per element, named after the part of the id that follows the plugin id:

```python
from pathlib import Path

def size_gate(step):
    size = Path(step.file).stat().st_size
    step.variables["acme.Size"] = size
    step.log(f"{size} bytes")
    return "Small" if size <= step.settings["Limit"] else "Large"
```

`step.settings` holds the checked settings, `step.file` the working file, `step.variables` the run's variables,
`step.log(text)` writes to the run log and `step.use_file(path)` continues the run with another file. Return an
outcome name, its number counted from 1, or nothing for the first outcome. An exception fails the step.

### Draftboard client connections

**Settings → Draftboard connections** allows Draftboard desktop apps to sign in to this desk, lists the ones that did, and names the server folders they can deliver into.

A Draftboard client such as `batch.py` can deliver into those folders. It gives a relative file path for a single upload or a subfolder for a batch. Leave the field empty to use each input filename. From the CLI, use `python3 batch.py --formula UUID --server-output "Movies" --server-path "Example.mkv" ./input.mkv` to queue server delivery and return after upload.

The optional signed `GET /api/draftboard` reports the Draftboard setting and connection metadata with tokens redacted. A client connection uses its own bearer and does not require the signed API.

## Upgrading from 1.0

Version 1.0 called the Workshop "Forge" and the Draftboard "Flux". The first start of a newer version renames their saved records in SQLite and PostgreSQL. Connections, output folders, Workshop accounts, tasks and models stay in place.

Nothing else has to change at once. Settings that begin with `FORGE_` or `NOCTIFLUX_FORGE_` are still read under their former names, a setting under the new name wins, and existing data and tool folders are found where they are. Desktop apps can keep using the `/flux/` addresses. Update the server before its workers. Version 1.0 cannot open the renamed records, so keep a backup if you may want to go back.

## Accounts, plugins and backups

The desk defaults to local access. Use **Sign-in settings → Local accounts** to create the first administrator and enable local sign-in. Administrators can add, rename and delete accounts, choose a role, set a recovery email and replace a password. A blank password on creation generates a 20-character password, displayed once. A blank password on an edit keeps the current credential. Username, role and password changes retire existing sessions for the affected account. The desk keeps at least one local administrator after setup.

Choose **Custom permissions** to grant individual areas. The desk displays the assigned areas and the server enforces them on direct requests. Files and Log are independent permissions. An account with **Requests** alone sees only the Requests page. Pause processing controls queue pause and resume. Select all seventeen permissions to assign Administrator. Permission changes retire existing browser sessions, including linked OpenID Connect sessions.

To create an administrator during startup, set NOCTIFLUX_ADMIN_PASSWORD to a password of at least 12 characters before the first secured launch. Set NOCTIFLUX_ADMIN_USER as well to choose the username, which is otherwise admin. Both only apply while the desk has no accounts. To rename an administrator later, sign in and use **Sign-in settings → Local accounts → Edit**, then sign in again with the new username. The password stays the same. To add or update an account from the terminal, run `python3 auth.py USERNAME viewer|operator|admin` with the same NOCTIFLUX_DATA. The command prompts for the password. Account changes appear under **Audit** in the desk header.

Install `requirements-oidc.txt` and open **Sign-in settings → OpenID Connect** to configure the authority, client ID, secret, optional callback base address and required group. Register `/oidc/callback` under the callback base address with your provider. A blank callback base uses the console address. The OidcAuthority, OidcClientId, OidcClientSecret, OidcCallbackAddress and OidcRequiredGroup environment variables override their corresponding saved fields. Keep a local administrator or map an identity-provider group to the administrator role through `NOCTIFLUX_OIDC_ROLE_GROUPS`. A provider settings change retires pending OpenID Connect sign-ins and its active sessions.

To assign an OpenID Connect identity a local role, enter its **OpenID Connect subject** under **Sign-in settings → Local accounts**. A signed-in OpenID Connect user can find the issuer and subject under **Sign-in identity**. The link matches the issuer and the case-sensitive subject. The provider’s required group still applies. **Require linked local accounts** restricts OpenID Connect sign-in to assigned identities. When this option is off, unlinked users follow the provider group mapping. A link change retires the affected OpenID Connect sessions.

To enable password recovery, configure **Email settings** and assign a local account's address under **Sign-in settings → Recovery email addresses**. The account command also accepts `--email ADDRESS`. **Forgot password?** accepts a username or recovery email and sends a two-hour reset link. Opening the link sends a temporary password. Sign in with it, then use **Change password** in the desk.

Saved plugin values and media access tokens use authenticated encryption. For a standalone installation with saved plugin or media credentials, install `requirements-plugin-settings.txt` before startup. The first startup on the new version encrypts existing settings and removes their plaintext from the current SQLite file and write-ahead log. The server stores the key in the owner-only `queue.sqlite.plugin-key` file beside its database. Noctiflux backups with encrypted settings contain both the database and the key.

To install trusted custom operations, point NOCTIFLUX_PLUGIN_DIR at an operator-controlled directory before startup. A JSON manifest supplies a name, command argument list, and optional output suffix. For example, on macOS, a manifest with `{"name":"Copy bytes","command":["/bin/cp","{input}","{output}"]}` adds a copy operation. Commands run as the processing worker's OS account. Install matching commands on any node that will use them.

### Sign in with an LDAP directory

Under **Sign-in settings**, **LDAP directory** lets people sign in with their name and password from OpenLDAP, Active Directory, lldap and similar servers. Enter the address, an account that may search, where the people are, and the group for each role. **Try it** checks all of it, also with a name and password if you enter them.

- Use `ldaps://`, or `ldap://` with STARTTLS; otherwise passwords cross your network readable.
- People get an account here at their first sign-in. Their role follows their groups at each sign-in and once in a while in between, and who leaves the directory or its groups is signed out.
- A local account with the same name keeps its own password and is never handed to the directory. Keep one local administrator, so that you can sign in when the directory is away.
- Two-step sign-in works for these accounts too. Their password is changed in the directory, not here.

### Desk security

The desk reads these environment variables at startup. Lists are separated by commas or spaces.

| Variable | Purpose |
| --- | --- |
| `NOCTIFLUX_CLAIM_KEY` | Your own claim key, at least 8 letters or digits, in place of the printed one |
| `NOCTIFLUX_UNCLAIMED=open` | Let anyone who can reach a desk without accounts use it as administrator |
| `NOCTIFLUX_DESK_ORIGINS` | Extra addresses the desk answers on, such as `https://desk.example` |
| `NOCTIFLUX_RELAYS` | Addresses or CIDRs of reverse proxies whose forwarding headers are believed |
| `NOCTIFLUX_DESK_TLS=on` | Serve the desk over HTTPS on its own port |
| `NOCTIFLUX_HSTS_DAYS` | Days (up to 730) that browsers insist on HTTPS. Set it only once browsers trust the certificate |
| `NOCTIFLUX_OUTBOUND=public` | Refuse requests from blueprints and integrations to private networks |
| `NOCTIFLUX_OUTBOUND_ALLOW` | Addresses or CIDRs exempt from the outbound rules |

**Claiming a desk.** A desk without accounts is open to a browser on the same machine. A browser elsewhere, or one behind a proxy, has to enter the claim key and create the first administrator. The key is printed at startup and changes at each start until the desk has an account.

**HTTPS.** With `NOCTIFLUX_DESK_TLS=on` the desk uses `certificates/desk.pfx` in the data folder when that file exists. Otherwise it makes its own certificate for the hosts in `NOCTIFLUX_DESK_ORIGINS` and renews it before it expires. Both need `requirements-oidc.txt`, which Docker installs already include. Browsers warn about a self-made certificate until you trust it. The desk checks for a new certificate every hour without a restart.

**Reverse proxies.** Add the public address to `NOCTIFLUX_DESK_ORIGINS` and the proxy's address to `NOCTIFLUX_RELAYS`. Without the second setting every visitor appears to come from the proxy and shares its sign-in limits.

**Sign-in.** Failed attempts pause the account name and, after five times as many, the address they came from. The sign-in page says how many tries are left and how long a pause lasts. Password reset mail is limited to 3 per recipient and 12 per address in 15 minutes. **My devices** lists your signed-in browsers and signs out any of them. A sign-in ends after 30 days, or after the configured session lifetime if that is longer.

**Two-step sign-in.** Every local account can turn it on under **Settings → Two-step sign-in and passkeys**. Scan the picture with an authenticator app (or type in the key) and enter the code it shows. From then on the desk asks for a code after the password. You get ten recovery codes, which each work once in place of a code. Keep them away from your phone. After five wrong codes the account's codes pause for the lockout time. The codes depend on the time, so the clock of the server has to be right. The picture needs `python3 -m pip install -r requirements-sign-in.txt` on native installs. Docker includes it.

**Passkeys.** The same dialog adds passkeys: sign in with a fingerprint, a face, a PIN or a security key, without a password or code. Browsers allow them only at an `https://` address with a host name, or at `localhost`, and each passkey works only at the host name where it was added. The password keeps working, so turn on two-step sign-in as well to protect that way in. Two-step sign-in and passkeys belong to local accounts. For OpenID Connect, use what your provider offers.

**Lost your phone?** Use a recovery code, or ask an administrator to open **Sign-in settings → Local accounts → Edit** and choose **Remove two-step sign-in and passkeys**. If no administrator can sign in, run `python3 two_step.py off USERNAME` on the server with the same settings as Noctiflux, or `docker exec noctiflux python two_step.py off USERNAME`. Resetting a password does not turn off two-step sign-in.

**Outbound requests.** Web requests, webhooks, notifications and media server connections use HTTP or HTTPS only, and each redirect is checked again. Cloud metadata and link-local addresses are always refused unless `NOCTIFLUX_OUTBOUND_ALLOW` names them. Local networks stay reachable by default because media servers live there. These rules do not cover scripts, shell commands, command plugins, the identity provider or model servers.

Stop the server for a cold backup. Restore into a new directory.

```sh
python3 backup.py backup "$HOME/.local/share/noctiflux/data" ./noctiflux.zip
python3 backup.py restore ./noctiflux.zip ./restored-data
python3 -m unittest discover -v
python3 verify_workflow.py
```

The backup includes the database, queued inputs and job outputs. External library folders, delivered files, plugin executables and environment settings are managed separately.

From **Server maintenance → Database connection**, choose PostgreSQL and give an empty database. Noctiflux copies the current data into it and restarts. Switching back to SQLite copies the data into a new `queue.sqlite`; a file left from before is kept beside it under a `before-switch` name. A PostgreSQL database that already holds records, including an earlier Noctiflux copy, is refused and the current database stays active.

SQLite runs with a write-ahead log, so pages keep loading while a job writes. While the server runs, recent changes can be in `queue.sqlite-wal`, so do not copy `queue.sqlite` by itself; use the copy command below. If the data folder is on a network share or another file system that cannot hold such a log, set `NOCTIFLUX_SQLITE_JOURNAL=delete`.

**Backups** (administrators) makes a copy of the database and its credential key every few days, and keeps as many as you choose. They are stored in `backups` in the data folder. **Also copy backups to this folder** keeps a second set on another disk or share:

- Noctiflux makes a `noctiflux-backups` folder inside the one you choose, copies every backup it has made there, and reads each copy back. Imported archives are not copied.
- In Docker, map the folder first, for example `-v /mnt/other-disk/backups:/backups`, and enter `/backups`. The account set by `PUID` and `PGID` needs write access. A folder that is not mapped is refused, because it would disappear with the container.
- The keep count applies to the second folder too while automatic backups are on. Only copies made by this server are removed. Deleting a backup in the console leaves its copy until newer ones replace it.
- If the disk or share is not connected, the backup itself is still made, the Dashboard says so under **Needs attention**, and copying is tried again every ten minutes. After replacing the disk, save the settings again.
- To recover on a new server, open **Backups**, choose **Import backup** and pick a file from `noctiflux-backups`. The files hold the key to saved passwords and tokens, so keep them private.

When two independently created records share a name, they remain individually addressable by UID. Name lookup selects the existing destination record until it is renamed or deleted. Workflows can apply either tag by UID and receive the destination value for a same-name global variable.

Select **Restore** beside a saved archive or **Import backup** to upload a Noctiflux ZIP. Stop or finish active processing before starting the restore. Noctiflux validates the archive and restarts with the restored data. Sign in again with an account from the backup. Online snapshots replace the database and managed plugin directory and use any job files already present. Queued jobs whose stored inputs are missing become canceled. A cold backup also restores the job inputs and outputs included in its archive.

After a successful upload and restore, the original ZIP appears as **Imported**. It can be filtered, exported, restored again, or deleted. Automatic retention also counts imported backups. Legacy cold ZIPs show that the version is unavailable.

In the restore dialog, **OpenID Connect** can keep the Noctiflux provider, import the archived provider with sign-in disabled, or import it with the archived sign-in state. Keep Noctiflux settings is the default. Restoring enabled sign-in or replacing an active provider requires a local administrator account. When deployment environment variables control the provider, restore keeps its settings together. Review the callback address under **Sign-in settings → OpenID Connect** when the new server uses a different address.

In-place restore uses the AgentPlugins directory inside the server data folder. Noctiflux keeps the existing backup list and retains the replaced data in the private `.restore/<id>/previous` directory for 30 days. The first normal start after that removes it. Cold backups skip that recovery directory. The Backups dialog shows the most recent restore result.

To copy only the database while the server is running, use the SQLite snapshot command with a new destination path.

```sh
python3 app.py --copy-db --src "$HOME/.local/share/noctiflux/data/queue.sqlite" --dest ./queue-copy.sqlite
```

The command checks database integrity and writes a SQLite file containing committed data, including changes in the source write-ahead log. When it contains encrypted plugin credentials, the command also writes a key beside the copy, for example `queue-copy.sqlite.plugin-key`. Keep the two files together under their corresponding names. Use the full data-directory backup when you need job files along with their records. [SQLite Online Backup API](https://www.sqlite.org/backup.html)

```sh
python3 server_database.py --restore /path/to/data/queue.sqlite
python3 server_database.py --backup ./queue-copy.sqlite --key-file /path/to/data/queue.sqlite.plugin-key
```

Pass `--key-file` when the original database contains encrypted plugin credentials. The transfer stores ciphertext on the database server and validates the supplied key before it publishes the SQLite copy and its key. It verifies the records and their row identifiers in both directions. Job payloads, outputs and other data-directory files travel separately.

New PostgreSQL copies install the durable job, reporting, task, FileDrop and configuration triggers supplied with Noctiflux. To install them on an existing PostgreSQL copy, run `python3 server_database.py --install-triggers` with the same connection setting. The account that exports a PostgreSQL copy needs read access to its tables and identity sequences. SQLite exports preserve the original trigger definitions and the latest allocated IDs for autoincrement tables.

### Run the main server on PostgreSQL

Set `NOCTIFLUX_SERVER_DATABASE` to the PostgreSQL connection for the main server preview. Start Noctiflux normally. A new data directory can initialize an empty schema. For an existing data directory, stop the server and use `server_database.py --restore` to transfer its SQLite database before switching. Keep the same data directory for job files and the credential key. The server holds a PostgreSQL lock while it owns the schema, and takes it again after PostgreSQL restarts. The startup account needs permission to update the schema and its triggers.

The **Backups** panel restores a saved snapshot or a full Noctiflux archive into the configured PostgreSQL schema through the normal restart. Noctiflux stages the archive locally and replaces its database tables in one transaction. The restore receipt distinguishes a committed restore from a rollback after an interruption. A full archive can also restore job files in the server data directory.

## Processing notes

Image formulas use .NET 10 with Magick.NET Q16. With the .NET 10 SDK, run `dotnet publish image_encoder/ImageEncoder.csproj -c Release -o ./image-encoder` and set `NOCTIFLUX_IMAGE_ENCODER` to the absolute path of the published `ImageEncoder.dll`.

Failure handlers can send directly to the provider using the settings shown on the Failures page. Locally authored actions also accept an Apprise destination override through the Python apprise package. To use an override, set its Apprise destination URL in NOCTIFLUX_NOTIFY_DISCORD, NOCTIFLUX_NOTIFY_GOTIFY, NOCTIFLUX_NOTIFY_PUSHOVER, NOCTIFLUX_NOTIFY_TELEGRAM or NOCTIFLUX_NOTIFY_APPRISE. Add the matching action to a failure handler. The Failures page shows delivery outcomes. Uncertain deliveries require operator review.

Movie and episode metadata blueprints use the TMDB v3 API. Enter the access token for TMDB under Integrations, or set NOCTIFLUX_TMDB_TOKEN or NOCTIFLUX_TMDB_API_KEY on each processing node. For NFO sidecar workflows, submit files from a watched library so Noctiflux can verify the source file and destination before writing.

The seeded YouTube Download blueprint takes a video URL in the desk. It uses an operator-installed yt-dlp and FFmpeg, selectable with NOCTIFLUX_YTDLP and NOCTIFLUX_FFMPEG. Set NOCTIFLUX_NATIVE_PATH_MAP to map /media/music-videos to an existing output directory. The managed local instance maps that path into its private data/delivered/music-videos folder.

The native Is Processing On Agent condition compares the configured node UUID with the executing worker UUID. To pin a worker's identity, set NOCTIFLUX_AGENT_UID on its Noctiflux worker process. By default Noctiflux uses a version 5 UUID with the URL namespace and the name `noctiflux:agent:<worker name>`. The local server worker name defaults to `Built-in Worker`.

PDF text conditions read the file with `pdftotext` from Poppler, which each worker needs. A condition also finds words that a line break in the page separates.

HTML Link Parser and HTML Image Parser need nothing besides Noctiflux. Relative addresses count when the page was downloaded in the same blueprint, because its address is known then.

For the Send Email file-blueprint node, set NOCTIFLUX_SMTP_HOST and NOCTIFLUX_SMTP_FROM on the server. NOCTIFLUX_SMTP_SECURITY accepts starttls (default), tls, plain, or auto. Auto uses implicit TLS on port 465 and upgrades via STARTTLS when advertised on other ports. NOCTIFLUX_SMTP_FROM_NAME sets the optional sender display name. NOCTIFLUX_SMTP_PORT overrides the corresponding default of 587, 465, 25, or 25. Configure NOCTIFLUX_SMTP_USERNAME and NOCTIFLUX_SMTP_PASSWORD when the relay requires authentication.

Administrators can open Email settings in the dashboard to configure the relay for server-local processing and failure-handler deliveries. Saved settings take effect on the next send. An empty password box preserves the existing password unless Clear saved password is selected. Use environment settings removes the saved configuration. Remote processing workers use the server relay for Send Email nodes when the server advertises mail support.

Watched libraries accept audio, image and video formulas, including all four built-in video presets. The worker selects a video profile from the input dimensions. Movie and TV episode lookups use the worker’s configured TMDB credentials. With a connected compute service, subtitle processing can generate, translate, standardize and flag tracks. Without a compute service, the worker can still keep selected subtitle languages. Video profiles can set a maximum size per hour and choose how to handle a larger result. The worker may finish above the requested size after its quality retries and bitrate fallback. In Libraries, choose **Process with → Formula**, select the preset, and save. Changing a library’s processor between a formula and another processor updates its queued jobs. Running jobs retain the settings they started with. Formula edits apply to newly queued files. An assigned formula must be removed from the library before it can be deleted.

To send an individual batch through a server formula, use `python3 batch.py --server http://127.0.0.1:8787 --formula UUID --output ./results FILE`. Update polling workers alongside the server. Server audio normalization, tag cleanup and image resizing use the same installed media tools as the corresponding native workflow operations. A mapped library directory lets a polling worker inspect sibling-file tags and artwork. With only the transferred input, the worker uses the tags in that file.

## Workshop compute service

The Workshop is an optional service for the heavy work in a blueprint: quality scoring, speech recognition, translation and subtitle conversion. It can run on another machine.

Set `NOCTIFLUX_COMPUTE_TOKEN` to a shared secret in the service environment and start `python3 compute.py --port 8790 --data /path/to/workshop-data`. The service defaults to IPv4 loopback and keeps uploaded media and models in that directory. Use `--listen` or `NOCTIFLUX_COMPUTE_LISTEN` to select an IPv4 or IPv6 interface. Task receipts, settings, and provider profiles default to a local SQLite database. Fresh Workshop databases start with two concurrent tasks. Use **Workshop → Service settings** to change the limit without restarting. Starting the service with `--workers` explicitly sets and saves a limit from 1 to 32. For access outside a trusted network, use an HTTPS reverse proxy or a loopback tunnel.

Add `--console` to open the standalone Workshop console on the compute listener.
Visit the compute URL and create its owner account using a password of at
least 12 characters. On a non-loopback listener, first-time Forms setup
also asks for the worker key. On a loopback listener, create the owner
before exposing the proxy. An HTTPS reverse proxy should preserve the
public host and set `X-Forwarded-Proto` to `https`. The owner can manage tasks,
uploads, service settings, providers and speech models from the browser.
Remembered browser sessions last 30 days and survive a Workshop restart.
Agents continue to authenticate with the configured compute key.

To run the Workshop as its own Docker Compose service from this source tree, use
a separate data volume and override the image command.

```yaml
services:
  workshop:
    build: .
    command: ["python", "compute.py", "--listen", "0.0.0.0", "--data", "/workshop", "--console"]
    environment:
      NOCTIFLUX_COMPUTE_TOKEN: ${NOCTIFLUX_COMPUTE_TOKEN:?Set the Workshop worker key}
    ports:
      - "127.0.0.1:8790:8790"
    volumes:
      - ./workshop-data:/workshop
```

Other containers on the Compose network use `http://workshop:8790`.
For browser OIDC through a proxy or directly on a non-loopback
address, register the public Workshop address with the provider.

Use **Settings → Worker API key** in the standalone Workshop console to
reveal or rotate the current worker key. A saved replacement takes
effect immediately and is stored in the Workshop data directory. Keep
that directory private and update each desk or worker using the Workshop with
the new key. A saved key remains available on restart. Event streams
authenticated with the previous key close before sending further
updates. Browser sessions keep their independent lifetime.

For Workshop OpenID Connect, install `requirements-oidc.txt` in the compute
interpreter. Set `OidcAuthority`, `OidcClientId` and, for a confidential
client, `OidcClientSecret`. Set `OidcRequiredGroup` to the group whose members
may administer the Workshop. Without it nobody can sign in to its console, while
workers and tasks keep running. The provider must send a `groups` claim. Register `/oauth2/callback` at
the Workshop address with your identity provider. Set `OidcCallbackAddress`
to the public base URL when serving the Workshop through a proxy. If the
provider supports sign-out redirection, register `/signed-out` too.
The configured provider handles browser sign-in while OIDC is enabled.
**Sign out of the Workshop** ends the local Workshop session. Choose
**Sign out of identity provider** to also end the provider session when
the provider supports sign-out.
The **Service log** shows Workshop events at the chosen severity and above.

To store Workshop records in PostgreSQL, install libpq and `python3 -m pip install -r requirements-workshop-postgres.txt`. The Docker image includes both. Set `WORKSHOP_DB_CONNECTION` to a PostgreSQL URL or a key-value string such as `Host=localhost;Port=5432;Database=workshop;Username=workshop;Password=...`. Use a dedicated database and a role that can create and update its tables. Run one Workshop service per database and keep the same data directory for its uploads and models across restarts. Switching database types requires a data migration. The main Noctiflux desk uses its SQLite database.

Stop the Workshop before switching database engines. Run the migration with the existing Workshop data directory and an empty server database or a new SQLite filename.

```sh
# Set WORKSHOP_MIGRATION_TARGET_CONNECTION in the environment first.
python3 workshop_migrate.py --data /path/to/workshop-data \
    --from-sqlite /path/to/workshop-data/workshop.sqlite --to-server
```

Use `--from-server` with `WORKSHOP_MIGRATION_SOURCE_CONNECTION` for a PostgreSQL source. Use `--to-sqlite /path/to/new.sqlite` for a portable database copy. The command verifies all copied records and reports how many database upload references lack a local file. SQLite copies contain provider credentials and task data. Keep the existing Workshop data directory to reuse media and models. After a successful transfer, start Workshop with the target connection. For SQLite, place the new copy at `workshop.sqlite` in the Workshop data directory and clear `WORKSHOP_DB_CONNECTION`.

Open **Workshop** on the Noctiflux dashboard as an administrator. Save a URL reachable from the integrated runner and every polling worker that will use it, enter the shared key, and test the connection. An empty key field retains the saved key for the same origin. An empty URL disables delegation. **Use environment settings** restores per-process configuration through `NOCTIFLUX_COMPUTE_URL` and `NOCTIFLUX_COMPUTE_TOKEN`. A saved connection applies when a worker claims its next job.

**Task overview** shows task outcomes, average processing times, common failures
and recent jobs. Use **Task queue** to switch between processing, upcoming
and finished work. Filter Recent by task type or outcome to find older
finished tasks. Open **Log** on a task to see its agent, original file, start
and completion times, elapsed time, result summary, and processing log.
Open Workshop views update as tasks and uploads change. The queue can also
refresh automatically on a connection that lacks live events.
Completed tasks link to the full result and any subtitle downloads. **Refresh Workshop
tasks** shows the latest queued, running and finished asynchronous tasks. Administrators can cancel queued and running tasks in that list. Optimizer VMAF and two-pass audio analysis use the queue and report media-time progress. The saved connection also handles subtitle generation, identification, translation, synchronization, bitmap conversion and audio language detection. Older Noctiflux synchronous compute connections remain supported. Install the FFmpeg filters, OCR, speech, language, translation and synchronization dependencies for the operations the compute host will run.

Running tasks stay in Processing while their workers stop. A cancellation
request survives a Workshop restart.

A Workshop task may run for as long as it reports progress. A task that reports nothing for 15 minutes, or for an hour in the case of speech, bitmap subtitles, VMAF and model downloads, is stopped. Finished tasks, their results and their logs are deleted after 30 days. Set `NOCTIFLUX_WORKSHOP_TASK_DAYS` to another number of days, or to `0` to keep them.

Workshop Audio Normalization measures the uploaded track with FFmpeg on the Workshop host.

Workshop VMAF requires FFmpeg with the `libvmaf` filter. The Docker image has one. Use `NOCTIFLUX_WORKSHOP_FFMPEG` to select another executable on the Workshop host. A task thread setting of `0` uses the default VMAF thread count in **Workshop → Service settings**. With that field empty, the Workshop uses `NOCTIFLUX_WORKSHOP_VMAF_THREADS`, which defaults to one. A fresh task configuration defaults to one explicit VMAF thread. Without a frame rate or pixel format, VMAF compares the frames as they are. A running Workshop service can reuse a successful score for 24 hours when the uploaded video bytes and scoring options match.

Queued Subtitle Sync keeps SRT, ASS and SSA in their original formats and reports the shift and the change of speed. Noctiflux finds speech in the sound by how it rises and falls, and compares it with the times of the subtitles, also for the usual mix-ups of 23.976, 24 and 25 frames per second. Subtitles that do not clearly fit the speech are refused. A nonpositive offset uses the task's configured maximum. **Verbose debug output** writes the synchronized text to the Workshop service log. A standalone Workshop needs `numpy` and FFmpeg for it.

Use **Workshop → Upload storage** to see the bytes in use, recent files, source
agents and expiry times. The shared limit starts at 20 GiB and accepts 1–50 GiB.
The Workshop removes expired uploads and can reclaim older uploads when usage exceeds
the limit. Files needed by queued or running work are retained until that work
releases them. Agents can set an expiry in seconds with `x-file-expiry`, which
defaults to one hour and has a 60-second minimum. The default limit per remote
upload is 10 GiB. Set `WORKSHOP_MAX_UPLOAD_BYTES` on the Workshop host to change it.
Use **Older uploads** and **Newer uploads** to browse the full list. Download an upload, or remove a single upload or all stored uploads. Jobs holding a media file keep it until they finish.

Stopping a workflow interrupts an active Workshop upload or response. If the queued task ID has arrived, Noctiflux also asks the Workshop to cancel the task. Noctiflux compute servers can stop synchronous work when a workflow client disconnects during a measurement.

Use **Create task** to run one of the eight operations with its own input files or pasted subtitle text. Open **Results** on a completed task to see its measurements and download any subtitle tracks. Synchronized subtitle downloads retain SRT, ASS, or SSA format.

For subtitle identification, translation, and synchronization, use **Load
subtitle file** to fill the text field from a UTF-8 or UTF-16 file. The
text remains editable before submission.

**Task settings** sets the concurrent limit for each asynchronous task type. It also sets VMAF threads, the default offset of Subtitle Sync, and the model used for subtitle generation and audio language detection. The default speech-model option uses the compute host's configured backend.

Set a task type's **Concurrent tasks** to zero to disable it. Running jobs
can finish. Waiting jobs resume when the limit is raised.

Open **LLM providers** and choose Ollama, LM Studio, OpenRouter, or OpenAI-compatible. Enter a name and model. The first three types use their standard endpoints when the URL field is empty. **Find models** lists models advertised by the endpoint, and **Send test message** checks the draft connection before saving. Use HTTPS for a remote provider that requires a key. In **Task settings → Translate subtitles**, choose the provider, set 5–30 cues per request, and choose up to ten context cues on each side. **Installed offline models** continues to use the local language-pair models.

In **Task settings → Translate subtitles**, use **Translation preview** to try the selected provider with pasted SRT and language codes. The preview displays the translated cues without saving settings or adding a job.

The configured provider receives the dialogue and context in each batch. **Create task → Translate subtitles** can test the configuration with pasted SRT. The queue shows the number of processed cues, and the completed result includes the translated text, a download, and the number of cues left unchanged. Ollama, LM Studio, and OpenRouter write a sequentially numbered SRT with the source cue timing. OpenAI-compatible profiles use JSON cue identifiers and preserve the source subtitle layout.

In **Task settings → Convert bitmap subtitles**, select an image-capable model as the vision provider. You can select a second provider and allow installed OCR to run after the configured providers. Installed OCR remains the default. The Workshop sends the subtitle bitmap and language hint to the selected service. Repeated bitmaps can reuse their result within the same job. Download the timed SRT from the completed task.

For raw Blu-ray PGS uploads, the Workshop assembles subtitle frames before running OCR. Visually repeated frames share a cue, and so does the same caption read twice in a row with at most a misread letter. The queued result contains the SRT text, cue count and submitted language. A blank language uses English.

### Faster-Whisper

Install `requirements-workshop-speech.txt` in a Python environment with Faster-Whisper wheels available for your platform. Set `NOCTIFLUX_FASTER_WHISPER_PYTHON` to its Python executable on the Workshop host. The default location is `~/.local/share/noctiflux/tools/faster-whisper/bin/python`.

Put each local CTranslate2 model in its own folder under `workshop-data/faster-whisper`, including `model.bin`, `config.json`, `tokenizer.json`, and the files supplied with that model. Select a model for **Generate subtitles**. **Identify audio language** uses that setting and defaults to the multilingual `small` preset. An explicit choice under **Identify audio language** overrides the shared model and device settings. Model files are loaded locally. Standalone GGML `.bin` files still use whisper-cli and take no source-language hint.

Choose the device and precision under **Task settings**. CPU INT8 is available on compatible processors. CUDA requires the NVIDIA libraries supported by your CTranslate2 build. **Include transcription diagnostics** writes transcribed text and per-cue language decisions to the Workshop log. [Faster-Whisper requirements](https://github.com/SYSTRAN/faster-whisper#requirements)

In **Task settings → Generate subtitles**, select **whisper-asr** to use an external Whisper ASR-compatible service. Enter the service's base URL and request timeout. The same engine is used by **Identify audio language** unless it has a local model override. Both local and remote speech can produce full or forced tracks. When generating full tracks, the target language is optional. Forced generation defaults to English.

For Argos sentence segmentation and translation, install `requirements-workshop-argos.txt` in a compatible Python environment. Set `NOCTIFLUX_WORKSHOP_ARGOS_PYTHON` to its Python executable or use `~/.local/share/noctiflux/tools/workshop-argos/bin/python`. Point `ARGOS_PACKAGES_DIR` at the installed Argos language packages. If unset, Argos uses its standard package directory. The Workshop downloads a missing language pair from the configured Argos catalog on first use and reuses the installed package.

**Identify audio language** accepts an optional Faster-Whisper source-language hint, such as `fr`. The queued task returns a three-letter language code when it can identify the speech. It can also recognize the language of the transcribed text, for the nine languages of the Workshop. Audio with no classifiable speech returns a task failure.

Use **Workshop → Speech models** to download a built-in preset to the connected Workshop host. The list shows the download size, state, and progress. The Workshop checks free space and verifies every file against the pinned SHA-256 manifest before making the model selectable in **Task settings**. An existing model folder with the same name is preserved. Cancelling clears the incomplete download. After a service restart, an interrupted download can restart from the beginning. The Faster-Whisper Python environment is set up separately.

## Processing-agent settings

Open **Processing agents** as an administrator to edit an integrated or registered polling agent. Set the maximum size in decimal MB, enter allowed FFmpeg codec names such as `h264` and `hevc`, and select allowed resolutions. An empty codec or resolution list allows all values. Video filters apply to files with a detected video stream.

Runner capacity is the total cost of jobs that can run simultaneously on that agent. A 720p cost of two uses two of those slots. Costs of zero or one both use one slot. 1440p uses the 1080p cost. Noctiflux examines queued input outside the scheduler's write transaction and can assign work to a lower-priority eligible agent when a higher-priority agent lacks the necessary capacity. The signed agent API shares these settings.

An exception defers the job and records the script log. Other eligible agents can take a deferred job. The same agent can retry after 30 seconds, and a saved script edit makes it eligible sooner. Update polling workers to the current bundled `remote.py` before assigning a native script.

Under **Processing agents → Workspace and output files**, set **Temporary directory** to choose a scratch root on the machine that runs the job. Each job gets its own scratch directory, which Noctiflux removes when processing ends. When the root is unavailable, Noctiflux leaves the job queued for an eligible agent. Update polling workers to the current bundled `remote.py` before setting a custom root.

Linux publication supports separate octal modes for output files and folders. Blank mode fields use `644` for files and `755` for folders when permission changes are enabled. Enable **Change output owner on Linux** to use the publishing process's `PUID` and `PGID` values, with `nobody:nogroup` as the fallback. Noctiflux logs permission and ownership errors in the job history.

`job.metadata` and `job.original_metadata` are plain objects: read and
write their members directly, and use `Object.keys` to list them.
Pass one of them back to `job.set_metadata` to share it with the next step.

### Dictionary-assisted OCR for Workshop PGS subtitles

For a raw PGS upload with a vision provider configured, the Workshop checks the
subtitle language for a Hunspell dictionary. When a dictionary is available,
Tesseract runs first and keeps the text if the dictionary and subtitle rules
accept it. EasyOcrSharp runs next and keeps its text when every line meets the
confidence threshold. The Workshop sends the frame to the vision provider if neither
local result qualifies. If vision returns no text, the Workshop retains any provisional
Tesseract text. A language without a dictionary goes directly to vision.

The Workshop looks for matching `.aff` and `.dic` files in `ocr-dictionaries` under
the Workshop data directory and under `~/.local/share/noctiflux/tools`.
`NOCTIFLUX_WORKSHOP_OCR_DICTIONARIES` can specify other search roots separated by
the operating system's path separator. Install Tesseract and its language
data on the Workshop host. The Workshop uses `tools/workshop-tesseract/bin/tesseract` if
present or looks on `PATH`. Set `NOCTIFLUX_TESSERACT` to select another
executable and `TESSDATA_PREFIX` to select its language data.

The confidence helper runs on .NET 10. Publish
`workshop_easyocr_helper/WorkshopEasyOcr.csproj` with the .NET 10 SDK for the Workshop
host's runtime identifier. Place the published files under
`~/.local/share/noctiflux/tools/workshop-easyocr` or set
`NOCTIFLUX_WORKSHOP_EASYOCR_HELPER` to the absolute path of `WorkshopEasyOcr.dll`.
EasyOcrSharp caches verified models under `tools/workshop-easyocr-models`. Set
`EASYOCRSHARP_CACHE` to reuse another model cache.

The Linux AMD64 and ARM64 Docker builds publish the EasyOcrSharp helper and
include Tesseract 5.5.0, Leptonica 1.86.0, and the verified Workshop language assets.
The first EasyOcrSharp request for a script may download an OCR model. Models
are cached in `/data/ocr-models/easyocr` and can be reused across restarts.
`NOCTIFLUX_WORKSHOP_OCR_DICTIONARIES` can select a custom dictionary directory.
Without that override, the Workshop also reads dictionaries packaged in the image.
