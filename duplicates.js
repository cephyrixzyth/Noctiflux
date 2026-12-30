// The Duplicates page: files that are in the libraries more than once.
(() => {
    const {node, button, many, when, size, checkbox, part} = window.pageKit
    let state = null, built = null, loading = false, readAt = 0
    const picked = new Set()
    const keyOf = file => JSON.stringify([file.library, file.path])

    async function request(body) {
        const response = await fetch('/duplicates', body ? {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body)} : {cache: 'no-store'})
        if (!response.ok) throw await refusal(response, 'Could not read the duplicates')
        state = await response.json()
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
        } catch (failure) { built.error.textContent = failure.message }
        finally { control.disabled = false; count() }
    }

    function build() {
        const status = node('p', 'guard-status'), error = node('p', 'guard-error')
        status.setAttribute('role', 'status')
        error.setAttribute('role', 'alert')
        const chosen = node('fieldset', 'guard-libraries', node('legend', '', 'Libraries to look in'))
        const versions = checkbox('Also list different versions of the same movie or episode'), go = node('button', 'hot', 'Look for duplicates')
        const form = node('form', 'guard-form', chosen, versions.label, go)
        form.onchange = () => { form.dataset.touched = 'yes' }
        form.onsubmit = event => {
            event.preventDefault()
            void act(go, {action: 'search', versions: versions.input.checked,
                libraries: [...chosen.querySelectorAll('input:checked')].map(input => Number(input.value))})
        }
        const search = part('Search', 'Reads files of the same size to compare them, and waits while somebody watches. It never changes a file.', form)
        const suggest = button('Select all but one of each copy', () => {
            for (const group of state.groups) if (group.kind === 'copies') group.files.forEach(file => file.keep ? picked.delete(keyOf(file)) : picked.add(keyOf(file)))
            draw(true)
        })
        const remove = button('Remove selected', () => {
            const files = selected(), lost = files.filter(file => !file.kept).length
            if (confirm('Remove ' + many(files.length, 'file') + ' (' + size(files.reduce((sum, file) => sum + file.bytes, 0)) + ')?'
                + (lost ? ' ' + many(lost, 'file') + ' will be deleted for good, because the library has no recycle bin.' : ' The recycle bin keeps what you remove.')))
                void act(remove, {action: 'remove', files: files.slice(0, 1000).map(file => ({library: file.library, path: file.path}))})
        }, 'hot')
        const copies = part('Copies', 'Files with exactly the same content.', suggest)
        const others = part('Versions', 'Different files of the same movie or episode, going by their names. Check them before you remove one.')
        document.getElementById('duplicates').append(status, error, search.section, copies.section, others.section, remove)
        remove.classList.add('guard-end')
        return {status, error, form, chosen, versions: versions.input, go, search, copies, others, suggest, remove}
    }

    const selected = () => state.groups.flatMap(group => group.files).filter((file, index, all) =>
        picked.has(keyOf(file)) && all.findIndex(other => keyOf(other) === keyOf(file)) === index)
    function count() {
        const files = selected()
        built.remove.disabled = !files.length || Boolean(state.now)
        built.remove.textContent = files.length ? 'Remove ' + many(files.length, 'selected file') : 'Remove selected'
    }

    function groupRow(group) {
        const boxes = group.files.map(file => {
            const about = file.about || {}
            const box = node('input'), key = keyOf(file)
            box.type = 'checkbox'
            box.checked = picked.has(key)
            box.dataset.key = key
            box.onchange = () => {
                if (box.checked) picked.add(key)
                else picked.delete(key)
                // A file can be in a group of copies and in one of versions.
                for (const other of document.querySelectorAll('#duplicates input[data-key]')) if (other.dataset.key === key) other.checked = box.checked
                limit()
                count()
            }
            return {box, label: node('label', 'guard-check', box, node('span', '', file.path, node('small', '',
                [file.libraryName, size(file.bytes), about.width && about.width + ' × ' + about.height, about.codec,
                    about.seconds && many(Math.round(about.seconds / 60), 'minute'), when(file.modified), file.keep && 'suggested to keep'].filter(Boolean).join(' · '))))}
        })
        // One file of each group has to stay.
        const limit = () => { const free = boxes.filter(({box}) => !box.checked); boxes.forEach(({box}) => { box.disabled = free.length === 1 && !box.checked }) }
        limit()
        const created = node('div', 'duplicate-group', node('strong', '', group.kind === 'versions' ? group.files[0].path.split('/').at(-1) : group.name),
            node('small', '', many(group.files.length, 'file') + ' · ' + size(group.spare) + ' could be freed'), ...boxes.map(({label}) => label))
        created.setAttribute('role', 'group')
        created.setAttribute('aria-label', group.name)
        return created
    }

    function draw(again) {
        if (!built || !state) return
        const settings = state.settings
        if (built.form.dataset.touched !== 'yes') {
            built.chosen.replaceChildren(built.chosen.firstChild, ...state.libraries.map(library => {
                const box = checkbox(library.name)
                box.input.value = library.id
                box.input.checked = settings.libraries.includes(library.id) || !settings.finished && !settings.libraries.length
                return box.label
            }), ...(state.libraries.length ? [] : [node('small', '', 'No libraries yet.')]))
            built.versions.checked = settings.versions
        }
        built.go.disabled = Boolean(state.now)
        redraw(built.search.list, [state.now, state.problem, settings.finished], () => [
            ...(state.now ? [node('p', 'guard-now', state.now)] : []), ...(state.problem ? [node('p', 'guard-error', state.problem)] : []),
            ...(settings.finished ? [node('small', '', 'Last search finished ' + when(settings.finished))] : [])])
        const there = new Set(state.groups.flatMap(group => group.files.map(keyOf)))
        for (const key of picked) if (!there.has(key)) picked.delete(key)
        for (const [kind, shown] of [['copies', built.copies], ['versions', built.others]]) {
            const groups = state.groups.filter(group => group.kind === kind), total = state.totals[kind]
            shown.count.textContent = total.groups ? many(total.groups, 'group') + ', ' + size(total.bytes) : ''
            redraw(shown.list, [groups, again && Math.random()], () => groups.length
                ? [...groups.map(groupRow), ...(total.groups > groups.length ? [node('small', '', 'And ' + many(total.groups - groups.length, 'more group'))] : [])]
                : [node('small', '', settings.finished ? 'None found.' : 'Nothing has been searched yet.')])
        }
        built.others.section.hidden = !settings.versions
        built.suggest.hidden = !state.totals.copies.groups
        built.remove.hidden = !state.groups.length
        count()
    }

    window.renderDuplicates = async data => {
        if (data.role !== 'admin' || document.getElementById('duplicates').hidden) return
        built ??= build()
        if (loading || Date.now() - readAt < (state?.now ? 1500 : 10000)) return
        loading = true
        try { await request(); if (built.failed) built.error.textContent = built.failed = '' }
        catch (failure) { built.error.textContent = built.failed = failure.message }
        finally { loading = false }
    }
})()
