// The Watched page: films and episodes that somebody has seen, and what happens to them.
(() => {
    const {node, button, many, when, size, checkbox, part} = window.pageKit
    let state = null, built = null, loading = false, readAt = 0
    const picked = new Set()
    const keyOf = file => JSON.stringify([file.library, file.path])

    async function request(body) {
        const response = await fetch('/watched', body ? {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body)} : {cache: 'no-store'})
        if (!response.ok) throw await refusal(response, 'Could not read the watched files')
        state = await response.json()
        for (const library of state.libraries) for (const file of library.files) file.library = library.id
        readAt = Date.now()
        draw()
        return state
    }
    async function act(control, body) {
        control.disabled = true
        built.status.textContent = built.error.textContent = ''
        try {
            const answer = await request(body)
            if (body.action === 'remove') {
                built.status.textContent = answer.removed ? many(answer.removed, 'file') + ' removed.' : ''
                built.error.textContent = answer.problems.join('. ')
            }
            return true
        } catch (failure) { built.error.textContent = failure.message }
        finally { control.disabled = false; count() }
    }

    const field = (text, input) => node('label', '', text, input)
    function edit(library) {
        const rule = library.rule || {service: state.services[0], people: '', days: 30, favorites: true, automatic: false}
        const dialog = node('dialog'), error = node('p', 'guard-error'), service = node('select'), people = node('input'), days = node('input'), save = node('button', 'hot', 'Save')
        error.setAttribute('role', 'alert')
        service.replaceChildren(...state.services.map(name => new Option(name, name)))
        service.value = rule.service
        people.value = rule.people || ''
        people.placeholder = 'Anna, Ben'
        days.type = 'number'
        days.min = 0
        days.max = 3650
        days.required = true
        days.value = rule.days
        const favorites = checkbox('Keep what somebody marked as a favorite'), automatic = checkbox('Remove without asking')
        favorites.input.checked = rule.favorites
        automatic.input.checked = rule.automatic
        automatic.input.disabled = !library.bin && !rule.automatic
        const everybody = field('Who must have watched it (empty: anybody)', people)
        const show = () => { everybody.hidden = favorites.label.hidden = !['Jellyfin', 'Emby'].includes(service.value) }
        service.onchange = show
        show()
        const form = node('form', '', field('Ask', service), everybody, field('Days to keep it after watching', days), favorites.label, automatic.label,
            node('small', '', library.bin ? 'Removed files go to the recycle bin of the library.' : 'This library has no recycle bin, so nothing is removed by itself. Set it under Output destination.'),
            error, consoleShell.foot(button('Cancel', () => dialog.close()), save))
        form.onsubmit = async event => {
            event.preventDefault()
            error.textContent = ''
            save.disabled = true
            try {
                await request({action: 'save', library: library.id, service: service.value, people: everybody.hidden ? '' : people.value,
                    days: Number(days.value), favorites: favorites.input.checked, automatic: automatic.input.checked})
                dialog.close()
            } catch (failure) { error.textContent = failure.message }
            finally { save.disabled = false }
        }
        dialog.setAttribute('aria-label', 'Watched files in ' + library.name)
        dialog.append(node('h2', '', 'Watched files in ' + library.name), form)
        dialog.onclose = () => dialog.remove()
        document.body.append(dialog)
        dialog.showModal()
    }

    function build() {
        const status = node('p', 'guard-status'), error = node('p', 'guard-error')
        status.setAttribute('role', 'status')
        error.setAttribute('role', 'alert')
        const look = button('Look now', () => void act(look, {action: 'look'}))
        const libraries = part('Libraries', 'Choose for each library who tells what was watched. Noctiflux looks twice a day. Nothing is removed unless you allow it.', look)
        const remove = button('Remove selected', () => {
            const files = selected(), lost = files.filter(file => !state.libraries.find(library => library.id === file.library).bin).length
            if (confirm('Remove ' + many(files.length, 'file') + ' (' + size(files.reduce((sum, file) => sum + file.bytes, 0)) + ')?'
                + (lost ? ' ' + many(lost, 'file') + ' will be deleted for good, because the library has no recycle bin.' : ' The recycle bin keeps what you remove.')))
                void act(remove, {action: 'remove', files: files.map(file => ({library: file.library, path: file.path}))})
        }, 'hot')
        const keep = button('Keep selected', () => void act(keep, {action: 'keep', files: selected().map(file => ({library: file.library, path: file.path}))}))
        const found = part('Ready to remove', 'Watched, and kept for as long as you chose.')
        const kept = part('Kept', 'You decided to keep these.')
        document.getElementById('watched').append(status, error, libraries.section, found.section, node('div', 'guard-end', remove, ' ', keep), kept.section)
        return {status, error, look, libraries, found, kept, remove, keep}
    }

    const ready = () => state.libraries.flatMap(library => library.files).filter(file => !file.kept)
    const selected = () => ready().filter(file => picked.has(keyOf(file))).slice(0, 1000)
    function count() {
        const chosen = selected().length
        built.remove.disabled = built.keep.disabled = !chosen
        built.remove.textContent = chosen ? 'Remove ' + many(chosen, 'selected file') : 'Remove selected'
    }

    function libraryRow(library) {
        const {rule, state: known} = library
        const lines = rule ? [[rule.service, rule.people && 'watched by ' + rule.people, many(rule.days, 'day') + ' later', rule.automatic ? 'removed without asking' : 'only listed'].filter(Boolean).join(' · ')] : []
        if (rule && known.finished) lines.push([library.count ? many(library.count, 'file') + ' ready, ' + size(library.bytes) : 'Nothing is ready', library.later && many(library.later, 'file') + ' later', 'looked ' + when(known.finished)].filter(Boolean).join(' · '))
        if (known.problem) lines.push(known.problem)
        const off = rule && button('Turn off', () => void act(off, {action: 'save', library: library.id, off: true}))
        const row = node('div', 'item', node('strong', '', library.name), ...lines.map(line => node('small', '', line)), button(rule ? 'Edit' : 'Set up', () => edit(library)), ...(off ? [off] : []))
        return consoleShell.line(row, !rule ? ['Disabled', 'off'] : known.problem ? ['Needs attention', 'bad'] : known.finished ? ['Enabled', 'good'] : ['Waiting to look', 'busy'])
    }
    function fileRow(file) {
        const box = node('input'), key = keyOf(file)
        box.type = 'checkbox'
        box.checked = picked.has(key)
        box.onchange = () => { box.checked ? picked.add(key) : picked.delete(key); count() }
        return node('label', 'guard-check', box, node('span', '', file.path, node('small', '', [size(file.bytes), file.people, 'last watched ' + when(file.watched)].join(' · '))))
    }

    function draw() {
        if (!built || !state) return
        const known = new Set(ready().map(keyOf))
        for (const key of picked) if (!known.has(key)) picked.delete(key)
        built.look.hidden = !state.libraries.some(library => library.rule)
        redraw(built.libraries.list, [state.now, state.libraries.map(({files, ...rest}) => rest)], () => [...(state.now ? [node('p', 'guard-now', state.now)] : []),
            ...(state.libraries.length ? state.libraries.map(libraryRow) : [node('small', '', 'No libraries yet.')])])
        const groups = state.libraries.filter(library => library.files.some(file => !file.kept))
        redraw(built.found.list, groups.map(library => [library.name, library.count, library.files]), () => groups.length ? groups.map(library => {
            const files = library.files.filter(file => !file.kept)
            const all = button('Select all', () => { files.forEach(file => picked.add(keyOf(file))); built.found.list.querySelectorAll('input').forEach(input => { if (group.contains(input)) input.checked = true }); count() })
            const group = node('div', 'duplicate-group', node('strong', '', library.name), all, ...files.map(fileRow),
                ...(library.count > files.length ? [node('small', '', 'And ' + many(library.count - files.length, 'more file'))] : []))
            group.setAttribute('role', 'group')
            group.setAttribute('aria-label', library.name)
            return group
        }) : [node('small', '', 'Nothing is ready.')])
        const kept = state.libraries.flatMap(library => library.files).filter(file => file.kept)
        redraw(built.kept.list, kept, () => kept.map(file => {
            const release = button('Do not keep', () => void act(release, {action: 'release', files: [{library: file.library, path: file.path}]}))
            return node('div', 'item', node('strong', '', file.path), node('small', '', size(file.bytes)), release)
        }))
        built.kept.section.hidden = !kept.length
        built.remove.hidden = built.keep.hidden = !groups.length
        count()
    }

    window.renderWatched = async data => {
        if (data.role !== 'admin' || document.getElementById('watched').hidden) return
        built ??= build()
        if (loading || Date.now() - readAt < (state?.now || state?.libraries.some(({rule, state: known}) => rule && !known.finished && !known.problem) ? 1500 : 10000)) return
        loading = true
        try { await request(); if (built.failed) built.error.textContent = built.failed = '' }
        catch (failure) { built.error.textContent = built.failed = failure.message }
        finally { loading = false }
    }
})()
