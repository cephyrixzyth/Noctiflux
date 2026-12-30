// The Safeguards page: results that wait for approval, trial runs, the recycle bin, file health and pause rules.
(() => {
    const node = (tag, className = '', ...kids) => {
        const created = document.createElement(tag)
        if (className) created.className = className
        created.append(...kids.filter(kid => kid !== null && kid !== undefined))
        return created
    }
    const button = (text, action, className = '') => {
        const created = node('button', className, text)
        created.type = 'button'
        created.onclick = action
        return created
    }
    const many = (count, name) => count.toLocaleString() + ' ' + name + (count === 1 ? '' : 's')
    const when = seconds => new Date(seconds * 1000).toLocaleString()
    const day = seconds => new Date(seconds * 1000).toLocaleDateString()
    function size(bytes) {
        if (bytes === null || bytes === undefined) return '–'
        const units = ['B', 'KB', 'MB', 'GB', 'TB']
        const step = Math.min(units.length - 1, Math.floor(Math.log2(Math.max(1, Math.abs(bytes))) / 10))
        return (bytes / 1024 ** step).toLocaleString(undefined, {maximumFractionDigits: step > 1 ? 1 : 0}) + ' ' + units[step]
    }
    function change(before, after) {
        if (!before || after === null || after === undefined) return ''
        const share = Math.round((1 - after / before) * 100)
        return share > 0 ? share + '% smaller' : share < 0 ? -share + '% larger' : 'the same size'
    }
    const picture = file => Boolean(file?.video)
    // Other pages are built from the same pieces.
    window.pageKit = {node, button, many, when, size, field, numberInput, checkbox, part}

    let state = null, built = null, loading = false, readAt = 0
    async function request(body) {
        const response = await fetch('/safeguards', body ? {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body)} : {cache: 'no-store'})
        if (!response.ok) throw await refusal(response, 'Could not read the safeguards')
        const answer = await response.json()
        state = answer
        readAt = Date.now()
        draw()
        return answer
    }
    // Run an action from a button, and say on the page what came of it.
    async function act(control, body, question) {
        if (question && !confirm(question)) return false
        control.disabled = true
        built.status.textContent = built.error.textContent = ''
        try {
            built.status.textContent = (await request(body)).message || ''
            return true
        } catch (failure) {
            built.error.textContent = failure.message
            return false
        } finally { control.disabled = false }
    }

    function field(text, input, className = '') {
        return node('label', className, text, input)
    }
    function numberInput(min, max) {
        const input = node('input')
        Object.assign(input, {type: 'number', min, max, step: 1, required: true})
        return input
    }
    function checkbox(text) {
        const input = node('input')
        input.type = 'checkbox'
        return {input, label: node('label', 'guard-check', input, text)}
    }
    function part(title, text, ...kids) {
        const list = node('div')
        const count = node('span', 'guard-count')
        const heading = node('h2', '', title, count)
        // A button given here belongs to the whole section, so it stands in its head.
        const buttons = kids.filter(kid => kid?.tagName === 'BUTTON'), rest = kids.filter(kid => kid?.tagName !== 'BUTTON')
        const section = node('section', '', consoleShell.head(heading, ...buttons), node('p', 'guard-about', text), ...rest, list)
        return {section, list, count}
    }

    function build() {
        const host = document.getElementById('safeguards')
        const status = node('p', 'guard-status')
        status.setAttribute('role', 'status')
        const error = node('p', 'guard-error')
        error.setAttribute('role', 'alert')

        const waiting = part('Waiting for approval',
            'Libraries that ask first keep each result here until you decide. Turn it on per library, under Output destination.')

        const path = node('input')
        Object.assign(path, {type: 'text', required: true, spellcheck: false, autocomplete: 'off', placeholder: '/path/to/a/file'})
        const flow = node('select'), length = node('select'), go = node('button', 'hot', 'Start trial run')
        flow.required = true
        const browse = button('Browse', () => window.pickServerFile(chosen => { path.value = chosen }, path.value))
        const form = node('form', 'guard-form', field('File on the server', node('span', 'path-field', path, browse), 'guard-wide'),
            field('Blueprint', flow), field('How much of a video or sound file', length), go)
        form.onsubmit = event => {
            event.preventDefault()
            void act(go, {action: 'trial', path: path.value.trim(), flow: Number(flow.value), seconds: Number(length.value)})
        }
        const estimateLibrary = node('select'), estimateFlow = node('select'), estimateCount = numberInput(3, 20), estimateGo = node('button', 'hot', 'Estimate')
        estimateLibrary.required = estimateFlow.required = true
        estimateCount.value = 6
        const estimateForm = node('form', 'guard-form', field('Library', estimateLibrary), field('Blueprint', estimateFlow), field('Files to try', estimateCount), estimateGo)
        estimateForm.onsubmit = event => {
            event.preventDefault()
            void act(estimateGo, {action: 'estimate', library: Number(estimateLibrary.value), flow: Number(estimateFlow.value), count: Number(estimateCount.value)})
        }
        const estimates = part('Estimate savings',
            'Tries one minute of a few files and works out what a whole library of videos or music would save, and how long it would take. The files stay as they are.', estimateForm)
        const trials = part('Trial runs',
            'Run a blueprint on a copy of one file. Your file stays as it is, and steps that would change, send or start something elsewhere are skipped. A trial is removed after 7 days.', form)

        const empty = button('Empty the recycle bin', () => void act(empty, {action: 'empty', library: null},
            'Delete everything in the recycle bin for good?'), 'danger')
        const bin = part('Recycle bin',
            'Originals that were replaced or deleted, for as many days as their library keeps them. Set the days per library, under Output destination.', empty)

        const chosen = node('fieldset', 'guard-libraries', node('legend', '', 'Libraries to check'))
        const mode = node('select')
        mode.append(new Option('Quick: the start, middle and end of each file', 'quick'), new Option('Full: every second of each file', 'full'))
        const sums = checkbox('Compare every file with its checksum, to find silent changes on the disk')
        const days = numberInput(1, 3650), saveHealth = node('button', 'hot', 'Save')
        const healthForm = node('form', 'guard-form', chosen, field('How thorough', mode), field('Check each file again after how many days', days),
            sums.label, saveHealth)
        healthForm.onsubmit = event => {
            event.preventDefault()
            void act(saveHealth, {action: 'health', mode: mode.value, days: Number(days.value), sums: sums.input.checked,
                libraries: [...chosen.querySelectorAll('input:checked')].map(input => Number(input.value))}).then(saved => { if (saved) healthForm.dataset.touched = '' })
        }
        const health = part('File health',
            'Reads your files in the background to find damaged ones: video, sound, pictures, ZIP archives, comics and e-books. It never changes a file, and it waits while somebody watches.', healthForm)

        const space = checkbox('Pause when a disk is nearly full'), minimum = numberInput(1, 1000000)
        const watching = checkbox('Pause while somebody watches here, or on Plex, Jellyfin or Emby'), resume = numberInput(0, 1440)
        const load = checkbox('Start no further file while the processor is busy'), maximumLoad = numberInput(10, 100)
        const heat = checkbox('Pause while the processor or graphics card is hot'), maximumHeat = numberInput(40, 120)
        const download = numberInput(0, 100000), upload = numberInput(0, 100000)
        const saveRules = node('button', 'hot', 'Save')
        const rulesForm = node('form', 'guard-form guard-pairs', space.label, field('Keep at least this many GB free', minimum),
            watching.label, field('Minutes to wait after playback stops', resume),
            load.label, field('Busy means at least this many percent', maximumLoad), heat.label, field('Hot means at least this many °C', maximumHeat),
            field('Download at most this many MB in a second (0 for no limit)', download), field('Upload at most this many MB in a second (0 for no limit)', upload), saveRules)
        rulesForm.onsubmit = event => {
            event.preventDefault()
            void act(saveRules, {action: 'guards', space: space.input.checked, minimumGb: Number(minimum.value),
                watching: watching.input.checked, resumeMinutes: Number(resume.value),
                load: load.input.checked, maximumLoad: Number(maximumLoad.value), heat: heat.input.checked, maximumHeat: Number(maximumHeat.value),
                downloadLimit: Number(download.value), uploadLimit: Number(upload.value)}).then(saved => { if (saved) rulesForm.dataset.touched = '' })
        }
        const rules = part('Pause rules', 'New files wait while a rule applies. Files that are already being processed finish.', rulesForm)

        // What somebody is typing is not replaced by the next reload.
        for (const edited of [healthForm, rulesForm]) edited.oninput = () => { edited.dataset.touched = 'yes' }
        host.append(status, error, waiting.section, estimates.section, trials.section, bin.section, health.section, rules.section)
        return {status, error, waiting, estimates, estimateLibrary, estimateFlow, trials, bin, health, rules, flow, length, empty, chosen, mode, days, sums: sums.input, healthForm,
            space: space.input, minimum, watching: watching.input, resume, load: load.input, maximumLoad, heat: heat.input, maximumHeat, download, upload, rulesForm}
    }

    function row(key, title, details, ...actions) {
        const created = node('div', 'item', node('strong', '', title), ...details.filter(Boolean).map(text => node('small', '', text)), ...actions.filter(Boolean))
        created.dataset.row = key
        return created
    }
    const nothing = text => [node('small', '', text)]

    function waitingRow(entry) {
        const outcome = !entry.replaces ? 'Will delete the original' : 'Result: ' + entry.newName + ', ' + size(entry.after) + ', ' + change(entry.before, entry.after)
        const approve = button('Approve', () => void act(approve, {action: 'approve', id: entry.id}), 'hot')
        const reject = button('Keep original', () => void act(reject, {action: 'reject', id: entry.id},
            'Keep the original of ' + entry.name + ' and throw the result away?'))
        const waits = entry.state === 'waiting'
        return consoleShell.line(row(entry.id, entry.name, [[entry.path, size(entry.before)].filter(Boolean).join(' · '), outcome, entry.error && 'Could not be saved: ' + entry.error],
            waits && entry.output && button('Compare', () => compare(entry)), waits && approve, waits && reject),
        waits ? entry.error ? ['Needs attention', 'bad'] : [entry.library || 'Waiting', ''] : ['Being saved', 'busy'])
    }

    const trialStates = {preparing: ['Preparing', 'busy'], queued: ['Waiting to start', ''], running: ['Running', 'busy'],
        done: ['Finished', 'good'], failed: ['Failed', 'bad']}
    function trialRow(entry) {
        const lines = ['With ' + entry.flowName + ' · ' + when(entry.created)]
        if (entry.state === 'done') {
            lines.push(entry.output && entry.after !== null ? [entry.sampled ? 'Sample' : 'File', size(entry.before), '→', size(entry.after) + ',', change(entry.before, entry.after)].join(' ') : 'The blueprint ended without a result')
            if (entry.sampled && entry.before && entry.after) lines.push('Whole file: ' + size(entry.bytes) + ', about ' + size(entry.bytes * entry.after / entry.before) + ' afterward')
        } else if (entry.state === 'running' && entry.stage) lines.push(entry.stage)
        if (entry.error) lines.push(entry.error)
        if (entry.skipped.length) lines.push('Skipped in this trial: ' + entry.skipped.join(', '))
        const ended = entry.state === 'done' || entry.state === 'failed'
        const remove = button(ended ? 'Remove' : 'Cancel', () => void act(remove, {action: 'remove-trial', id: entry.id}))
        return consoleShell.line(row(entry.id, entry.name, lines, entry.state === 'done' && entry.output && button('Compare', () => compare(entry)),
            entry.log && button('Log', () => showLog(entry)), remove), trialStates[entry.state])
    }

    function estimateRow(entry) {
        const lines = ['With ' + entry.flowName + ' · ' + when(entry.created)]
        if (entry.files) lines.push(many(entry.files, 'file') + ', ' + size(entry.bytes) + (entry.finished ? ' (' + many(entry.finished, 'file') + ' already processed, not counted)' : ''))
        if (entry.after !== undefined) {
            lines.push('About ' + size(entry.after) + ' afterward, ' + change(entry.bytes, entry.after) + (entry.done > 1 ? '. The files tried would give ' + size(entry.best) + ' to ' + size(entry.worst) : ''))
            if (entry.seconds) lines.push('About ' + (entry.seconds < 5400 ? many(Math.max(1, Math.round(entry.seconds / 60)), 'minute') : many(Math.round(entry.seconds / 3600), 'hour')) + ' of work, one file at a time')
        }
        if (entry.tried) lines.push(entry.done + ' of ' + entry.tried + ' tried' + (entry.failed ? ', ' + entry.failed + ' failed' : ''))
        if (entry.error) lines.push(entry.error)
        const remove = button('Remove', () => void act(remove, {action: 'remove-estimate', id: entry.id}))
        return consoleShell.line(row(entry.id, entry.name, lines, remove), {counting: ['Looking through the library', 'busy'], running: ['Trying files', 'busy'], done: ['Done', 'good'], failed: ['Failed', 'bad']}[entry.state])
    }

    function binRow(entry) {
        const restore = button('Restore', () => void act(restore, {action: 'restore', library: entry.library, id: entry.id}))
        const undo = entry.job && button('Undo', () => void act(undo, {action: 'undo', job: entry.job},
            'Undo everything that this job replaced or deleted? Its result goes to the recycle bin when it is in the same library.'))
        const erase = button('Delete for good', () => void act(erase, {action: 'erase', library: entry.library, id: entry.id},
            'Delete ' + entry.path + ' for good?'))
        return consoleShell.line(row(entry.id, entry.path.split(/[\\/]/).at(-1), [entry.path,
            [entry.reason, when(entry.removed), size(entry.bytes), 'kept until ' + day(entry.expires)].filter(Boolean).join(' · ')], restore, undo, erase),
        [entry.libraryName, ''])
    }

    function damagedRow(entry) {
        const again = button('Check again', () => void act(again, {action: 'recheck', library: entry.library, path: entry.path}))
        return consoleShell.line(row(entry.library + '/' + entry.path, entry.path, [entry.message, entry.libraryName + ' · checked ' + when(entry.checked)], again), ['Damaged', 'bad'])
    }

    function draw() {
        if (!built || !state) return
        const {waiting, trials, bin, health, guards} = state
        const flows = (deskAccess.flows || []).filter(flow => !flow.compatibilityError && !flow.steps?.nativeDraft
            && !['drop', 'module'].includes(flow.steps?.blueprint?.kind))
        for (const [list, choices] of [[built.flow, flows], [built.estimateFlow, flows], [built.estimateLibrary, state.health.libraries]]) {
            const known = JSON.stringify(choices.map(choice => [choice.id, choice.name]))
            if (list.dataset.known === known) continue
            const selected = list.value
            list.dataset.known = known
            list.replaceChildren(...choices.map(choice => consoleLanguage.named(new Option(choice.name, choice.id))))
            if (choices.some(choice => String(choice.id) === selected)) list.value = selected
        }
        if (!built.length.options.length) built.length.append(...state.samples.map(seconds => new Option(
            seconds ? many(seconds / 60, 'minute') + ' from the middle' : 'The whole file', seconds)))

        built.waiting.count.textContent = waiting.length || ''
        redraw(built.waiting.list, waiting, () => waiting.length ? waiting.map(waitingRow) : nothing('Nothing is waiting for you.'))
        redraw(built.estimates.list, state.estimates, () => state.estimates.map(estimateRow))
        redraw(built.trials.list, trials, () => trials.map(trialRow))

        built.bin.count.textContent = bin.items.length ? size(bin.bytes) : ''
        const shown = bin.items.slice(0, 200)
        const off = !bin.libraries.some(library => library.days)
        redraw(built.bin.list, [shown, bin.items.length, bin.unavailable, off], () => [
            ...(bin.unavailable.length ? [node('p', 'guard-error', 'Not readable now: ' + bin.unavailable.join(', '))] : []),
            ...(shown.length ? shown.map(binRow) : nothing(off ? 'No library keeps its originals yet.' : 'The recycle bin is empty.')),
            ...(bin.items.length > shown.length ? [node('small', '', 'And ' + (bin.items.length - shown.length).toLocaleString() + ' more')] : [])])
        built.empty.hidden = !bin.items.length

        const settings = health.settings
        if (built.healthForm.dataset.touched !== 'yes') {
            built.chosen.replaceChildren(built.chosen.firstChild, ...health.libraries.map(library => {
                const box = checkbox(library.name)
                box.input.value = library.id
                box.input.checked = settings.libraries.includes(library.id)
                return box.label
            }), ...(health.libraries.length ? [] : [node('small', '', 'No libraries yet.')]))
            built.mode.value = settings.mode
            built.days.value = settings.days
            built.sums.checked = settings.sums
        }
        built.health.count.textContent = health.damaged.length || ''
        const checked = health.libraries.filter(library => library.checked)
        redraw(built.health.list, [health.damaged, health.current, health.problem, checked], () => [
            ...(health.current ? [node('p', 'guard-now', 'Checking ' + health.current)] : []),
            ...(health.problem ? [node('p', 'guard-error', health.problem)] : []),
            ...checked.map(library => node('small', '', library.name + ': ' + many(library.checked, 'file') + ' checked, '
                + (library.damaged ? library.damaged.toLocaleString() + ' damaged' : 'none damaged') + ', last ' + when(library.last))),
            ...health.damaged.map(damagedRow)])

        const rules = guards.settings
        if (built.rulesForm.dataset.touched !== 'yes') {
            built.space.checked = rules.space
            built.minimum.value = rules.minimumGb
            built.watching.checked = rules.watching
            built.resume.value = rules.resumeMinutes
            built.load.checked = rules.load
            built.maximumLoad.value = rules.maximumLoad
            built.heat.checked = rules.heat
            built.maximumHeat.value = rules.maximumHeat
            built.download.value = rules.downloadLimit
            built.upload.value = rules.uploadLimit
        }
        redraw(built.rules.list, [guards.holds, guards.problems, guards.servers], () => [
            ...guards.holds.map(hold => consoleShell.line(row(hold.kind + hold.library, hold.library || 'All libraries', [hold.reason]), ['New files wait', 'busy'])),
            ...guards.problems.map(problem => node('p', 'guard-error', problem)),
            ...(guards.servers.length ? [node('small', '', 'Connected: ' + guards.servers.join(', '))]
                : [node('small', '', 'Add a media server under Media connections to pause while somebody watches.')])])
    }

    function dialog(title, className = '') {
        const created = node('dialog', className), heading = node('h2', '', title)
        heading.id = 'guardDialogTitle'
        created.setAttribute('aria-labelledby', heading.id)
        created.append(heading)
        created.onclose = () => created.remove()
        document.body.append(created)
        return created
    }

    function showLog(entry) {
        const shown = dialog('Log of the trial on ' + entry.name, 'job-viewer')
        shown.append(node('pre', '', entry.log.map(([stamp, text]) => (stamp ? stamp + '  ' : '') + text.trimEnd()).join('\n') || 'The log is empty.'),
            consoleShell.foot(button('Close', () => shown.close())))
        shown.showModal()
    }

    function compare(entry) {
        const shown = dialog('Compare ' + entry.name, 'guard-compare')
        const about = file => [['Video', file.video && [file.video, file.width && file.width + ' × ' + file.height].filter(Boolean).join(', ')],
            ['Sound', file.audio?.join(', ')], ['Subtitle tracks', file.subtitles],
            ['Length', file.seconds && [file.seconds / 3600, file.seconds / 60 % 60, file.seconds % 60].map(value => String(Math.floor(value)).padStart(2, '0')).join(':')]]
        const before = [['Size', size(entry.before)], ...about(entry.original || {})]
        const after = [['Size', size(entry.after) + (change(entry.before, entry.after) && ' (' + change(entry.before, entry.after) + ')')], ...about(entry.result || {})]
        const head = node('tr', '', ...['', 'Original', 'Result'].map(text => { const cell = node('th', '', text); cell.scope = 'col'; return cell }))
        const rows = before.map(([name, value], index) => [name, value, after[index][1]]).filter(([, one, two]) => one || two)
            .map(([name, one, two]) => { const label = node('th', '', name); label.scope = 'row'; return node('tr', '', label, node('td', '', String(one || 'None')), node('td', '', String(two || 'None'))) })
        shown.append(node('table', '', node('thead', '', head), node('tbody', '', ...rows)))
        const address = side => '/rehearsal/' + entry.id + '/' + side
        if (picture(entry.original) && picture(entry.result)) {
            const pictures = ['input', 'output'].map(side => {
                const image = node('img')
                image.alt = side === 'input' ? 'A picture from the original' : 'The same moment in the result'
                image.onerror = () => { note.textContent = 'This moment could not be shown.' }
                return {side, image, figure: node('figure', '', image, node('figcaption', '', side === 'input' ? 'Original' : 'Result'))}
            })
            const note = node('p', 'guard-error')
            note.setAttribute('role', 'status')
            const moment = node('input')
            Object.assign(moment, {type: 'range', min: 0, max: 100, value: 40})
            moment.onchange = () => {
                note.textContent = ''
                for (const {side, image} of pictures) image.src = address(side) + '?frame=' + moment.value / 100
            }
            moment.onchange()
            shown.append(node('div', 'guard-pictures', ...pictures.map(({figure}) => figure)), field('Moment in the video', moment), note)
        }
        const link = (text, side) => {
            const created = node('a', 'button', text)
            created.href = address(side)
            return created
        }
        shown.append(consoleShell.foot(button('Close', () => shown.close()), null, link('Download original', 'input'), link('Download result', 'output')))
        shown.showModal()
    }

    window.renderSafeguards = async data => {
        if (data.role !== 'admin' || document.getElementById('safeguards').hidden) return
        built ??= build()
        // Work in progress is followed closely; the rest of the page changes slowly.
        const busy = state?.trials.some(entry => ['preparing', 'queued', 'running'].includes(entry.state)) || state?.waiting.some(entry => entry.state === 'approved')
        if (loading || Date.now() - readAt < (busy ? 1500 : 10000)) return
        loading = true
        try { await request(); if (built.failed) built.error.textContent = built.failed = '' }
        catch (failure) { built.error.textContent = built.failed = failure.message }
        finally { loading = false }
    }
})()
