"use strict"
// The guided way to add a library: where the files are, what to do with them, where the results go.
// Everything it saves can be changed later in the library's own form.
;(() => {
    const kindNames = {video: ['video', 'videos'], audio: ['music file', 'music files'], image: ['picture', 'pictures'],
        comic_book: ['comic', 'comics'], ebook: ['book', 'books']}
    const sourceKinds = {'video.input': 'video', 'audio.input': 'audio', 'image.input': 'image', 'book.input': 'ebook'}
    const node = (tag, className, ...kids) => {
        const created = document.createElement(tag)
        if (className) created.className = className
        created.append(...kids)
        return created
    }
    const button = (text, action, className = '') => {
        const created = node('button', className, text)
        created.type = 'button'
        created.onclick = action
        return created
    }
    const baseName = path => path.split(/[\\/]/).filter(Boolean).at(-1) || path

    async function ask(path = '') {
        const reply = await fetch('/library-setup' + (path ? '?' + new URLSearchParams({path}) : ''), {cache: 'no-store'})
        if (!reply.ok) throw await refusal(reply, 'Could not open the folder.')
        return reply.json()
    }

    function contents(folder) {
        const found = Object.entries(kindNames).filter(([kind]) => folder.counts[kind])
            .map(([kind, [one, many]]) => folder.counts[kind].toLocaleString() + ' ' + (folder.counts[kind] === 1 ? one : many))
        if (!found.length) return folder.partial ? 'No media found so far. This is a large folder, so only part of it was checked.' : 'No media files here yet. New ones are picked up when they arrive.'
        return (folder.partial ? 'At least ' : 'Found ') + found.join(', ') + ', subfolders included.'
    }

    // A folder browser. `state.folder` is the open folder, and `changed` runs whenever it changes.
    function folderBrowser(places, changed) {
        const state = {folder: null}
        const address = node('input')
        address.type = 'text'
        address.spellcheck = false
        address.placeholder = '/media/Movies'
        const label = node('label', '', 'Folder', address)
        const shortcuts = node('div', 'setup-places')
        const list = node('ul', 'setup-folders')
        list.setAttribute('aria-label', 'Subfolders')
        const summary = node('p', 'setup-found')
        summary.setAttribute('role', 'status')
        const error = node('p', 'setup-error')
        error.setAttribute('role', 'alert')
        let turn = 0, awaited = ''

        async function open(path) {
            const now = ++turn
            awaited = path
            state.folder = null
            changed()
            error.textContent = ''
            summary.textContent = 'Looking in ' + path + '…'
            try {
                const folder = await ask(path)
                if (now !== turn) return
                state.folder = folder
                address.value = folder.path
                draw()
            } catch (failure) {
                if (now !== turn) return
                state.folder = null
                summary.textContent = ''
                error.textContent = failure.message
                list.replaceChildren()
            }
            changed()
        }
        function draw() {
            const {folder} = state
            const rows = folder.folders.map(entry => button(entry.name, () => open(entry.path)))
            if (folder.parent) rows.unshift(button('↑ Up one folder', () => open(folder.parent), 'setup-up'))
            list.replaceChildren(...rows.map(row => node('li', '', row)))
            summary.textContent = folder.selectable ? contents(folder) : 'Open one of the folders above.'
            for (const place of shortcuts.children) place.setAttribute('aria-pressed', String(place.dataset.path === folder.path))
        }
        shortcuts.append(...places.map(path => {
            const place = button(path, () => open(path))
            place.dataset.path = path
            return place
        }))
        const typed = () => address.value.trim() && address.value.trim() !== (state.folder?.path ?? awaited) && open(address.value.trim())
        address.onchange = typed
        address.onkeydown = event => {
            if (event.key !== 'Enter') return
            event.preventDefault()
            typed()
        }
        const create = button('New folder', async () => {
            const name = prompter.querySelector('input').value.trim()
            if (prompter.hidden) { prompter.hidden = false; prompter.querySelector('input').focus(); return }
            if (!name || !state.folder) return
            error.textContent = ''
            const reply = await fetch('/libraries', {method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({action: 'new-folder', parent: state.folder.path, name})})
            if (!reply.ok) { error.textContent = (await refusal(reply)).message; return }
            prompter.hidden = true
            prompter.querySelector('input').value = ''
            open((await reply.json()).path)
        })
        const newName = node('input')
        newName.type = 'text'
        newName.maxLength = 200
        newName.onkeydown = event => { if (event.key === 'Enter') { event.preventDefault(); create.click() } }
        const prompter = node('label', 'setup-new', 'Name of the new folder', newName)
        prompter.hidden = true
        const host = node('div', 'setup-browser', shortcuts, label, list, summary, error, node('div', 'setup-create', prompter, create))
        return {host, open, state, create}
    }

    // Choose one folder in a dialog of its own. Resolves to its path, or to '' when the person cancels.
    async function pickFolder(title, start = '') {
        const {places} = await ask()
        return new Promise(resolve => {
            const dialog = node('dialog', 'setup-dialog')
            const choose = button('Use this folder', () => { picked = browser.state.folder.path; dialog.close() }, 'hot')
            const browser = folderBrowser(places, () => { choose.disabled = !browser.state.folder?.selectable })
            let picked = ''
            choose.disabled = true
            const heading = node('h2', '', title)
            heading.id = 'setupPickTitle'
            dialog.setAttribute('aria-labelledby', heading.id)
            dialog.append(heading, browser.host, node('footer', 'setup-actions', button('Cancel', () => dialog.close()), choose))
            dialog.onclose = () => { dialog.remove(); resolve(picked) }
            document.body.append(dialog)
            dialog.showModal()
            if (start || places[0]) browser.open(start || places[0])
        })
    }

    function option(group, value, title, text, checked, extra) {
        const input = node('input')
        input.type = 'radio'
        input.name = group
        input.value = value
        input.checked = checked
        const card = node('label', 'setup-option', input, node('span', '', node('strong', '', title), node('small', '', text)))
        if (extra) card.querySelector('span').append(extra)
        return card
    }

    async function openWizard() {
        const {goals, places} = await ask()
        const data = deskAccess
        const own = [...(data.queueFlows || data.flows || [])].filter(flow => !flow.compatibilityError && !flow.steps?.nativeDraft
            && !flow.fileDrop && !['drop', 'module'].includes(flow.steps?.blueprint?.kind))
        const plan = {goal: '', flow: '', fileType: 'any', output: 'new_location', destination: null, name: '', named: false}
        const dialog = node('dialog', 'setup-dialog')
        const form = node('form')
        const progress = node('ol', 'setup-steps')
        const heading = node('h2')
        heading.id = 'setupTitle'
        heading.tabIndex = -1
        const body = node('div', 'setup-body')
        const error = node('p', 'setup-error')
        error.setAttribute('role', 'alert')
        const back = button('Back', () => show(at - 1))
        const next = node('button', 'hot')
        const titles = ['Where are your files?', 'What should happen to them?', 'Where should the results go?']
        let at = 0
        const browser = folderBrowser(places, () => update())

        function kindOrder(folder) {
            return Object.keys(kindNames).sort((a, b) => (folder.counts[b] || 0) - (folder.counts[a] || 0))
        }
        function choiceName() {
            return plan.goal ? goals.find(goal => goal.key === plan.goal).blueprint
                : own.find(flow => String(flow.id) === plan.flow)?.name || ''
        }
        function update() {
            const folder = browser.state.folder
            next.disabled = at === 0 ? !folder?.selectable
                : at === 1 ? !plan.goal && !plan.flow
                : !plan.name.trim() || plan.output === 'new_location' && !plan.destination
        }

        function goalStep() {
            const folder = browser.state.folder
            const order = kindOrder(folder)
            const sorted = goals.toSorted((a, b) => order.indexOf(a.file_type) - order.indexOf(b.file_type))
            const here = sorted.filter(goal => folder.counts[goal.file_type])
            const rest = sorted.filter(goal => !folder.counts[goal.file_type])
            if (!plan.goal && !plan.flow && here.length) plan.goal = here[0].key
            const card = goal => option('goal', goal.key, goal.title, goal.text, plan.goal === goal.key)
            const cards = list => node('div', 'setup-options', ...list.map(card))
            const parts = []
            if (here.length) parts.push(node('p', 'setup-hint', contents(folder)), cards(here))
            if (rest.length && here.length) {
                const more = node('details', '', node('summary', '', 'For other kinds of files'), cards(rest))
                more.open = rest.some(goal => goal.key === plan.goal)
                parts.push(more)
            } else if (rest.length) parts.push(cards(rest))
            if (own.length) {
                const pick = node('select')
                pick.setAttribute('aria-label', 'One of my blueprints')
                pick.append(new Option('Choose a blueprint', ''), ...own.map(flow => consoleLanguage.named(new Option(flow.name, flow.id))))
                pick.value = plan.flow
                const kinds = node('select')
                kinds.setAttribute('aria-label', 'Which files')
                kinds.append(new Option('Every file', 'any'), ...Object.entries(kindNames).map(([kind, [, many]]) => new Option('Only ' + many, kind)))
                kinds.value = plan.fileType
                const mine = option('goal', 'own', 'Use one of my blueprints', 'For steps you drew yourself, or changed.', Boolean(plan.flow),
                    node('span', 'setup-own', pick, kinds))
                pick.onchange = () => {
                    mine.querySelector('input').checked = true
                    plan.goal = ''
                    plan.flow = pick.value
                    const steps = own.find(flow => String(flow.id) === pick.value)?.steps?.blueprint?.steps || []
                    plan.fileType = kinds.value = steps.map(step => sourceKinds[step.element]).find(Boolean) || 'any'
                    update()
                }
                kinds.onchange = () => { plan.fileType = kinds.value }
                parts.push(node('div', 'setup-options', mine))
            }
            body.replaceChildren(...parts)
            body.onchange = event => {
                if (event.target.name !== 'goal') return
                plan.goal = event.target.value === 'own' ? '' : event.target.value
                plan.flow = plan.goal ? '' : body.querySelector('.setup-own select').value
                update()
            }
        }

        function outputStep() {
            const folder = browser.state.folder
            if (!plan.named) plan.name = baseName(folder.path)
            const where = node('span', 'setup-destination')
            const warning = node('p', 'setup-warning')
            const describe = () => {
                where.replaceChildren(node('span', '', plan.destination ? plan.destination.path : 'No folder chosen yet'),
                    button(plan.destination ? 'Change folder' : 'Choose folder', async () => {
                        try {
                            const path = await pickFolder('Where should finished files go?', plan.destination?.path || folder.path)
                            if (!path) return
                            if (path === folder.path || folder.path.startsWith(path.replace(/[\\/]$/, '') + (path.includes('\\') ? '\\' : '/'))) {
                                throw Error('Choose a folder that does not contain the watched one. A new folder next to it works well.')
                            }
                            plan.destination = await ask(path)
                            plan.output = 'new_location'
                            body.querySelector('[value=new_location]').checked = true
                            error.textContent = ''
                            describe()
                        } catch (failure) { error.textContent = failure.message }
                        update()
                    }))
                const target = plan.output === 'replace' ? folder : plan.output === 'new_location' ? plan.destination : null
                warning.textContent = target && !target.writable
                    ? 'Noctiflux may read ' + target.path + ' but not write to it, so results cannot be saved there. In Docker, map the folder with write access and set PUID and PGID to the account that owns it.' : ''
            }
            describe()
            const name = node('input')
            name.maxLength = 200
            name.required = true
            name.value = plan.name
            name.oninput = () => { plan.name = name.value; plan.named = true; update() }
            const parts = [node('div', 'setup-options',
                option('output', 'new_location', 'Save them in another folder', 'Your originals stay as they are. The safest way to start.', plan.output === 'new_location', where),
                option('output', 'replace', 'Replace the originals', 'Each finished file takes the place of its original, which is then gone.', plan.output === 'replace'),
                option('output', 'existing', 'Keep them in Noctiflux', 'Your originals stay as they are. Download results from the queue.', plan.output === 'existing')),
                warning, node('label', '', 'Name this library', name)]
            if (plan.flow) parts.push(node('p', 'setup-hint', 'Results are saved by the blueprint\'s Deliver to Library step. A blueprint without that step decides for itself.'))
            parts.push(node('p', 'setup-hint', 'Files in ' + folder.path + ' go through “' + choiceName() + '” as soon as the library is created, and so do new ones when they arrive.'))
            body.replaceChildren(...parts)
            body.onchange = event => {
                if (event.target.name !== 'output') return
                plan.output = event.target.value
                describe()
                update()
            }
        }

        function show(step) {
            at = step
            error.textContent = ''
            heading.textContent = titles[at]
            progress.replaceChildren(...['Folder', 'Blueprint', 'Results'].map((title, index) => {
                const mark = node('li', index < at ? 'done' : '', title)
                if (index === at) mark.setAttribute('aria-current', 'step')
                return mark
            }))
            back.hidden = at === 0
            next.textContent = at === 2 ? 'Create library' : 'Next'
            if (at === 0) {
                const help = node('details', '', node('summary', '', 'I cannot find my folder'),
                    node('p', 'setup-hint', 'These are the folders the server can see. When Noctiflux runs in Docker or Unraid, a folder only shows up after you map it into the container, for example your media share to /media.'))
                body.replaceChildren(browser.host, help)
                body.onchange = null
            } else if (at === 1) goalStep()
            else outputStep()
            body.scrollTop = 0
            update()
            heading.focus({preventScroll: true})
        }

        form.onsubmit = async event => {
            event.preventDefault()
            if (next.disabled) return
            if (at < 2) return show(at + 1)
            next.disabled = true
            error.textContent = ''
            const goal = goals.find(entry => entry.key === plan.goal)
            const library = {name: plan.name.trim(), path: browser.state.folder.path, processor: 'flow',
                ...(goal ? {goal: goal.key} : {flow: Number(plan.flow)}), file_type: goal ? goal.file_type : plan.fileType,
                input_type: 'file', output_mode: plan.output, destination: plan.output === 'new_location' ? plan.destination.path : '',
                completion: 'keep', unprocessed: 'leave', collision: 'skip', preserve_path: true,
                filter_syntax: {include: 'simple', exclude: 'simple'}, enabled: true}
            try {
                const reply = await fetch('/libraries', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(library)})
                if (!reply.ok) throw await refusal(reply, 'Could not create the library')
                dialog.close()
                if (document.querySelector('#rail nav a[href="#dashboard"]')) location.hash = 'dashboard'
                await refresh().catch(() => {})
            } catch (failure) {
                error.textContent = failure.message
                next.disabled = false
            }
        }
        dialog.setAttribute('aria-labelledby', heading.id)
        form.append(progress, heading, body, error, node('footer', 'setup-actions', button('Cancel', () => dialog.close()), back, next))
        dialog.append(form)
        dialog.onclose = () => dialog.remove()
        document.body.append(dialog)
        dialog.showModal()
        show(0)
        if (places[0]) browser.open(places[0])
    }

    window.librarySetup = {open: openWizard, pickFolder,
        allowed: data => consoleArea(data, 'Libraries') && data.role !== 'viewer'}
})()
