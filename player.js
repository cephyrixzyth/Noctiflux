// The Player page: films, series and music from the libraries, a screen for films and a bar for music.
(() => {
    const {node, button, many, field, numberInput, checkbox, when} = window.pageKit
    const {keep} = consoleShell
    const host = document.getElementById('player')
    const tabs = [['', 'Start'], ['films', 'Movies'], ['series', 'Series'], ['albums', 'Albums'], ['artists', 'Artists'], ['tracks', 'Songs'], ['videos', 'Other videos']]
    const kinds = {films: 'film', series: 'episode', albums: 'track', artists: 'track', tracks: 'track', videos: 'video'}
    const orders = [['', 'By name'], ['new', 'Added last first'], ['year', 'Newest first']]
    const qualities = [['', 'Original'], ['1080', '1080p, 8 Mbit/s'], ['720', '720p, 4 Mbit/s'], ['480', '480p, 1.5 Mbit/s'], ['360', '360p, 0.7 Mbit/s']]
    let admin = false, state = null, shown = null, readAt = 0, turn = 0

    async function ask(path, body) {
        const response = await fetch('/player' + path, body ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)} : {cache: 'no-store'})
        if (!response.ok) throw await refusal(response, response.status === 404 ? 'This is no longer in the libraries' : 'The player does not answer')
        return response.json()
    }
    const own = (tag, className, text) => { const created = node(tag, className, text); created.dataset.own = ''; return created }
    const select = (options, value, label) => {
        const created = node('select')
        created.append(...options.map(([key, text]) => new Option(text, key)))
        created.value = value ?? ''
        if (created.selectedIndex < 0) created.selectedIndex = 0
        created.setAttribute('aria-label', label)
        return created
    }
    const symbol = (name, label, action) => { const created = button('', action, 'player-symbol'); created.append(drawn(name)); created.title = label; created.setAttribute('aria-label', label); return created }
    const paths = {play: 'M7 4l13 8-13 8z', pause: 'M7 4v16M17 4v16', next: 'M5 4l11 8-11 8zM19 4v16', previous: 'M19 4L8 12l11 8zM5 4v16', shuffle: 'M3 7h4l10 10h4M3 17h4l3-3M14 10l3-3h4M18 4l3 3-3 3M18 14l3 3-3 3',
        repeat: 'M4 12V9a3 3 0 0 1 3-3h13M17 3l3 3-3 3M20 12v3a3 3 0 0 1-3 3H4M7 21l-3-3 3-3', list: 'M4 6h16M4 12h16M4 18h10', close: 'M6 6l12 12M18 6L6 18'}
    function drawn(name) {
        const shape = document.createElementNS('http://www.w3.org/2000/svg', 'svg'), path = document.createElementNS('http://www.w3.org/2000/svg', 'path')
        for (const [key, value] of Object.entries({class: 'icon', viewBox: '0 0 24 24', width: 20, height: 20, 'aria-hidden': 'true'})) shape.setAttribute(key, value)
        path.setAttribute('d', paths[name])
        shape.append(path)
        return shape
    }
    const clock = seconds => {
        const all = Math.max(0, Math.floor(seconds || 0)), rest = String(all % 60).padStart(2, '0'), minutes = Math.floor(all / 60)
        return minutes >= 60 ? Math.floor(minutes / 60) + ':' + String(minutes % 60).padStart(2, '0') + ':' + rest : minutes + ':' + rest
    }
    const lasting = seconds => seconds >= 3600 ? Math.floor(seconds / 3600) + ' h ' + Math.round(seconds % 3600 / 60) + ' min' : seconds >= 60 ? Math.round(seconds / 60) + ' min' : Math.round(seconds) + ' s'
    const number = card => 'S' + String(card.season).padStart(2, '0') + ' E' + String(card.episode).padStart(2, '0')

    // ----- cards
    function art(kind, id, name) {
        const box = node('span', 'player-art art-' + kind), image = node('img')
        Object.assign(image, {alt: '', loading: 'lazy', src: '/player/art/' + kind + '/' + id})
        image.onerror = () => { image.remove(); box.append(own('b', '', (name || '?').trim().charAt(0).toUpperCase())) }
        box.append(image)
        return box
    }
    function card(item) {
        const link = node('a', 'player-card player-' + item.kind), isAlbum = ['album', 'artist'].includes(item.kind)
        const film = ['film', 'video', 'episode'].includes(item.kind)
        link.href = '#player/' + (film ? 'film' : item.kind) + '/' + item.id
        const picture = art(isAlbum ? 'album' : item.kind === 'series' ? 'series' : 'film', item.id, item.title)
        if (film && item.position) { const bar = node('i', 'player-come'); bar.style.setProperty('--come', item.position / item.seconds); picture.append(bar) }
        if (item.seen) { const mark = node('i', 'player-seen', '✓'); mark.title = 'Seen'; picture.append(mark) }
        const about = item.kind === 'episode' ? [item.series, number(item)] : item.kind === 'series' ? [item.year, many(item.files, 'episode')] : item.kind === 'album' ? [item.artist, item.year] : item.kind === 'artist' ? [many(item.files, 'album')] : [item.year, lasting(item.seconds)]
        link.append(picture, own('strong', '', item.title), node('small', '', about.filter(Boolean).join(' · ')))
        return link
    }
    const row = (title, items) => items.length ? node('section', 'player-row', node('h2', '', title), node('div', 'player-strip', ...items.map(card))) : null
    const grid = (...items) => node('div', 'player-grid', ...items)

    // ----- the pages below #player
    const where = () => location.hash.split('/').slice(1).map(decodeURIComponent)
    function frame(active, ...content) {
        const counts = state.counts
        const nav = node('nav', 'player-tabs', ...tabs.filter(([key]) => !key || counts[kinds[key]]).map(([key, title]) => {
            const link = node('a', '', title)
            link.href = '#player' + (key ? '/' + key : '')
            if (key === active) link.setAttribute('aria-current', 'page')
            return link
        }), ...(admin ? [(() => { const link = node('a', '', 'Setup'); link.href = '#player/setup'; if (active === 'setup') link.setAttribute('aria-current', 'page'); return link })()] : []))
        nav.setAttribute('aria-label', 'Player')
        const error = node('p', 'guard-error')
        error.setAttribute('role', 'alert')
        host.replaceChildren(nav, error, ...content.filter(Boolean))
        return error
    }
    const complain = failure => { const place = host.querySelector('[role=alert]'); if (place) place.textContent = failure.message }

    function start() {
        const empty = !Object.keys(state.counts).length
        frame('', state.now ? node('p', 'guard-now', state.now) : null,
            empty ? node('section', '', node('h2', '', 'Nothing to play yet'), node('p', '', !admin ? 'An administrator chooses which libraries can be played here.' : state.admin.libraries.some(library => library.who) ? 'No movies or music were found in the chosen libraries so far.' : 'Choose under Setup which libraries can be played here, and by whom.')) : null,
            row('Continue watching', state.going), row('New movies', state.films), row('New episodes', state.series), row('New albums', state.albums), row('New videos', state.videos))
    }

    const wanted = {}
    async function list(section, mine) {
        const now = wanted[section] ??= {search: '', order: '', genre: ''}
        const search = node('input'), order = select(orders, now.order, 'Order'), genre = select([['', 'All genres']], '', 'Genre'), results = node('div'), more = button('Show more', () => read(true))
        Object.assign(search, {type: 'search', placeholder: 'Search', value: now.search})
        search.setAttribute('aria-label', 'Search')
        const error = frame(section, node('form', 'player-find', search, order, genre), results, more)
        host.querySelector('form').onsubmit = event => event.preventDefault()
        more.hidden = true
        order.hidden = section === 'artists'
        let items = [], latest = 0, timer
        async function read(further = false) {
            const request = ++latest
            Object.assign(now, {search: search.value, order: order.value, genre: genre.value || now.genre})
            try {
                const answer = await ask('/list?' + new URLSearchParams({section, ...now, offset: further ? items.length : 0}))
                if (request !== latest || mine !== turn) return
                error.textContent = ''
                items = further ? [...items, ...answer.items] : answer.items
                if (!further && genre.options.length === 1) { genre.append(...answer.genres.map(name => new Option(name, name))); genre.value = now.genre; genre.hidden = !answer.genres.length }
                results.replaceChildren(items.length ? section === 'tracks' ? trackList(items, true) : grid(...items.map(card)) : node('p', '', 'Nothing was found.'))
                more.hidden = !answer.more
            } catch (failure) { error.textContent = failure.message }
        }
        search.oninput = () => { clearTimeout(timer); timer = setTimeout(read, 250) }
        order.onchange = () => read()
        genre.onchange = () => { now.genre = genre.value; void read() }
        await read()
    }

    function headline(item, facts, picture, ...actions) {
        const back = item.back ? node('div', 'player-back') : null
        if (back) back.style.backgroundImage = 'url("/player/art/back/' + item.id + '")'
        return node('section', 'player-head', ...(back ? [back] : []), picture, node('div', '', own('h2', '', item.title), node('p', 'player-facts', facts.filter(Boolean).join(' · ')), node('div', 'player-actions', ...actions), item.plot ? own('p', 'player-plot', item.plot) : null))
    }
    async function mark(ids, seen) {
        try { await ask('', {action: 'seen', ids, seen}); await show() }
        catch (failure) { complain(failure) }
    }
    const marker = item => button(item.seen ? 'Mark as not seen' : 'Mark as seen', () => mark([item.id], !item.seen))
    function film(item) {
        const about = item.about, high = about.width >= 3200 ? '4K' : about.height >= 1000 || about.width >= 1800 ? '1080p' : about.height >= 700 || about.width >= 1200 ? '720p' : about.height + 'p'
        const actions = item.position ? [button('Continue at ' + clock(item.position), () => screen.open(item.id, item.position), 'hot'), button('From the beginning', () => screen.open(item.id, 0))] : [button('Play', () => screen.open(item.id, 0), 'hot')]
        const parent = item.kind === 'episode' ? own('a', '', item.series) : null
        if (parent) parent.href = '#player/series/' + item.id
        frame({film: 'films', episode: 'series', video: 'videos'}[item.kind], parent && node('p', '', parent), headline(item, [item.kind === 'episode' && number(item), item.year, lasting(item.seconds), item.genre, item.director], art('film', item.id, item.title), ...actions, marker(item)),
            node('section', '', node('h2', '', 'The file'), node('dl', 'player-file', node('dt', '', 'Library'), own('dd', '', item.library), node('dt', '', 'File'), own('dd', '', item.path), node('dt', '', 'Picture'), node('dd', '', [high, about.codec.toUpperCase(), about.hdr && 'HDR'].filter(Boolean).join(' · ')),
                node('dt', '', 'Sound'), node('dd', '', item.sounds.join(', ') || 'None'), ...(item.words.length ? [node('dt', '', 'Subtitles'), node('dd', '', item.words.join(', '))] : []))))
    }
    function series(item) {
        const next = item.episodes.find(episode => episode.id === item.next), seasons = [...new Set(item.episodes.map(episode => episode.season))]
        const all = item.episodes.every(episode => episode.seen)
        const list = node('div', 'player-episodes'), choose = node('div', 'player-seasons')
        let season = next.season
        const draw = () => {
            choose.replaceChildren(...(seasons.length > 1 ? seasons.map(each => { const pick = button(each ? 'Season ' + each : 'Specials', () => { season = each; draw() }); pick.setAttribute('aria-pressed', String(each === season)); return pick }) : []))
            list.replaceChildren(...item.episodes.filter(episode => episode.season === season).map(episode => {
                const link = card(episode)
                link.querySelector('small').textContent = [number(episode), lasting(episode.seconds)].join(' · ')
                return node('div', 'player-episode', link, episode.plot ? own('p', '', episode.plot) : null, node('div', 'player-actions', button(episode.position ? 'Continue' : 'Play', () => screen.open(episode.id, episode.position)), marker(episode)))
            }))
        }
        draw()
        frame('series', headline(item, [item.year, many(seasons.length, 'season'), many(item.episodes.length, 'episode'), item.genre], art('series', item.id, item.title), button((next.position ? 'Continue with ' : 'Play ') + number(next), () => screen.open(next.id, next.position), 'hot'),
            button(all ? 'Mark all as not seen' : 'Mark all as seen', () => mark(item.episodes.map(episode => episode.id), !all))), node('section', '', choose, list))
    }
    function trackList(tracks, withAlbum = false) {
        return node('ol', 'player-tracks', ...tracks.map((track, at) => {
            const play = button('', () => music.play(tracks, at))
            play.append(node('span', 'player-count', withAlbum ? '' : track.track || at + 1), own('strong', '', track.title), own('small', '', withAlbum ? track.artist + ' · ' + track.album : track.artist), node('span', '', clock(track.seconds)))
            const line = node('li', '', play)
            line.dataset.track = track.id
            return line
        }))
    }
    function album(item) {
        const discs = [...new Set(item.tracks.map(track => track.disc))]
        const artist = own('a', '', item.artist)
        artist.href = '#player/artist/' + item.artistId
        const length = item.tracks.reduce((sum, track) => sum + track.seconds, 0)
        frame('albums', node('p', '', artist), headline(item, [item.year, many(item.tracks.length, 'song'), lasting(length), item.genre], art('album', item.id, item.title), button('Play', () => music.play(item.tracks, 0), 'hot'), button('Shuffle', () => music.play(item.tracks, null)), button('Add to the queue', () => music.add(item.tracks))),
            node('section', '', ...discs.flatMap(disc => [discs.length > 1 ? node('h3', '', 'Disc ' + disc) : null, trackList(item.tracks.filter(track => track.disc === disc))])))
        // Playing a song goes on with the whole album, also over its discs.
        for (const line of host.querySelectorAll('[data-track]')) line.firstChild.onclick = () => music.play(item.tracks, item.tracks.findIndex(track => track.id === Number(line.dataset.track)))
        music.mark()
    }
    const artist = item => frame('artists', node('section', '', own('h2', '', item.title), grid(...item.albums.map(card))))

    function setup() {
        const now = state.admin, status = node('p', 'guard-status'), save = node('button', 'hot', 'Save')
        status.setAttribute('role', 'status')
        const libraries = now.libraries.map(library => {
            const use = checkbox(library.name), who = select([['everyone', 'Everybody with an account'], ['admins', 'Administrators only'], ['people', 'Chosen people']], Array.isArray(library.who) ? 'people' : library.who || 'everyone', 'Who may play from ' + library.name)
            use.label.dataset.own = ''
            use.input.checked = library.who !== null
            const people = now.accounts.map(name => { const box = checkbox(name); box.label.dataset.own = ''; box.input.checked = Array.isArray(library.who) && library.who.includes(name); box.name = name; return box })
            const names = node('div', 'player-people', ...people.map(box => box.label), ...(people.length ? [] : [node('small', '', 'There are no other accounts yet.')]))
            const draw = () => { who.hidden = !use.input.checked; names.hidden = who.hidden || who.value !== 'people' }
            use.input.onchange = who.onchange = draw
            draw()
            return {id: library.id, line: node('div', 'player-library', use.label, who, names), read: () => use.input.checked ? who.value === 'people' ? people.filter(box => box.input.checked).map(box => box.name) : who.value : null}
        })
        const hardware = select([['none', 'The processor'], ['nvidia', 'An NVIDIA graphics card'], ['vaapi', 'An Intel or AMD graphics card (VAAPI)']], now.hardware, 'What converts movies'), conversions = numberInput(0, 20)
        conversions.value = now.conversions
        const form = node('form', 'player-setup', node('fieldset', '', node('legend', '', 'Libraries to play from'), ...libraries.map(library => library.line), ...(libraries.length ? [] : [node('small', '', 'No libraries yet.')])),
            field('What converts movies that a browser cannot play', hardware), field('Movies to convert at the same time', conversions), node('div', 'player-actions', save, button('Look for new files now', async () => { try { await ask('', {action: 'look'}); status.textContent = 'Going through the libraries.' } catch (failure) { complain(failure) } })))
        form.onsubmit = async event => {
            event.preventDefault()
            save.disabled = true
            try {
                await ask('', {action: 'configure', libraries: Object.fromEntries(libraries.map(library => [library.id, library.read()]).filter(([, who]) => who)), hardware: hardware.value, conversions: Number(conversions.value)})
                status.textContent = 'Saved. Noctiflux goes through the libraries now.'
            } catch (failure) { complain(failure) }
            finally { save.disabled = false }
        }
        const say = node('p', 'guard-now', '')
        say.id = 'playerNow'
        frame('setup', status, node('section', '', node('h2', '', 'Setup'), node('p', 'guard-about', 'Administrators can always play from every library that is chosen here. New files appear within an hour. Nothing in a library is changed.'), form, say,
            now.card ? node('p', 'guard-error', 'The graphics card could not be used the last time, so the processor did it: ' + now.card) : null, now.problem ? node('p', 'guard-error', now.problem) : null, now.finished ? node('small', '', 'Last round finished ' + when(now.finished)) : null))
    }

    async function show() {
        const mine = ++turn, [page = '', id] = where()
        shown = location.hash
        try {
            state = await ask('')
            readAt = Date.now()
            if (mine !== turn) return
            if (page === '') start()
            else if (page === 'setup' && admin) setup()
            else if (page in kinds && !id) await list(page, mine)
            else if (['film', 'series', 'album', 'artist'].includes(page)) {
                const item = await ask('/' + page + '/' + encodeURIComponent(id))
                if (mine === turn) ({film, series, album, artist})[page](item)
            } else location.hash = '#player'
        } catch (failure) {
            shown = null
            if (mine !== turn) return
            state ??= {counts: {}}
            frame('').textContent = failure.message
            state = state.admin || state.going ? state : null
            readAt = Date.now()
        }
    }
    window.renderPlayer = async data => {
        admin = data.role === 'admin'
        if (!data.player || host.hidden) return
        const [page = ''] = where()
        if (shown !== location.hash) { if (shown !== null || Date.now() - readAt > 5000) await show(); return }
        // The start page follows what is found, and the setup page says what is going on.
        if (Date.now() - readAt < (state?.now ? 4000 : 30000) || document.querySelector('dialog[open]')) return
        readAt = Date.now()
        const before = JSON.stringify(state)
        const latest = await ask('').catch(() => null)
        if (!latest || shown !== location.hash) return
        state = latest
        if (page === '' && before !== JSON.stringify(state)) start()
        const say = document.getElementById('playerNow')
        if (say) say.textContent = state.now || ''
    }
    shown = undefined
    window.addEventListener('hashchange', () => { if (/^#player(\/|$)/.test(location.hash) && location.hash !== shown && readAt) void show() })

    // ----- what this browser can play
    const media = window.MediaSource || window.ManagedMediaSource
    const able = (() => {
        const video = document.createElement('video'), can = []
        const test = (name, ...types) => { if (types.some(type => video.canPlayType(type))) can.push(name) }
        test('mp4', 'video/mp4'); test('webm', 'video/webm'); test('mkv', 'video/x-matroska', 'video/matroska'); test('ogg', 'audio/ogg')
        test('h264', 'video/mp4; codecs="avc1.640028"'); test('hevc', 'video/mp4; codecs="hvc1.1.6.L120.90"'); test('hevc10', 'video/mp4; codecs="hvc1.2.4.L120.90"')
        test('vp8', 'video/webm; codecs="vp8"'); test('vp9', 'video/webm; codecs="vp9"'); test('av1', 'video/mp4; codecs="av01.0.08M.08"')
        test('aac', 'audio/mp4; codecs="mp4a.40.2"'); test('mp3', 'audio/mpeg'); test('opus', 'audio/webm; codecs="opus"'); test('vorbis', 'audio/webm; codecs="vorbis"'); test('flac', 'audio/flac')
        test('ac3', 'audio/mp4; codecs="ac-3"'); test('eac3', 'audio/mp4; codecs="ec-3"'); test('alac', 'audio/mp4; codecs="alac"')
        if (video.canPlayType('audio/wav')) can.push('wav', 'pcm_s16le', 'pcm_s24le')
        const stream = (name, codec) => { if (media ? media.isTypeSupported('video/mp4; codecs="' + codec + '"') : name === 'h264' && video.canPlayType('application/vnd.apple.mpegurl')) can.push('stream-' + name) }
        stream('h264', 'avc1.640028'); stream('hevc', 'hvc1.1.6.L120.90'); stream('hevc10', 'hvc1.2.4.L120.90')
        return can.join(',')
    })()
    let library
    const hls = () => library ??= new Promise((done, failed) => {
        const script = node('script')
        Object.assign(script, {src: '/player_vendor/hls.min.js', onload: () => done(window.Hls), onerror: () => { library = null; failed(Error('The player could not be loaded')) }})
        document.head.append(script)
    })
    const token = () => [...crypto.getRandomValues(new Uint8Array(12))].map(byte => byte.toString(16).padStart(2, '0')).join('')

    // Plays one file at a time in a video or audio element. When the browser gives up, the next way is tried.
    function deck(element, say) {
        const viewer = token()
        let engine = null, plan = null, request = 0, asked = {}, recovered = false
        const ways = ['auto', 'copy', 'convert']
        function clear() {
            engine?.destroy()
            engine = null
            element.removeAttribute('src')
            element.replaceChildren()
            element.load()
        }
        async function load(id, options = {}) {
            const mine = ++request
            asked = {id, way: 'auto', at: 0, ...options}
            recovered = false
            say('')
            const answer = await ask('/play/' + id + '?' + new URLSearchParams({viewer, can: able, way: asked.way, quality: asked.quality || '', sound: asked.sound ?? '', words: asked.words || ''}))
            if (mine !== request) return null
            clear()
            plan = answer
            if (plan.way === 'direct' || !media) {
                element.src = plan.address
                element.currentTime = asked.at || 0
            } else {
                const Hls = await hls()
                if (mine !== request) return null
                const patient = {maxTimeToFirstByteMs: 70000, maxLoadTimeMs: 180000, timeoutRetry: {maxNumRetry: 1, retryDelayMs: 0, maxRetryDelayMs: 0}, errorRetry: {maxNumRetry: 2, retryDelayMs: 1000, maxRetryDelayMs: 4000}}
                engine = new Hls({enableWorker: false, startPosition: asked.at || 0, maxBufferLength: 40, maxMaxBufferLength: 80, backBufferLength: 60, fragLoadPolicy: {default: patient}})
                engine.on(Hls.Events.ERROR, (_, problem) => {
                    if (!problem.fatal) return
                    if (problem.type === Hls.ErrorTypes.MEDIA_ERROR && !recovered) { recovered = true; engine.recoverMediaError(); return }
                    if (problem.response?.code === 503) { say('The server is converting as many movies as it may at once. Try again later.'); engine.stopLoad(); return }
                    void further()
                })
                engine.loadSource(plan.address)
                engine.attachMedia(element)
            }
            element.play().catch(() => {})
            return plan
        }
        async function further() {
            // Nearly at its end a film may lack a last piece that was promised.
            if (plan && element.currentTime > plan.seconds - 8) { element.dispatchEvent(new Event('ended')); return }
            const way = ways[ways.indexOf(plan?.way === 'direct' ? 'auto' : plan?.way) + 1]
            if (!way) { say('This file could not be played.'); return }
            const at = element.currentTime || asked.at
            try { await load(asked.id, {...asked, way, at}); deck.changed?.() }
            catch (failure) { say(failure.message) }
        }
        element.addEventListener('error', () => { if (plan && !engine && element.getAttribute('src')) void further() })
        function close() {
            request++
            clear()
            plan = null
            fetch('/player', {method: 'POST', keepalive: true, headers: {'Content-Type': 'application/json'}, body: JSON.stringify({action: 'stop', viewer})}).catch(() => {})
        }
        const place = () => plan && element.duration ? fetch('/player', {method: 'POST', keepalive: true, headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({action: 'place', id: plan.id, position: element.currentTime, paused: element.paused, viewer})}).catch(() => {}) : null
        addEventListener('pagehide', () => { if (plan) { place(); close() } })
        return {load, close, place, get plan() { return plan }, get asked() { return asked }}
    }

    // ----- the screen for films
    const screen = (() => {
        let dialog = null, video, player, bar, title, problem, coming, timer, countdown, opened
        const kept = () => keep.read('player', {}), remember = change => keep.write('player', {...kept(), ...change})
        function build() {
            video = node('video')
            Object.assign(video, {controls: true, playsInline: true, preload: 'auto'})
            title = own('strong', '', '')
            problem = node('p', 'player-problem')
            problem.setAttribute('role', 'alert')
            coming = node('div', 'player-coming')
            bar = node('div', 'player-choices')
            dialog = node('dialog', 'player-screen', node('header', '', title, symbol('close', 'Close', () => dialog.close())), video, coming, problem, bar)
            dialog.setAttribute('aria-label', 'Player')
            dialog.addEventListener('close', () => { stop(); void show() })
            video.volume = kept().volume ?? 1
            video.addEventListener('volumechange', () => remember({volume: video.volume}))
            for (const name of ['pause', 'play', 'seeked']) video.addEventListener(name, () => player.place())
            video.addEventListener('play', () => { coming.replaceChildren(); clearInterval(countdown) })
            video.addEventListener('ended', ended)
            dialog.addEventListener('keydown', event => {
                if (event.target.matches('select,button') || event.ctrlKey || event.metaKey || event.altKey) return
                if (event.key === 'f') { event.preventDefault(); if (document.fullscreenElement) void document.exitFullscreen(); else void video.requestFullscreen?.() }
                if (event.target !== video && event.key === ' ') { event.preventDefault(); if (video.paused) void video.play(); else video.pause() }
            })
            player = deck(video, text => { problem.textContent = text })
            document.body.append(dialog)
        }
        function stop() {
            clearInterval(timer)
            clearInterval(countdown)
            player.place()
            coming.replaceChildren()
            const waiting = opened
            opened = null
            player.close()
            return waiting
        }
        async function open(id, at = 0, options = {}) {
            if (!dialog) build()
            music.pause()
            if (!dialog.open) dialog.showModal()
            opened = id
            clearInterval(timer)
            timer = setInterval(() => { if (!video.paused) player.place() }, 10000)
            coming.replaceChildren()
            clearInterval(countdown)
            const quality = kept().quality || ''
            try {
                let plan = await player.load(id, {at, quality, ...options})
                if (!plan) return
                // The language that was chosen last is taken again.
                const spoken = !('sound' in options) && kept().spoken && plan.sounds.find(sound => sound.language === kept().spoken)
                if (spoken && spoken.language !== plan.sounds.find(sound => sound.index === plan.sound)?.language) plan = await player.load(id, {at, quality, ...options, sound: spoken.index})
                if (plan) draw(options.words)
            } catch (failure) { if (opened === id) problem.textContent = failure.message }
        }
        const again = change => { const {id, sound, words} = player.asked; return open(id, video.currentTime, {...(sound === undefined ? {} : {sound}), ...(words ? {words} : {}), ...change}) }
        function draw(burned = '') {
            const plan = player.plan
            title.textContent = plan.kind === 'episode' ? plan.series + ' · ' + number(plan) + ' · ' + plan.title : plan.title
            for (const words of plan.words.filter(words => words.address)) {
                const track = node('track')
                Object.assign(track, {kind: 'subtitles', label: words.label, srclang: words.language.slice(0, 3) || 'und', src: words.address})
                track.dataset.key = words.key
                video.append(track)
            }
            const language = kept().words, first = burned || (language ? plan.words.find(words => words.language === language && !words.forced && words.address) : plan.words.find(words => words.forced && words.address))?.key || ''
            const turn = key => { for (const track of video.querySelectorAll('track')) track.track.mode = track.dataset.key === key ? 'showing' : 'disabled' }
            turn(first)
            const choices = []
            if (plan.sounds.length > 1) {
                const sound = select(plan.sounds.map(entry => [entry.index, entry.label]), plan.sound, 'Sound')
                sound.onchange = () => { remember({spoken: plan.sounds.find(entry => entry.index === Number(sound.value)).language}); void again({sound: Number(sound.value)}) }
                choices.push(field('Sound', sound))
            }
            if (plan.words.length) {
                const words = select([['', 'None'], ...plan.words.map(entry => [entry.key, entry.label])], first, 'Subtitles')
                words.onchange = () => {
                    const chosen = plan.words.find(entry => entry.key === words.value)
                    remember({words: chosen?.language || ''})
                    // Subtitles that are pictures become part of the film, so it starts again from here.
                    if (chosen && !chosen.address || player.asked.words) void again({words: chosen && !chosen.address ? chosen.key : ''}).then(() => { if (chosen?.address) { turn(chosen.key); words.value = chosen.key } })
                    else turn(words.value)
                }
                choices.push(field('Subtitles', words))
            }
            const quality = select(qualities.filter(([key]) => !key || Number(key) <= plan.height || key === '360'), player.asked.quality, 'Quality')
            quality.onchange = () => { remember({quality: quality.value}); void again({}) }
            choices.push(field('Quality', quality))
            if (plan.chapters.length) {
                const chapters = select([['', 'Go to'], ...plan.chapters.map((chapter, at) => [chapter.start, clock(chapter.start) + ' ' + (chapter.name || 'Chapter ' + (at + 1))])], '', 'Chapter')
                chapters.onchange = () => { if (chapters.value) video.currentTime = Number(chapters.value); chapters.value = '' }
                choices.push(field('Chapter', chapters))
            }
            bar.replaceChildren(...choices, ...(plan.previous ? [button('Previous episode', () => follow(plan.previous))] : []), ...(plan.next ? [button('Next episode', () => follow(plan.next))] : []),
                node('small', '', {direct: 'Played as it is', copy: 'Picture unchanged, sound converted', convert: 'Converted while you watch'}[plan.way]))
        }
        const follow = episode => { player.place(); return open(episode.id, episode.position) }
        function ended() {
            player.place()
            const next = player.plan?.next
            if (!next) return
            let left = 10
            const count = node('span')
            const say = () => { count.textContent = 'Next episode in ' + left + ' s' }
            say()
            coming.replaceChildren(own('strong', '', number(next) + ' · ' + next.title), count, button('Play now', () => follow(next), 'hot'), button('Stay here', () => { clearInterval(countdown); coming.replaceChildren() }))
            clearInterval(countdown)
            countdown = setInterval(() => { if (--left > 0) say(); else { clearInterval(countdown); void follow(next) } }, 1000)
        }
        return {open, get isOpen() { return Boolean(dialog?.open) }}
    })()

    // ----- the bar for music. It stays while other pages are open.
    const music = (() => {
        let bar = null, audio, player, queue = [], at = 0, order = [], picture, title, artist, toggle, seek, time, shuffle, repeat, problem, sliding = false, timer
        const kept = () => keep.read('player.music', {}), remember = change => keep.write('player.music', {...kept(), ...change})
        function build() {
            audio = node('audio')
            audio.preload = 'auto'
            picture = node('span', 'player-art')
            title = own('strong', '', '')
            artist = own('small', '', '')
            problem = node('span', 'player-problem')
            problem.setAttribute('role', 'alert')
            toggle = symbol('play', 'Play', () => { if (audio.paused) void audio.play().catch(() => {}); else audio.pause() })
            seek = node('input')
            Object.assign(seek, {type: 'range', min: 0, max: 1, step: 1, value: 0})
            seek.setAttribute('aria-label', 'Position')
            time = node('small', 'player-time')
            const volume = node('input')
            Object.assign(volume, {type: 'range', min: 0, max: 1, step: .02, value: kept().volume ?? 1, className: 'player-volume'})
            volume.setAttribute('aria-label', 'Volume')
            volume.oninput = () => { audio.volume = Number(volume.value); remember({volume: audio.volume}) }
            audio.volume = kept().volume ?? 1
            shuffle = symbol('shuffle', 'Shuffle', () => { remember({shuffle: !kept().shuffle}); arrange(); look() })
            repeat = symbol('repeat', 'Repeat', () => { remember({repeat: !kept().repeat}); look() })
            bar = node('aside', '', picture, node('div', 'player-what', title, artist, problem), node('div', 'player-buttons', shuffle, symbol('previous', 'Previous song', () => { if (audio.currentTime > 4) audio.currentTime = 0; else void step(-1) }), toggle, symbol('next', 'Next song', () => step(1)), repeat),
                node('div', 'player-line', seek, time), volume, symbol('list', 'Queue', list), symbol('close', 'Stop the music', stop))
            bar.id = 'playerBar'
            bar.setAttribute('aria-label', 'Music')
            seek.oninput = () => { sliding = true; time.textContent = clock(seek.value) + ' / ' + clock(player.plan?.seconds) }
            seek.onchange = () => { sliding = false; audio.currentTime = Number(seek.value) }
            audio.addEventListener('timeupdate', () => { if (!sliding) { seek.value = audio.currentTime; time.textContent = clock(audio.currentTime) + ' / ' + clock(player.plan?.seconds) } })
            for (const name of ['play', 'pause']) audio.addEventListener(name, look)
            audio.addEventListener('ended', () => { player.place(); void step(1, true) })
            player = deck(audio, text => { problem.textContent = text })
            document.body.append(bar, audio)
            timer = setInterval(() => { if (!audio.paused) player.place() }, 15000)
            if ('mediaSession' in navigator) for (const [name, action] of Object.entries({play: () => audio.play(), pause: () => audio.pause(), nexttrack: () => step(1), previoustrack: () => step(-1), seekto: detail => { audio.currentTime = detail.seekTime }}))
                try { navigator.mediaSession.setActionHandler(name, action) } catch { /* This browser has no such button. */ }
        }
        function look() {
            if (!bar) return
            const runs = !audio.paused
            toggle.replaceChildren(drawn(runs ? 'pause' : 'play'))
            toggle.title = runs ? 'Pause' : 'Play'
            toggle.setAttribute('aria-label', toggle.title)
            shuffle.setAttribute('aria-pressed', String(Boolean(kept().shuffle)))
            repeat.setAttribute('aria-pressed', String(Boolean(kept().repeat)))
        }
        // The order in which the queue is played: as it stands, or mixed with the current song first.
        function arrange() {
            const current = order[at] ?? 0
            order = queue.map((_, index) => index)
            at = current
            if (!kept().shuffle) return
            for (let last = order.length - 1; last > 0; last--) { const other = Math.floor(Math.random() * (last + 1)); [order[last], order[other]] = [order[other], order[last]] }
            order.splice(order.indexOf(current), 1)
            order.unshift(current)
            at = 0
        }
        function mark() {
            const current = bar && !bar.hidden ? queue[order[at]]?.id : null
            for (const line of document.querySelectorAll('[data-track]')) line.classList.toggle('player-current', Number(line.dataset.track) === current)
        }
        async function begin() {
            const song = queue[order[at]]
            title.textContent = song.title
            artist.textContent = song.artist
            seek.max = song.seconds
            seek.value = 0
            picture.replaceChildren(...art('album', song.id, song.album).childNodes)
            const image = picture.querySelector('img')
            if (image) { image.loading = 'eager'; image.onerror = () => picture.replaceChildren(own('b', '', song.album.charAt(0).toUpperCase())) }
            mark()
            if ('mediaSession' in navigator) navigator.mediaSession.metadata = new MediaMetadata({title: song.title, artist: song.artist, album: song.album, artwork: [{src: '/player/art/album/' + song.id, type: 'image/jpeg'}]})
            // Long pieces such as audio books go on where they were left.
            try { await player.load(song.id, {at: song.position || 0}) }
            catch (failure) { problem.textContent = failure.message }
            look()
        }
        async function step(by, byItself = false) {
            if (at + by < 0) { audio.currentTime = 0; return }
            if (at + by >= order.length) {
                if (!kept().repeat) { if (!byItself) audio.pause(); look(); return }
                at = -1
            }
            at += by
            await begin()
        }
        async function play(songs, from) {
            if (!bar) build()
            bar.hidden = false
            document.body.classList.add('player-music')
            queue = [...songs]
            if (from === null) remember({shuffle: true})
            order = []
            at = 0
            order = [from ?? Math.floor(Math.random() * songs.length)]
            arrange()
            await begin()
        }
        function add(songs) {
            if (!bar || bar.hidden) return void play(songs, 0)
            const first = queue.length
            queue.push(...songs)
            order.push(...songs.map((_, index) => first + index))
        }
        function list() {
            const close = button('Close', () => dialog.close()), dialog = node('dialog', 'player-queue', node('h2', '', 'Queue'), node('ol', 'player-tracks', ...order.map((song, index) => {
                const pick = button('', () => { dialog.close(); at = index; void begin() })
                pick.append(node('span', 'player-count', index + 1), own('strong', '', queue[song].title), own('small', '', queue[song].artist), node('span', '', clock(queue[song].seconds)))
                const line = node('li', '', pick)
                line.dataset.track = queue[song].id
                return line
            })), node('footer', '', close))
            dialog.onclose = () => dialog.remove()
            document.body.append(dialog)
            mark()
            dialog.showModal()
            dialog.querySelector('.player-current')?.scrollIntoView({block: 'center'})
        }
        function stop() {
            player.place()
            player.close()
            bar.hidden = true
            document.body.classList.remove('player-music')
            mark()
        }
        return {play, add, mark, pause: () => audio?.pause()}
    })()
})()
