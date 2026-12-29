(() => {
    let latest;
    let mounted = false;
    const byId = id => document.getElementById(id);
    const button = (text, action) => {
        const element = document.createElement('button');
        element.textContent = text;
        element.type = 'button';
        element.onclick = action;
        return element;
    };
    async function save(payload) {
        const response = await fetch('/libraries', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        if (!response.ok) {
            const error = await response.json().catch(() => ({}));
            throw Error(error.error || 'Could not update the library');
        }
        await refresh();
    }
    const detectionFields = {size: 'Input size in bytes', created: 'Creation age in seconds', modified: 'Last write age in seconds'};
    function detectionFieldsFor(library) {
        const host = byId('lib-detection');
        host.replaceChildren();
        for (const [key,title] of Object.entries(detectionFields)) {
            const rule = library.detection?.[key] || {mode:'any'};
            const wrapper = document.createElement('fieldset');
            const legend = document.createElement('legend');
            legend.textContent = title;
            const mode = document.createElement('select');
            mode.name = 'dmode_' + key;
            mode.setAttribute('aria-label', title + ' comparison');
            const modes = {any:'Any',greater:'Greater than',less:'Less than',between:'Between',outside:'Outside range'};
            if (key !== 'size') Object.assign(modes, {before:'Before date',after:'After date'});
            Object.entries(modes).forEach(([val,label]) => mode.add(new Option(label,val)));
            mode.value = rule.mode;
            const lower = document.createElement('input');
            const upper = document.createElement('input');
            lower.name = 'dlower_' + key;
            upper.name = 'dupper_' + key;
            for (const input of [lower,upper]) { input.type = 'number'; input.min = '0'; input.step = 'any'; }
            lower.setAttribute('aria-label', title + ' lower threshold');
            upper.setAttribute('aria-label', title + ' upper threshold');
            const show = () => {
                const date = ['before','after'].includes(mode.value);
                lower.type = date ? 'datetime-local' : 'number';
                lower.hidden = mode.value === 'any';
                upper.hidden = !['between','outside'].includes(mode.value);
                lower.disabled = lower.hidden;
                upper.disabled = upper.hidden;
                lower.required = !lower.hidden && !(date && mode.value === rule.mode && rule.signed_date === null);
                upper.required = !upper.hidden;
            };
            mode.onchange = show;
            show();
            if (lower.type === 'datetime-local' && Object.hasOwn(rule, 'signed_date')) {
                lower.value = rule.signed_date?.slice(0,19) ?? '';
                lower.dataset.originalValue = lower.value;
                lower.dataset.originalRule = JSON.stringify(rule);
            } else if (rule.lower !== undefined) {
                if (lower.type === 'datetime-local') {
                    const stamp = new Date(rule.lower * 1000);
                    lower.value = new Date(stamp - stamp.getTimezoneOffset() * 60000).toISOString().slice(0,19);
                } else lower.value = rule.lower;
            }
            if (rule.upper !== undefined) upper.value = rule.upper;
            wrapper.append(legend, mode, lower, upper);
            host.append(wrapper);
        }
    }
    const weekdays = ['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'];
    function clock(minutes) {
        return [Math.floor(minutes/60), minutes%60].map(n => String(n).padStart(2,'0')).join(':');
    }
    function setSchedule(schedule) {
        const toggle = byId('lib-use-schedule');
        const days = byId('lib-days');
        toggle.checked = schedule != null;
        days.replaceChildren();
        weekdays.forEach((day, i) => {
            const label = document.createElement('label');
            label.textContent = day;
            const field = document.createElement('input');
            field.name = 'weekday' + i;
            field.placeholder = 'Closed';
            field.value = (schedule?.[i] ?? [[0,1440]]).map(([a,b]) => clock(a)+'-'+clock(b)).join(', ');
            label.append(field);
            days.append(label);
        });
        toggle.onchange = () => { days.hidden = !toggle.checked; };
        toggle.onchange();
    }
    function readSchedule(form) {
        if (!byId('lib-use-schedule').checked) return null;
        return weekdays.map((day,i) => {
            const text = form.elements['weekday'+i].value.trim();
            if (!text) return [];
            return text.split(',').map(part => {
                const m = /^([01]\d|2[0-3]):([0-5]\d)\s*-\s*([01]\d|2[0-4]):([0-5]\d)$/.exec(part.trim());
                if (!m) throw Error('Use HH:MM-HH:MM for '+day);
                const start = Number(m[1])*60 + Number(m[2]);
                const end = Number(m[3])*60 + Number(m[4]);
                if (end > 1440 || end <= start) throw Error('Enter an increasing time range on '+day);
                return [start,end];
            });
        });
    }
    function showOutputSettings(form) {
        const mode = form.elements.output_mode.value;
        for (const [name, visible] of Object.entries({
            destination: mode !== 'replace', collision: mode !== 'replace',
            preserve_path: mode === 'existing', completion: mode === 'new_location',
            unprocessed: mode === 'new_location'
        })) {
            form.elements[name].closest('label').style.display = visible ? '' : 'none';
        }
        form.elements.destination.required = mode === 'new_location';
    }
    function flowChoices(data) {
        return [...(data.queueFlows || data.flows), ...(data.libraryFailureFlows || [])];
    }
    function edit(library = {}) {
        const form = byId('lib-form');
        form.reset();
        form.dataset.id = library.id || '';
        byId('lib-heading').textContent = library.id ? 'Edit library' : 'New library';
        const fields = form.elements;
        const choices = flowChoices(latest).filter(f =>
            f.id === library.flow || !(f.fileDrop || f.steps?.blueprint?.kind==="drop"));
        fields.flow.replaceChildren(...choices.map(f => new Option(f.name, f.id)));
        fields.formula.replaceChildren(...(latest.libraryFormulas || latest.formulas).filter(f=>f.serverReady).map(f=>new Option(f.name,f.uid)));
        fields.processor.value=library.formula?'formula':'flow';
        if (library.formula) fields.formula.value=library.formula;
        fields.processor.onchange=()=>{
            for(const name of ['flow','formula']) {
                fields[name].disabled=fields.processor.value!==name;
                fields[name].closest('label').hidden=fields[name].disabled;
                if(!fields[name].disabled && fields[name].selectedIndex<0) fields[name].selectedIndex=0;
            }
        };
        for (const name of ['name','library_uid','input_type','path','destination','collision','output_mode','completion','unprocessed','flow','interval','settle','min_size','max_size','priority']) {
            if (library[name] !== undefined) fields[name].value = library[name];
        }
        for (const name of ['hold_minutes','max_runners','processing_order']) fields[name].value = library[name] ?? 0;
        fields.processor.onchange();
        for (const name of ['enabled','recursive','exclude_hidden','preserve_path']) {
            fields[name].checked = library[name] ?? true;
        }
        for (const name of ['disable_filesystem_events','ignore_file_size_changes','downloads_directory','skip_file_access_tests']) {
            fields[name].checked = library[name] ?? false;
        }
        fields.recycle_days.value = library.recycle_days ?? 0;
        fields.retries.value = library.retries ?? 0;
        fields.retry_minutes.value = library.retry_minutes ?? 5;
        fields.ask_first.checked = library.ask_first ?? false;
        fields.after.replaceChildren(...latest.libraries.filter(other => other.id !== library.id).map(other => new Option(other.name, other.id, false, (library.after || []).includes(other.id))));
        fields.after.closest('label').hidden = !fields.after.options.length;
        fields.file_access_interval.value = library.file_access_interval ?? (library.id ? '' : 0);
        fields.file_type.value = library.file_type ?? (library.extensions?.length ? 'custom' : 'any');
        const showMediaFilters = () => {
            fields.extensions.closest('label').hidden = fields.file_type.value !== 'custom';
            fields.recursive.closest('label').hidden = fields.input_type.value === 'folder';
            fields.ask_first.closest('label').hidden = fields.input_type.value === 'folder';
            for (const group of form.querySelectorAll('[data-media-type]')) {
                group.hidden = fields.input_type.value === 'folder' || group.dataset.mediaType !== fields.file_type.value;
            }
        };
        fields.file_type.onchange = fields.input_type.onchange = showMediaFilters;
        showMediaFilters();
        fields.extensions.value = (library.extensions || []).join(', ');
        fields.extensions.dataset.preserve = library.filter_syntax?.extensions === 'simple' ? 'true' : '';
        fields.extensions.oninput = () => { delete fields.extensions.dataset.preserve; };
        for (const name of ['video_codecs','audio_codecs','image_codecs']) fields[name].value = (library[name] || []).join(', ');
        for (const input of form.querySelectorAll('[data-media-number]')) input.value = library[input.name] ?? 0;
        for (const option of fields.video_resolutions.options) option.selected = (library.video_resolutions || []).includes(Number(option.value));
        fields.skip_already_processed.checked = library.skip_already_processed ?? false;
        for (const name of ['include','exclude']) {
            const rules = library[name] || [];
            fields[name].value = rules.join('\n');
            fields[name].dataset.savedRules = JSON.stringify(rules);
            fields[name+'_syntax'].value = library.filter_syntax?.[name] ?? (library.id ? 'glob' : 'simple');
        }
        detectionFieldsFor(library);
        setSchedule(library.schedule);
        showOutputSettings(form);
        byId('lib-error').textContent = '';
        byId('lib-dialog').showModal();
    }
    function manage(library) {
        const dialog = document.createElement('dialog');
        dialog.setAttribute('aria-labelledby', 'library-action-heading');
        const title = document.createElement('h2');
        title.id = 'library-action-heading';
        const form = document.createElement('form');
        const error = document.createElement('p');
        error.setAttribute('role', 'alert');
        const cancel = button('Close', () => dialog.close());
        const submit = document.createElement('button');
        submit.type = 'submit';

        function input(label, name, value = '', type = 'text') {
            const wrapper = document.createElement('label');
            const field = document.createElement('input');
            field.type = type;
            field.name = name;
            if (type === 'checkbox') field.style.width = 'auto';
            else {
                field.value = value;
                field.required = true;
            }
            wrapper.append(label, ' ', field);
            return wrapper;
        }
        function configure(action, heading, fields) {
            title.textContent = heading;
            submit.textContent = heading;
            form.replaceChildren(...fields, error, submit, cancel);
            form.onsubmit = async event => {
                event.preventDefault();
                const payload = {action, uid:library.library_uid, ...Object.fromEntries(new FormData(form))};
                if (action === 'migrate') payload.updateOutputPath = form.elements.updateOutputPath.checked;
                error.textContent = '';
                submit.disabled = true;
                try {
                    await save(payload);
                    dialog.close();
                } catch (failure) {
                    error.textContent = failure.message;
                } finally {
                    submit.disabled = false;
                }
            };
        }
        const description = text => {
            const paragraph = document.createElement('p');
            paragraph.textContent = text;
            return paragraph;
        };
        title.textContent = library.name;
        const actions = document.createElement('div');
        actions.className = 'row';
        actions.append(
            button('Duplicate', () => configure('duplicate', 'Duplicate library', [
                input('Library name', 'name', library.name + ' copy'),
                input('Folder on the server', 'path', library.path)
            ])),
            button('Migrate', () => configure('migrate', 'Migrate library', [
                description('Point the library and its existing file records to a folder you have already moved.'),
                input('Destination folder', 'path', library.path),
                input('Update recorded output paths', 'updateOutputPath', '', 'checkbox')
            ])),
            button('Reset', () => configure('reset', 'Reset library', [
                description('Remove processing history for this library and scan its source files again.')
            ])),
            button('Delete', () => configure('delete', 'Delete library', [
                description('Remove this library and its processing history. Source files stay on disk.')
            ])),
            cancel
        );
        dialog.append(title, form, actions);
        actions.addEventListener('click', event => {
            if (event.target !== cancel && event.target.tagName === 'BUTTON') actions.hidden = true;
        });
        dialog.addEventListener('close', () => dialog.remove());
        document.body.append(dialog);
        dialog.showModal();
    }
    function mount(host) {
        host.innerHTML = `<section style="margin-top:18px"><div class="row"><h2>Watched libraries</h2>
            <button type="button" id="lib-add" class="hot">New library</button>
            <button type="button" id="lib-add-full">New library with every setting</button>
            <button type="button" id="lib-rescan-all">Rescan enabled</button></div>
            <div id="lib-list"></div><p role="alert" id="lib-status"></p></section>
            <dialog id="lib-dialog"><form id="lib-form">
            <h2 id="lib-heading">New library</h2>
            <label>Library name<input name="name" required maxlength="200"></label>
            <label>Folder on the server<span class="path-field"><input name="path" required placeholder="/path/to/files"><button type="button" data-browse="path">Browse</button></span></label>
            <label>Input type<select name="input_type"><option value="file">Files</option><option value="folder">Folders</option></select></label>
            <label>Process with<select name="processor"><option value="flow">Blueprint</option><option value="formula">Formula</option></select></label>
            <label>Processing blueprint<select name="flow" required></select></label>
            <label>Processing formula<select name="formula" required></select></label>
            <label>File type<select name="file_type"><option value="any">Any</option><option value="custom">Custom extensions</option><option value="video">Video</option><option value="audio">Audio</option><option value="image">Image</option><option value="comic_book">Comic book</option><option value="audio_book">Audiobook</option><option value="ebook">Ebook</option></select></label>
            <label>File extensions, comma separated<input name="extensions" placeholder="All extensions"></label>
            <details data-media-type="video" hidden><summary>Video filters</summary>
            <label>Video codecs, comma separated<input name="video_codecs" placeholder="h264, hevc, av1"></label>
            <label><span id="lib-video-resolutions">Video resolutions</span><select name="video_resolutions" multiple aria-labelledby="lib-video-resolutions">
                <option value="0">Unknown</option><option value="1">SD</option><option value="2">720p</option><option value="3">1080p</option><option value="4">2K</option><option value="5">4K</option>
            </select></label>
            <label>Minimum video duration in minutes<input name="video_min_duration" type="number" min="0" data-media-number></label>
            <label>Maximum video duration in minutes<input name="video_max_duration" type="number" min="0" data-media-number></label>
            <label style="display:block"><input style="width:auto" type="checkbox" name="skip_already_processed"> Skip files marked as processed by Noctiflux</label>
            </details>
            <details data-media-type="audio" hidden><summary>Audio filters</summary>
            <label>Audio codecs, comma separated<input name="audio_codecs" placeholder="flac, aac, mp3"></label>
            <label>Minimum audio duration in minutes<input name="audio_min_duration" type="number" min="0" data-media-number></label>
            <label>Maximum audio duration in minutes<input name="audio_max_duration" type="number" min="0" data-media-number></label>
            </details>
            <details data-media-type="image" hidden><summary>Image filters</summary>
            <label>Image codecs, comma separated<input name="image_codecs" placeholder="JPEG, PNG, WEBP"></label>
            <label>Minimum width in pixels<input name="image_min_width" type="number" min="0" data-media-number></label>
            <label>Maximum width in pixels<input name="image_max_width" type="number" min="0" data-media-number></label>
            <label>Minimum height in pixels<input name="image_min_height" type="number" min="0" data-media-number></label>
            <label>Maximum height in pixels<input name="image_max_height" type="number" min="0" data-media-number></label>
            </details>
            <details><summary>Library identity</summary>
            <label>Library UUID<input name="library_uid" placeholder="Generated when saved" spellcheck="false" aria-describedby="lib-uid-help"></label>
            <small id="lib-uid-help">Use the library UUID from Noctiflux to match this folder in imported blueprints.</small>
            </details><details><summary>Output destination</summary>
            <label>Output mode<select name="output_mode"><option value="existing">Configured destination or download only</option><option value="replace">Replace original</option><option value="new_location">New location</option></select></label>
            <label>Output folder (required for New location)<span class="path-field"><input name="destination" placeholder="/path/to/finished"><button type="button" data-browse="destination">Browse</button></span></label>
            <label style="display:block"><input style="width:auto" type="checkbox" name="preserve_path" checked> Preserve relative folder structure</label>
            <label>On completion in new location<select name="completion"><option value="keep">Keep original</option><option value="delete_file">Delete original file</option><option value="delete_folder">Delete original and clean its folder</option></select></label>
            <label>Unprocessed files in new location<select name="unprocessed"><option value="leave">Leave original</option><option value="move">Move to output folder</option></select></label>
            <label>Existing filename<select name="collision"><option value="skip">Skip delivery</option><option value="unique">Save with a numbered filename</option></select></label>
            <label>Keep replaced and deleted originals in the recycle bin for how many days (0 to delete them at once)<input name="recycle_days" type="number" min="0" max="3650" value="0" required></label>
            <label style="display:block"><input style="width:auto" type="checkbox" name="ask_first"> Ask before changing originals. Results wait on the Safeguards page</label>
            </details><details><summary>Scan settings</summary>
            <label>Queue priority (higher runs first)<input name="priority" type="number" min="-2147483648" max="2147483647" value="0" required></label>
            <label>Hold minutes<input name="hold_minutes" type="number" min="0" max="2147483647" value="0" required></label>
            <label>New attempts after a failure (0 to leave the file as failed)<input name="retries" type="number" min="0" max="10" value="0" required></label>
            <label>Minutes before the first new attempt. Every next one waits twice as long, up to a day<input name="retry_minutes" type="number" min="1" max="1440" value="5" required></label>
            <label>Wait until these libraries are finished (Ctrl-click for several or none)<select name="after" multiple size="4"></select></label>
            <label>Max runners (0 for unlimited)<input name="max_runners" type="number" min="0" max="2147483647" value="0" required></label>
            <label><span id="lib-processing-order-label">Processing order</span><select name="processing_order" aria-labelledby="lib-processing-order-label">
                <option value="0">As found</option><option value="1">Random</option>
                <option value="2">Smallest first</option><option value="3">Largest first</option>
                <option value="4">Newest first</option><option value="5">Oldest first</option>
                <option value="6">Alphabetical</option>
            </select></label>
            <label>Scan interval in seconds<input name="interval" type="number" min="1" value="30" required></label>
            <label style="display:block"><input style="width:auto" type="checkbox" name="disable_filesystem_events"> Disable file system events</label>
            <label style="display:block"><input style="width:auto" type="checkbox" name="ignore_file_size_changes"> Ignore file size changes</label>
            <label style="display:block"><input style="width:auto" type="checkbox" name="downloads_directory"> Downloads directory</label>
            <label>File detection interval in seconds<input name="file_access_interval" type="number" min="0" max="2147483647"></label>
            <label style="display:block"><input style="width:auto" type="checkbox" name="skip_file_access_tests"> Skip file access tests</label>
            <label>Minimum seconds since last write<input name="settle" type="number" min="0" value="2" required></label>
            <label>Minimum bytes<input name="min_size" type="number" min="0" value="0" required></label>
            <label>Maximum bytes (0 for unlimited)<input name="max_size" type="number" min="0" value="0" required></label>
            <label>Include rules, one per line<textarea name="include"></textarea></label>
            <label><span id="lib-include-syntax">Include syntax</span><select name="include_syntax" aria-labelledby="lib-include-syntax"><option value="simple">Noctiflux expressions</option><option value="glob">Relative path globs</option></select></label>
            <label>Exclude rules, one per line<textarea name="exclude"></textarea></label>
            <label><span id="lib-exclude-syntax">Exclude syntax</span><select name="exclude_syntax" aria-labelledby="lib-exclude-syntax"><option value="simple">Noctiflux expressions</option><option value="glob">Relative path globs</option></select></label>
            <label style="display:block"><input style="width:auto" type="checkbox" name="recursive" checked> Scan subfolders</label>
            <label style="display:block"><input style="width:auto" type="checkbox" name="exclude_hidden" checked> Exclude hidden files and folders</label>
            </details><details><summary>Weekly schedule</summary>
            <label style="display:block"><input style="width:auto" type="checkbox" id="lib-use-schedule"> Limit processing to selected times</label>
            <small>Enter local server times such as 09:00-17:00. Separate ranges with commas. An empty day is closed.</small>
            <div id="lib-days"></div></details><details><summary>Detection conditions</summary><div id="lib-detection"></div></details><label style="display:block"><input style="width:auto" type="checkbox" name="enabled" checked> Enabled</label>
            <footer><button type="button" id="lib-cancel">Cancel</button><button class="hot">Save library</button></footer>
            <p role="alert" id="lib-error"></p></form></dialog>`;
        byId('lib-form').elements.output_mode.onchange = () => showOutputSettings(byId('lib-form'));
        byId('lib-rescan-all').onclick = async event => {
            const target = event.currentTarget;
            target.disabled = true;
            byId('lib-status').textContent = '';
            try { await save({action:'rescan-enabled'}); }
            catch (error) { byId('lib-status').textContent = error.message; }
            finally { target.disabled = false; }
        };
        byId('lib-add').onclick = async () => {
            byId('lib-status').textContent = '';
            try { await window.librarySetup.open(); }
            catch (error) { byId('lib-status').textContent = error.message; }
        };
        byId('lib-add-full').onclick = () => edit();
        for (const browse of byId('lib-form').querySelectorAll('[data-browse]')) browse.onclick = async () => {
            const field = byId('lib-form').elements[browse.dataset.browse];
            try {
                const path = await window.librarySetup.pickFolder('Choose a folder', field.value.trim());
                if (path) field.value = path;
            } catch (error) { byId('lib-error').textContent = error.message; }
        };
        byId('lib-cancel').onclick = () => byId('lib-dialog').close();
        byId('lib-form').onsubmit = async event => {
            event.preventDefault();
            const form = event.currentTarget;
            const payload = Object.fromEntries(new FormData(form));
            if (form.dataset.id) payload.id = Number(form.dataset.id);
            if (payload.flow && !payload.flow.startsWith('failure:')) payload.flow = Number(payload.flow);
            for (const name of ['interval','settle','min_size','max_size','priority','hold_minutes','max_runners','processing_order','recycle_days','retries','retry_minutes']) { if(name in payload) payload[name] = Number(payload[name]); }
            if (payload.file_access_interval === '') delete payload.file_access_interval;
            else payload.file_access_interval = Number(payload.file_access_interval);
            for (const name of ['enabled','recursive','exclude_hidden','preserve_path','disable_filesystem_events','ignore_file_size_changes','downloads_directory','skip_file_access_tests','ask_first']) payload[name] = form.elements[name].checked;
            if (payload.input_type === 'folder') payload.ask_first = false;
            payload.after = [...form.elements.after.selectedOptions].map(option => Number(option.value));
            payload.filter_syntax = {};
            for (const name of ['include','exclude']) {
                const saved = JSON.parse(form.elements[name].dataset.savedRules || '[]');
                payload[name] = payload[name] === saved.join('\n') ? saved : (payload[name] ? payload[name].split('\n') : []);
                payload.filter_syntax[name] = payload[name+'_syntax'];
                delete payload[name+'_syntax'];
            }
            if (form.elements.extensions.dataset.preserve === 'true') delete payload.extensions;
            else payload.extensions = payload.extensions.split(',');
            for (const name of ['video_codecs','audio_codecs','image_codecs']) payload[name] = payload[name].split(',').map(value=>value.trim()).filter(Boolean);
            for (const input of form.querySelectorAll('[data-media-number]')) payload[input.name] = Number(input.value);
            payload.video_resolutions = Array.from(form.elements.video_resolutions.selectedOptions, option=>Number(option.value));
            payload.skip_already_processed = form.elements.skip_already_processed.checked;
            payload.detection = {};
            for (const key of Object.keys(detectionFields)) {
                const mode = payload['dmode_' + key];
                const lower = payload['dlower_' + key];
                if (mode !== 'any') {
                    const date = ['before','after'].includes(mode);
                    const saved = form.elements['dlower_' + key].dataset;
                    const originalRule = JSON.parse(saved.originalRule || 'null');
                    const rule = originalRule?.mode === mode && lower === saved.originalValue
                        ? originalRule : {mode, lower: date ? new Date(lower).getTime()/1000 : Number(lower)};
                    if (['between','outside'].includes(mode)) rule.upper = Number(payload['dupper_' + key]);
                    payload.detection[key] = rule;
                }
                for (const prefix of ['dmode_','dlower_','dupper_']) delete payload[prefix + key];
            }
            try { payload.schedule = readSchedule(form); }
            catch (error) { byId('lib-error').textContent = error.message; return; }
            for (let day=0; day<7; day++) delete payload['weekday'+day];
            event.submitter.disabled = true;
            try { await save(payload); byId('lib-dialog').close(); }
            catch (error) { byId('lib-error').textContent = error.message; }
            finally { event.submitter.disabled = false; }
        };
    }
    window.renderLibraries = data => {
        latest = data;
        const host = byId('libraries');
        if (!host) return;
        if (!mounted) { mount(host); mounted = true; }
        for (const id of ['lib-add', 'lib-add-full']) byId(id).hidden = !window.librarySetup.allowed(data);
        byId('lib-rescan-all').hidden = !consoleArea(data,'Libraries',data.role === 'admin');
        // Only what a row shows: the choices behind a blueprint or formula name count too.
        redraw(byId('lib-list'), data.libraries || [], () => rows(data),
            [data.role, data.permissions, flowChoices(data).map(f => [f.id, f.name]), (data.libraryFormulas || data.formulas || []).map(f => [f.uid, f.name])]);
    };
    function rows(data) {
        const list = document.createDocumentFragment();
        for (const lib of data.libraries || []) {
            const row = document.createElement('div');
            row.className = 'item';
            row.dataset.row = lib.id;
            const title = document.createElement('strong');
            title.textContent = lib.name;
            const summary = document.createElement('small');
            const flow = lib.formula ? (data.libraryFormulas || data.formulas).find(f=>f.uid===lib.formula)
                : flowChoices(data).find(f => f.id === lib.flow);
            summary.textContent = [lib.path, flow?.name, 
                lib.files + ' tracked', 'Priority ' + lib.priority, lib.schedule ? 'Scheduled' : '', lib.issue].filter(Boolean).join(' · ');
            row.append(title, summary, button('Edit', () => edit(lib)),window.auditObjectButton('Library',lib.id));
            if (consoleArea(data,'Libraries',data.role === 'admin')) row.append(button('Manage', () => manage(lib)));
            if (lib.enabled) row.append(button('Rescan', async () => {
                try { await save({id: lib.id, name: lib.name, action: 'rescan'}); }
                catch (error) { byId('lib-status').textContent = error.message; }
            }));
            list.append(consoleShell.line(row, lib.issue ? ['Needs attention', 'bad'] : lib.enabled ? ['Watching', 'good'] : ['Paused', 'off']));
        }
        if (!list.children.length) list.append('No libraries yet. A library is a folder Noctiflux watches: files in it go through a blueprint by themselves.');
        return [...list.childNodes];
    }
})();
