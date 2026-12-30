// The Requests page: search for films and series, ask for them, and answer what others ask for.
(() => {
    const {node, button, many, when, size, field, numberInput, checkbox, part, edit} = window.pageKit
    const lists = {trending: 'Trending', films: 'Popular movies', shows: 'Popular series', cinema: 'In cinemas', upcoming: 'Coming soon'}
    const kinds = {film: 'Movie', show: 'Series'}
    const services = {film: 'Radarr', show: 'Sonarr'}
    const states = {Waiting: ['Waiting for an answer', 'busy'], Approved: ['Approved', 'good'], Getting: ['On its way', 'busy'], Available: ['Available', 'good'],
        Declined: ['Declined', 'bad'], 'Some episodes': ['Some episodes are here', '']}
    let state = null, built = null, loading = false, readAt = 0, shown = null, turn = 0

    async function send(body) {
        const response = await fetch('/requests', body ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)} : {cache: 'no-store'})
        if (!response.ok) throw await refusal(response, 'Could not read the requests')
        return response.json()
    }
    async function refresh(body) {
        const answer = await send(body)
        state = answer
        readAt = Date.now()
        draw()
        if (body && shown) {
            // The titles found above show what has just become of them.
            for (const card of shown.results) {
                const found = state.requests.filter(entry => entry.kind === card.kind && titled(entry) === titled(card)).map(entry => entry.status)
                if (found.length) card.state = ['Getting', 'Approved', 'Waiting', 'Available'].find(name => found.includes(name)) || null
            }
            drawFound()
        }
        return answer
    }
    async function act(control, body, question) {
        if (question && !confirm(question)) return
        control.disabled = true
        built.status.textContent = built.error.textContent = ''
        try { built.status.textContent = (await refresh(body)).message || '' }
        catch (failure) { built.error.textContent = failure.message }
        finally { control.disabled = false }
    }

    const titled = entry => entry.title + (entry.year ? ' (' + entry.year + ')' : '')
    const mark = name => states[name] ? node('span', 'dash-state ' + states[name][1], states[name][0]) : null
    function poster(entry) {
        // The title is written beside it, so only the eye needs this one.
        const blank = () => {
            const created = node('span', 'request-poster request-blank', entry.title)
            created.setAttribute('aria-hidden', 'true')
            return created
        }
        if (!entry.poster) return blank()
        const image = node('img', 'request-poster')
        Object.assign(image, {src: '/request-picture/' + entry.poster, alt: '', loading: 'lazy'})
        image.onerror = () => image.replaceWith(blank())
        return image
    }

    // ----- finding something
    async function find(body, more = false) {
        const mine = ++turn
        built.error.textContent = built.status.textContent = ''
        built.more.disabled = true
        built.found.setAttribute('aria-busy', 'true')
        try {
            const page = more ? shown.page + 1 : 1
            const answer = await send({...body, page})
            if (mine !== turn) return  // Something else was searched for in the meantime.
            const known = new Set(more ? shown.results.map(cardKey) : [])
            shown = {body, page, more: answer.more, results: [...(more ? shown.results : []), ...answer.results.filter(card => !known.has(cardKey(card)))]}
            drawFound()
        } catch (failure) { if (mine === turn) built.error.textContent = failure.message }
        finally { if (mine === turn) { built.more.disabled = false; built.found.removeAttribute('aria-busy') } }
    }
    const cardKey = card => card.kind + card.source + card.id
    function drawFound() {
        built.nothing.hidden = !shown || shown.results.length > 0
        built.more.hidden = !shown?.more
        for (const chip of built.chips.children) chip.setAttribute('aria-pressed', String(shown?.body.list === chip.dataset.list))
        built.found.replaceChildren(...(shown?.results || []).map(card => {
            const created = button('', () => void open(card, created), 'request-card')
            created.append(poster(card), node('strong', '', card.title), node('small', '', [kinds[card.kind], card.year].filter(Boolean).join(' · ')), mark(card.state) || '')
            return created
        }))
    }

    async function open(card, control) {
        control.disabled = true
        built.error.textContent = ''
        let entry
        try { entry = await send({action: 'look', kind: card.kind, source: card.source, id: card.id}) }
        catch (failure) { built.error.textContent = failure.message; return }
        finally { control.disabled = false }

        const dialog = node('dialog', 'request-dialog'), heading = node('h2', '', titled(entry)), error = node('p', 'guard-error'), note = node('textarea'), go = node('button', 'hot', 'Ask for it')
        heading.id = 'requestTitle'
        dialog.setAttribute('aria-labelledby', heading.id)
        error.setAttribute('role', 'alert')
        Object.assign(note, {maxLength: 500, rows: 2})
        const boxes = [], seasons = node('fieldset', 'request-seasons', node('legend', '', 'Seasons'))
        for (const [season, about] of Object.entries(entry.seasons || {}).sort(([a], [b]) => a - b)) {
            const box = checkbox('Season ' + season), known = states[about.state]
            box.input.value = season
            box.input.disabled = about.state !== null && about.state !== 'Waiting'
            box.label.append(node('small', '', [about.episodes && many(about.episodes, 'episode'), known ? known[0] : about.have && about.have + ' here'].filter(Boolean).join(' · ')))
            boxes.push(box.input)
            seasons.append(box.label)
        }
        const free = boxes.filter(input => !input.disabled), film = entry.kind === 'film'
        const all = checkbox('All seasons')
        all.input.onchange = () => { for (const input of free) input.checked = all.input.checked; ready() }
        seasons.onchange = () => { all.input.checked = free.every(input => input.checked); ready() }
        const ready = () => { go.disabled = !film && !free.some(input => input.checked) }
        if (free.length > 1) seasons.querySelector('legend').after(all.label)
        if (free.length === 1) free[0].checked = true
        ready()
        const open = film ? !['Approved', 'Getting', 'Available'].includes(entry.state) : free.length > 0
        const limit = state.limits[entry.kind]
        const form = node('form', '', node('div', 'request-about', poster(entry), node('div', '', heading, mark(entry.state), node('p', '', entry.overview || 'There is no description.'))),
            film ? null : seasons,
            open ? field('Note for the administrator (optional)', note) : null,
            open && limit ? node('small', '', limit.used + ' of ' + many(limit.most, entry.kind === 'film' ? 'film' : 'season') + ' used in ' + many(limit.days, 'day')) : null,
            error, consoleShell.foot(button(open ? 'Cancel' : 'Close', () => dialog.close()), open ? go : null,
                entry.play && button('Play', () => { dialog.close(); location.hash = entry.play })))
        form.onsubmit = async event => {
            event.preventDefault()
            go.disabled = true
            error.textContent = ''
            try {
                const answer = await refresh({action: 'ask', kind: entry.kind, source: entry.source, id: entry.id, seasons: free.filter(input => input.checked).map(input => Number(input.value)), note: note.value})
                dialog.close()
                built.status.textContent = titled(entry) + ': ' + answer.message
            } catch (failure) { error.textContent = failure.message; ready() }
        }
        dialog.append(form)
        dialog.onclose = () => dialog.remove()
        document.body.append(dialog)
        dialog.showModal()
    }

    // ----- the list of requests
    function lines(entry) {
        const found = []
        if (entry.seasons) found.push('Season' + (entry.seasons.length > 1 ? 's ' : ' ') + entry.seasons.map(season => {
            const [have, total] = entry.have?.[season] || []
            return season + (have && entry.status !== 'Available' ? ' (' + have + ' of ' + (total || '?') + ' episodes)' : '')
        }).join(', '))
        if (state.admin) found.push(entry.people.length ? 'For ' + entry.people.map(person => person.account).join(', ') + ' · asked ' + when(entry.created) : 'Asked ' + when(entry.created))
        else found.push('Asked ' + when(entry.people[0]?.added || entry.created))
        for (const person of entry.people) if (person.note) found.push((state.admin ? person.account + ': ' : '') + '“' + person.note + '”')
        if (entry.reason) found.push('Reason: ' + entry.reason)
        if (entry.status === 'Getting' && entry.progress !== null) found.push(Math.round(entry.progress * 100) + '% downloaded')
        for (const torrent of entry.torrents || []) found.push('Torrent: ' + (torrent.name || 'asking others for its name') + (torrent.done ? ' (complete)' : ''))
        if (entry.problem) found.push(entry.problem)
        else if (entry.status === 'Getting' && entry.torrents?.length && entry.torrents.every(torrent => torrent.done))
            found.push('Not every episode was recognized in the torrents. Add another one, or mark this as available.')
        else if (state.admin && entry.status === 'Approved') found.push(state.sources[entry.kind] ? 'Being handed over to ' + services[entry.kind]
            : services[entry.kind] + ' is not connected. Add the files to a library yourself, and they are recognized by their name' + (state.torrents ? ', or add a torrent.' : '.'))
        return found
    }
    function row(entry) {
        const actions = []
        if (entry.status === 'Available' && state.player) actions.push(button('Play', event => void play(entry, event.currentTarget)))
        const add = (text, body, question, className) => {
            const created = button(text, () => void act(created, {...body, id: entry.id}, question), className)
            actions.push(created)
        }
        if (state.admin) {
            if (['Waiting', 'Declined'].includes(entry.status)) actions.push(button('Approve', event => void approve(entry, event.currentTarget), entry.status === 'Waiting' ? 'hot' : ''))
            if (['Waiting', 'Approved'].includes(entry.status)) actions.push(button('Decline', () => decline(entry)))
            if (state.torrents && ['Approved', 'Getting'].includes(entry.status)) actions.push(button('Add torrent', () => addTorrent(entry)))
            if (entry.problem) add('Try again', {action: 'retry'})
            const menu = node('div', 'item-menu'), more = node('details', 'item-more', node('summary', '', 'More'), menu)
            const keep = actions.length
            if (['Waiting', 'Approved', 'Getting'].includes(entry.status)) add('Mark as available', {action: 'done'})
            add('Remove from the list', {action: 'remove'}, 'Remove this request? Files and entries in ' + services[entry.kind] + (entry.torrents?.length ? ' or Torrents' : '') + ' stay as they are.')
            menu.append(...actions.splice(keep))
            actions.push(more)
        } else if (entry.status === 'Waiting') add('Withdraw', {action: 'withdraw'}, 'Withdraw this request?')
        const created = node('div', 'item request-row', poster(entry), node('strong', '', titled(entry)), ...lines(entry).map(text => node('small', '', text)), ...actions)
        created.dataset.row = entry.id
        return consoleShell.line(created, entry.problem ? ['Needs attention', 'bad'] : states[entry.status])
    }

    async function play(entry, control) {
        control.disabled = true
        built.status.textContent = built.error.textContent = ''
        try { location.hash = (await send({action: 'play', id: entry.id})).address }
        catch (failure) { built.error.textContent = titled(entry) + ': ' + failure.message }
        finally { control.disabled = false }
    }
    function decline(entry) {
        const reason = node('textarea')
        Object.assign(reason, {maxLength: 500, rows: 3})
        edit('Decline ' + titled(entry), () => refresh({action: 'decline', id: entry.id, reason: reason.value}), field('Reason (optional, the people who asked see it)', reason))
    }

    function torrentInput() {
        const input = node('input')
        Object.assign(input, {maxLength: 65536, spellcheck: false, autocomplete: 'off', placeholder: 'magnet:?xt=…'})
        return input
    }
    function addTorrent(entry) {
        const link = torrentInput()
        link.required = true
        edit('Add a torrent for ' + titled(entry), () => refresh({action: 'torrent', id: entry.id, torrent: link.value.trim()}),
            field('Magnet link, or the address of a torrent file', link),
            node('small', '', 'It goes into the usual folder of the Torrents page, and this request follows it.'
                + (state.sources[entry.kind] && !entry.torrents.length ? ' ' + services[entry.kind] + ' may still fetch it as well: remove it there if you do not want that.' : '')))
    }

    async function picks(kind) {
        const found = await send({action: 'choices', kind}), profile = node('select'), folder = node('select')
        profile.append(new Option('The first one', 0), ...found.profiles.map(entry => consoleLanguage.named(new Option(entry.name, entry.id))))
        folder.append(new Option('The first one', ''), ...found.folders.map(entry => new Option(entry.path + (entry.free ? ' (' + size(entry.free) + ' free)' : ''), entry.path)))
        const set = chosen => {
            profile.value = chosen.profile
            folder.value = chosen.folder
            // What was chosen may be gone from the service by now.
            if (profile.selectedIndex < 0) profile.value = 0
            if (folder.selectedIndex < 0) folder.value = ''
        }
        return {...found, profile, folder, set, value: () => ({profile: Number(profile.value), folder: folder.value})}
    }
    async function approve(entry, control) {
        control.disabled = true
        built.error.textContent = ''
        let found = null
        try { found = await picks(entry.kind) }
        catch (failure) { built.error.textContent = failure.message; return }
        finally { control.disabled = false }
        found.set(state.settings[found.service])
        const link = state.torrents ? torrentInput() : null
        const seasons = entry.seasons && node('fieldset', 'request-seasons', node('legend', '', 'Seasons'), ...entry.seasons.map(season => {
            const box = checkbox('Season ' + season)
            box.input.value = season
            box.input.checked = true
            return box.label
        }))
        edit('Approve ' + titled(entry), () => refresh({action: 'approve', id: entry.id, options: found.value(), torrent: link?.value.trim() || null,
            ...(seasons && {seasons: [...seasons.querySelectorAll('input:checked')].map(input => Number(input.value))})}),
        seasons, found.connected ? field('Quality profile in ' + found.service, found.profile) : node('p', '', found.service + ' is not connected, so nothing is fetched by itself. The request stays on the list until the files are in a library.'),
        found.connected ? field('Folder', found.folder) : null,
        link && field('Torrent (optional): a magnet link, or the address of a torrent file' + (found.connected ? '. It is fetched in place of asking ' + found.service : ''), link))
    }

    async function configure(control) {
        control.disabled = true
        built.error.textContent = ''
        const found = {}
        for (const kind of ['film', 'show']) {
            try { found[kind] = await picks(kind) }
            catch (failure) { found[kind] = {service: services[kind], connected: false, problem: failure.message} }
        }
        control.disabled = false
        const chosen = state.settings, films = numberInput(0, 1000), seasons = numberInput(0, 1000), days = numberInput(1, 365)
        const mail = checkbox('Send email about requests to the recovery address of each account'), service = node('select'), language = node('input'), folders = node('textarea')
        films.value = chosen.films
        seasons.value = chosen.seasons
        days.value = chosen.days
        mail.input.checked = chosen.mail
        service.append(new Option('Nobody', ''), ...state.services.map(name => new Option(name, name)))
        service.value = chosen.service
        Object.assign(language, {value: chosen.language, required: true, pattern: '[a-z]{2}(-[A-Z]{2})?', maxLength: 5})
        Object.assign(folders, {value: chosen.folders.join('\n'), rows: 2, spellcheck: false})
        const trusted = state.accounts.map(name => {
            const box = checkbox(name)
            box.input.value = name
            box.input.checked = chosen.automatic.includes(name)
            return box
        })
        const handover = ['film', 'show'].flatMap(kind => {
            const entry = found[kind]
            if (!entry.connected) return [node('p', '', entry.problem || entry.service + ' is not connected. Enter it under Media connections to have approved ' + (kind === 'film' ? 'movies' : 'series') + ' fetched.')]
            entry.set(chosen[entry.service])
            return [field('Quality profile in ' + entry.service, entry.profile), field('Folder in ' + entry.service, entry.folder)]
        })
        edit('Request settings', () => refresh({action: 'settings', films: Number(films.value), seasons: Number(seasons.value), days: Number(days.value), mail: mail.input.checked,
            service: service.value, language: language.value.trim(), folders: folders.value.split('\n').map(line => line.trim()).filter(Boolean),
            automatic: trusted.filter(box => box.input.checked).map(box => box.input.value),
            Radarr: found.film.connected ? found.film.value() : chosen.Radarr, Sonarr: found.show.connected ? found.show.value() : chosen.Sonarr}),
        ...handover,
        trusted.length ? node('fieldset', 'request-seasons', node('legend', '', 'Approve without asking what these accounts ask for'), ...trusted.map(box => box.label)) : null,
        field('Movies each person can ask for (0: no limit)', films), field('Seasons each person can ask for (0: no limit)', seasons), field('In how many days', days),
        field('Tell administrators about new requests through', service), mail.label, state.mail ? null : node('small', '', 'No mail server is set up yet, see Email settings.'),
        field('Language of titles and descriptions', language), field('More folders with finished movies and series, one per line. Libraries are always included.', folders))
    }

    function build() {
        const status = node('p', 'guard-status'), error = node('p', 'guard-error')
        status.setAttribute('role', 'status')
        error.setAttribute('role', 'alert')
        const text = node('input'), kind = node('select'), go = node('button', 'hot', 'Search')
        Object.assign(text, {type: 'search', required: true, maxLength: 200, placeholder: 'Title'})
        text.setAttribute('aria-label', 'Title')
        kind.setAttribute('aria-label', 'What to search for')
        kind.append(new Option('Movies and series', ''), new Option('Movies', 'film'), new Option('Series', 'show'))
        const form = node('form', 'request-search', text, kind, go)
        form.onsubmit = event => {
            event.preventDefault()
            void find({action: 'search', text: text.value.trim(), kind: kind.value || null})
        }
        const chips = node('div', 'request-lists', ...Object.entries(lists).map(([key, name]) => {
            const chip = button(name, () => void find({action: 'browse', list: key}))
            chip.dataset.list = key
            chip.setAttribute('aria-pressed', 'false')
            return chip
        }))
        const nothing = node('small', '', 'Nothing was found.'), found = node('div', 'request-cards'), more = button('Show more', () => void find(shown.body, true), 'guard-end')
        nothing.hidden = more.hidden = true
        const credit = node('small', 'request-credit', 'Titles and pictures come from TMDB. This product uses the TMDB API but is not endorsed or certified by TMDB.')
        const missing = node('p', 'guard-error')
        const ask = part('Ask for something', 'Search for a movie or a series that you miss here. An administrator decides about it.', missing, form, chips, nothing, found, more, credit)
        const settings = button('Request settings', () => void configure(settings))
        const waiting = part('Waiting for your answer', 'What people have asked for. Nothing is fetched before you approve it.')
        const all = part('All requests', '', settings)
        document.getElementById('requests').append(status, error, waiting.section, ask.section, all.section)
        return {status, error, form, chips, nothing, found, more, credit, missing, settings, waiting, all}
    }

    function draw() {
        if (!built || !state) return
        const {tmdb, film, show} = state.sources, usable = tmdb || film || show
        built.missing.textContent = usable ? '' : state.admin ? 'Enter a TMDB access token under Integrations, or connect Radarr or Sonarr under Media connections.' : 'Requests are not set up yet. Ask an administrator.'
        built.form.hidden = !usable
        built.chips.hidden = built.credit.hidden = !tmdb
        built.settings.hidden = !state.admin
        built.all.section.querySelector('.guard-about').textContent = state.admin ? 'Approved requests go to Radarr and Sonarr when they are connected.' : 'What you have asked for, and what became of it.'
        const waiting = state.admin ? state.requests.filter(entry => entry.status === 'Waiting') : [], others = state.requests.filter(entry => !waiting.includes(entry))
        built.waiting.section.hidden = !waiting.length
        built.waiting.count.textContent = waiting.length || ''
        built.all.count.textContent = others.length || ''
        redraw(built.waiting.list, waiting, () => waiting.map(row))
        redraw(built.all.list, others, () => others.length ? others.map(row) : [node('small', '', state.admin ? 'There are no other requests.' : 'You have not asked for anything yet.')], state.sources)
    }

    window.renderRequests = async () => {
        if (document.getElementById('requests').hidden) return
        built ??= build()
        const busy = state?.requests.some(entry => ['Approved', 'Getting'].includes(entry.status))
        if (loading || Date.now() - readAt < (busy ? 3000 : 10000)) return
        // An open menu would close under the hand.
        if (document.querySelector('#requests .item-more[open]')) return
        loading = true
        try {
            const first = !state
            await refresh()
            if (built.failed) built.error.textContent = built.failed = ''
            if (first && state.sources.tmdb) void find({action: 'browse', list: 'trending'})
        } catch (failure) { built.error.textContent = built.failed = failure.message }
        finally { loading = false }
    }
})()
