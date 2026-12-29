// The Torrents page: what is being downloaded and shared, and the settings of the client.
(() => {
    const {node, button, many, when, size, field, numberInput, checkbox, part, edit} = window.pageKit
    let state = null, built = null, loading = false, readAt = 0
    const tones = {Complete: 'good', Sharing: 'good', Downloading: 'busy', Finishing: 'busy', Checking: 'busy', Error: 'bad', Waiting: 'bad', 'Choose files': 'bad'}

    async function send(address, body) {
        const response = await fetch(address, body ? {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body)} : {cache: 'no-store'})
        if (!response.ok) throw await refusal(response, 'Could not read the torrents')
        return response.json()
    }
    async function request(body) {
        state = await send('/torrents', body)
        readAt = Date.now()
        draw()
    }
    async function act(control, body, question) {
        if (question && !confirm(question)) return
        control.disabled = true
        built.error.textContent = ''
        try { await request(body) }
        catch (failure) { built.error.textContent = failure.message }
        finally { control.disabled = false }
    }

    function build() {
        const error = node('p', 'guard-error'), problem = node('p', 'guard-error'), speed = node('p', 'guard-now')
        error.setAttribute('role', 'alert')
        const add = button('Add torrents', () => addTorrents(), 'hot'), settings = button('Torrent settings', () => editSettings())
        const list = part('Torrents', 'Finished files go to a folder on this server. Point a library at that folder to process them. Download only what you are allowed to.',
            node('div', 'torrent-actions', add, settings), speed)
        document.getElementById('torrents').append(error, problem, list.section)
        return {error, problem, speed, add, settings, list}
    }

    const rate = bytes => size(bytes) + '/s'
    function remaining(seconds) {
        if (seconds < 60) return 'less than a minute left'
        const minutes = Math.round(seconds / 60)
        if (minutes < 60) return many(minutes, 'minute') + ' left'
        return minutes < 2880 ? many(Math.round(minutes / 60), 'hour') + ' left' : many(Math.round(minutes / 1440), 'day') + ' left'
    }
    function figures(entry) {
        const ratio = entry.size ? ' (ratio ' + ((entry.uploaded || 0) / entry.size).toFixed(2) + ')' : ''
        if (entry.status === 'Complete') return [size(entry.size), 'shared ' + size(entry.uploaded || 0) + ratio, entry.finished && 'finished ' + when(entry.finished)].filter(Boolean).join(' · ')
        if (entry.status === 'Sharing') return [size(entry.size), 'shared ' + size(entry.uploaded || 0) + ratio, rate(entry.up || 0) + ' up', many(entry.peers || 0, 'peer')].join(' · ')
        if (entry.status === 'Looking for details') return 'Asking others for the list of files · ' + many(entry.peers || 0, 'peer')
        const facts = [entry.wanted ? size(entry.done) + ' of ' + size(entry.wanted) : entry.size ? size(entry.size) : '']
        if (entry.status === 'Downloading') {
            facts.push(rate(entry.down) + ' down', rate(entry.up) + ' up', many(entry.peers, 'peer') + ', ' + many(entry.seeds, 'seed'))
            if (entry.down > 1024) facts.push(remaining((entry.wanted - entry.done) / entry.down))
        }
        return facts.filter(Boolean).join(' · ')
    }
    const unfinished = entry => !['Complete', 'Sharing'].includes(entry.status)

    function row(entry) {
        const facts = node('small', 'torrent-facts'), bar = unfinished(entry) ? node('progress', 'torrent-bar') : null
        if (bar) {
            bar.max = 1
            bar.setAttribute('aria-label', 'Progress of ' + entry.name)
        }
        const more = node('details', 'item-more', node('summary', '', 'More')), menu = node('div', 'item-menu')
        more.append(menu)
        const extra = (text, body, question) => {
            const control = button(text, () => void act(control, {...body, id: entry.id}, question))
            menu.append(control)
        }
        const actions = []
        if (entry.status === 'Choose files') actions.push(button('Choose files', () => void chooseFiles(entry), 'hot'))
        else if (!['Complete', 'Off', 'Starting', 'Looking for details'].includes(entry.status)) actions.push(button('Files', () => void chooseFiles(entry)))
        if (entry.status !== 'Complete' && entry.status !== 'Choose files') {
            const again = entry.status === 'Error'
            const control = button(entry.paused ? 'Resume' : again ? 'Try again' : 'Pause', () => void act(control, {action: entry.paused || again ? 'resume' : 'pause', id: entry.id}))
            actions.push(control)
        }
        if (entry.status === 'Sharing') extra('Stop sharing', {action: 'stop'})
        if (entry.status === 'Queued') extra('Download first', {action: 'first'})
        if (!['Complete', 'Off'].includes(entry.status)) {
            extra('Look for more peers', {action: 'announce'})
            extra('Check the files again', {action: 'recheck'})
        }
        extra('Remove', {action: 'remove'}, unfinished(entry) ? 'Remove this torrent and what it has downloaded so far?' : 'Remove this torrent from the list? Its finished files stay.')
        const created = node('div', 'item', node('strong', '', entry.name), bar, facts, node('small', '', entry.target ? entry.folder.replace(/[\\/]$/, '') + '/' + entry.target : entry.folder),
            entry.error && node('small', '', entry.error), entry.note && node('small', '', entry.note), ...actions, more)
        for (const child of [...created.childNodes]) if (child.nodeType === Node.TEXT_NODE) child.remove()
        created.dataset.row = entry.id
        return consoleShell.line(created, [entry.status, tones[entry.status] || ''])
    }

    function draw() {
        if (!built || !state) return
        built.add.disabled = !state.settings.enabled
        built.problem.textContent = state.available ? state.problem || '' : 'Torrents need the libtorrent package. Install requirements-torrents.txt on this server.'
        const running = state.torrents.filter(entry => entry.down !== undefined)
        const total = key => running.reduce((sum, entry) => sum + (entry[key] || 0), 0)
        built.speed.textContent = state.settings.enabled ? rate(total('down')) + ' down · ' + rate(total('up')) + ' up' : 'Torrents are turned off. Turn them on under Torrent settings.'
        built.list.count.textContent = state.torrents.length || ''
        // Newest first. Only a change of state draws a row again; the numbers below change in place.
        const shown = [...state.torrents].reverse()
        const reading = built.list.list.querySelector('.item-more[open]')  // An open menu stays until it is closed.
        if (!reading) redraw(built.list.list, shown.map(entry => [entry.id, entry.name, entry.status, entry.paused, entry.error, entry.note, entry.target]),
            () => shown.length ? shown.map(row) : [node('small', '', 'No torrents yet.')])
        for (const entry of shown) {
            const drawn = built.list.list.querySelector('[data-row="' + entry.id + '"]')
            if (!drawn) continue
            const text = figures(entry), facts = drawn.querySelector('.torrent-facts'), bar = drawn.querySelector('progress')
            if (facts.textContent !== text) facts.textContent = text
            if (bar) bar.value = entry.wanted ? entry.progress || 0 : 0
        }
    }

    function folderField(text, input) {
        return field(text, node('span', 'path-field', input))
    }

    function addTorrents() {
        const links = node('textarea'), files = node('input'), folder = node('input'), choose = checkbox('Let me choose the files before the download starts')
        Object.assign(links, {rows: 4, placeholder: 'magnet:?xt=… or https://…', spellcheck: false})
        Object.assign(files, {type: 'file', accept: '.torrent', multiple: true})
        Object.assign(folder, {value: state.settings.folder, required: true})
        const taken = new Set()
        edit('Add torrents', async () => {
            const wanted = links.value.split(/\s+/).filter(Boolean), chosen = [...files.files]
            if (!wanted.length && !chosen.length) throw new Error('Enter a link or choose a torrent file')
            const problems = []
            async function one(key, name, body) {
                if (taken.has(key)) return  // After a problem with another one, this one is there already.
                try {
                    await request({action: 'add', folder: folder.value, choose: choose.input.checked, ...body})
                    taken.add(key)
                } catch (failure) { problems.push(name + ': ' + failure.message) }
            }
            for (const link of wanted) await one(link, link.slice(0, 60), {source: link})
            for (const file of chosen) {
                const raw = await new Promise((resolve, reject) => {
                    const reader = new FileReader()
                    reader.onload = () => resolve(reader.result.slice(reader.result.indexOf(',') + 1))
                    reader.onerror = () => reject(new Error(file.name + ' could not be read'))
                    reader.readAsDataURL(file)
                })
                await one(file.name + file.size, file.name, {file: raw})
            }
            if (problems.length) throw new Error(problems.join('\n'))
        }, field('Magnet links or addresses of torrent files, one per line', links), field('Torrent files', files), folderField('Folder on this server', folder), choose.label)
    }

    async function chooseFiles(entry) {
        let about
        built.error.textContent = ''
        try { about = await send('/torrents/' + entry.id) }
        catch (failure) { built.error.textContent = failure.message; return }
        const skip = new Set(entry.choose ? [] : entry.skip)
        const boxes = about.files.map(file => {
            const box = checkbox(file.name)
            box.input.checked = !skip.has(file.index)
            box.label.append(node('small', '', size(file.size) + (file.done && file.size ? ' · ' + Math.floor(100 * file.done / file.size) + '%' : '')))
            return {...file, ...box}
        })
        const sum = node('p', 'guard-now'), all = button('All', () => set(true)), none = button('None', () => set(false))
        const count = () => {
            const chosen = boxes.filter(box => box.input.checked)
            sum.textContent = many(chosen.length, 'file') + ' chosen, ' + size(chosen.reduce((total, box) => total + box.size, 0))
        }
        const set = value => { for (const box of boxes) box.input.checked = value; count() }
        const list = node('div', 'torrent-files', ...boxes.map(box => box.label))
        list.onchange = count
        count()
        const trackers = about.trackers.map(tracker => node('small', '', tracker.host + (tracker.error || tracker.message ? ': ' + (tracker.error || tracker.message) : '')))
        edit(entry.name, () => request({action: 'files', id: entry.id, skip: boxes.filter(box => !box.input.checked).map(box => box.index)}),
            node('div', 'torrent-actions', all, none), list, sum,
            node('details', 'torrent-trackers', node('summary', '', 'Trackers'), ...(trackers.length ? trackers : [node('small', '', 'None. Peers are found through other peers.')])))
    }

    function editSettings() {
        const saved = state.settings, inputs = {}
        const text = (name, more = {}) => Object.assign(inputs[name] = node('input'), {value: saved[name] ?? '', autocomplete: 'off', spellcheck: false, ...more})
        const number = (name, min, max, step = 1) => Object.assign(inputs[name] = numberInput(min, max), {value: saved[name], step})
        const check = (name, label) => {
            const box = checkbox(label)
            box.input.checked = saved[name]
            inputs[name] = box.input
            return box.label
        }
        const enabled = check('enabled', 'Download and share torrents')
        const folder = text('folder', {placeholder: '/path/to/a/folder'})
        const names = node('datalist')
        names.id = 'torrentConnections'
        names.append(...state.interfaces.map(name => new Option(name, name)))
        const connection = text('interface', {placeholder: 'any'})
        connection.setAttribute('list', names.id)
        const password = text('proxy_password', {type: 'password', value: '', autocomplete: 'new-password', placeholder: saved.has_password ? 'Saved. Leave empty to keep it.' : ''})
        inputs.enabled.onchange = () => { folder.required = inputs.enabled.checked }
        inputs.enabled.onchange()
        const group = (title, about, ...kids) => [node('h3', '', title), about ? node('p', 'guard-about', about) : '', ...kids]
        edit('Torrent settings', () => {
            const body = {action: 'settings'}
            for (const [name, input] of Object.entries(inputs)) body[name] = input.type === 'checkbox' ? input.checked : input.type === 'number' ? Number(input.value) : input.value
            return request(body)
        }, enabled, folderField('Folder for finished files', folder),
        field('Watch folder: torrent files put here are added (optional)', text('watch')),
        ...group('Speed', '0 means no limit. The speed limits under Safeguards count as well.',
            field('Download, MB per second', number('download', 0, 100000, 'any')), field('Upload, MB per second', number('upload', 0, 100000, 'any')),
            field('Downloads at a time', number('active', 1, 100))),
        ...group('Sharing', 'Finished torrents are shared until one of these is reached. A ratio of 1 gives back as much as was downloaded, 0 turns sharing off after the download.',
            field('Share ratio', number('ratio', 0, 1000, 'any')), field('Hours at most (0: no limit)', number('hours', 0, 100000))),
        ...group('Connection', 'Others in a torrent see the address you connect from. To use only a VPN, enter its network connection: without it nothing is transferred.',
            field('Only through this network connection', connection), names, field('Port', number('port', 1, 65535)),
            check('discover', 'Find peers without a tracker (DHT)'), check('open_port', 'Ask the router to open the port (UPnP)'), check('encrypted', 'Only encrypted connections')),
        ...group('SOCKS5 proxy', 'Optional. When it is set, nothing goes around it.',
            field('Address', text('proxy_host')), field('Port', number('proxy_port', 1, 65535)), field('User name', text('proxy_user')), field('Password', password)))
    }

    window.renderTorrents = async data => {
        if (data.role !== 'admin' || document.getElementById('torrents').hidden) return
        built ??= build()
        const busy = state?.torrents.some(entry => !['Complete', 'Off'].includes(entry.status))
        if (loading || Date.now() - readAt < (busy ? 1500 : 5000)) return
        loading = true
        try { await request(); if (built.failed) built.error.textContent = built.failed = '' }
        catch (failure) { built.error.textContent = built.failed = failure.message }
        finally { loading = false }
    }
})()
