"use strict"
// The frame around every console page: the theme, the rail on the left, the bar above the page and command search.
// Loaded in the page's head, so the chosen theme is set before anything is drawn.
const consoleShell = (() => {
    const byId = id => document.getElementById(id)
    const node = (tag, props = {}, ...kids) => {
        const created = Object.assign(document.createElement(tag), props)
        created.append(...kids.filter(kid => kid !== null && kid !== undefined))
        return created
    }
    const keep = {
        read(key, fallback) { try { return JSON.parse(localStorage.getItem('noctiflux.' + key)) ?? fallback } catch { return fallback } },
        write(key, value) { try { localStorage.setItem('noctiflux.' + key, JSON.stringify(value)) } catch { /* private window: the choice lasts until the page closes */ } },
    }

    // ----- what this account has chosen: its look, and the layout of each page made of panels.
    // The browser keeps a copy, so a page is drawn right the first time. The account's own copy follows it to other devices.
    const prefs = (() => {
        const parts = ['look', 'dashboard', 'queue', 'editor']
        const listeners = {}
        const plain = value => value && typeof value === 'object' && !Array.isArray(value) ? value : {}
        let timer
        const get = part => plain(keep.read('prefs.' + part, {}))
        const unsent = () => { const kept = keep.read('prefs.unsent', []); return Array.isArray(kept) ? kept.filter(part => parts.includes(part)) : [] }
        const heard = part => { for (const listener of listeners[part] || []) listener(get(part)) }
        const post = (part, value) => fetch('/console-preferences', {method: 'POST', keepalive: true, headers: {'Content-Type': 'application/json'}, body: JSON.stringify({part, value})})
        async function send() {
            clearTimeout(timer)
            for (const part of unsent()) {
                const value = get(part)
                const reply = await post(part, value).catch(() => null)
                // A change made while this one was on its way stays on the list.
                if (reply?.ok && JSON.stringify(get(part)) === JSON.stringify(value)) keep.write('prefs.unsent', unsent().filter(other => other !== part))
            }
        }
        function set(part, value) {
            keep.write('prefs.' + part, value)
            keep.write('prefs.unsent', [...new Set([...unsent(), part])])
            clearTimeout(timer)
            timer = setTimeout(send, 600)
        }
        async function load() {
            const reply = await fetch('/console-preferences', {cache: 'no-store'}).catch(() => null)
            if (!reply?.ok) return
            const {account, values} = await reply.json()
            const owner = keep.read('prefs.owner', '')
            // Someone else used this browser before: their choices stay theirs. "local" is the desk before it had accounts.
            const mine = !owner || owner === account || owner === 'local'
            keep.write('prefs.owner', account)
            if (!mine) keep.write('prefs.unsent', [])
            for (const part of parts) {
                if (mine && unsent().includes(part)) continue
                const here = JSON.stringify(get(part))
                if (values[part] === undefined && mine) { if (here !== '{}') set(part, get(part)); continue }
                const kept = plain(values[part])
                if (JSON.stringify(kept) === here) continue
                keep.write('prefs.' + part, kept)
                heard(part)
            }
            await send()
        }
        addEventListener('storage', event => { const part = event.key?.replace('noctiflux.prefs.', ''); if (parts.includes(part)) heard(part) })
        addEventListener('pagehide', () => { for (const part of unsent()) post(part, get(part)).catch(() => {}) })
        return {get, set, load, listen: (part, listener) => (listeners[part] ??= []).push(listener)}
    })()

    // ----- themes. The colors themselves are in theme.css; the two here only draw the sample.
    const themes = [
        ['blueprint', 'Blueprint', '#0B111C', '#7CCBF0', 'A drafting table by moonlight'], ['lamplight', 'Lamplight', '#0B111C', '#F2B24C', 'The same table under an amber lamp'],
        ['true-black', 'True black', '#000000', '#7CCBF0', 'For OLED screens and dark rooms'], ['charcoal', 'Charcoal', '#20201E', '#F2B24C', 'Warm gray with amber'],
        ['aurora', 'Aurora green', '#141820', '#2FD67B', 'The green of Oneirodex'], ['tape-room', 'Tape Room', '#242421', '#FF9A63', 'The copper of Audiotheca'],
        ['drafting-paper', 'Drafting paper', '#EEF2F7', '#1F5FA8', 'Light, with blue ink'],
    ]
    // Every other choice on the Look and density page. The first value of each is the one it starts with.
    const choices = {size: ['normal', 'small', 'large', 'largest'], density: ['normal', 'compact', 'roomy'], corners: ['normal', 'sharp', 'round'],
        width: ['normal', 'full'], motion: ['device', 'reduced'], labels: ['shown', 'hover', 'hidden']}
    const scales = {small: .92, normal: 1, large: 1.14, largest: 1.28}
    function look() {
        const kept = prefs.get('look')
        const now = {theme: themes.some(([key]) => key === kept.theme) ? kept.theme : 'blueprint', accent: /^#[0-9a-f]{6}$/i.test(kept.accent) ? kept.accent : ''}
        for (const [name, values] of Object.entries(choices)) now[name] = values.includes(kept[name]) ? kept[name] : values[0]
        return now
    }
    const light = color => [1, 3, 5].map(at => parseInt(color.slice(at, at + 2), 16) / 255).map(part => part <= .04045 ? part / 12.92 : ((part + .055) / 1.055) ** 2.4)
        .reduce((sum, part, index) => sum + part * [.2126, .7152, .0722][index], 0)
    const contrast = (one, two) => { const [high, low] = [light(one), light(two)].sort((a, b) => b - a); return (high + .05) / (low + .05) }
    function applyLook() {
        const now = look(), root = document.documentElement
        for (const name of ['theme', ...Object.keys(choices)]) root.dataset[name] = now[name]
        root.style.setProperty('--text-scale', scales[now.size])
        if (now.accent) {
            root.style.setProperty('--accent', now.accent)
            root.style.setProperty('--accent-ink', contrast(now.accent, '#07131F') >= contrast(now.accent, '#FFFFFF') ? '#07131F' : '#FFFFFF')
        } else for (const role of ['--accent', '--accent-ink']) root.style.removeProperty(role)
        for (const choice of document.querySelectorAll('[data-theme-choice]')) choice.setAttribute('aria-pressed', String(choice.dataset.themeChoice === now.theme))
        dispatchEvent(new Event('themechange'))
    }
    function changeLook(change) {
        const now = {...look(), ...change}
        for (const [name, values] of Object.entries(choices)) if (now[name] === values[0]) delete now[name]
        if (now.theme === 'blueprint') delete now.theme
        if (!now.accent) delete now.accent
        const {language} = prefs.get('look')
        if (language) now.language = language
        prefs.set('look', now)
        applyLook()
    }
    applyLook()
    // Lets a browser install the page as an app. Browsers offer that only over HTTPS and on this computer itself.
    if ('serviceWorker' in navigator) addEventListener('load', () => navigator.serviceWorker.register('/service-worker.js').catch(() => {}))
    prefs.listen('look', applyLook)

    // One panel of a page, opened in a window of its own: the same page with everything else left out.
    const solo = /^noctiflux-panel:([a-z]+):([a-z]+)$/.exec(window.name)?.slice(1) || null

    // The current value of a color role, for drawing on a canvas.
    function color(role) {
        const probe = node('i')
        probe.style.color = `var(--${role})`
        document.body.append(probe)
        const value = getComputedStyle(probe).color
        probe.remove()
        return value
    }

    // ----- icons, on a 24-unit grid
    const icons = {
        dashboard: 'M4 4h7v9H4zM15 4h5v5h-5zM15 13h5v7h-5zM4 17h7v3H4z',
        libraries: 'M3 7a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v9H3zM3 12h18',
        queue: 'M4 6h16M4 12h11M4 18h7M17 15l4 3-4 3z',
        agentResources: 'M3 5h18v11H3zM9 20h6M12 16v4M7 11l3-3 2 4 2-2h3',
        reports: 'M4 4v16h16M8 16v-5M12 16V7M16 16v-7',
        blueprints: 'M4 4h6v5H4zM14 15h6v5h-6zM7 9v4a3 3 0 0 0 3 3h4',
        editor: 'M5 19l1-4L16 5l3 3L9 18zM14 7l3 3M13 20h7',
        repository: 'M12 3l8 4v10l-8 4-8-4V7zM4 7l8 4 8-4M12 11v10',
        failures: 'M12 4l9 16H3zM12 10v4M12 17h.01',
        tasks: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18M12 7v5l4 2',
        safeguards: 'M12 3l8 3v6c0 5-4 8-8 9-4-1-8-4-8-9V6zM12 8v5M12 16h.01',
        duplicates: 'M8 8h12v12H8zM16 8V4H4v12h4',
        watched: 'M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12zM12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6z',
        explore: 'M10.5 4a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13zM15.5 15.5L21 21M8 12v-2M10.5 12V7.500M13 12v-3',
        discs: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 9.5a2.5 2.5 0 1 0 0 5 2.500 2.500 0 0 0 0-5zM6 12a6 6 0 0 1 6-6',
        player: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM10 8.500l5.500 3.500-5.500 3.500z',
        requests: 'M4 5h16v11h-9l-4 4v-4H4zM12 7.500v6M9 10.500h6',
        feeds: 'M5 19h.01M5 12a7 7 0 0 1 7 7M5 5a14 14 0 0 1 14 14',
        torrents: 'M6 4v7a6 6 0 0 0 12 0V4M6 8h4M14 8h4M10 4v7a2 2 0 0 0 4 0V4M6 4h4M14 4h4M12 17v4',
        storage: 'M7 18a4 4 0 0 1-.6-7.95A6 6 0 0 1 18 9.5a4.3 4.3 0 0 1-.5 8.5zM12 17v-6M9.5 13.5L12 11l2.5 2.5',
        webhooks: 'M9 7a3 3 0 1 1 4 3l3 5M16 18h-8M7 12l3-5M7 12a3 3 0 1 0 1 6M16 15a3 3 0 1 1-1 5',
        dropAdmin: 'M12 3v11M8 10l4 4 4-4M4 15v5h16v-5',
        machine: 'M4 4h16v6H4zM4 14h16v6H4zM8 7h.01M8 17h.01M12 7h5M12 17h5',
        plug: 'M9 3v5M15 3v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v4',
        play: 'M4 5h16v14H4zM10 9l5 3-5 3z',
        box: 'M4 8h16v12H4zM4 8l3-4h10l3 4M10 12h4',
        link: 'M10 14a4 4 0 0 0 6 0l3-3a4 4 0 0 0-6-6l-1 1M14 10a4 4 0 0 0-6 0l-3 3a4 4 0 0 0 6 6l1-1',
        bench: 'M3 9h18M5 9v11M19 9v11M8 5h8v4H8zM9 14h6',
        braces: 'M9 4c-3 0-3 2-3 4s0 4-2 4c2 0 2 2 2 4s0 4 3 4M15 4c3 0 3 2 3 4s0 4 2 4c-2 0-2 2-2 4s0 4-3 4',
        tag: 'M4 4h8l8 8-8 8-8-8zM8 8h.01',
        mail: 'M3 6h18v12H3zM3 7l9 7 9-7',
        lines: 'M5 4h14v16H5zM8 8h8M8 12h8M8 16h5',
        key: 'M8 11a4 4 0 1 0 0 8 4 4 0 0 0 0-8M11 12l8-8M16 7l3 3',
        history: 'M4 12a8 8 0 1 1 2 6M4 6v6h6M12 8v4l3 2',
        tools: 'M14 6a4 4 0 0 1 5 5l-9 9-4-4 9-9M5 5l5 5',
        archive: 'M3 4h18v5H3zM5 9v11h14V9M10 13h4',
        shield: 'M12 3l8 3v6c0 5-4 8-8 9-4-1-8-4-8-9V6zM9 12l2 2 4-4',
        globe: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18',
        user: 'M12 4a4 4 0 1 0 0 8 4 4 0 0 0 0-8M4 21c0-5 4-7 8-7s8 2 8 7',
        leave: 'M10 4H4v16h6M9 12h11M16 8l4 4-4 4',
        help: 'M3 5c3-1 6-1 9 1 3-2 6-2 9-1v14c-3-1-6-1-9 1-3-2-6-2-9-1zM12 6v14',
        search: 'M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14M16 16l5 5',
        language: 'M3 6h11M8.500 4v2M11 6c-1 4-4 7-7 8M6 9c1 2 3 4 5 5M12 20l4-10 4 10M13.500 16.500h5',
        theme: 'M12 3a9 9 0 1 0 0 18zM12 3a9 9 0 0 1 0 18',
        rail: 'M3 5h18v14H3zM9 5v14M5.500 9h1M5.500 12h1',
        menu: 'M4 6h16M4 12h16M4 18h16',
        layout: 'M4 4h16v16H4zM4 10h16M11 10v10', grip: 'M9 6h.01M15 6h.01M9 12h.01M15 12h.01M9 18h.01M15 18h.01', width: 'M4 12h16M8 8l-4 4 4 4M16 8l4 4-4 4',
        fold: 'M6 15l6-6 6 6', unfold: 'M6 9l6 6 6-6', window: 'M13 5h6v6M19 5l-8 8M10 5H5v14h14v-5', close: 'M6 6l12 12M18 6L6 18', more: 'M6 12h.01M12 12h.01M18 12h.01',
        chevron: 'M9 6l6 6-6 6', plus: 'M12 5v14M5 12h14', settings: 'M4 7h9M17 7h3M4 17h3M11 17h9M15 4v6M9 14v6',
    }
    const NS = 'http://www.w3.org/2000/svg'
    function shape(tag, props, ...kids) {
        const created = document.createElementNS(NS, tag)
        for (const [key, value] of Object.entries(props)) created.setAttribute(key, value)
        created.append(...kids)
        return created
    }
    const icon = (name, size = 18) => shape('svg', {class: 'icon', viewBox: '0 0 24 24', width: size, height: size, 'aria-hidden': 'true'},
        shape('path', {d: icons[name] || icons.settings}))
    // The product's mark: the moon over a small blueprint. It keeps its own colors in every theme.
    const mark = (size = 34) => shape('svg', {class: 'brand-mark', viewBox: '0 0 512 512', width: size, height: size, 'aria-hidden': 'true'},
        shape('rect', {width: 512, height: 512, rx: 112, fill: '#182C4A'}),
        shape('path', {d: 'M291 72a98 98 0 1 0 90 136 84 84 0 1 1-90-136z', fill: '#F2B24C'}),
        shape('path', {d: 'M112 372c62 0 62-76 126-76s76 72 160 72', fill: 'none', stroke: '#6FD3F5', 'stroke-width': 30}),
        shape('path', {d: 'M112 372c70 0 80 54 146 54s70-58 140-58', fill: 'none', stroke: '#9DB2CC', 'stroke-width': 30}),
        shape('circle', {cx: 114, cy: 372, r: 38, fill: '#E6EEF8'}), shape('circle', {cx: 398, cy: 368, r: 38, fill: '#F2B24C'}))

    // ----- the rail. Settings start folded; pages start open.
    const groups = [
        ['Workspace', ['dashboard', 'player', 'libraries', 'queue', 'requests', 'safeguards', 'explore', 'duplicates', 'watched', 'agentResources', 'reports']],
        ['Blueprints', ['blueprints', 'editor', 'repository', 'failures']],
        ['Automation', ['tasks', 'feeds', 'torrents', 'discs', 'storage', 'webhooks', 'dropAdmin']],
    ]
    const about = {
        dashboard: 'What Noctiflux is doing now and what it has done lately.',
        libraries: 'Folders Noctiflux watches, and what happens to the files in them.',
        queue: 'Every file by state: waiting, in progress, finished or failed.',
        agentResources: 'The machines that do the work, and how busy each one is.',
        reports: 'What was processed and how much space it saved.',
        blueprints: 'The steps Noctiflux runs on a file. Try one, copy one or draw your own.',
        repository: 'Kept versions of shared files and blueprint templates.',
        failures: 'What happens when a job fails, and the messages it left.',
        tasks: 'Scheduled work for the server itself.',
        safeguards: 'What keeps your originals safe: approvals, trial runs, the recycle bin and file checks.',
        duplicates: 'Files that are in your libraries more than once.',
        watched: 'Movies and episodes that somebody has seen, and how long to keep them.',
        explore: 'Search your libraries, see what is in them, and find pictures and videos that look alike.',
        player: 'Watch movies and series and listen to music from your libraries.',
        requests: 'Ask for a movie or a series, and follow what became of it.',
        feeds: 'Podcasts, video channels and playlists whose new items are downloaded by themselves.',
        torrents: 'Torrents that are downloaded to this server, and shared afterward.',
        discs: 'Movies and music from the discs you put into a drive.',
        storage: 'S3, SFTP, FTP, WebDAV, Dropbox, Google Drive and mailboxes: fetch files from there, and send results back.',
        webhooks: 'Addresses other programs can call to start something here.',
        dropAdmin: 'The portal where people hand in files without a console account.',
    }
    function group(title, open) {
        const folded = keep.read('rail.groups', {})
        const created = node('details', {className: 'rail-group', open: folded[title] ?? open},
            node('summary', {}, icon('chevron', 13), title))
        // Only a click is remembered, so the walkthrough can open a group without leaving it open next time.
        created.firstChild.addEventListener('click', () => keep.write('rail.groups', {...keep.read('rail.groups', {}), [title]: !created.open}))
        return created
    }
    function dress(control, name) {
        const label = control.textContent
        control.className = 'rail-link'
        control.title = label
        // The walkthrough finds it by its English name in every language.
        control.dataset.label = label
        control.replaceChildren(icon(name), node('span', {textContent: label}))
        return control
    }
    // entries: [page id, title, address] for each page the account may open.
    function pages(entries, active) {
        const nav = byId('rail').querySelector('nav')
        const shown = JSON.stringify(entries)
        if (nav.dataset.shown !== shown) {
            nav.dataset.shown = shown
            const found = new Map(entries.map(entry => [entry[0], entry]))
            nav.replaceChildren(...groups.filter(([, ids]) => ids.some(id => found.has(id))).map(([title, ids]) => {
                const box = group(title, true)
                box.append(...ids.filter(id => found.has(id)).map(id => {
                    const [, name, address] = found.get(id)
                    const created = dress(node('a', {href: address, textContent: name}), id)
                    created.dataset.page = id
                    return created
                }))
                return box
            }))
        }
        for (const entry of nav.querySelectorAll('a')) {
            if (entry.dataset.page === active) entry.setAttribute('aria-current', 'page')
            else entry.removeAttribute('aria-current')
        }
        const title = entries.find(([id]) => id === active)?.[1] || 'Workspace'
        byId('viewTitle').textContent = title
        byId('viewAbout').textContent = about[active] || ''
        byId('crumbs').replaceChildren(...[groups.find(([, ids]) => ids.includes(active))?.[0]].filter(name => name && name !== title)
            .flatMap(name => [node('span', {textContent: name}), icon('chevron', 12)]), node('strong', {textContent: title}))
        document.body.dataset.page = active
        document.title = title + ' · Noctiflux'
        drawer(false)
    }
    // sections: {title: [[icon, button], ...]}; account: the signed-in person's own controls.
    function settings(sections, account, name) {
        byId('identity').replaceChildren(...Object.entries(sections).filter(([, controls]) => controls.length).map(([title, controls]) => {
            const box = group(title, false)
            box.classList.add('settings')
            box.append(...controls.map(([picture, control]) => dress(control, picture)))
            return box
        }))
        byId('railSettings').hidden = !byId('identity').childElementCount
        const menu = byId('account')
        menu.hidden = !account.length
        menu.querySelector('div').replaceChildren(node('small', {textContent: 'Signed in as ' + name}),
            ...account.map(([picture, control]) => control.tagName === 'FORM' ? (dress(control.querySelector('button'), picture), control) : dress(control, picture)))
        menu.querySelector('summary span').textContent = name
    }

    const small = () => matchMedia('(max-width:900px)').matches
    function drawer(open) {
        const was = document.body.classList.contains('rail-open')
        document.body.classList.toggle('rail-open', open)
        byId('railToggle')?.setAttribute('aria-expanded', String(small() ? open : menuSize() === 'labels'))
        if (open && !was) byId('rail').querySelector('a[aria-current],a')?.focus({preventScroll: true})
    }
    // The menu shows names, only icons, or nothing. Each device keeps its own size.
    const sizes = ['labels', 'icons', 'hidden']
    const menuSize = () => { const kept = keep.read('rail.menu', 'labels'); return sizes.includes(kept) ? kept : 'labels' }
    function setMenu(size) {
        keep.write('rail.menu', size)
        for (const other of sizes) document.body.classList.toggle('rail-' + other, size === other)
        drawer(false)
    }
    function toggleRail() {
        if (small()) return drawer(!document.body.classList.contains('rail-open'))
        setMenu(menuSize() === 'labels' ? 'icons' : 'labels')
    }
    // Bring a control of the frame into view: unfold its group, open its menu or the drawer.
    // What the last call unfolded is folded again, and null puts everything back.
    function reveal(target) {
        for (const menu of document.querySelectorAll('.bar-menu[open]')) if (!menu.contains(target)) menu.open = false
        const rail = target?.closest('#rail')
        document.body.classList.toggle('rail-hidden', menuSize() === 'hidden' && !rail)
        if (small()) drawer(Boolean(rail))
        const folded = target?.closest('details')
        for (const box of document.querySelectorAll('.rail-group[data-toured]')) if (box !== folded) { box.open = false; delete box.dataset.toured }
        if (rail && folded && !folded.open) folded.dataset.toured = 'yes'
        if (folded && (rail || folded.matches('.bar-menu'))) folded.open = true
        return Boolean(rail || target?.closest('body>header'))
    }

    // ----- command search. Other files add their own entries to `more`.
    const more = []
    const openLook = () => window.lookPage.open()
    function commands() {
        const controls = [...document.querySelectorAll('#rail nav a,#identity button,#account button,#walkthroughReplay')]
        const place = control => control.closest('details')?.querySelector('summary').textContent || 'Help'
        const found = controls.map(control => ({name: control.textContent, place: control.closest('#account') ? 'Your account' : place(control),
            picture: control.querySelector('.icon'), run: () => control.click()}))
        for (const control of [...document.querySelectorAll('.dash-actions>*')].reverse()) found.unshift({name: control.textContent, place: 'Action', picture: icon('plus'), run: () => control.click()})
        found.push({name: 'Look and density', place: 'Appearance', picture: icon('theme'), run: openLook}, ...more.flatMap(source => source()))
        for (const [key, name] of themes) found.push({name: name + ' theme', place: 'Appearance', picture: icon('theme'), run: () => chooseTheme(key)})
        return found
    }
    function search() {
        if (document.querySelector('dialog[open]')) return
        // The names can be found in English and in the language on the page.
        const say = window.consoleLanguage?.text || (text => text)
        const all = commands().map(entry => ({...entry, found: [entry.name, entry.place, say(entry.name), say(entry.place)].join(' ').toLowerCase()}))
        let shown = [], at = 0
        const field = node('input', {type: 'text', placeholder: 'Search pages, settings and actions', autocomplete: 'off', spellcheck: false})
        const list = node('div', {id: 'commandList'})
        const none = node('p', {textContent: 'Nothing matches.', hidden: true})
        const dialog = node('dialog', {id: 'commands'}, node('label', {}, icon('search'), field), list, none)
        dialog.setAttribute('aria-label', 'Search')
        list.setAttribute('role', 'listbox'); list.setAttribute('aria-label', 'Results')
        for (const [key, value] of [['role', 'combobox'], ['aria-expanded', 'true'], ['aria-controls', 'commandList'], ['aria-label', 'Search pages, settings and actions']]) field.setAttribute(key, value)
        const choose = entry => { dialog.close(); entry?.run() }
        function mark() {
            ;[...list.children].forEach((row, index) => row.setAttribute('aria-selected', String(index === at)))
            field.setAttribute('aria-activedescendant', shown.length ? 'command' + at : '')
            list.children[at]?.scrollIntoView({block: 'nearest'})
        }
        function draw() {
            const words = field.value.toLowerCase().split(/\s+/).filter(Boolean)
            shown = all.filter(entry => words.every(word => entry.found.includes(word)))
            at = 0
            list.replaceChildren(...shown.map((entry, index) => {
                const row = node('div', {id: 'command' + index, onclick: () => choose(entry), onpointermove: () => { if (at !== index) { at = index; mark() } }},
                    entry.picture?.cloneNode(true), node('span', {textContent: entry.name}), node('small', {textContent: entry.place}))
                row.setAttribute('role', 'option')
                return row
            }))
            none.hidden = shown.length > 0
            mark()
        }
        field.oninput = draw
        field.onkeydown = event => {
            const by = {ArrowDown: 1, ArrowUp: -1}[event.key]
            if (by && shown.length) { event.preventDefault(); at = (at + by + shown.length) % shown.length; mark() }
            if (event.key === 'Enter') { event.preventDefault(); if (shown.length) choose(shown[at]) }
        }
        dialog.onclick = event => { if (event.target === dialog) dialog.close() }
        dialog.onclose = () => dialog.remove()
        document.body.append(dialog)
        draw()
        dialog.showModal()
        field.focus()
    }

    function chooseTheme(key) {
        changeLook({theme: key, accent: ''})
    }
    // A menu that opens from a button in the bar.
    function menu(id, title, picture, ...content) {
        const opener = node('summary', {className: 'button bar-button', title}, icon(picture, 16), node('span', {textContent: title}))
        const created = node('details', {id, className: 'bar-menu'}, opener, node('div', {}, ...content))
        created.addEventListener('keydown', event => { if (event.key === 'Escape' && created.open) { created.open = false; opener.focus() } })
        return created
    }
    const themeMenu = () => menu('themes', 'Theme', 'theme', ...themes.map(([key, name, ground, accent, words]) => {
        const sample = node('i', {className: 'theme-chip'})
        sample.style.cssText = `--swatch:${ground};--swatch-accent:${accent}`
        const choice = node('button', {type: 'button', className: 'rail-link', onclick: () => chooseTheme(key)}, sample, node('span', {}, name, node('small', {textContent: words})))
        choice.dataset.themeChoice = key
        choice.setAttribute('aria-pressed', String(key === look().theme))
        return choice
    }), dress(node('button', {type: 'button', textContent: 'Look and density', onclick: openLook}), 'settings'))
    addEventListener('click', event => {
        for (const open of document.querySelectorAll('.bar-menu[open]')) if (!open.contains(event.target) || event.target.closest('.bar-menu>div button')) open.open = false
    })

    function start() {
        const command = /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘ K' : 'Ctrl K'
        document.querySelector('.rail-brand').prepend(mark())
        const toggle = node('button', {type: 'button', id: 'railToggle', className: 'bar-button plain', title: 'Menu names or icons (Ctrl+\\). Hide the menu with Ctrl+Shift+\\', onclick: () => toggleRail()}, icon('rail'))
        toggle.setAttribute('aria-label', 'Menu'); toggle.setAttribute('aria-controls', 'rail')
        const finder = node('button', {type: 'button', id: 'commandOpen', className: 'bar-button', title: 'Search', onclick: search}, icon('search', 16), node('span', {textContent: 'Search'}), node('kbd', {textContent: command}))
        const account = menu('account', 'Account', 'user')
        account.hidden = true
        document.querySelector('body>header').append(toggle, node('div', {id: 'crumbs', className: 'crumbs'}), finder, themeMenu(), account)
        finder.before(node('span', {id: 'layoutSlot'}))
        // With icons only there is no room for the settings, so one icon brings the full rail back.
        const more = dress(node('button', {type: 'button', id: 'railSettings', textContent: 'Settings', hidden: true, onclick: () => setMenu('labels')}), 'settings')
        byId('identity').before(more)
        document.body.append(node('div', {className: 'rail-scrim', onclick: () => drawer(false)}))
        setMenu(menuSize())
        document.body.classList.toggle('solo', Boolean(solo))
        prefs.load()
        byId('rail').addEventListener('click', event => { if (small() && event.target.closest('a,button')) drawer(false) })
        addEventListener('keydown', event => {
            if (event.key === 'Escape' && document.body.classList.contains('rail-open') && !document.querySelector('dialog[open]')) { drawer(false); toggle.focus() }
            if (!(event.ctrlKey || event.metaKey) || event.altKey) return
            if (event.code === 'Backslash') { event.preventDefault(); if (event.shiftKey && !small()) setMenu(menuSize() === 'hidden' ? 'labels' : 'hidden'); else toggleRail() }
            if (event.shiftKey) return
            if (event.key.toLowerCase() === 'k') { event.preventDefault(); search() }
        })
        drawer(false)
    }
    // ----- where buttons go. Every page and dialog uses these three, so the same kind of button is always in the same place.
    // The head of a section: its title on the left and its buttons on the right, the main one last.
    const head = (title, ...buttons) => node('div', {className: 'part-head'}, typeof title === 'string' ? node('h2', {textContent: title}) : title, ...buttons)
    // The end of a dialog: whatever else it can do on the left, then the way out, then the main button.
    function foot(close, main, ...others) {
        const extra = others.filter(Boolean)
        for (const button of [close, ...extra]) if (button?.tagName === 'BUTTON') button.type = 'button'
        main?.classList.add('hot')
        for (const button of extra) if (destroys.test(button.textContent)) button.classList.add('danger')
        return node('footer', {}, extra.length ? node('div', {className: 'foot-more'}, ...extra) : null, close, main)
    }
    // Buttons that take something away. They come last and are red.
    const destroys = /^(Delete|Remove|Empty|Clear saved)\b/
    // A menu for the buttons that are not needed every day.
    function moreMenu(...buttons) {
        return node('details', {className: 'item-more'}, node('summary', {textContent: 'More'}), node('div', {className: 'item-menu'}, ...buttons))
    }
    // Sets a finished list row out as text on the left and what can be done with it on the right.
    // Up to three buttons stand side by side. With more than that the first two stay and the rest goes into a More menu.
    // state is [words, tone] with the tones good, busy, bad and off.
    function line(row, state) {
        const isAction = child => child.matches('button,a,details.item-more')
        const kids = [...row.children].filter(child => !child.matches('.item-choice,img,.request-poster'))
        const text = node('div', {className: 'item-text'}, ...kids.filter(child => !isAction(child)))
        const old = kids.filter(child => child.matches('details.item-more'))
        const found = kids.filter(isAction).flatMap(child => old.includes(child) ? [...child.querySelectorAll('.item-menu>*')] : [child])
        const folded = new Set(old.flatMap(menu => [...menu.querySelectorAll('.item-menu>*')]))
        for (const button of found) if (destroys.test(button.textContent)) button.classList.add('danger')
        const sorted = [...found.filter(button => !button.matches('.danger')), ...found.filter(button => button.matches('.danger'))]
        const fits = sorted.length <= 3 && !folded.size
        const shown = fits ? sorted : sorted.filter(button => !folded.has(button) && !button.matches('.danger')).slice(0, 2)
        const rest = sorted.filter(button => !shown.includes(button))
        for (const link of shown) if (link.tagName === 'A') link.classList.add('button')
        const actions = node('div', {className: 'item-actions'}, ...shown, rest.length ? moreMenu(...rest) : null)
        if (state) text.querySelector('strong')?.after(node('span', {className: 'dash-state ' + state[1], textContent: state[0]}))
        old.forEach(menu => menu.remove())
        row.classList.add('item-line')
        row.append(text, ...(actions.children.length ? [actions] : []))
        return row
    }
    // An open More menu closes like any other menu.
    const closeMore = keep => {
        for (const menu of document.querySelectorAll('.item-more[open]')) if (menu !== keep) menu.open = false
    }
    document.addEventListener('click', event => {
        const menu = event.target.closest('.item-more')
        closeMore(event.target.closest('.item-menu>*') ? null : menu)
    })
    // On a narrow screen a menu can start too far left to open that way, so it opens to the right.
    document.addEventListener('toggle', event => {
        const list = event.target.matches?.('.item-more[open]') && event.target.querySelector('.item-menu')
        if (!list) return
        list.classList.remove('from-left')
        list.classList.toggle('from-left', list.getBoundingClientRect().left < 4)
    }, true)
    document.addEventListener('keydown', event => {
        const menu = event.key === 'Escape' && document.querySelector('.item-more[open]')
        if (!menu) return
        menu.open = false
        menu.querySelector('summary').focus()
    })

    return {line, head, foot, moreMenu, start, pages, settings, reveal, icon, mark, dress, color, menu, themeMenu, node, keep, prefs, themes, choices, look, changeLook, contrast, light, more, solo, menuSize, setMenu, openLook}
})()
