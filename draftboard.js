async function editDraftboard() {
    const dialog = document.createElement('dialog')
    const list = make('div', '')
    const folders = make('div', '')
    const note = make('p', '')
    note.setAttribute('role','status')
    const enabled = document.createElement('input')
    enabled.type = 'checkbox'
    const label = make('label', 'Allow Draftboard desktop connections')
    label.prepend(enabled)
    let saving = false

    async function update(body, error = note) {
        if (saving) return false
        saving = true
        error.textContent = ''
        try {
            if (body) await post('/draftboard-settings',body)
            const response = await fetch('/draftboard-settings',{cache:'no-store'})
            if (!response.ok) throw Error('Could not read Draftboard settings.')
            const settings = await response.json()
            enabled.checked = settings.enabled
            list.replaceChildren()
            if (!settings.connections.length) list.append(make('p','No authorized connections.'))
            for (const client of settings.connections) {
                const row = item(client.uid, client.ipAddress + ' · Expires ' + new Date(client.expiryDateUtc).toLocaleDateString())
                row.append(actionButton('Revoke', () => update({revoke:client.uid})))
                list.append(row)
            }
            folders.replaceChildren()
            for (const folder of settings.outputFolders) {
                const row = item(folder.name, folder.path)
                row.append(actionButton('Edit', () => editFolder(folder)),
                    actionButton('Remove', () => update({removeOutputFolder:folder.uid})))
                folders.append(row)
            }
            return true
        } catch (problem) {
            error.textContent = problem.message
            return false
        } finally {
            saving = false
            enabled.disabled = false
        }
    }

    function editFolder(folder = {}) {
        const editor = document.createElement('dialog')
        const form = document.createElement('form')
        const name = document.createElement('input')
        const path = document.createElement('input')
        name.required = path.required = true
        name.value = folder.name ?? ''
        path.value = folder.path ?? ''
        const nameLabel = make('label','Name')
        const pathLabel = make('label','Server folder path')
        nameLabel.append(name)
        pathLabel.append(path)
        const error = make('p','')
        error.setAttribute('role','alert')
        const cancel = actionButton('Cancel', () => editor.close())
        cancel.type = 'button'
        const save = make('button','Save')
        form.onsubmit = async event => {
            event.preventDefault()
            save.disabled = true
            if (await update({saveOutputFolder:{uid:folder.uid,name:name.value,path:path.value}}, error)) editor.close()
            else save.disabled = false
        }
        form.append(nameLabel,pathLabel,error,cancel,save)
        editor.append(make('h2', folder.uid ? 'Edit output folder' : 'Add output folder'),form)
        editor.onclose = () => editor.remove()
        document.body.append(editor)
        editor.showModal()
    }

    enabled.disabled = true
    enabled.onchange = () => {
        enabled.disabled = true
        return update({enabled:enabled.checked})
    }
    dialog.append(make('h2','Draftboard connections'),
        make('p','Draftboard desktop apps send files here from another computer and can deliver results into the folders below.'),label,note,list,consoleShell.head(make('h3','Output folders'),actionButton('Add output folder', () => editFolder())),
        folders, consoleShell.foot(actionButton('Close',() => dialog.close())))
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
    await update()
}
