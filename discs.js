// The Discs page: films and music from the discs in the drives of the server.
(() => {
    const {node, button, many, when, field, numberInput, checkbox, part} = window.pageKit
    let state = null, built = null, loading = false, readAt = 0

    async function request(body) {
        const response = await fetch('/discs', body ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)} : {cache: 'no-store'})
        if (!response.ok) throw await refusal(response, 'Could not read the drives')
        state = await response.json()
        readAt = Date.now()
        draw()
    }
    async function act(control, body) {
        control.disabled = true
        built.status.textContent = built.error.textContent = ''
        try { await request(body); return true }
        catch (failure) { built.error.textContent = failure.message; return false }
        finally { control.disabled = false }
    }
    const select = (label, options) => {
        const created = node('select')
        created.append(...options.map(([value, text]) => new Option(text, value)))
        return {input: created, label: field(label, created)}
    }

    function build() {
        const status = node('p', 'guard-status'), error = node('p', 'guard-error')
        status.setAttribute('role', 'status')
        error.setAttribute('role', 'alert')
        const drives = part('Drives', 'What is happening in the drives of this server.')
        const on = checkbox('Read each disc that is put in'), films = node('input'), music = node('input'), lookup = checkbox('Ask MusicBrainz for the names of the songs, and for the cover'), eject = checkbox('Open the drive when a disc is done')
        films.placeholder = '/media/films'
        music.placeholder = '/media/music'
        const titles = select('Take from a movie disc', [['longest', 'The longest title, usually the movie'], ['all', 'All long titles, for series']]), format = select('Save music as', [['flac', 'FLAC, without loss'], ['mp3', 'MP3, 320 kbit/s']])
        const minutes = numberInput(0, 600), length = field('Shortest title in minutes', minutes), save = node('button', 'hot', 'Save')
        titles.input.addEventListener('change', () => { length.hidden = titles.input.value !== 'all' })
        const form = node('form', '', on.label, field('Folder for movies', films), titles.label, length, field('Folder for music', music), format.label, lookup.label, eject.label,
            node('small', '', 'Copy-protected discs, which most bought movies are, are recognized and left alone.'), node('div', 'explore-actions', save))
        form.oninput = () => { form.dataset.touched = 'yes' }
        form.onsubmit = async event => {
            event.preventDefault()
            const body = {action: 'save', on: on.input.checked, films: films.value, music: music.value, titles: titles.input.value, minutes: Number(minutes.value), format: format.input.value, lookup: lookup.input.checked, eject: eject.input.checked}
            if (await act(save, body)) {
                delete form.dataset.touched
                built.status.textContent = 'Saved.'
                draw()
            }
        }
        const settings = part('Disc settings', 'Choose folders that belong to your libraries, and their blueprints take over from there.')
        settings.list.append(form)
        const history = part('History', 'The last discs.')
        document.getElementById('discs').append(status, error, drives.section, settings.section, history.section)
        return {status, error, drives, form, on: on.input, films, music, titles: titles.input, format: format.input, minutes, lookup: lookup.input, eject: eject.input, history}
    }

    function draw() {
        if (!built) return
        redraw(built.drives.list, state.drives, () => state.drives.length ? state.drives.map(entry => {
            const read = button('Read this disc', () => act(read, {action: 'read', drive: entry.drive})), open = button('Open', () => act(open, {action: 'eject', drive: entry.drive})),
                stop = button('Stop', () => act(stop, {action: 'stop', drive: entry.drive}))
            return node('div', 'item', node('strong', '', entry.drive), entry.problem ? node('p', 'guard-error', entry.problem) : node('small', '', entry.now || entry.state),
                node('div', 'explore-actions', ...(entry.now ? [stop] : entry.problem ? [] : [...(entry.state === 'a disc is in' ? [read] : []), open])))
        }) : [node('small', '', 'No drive was found. In Docker, hand it to the container, for example with --device /dev/sr0, and add the group that owns it with --group-add.')])
        redraw(built.history.list, state.history, () => state.history.length ? state.history.map(entry => node('div', 'item',
            node('strong', '', entry.name || (entry.kind === 'music' ? 'Music CD' : 'Disc')), node('small', '', [when(entry.at), entry.files.length && many(entry.files.length, 'file'), entry.seconds >= 60 && many(Math.round(entry.seconds / 60), 'minute')].filter(Boolean).join(' · ')),
            entry.problem ? node('p', 'guard-error', entry.problem) : null, ...(entry.notes || []).map(note => node('small', '', note)))) : [node('small', '', 'No disc was read yet.')])
        if (built.form.dataset.touched) return
        for (const name of ['on', 'lookup', 'eject']) built[name].checked = state.settings[name]
        for (const name of ['films', 'music', 'titles', 'format', 'minutes']) built[name].value = state.settings[name]
        built.titles.dispatchEvent(new Event('change'))
    }

    window.renderDiscs = async data => {
        if (data.role !== 'admin' || document.getElementById('discs').hidden || loading) return
        if (built && Date.now() - readAt < (state?.drives.some(entry => entry.now) ? 2000 : 6000)) return
        loading = true
        try {
            if (!built) {
                state = null
                const response = await fetch('/discs', {cache: 'no-store'})
                if (!response.ok) throw await refusal(response, 'Could not read the drives')
                state = await response.json()
                readAt = Date.now()
                built = build()
                draw()
            } else await request()
            if (built.failed) built.error.textContent = built.failed = ''
        } catch (failure) { if (built) built.error.textContent = built.failed = failure.message }
        finally { loading = false }
    }
})()
