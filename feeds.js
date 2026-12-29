// The Feeds page: podcasts, channels and playlists that are followed.
(() => {
    const {node, button, many, when, field, numberInput, checkbox, part, edit} = window.pageKit
    let state = null, built = null, loading = false, readAt = 0

    async function request(body) {
        const response = await fetch('/feeds', body ? {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body)} : {cache: 'no-store'})
        if (!response.ok) throw await refusal(response, 'Could not read the feeds')
        state = await response.json()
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
        const error = node('p', 'guard-error')
        error.setAttribute('role', 'alert')
        const list = part('Followed', 'New items are downloaded to a folder on this server. Point a library at that folder to process them.',
            button('Add feed', () => editFeed(), 'hot'))
        document.getElementById('feeds').append(error, list.section)
        return {error, list}
    }

    function feedRow(entry) {
        const result = entry.state
        const lines = [result.name && entry.url, entry.folder]
        if (entry.running) lines.push(entry.current ? 'Downloading ' + entry.current : 'Looking for new items')
        else if (result.checked) lines.push(many(result.fetched || 0, 'file') + ' fetched · checked ' + when(result.checked))
        if (result.error || result.failure) lines.push(result.error || result.failure)
        const now = button('Check now', () => void act(now, {action: 'check', id: entry.id}))
        now.disabled = !entry.enabled || entry.running
        const remove = button('Remove', () => void act(remove, {action: 'remove', id: entry.id}, 'Remove ' + (result.name || entry.url) + '? Files that are already here stay.'))
        const created = node('div', 'item', node('strong', '', result.name || entry.url), ...lines.filter(Boolean).map(text => node('small', '', text)),
            now, button('Edit', () => editFeed(entry)), remove)
        created.dataset.row = entry.id
        return consoleShell.line(created, !entry.enabled ? ['Disabled', ''] : result.error || result.failure ? ['Needs attention', 'bad'] : entry.running ? ['Fetching', 'busy'] : ['Enabled', 'good'])
    }

    function draw() {
        if (!built || !state) return
        built.list.count.textContent = state.feeds.length || ''
        redraw(built.list.list, state.feeds, () => state.feeds.length ? state.feeds.map(feedRow) : [node('small', '', 'Nothing is followed yet.')])
    }

    function editFeed(entry) {
        const kind = node('select'), url = node('input'), folder = node('input'), words = node('input'), height = node('select')
        const minutes = numberInput(15, 10080), first = numberInput(0, 5000)
        kind.append(new Option('Podcast or other feed (RSS, Atom)', 'feed'), new Option('Video channel or playlist', 'video'))
        kind.value = entry?.kind || 'feed'
        Object.assign(url, {type: 'url', required: true, placeholder: 'https://', value: entry?.url || ''})
        Object.assign(folder, {required: true, placeholder: '/path/to/a/folder', value: entry?.folder || ''})
        Object.assign(words, {maxLength: 500, value: entry?.words || ''})
        minutes.value = entry?.minutes || 60
        first.value = entry?.first ?? 1
        height.append(...state.heights.map(value => new Option(value ? 'Up to ' + value + 'p' : 'The best there is', value)))
        height.value = entry?.height || 0
        const audio = checkbox('Only the sound'), enabled = checkbox('Fetch new items')
        audio.input.checked = entry?.audio || false
        enabled.input.checked = entry?.enabled ?? true
        const missing = node('p', 'guard-error', 'yt-dlp is not installed on this server. Channels and playlists need it.')
        const size = field('Picture size', height), start = field('How many existing items to fetch at the start', first)
        start.hidden = Boolean(entry?.state.started)
        kind.onchange = audio.input.onchange = () => {
            const video = kind.value === 'video'
            missing.hidden = !video || state.downloader
            audio.label.hidden = !video
            size.hidden = !video || audio.input.checked
        }
        kind.onchange()
        edit(entry ? 'Edit feed' : 'Add feed', () => request({action: 'save', id: entry?.id ?? null, kind: kind.value, url: url.value.trim(), folder: folder.value,
            words: words.value, minutes: Number(minutes.value), first: Number(first.value), height: Number(height.value), audio: audio.input.checked, enabled: enabled.input.checked}),
        field('Kind', kind), missing, field('Address', url), field('Folder on this server', folder), start,
        field('Only titles with these words, separated by commas (empty: all)', words), size, audio.label,
        field('Look for new items every how many minutes', minutes), enabled.label)
    }

    window.renderFeeds = async data => {
        if (data.role !== 'admin' || document.getElementById('feeds').hidden) return
        built ??= build()
        const busy = state?.feeds.some(entry => entry.running)
        if (loading || Date.now() - readAt < (busy ? 1500 : 5000)) return
        loading = true
        try { await request(); if (built.failed) built.error.textContent = built.failed = '' }
        catch (failure) { built.error.textContent = built.failed = failure.message }
        finally { loading = false }
    }
})()
