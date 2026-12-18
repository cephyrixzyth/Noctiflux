async function editMaintenance() {
    const dialog = document.createElement('dialog')
    const version = make('p', '')
    const release = make('p', '')
    const channelControl = make('label', 'Update channel')
    const channel = document.createElement('select')
    for (const [value, label] of [['stable', 'Stable'], ['latest', 'Latest']]) {
        const option = make('option', label)
        option.value = value
        channel.append(option)
    }
    channel.disabled = true
    channelControl.append(channel)
    const workerPackage = make('p', '')
    const workerControl = make('label','Automatically update Hellfiles workers')
    const workerEnabled = document.createElement('input')
    workerEnabled.type = 'checkbox'
    workerEnabled.disabled = true
    workerControl.append(workerEnabled)
    const originalPackage = make('p', '')
    const originalControl = make('label','Automatically update Hellfiles agents')
    const originalEnabled = document.createElement('input')
    originalEnabled.type = 'checkbox'
    originalControl.append(originalEnabled)
    originalControl.hidden = originalPackage.hidden = true
    const installServer = actionButton('Install signed update', requestInstall)
    const serverControl = make('label','Automatically install server updates')
    const serverEnabled = document.createElement('input')
    serverEnabled.type = 'checkbox'
    serverControl.append(serverEnabled)
    serverControl.hidden = installServer.hidden = true
    const status = make('p', '')
    status.setAttribute('role','status')
    const check = actionButton('Check for update', () => act('check'))
    const restart = actionButton('Restart server', () => act('restart'))
    const database = actionButton('Database connection', editDatabaseConnection)
    const close = actionButton('Close', () => dialog.close())
    let current, polling

    function display(data) {
        current = data
        version.textContent = 'Installed version ' + data.version
        channel.value = data.serverUpdates.channel
        channel.disabled = data.restartPending
        release.textContent = data.channelConfigured
            ? data.updateAvailable ? 'Update available · ' + data.latestVersion : 'No newer release found'
            : 'No release manifest configured'
        status.textContent = data.restartPending ? 'Waiting for active jobs before restarting.' : data.checkError || ''
        check.disabled = !data.channelConfigured || data.restartPending
        restart.disabled = data.restartPending
        showWorkerUpdates(data.workerUpdates)
        showOriginalAgentUpdates(data.originalAgentUpdates)
        showServerUpdates(data.serverUpdates)
    }

    function showWorkerUpdates(setting) {
        workerEnabled.checked = setting.enabled
        workerEnabled.disabled = current.restartPending
        workerPackage.textContent = setting.version ? 'Published worker package ' + setting.version : 'No worker package published'
    }

    workerEnabled.onchange = async () => {
        workerEnabled.disabled = true
        try {
            const response = await post('/system-maintenance',{action:'worker-updates',enabled:workerEnabled.checked})
            current.workerUpdates = await response.json()
            status.textContent = 'Worker update setting saved.'
        } catch (error) {
            status.textContent = error.message
        } finally {
            showWorkerUpdates(current.workerUpdates)
        }
    }

    function showOriginalAgentUpdates(setting) {
        originalControl.hidden = originalPackage.hidden = false
        originalEnabled.checked = setting.enabled
        originalEnabled.disabled = current.restartPending
        originalPackage.textContent = setting.error || (setting.version
            ? 'Published Hellfiles agent package ' + setting.version
            : 'No verified Hellfiles agent package available')
    }

    originalEnabled.onchange = async () => {
        originalEnabled.disabled = true
        try {
            const response = await post('/system-maintenance',{action:'original-agent-updates',enabled:originalEnabled.checked})
            current.originalAgentUpdates = await response.json()
            status.textContent = 'Hellfiles agent update setting saved.'
        } catch (error) {
            status.textContent = error.message
        } finally {
            showOriginalAgentUpdates(current.originalAgentUpdates)
        }
    }

    function showServerUpdates(setting) {
        serverControl.hidden = !setting.configured
        installServer.hidden = !setting.configured || !current.updateAvailable
        serverEnabled.checked = setting.enabled
        serverEnabled.disabled = current.restartPending
        installServer.disabled = current.restartPending || setting.phase === 'preparing'
        if (setting.error) status.textContent = setting.error
        if (setting.phase === 'preparing') status.textContent = 'Verifying the signed server release.'
    }

    channel.onchange = async () => {
        channel.disabled = check.disabled = installServer.disabled = serverEnabled.disabled = true
        try {
            const response = await post('/system-maintenance', {action:'update-channel', channel:channel.value})
            clearInterval(polling)
            display(await response.json())
            if (current.restartPending || (current.serverUpdates.enabled && current.updateAvailable)) {
                watchRestart(current.bootId, current.serverUpdates.enabled)
            }
        } catch (error) {
            display(await read().catch(() => current))
            status.textContent = error.message
        }
    }

    async function requestInstall() {
        installServer.disabled = true
        try {
            await post('/system-maintenance',{action:'install', channel:current.serverUpdates.channel})
            status.textContent = 'Verifying the signed server release.'
            watchRestart(current.bootId, true)
        } catch (error) {
            installServer.disabled = false
            status.textContent = error.message
        }
    }

    serverEnabled.onchange = async () => {
        serverEnabled.disabled = true
        try {
            const response = await post('/system-maintenance',{action:'server-updates',enabled:serverEnabled.checked})
            current.serverUpdates = await response.json()
            status.textContent = 'Server update setting saved.'
            if (current.serverUpdates.enabled && current.updateAvailable) watchRestart(current.bootId, true)
        } catch (error) {
            status.textContent = error.message
        } finally {
            showServerUpdates(current.serverUpdates)
        }
    }

    async function read() {
        const response = await fetch('/system-maintenance', {cache:'no-store'})
        if (!response.ok) throw Error('Could not read maintenance status.')
        return response.json()
    }

    function watchRestart(boot, installing=false) {
        clearInterval(polling)
        polling = setInterval(async () => {
            try {
                const data = await read()
                if (data.bootId !== boot) {
                    clearInterval(polling)
                    display(data)
                    status.textContent = installing ? 'Server updated to ' + data.version + '.' : 'Server restarted.'
                    await refresh()
                } else if (installing) {
                    display(data)
                    if (data.serverUpdates.error) clearInterval(polling)
                }
            } catch (_) {}
        }, 800)
    }

    async function act(action) {
        check.disabled = restart.disabled = true
        try {
            if (action === 'check') {
                const data = await (await post('/system-maintenance',{action})).json()
                display(data)
                if (data.serverUpdates.configured && data.updateAvailable && !data.checkError && !data.restartPending) {
                    await requestInstall()
                }
                return
            }
            const boot = current.bootId
            const response = await fetch('/system-maintenance',{method:'POST',headers:{'Content-Type':'application/json'},
                body:JSON.stringify({action})})
            if (!response.ok) throw Error('Could not request a restart.')
            status.textContent = 'Waiting for active jobs before restarting.'
            watchRestart(boot)
        } catch (error) {
            check.disabled = !current?.channelConfigured
            restart.disabled = false
            status.textContent = error.message
        }
    }

    check.disabled = restart.disabled = true
    dialog.append(make('h2','Server maintenance'),version,channelControl,release,serverControl,installServer,workerControl,workerPackage,
        originalControl,originalPackage,status,check,restart,database,close)
    dialog.onclose = () => { clearInterval(polling); dialog.remove() }
    document.body.append(dialog)
    dialog.showModal()
    try {
        display(await read())
        if (current.restartPending) watchRestart(current.bootId)
    }
    catch (error) { status.textContent = error.message }
}

async function editDatabaseConnection() {
    const endpoint = '/server-database-settings'
    const dialog = document.createElement('dialog')
    const current = make('p', '')
    const status = make('p', '')
    status.setAttribute('role', 'status')
    const providerControl = make('label', 'Provider')
    const provider = document.createElement('select')
    const providers = { sqlite: 'SQLite', mysql: 'MySQL or MariaDB', postgres: 'PostgreSQL' }
    for (const [value, name] of Object.entries(providers)) {
        const option = make('option', name)
        option.value = value
        provider.append(option)
    }
    providerControl.append(provider)
    const options = document.createElement('fieldset')
    options.append(make('legend', 'Connection settings'))
    const fields = {}
    for (const [key, label, type] of [
        ['host', 'Host', 'text'], ['port', 'Port', 'number'], ['name', 'Database', 'text'],
        ['user', 'User', 'text'], ['password', 'Password', 'password']
    ]) {
        const control = make('label', label)
        const input = document.createElement('input')
        input.type = type
        input.name = key
        if (key === 'port') {
            input.min = 1
            input.max = 65535
        }
        if (key === 'password') input.autocomplete = 'off'
        control.append(input)
        options.append(control)
        fields[key] = input
    }
    const backupControl = make('label', 'Skip backup on upgrade')
    const skipBackup = document.createElement('input')
    skipBackup.type = 'checkbox'
    backupControl.append(skipBackup)
    options.append(backupControl)
    const mergeControl = make('label', 'Merge current data into an existing database')
    const merge = document.createElement('input')
    merge.type = 'checkbox'
    mergeControl.append(merge)
    options.append(mergeControl)
    let state, poll

    function values() {
        const result = Object.fromEntries(Object.entries(fields).map(([key, field]) => [key, field.value]))
        result.port = result.port && Number(result.port)
        return { provider: provider.value, ...result }
    }

    function controls(busy = false) {
        provider.disabled = busy
        test.disabled = busy || provider.value === 'sqlite'
        skipBackup.disabled = busy
        merge.disabled = busy || !state?.switchAvailable
        apply.disabled = busy || !state?.switchAvailable || state.restartPending
            || (provider.value === 'sqlite' && state.provider === 'sqlite')
        saveBackup.hidden = !state || state.provider === 'sqlite' || provider.value !== state.provider
        saveBackup.disabled = busy || state?.restartPending
    }

    async function readStatus() {
        const response = await fetch(endpoint, { cache: 'no-store' })
        if (!response.ok) throw Error('Could not read the active database.')
        return response.json()
    }

    function display(data) {
        state = data
        current.textContent = 'Active provider is ' + providers[state.provider] + '.'
        skipBackup.checked = state.skipBackupOnUpgrade
        merge.checked = false
        provider.value = state.provider
        provider.onchange()
        if (state.last?.outcome === 'Applied') status.textContent = 'Database switch complete.'
        if (state.last?.outcome === 'Failed') {
            status.textContent = 'Database switch failed. The previous database is active.'
            if (state.last.message) status.textContent += ' ' + state.last.message
        }
        if (state.managedByEnvironment) status.textContent = 'Database selection is managed by the server environment.'
        if (state.restartPending) controls(true)
    }

    function watchSwitch(id) {
        const started = Date.now()
        async function check() {
            if (!dialog.open) return
            try {
                const data = await readStatus()
                if (!data.restartPending && (!id || data.last?.id === id)) {
                    display(data)
                    return
                }
            } catch {
                // Both listeners can be unavailable while the service restarts.
            }
            if (Date.now() - started < 180000) poll = setTimeout(check, 1000)
            else status.textContent = 'The server is reconnecting. Open Database connection to check the result.'
        }
        poll = setTimeout(check, 1000)
    }

    async function testConnection() {
        controls(true)
        status.textContent = 'Testing connection…'
        try {
            const response = await post(endpoint, { action: 'test', ...values() })
            const result = await response.json()
            status.textContent = result.message
        } catch (error) {
            status.textContent = error.message
        } finally {
            controls()
        }
    }

    async function switchDatabase() {
        if (!window.confirm('Switch the server database and restart Hellfiles?')) return
        controls(true)
        status.textContent = 'Saving database selection…'
        try {
            const response = await post(endpoint, { action: 'switch', ...values(),
                skipBackupOnUpgrade: skipBackup.checked, recreate: provider.value !== 'sqlite' && merge.checked })
            const pending = await response.json()
            fields.password.value = ''
            status.textContent = 'Waiting for active jobs before restarting.'
            watchSwitch(pending.id)
        } catch (error) {
            status.textContent = error.message
            controls()
        }
    }

    async function saveBackupPreference() {
        controls(true)
        try {
            const response = await post(endpoint, { action: 'upgrade-backup', skipBackupOnUpgrade: skipBackup.checked })
            display(await response.json())
            status.textContent = 'Backup preference saved.'
        } catch (error) {
            status.textContent = error.message
            controls()
        }
    }

    const test = actionButton('Test connection', testConnection)
    const apply = actionButton('Switch database and restart', switchDatabase)
    const saveBackup = actionButton('Save backup preference', saveBackupPreference)
    const close = actionButton('Close', () => dialog.close())
    provider.onchange = () => {
        options.hidden = provider.value === 'sqlite'
        fields.port.placeholder = provider.value === 'mysql' ? '3306' : '5432'
        status.textContent = ''
        controls()
    }
    dialog.onclose = () => { clearTimeout(poll); dialog.remove() }
    dialog.append(make('h2', 'Database connection'), current, providerControl, options, status, test, apply, saveBackup, close)
    document.body.append(dialog)
    dialog.showModal()
    provider.onchange()
    controls(true)
    try {
        display(await readStatus())
        if (state.restartPending) watchSwitch()
    } catch (error) {
        status.textContent = error.message
        controls()
    }
}

async function editBackups() {
    const dialog = document.createElement('dialog')
    dialog.className = 'backup-dialog'
    const schedule = document.createElement('form')
    schedule.className = 'backup-settings'
    const enabled = document.createElement('input')
    enabled.type = 'checkbox'
    const frequency = document.createElement('input')
    const count = document.createElement('input')
    for (const input of [frequency, count]) {
        input.type = 'number'
        input.min = '1'
        input.step = '1'
        input.required = true
    }
    frequency.max = '3650'
    count.max = '1000'
    const label = (name, field) => {
        const element = make('label', name + ' ')
        element.append(field)
        return element
    }
    const save = make('button', 'Save schedule')
    save.type = 'submit'
    const now = actionButton('Backup now', () => change({action:'create'}))
    const archive = document.createElement('input')
    archive.type = 'file'
    archive.accept = '.zip,application/zip'
    archive.hidden = true
    archive.setAttribute('aria-label', 'Backup archive')
    const upload = actionButton('Import backup', () => archive.click())
    const close = actionButton('Close', () => dialog.close())
    const status = make('p', '')
    status.setAttribute('role', 'status')
    const due = make('p', '')
    const search = document.createElement('input')
    search.type = 'search'
    search.placeholder = 'Search backups'
    search.setAttribute('aria-label', 'Search backups')
    const results = document.createElement('div')
    results.className = 'backup-list'
    const date = value => new Date(value * 1000).toLocaleString()
    let current
    let working = false
    let poll

    function controls() {
        enabled.disabled = save.disabled = !current || working
        frequency.disabled = count.disabled = !current || working || !enabled.checked
        now.disabled = !current || working || current.busy
        upload.disabled = !current || working || current.busy || !current.restore.available || current.restore.pending
    }
    enabled.onchange = controls

    function render() {
        results.replaceChildren()
        const filter = search.value.trim().toLowerCase()
        const items = current.backups.filter(item => (`${item.kind} ${item.format || ''} ${date(item.created)} ${item.version || ''}`).toLowerCase().includes(filter))
        if (!items.length) results.append(make('p', filter ? 'No matching backups' : 'No backups yet'))
        const quantity = (number, noun) => `${number} ${noun}${number === 1 ? '' : 's'}`
        for (const item of items) {
            const row = document.createElement('section')
            const counts = item.counts
            const size = (item.bytes / 1048576).toLocaleString(undefined, {maximumFractionDigits: 2, minimumFractionDigits: 2})
            const download = make('a', 'Export')
            download.href = '/backup-download/' + item.id
            const remove = actionButton('Delete', () => {
                if (window.confirm('Delete this server backup?')) change({action:'delete',id:item.id})
            })
            const restore = actionButton('Restore', () => {
                const submit = options => replace('/backups', JSON.stringify({action:'restore',id:item.id,options}),
                    {'Content-Type':'application/json'}, Boolean(options))
                submit()
            })
            remove.disabled = working
            restore.disabled = working || current.busy || !current.restore.available || current.restore.pending
            row.append(make('h3', `${item.kind} · ${date(item.created)}`),
                make('p', [item.format ? item.format + ' ' + item.version : item.version || 'Version unavailable',
                    size + ' MiB', quantity(counts.files, 'file record'),
                    quantity(counts.flows, 'flow'), counts.libraries === 1 ? '1 library' : counts.libraries + ' libraries',
                    quantity(counts.plugins, 'plugin')].join(' · ')),
                download, ' ', restore, ' ', remove)
            results.append(row)
        }
    }
    search.oninput = () => current && render()

    function display(state, sync = true) {
        state.restore ??= {available:false, pending:false, last:null}
        const changed = !current || current.busy !== state.busy || current.restore.pending !== state.restore.pending
            || current.restore.available !== state.restore.available || JSON.stringify(current.backups) !== JSON.stringify(state.backups)
        current = state
        if (sync) {
            enabled.checked = state.settings.enabled
            frequency.value = state.settings.frequencyDays
            count.value = state.settings.keep
        }
        due.textContent = !state.settings.enabled ? '' : state.nextDue
            ? 'Next backup due ' + date(state.nextDue) : 'First backup pending'
        due.hidden = !due.textContent
        status.textContent = state.restore.pending ? 'Restart pending to apply the backup.'
            : state.busy ? 'A backup operation is running.'
            : state.settings.error || (state.restore.last ? (state.restore.last.outcome === 'Restored'
                ? 'Backup restored ' : 'Restore rolled back ') + date(state.restore.last.time) : '')
        const migration = state.restore.last?.migration
        if (migration && !state.restore.pending && !state.busy && !state.settings.error) {
            status.textContent += `. Hellfiles migration: ${migration.files} file records, ${migration.drafts} drafts, ${migration.deferred} deferred.`
            if (migration.administrators !== undefined) {
                status.textContent += ` Administrator accounts imported: ${migration.administrators}. Accounts deferred: ${migration.deferredAccounts}.`
            }
            if (migration.roleAccounts !== undefined) status.textContent += ` Custom accounts imported: ${migration.roleAccounts}.`
            if (migration.fileDropPublications !== undefined) {
                status.textContent += ` FileDrop publications restored: ${migration.fileDropPublications}. Deferred: ${migration.fileDropDeferred}.`
            }
            if (migration.fileDropAccounts !== undefined) {
                status.textContent += ` FileDrop accounts restored: ${migration.fileDropAccounts}. Accounts deferred: ${migration.fileDropAccountsDeferred}.`
            }
            if (migration.fileDropHistory !== undefined) {
                status.textContent += ` FileDrop uploads restored: ${migration.fileDropHistory}. Uploads deferred: ${migration.fileDropHistoryDeferred}.`
            }
            if (migration.fileDropOutputs !== undefined) {
                status.textContent += ` FileDrop downloads restored: ${migration.fileDropOutputs}. Downloads deferred: ${migration.fileDropOutputsDeferred}.`
            }
            if (migration.fileDropPending !== undefined) {
                status.textContent += ` Pending FileDrop uploads recovered: ${migration.fileDropPending}. Pending uploads deferred: ${migration.fileDropPendingDeferred}.`
            }
            if (migration.historyArtifacts) {
                const counts = migration.historyArtifacts
                status.textContent += ` Restored job artifacts: ${counts['runner logs'].imported} runner logs, ${counts['server logs'].imported} server logs, ${counts.thumbnails.imported} thumbnails.`
            }
            if (migration.fileDropPort !== undefined) {
                status.textContent += ` FileDrop listener restored on port ${migration.fileDropPort}.`
            }
            if (migration.fileDropSettingsDeferred?.length) {
                status.textContent += ` FileDrop settings to review: ${migration.fileDropSettingsDeferred.join(', ')}.`
            }
            if (migration.smtp === 'Imported') status.textContent += ' Email settings imported.'
            if (migration.smtp === 'Deferred') status.textContent += ' Email settings need review.'
            const oidc = {
                NoProvider: ' The archive has no OpenID Connect provider.',
                Environment: ' The OpenID Connect provider uses environment settings.',
                Deferred: ' The archived OpenID Connect settings need review.',
                NeedsAdministrator: ' Set up a local administrator before replacing the OpenID Connect provider.',
                Enabled: ' OpenID Connect imported and enabled.',
                Imported: ' OpenID Connect settings imported with sign-in disabled.',
            }[migration.oidc]
            if (oidc) status.textContent += oidc
        }
        if (changed) render()
        controls()
    }

    async function load(sync) {
        const response = await fetch('/backups', {cache:'no-store'})
        if (!response.ok) throw Error('Could not load server backups.')
        const state = await response.json()
        if (!working && dialog.open) display(state, sync)
    }

    async function change(values) {
        working = true
        controls()
        render()
        status.textContent = values.action === 'create' ? 'Creating backup…' : 'Saving…'
        try {
            const response = await post('/backups', values)
            const state = await response.json()
            display(state)
            if (!state.settings.error) status.textContent = {
                create:'Backup created.', settings:'Backup schedule saved.', delete:'Backup deleted.'
            }[values.action]
        } catch (error) {
            status.textContent = error.message
        } finally {
            working = false
            controls()
            render()
        }
    }
    async function replace(path, body, headers, confirmed = false) {
        if (!current || !dialog.open || working) return
        if (!confirmed && !window.confirm('Restore this backup? It replaces the server configuration, files database and plugins. Hellfiles will restart and you will need to sign in again.')) return
        working = true
        controls()
        render()
        status.textContent = 'Validating backup…'
        try {
            const response = await fetch(path, {method:'POST', headers, body})
            const result = await response.json()
            if (!response.ok) throw Error(result.error || 'Could not restore backup.')
            status.textContent = 'Waiting for the server to restart…'
            while (dialog.open) {
                await new Promise(resolve => setTimeout(resolve, 1000))
                try {
                    const restart = await fetch('/system-maintenance', {cache:'no-store'})
                    if (restart.status === 401 || restart.status === 403 ||
                            (restart.ok && (await restart.json()).bootId !== result.bootId)) {
                        location.reload()
                        return
                    }
                } catch {
                    // The listener can be temporarily unavailable during the restart.
                }
            }
        } catch (error) {
            status.textContent = error.message
        } finally {
            working = false
            controls()
            render()
        }
    }
    archive.onchange = () => {
        const file = archive.files[0]
        archive.value = ''
        if (!file) return
        const submit = options => {
            const headers = {'Content-Type':'application/zip'}
            if (options) headers['X-Hellfiles-Restore'] = encodeURIComponent(JSON.stringify(options))
            replace('/backups/import', file, headers, Boolean(options))
        }
        submit()
    }
    schedule.onsubmit = event => {
        event.preventDefault()
        change({action:'settings', enabled:enabled.checked, frequencyDays:frequency.valueAsNumber, keep:count.valueAsNumber})
    }
    schedule.append(label('Automatic backups', enabled), label('Frequency in days', frequency), label('Keep backups', count), save)
    dialog.setAttribute('aria-label','Server backups')
    const actions = document.createElement('div')
    actions.className = 'backup-actions'
    actions.append(now, upload, archive, close)
    dialog.append(make('h2','Server backups'), schedule, due, actions, status, search, results)
    dialog.onclose = () => {
        clearInterval(poll)
        dialog.remove()
    }
    document.body.append(dialog)
    controls()
    dialog.showModal()
    try {
        await load()
        if (dialog.open) {
            poll = setInterval(() => {
                if (!working) load(false).catch(error => { status.textContent = error.message })
            }, 3000)
        }
    } catch (error) {
        status.textContent = error.message
    }
}
