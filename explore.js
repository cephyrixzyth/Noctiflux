// The Explore page: search the libraries, see what is in them, and find pictures and videos that look alike.
(() => {
    const {node, button, many, when, size, field, checkbox, part} = window.pageKit
    const texts = {name: 'Name', folder: 'Folder', extension: 'File extension', kind: 'Kind of file', codec: 'Codec', sound: 'Sound of a video', languages: 'Spoken language',
        subtitles: 'Subtitle language', hdr: 'HDR', camera: 'Camera', artist: 'Artist', album: 'Album', genre: 'Genre', title: 'Title', shows: 'Shows (dog, car, cake)', person: 'Person'}
    const numbers = {size: 'Size in MB', height: 'Height in pixels', width: 'Width in pixels', minutes: 'Length in minutes', bitrate: 'Bit rate in Mbit/s', channels: 'Sound channels',
        year: 'Year', changed: 'Days since it changed', found: 'Days since it was found'}
    const examples = {extension: 'mkv', kind: 'video, audio, image, document', codec: 'h264', sound: 'truehd', languages: 'eng', subtitles: 'ger', hdr: 'HDR, Dolby Vision, no', shows: 'dog', person: 'A name you gave'}
    const orders = {name: 'By name', largest: 'Largest first', smallest: 'Smallest first', newest: 'Changed last first', oldest: 'Changed first first', found: 'Found last first'}
    let state = null, built = null, loading = false, readAt = 0, flows = [], shown = null, viewed = {library: null, folder: ''}
    const picked = new Set()

    async function ask(body) {
        const response = await fetch('/explore', body ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)} : {cache: 'no-store'})
        if (!response.ok) throw await refusal(response, 'Could not read the index')
        return response.json()
    }
    async function run(control, work) {
        control.disabled = true
        built.status.textContent = built.error.textContent = ''
        try { await work() }
        catch (failure) { built.error.textContent = failure.message }
        finally { control.disabled = false; count() }
    }
    async function refresh(body) {
        state = await ask(body)
        readAt = Date.now()
        draw()
    }
    const select = (options, value) => {
        const created = node('select')
        created.append(...options.map(([key, text]) => new Option(text, key)))
        if (value !== undefined) created.value = value
        return created
    }
    const libraries = () => [['', 'All libraries'], ...state.libraries.map(library => [library.id, library.name])]

    // ----- searching
    function condition(values = {}) {
        const what = select([...Object.entries(texts), ...Object.entries(numbers)], values.field || 'kind'), how = node('select'), value = node('input')
        what.setAttribute('aria-label', 'What to compare')
        how.setAttribute('aria-label', 'How to compare')
        value.setAttribute('aria-label', 'Compare with')
        const row = node('div', 'explore-condition', what, how, value, button('Remove', () => row.remove()))
        what.onchange = () => {
            const counted = what.value in numbers
            how.replaceChildren(...(counted ? [['more', 'at least'], ['less', 'at most']] : [['is', 'is'], ['not', 'is not'], ['has', 'contains'], ['without', 'does not contain']]).map(([key, text]) => new Option(text, key)))
            value.type = counted ? 'number' : 'text'
            value.step = 'any'
            value.min = 0
            value.required = true
            value.placeholder = examples[what.value] || ''
        }
        what.onchange()
        if (values.how) how.value = values.how
        value.value = values.value ?? ''
        row.read = () => ({field: what.value, how: how.value, value: what.value in numbers ? Number(value.value) : value.value})
        return row
    }
    const search = () => ({text: built.text.value, libraries: built.where.value ? [Number(built.where.value)] : [], order: built.order.value,
        conditions: [...built.conditions.children].map(row => row.read())})
    function fill(saved) {
        built.text.value = saved.text
        built.where.value = saved.libraries[0] ?? ''
        built.order.value = saved.order
        built.conditions.replaceChildren(...saved.conditions.map(condition))
    }
    async function find() {
        shown = await ask({action: 'find', search: search()})
        drawResults()
    }
    const facts = file => {
        const about = file.facts
        return [file.libraryName, size(file.bytes), about.width && about.width + ' × ' + about.height, about.codec, about.hdr && about.hdr !== 'no' && about.hdr,
            about.seconds && (about.seconds >= 90 ? many(Math.round(about.seconds / 60), 'minute') : many(Math.round(about.seconds), 'second')), about.artist, about.camera, about.taken, file.people?.length && 'with ' + file.people.join(', '), file.shows?.length && 'shows ' + file.shows.join(', '), when(file.modified)].filter(Boolean).join(' · ')
    }
    function excerpt(text) {
        const line = node('small', 'explore-excerpt')
        for (const [number, piece] of text.split(/[\u0002\u0003]/).entries()) line.append(number % 2 ? node('mark', '', piece) : piece)
        return line
    }
    const fileRow = file => node('div', 'item', node('strong', '', file.path), node('small', '', facts(file)), ...(file.excerpt ? [excerpt(file.excerpt)] : []))
    function drawResults() {
        built.results.replaceChildren(...(shown ? [node('p', '', shown.count ? many(shown.count, 'file') + ', ' + size(shown.bytes) + (shown.count > shown.files.length ? '. The first ' + shown.files.length + ' are shown.' : '') : 'Nothing was found.'),
            ...shown.files.map(fileRow)] : []))
        built.after.hidden = !shown?.count
    }
    function send() {
        const flow = select([['', 'The blueprint of their library'], ...flows.map(entry => [entry.id, entry.name])])
        window.pageKit.edit('Process ' + many(shown.count, 'file'), async () => {
            const answer = await ask({action: 'process', search: shown.search, flow: flow.value ? Number(flow.value) : null})
            built.status.textContent = many(answer.queued, 'file') + ' added to the queue.'
        }, field('Blueprint', flow), node('small', '', 'The files are taken as they are found now. A blueprint can change or replace files, so try it with a few first.'))
    }
    function share() {
        const name = node('input'), password = node('input'), days = select([['7', 'A week'], ['30', 'A month'], ['365', 'A year'], ['', 'Until I remove it']], '30'), originals = checkbox('Also give the original files, and play films and music')
        Object.assign(name, {required: true, maxLength: 120})
        Object.assign(password, {type: 'password', minLength: 6, maxLength: 200, autocomplete: 'new-password'})
        window.pageKit.edit('Share ' + many(shown.count, 'file'), async () => {
            const answer = await askLinks({action: 'create', name: name.value, password: password.value, days: days.value ? Number(days.value) : null, originals: originals.input.checked, search: shown.search})
            drawLinks(answer)
            await copy(answer.path)
        }, field('Name that visitors see', name), field('Password (optional)', password), field('The link works for', days), originals.label,
            node('small', '', 'Anybody with the link sees what this search finds, also files that come later. Without the originals they see pictures in a reduced size, without the place where they were taken. Your visitors have to be able to reach this server.'))
    }
    async function askLinks(body) {
        const response = await fetch('/shared-links', body ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)} : {cache: 'no-store'})
        if (!response.ok) throw await refusal(response, 'Could not read the shared links')
        return response.json()
    }
    async function copy(path) {
        try { await navigator.clipboard.writeText(location.origin + path); built.status.textContent = 'The link was copied.' }
        catch { built.status.textContent = 'The link is ' + location.origin + path }
    }
    function drawLinks(answer) {
        built.links.section.hidden = !answer.links.length
        built.links.list.replaceChildren(...answer.links.map(link => {
            const open = node('a', '', link.name), remove = button('Remove', () => { if (confirm('Remove the link ' + link.name + '? The files stay.')) void run(remove, async () => drawLinks(await askLinks({action: 'remove', token: link.token}))) })
            Object.assign(open, {href: link.path, target: '_blank', rel: 'noopener'})
            const past = link.ends && link.ends * 1000 < Date.now()
            return node('div', 'item', node('strong', '', open), node('small', '', [past ? 'ended ' + when(link.ends) : link.ends ? 'until ' + when(link.ends) : 'no end', link.password ? 'with a password' : 'no password', link.originals ? 'with the originals' : 'reduced pictures only'].join(' · ')),
                node('div', 'explore-actions', button('Copy the link', () => copy(link.path)), remove))
        }))
    }
    function keep() {
        const name = node('input')
        Object.assign(name, {required: true, maxLength: 80})
        window.pageKit.edit('Save this search', () => refresh({action: 'save-search', name: name.value, search: search()}), field('Name', name),
            node('small', '', 'A saved search always shows the files that fit at the moment. A search with the same name is replaced.'))
    }

    // ----- what is there
    async function look() {
        const answer = await ask({action: 'statistics', library: viewed.library, folder: viewed.folder})
        const bars = (title, rows, open) => {
            if (!rows?.length) return null
            const most = Math.max(...rows.map(row => row.bytes), 1)
            return node('div', 'explore-bars', node('strong', '', title), ...rows.map(row => {
                const bar = node('span', 'explore-bar'), name = open && row.name ? button(row.name, () => open(row.name)) : node('span', '', row.name || 'Files in this folder')
                bar.style.setProperty('--share', row.bytes / most)
                return node('div', '', name, bar, node('small', '', size(row.bytes) + ' · ' + many(row.files, 'file')))
            }))
        }
        const step = change => { viewed = {...viewed, ...change}; void run(built.of, look) }
        const names = viewed.folder.split('/').filter(Boolean)
        const trail = viewed.library === null ? null : node('p', 'explore-trail', button('Whole library', () => step({folder: ''})),
            ...names.map((name, number) => button(name, () => step({folder: names.slice(0, number + 1).join('/')}))))
        const hours = answer.seconds / 3600
        built.numbers.replaceChildren(...[
            node('p', '', many(answer.files, 'file') + ', ' + size(answer.bytes) + (hours >= 1 ? ', ' + many(Math.round(hours), 'hour') + ' of film and sound' : '')),
            viewed.library === null && bars('Libraries', answer.libraries.map(library => ({...library, name: library.name + (library.disk ? ' (' + size(library.free) + ' of ' + size(library.disk) + ' free)' : ' (not available)')}))),
            trail, bars(viewed.folder ? 'In this folder' : 'Folders', answer.folders, name => step({folder: [viewed.folder, name].filter(Boolean).join('/')})),
            growth(answer.days), bars('Kinds of files', answer.kinds), bars('Video codecs', answer.codecs), bars('Resolution', answer.resolutions), bars('HDR', answer.hdr), bars('Audio codecs', answer.sounds),
            bars('Photos by year', answer.years), bars('Cameras', answer.cameras), bars('File extensions', answer.extensions),
            answer.largest.length ? node('div', '', node('strong', '', 'Largest files'), ...answer.largest.map(fileRow)) : null].filter(Boolean))
    }
    function growth(days) {
        if (days.length < 2) return null
        const space = 'http://www.w3.org/2000/svg', chart = document.createElementNS(space, 'svg'), line = document.createElementNS(space, 'polyline')
        const most = Math.max(...days.map(day => day.bytes), 1), first = Date.parse(days[0].day), length = Date.parse(days.at(-1).day) - first || 1
        chart.setAttribute('viewBox', '0 0 600 80')
        chart.setAttribute('role', 'img')
        chart.setAttribute('aria-label', 'Size over time, from ' + size(days[0].bytes) + ' to ' + size(days.at(-1).bytes))
        line.setAttribute('points', days.map(day => ((Date.parse(day.day) - first) / length * 600).toFixed(1) + ',' + (78 - day.bytes / most * 74).toFixed(1)).join(' '))
        chart.append(line)
        return node('div', 'explore-growth', node('strong', '', 'Size since ' + new Date(first).toLocaleDateString(undefined, {timeZone: 'UTC'})), chart, node('small', '', size(days[0].bytes) + ' then, ' + size(days.at(-1).bytes) + ' now'))
    }

    // ----- what looks alike
    let alike = null
    function count() {
        if (!built) return
        built.remove.disabled = !picked.size
        built.remove.textContent = picked.size ? 'Remove ' + many(picked.size, 'selected file') : 'Remove selected'
    }
    function drawAlike() {
        const there = new Set(alike.groups.flatMap(group => group.files.map(file => file.id)))
        for (const id of picked) if (!there.has(id)) picked.delete(id)
        built.alike.list.replaceChildren(...(alike.groups.length ? alike.groups.map(group => {
            const boxes = group.files.map(file => {
                const box = node('input'), picture = node('img')
                Object.assign(box, {type: 'checkbox', checked: picked.has(file.id)})
                Object.assign(picture, {loading: 'lazy', alt: '', src: '/explore/picture/' + file.id})
                box.onchange = () => { if (box.checked) picked.add(file.id); else picked.delete(file.id); limit(); count() }
                return {box, label: node('label', 'explore-look', picture, node('span', '', box, ' ' + file.path, node('small', '', facts(file) + (file.keep ? ' · suggested to keep' : file.near ? '' : ' · looks the same'))))}
            })
            const limit = () => { const free = boxes.filter(({box}) => !box.checked); boxes.forEach(({box}) => { box.disabled = free.length === 1 && !box.checked }) }
            limit()
            return node('div', 'duplicate-group explore-looks', ...boxes.map(({label}) => label))
        }) : [node('small', '', state.finished ? 'Nothing looks alike.' : 'The index is not finished yet.')]), ...(alike.total > alike.groups.length ? [node('small', '', 'And ' + many(alike.total - alike.groups.length, 'more group'))] : []))
        built.alike.count.textContent = alike.total ? many(alike.total, 'group') : ''
        built.remove.hidden = !alike.groups.length
        count()
    }

    // ----- who is on the pictures
    function drawPeople(answer) {
        built.people.section.hidden = !state.settings.faces
        built.people.count.textContent = answer.people.length ? answer.people.length.toLocaleString() : ''
        built.people.list.replaceChildren(...(answer.people.length ? answer.people.map(person => {
            const faces = node('div', 'explore-faces', ...person.faces.map(face => Object.assign(node('img'), {loading: 'lazy', alt: '', src: '/explore/face/' + face})))
            const show = button('Show the files', () => {
                fill({text: '', libraries: [], order: 'name', conditions: [{field: 'person', how: 'is', value: person.name}]})
                void run(show, async () => { await find(); built.text.scrollIntoView({block: 'center'}) })
            })
            const forget = button('Remove the name', () => { if (confirm('Remove the name ' + person.name + '? The pictures stay.')) void run(forget, async () => drawPeople(await ask({action: 'forget-person', name: person.name}))) })
            return node('div', 'item', faces, node('strong', '', person.name || 'Without a name'), node('small', '', many(person.files, 'file')),
                node('div', 'explore-actions', button(person.name ? 'Change the name' : 'Give a name', () => {
                    const name = node('input')
                    Object.assign(name, {required: true, maxLength: 80, value: person.name || ''})
                    window.pageKit.edit(person.name ? 'Change the name' : 'Who is this?', async () => drawPeople(await ask({action: 'name-person', id: person.id, name: name.value})), faces.cloneNode(true), field('Name', name),
                        node('small', '', 'With a name that is in the list already, these faces are added to that person.'))
                }), ...(person.name ? [show, forget] : [])))
        }) : [node('small', '', state.finished ? 'Nobody was found on more than one file.' : 'The index is not finished yet.')]))
    }

    function build() {
        const status = node('p', 'guard-status'), error = node('p', 'guard-error')
        status.setAttribute('role', 'status')
        error.setAttribute('role', 'alert')
        const text = node('input'), where = select(libraries()), order = select(Object.entries(orders)), conditions = node('div'), results = node('div', 'explore-results'), go = node('button', 'hot', 'Search')
        Object.assign(text, {type: 'search', maxLength: 500, placeholder: 'Words from a name or a text'})
        const list = button('Download as playlist', () => { location.href = '/explore/playlist?search=' + encodeURIComponent(JSON.stringify(shown.search)) })
        const after = node('div', 'explore-actions', button('Process these files', send), button('Share these files', share), list)
        after.hidden = true
        const form = node('form', 'explore-search', field('Search for', text), field('In', where), field('Sort', order), conditions,
            node('div', 'explore-actions', button('Add a condition', () => conditions.append(condition())), button('Save this search', () => { if (form.reportValidity()) keep() }), go))
        form.onsubmit = event => { event.preventDefault(); void run(go, find) }
        const finding = part('Search', 'Searches the names of all files and what is written in documents, books and subtitles.')
        const saved = node('div', 'explore-saved')
        finding.list.before(saved, form)
        finding.list.append(after, results)

        const links = part('Shared links', 'What people without an account can see.')
        links.section.hidden = true

        const of = select(libraries()), numbers = node('div', 'explore-numbers')
        of.setAttribute('aria-label', 'Library')
        of.onchange = () => { viewed = {library: of.value ? Number(of.value) : null, folder: ''}; void run(of, look) }
        const there = part('What is there', 'Choose a library to see which of its folders are the largest.', of)
        there.list.append(numbers)

        const remove = button('Remove selected', () => { if (confirm('Remove ' + many(picked.size, 'file') + '? They go to the recycle bin of their library, or are deleted when it has none.')) void run(remove, async () => {
            alike = await ask({action: 'remove', files: [...picked]})
            built.status.textContent = alike.removed ? many(alike.removed, 'file') + ' removed.' : ''
            built.error.textContent = alike.problems.join('. ')
            drawAlike()
        }) })
        const similar = part('Looks alike', 'Pictures and videos that show the same, even in another size, format or quality. Compare them yourself before you remove one. One file of each group stays.', remove)

        const people = part('People', 'Faces that look like the same person. Give them a name to search for it. People who look alike can be mixed up.')
        people.section.hidden = true

        const now = button('Look now', () => void run(now, () => refresh({action: 'look'}))), save = node('button', 'hot', 'Save')
        const chosen = node('fieldset', '', node('legend', '', 'Libraries to go through')), words = checkbox('Read what is written in documents, books and subtitles'), looks = checkbox('Compare what pictures and videos look like')
        const things = checkbox('Recognize things in pictures and videos, such as dogs, cars and cakes'), faces = checkbox('Recognize people by their faces')
        const about = node('small', '', 'Both work on this computer, with models of 35 and 38 MB that are downloaded once. Turning faces off deletes the faces and the names you gave.')
        const options = node('form', '', chosen, words.label, looks.label, things.label, faces.label, about, save)
        options.oninput = () => { options.dataset.touched = 'yes' }
        options.onsubmit = event => {
            event.preventDefault()
            if (state.settings.faces && !faces.input.checked && !confirm('Delete all faces and the names you gave?')) return
            void run(save, async () => {
                delete options.dataset.touched
                await refresh({action: 'configure', libraries: [...chosen.querySelectorAll('input:checked')].map(box => Number(box.value)), texts: words.input.checked, alike: looks.input.checked, things: things.input.checked, faces: faces.input.checked})
            })
        }
        const settings = part('Index', 'Noctiflux goes through these libraries four times a day, at the lowest priority, and never changes a file.', now)
        settings.list.before(options)
        document.getElementById('explore').append(status, error, finding.section, links.section, there.section, people.section, similar.section, settings.section)
        return {status, error, text, where, order, conditions, results, after, saved, links, of, numbers, alike: similar, people, things: things.input, faces: faces.input, remove, chosen, words: words.input, looks: looks.input, options, settings, now}
    }

    function draw() {
        if (!built) return
        const settings = state.settings
        if (!built.options.dataset.touched) {
            built.chosen.replaceChildren(built.chosen.firstChild, ...state.libraries.map(library => {
                const box = checkbox(library.name)
                Object.assign(box.input, {value: library.id, checked: settings.libraries.includes(library.id)})
                return box.label
            }), ...(state.libraries.length ? [] : [node('small', '', 'No libraries yet.')]))
            built.words.checked = settings.texts
            built.looks.checked = settings.alike
            built.things.checked = settings.things
            built.faces.checked = settings.faces
        }
        redraw(built.settings.list, [state.now, state.problem, state.finished, state.files, state.waiting], () => [
            ...(state.now ? [node('p', 'guard-now', state.now)] : []), ...(state.problem ? [node('p', 'guard-error', state.problem)] : []),
            node('small', '', [many(state.files, 'file') + ' in the index', state.waiting && many(state.waiting, 'file') + ' still to be read', state.finished && 'last round finished ' + when(state.finished)].filter(Boolean).join(' · '))])
        redraw(built.saved, state.searches, () => state.searches.flatMap(entry => {
            const open = button(entry.name, () => { fill(entry.search); void run(open, find) }), remove = button('×', () => {
                if (confirm('Remove the saved search ' + entry.name + '? The files stay.')) void run(remove, () => refresh({action: 'remove-search', name: entry.name}))
            })
            remove.setAttribute('aria-label', 'Remove the saved search ' + entry.name)
            return [node('span', '', open, remove)]
        }))
    }

    let drawn = null
    window.renderExplore = async data => {
        if (data.role !== 'admin' || document.getElementById('explore').hidden) return
        flows = data.flows
        if (loading || built && Date.now() - readAt < (state?.now ? 2000 : 15000)) return
        loading = true
        try {
            state = await ask()
            readAt = Date.now()
            const first = !built
            built ??= build()
            draw()
            if (first) drawLinks(await askLinks())
            // The two lists below cost more, so they are read again only when a round has ended.
            const key = JSON.stringify([state.finished, state.settings, Boolean(state.waiting)])
            if (drawn !== key) {
                drawn = key
                await look()
                alike = await ask({action: 'alike'})
                drawAlike()
                drawPeople(state.settings.faces ? await ask({action: 'people'}) : {people: []})
            }
            if (built.failed) built.error.textContent = built.failed = ''
        } catch (failure) { if (built) built.error.textContent = built.failed = failure.message; drawn = null }
        finally { loading = false }
    }
})()
