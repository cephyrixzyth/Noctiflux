// The Storage page: connections to S3, SFTP, FTP, WebDAV, Dropbox, Google Drive and mailboxes, and the folders on them that are fetched.
(() => {
    const {node, button, many, when, field, numberInput, checkbox, part} = window.pageKit
    const kinds = {s3: 'S3', sftp: 'SFTP', ftp: 'FTP', webdav: 'WebDAV', dropbox: 'Dropbox', gdrive: 'Google Drive', mail: 'Mailbox'}
    // Label and hint per field. Fields missing from a kind are hidden for it.
    const fields = {
        s3: {address: ['Address', 'https://s3.eu-central-1.amazonaws.com'], bucket: ['Bucket', ''], region: ['Region (empty: us-east-1)', 'eu-central-1'],
            folder: ['Folder in the bucket (optional)', ''], user: ['Access key', ''], secret: ['Secret key', '']},
        sftp: {address: ['Server, with :port if it is not 22', 'nas.local'], folder: ['Folder (a leading / counts from the top)', ''], user: ['Username', ''],
            secret: ['Password', ''], private_key: ['Private key instead of a password (optional)', ''], passphrase: ['Passphrase of the key (optional)', '']},
        ftp: {address: ['Server, starting with ftp:// if it cannot encrypt', 'nas.local'], folder: ['Folder (a leading / counts from the top)', ''], user: ['Username (empty: anonymous)', ''],
            secret: ['Password', '']},
        webdav: {address: ['Address', 'https://cloud.example/dav'], folder: ['Folder (optional)', ''], user: ['Username (optional)', ''], secret: ['Password', '']},
        dropbox: {user: ['App key', ''], secret: ['App secret', ''], code: ['Code from Dropbox', ''], folder: ['Folder (optional)', '']},
        gdrive: {user: ['Client ID', '….apps.googleusercontent.com'], secret: ['Client secret', ''], code: ['Address of the page after you allowed access', 'http://127.0.0.1/?code=…'],
            folder: ['Folder (optional)', '']},
        mail: {address: ['Mail server (IMAP), with :port if it is not 993', 'imap.example.com'], user: ['Username', 'scans@example.com'], secret: ['Password or app password', ''],
            folder: ['Mail folder (empty: the inbox)', 'Invoices'], sender: ['Only mail from (optional)', 'anna@example.com, example.org']},
    }
    // Where access is allowed in the browser, and what to do there.
    const allow = {
        dropbox: {address: key => 'https://www.dropbox.com/oauth2/authorize?' + new URLSearchParams({client_id: key, response_type: 'code', token_access_type: 'offline'}),
            text: 'Create an app in the Dropbox App Console, allow it to read and write files and their details under Permissions, and enter its key and secret. Then open the link, allow access and copy the code.'},
        gdrive: {address: key => 'https://accounts.google.com/o/oauth2/v2/auth?' + new URLSearchParams({client_id: key, response_type: 'code', redirect_uri: 'http://127.0.0.1',
            scope: 'https://www.googleapis.com/auth/drive', access_type: 'offline', prompt: 'consent'}),
            text: 'Create an OAuth client of the kind Desktop app in the Google Cloud Console, turn on the Google Drive API and publish the app, because Google ends the access of an app in testing after a week. Then open the link and allow access. The page that follows cannot be shown. Copy its address.'},
    }
    const required = {s3: ['address', 'bucket', 'user'], sftp: ['address', 'user'], ftp: ['address'], webdav: ['address'], dropbox: ['user', 'secret'], gdrive: ['user', 'secret'], mail: ['address', 'user', 'secret']}
    let state = null, built = null, loading = false, readAt = 0

    async function request(body) {
        const response = await fetch('/storage', body ? {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body)} : {cache: 'no-store'})
        if (!response.ok) throw await refusal(response, 'Could not read the storage connections')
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
        const host = document.getElementById('storage')
        const error = node('p', 'guard-error')
        error.setAttribute('role', 'alert')
        const connections = part('Connections', 'Places that blueprints can send files to with the Upload to Storage element, and that files can be fetched from.',
            button('Add connection', () => editConnection(), 'hot'))
        const add = button('Add folder', () => editPull())
        const pulls = part('Fetched folders',
            'New files in these folders are downloaded to a folder on this server. Point a library at that folder to process them. A file that is already there is never replaced.', add)
        host.append(error, connections.section, pulls.section)
        return {error, connections, pulls, add}
    }

    function row(key, title, details, ...actions) {
        const created = node('div', 'item', node('strong', '', title), ...details.filter(Boolean).map(text => node('small', '', text)), ...actions)
        created.dataset.row = key
        return created
    }

    function connectionRow(entry) {
        const remove = button('Remove', () => void act(remove, {action: 'remove-connection', name: entry.name},
            'Remove the connection ' + entry.name + '? Blueprints that use it will fail.'))
        return consoleShell.line(row(entry.name, entry.name, [[entry.address, entry.bucket, entry.kind === 'mail' && entry.user, entry.folder].filter(Boolean).join(' · ')],
            button('Edit', () => editConnection(entry)), remove), [kinds[entry.kind], ''])
    }

    function pullRow(entry) {
        const result = entry.state, lines = [entry.folder]
        if (entry.running) lines.push(entry.current ? 'Downloading ' + entry.current : 'Looking for new files')
        else if (result.checked) lines.push([many(result.fetched || 0, 'file') + ' fetched', result.waiting && many(result.waiting, 'file') + ' may still be uploading',
            'checked ' + when(result.checked)].filter(Boolean).join(' · '))
        if (result.error) lines.push(result.error)
        if (result.skipped) lines.push('Not fetched, because a file with that name is already here: ' + result.example
            + (result.skipped > 1 ? ' and ' + many(result.skipped - 1, 'other') : ''))
        const now = button('Check now', () => void act(now, {action: 'run-pull', id: entry.id}))
        now.disabled = !entry.enabled || entry.running
        const remove = button('Remove', () => void act(remove, {action: 'remove-pull', id: entry.id},
            'Stop fetching this folder? Files that are already here stay.'))
        return consoleShell.line(row(entry.id, entry.connection + ': ' + (entry.remote || 'the whole folder'), lines, now, button('Edit', () => editPull(entry)), remove),
            !entry.enabled ? ['Disabled', ''] : result.error ? ['Needs attention', 'bad'] : entry.running ? ['Fetching', 'busy'] : ['Enabled', 'good'])
    }

    function draw() {
        if (!built || !state) return
        const {connections, pulls} = state
        redraw(built.connections.list, connections, () => connections.length ? connections.map(connectionRow) : [node('small', '', 'No connections yet.')])
        redraw(built.pulls.list, [pulls, connections.length], () => pulls.length ? pulls.map(pullRow)
            : [node('small', '', connections.length ? 'No folders yet.' : 'Add a connection first.')])
        built.add.disabled = !connections.length
    }

    // A form in a dialog that closes once the server has accepted it.
    function edit(title, submit, ...content) {
        const shown = node('dialog', 'storage-dialog'), heading = node('h2', '', title), error = node('p', 'guard-error')
        heading.id = 'storageDialogTitle'
        shown.setAttribute('aria-labelledby', heading.id)
        error.setAttribute('role', 'alert')
        const save = node('button', 'hot', 'Save')
        const form = node('form', '', heading, ...content, error, consoleShell.foot(button('Cancel', () => shown.close()), save))
        form.onsubmit = async event => {
            event.preventDefault()
            save.disabled = true
            save.textContent = 'Checking…'
            error.textContent = ''
            try {
                await submit()
                shown.close()
            } catch (failure) { error.textContent = failure.message }
            finally { save.disabled = false; save.textContent = 'Save' }
        }
        shown.append(form)
        shown.onclose = () => shown.remove()
        document.body.append(shown)
        shown.showModal()
    }

    window.pageKit.edit = edit

    function editConnection(entry) {
        const name = node('input'), kind = node('select')
        Object.assign(name, {required: true, maxLength: 80, value: entry?.name || '', readOnly: Boolean(entry)})
        kind.append(...Object.entries(kinds).map(([value, text]) => new Option(text, value)))
        kind.value = entry?.kind || 's3'
        kind.disabled = Boolean(entry)
        const inputs = {}, labels = {}
        for (const key of ['address', 'bucket', 'region', 'user', 'secret', 'code', 'folder', 'sender', 'private_key', 'passphrase']) {
            const input = inputs[key] = node(key === 'private_key' ? 'textarea' : 'input')
            if (key === 'secret' || key === 'passphrase') input.type = 'password'
            input.autocomplete = key === 'secret' || key === 'passphrase' ? 'new-password' : 'off'
            input.spellcheck = false
            input.value = entry?.[key] || ''
            labels[key] = node('label', '', document.createTextNode(''), input)
        }
        const link = Object.assign(node('a', '', 'Allow access'), {target: '_blank', rel: 'noopener'}), guide = node('small', '', ''), access = node('div', '', guide, link)
        inputs.user.oninput = () => {
            const ready = allow[kind.value] && inputs.user.value.trim()
            link.hidden = !ready
            if (ready) link.href = allow[kind.value].address(ready)
        }
        kind.onchange = () => {
            access.hidden = !allow[kind.value]
            guide.textContent = allow[kind.value]?.text || ''
            inputs.user.oninput()
            for (const [key, label] of Object.entries(labels)) {
                const known = fields[kind.value][key]
                label.hidden = !known
                inputs[key].required = required[kind.value].includes(key) && !entry?.stored.includes(key) || key === 'code' && Boolean(known) && !entry
                if (!known) continue
                label.firstChild.data = known[0]
                inputs[key].placeholder = entry?.stored.includes(key === 'code' ? 'token' : key) ? key === 'code' ? 'Allowed. Needed only to allow it again.' : 'Saved. Leave empty to keep it.' : known[1]
            }
        }
        kind.onchange()
        edit(entry ? 'Edit ' + entry.name : 'Add connection', () => request({action: 'save-connection', existing: Boolean(entry), name: name.value, kind: kind.value,
            ...Object.fromEntries(Object.keys(fields[kind.value]).map(key => [key, inputs[key].value]))}),
        field('Name, as blueprints will use it', name), field('Kind of storage', kind), ...Object.entries(labels).flatMap(([key, label]) => key === 'code' ? [access, label] : [label]),
        node('small', '', 'The connection is tried before it is saved. Passwords and keys are stored encrypted.'))
    }

    function editPull(entry) {
        const from = node('select'), remote = node('input'), folder = node('input'), minutes = numberInput(1, 10080)
        from.append(...state.connections.map(connection => consoleLanguage.named(new Option(connection.name, connection.name))))
        if (entry) from.value = entry.connection
        remote.value = entry?.remote || ''
        Object.assign(folder, {required: true, placeholder: '/path/to/a/folder', value: entry?.folder || ''})
        minutes.value = entry?.minutes || 15
        const remove = checkbox('Delete each file from the storage after it was downloaded'), enabled = checkbox('Fetch new files')
        remove.input.checked = entry?.remove || false
        enabled.input.checked = entry?.enabled ?? true
        edit(entry ? 'Edit fetched folder' : 'Add fetched folder', () => request({action: 'save-pull', id: entry?.id ?? null, connection: from.value, remote: remote.value,
            folder: folder.value, minutes: Number(minutes.value), remove: remove.input.checked, enabled: enabled.input.checked}),
        field('Connection', from), field('Folder on the storage (empty: everything in the connection)', remote), field('Folder on this server', folder),
        field('Look for new files every how many minutes', minutes), remove.label, enabled.label)
    }

    window.renderStorage = async data => {
        if (data.role !== 'admin' || document.getElementById('storage').hidden) return
        built ??= build()
        const busy = state?.pulls.some(entry => entry.running)
        if (loading || Date.now() - readAt < (busy ? 1500 : 5000)) return
        loading = true
        try { await request(); if (built.failed) built.error.textContent = built.failed = '' }
        catch (failure) { built.error.textContent = built.failed = failure.message }
        finally { loading = false }
    }
})()
