async function editDockerMods() {
    const dialog = document.createElement('dialog')
    const listing = make('div', '')
    const ops = make('div', '')
    ops.style.cssText = 'display:flex;flex-wrap:wrap;gap:8px'
    const feedback = make('p', '')
    feedback.setAttribute('role', 'status')
    const startup = document.createElement('input')
    startup.type = 'checkbox'
    const startupLabel = make('label', 'Apply enabled mods at server startup')
    startupLabel.prepend(startup)
    const target = make('p', '')
    const importer = document.createElement('input')
    importer.type = 'file'
    importer.accept = '.sh'
    importer.hidden = true
    importer.setAttribute('aria-label', 'Docker Mod script')
    let busy = false

    async function refreshMods() {
        const response = await fetch('/docker-mods', {cache:'no-store'})
        if (!response.ok) throw Error('Could not load Docker Mods')
        const data = await response.json()
        startup.checked = data.onServer
        target.textContent = data.container
            ? 'Enabled scripts run inside this container before processing.'
            : 'Enabled scripts run on configured Noctiflux containers.'
        listing.replaceChildren()
        if (!data.mods.length) listing.append(make('p', 'No Docker Mods saved.'))
        data.mods.forEach((mod, index) => {
            const row = item(mod.name, mod.enabled ? 'Enabled' : 'Disabled')
            const edit = actionButton('Edit', () => editMod(mod))
            const up = actionButton('Move up', () => run({action:'move', uids:[mod.uid], up:true}))
            const down = actionButton('Move down', () => run({action:'move', uids:[mod.uid], up:false}))
            up.disabled = index === 0
            down.disabled = index === data.mods.length - 1
            const exported = make('a', 'Export .sh')
            exported.href = '/docker-mod-export/' + encodeURIComponent(mod.uid)
            const remove = actionButton('Delete', () => {
                if (confirm('Delete Docker Mod ' + mod.name + '?')) run({action:'delete', uids:[mod.uid]})
            })
            row.append(edit, up, down, exported, remove)
            listing.append(row)
        })
    }

    async function run(body, done, errorTarget = feedback) {
        if (busy) return
        busy = true
        errorTarget.textContent = ''
        try {
            await post('/docker-mods', body)
            if (done) done()
            await refreshMods()
        } catch (error) {
            errorTarget.textContent = error.message
            if (errorTarget !== feedback && !errorTarget.isConnected) feedback.textContent = error.message
        } finally {
            busy = false
        }
    }

    function editMod(mod = {}) {
        const editor = document.createElement('dialog')
        const form = document.createElement('form')
        const alert = make('p', '')
        alert.setAttribute('role', 'alert')
        const name = document.createElement('input')
        name.required = true
        name.maxLength = 200
        const author = document.createElement('input')
        const description = document.createElement('textarea')
        const help = document.createElement('textarea')
        const code = document.createElement('textarea')
        code.required = true
        code.rows = 10
        code.spellcheck = false
        const enabled = document.createElement('input')
        enabled.type = 'checkbox'
        const fields = {name, author, description, help, code}
        for (const [key, control] of Object.entries(fields)) {
            control.value = mod[key] ?? ''
            const label = make('label', key === 'code' ? 'Shell script' : key[0].toUpperCase() + key.slice(1))
            label.append(control)
            form.append(label)
        }
        enabled.checked = !!mod.enabled
        const enabledLabel = make('label', 'Enabled')
        enabledLabel.prepend(enabled)
        const submit = make('button', 'Save')
        const cancel = actionButton('Cancel', () => editor.close())
        cancel.type = 'button'
        form.append(enabledLabel, alert, cancel, submit)
        form.onsubmit = event => {
            event.preventDefault()
            const inputs = Object.fromEntries(Object.entries(fields).map(([key,control]) => [key,control.value]))
            return run({action:'save', ...mod, ...inputs, enabled:enabled.checked}, () => editor.close(), alert)
        }
        editor.append(make('h2', mod.uid ? 'Edit Docker Mod' : 'New Docker Mod'), form)
        editor.onclose = () => editor.remove()
        document.body.append(editor)
        editor.showModal()
    }

    importer.onchange = async () => {
        const file = importer.files[0]
        if (file) {
            try {
                await run({action:'import', filename:file.name, code:await file.text()})
            } catch (error) {
                feedback.textContent = error.message
            }
        }
        importer.value = ''
    }
    startup.onchange = async () => {
        startup.disabled = true
        await run({action:'settings', enabled:startup.checked})
        startup.disabled = false
    }
    ops.append(actionButton('New mod', () => editMod()), actionButton('Import .sh', () => importer.click()),
               actionButton('Close', () => dialog.close()))
    dialog.append(make('h2', 'Docker Mods'), target, startupLabel, ops, importer, feedback, listing)
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
    try { await refreshMods() }
    catch (error) { feedback.textContent = error.message }
}
