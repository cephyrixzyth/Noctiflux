function consoleArea(data, area, legacy = true) {
    return Array.isArray(data.permissions) ? data.permissions.includes(area) : legacy
}

function actionButton(title, run) {
    const button = document.createElement('button')
    button.textContent = title
    button.onclick = async () => {
        const dialog = button.closest('dialog')
        const shown = dialog?.querySelector(':scope > .dialog-error')
        if (shown) shown.textContent = ''
        else if (!dialog) el('error').textContent = ''
        try { await run() } catch (error) {
            // The page behind an open dialog cannot be read, so the message goes where the button is.
            if (!dialog?.open) return void (el('error').textContent = error.message)
            const message = shown || make('p','')
            message.className = 'dialog-error'
            message.setAttribute('role','alert')
            message.textContent = error.message
            const end = dialog.querySelector(':scope > footer')
            if (end) end.before(message)
            else dialog.append(message)
        }
    }
    return button
}

function updateManualQueue(data, choices) {
    const launch = el('manualOpen')
    launch.hidden = !consoleArea(data, 'Files') || data.role === 'viewer'
    const picker = el('manualFlow')
    const saved = manualQueue.preferences(data.user)
    manualQueue.setAgents(data.manualAgents)
    const selected = picker.value || saved?.flow || el('pick').value
    const allowed = choices.filter(flow => {
        const document = flow.steps?.blueprint
        return flow.manual ?? (!document || (document.kind==="process" && document.enabled !== false))
    })
    picker.replaceChildren(...allowed.map(flow => consoleLanguage.named(new Option(flow.name, flow.id))))
    if (allowed.some(flow => String(flow.id) === selected)) picker.value = selected
    launch.disabled = !allowed.length
    manualQueue.update()
}

const manualQueue = (() => {
    const field = id => document.getElementById(id)
    const dialog = field('manualDialog')
    const form = field('manualForm')
    const mode = field('manualMode')
    const agentPicker = field('manualAgent')
    const list = field('manualItems')
    const uploadList = field('manualUploads')
    const source = field('manualSource')
    const variables = field('manualVariables')
    const submit = field('manualSubmit')
    const error = field('manualError')
    const browser = field('manualBrowser')
    let paths = [], uploads = [], busy = false
    let contents, selectedFile, browserRequest = 0
    let preferenceKey, saved = {}
    let agents = []

    function setAgents(choices) {
        agents = choices || []
    }

    function preferences(user) {
        const key = 'noctiflux.queue.manual.' + (user || 'local')
        if (preferenceKey === key) return saved
        preferenceKey = key
        try {
            saved = JSON.parse(localStorage.getItem(key)) || {}
        } catch {
            saved = {}
        }
        return saved
    }

    function savePreferences(values) {
        Object.assign(saved, values)
        try { localStorage.setItem(preferenceKey, JSON.stringify(saved)) } catch {}
    }

    function freshItems() {
        if (mode.value === 'bulk') {
            return field('manualBulk').value.split(/\r?\n/).map(value => value.trim()).filter(Boolean)
        }
        return source.value.trim() ? [...paths, source.value.trim()] : paths
    }

    function update() {
        field('manualListPanel').hidden = mode.value !== 'list'
        field('manualBulkPanel').hidden = mode.value !== 'bulk'
        field('manualUploadPanel').hidden = mode.value !== 'upload'
        const count = mode.value === 'upload' ? uploads.length : freshItems().length
        submit.disabled = busy || !field('manualFlow').value || !count
        field('manualAddSource').disabled = !source.value.trim()
        const countKeys = [...variables.querySelectorAll('[name=key]')].filter(input => input.value.trim()).length
        field('manualVariablesPanel').querySelector('summary').textContent =
            countKeys ? 'Custom variables (' + countKeys + ')' : 'Custom variables'
    }

    function renderList(element, values) {
        element.replaceChildren(...values.map((value, index) => {
            const row = make('li', '')
            const title = typeof value === 'string' ? value : value.name
            const remove = make('button', 'Remove')
            remove.type = 'button'
            remove.setAttribute('aria-label', 'Remove ' + title)
            remove.onclick = () => { values.splice(index, 1); renderList(element, values); update() }
            row.append(make('span', title), remove)
            return row
        }))
        element.hidden = !values.length
    }

    function addSource(value) {
        const item = value.trim()
        if (!item) return
        if (!paths.includes(item)) paths.push(item)
        source.value = ''
        renderList(list, paths)
        update()
    }

    function addVariable(key = '', value = '', focus = true) {
        const row = make('div', '')
        row.className = 'manual-variable'
        for (const name of ['Key', 'Value']) {
            const label = make('label', name)
            const input = document.createElement('input')
            input.name = name.toLowerCase()
            input.value = name === 'Key' ? key : value
            input.autocomplete = 'off'
            label.append(input)
            row.append(label)
        }
        const remove = make('button', 'Remove')
        remove.type = 'button'
        remove.onclick = () => { row.remove(); update() }
        row.append(remove)
        variables.append(row)
        if (focus) row.querySelector('input').focus()
    }

    async function read(response) {
        const data = await response.json().catch(() => null)
        if (!response.ok) throw Error(data?.error || 'Request failed (' + response.status + ')')
        return data
    }

    function setUploadFiles(files) {
        uploads.push(...files)
        renderList(uploadList, uploads)
        update()
    }

    function renderBrowser() {
        const filter = field('manualFilter').value.toLowerCase()
        const entries = (contents?.entries || []).filter(item => item.name.toLowerCase().includes(filter))
        field('manualPathList').replaceChildren(...entries.map(item => {
            const button = make('button', item.name + (item.directory ? '/' : ''))
            button.type = 'button'
            if (!item.directory) button.setAttribute('aria-pressed', String(selectedFile === item.path))
            button.onclick = () => {
                if (item.directory) void loadDirectory(item.path)
                else {
                    selectedFile = item.path === selectedFile ? null : item.path
                    for (const file of field('manualPathList').querySelectorAll('button[aria-pressed]')) {
                        file.setAttribute('aria-pressed', String(file === button && Boolean(selectedFile)))
                    }
                    field('manualChooseFile').disabled = !selectedFile
                }
            }
            const row = make('li', '')
            row.append(button)
            return row
        }))
        field('manualBrowserMessage').textContent = contents && !entries.length ? 'No matching items.' : ''
        field('manualParent').disabled = !contents?.parent
        field('manualChooseFolder').disabled = !contents?.selectable
        field('manualChooseFile').disabled = !entries.some(item => item.path === selectedFile)
    }

    async function loadDirectory(path) {
        const request = ++browserRequest
        const address = field('manualDirectory')
        const entered = address.value
        const message = field('manualBrowseError')
        message.textContent = ''
        contents = selectedFile = null
        renderBrowser()
        const query = new URLSearchParams({path, hidden: field('manualHidden').checked ? '1' : '0'})
        try {
            const result = await read(await fetch('/manual-job-sources?' + query))
            if (request !== browserRequest || !browser.open) return
            contents = result
            if (address.value === entered) address.value = result.path
            renderBrowser()
        } catch (failure) {
            if (request === browserRequest && browser.open) message.textContent = failure.message
        }
    }

    // Another page can borrow this browser to have one file picked.
    let picked = null
    window.pickServerFile = (chosen, start) => {
        picked = chosen
        field('manualFilter').value = ''
        field('manualChooseFolder').hidden = true
        browser.showModal()
        void loadDirectory(start.replace(/[^\\/]*$/, '') || field('manualDirectory').value)
    }
    browser.addEventListener('close', () => { picked = null; field('manualChooseFolder').hidden = false })
    function choosePath(path) {
        if (!path) return
        if (picked) {
            picked(path)
            browser.close()
            return
        }
        addSource(path)
        browser.close()
        source.focus()
    }

    field('manualOpen').onclick = () => {
        source.value = field('manualBulk').value = field('manualUpload').value = ''
        mode.value = ['list', 'bulk', 'upload'].includes(saved.mode) ? saved.mode : 'list'
        const showAgents = agents.length > 1
        field('manualAgentLabel').hidden = !showAgents
        agentPicker.replaceChildren(new Option('All agents', ''),
            ...(showAgents ? agents.map(agent => consoleLanguage.named(new Option(agent.name, agent.uid))) : []))
        agentPicker.value = showAgents && agents.some(agent => agent.uid === saved.agent) ? saved.agent : ''
        paths = []
        uploads = []
        variables.replaceChildren()
        for (const [key, value] of Object.entries(saved.variables || {})) addVariable(key, value, false)
        field('manualVariablesPanel').open = false
        error.textContent = ''
        renderList(list, paths)
        renderList(uploadList, uploads)
        update()
        dialog.showModal()
    }
    form.oninput = () => { error.textContent = ''; update() }
    mode.onchange = () => savePreferences({mode: mode.value})
    agentPicker.onchange = () => savePreferences({agent: agentPicker.value})
    field('manualFlow').onchange = event => savePreferences({flow: event.target.value})
    source.onkeydown = event => {
        if (event.key !== 'Enter') return
        event.preventDefault()
        addSource(source.value)
    }
    field('manualAddSource').onclick = () => { addSource(source.value); source.focus() }
    field('manualAddVariable').onclick = () => addVariable()
    field('manualCancel').onclick = () => dialog.close()
    dialog.addEventListener('cancel', event => { if (busy) event.preventDefault() })
    field('manualUpload').onchange = event => {
        setUploadFiles(event.target.files)
        event.target.value = ''
    }
    field('manualUploadPanel').ondragover = event => event.preventDefault()
    field('manualUploadPanel').ondrop = event => {
        event.preventDefault()
        setUploadFiles(event.dataTransfer.files)
    }
    field('manualBrowse').onclick = () => {
        field('manualFilter').value = ''
        browser.showModal()
        void loadDirectory(field('manualDirectory').value)
    }
    field('manualBrowseForm').onsubmit = event => {
        event.preventDefault()
        void loadDirectory(field('manualDirectory').value.trim())
    }
    field('manualParent').onclick = () => { if (contents?.parent) void loadDirectory(contents.parent) }
    field('manualFilter').oninput = renderBrowser
    field('manualHidden').onchange = () => void loadDirectory(field('manualDirectory').value)
    field('manualChooseFolder').onclick = () => choosePath(contents?.path)
    field('manualChooseFile').onclick = () => choosePath(selectedFile)
    field('manualBrowseCancel').onclick = () => browser.close()

    form.onsubmit = async event => {
        event.preventDefault()
        if (submit.disabled || busy) return
        let count = 0
        let custom = null
        error.textContent = ''
        busy = form.inert = true
        update()
        try {
            const data = Object.create(null)
            for (const row of variables.children) {
                const name = row.querySelector('[name=key]').value.trim()
                const value = row.querySelector('[name=value]').value
                if (!name && value) throw Error('Enter a key for each custom variable.')
                if (name) data[name] = value
            }
            const flow = Number(field('manualFlow').value)
            const agent = agentPicker.value || null
            custom = Object.keys(data).length ? data : null
            if (mode.value === 'upload') {
                const prefix = custom ? new TextEncoder().encode(JSON.stringify(custom)) : null
                while (uploads.length) {
                    const file = uploads[0]
                    const headers = {'Content-Type':'application/octet-stream','X-Flow':String(flow),
                        'X-Filename':encodeURIComponent(file.name)}
                    if (prefix) headers['X-Flow-Variables-Length'] = String(prefix.byteLength)
                    if (agent) headers['X-Manual-Agent'] = agent
                    await read(await fetch('/manual-job-upload', {method:'POST', headers, body:prefix ? new Blob([prefix,file]) : file}))
                    uploads.shift()
                    count++
                }
            } else {
                const result = await read(await fetch('/manual-jobs', {method:'POST', headers:{'Content-Type':'application/json'},
                    body:JSON.stringify({flow, agent, files:freshItems(), variables:custom})}))
                count = result.count
            }
            form.inert = false
            dialog.close()
        } catch (failure) {
            renderList(uploadList, uploads)
            error.textContent = failure.message
        } finally {
            busy = form.inert = false
            if (count) savePreferences({variables:custom})
            update()
            if (count) {
                field('manualQueueStatus').hidden = false
                field('manualQueueStatus').textContent = count === 1 ? 'Queued 1 job.' : 'Queued ' + count + ' jobs.'
                void refresh().catch(failure => { field('error').textContent = failure.message })
            }
        }
    }
    return {update, preferences, setAgents}
})()

function formatJobDetails(details) {
    const lines = [consoleLanguage.state(details.status), details.stage].filter(Boolean)
    if (details.step_percent > 0) lines.push(stepPercentage(details.step_percent))
    lines.push(...stepInfoText(details.step_info))
    if (details.blueprint_used?.name) lines.push('Blueprint: '+details.blueprint_used.name)
    if (details.library_name) lines.push('Library: '+details.library_name)
    if (details.relative_path) lines.push((details.is_folder?'Folder: ':'File: ')+details.relative_path)
    if (details.worker_name) lines.push('Processing agent: '+details.worker_name)
    if (details.started) lines.push('Started: '+details.started+' UTC')
    if (details.finished) lines.push('Finished: '+details.finished+' UTC')
    if (details.extra?.mime_type) lines.push('Media type: '+details.extra.mime_type)
    if (details.original_bytes != null) lines.push('Original size: '+details.original_bytes.toLocaleString()+' bytes')
    if (details.final_bytes != null) lines.push('Final size: '+details.final_bytes.toLocaleString()+' bytes')
    if (details.tags.length) lines.push('', 'Tags', ...details.tags)
    if (details.executed_parts?.length) {
        lines.push('', 'Steps that ran')
        for (const part of details.executed_parts) {
            lines.push(part.name+' · '+part.visits+' visit'+(part.visits===1?'':'s')+(part.part?' · '+part.part:''))
        }
    }
    if (details.steps?.length) {
        lines.push('', 'Step history')
        for (const result of details.steps) {
            const output = result.output == null ? 'No output' : 'Output '+result.output
            lines.push([result.name,result.element,result.step].filter(Boolean).join(' · ')+' · '+output+' · depth '+result.depth+' · '+(result.duration_ns/1e6).toFixed(2)+' ms')
        }
    }
    const properties = Object.entries(details.properties)
    if (properties.length) {
        lines.push('', 'File properties', ...properties.map(([name,value]) => name+' = '+value))
    }
    return lines.join('\n')
}

function showJobViewer(job, selected) {
    const dialog = document.createElement('dialog')
    const name = job.display_name || job.name
    const id = encodeURIComponent(job.id)
    dialog.className = 'job-viewer'
    dialog.setAttribute('aria-label',name)
    const tabs = make('div','')
    tabs.className = 'queue-view-tabs'
    tabs.setAttribute('role','group')
    tabs.setAttribute('aria-label','File information and logs')
    const output = make('pre','')
    output.tabIndex = 0
    output.setAttribute('aria-label','File information')
    const status = make('p','')
    status.setAttribute('role','status')
    const download = make('a','Download log')
    download.className = 'button'
    const buttons = new Map()
    const active = ['Queued','Running','Stopping']
    let controller, timer

    function show(view) {
        controller?.abort()
        clearTimeout(timer)
        controller = new AbortController()
        const {signal} = controller
        const information = view === 'info'
        const title = buttons.get(view).textContent
        const url = information ? '/job-status/'+id : '/events/'+id
        output.setAttribute('aria-label',title)
        output.replaceChildren()
        status.textContent = 'Loading…'
        download.hidden = true
        download.href = '/job-log/'+view+'/'+id+'?download=1'
        for (const [value,button] of buttons) button.setAttribute('aria-pressed',String(value===view))
        let checkpoint = 0

        async function load() {
            try {
                const query = information ? '' : '?'+new URLSearchParams({source:view,after:checkpoint})
                const reply = await fetch(url+query,{signal,cache:'no-store'})
                if (reply.status === 404) throw Error('This file is no longer available.')
                if (reply.status === 403) throw Error('Access to this view has changed.')
                if (!reply.ok) throw Error('Could not load '+title.toLowerCase()+'.')
                const result = await reply.json()
                if (signal.aborted) return
                if (information) {
                    output.textContent = formatJobDetails(result)
                    status.textContent = ''
                    return
                }
                const follow = output.scrollHeight-output.clientHeight-output.scrollTop < 32
                if (typeof result.archive === 'string') output.textContent = result.archive
                else {
                    if (result.reset) output.replaceChildren()
                    for (const [,stamp,message] of result.events) appendJobLog(output,stamp,message)
                }
                if (follow) output.scrollTop = output.scrollHeight
                checkpoint = result.after
                const live = active.includes(result.status) && typeof result.archive !== 'string'
                download.hidden = !output.hasChildNodes()
                status.textContent = live ? 'Live log' : output.hasChildNodes() ? '' : 'No entries recorded.'
                if (result.more || live) timer = setTimeout(load, result.more ? 0 : 1000)
            } catch (error) {
                if (!signal.aborted) status.textContent = error.message
            }
        }
        void load()
    }

    function add(view, label) {
        const button = actionButton(label,()=>show(view))
        tabs.append(button)
        buttons.set(view,button)
    }
    if (consoleArea(deskAccess,'Files')) add('info','Information')
    if (consoleArea(deskAccess,'Log')) {
        add('runner','Processing log')
        add('server','Server log')
    }
    dialog.append(make('h2',name),tabs,status,output,consoleShell.foot(actionButton('Close',()=>dialog.close()),null,download))
    dialog.onclose = () => {
        controller?.abort()
        clearTimeout(timer)
        dialog.remove()
    }
    document.body.append(dialog)
    dialog.showModal()
    show(buttons.has(selected) ? selected : buttons.keys().next().value)
}

function appendJobLog(output, stamp, message) {
    const image = /^(data:image\/jpeg;base64,[A-Za-z0-9+/]+=*):640x480(?: (\[.*\]))?$/.exec(message)
    if (image) {
        const preview = document.createElement('img')
        preview.src = image[1]
        preview.alt = 'Blueprint image'
        output.append(stamp+'  '+(image[2] || '')+'\n',preview,'\n')
    } else output.append(stamp+'  '+message+'\n')
}
function showText(title, value) {
    const modal = document.createElement('dialog')
    const pre = make('pre', value)
    if (value instanceof Node) pre.replaceChildren(value)
    pre.style.whiteSpace = 'pre-wrap'
    modal.append(make('h2', title), pre, consoleShell.foot(actionButton('Close', () => modal.close())))
    document.body.append(modal)
    modal.onclose = () => modal.remove()
    modal.showModal()
}
function templateBinding(doc,field){
    const path=field.fills||field.name
    const dot=path.indexOf('.')
    const id=path.slice(0,dot)
    const part=dot>0 && (doc.steps.find(candidate=>candidate.id===id)||doc.steps.find(candidate=>candidate.name===id))
    if(part) return {part,key:path.slice(dot+1)}
    if(field.fills) throw Error('Unknown template target '+path)
    return {part:null,key:field.name}
}
function fieldOption(option){
    const split=option.indexOf('|')
    return split<=0?new Option(option,option):new Option(option.slice(0,split),option.slice(split+1))
}
function matchesFieldCondition(field,value){
    const expected=String(field.show_value??''),actual=String(value??'')
    let match=actual===expected
    if(!match && expected){
        try{match=new RegExp(expected).test(actual)}catch{}
    }
    return field.show_unless?!match:match
}
function templateInputs(doc,host){
    const controls=new Map()
    for(const field of doc.properties.fields){
        if(typeof field?.name!=='string'||!field.name) continue
        const type=field.type??'text'
        const label=make('label',field.name)
        const input=make(type==='choice'?'select':'input','')
        const percent=type==='amount'?make('select',''):null
        if(type==='choice'){
            input.add(new Option('',''))
            for(const option of field.options||[]) if(typeof option==='string') input.add(fieldOption(option))
        }else if(type==='flag') input.type='checkbox'
        else if(type==='integer'||type==='slider'||type==='amount'){
            input.type=type==='slider'?'range':'number'
            if(type==='slider' || field.max>field.min){
                input.min=field.min??0
                input.max=field.max??100
            }
        }
        const binding=templateBinding(doc,field)
        const current=binding.part?binding.part.settings?.[binding.key]:doc.properties.variables?.[binding.key]
        const initial=field.default??current
        if(type==='flag') input.checked=initial===true||initial==='true'
        else if(percent){
            input.min=field.max>field.min?field.min:-2147483648
            input.max=field.max>field.min?field.max:2147483647
            input.value=initial?.Value??initial??''
            percent.add(new Option(field.suffix||'Amount','amount'))
            percent.add(new Option('Percent','percent'))
            percent.value=initial?.Percentage?'percent':'amount'
            percent.setAttribute('aria-label',field.name+' unit')
        }else if(initial!=null) input.value=String(initial)
        label.append(input)
        if(type==='slider'){
            if(field.inverse) input.style.direction='rtl'
            const display=make('output','')
            const showValue=()=>{display.value=input.value+(field.suffix||'')}
            showValue()
            input.addEventListener('input',showValue)
            label.append(display)
        }
        if(field.description) label.append(make('small',field.description))
        host.append(label)
        if(percent) host.append(percent)
        controls.set(field.name,{field,input,label,type,percent})
    }
    function value(control){
        if(control.percent) return control.input.value===''?null:
            {Value:control.input.valueAsNumber,Percentage:control.percent.value==='percent'}
        if(control.type==='flag') return control.input.checked
        if(control.input.type==='number'||control.input.type==='range') return control.input.value===''?null:control.input.valueAsNumber
        return control.input.value
    }
    function refresh(){
        for(const {field,label,input,percent} of controls.values()){
            const parent=controls.get(field.show_if)
            const show=!parent||matchesFieldCondition(field,value(parent))
            label.hidden=!show
            input.disabled=!show
            if(percent){percent.hidden=!show;percent.disabled=!show}
        }
    }
    host.oninput=refresh
    refresh()
    return target=>{
        for(const control of controls.values()){
            const {field,input,type}=control
            if(input.disabled) continue
            const selected=value(control)
            if((field.required&&(selected===''||selected==null))||!input.reportValidity()) throw Error('Check '+field.name)
            const {part,key}=templateBinding(target,field)
            const destination=part?(part.settings??={}):(target.properties.variables??={})
            Object.defineProperty(destination,key,{value:selected,enumerable:true,writable:true,configurable:true})
        }
    }
}
function createFromTemplate(flow){
    const dialog=document.createElement('dialog')
    const label=make('label','Blueprint name')
    const name=make('input','')
    name.maxLength=200
    name.value=(flow.name.slice(0,195)+' copy')
    label.append(name)
    const message=make('p','')
    message.setAttribute('role','alert')
    const formFields=make('div','')
    const apply=templateInputs(flow.steps.blueprint,formFields)
    const save=actionButton('Create blueprint',async()=>{
        save.disabled=true
        try{
            const title=name.value.trim()
            if(!title) throw Error('Enter a blueprint name.')
            let payload={name:title,steps:flow.steps}
            if(flow.steps.blueprint){
                const doc=structuredClone(flow.steps.blueprint)
                doc.id=crypto.randomUUID()
                doc.name=title
                doc.revision=1
                if(apply) apply(doc)
                payload={blueprint:doc}
            }
            await post('/flows',payload)
            dialog.close()
        }catch(error){message.textContent=error.message}
        finally{save.disabled=false}
    })
    dialog.append(make('h2','Create from template'),label,formFields,message,consoleShell.foot(actionButton('Cancel',()=>dialog.close()),save))
    document.body.append(dialog)
    dialog.onclose=()=>dialog.remove()
    dialog.showModal()
    name.select()
}
function flowTags(flow){
    const tags=flow.steps.blueprint?.tags
    return Array.isArray(tags)?tags.filter(tag=>typeof tag==='string' && tag):[]
}
const inputGroups=new Map([
    ['file.input','File'],
    ['web.input_url','Web'],
    ['audio.input','Audio'],
    ['book.input','Book'],
    ['image.input','Image'],
    ['video.input','Video']
])
function flowGroup(flow){
    const doc=flow.steps.blueprint
    if(!doc)return 'File'
    if(doc.kind==="module")return 'Modules'
    if(doc.kind==="drop")return 'Drop forms'
    const input=doc.steps.find(p=>p.type==='source' || inputGroups.has(p.element))
    return inputGroups.get(input?.element)||'Other'
}
async function readFormula(formula){
    const res=await fetch('/formula-export/'+formula.uid)
    if(!res.ok)throw Error('Formula is no longer available.')
    return res.json()
}
async function editFormula(formula){
    const doc=formula?await readFormula(formula):{Uid:crypto.randomUUID(),Name:'New formula',MediaType:'Audio',Data:{Codec:'mp3',BitrateKbps:128}}
    const dialog=document.createElement('dialog')
    dialog.append(make('h2',formula?'Edit formula':'New formula'))
    const readFields=editFormulaFields(dialog,doc,!formula)
    const error=make('p','')
    dialog.append(error,consoleShell.foot(actionButton('Cancel',()=>dialog.close()),actionButton('Save',async()=>{
        try{
            const document=readFields()
            await post('/formulas',formula?{action:'save',uid:formula.uid,version:formula.version,document}:{action:'import',document})
            dialog.close()
        }catch(e){error.textContent=e.message}
    })))
    document.body.append(dialog);dialog.onclose=()=>dialog.remove();dialog.showModal()
}
function renderFormulas(host,formulas,canEdit){
    if(canEdit){
        const file=make('input','');file.type='file';file.accept='.json';file.hidden=true
        file.onchange=async()=>{
            try{await post('/formulas',{action:'import',document:JSON.parse(await file.files[0].text())})}
            catch(e){el('error').textContent=e.message}finally{file.value=''}
        }
        host.append(consoleShell.head('Formulas',actionButton('Import formula',()=>file.click()),actionButton('New formula',()=>editFormula(null))),file)
    }
    for(const formula of formulas){
        const row=item(formula.name,[formula.media,formula.description].filter(Boolean).join(' · '))
        if(canEdit)row.append(actionButton('Edit',()=>editFormula(formula)))
        row.append(actionButton('View',async()=>showText(formula.name,JSON.stringify(await readFormula(formula),null,2))),
            actionButton('Export',async()=>{
                const a=document.createElement('a')
                a.href=URL.createObjectURL(new Blob([JSON.stringify(await readFormula(formula),null,2)],{type:'application/json'}))
                a.download=formula.name+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)
            }))
        if(canEdit)row.append(actionButton('Duplicate',()=>post('/formulas',{action:'duplicate',uid:formula.uid,version:formula.version})),
            actionButton('Delete',()=>{
                if(window.confirm('Delete “'+formula.name+'”?'))return post('/formulas',{action:'delete',uid:formula.uid,version:formula.version})
            }))
        host.append(consoleShell.line(row))
    }
}
const selectedFlowExports = new Set()
// Only a blueprint, or a plain copy, can be written as a blueprint file.
const canExportBlueprint = flow => Boolean(flow.steps.blueprint)
    || Array.isArray(flow.steps) && flow.steps.length === 1 && flow.steps[0] === 'Copy file'

function renderFlowLibrary(flows,deleted,canEdit,formulas,canPublish){
    const groups=el('flowGroup')
    const activeGroup=groups.value
    const counts=new Map(['File','Web','Audio','Book','Image','Video','Modules','Drop forms'].map(group=>[group,0]))
    for(const flow of flows){
        const group=flowGroup(flow)
        counts.set(group,(counts.get(group)||0)+1)
    }
    groups.replaceChildren(new Option('All blueprints ('+flows.length+')',''),
        new Option('In use ('+flows.filter(f=>f.in_use).length+')','used'),
        new Option('Formulas ('+formulas.length+')','formulas'),
        ...Array.from(counts,([group,count])=>new Option(group+' ('+count+')',group)))
    groups.value=['used','formulas'].includes(activeGroup)||counts.has(activeGroup)?activeGroup:''
    const filter=el('flowTag')
    const selected=filter.value
    const tags=[...new Set(flows.flatMap(flowTags))].sort((a,b)=>a.localeCompare(b))
    filter.replaceChildren(new Option('All tags',''),...tags.map(tag=>new Option(tag,tag)))
    filter.value=tags.includes(selected)?selected:''
    filter.closest('label').hidden=tags.length===0
    const render=()=>{
        const library=el('library')
        filter.closest('label').hidden=tags.length===0||groups.value==='formulas'
        if(groups.value==='formulas'){
            selectedFlowExports.clear()
            library.replaceChildren()
            renderFormulas(library,formulas,canEdit)
            return
        }
        const visible=flows.filter(flow=>(!filter.value||flowTags(flow).includes(filter.value)) &&
            (!groups.value||(groups.value==='used'?flow.in_use:flowGroup(flow)===groups.value)))
        const exportable = visible.filter(canExportBlueprint)
        const visibleIds = new Set(exportable.map(flow => flow.id))
        for (const id of selectedFlowExports) {
            if (!visibleIds.has(id)) selectedFlowExports.delete(id)
        }
        const controls = make('div', '')
        controls.className = 'row flow-export-controls'
        const all = make('input', '')
        all.type = 'checkbox'
        const label = make('label', '')
        label.append(all, 'Select visible blueprints')
        const selections = new Map()
        let exporting = false
        const exportButton = actionButton('Export selected blueprints', async () => {
            exporting = true
            updateSelection()
            try {
                await window.exportSelectedDefinitions([...selectedFlowExports])
            } finally {
                exporting = false
                updateSelection()
            }
        })
        function updateSelection() {
            const count = selectedFlowExports.size
            all.checked = count === exportable.length && count > 0
            all.indeterminate = count > 0 && count < exportable.length
            exportButton.disabled = exporting || count === 0
        }
        all.onchange = () => {
            const checked = all.checked
            selectedFlowExports.clear()
            for (const [id, choice] of selections) {
                choice.checked = checked
                if (checked) selectedFlowExports.add(id)
            }
            updateSelection()
        }
        controls.append(label, exportButton)
        controls.hidden = exportable.length === 0
        const rows = visible.map(flow => {
            const row = flowItem(flow, canEdit, canPublish)
            if (!canExportBlueprint(flow)) return row
            const choice = make('input', '')
            choice.type = 'checkbox'
            choice.className = 'flow-export-choice item-choice'
            choice.setAttribute('aria-label', 'Select ' + flow.name)
            choice.checked = selectedFlowExports.has(flow.id)
            choice.onchange = () => {
                if (choice.checked) selectedFlowExports.add(flow.id)
                else selectedFlowExports.delete(flow.id)
                updateSelection()
            }
            selections.set(flow.id, choice)
            row.prepend(choice)
            return row
        })
        updateSelection()
        library.replaceChildren(controls, ...rows)
        if(canEdit && deleted.length){
            const archive=document.createElement('details')
            archive.append(make('summary','Deleted blueprints'))
            for(const flow of deleted){
                const row=item(flow.name,flow.deleted+' UTC')
                row.append(actionButton('Recover',()=>post('/flows',{action:'recover',id:flow.id})))
                archive.append(consoleShell.line(row))
            }
            library.append(archive)
        }
    }
    groups.onchange=render
    filter.onchange=render
    render()
}
function flowItem(flow,canEdit,canPublish) {
    const count = (number,word) => number+' '+word+(number === 1 ? '' : 's')
    const detail = flow.compatibilityError ? 'Module unavailable'
        : flow.steps.nativeDraft ? 'Draft · '+count(flow.steps.blueprint.steps.length,'step')
        : Array.isArray(flow.steps) ? flow.steps.join(' → ') : count((flow.steps.blueprint?.steps || flow.steps.nodes).length,'connected step')
    const row = item(flow.name, [detail,...flowTags(flow),...(flow.in_use?['In use']:[])].join(" · "))
    row.id='saved-flow-'+flow.id
    row.tabIndex=-1
        const duplicate=async asFileDropFlow=>{
        const response=await post('/flows',{action:'duplicate',id:flow.id,asFileDropFlow})
        const result=await response.json()
        const created=deskAccess.flows.find(saved=>saved.id===result.id)
        const group=el('flowGroup')
        if(created && group.value && group.value!==flowGroup(created)){
            group.value=flowGroup(created)
            group.dispatchEvent(new Event('change'))
        }
        document.getElementById('saved-flow-'+result.id)?.focus()
    }
    if(canEdit)row.append(actionButton('Duplicate',()=>duplicate(false)))
    if(flow.steps.blueprint?.properties?.fields?.length) row.append(actionButton("Use template",()=>createFromTemplate(flow)))
    if(flow.steps.blueprint) row.append(actionButton('Open in editor',()=>{location.href='/blueprints/editor#'+flow.steps.blueprint.id}))
    const doc = flow.steps.blueprint
    if(canPublish && (!doc || doc.kind==="process"))
        row.append(actionButton('Duplicate as drop form',()=>duplicate(true)))
    if(canEdit && doc && doc.kind!=="drop" && !doc.read_only){
        const enabled = doc.enabled!==false
        row.append(actionButton(enabled?'Disable':'Enable',
            ()=>post('/flows',{action:'flow-state',uid:doc.id,enabled:!enabled})))
    }
    if(flow.steps.nativeDraft) row.append(actionButton('Compatibility details',()=>showText(flow.name,flow.steps.diagnostics.join('\n'))))
    if(flow.compatibilityError) row.append(actionButton('Compatibility details',()=>showText(flow.name,flow.compatibilityError)))
    row.append(actionButton('Export', () => {
        const blob = new Blob([JSON.stringify({name:flow.name, steps:flow.steps}, null, 2)], {type:'application/json'})
        const link = document.createElement('a')
        link.href = URL.createObjectURL(blob)
        link.download = flow.name + '.json'
        link.click()
        setTimeout(() => URL.revokeObjectURL(link.href), 1000)
    }))
    if (canExportBlueprint(flow))
        row.append(actionButton('Export blueprint',()=>window.exportDefinition(flow)))
    row.append(actionButton(flow.steps.blueprint ? 'Edit as text' : 'Edit', () => {
        if (!Array.isArray(flow.steps) && !flow.steps.blueprint) return window.editGraph(flow)
        const modal = document.createElement('dialog')
        const name = document.createElement('input')
        name.value = flow.name
        const area = document.createElement('textarea')
        area.rows = 14
        area.style.width = '100%'
        area.value = JSON.stringify(flow.steps.blueprint || flow.steps, null, 2)
        if(flow.steps.blueprint) name.readOnly=true
        const message = make('p', '')
        const field = (title, input) => { const label = make('label', title); label.append(input); return label }
        modal.append(make('h2','Edit blueprint'), field('Name', name), field(flow.steps.blueprint ? 'Noctiflux definition (JSON)' : 'Steps (JSON)', area), message,
            consoleShell.foot(actionButton('Cancel', () => modal.close()), actionButton('Save', async () => {
                try {
                    const definition=JSON.parse(area.value)
                    await post('/flows', flow.steps.blueprint ? {id:flow.id,version:flow.version,blueprint:definition} : {id:flow.id,version:flow.version,name:name.value,steps:definition})
                    modal.close()
                } catch (e) { message.textContent = e.message }
            })))
        document.body.append(modal)
        modal.onclose = () => modal.remove()
        modal.showModal()
    }))
    if(consoleArea(deskAccess,'Revisions')) row.append(actionButton('History', async () => {
        const response = await fetch('/revisions/'+flow.id)
        if (!response.ok) throw await refusal(response,'Could not load the revision history.')
        const rows = await response.json()
        if(!rows.length) return showText('History of '+flow.name,'No earlier revisions.')
        const modal=document.createElement('dialog')
        const message=make('p','')
        message.setAttribute('role','alert')
        modal.append(make('h2','Revision history'),message)
        for(const r of rows){
            const entry=item(r.name,'Revision '+r.revision)
            entry.append(actionButton('View',()=>showText(r.name,JSON.stringify(r.steps.blueprint||r.steps,null,2))),
                actionButton('Compare with current',()=>showText('Revision '+r.revision+' to current',compareRevision(r,flow))),
                actionButton('Restore',async()=>{
                    try{
                    const body=r.steps.failureRevision?{action:'restore-type',revision:r.revision}
                        :r.steps.blueprint?{blueprint:r.steps.blueprint}:{name:r.name,steps:r.steps}
                    await post('/flows',{id:flow.id,version:flow.version,...body})
                    modal.close()
                    }catch(error){message.textContent=error.message}
                }))
            modal.append(consoleShell.line(entry))
        }
        modal.append(consoleShell.foot(actionButton('Close',()=>modal.close())))
        document.body.append(modal);modal.onclose=()=>modal.remove();modal.showModal()
    }))
    if(canEdit)row.append(actionButton('Delete',()=>{
        if(flow.in_use)throw Error('You cannot delete a blueprint that is in use.')
        if(window.confirm('Delete “'+flow.name+'”? You can recover it from Deleted blueprints.')){
            return post('/flows',{action:'delete',id:flow.id,version:flow.version})
        }
    }))
    // The everyday buttons stay in view and the rest folds away.
    const everyday = [flow.steps.blueprint ? 'Open in editor' : 'Edit','Use template','Duplicate','Compatibility details']
    const buttons = [...row.querySelectorAll(':scope > button')]
    const shown = everyday.flatMap(title => buttons.filter(button => button.textContent === title))
    const rest = [...buttons.filter(button => !shown.includes(button)),window.auditObjectButton('Flow',flow.id)]
    row.append(...shown,consoleShell.moreMenu(...rest))
    return consoleShell.line(row)
}
function compareRevision(previous,current){
    const definition=flow=>({name:flow.name,steps:flow.steps.blueprint||flow.steps})
    return compareDefinitions(definition(previous),definition(current))
}
function compareDefinitions(previous,current){
    const changes=[]
    function visit(before,after,path){
        if(before===after) return
        const object=value=>value!==null && typeof value==='object'
        if(object(before)&&object(after)&&Array.isArray(before)===Array.isArray(after)){
            const keys=new Set([...Object.keys(before),...Object.keys(after)])
            for(const key of keys){
                const segment=key.replaceAll('~','~0').replaceAll('/','~1')
                visit(before[key],after[key],path+'/'+segment)
            }
        }else{
            changes.push(path)
            if(before!==undefined) changes.push('− '+JSON.stringify(before))
            if(after!==undefined) changes.push('+ '+JSON.stringify(after))
            changes.push('')
        }
    }
    visit(previous,current,'')
    return changes.join('\n')||'Identical definitions.'
}
function stepPercentage(value) {
    return (value/100).toLocaleString(undefined,{style:'percent',maximumFractionDigits:2})
}
function stepInfoText(info) {
    return Object.entries(info || {}).map(([name,value])=>{
        const text = typeof value === 'string' ? value : JSON.stringify(value)
        return (name==='ETA'?'Time remaining':name)+' · '+text
    })
}
function jobItem(job) {
    const files = consoleArea(deskAccess,'Files')
    const state = job.hold_until ? 'On hold until '+new Date(job.hold_until*1000).toLocaleString() : job.queueStatus || consoleLanguage.state(job.status)
    const row = item(job.display_name || job.name, [job.display_name && job.display_name!==job.name ? job.name : null,job.flow,job.stage].filter(Boolean).join(' · '))
    row.dataset.row = job.id
    const choice = queueFileSelection.checkbox(job)
    if (job.forced && job.status==='Queued') {
        const forced = make('small','Force processing enabled')
        row.append(forced)
    }
    if (choice) row.append(choice)
    if (job.step_percent > 0) {
        const progress = make('progress','')
        progress.max = 100
        progress.value = job.step_percent
        progress.setAttribute('aria-label',(job.stage || 'Current step')+' progress')
        const meter = make('div','')
        meter.className = 'step-progress'
        meter.append(progress,stepPercentage(job.step_percent))
        row.append(meter)
    }
    for (const line of stepInfoText(job.step_info)) {
        const detail = make('small',line)
        detail.className = 'step-info'
        row.append(detail)
    }
    if (job.thumbnail) {
        const preview = document.createElement('img')
        preview.src = '/thumbnail/' + encodeURIComponent(job.id)
        preview.alt = job.display_name || job.name
        row.prepend(preview)
    }
    if (files && !job.archived && job.status !== 'Stopping') {
        const active = ['Queued','Running'].includes(job.status)
        row.append(actionButton(active ? 'Cancel' : 'Reprocess', () =>
            post('/job-action',{id:job.id,action:active?'cancel':'retry'})))
    }
    const logs = consoleArea(deskAccess,'Log')
    if (files) row.append(actionButton('Details',()=>showJobViewer(job,'info')))
    if (logs) {
        row.append(actionButton('Log',()=>showJobViewer(job,'runner')))
        if (job.has_server_log) row.append(actionButton('Server log',()=>showJobViewer(job,'server')))
    }
    if(files && job.status==='Queued'){
        if(job.hold_until) row.append(actionButton('Release hold',()=>post('/job-action',{id:job.id,action:'unhold'})))
        row.append(actionButton('Process outside schedule',()=>post('/job-action',{id:job.id,action:'force'})),
            actionButton('Raise priority',()=>post('/job-action',{id:job.id,action:'priority',priority:100})))
    }
    if (job.has_output) {
        const link = make('a','Download result')
        link.href = '/output/'+job.id
        row.append(link)
    }
    consoleShell.line(row,[state,job.hold_until ? 'off' : {Complete:'good',Running:'busy',Stopping:'busy',Failed:'bad'}[job.status] || 'off'])
    if (files || logs) row.ondblclick = event => {
        if (event.target.closest('button,a,input,label')) return
        showJobViewer(job, logs && ['Running','Stopping'].includes(job.status) ? 'runner' : 'info')
    }
    return row
}
const queueFileSelection = (() => {
    const find = id => document.getElementById(id)
    const toolbar = find('queueFileActions')
    const dialog = find('queueFileDialog')
    const form = find('queueFileForm')
    const remove = find('queueRemove')
    const disk = find('queueDelete')
    const mark = find('queueMark')
    const move = find('queueMoveTop')
    const force = find('queueToggleForce')
    const status = find('queueFileStatus')
    const confirm = find('queueFileConfirm')
    const cancel = find('queueFileCancel')
    const acknowledge = find('queueFileAcknowledge')
    const error = find('queueFileError')
    const selected = new Map()
    let allowed = false
    let busy = false
    let pending

    function buttons() {
        const jobs = [...selected.values()]
        const pending = jobs.length > 0 && jobs.every(job => job.status === 'Queued' && !job.archived)
        remove.disabled = busy || !jobs.length
        disk.disabled = busy || !jobs.length || jobs.some(job => !job.can_delete_file)
        mark.disabled = busy || !jobs.length || jobs.some(job => job.archived || job.status === 'Complete')
        move.disabled = force.disabled = busy || !pending
        toolbar.hidden = !allowed || !jobs.length
        find('queueFileCount').textContent = jobs.length + ' selected'
    }

    function available(job) {
        return allowed && !['Running','Stopping'].includes(job.status)
    }

    function sync(data) {
        allowed = consoleArea(data,'Files') && data.role !== 'viewer'
        if (selected.size) {
            const current = new Map(data.jobs.filter(available).map(job => [job.id,job]))
            for (const id of selected.keys()) {
                if (current.has(id)) selected.set(id,current.get(id))
                else selected.delete(id)
            }
        }
        buttons()
    }

    function checkbox(job) {
        if (!available(job)) return null
        const label = make('label','')
        label.className = 'item-choice'
        const input = make('input','')
        input.type = 'checkbox'
        input.checked = selected.has(job.id)
        input.setAttribute('aria-label','Select ' + (job.display_name || job.name))
        input.onchange = () => {
            if (input.checked) selected.set(job.id,job)
            else selected.delete(job.id)
            buttons()
        }
        label.append(input)
        return label
    }

    function updateConfirm() {
        confirm.disabled = busy || (pending?.action === 'delete-files' && !acknowledge.checked)
    }

    function open(removeBytes) {
        const jobs = [...selected.values()]
        pending = {action:removeBytes ? 'delete-files' : 'remove-records', uids:jobs.map(job => job.id)}
        find('queueFileTitle').textContent = confirm.textContent = removeBytes ? 'Delete files' : 'Remove records'
        find('queueFileDescription').textContent = removeBytes
            ? 'Permanently delete the selected files and remove their queue records.'
            : 'Remove the selected queue records and their private job copies.'
        find('queueFileList').replaceChildren(...jobs.map(job => make('li',job.display_name || job.name)))
        find('queueFileAcknowledgement').hidden = !removeBytes
        acknowledge.checked = false
        error.textContent = ''
        updateConfirm()
        dialog.showModal()
        cancel.focus()
    }

    async function applyAction(action, message) {
        if (busy) return
        busy = true
        buttons()
        status.hidden = true
        try {
            await post('/job-action',{action,uids:[...selected.keys()]})
            selected.clear()
            status.textContent = message
            status.hidden = false
        } catch (failure) {
            find('error').textContent = failure.message
        } finally {
            busy = false
            buttons()
            void refresh().catch(failure => { find('error').textContent = failure.message })
        }
    }

    mark.onclick = () => applyAction('mark-processed','Selected files marked as processed.')
    move.onclick = () => applyAction('move-to-top','Selected files moved to the top of the queue.')
    force.onclick = () => applyAction('toggle-force','Force processing updated for the selected files.')
    remove.onclick = () => open(false)
    disk.onclick = () => open(true)
    cancel.onclick = () => dialog.close()
    acknowledge.onchange = updateConfirm
    dialog.oncancel = event => { if (busy) event.preventDefault() }
    form.onsubmit = async event => {
        event.preventDefault()
        if (confirm.disabled) return
        busy = cancel.disabled = true
        updateConfirm()
        error.textContent = ''
        try {
            const response = await fetch('/job-action',{method:'POST',headers:{'Content-Type':'application/json'},
                body:JSON.stringify(pending)})
            if (!response.ok) {
                const result = await response.json().catch(() => null)
                throw Error(result?.error || 'The selected files could not be removed.')
            }
            selected.clear()
            dialog.close()
        } catch (failure) {
            error.textContent = failure.message
        } finally {
            busy = cancel.disabled = false
            updateConfirm()
            void refresh().catch(failure => { find('error').textContent = failure.message })
        }
    }
    return {sync,checkbox,selected:()=>[...selected.keys()]}
})()

const queueViews = (() => {
    const field = id => document.getElementById(id)
    const form = field('queueFilterForm')
    const filters = field('queueFilters')
    const tabs = [...field('queueViewTabs').querySelectorAll('button')]
    const library = field('queueSearchLibrary')
    const agent = field('queueSearchAgent')
    const flow = field('queueSearchFlow')
    const period = field('queueSearchPeriod')
    const advanced = field('queueAdvancedToggle')
    const rescan = field('queueRescan')
    const scanStatus = field('queueRescanStatus')
    const statusNames = {'0':'Queued','1':'Complete','2':'Running','4':'Failed','-2':'Disabled','-3':'On hold','-1':'Out of schedule'}
    let tab = '0'
    let searchMode = false
    let applied = {}
    let canRescan = false
    const PAGE = 100
    let shown = PAGE
    const more = actionButton('Show more',()=>{ shown += PAGE; reload() })
    more.className = 'queue-more'
    more.hidden = true
    field('jobs').after(more)

    function completedView() {
        return tab === '1' || tab === '4'
    }

    function query() {
        if (field('queue').hidden && location.hash !== '#queue') return '?jobs=view' + (field('dashboard').hidden ? '' : '&dashboard=1')
        return '?' + new URLSearchParams({jobs:'view',shown,queue:'1',status:tab,...applied}).toString()
    }

    function updateControls() {
        rescan.hidden = scanStatus.hidden = !canRescan || tab !== '0' || applied.advanced === '1'
        advanced.setAttribute('aria-pressed',String(searchMode))
        field('queueSearchLabel').textContent = searchMode ? 'Path' : 'Filename or path'
        for (const label of form.querySelectorAll('.queue-completed-filter')) label.hidden = searchMode || !completedView()
        for (const label of form.querySelectorAll('.queue-advanced')) label.hidden = !searchMode
        for (const label of form.querySelectorAll('.queue-custom-period')) {
            label.hidden = !searchMode || period.value !== 'custom'
            label.querySelector('input').required = !label.hidden
        }
        field('queueSearchLimit').required = searchMode
        for (const button of tabs) button.setAttribute('aria-pressed',
            String(applied.advanced !== '1' && button.dataset.status===tab))
    }

    function periodValues() {
        const value = period.value
        if (!value) return {}
        const now = new Date()
        if (value === '24' || value === '72') {
            return {fromdate:new Date(now.getTime()-Number(value)*3600000).toISOString(),todate:now.toISOString()}
        }
        if (value === 'custom') {
            const start = new Date(field('queueSearchFrom').value+'T00:00:00')
            const end = new Date(field('queueSearchTo').value+'T23:59:59')
            if (!Number.isFinite(start.getTime()) || !Number.isFinite(end.getTime()) || start > end) {
                throw Error('Choose a valid date range.')
            }
            return {fromdate:start.toISOString(),todate:end.toISOString()}
        }
        const offset = Number(value === 'yesterday')
        const start = new Date(now.getFullYear(),now.getMonth(),now.getDate()-offset)
        const end = new Date(now.getFullYear(),now.getMonth(),now.getDate()-offset,23,59,59)
        return {fromdate:start.toISOString(),todate:end.toISOString()}
    }

    function reload() {
        updateControls()
        const error = field('queueViewError')
        error.textContent = ''
        void refresh().catch(failure => { error.textContent = failure.message })
    }

    for (const button of tabs) button.onclick = () => {
        tab = button.dataset.status
        shown = PAGE
        if (applied.advanced === '1') applied = {}
        if (!completedView()) {
            for (const name of ['sortby','agent','flowname']) delete applied[name]
        }
        searchMode = false
        reload()
    }
    advanced.onclick = () => { searchMode = !searchMode; updateControls() }
    rescan.onclick = async () => {
        rescan.disabled = true
        scanStatus.textContent = 'Requesting a library scan…'
        try {
            const reply = await post('/queue-rescan',{})
            const {requested:count, paused} = await reply.json()
            scanStatus.textContent = paused ? 'Library scanning is paused.' :
                count === 0 ? 'No enabled libraries to scan.' :
                count === 1 ? 'Rescan requested for 1 library.' : 'Rescan requested for '+count+' libraries.'
        } catch (error) {
            scanStatus.textContent = error.message
        } finally {
            rescan.disabled = false
        }
    }
    period.onchange = updateControls
    field('queueSearchClear').onclick = () => {
        form.reset()
        applied = {}
        shown = PAGE
        reload()
    }
    form.onsubmit = event => {
        event.preventDefault()
        shown = PAGE
        const text = field('queueSearchText').value.trim()
        try {
            applied = searchMode ? {advanced:'1',status:field('queueAdvancedStatus').value,
                path:text,library:library.value,limit:field('queueSearchLimit').value,...periodValues()} :
                {filter:text,library:library.value}
            if (!searchMode && completedView()) {
                Object.assign(applied,{agent:agent.value,flowname:flow.value,sortby:field('queueSearchSort').value})
            }
            reload()
        } catch (error) {
            field('queueViewError').textContent = error.message
        }
    }

    function updateChoices(select, items, placeholder, key) {
        const selected = select.value
        if (selected && !items.some(item=>item.uid===selected)) delete applied[key]
        const values = [['',placeholder],...items.map(item=>[item.uid,item.name])]
        if (JSON.stringify(values) !== JSON.stringify([...select.options].map(option=>[option.value,option.text]))) {
            select.replaceChildren(...values.map(([value,name])=>new Option(name,value)))
            if (values.some(([value])=>value===selected)) select.value = selected
        }
    }

    function apply(data) {
        const state = data.queueView
        filters.hidden = !consoleArea(data,'Files')
        canRescan = consoleArea(data,'Files') && data.role !== 'viewer'
        updateControls()
        if (!state) return data.jobs
        more.hidden = state.rows.length >= state.total
        more.textContent = 'Show more ('+state.rows.length+' of '+state.total+')'
        updateChoices(library,state.libraries,'All libraries','library')
        updateChoices(agent,state.agents,'All agents','agent')
        updateChoices(flow,state.flows,'All blueprints','flowname')
        for (const button of tabs) {
            const count = state.counts[button.dataset.status] || 0
            const number = button.querySelector('small')
            number.textContent = String(count)
            button.setAttribute('aria-label',button.childNodes[0].textContent.trim()+', '+count)
        }
        const jobs = new Map(data.jobs.map(job=>[job.id,job]))
        return state.rows.flatMap(row => {
            const job = jobs.get(row.id)
            return job ? [{...job,queueStatus:statusNames[row.status]}] : []
        })
    }

    // Another page links straight to one of the lists.
    function open(status) {
        shown = PAGE
        applied = {}
        form.reset()
        searchMode = false
        tab = status
        updateControls()
    }

    return {query,apply,open,emptyMessage:()=>Object.values(applied).some(value=>value && value!=='0')
        ? 'No files match these filters.' : 'No files in this view.'}
})()

function updateSettings(settings) {
    const custom = Array.isArray(deskAccess.permissions)
    el('pause').hidden = !consoleArea(deskAccess,'PauseProcessing')
    el('runners').closest('label').hidden = custom
    el('scanWhenPaused').closest('label').hidden = custom
    el('pause').textContent = settings.paused ? 'Resume queue' : 'Pause queue'
    // Leave the field alone while someone is typing in it.
    if (document.activeElement !== el('runners')) el('runners').value = settings.runners
    el('scanWhenPaused').checked = Boolean(settings.scanWhenPaused)
    const save = async options => {
        try { await post('/settings',custom ? options : {...options,runners:Number(el('runners').value)}) }
        catch (error) { el('error').textContent=error.message }
    }
    el('pause').onclick = () => save({paused:!settings.paused})
    el('runners').onchange = () => save()
    el('scanWhenPaused').onchange = event => save({scanWhenPaused:event.target.checked})
    el('restoreDefaults').onclick = ()=>{
        const dialog=make('dialog','')
        const replace=make('input','')
        replace.type='checkbox'
        replace.style.width='auto'
        const label=make('label','Also put back the ones I changed')
        label.prepend(replace)
        const status=make('p','')
        status.setAttribute('role','alert')
        const restore=actionButton('Add',async()=>{
            restore.disabled=true
            try{
                await post('/flows',{action:'restore-defaults',replaceExisting:replace.checked})
                dialog.close()
            }catch(error){status.textContent=error.message}
            finally{restore.disabled=false}
        })
        dialog.append(make('h2','Add starter blueprints'),make('p','Adds the ready-made blueprints that are missing, such as Video to HEVC and Music to MP3.'),label,status,consoleShell.foot(actionButton('Cancel',()=>dialog.close()),restore))
        document.body.append(dialog)
        dialog.onclose=()=>dialog.remove()
        dialog.showModal()
    }
    el('importFlow').onchange = async event => {
        try {
            const flow = JSON.parse(await event.target.files[0].text())
            const isNative = flow.format === 'noctiflux.blueprint'
            await post('/flows',isNative ? {action:'definition-import',document:flow} : {name:flow.name,steps:flow.steps})
        } catch (error) { el('error').textContent=error.message }
        event.target.value=''
    }
}
function identityControls(data) {
    const bar=el('identity'), account=JSON.stringify([data.user,data.role,data.permissions,data.secured])
    if (bar.dataset.account===account) return
    bar.dataset.account=account
    const admin=data.role==='admin'
    // Each entry: icon, label, whether this account may use it, what it opens.
    const sections={
        'Appearance':[['theme','Look and density',true,()=>window.lookPage.open()],['language','Language',true,()=>window.consoleLanguage.open()]],
        'Processing setup':[
            ['machine','Processing agents',consoleArea(data,'Agents',admin),editProcessingAgents],
            ['plug','Integrations',consoleArea(data,'Plugins',admin),showPluginManager],
            ['play','Media connections',admin,editMediaConnections],
            ['bench','Workshop',admin,editWorkshop],
            ['link','Draftboard connections',admin,editDraftboard],
            ['box','Docker Mods',consoleArea(data,'DockerMods',admin),editDockerMods],
        ],
        'Shared values':[
            ['braces','Variables',consoleArea(data,'Variables',admin),()=>editConsoleCatalog('variable')],
            ['tag','Tags',consoleArea(data,'Tags',admin),()=>editConsoleCatalog('tag')],
            ['history','Blueprint revisions',Array.isArray(data.permissions) && consoleArea(data,'Revisions'),showRevisionCatalog],
        ],
        'Access and security':[
            ['shield','Sign-in settings',admin,editSignInSettings],
            ['globe','Network access',admin,editAccessRules],
            ['key','API settings',admin,editApiSettings],
            ['box','Settings file',admin,showSettingsFile],
            ['lines','Audit log',admin,()=>window.openAudit()],
        ],
        'Server':[
            ['tools','Server maintenance',admin,editMaintenance],
            ['archive','Backups',admin,editBackups],
            ['machine','Monitoring',admin,()=>window.editMonitoring()],
            ['mail','Email settings',admin,editEmailSettings],
            ['libraries','File server',admin,editFileServer],
            ['lines','Server and agent logs',consoleArea(data,'Log',admin),showServiceLogs],
            ['settings','Logging settings',admin,editLoggingSettings],
        ],
    }
    for (const [title,entries] of Object.entries(sections)) {
        sections[title]=entries.filter(entry=>entry[2]).map(([icon,label,,open])=>[icon,actionButton(label,open)])
    }
    const own=[]
    if (data.secured) {
        own.push(['machine',actionButton('My devices',showMyDevices)])
        if (data.localAccount) own.push(['key',actionButton('Change password',editOwnPassword)],['key',actionButton('Two-step sign-in and passkeys',()=>window.editSignIn())])
        if (data.oidcAccount) own.push(['user',actionButton('Sign-in identity',showSignInIdentity)])
        const form=document.createElement('form')
        form.method='post'
        form.action='/logout'
        form.append(make('button','Sign out'))
        own.push(['leave',form])
    }
    consoleShell.settings(sections,own,data.user)
}

async function showMyDevices() {
    const dialog = document.createElement('dialog')
    dialog.setAttribute('aria-label','My devices')
    const list = document.createElement('div')
    const feedback = make('p','')
    feedback.setAttribute('role','alert')
    const everyoneElse = actionButton('Sign out all other devices',()=>end('others'))
    async function load() {
        const response = await fetch('/my-devices', {cache:'no-store'})
        if (!response.ok) throw Error('Could not load your devices')
        const devices = await response.json()
        list.replaceChildren(...devices.map(device => {
            const when = value => new Date(value*1000).toLocaleString()
            const row = item(device.device+(device.current ? ' (this device)' : ''),
                `${device.address} · signed in ${when(device.opened)} · last used ${when(device.seen)}`)
            if (!device.current) {
                const button = actionButton('Sign out',()=>end(device.id))
                button.setAttribute('aria-label','Sign out '+device.device+' at '+device.address)
                row.append(button)
            }
            return consoleShell.line(row)
        }))
        everyoneElse.hidden = devices.every(device=>device.current)
    }
    async function end(target) {
        feedback.textContent = ''
        try {
            await post('/my-devices',{end:target})
            await load()
        } catch (error) {
            feedback.textContent = error.message
        }
    }
    dialog.append(make('h2','My devices'),list,feedback,consoleShell.foot(actionButton('Close',()=>dialog.close()),null,everyoneElse))
    dialog.onclose = () => dialog.remove()
    try {
        await load()
    } catch (error) {
        feedback.textContent = error.message
    }
    document.body.append(dialog)
    dialog.showModal()
}

async function showSignInIdentity() {
    const response = await fetch('/oidc-identity', {cache:'no-store'})
    if (!response.ok) throw await refusal(response,'Could not load these settings.')
    const identity = await response.json()
    const dialog = document.createElement('dialog')
    dialog.setAttribute('aria-label','Sign-in identity')
    dialog.append(make('h2','Sign-in identity'))
    for (const [key,title] of Object.entries({issuer:'OpenID Connect issuer',subject:'OpenID Connect subject'})) {
        const field = document.createElement('input')
        field.readOnly = true
        field.value = identity[key]
        field.onfocus = () => field.select()
        const label = make('label',title)
        label.append(field)
        dialog.append(label)
    }
    dialog.append(consoleShell.foot(actionButton('Close',()=>dialog.close())))
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
}

async function showPluginManager() {
    const dialog = document.createElement('dialog')
    dialog.setAttribute('aria-label','Integrations')
    dialog.className = 'plugin-manager'
    const search = document.createElement('input')
    search.type = 'search'
    search.setAttribute('aria-label','Search integrations')
    search.placeholder = 'Search integrations'
    const integrations = document.createElement('ul')
    const commands = document.createElement('ul')
    const commandsTitle = make('h3','Command plugins')
    const status = make('p','')
    status.setAttribute('role','status')
    const response = await fetch('/console-plugins',{cache:'no-store'})
    if (!response.ok) throw Error('Could not load integrations')
    const model = await response.json()
    const packages = model.packages || []
    const operations = model.operations || []
    const render = () => {
        const query = search.value.trim().toLowerCase()
        integrations.replaceChildren(...packages.filter(item => item.name.toLowerCase().includes(query)).map(item => {
            const row = make('li', '')
            row.append(make('span', item.name))
            if (item.configurable) row.append(actionButton('Settings',()=>editPluginSettings(item.filename)))
            return row
        }))
        const shown = operations.filter(name => name.toLowerCase().includes(query))
        commands.replaceChildren(...shown.map(name => make('li',name)))
        commandsTitle.hidden = commands.hidden = !shown.length
        status.textContent = integrations.children.length || shown.length ? '' : 'Nothing matches.'
    }
    search.oninput = render
    render()
    dialog.append(make('h2','Integrations'),search,integrations,commandsTitle,commands,status,
        consoleShell.foot(actionButton('Close',()=>dialog.close())))
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
}

function settingLabel(name) {
    const words = name.replace(/([a-z])([A-Z])/g,'$1 $2').replaceAll('_',' ').toLowerCase()
        .replace(/\b(url|api|id|smtp|ssl|tls)\b/g,word=>word.toUpperCase())
    return words.charAt(0).toUpperCase()+words.slice(1)
}

async function editPluginSettings(filename) {
    const route = '/console-plugin-settings/'+encodeURIComponent(filename)
    const response = await fetch(route,{cache:'no-store'})
    if (!response.ok) throw Error('Could not load plugin settings')
    const model = await response.json()
    const dialog = document.createElement('dialog')
    dialog.className = 'plugin-manager'
    const title = model.name+' settings'
    dialog.setAttribute('aria-label',title)
    const form = document.createElement('form')
    const fields = new Map()
    const status = make('p','')
    status.setAttribute('role','alert')
    const save = make('button','Save')
    const close = actionButton('Close',()=>dialog.close())
    close.type = 'button'
    const reset = actionButton('Clear settings',()=>{
        if (window.confirm('Clear the saved settings for '+model.name+'?')) persist({reset:true})
    })
    reset.type = 'button'

    for (const {name,kind,required} of model.fields) {
        const label = settingLabel(name)
        if (kind === 'mapping') {
            const group = document.createElement('fieldset')
            const rows = document.createElement('div')
            const pairs = []
            const add = (existing={}) => {
                const row = document.createElement('div')
                row.className = 'plugin-path-pair'
                const source = document.createElement('input')
                const target = document.createElement('input')
                source.value = existing.Key ?? ''
                target.value = existing.Value ?? ''
                const sourceLabel = make('label','Source path')
                const targetLabel = make('label','Agent path')
                sourceLabel.append(source)
                targetLabel.append(target)
                const pair = [source, target, existing.Value === null]
                const remove = actionButton('Remove mapping',()=>{
                    pairs.splice(pairs.indexOf(pair),1)
                    row.remove()
                })
                remove.type = 'button'
                row.append(sourceLabel,targetLabel,remove)
                pairs.push(pair)
                rows.append(row)
            }
            const addPair = actionButton('Add mapping',()=>add())
            addPair.type = 'button'
            for (const pair of model.values[name] || []) add(pair)
            group.append(make('legend',label),rows,addPair)
            form.append(group)
            fields.set(name,()=>pairs.map(([source,target,wasNull])=>({Key:source.value,Value:wasNull && !target.value ? null : target.value})))
        } else {
            const input = document.createElement('input')
            input.type = {text:'text',boolean:'checkbox',password:'password'}[kind]
            if (kind === 'boolean') input.checked = Boolean(model.values[name])
            else if (kind === 'password') {
                input.autocomplete = 'new-password'
                input.placeholder = model.stored.includes(name) ? 'Saved' : ''
                input.required = required && !model.stored.includes(name)
            } else {
                input.value = model.values[name] || ''
                input.required = required
            }
            const field = make('label',label)
            field.append(input)
            form.append(field)
            fields.set(name,()=>kind === 'boolean' ? input.checked : kind === 'password' && !input.value ? undefined : input.value)
        }
    }
    const entered = () => Object.fromEntries([...fields].map(([name,read])=>[name,read()]).filter(([,value])=>value!==undefined))
    async function persist(body) {
        save.disabled = reset.disabled = true
        try {
            await post(route,body)
            dialog.close()
        } catch (error) {
            status.textContent = error.message
        } finally {
            save.disabled = reset.disabled = false
        }
    }
    form.onsubmit = event => {
        event.preventDefault()
        return persist({values:entered()})
    }
    if (model.testable) {
        const attempt = actionButton('Save and send a test',async ()=>{
            if (!form.reportValidity()) return
            save.disabled = reset.disabled = attempt.disabled = true
            status.textContent = 'Sending…'
            try {
                const answer = await (await post(route,{values:entered(),test:true})).json()
                status.textContent = answer.test === 'Delivered' ? 'Sent. Check whether it arrived.' : 'Saved, but not sent: '+answer.test
            } catch (error) {
                status.textContent = error.message
            } finally {
                save.disabled = reset.disabled = attempt.disabled = false
            }
        })
        attempt.type = 'button'
        form.append(status,consoleShell.foot(close,save,attempt,reset))
    } else form.append(status,consoleShell.foot(close,save,reset))
    dialog.append(make('h2',title),...(model.hint ? [make('p',model.hint)] : []),form)
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
}

const serviceLogLevels = {DEBUG:'Debug', INFO:'Information', WARNING:'Warning', ERROR:'Error', CRITICAL:'Critical'}

async function showServiceLogs() {
    const dialog = document.createElement('dialog')
    dialog.className = 'service-log-dialog'
    dialog.setAttribute('aria-label','Server and agent logs')
    const form = document.createElement('form')
    form.className = 'filter-bar'
    const source = document.createElement('select'), file = document.createElement('select')
    const level = document.createElement('select'), filter = document.createElement('input')
    const higher = document.createElement('input')
    filter.type = 'search'
    filter.maxLength = 512
    higher.type = 'checkbox'
    higher.checked = true
    level.add(new Option('All levels',''))
    for (const [key,label] of Object.entries(serviceLogLevels)) level.add(new Option(label,key))
    const label = (title,input) => {
        input.setAttribute('aria-label',title)
        const field = make('label',title)
        field.append(input)
        return field
    }
    const status = make('p','')
    status.setAttribute('role','status')
    const output = make('pre','')
    output.setAttribute('aria-label','Log entries')
    const download = make('a','Download log')
    download.className = 'button'
    const search = make('button','Search')
    let files = [], generation = 0
    async function read() {
        const current = ++generation
        output.textContent = ''
        download.hidden = search.disabled = !file.value
        if (!file.value) {
            status.textContent = 'No logs available.'
            return
        }
        const url = '/server-logs/'+encodeURIComponent(file.value)
        download.href = url+'/download'
        try {
            const query = new URLSearchParams({q:filter.value,level:level.value,higher:higher.checked ? '1' : '0'})
            const response = await fetch(url+'?'+query,{cache:'no-store'})
            if (!response.ok) throw Error('Could not load the selected log.')
            const result = await response.json()
            if (current !== generation) return
            output.textContent = result.entries.map(row=>row.time+' ['+row.level+'] '+row.logger+': '+row.message).join('\n')
            status.textContent = result.matches === 0 ? 'No matching entries.'
                : 'Showing '+result.entries.length+' of '+result.matches+' entries.'
        } catch (error) {
            if (current === generation) status.textContent = error.message
        }
    }
    function selectFiles() {
        const selected = file.value
        const matching = files.filter(entry=>!source.value || entry.source === source.value)
        file.replaceChildren(...matching.map(entry=>new Option(entry.id,entry.id)))
        if (matching.some(entry=>entry.id === selected)) file.value = selected
        return read()
    }
    async function refreshFiles() {
        const response = await fetch('/server-logs',{cache:'no-store'})
        if (!response.ok) throw Error('Could not load the log catalog.')
        files = await response.json()
        const selected = source.value
        const sources = [...new Set(files.map(entry=>entry.source))].sort()
        source.replaceChildren(new Option('All sources',''),...sources.map(name=>new Option(name,name)))
        if (sources.includes(selected)) source.value = selected
        await selectFiles()
    }
    source.onchange = selectFiles
    file.onchange = read
    form.onsubmit = event => {event.preventDefault();read()}
    form.append(label('Source',source),label('Log file',file),label('Search text',filter),label('Severity',level),
        label('Include higher severity',higher),search)
    dialog.append(make('h2','Server and agent logs'),form,status,output,
        consoleShell.foot(actionButton('Close',()=>dialog.close()),null,actionButton('Refresh',refreshFiles),download))
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
    try { await refreshFiles() } catch (error) { status.textContent = error.message }
}

async function editLoggingSettings() {
    const response = await fetch('/logging-settings',{cache:'no-store'})
    if (!response.ok) throw await refusal(response,'Could not load these settings.')
    const configuration = await response.json()
    const dialog = document.createElement('dialog')
    dialog.setAttribute('aria-label','Logging settings')
    const form = document.createElement('form')
    const fields = {}
    const labels = {level:'Minimum severity',retentionDays:'Log retention in days',
        jobRetentionDays:'Library file log retention in days',logEveryRequest:'Log every request',
        verboseLibraries:'Verbose library logging',logQueueMessages:'Log queue actions'}
    for (const [key,title] of Object.entries(labels)) {
        const input = document.createElement(key === 'level' ? 'select' : 'input')
        if (key === 'level') {
            for (const [level,name] of Object.entries(serviceLogLevels)) input.add(new Option(name,level))
            input.value = configuration.level
        } else if (key === 'retentionDays' || key === 'jobRetentionDays') {
            input.type = 'number'
            input.min = '0'
            input.max = '2147483647'
            input.required = true
            input.value = configuration[key]
        } else {
            input.type = 'checkbox'
            input.checked = configuration[key]
        }
        const label = make('label',title)
        label.append(input)
        form.append(label)
        fields[key] = input
    }
    const status = make('p','')
    status.setAttribute('role','alert')
    const save = make('button','Save')
    const cancel = actionButton('Cancel',()=>dialog.close())
    cancel.type = 'button'
    form.append(status,consoleShell.foot(cancel,save))
    form.onsubmit = async event => {
        event.preventDefault()
        save.disabled = true
        try {
            const values = Object.fromEntries(Object.entries(fields).map(([key,field])=>[key,
                field.type === 'checkbox' ? field.checked : field.type === 'number' ? field.valueAsNumber : field.value]))
            await post('/logging-settings',values)
            dialog.close()
        } catch (error) {status.textContent = error.message}
        finally {save.disabled = false}
    }
    dialog.append(make('h2','Logging settings'),form)
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
}

async function showRevisionCatalog() {
    const response = await fetch('/console-revision-flows')
    if (!response.ok) throw Error('Could not load the blueprint catalog')
    const rows = await response.json()
    const list = document.createDocumentFragment()
    for (const flow of rows) {
        list.append(actionButton(flow.name,async()=>{
            const history = await fetch('/revisions/'+flow.id)
            if (!history.ok) throw Error('Could not load revisions')
            const revisions = document.createDocumentFragment()
            for (const revision of await history.json()) {
                revisions.append(actionButton('Revision '+revision.revision,()=>showText(revision.name,
                    JSON.stringify(revision.steps.blueprint || revision.steps,null,2))))
            }
            showText('History of '+flow.name,revisions.childNodes.length ? revisions : 'No earlier revisions.')
        }))
    }
    showText('Blueprint revisions',list.childNodes.length ? list : 'No saved blueprints.')
}

async function editConsoleCatalog(kind) {
    const endpoint = '/console-catalog/'+kind
    const title = kind === 'variable' ? 'Variables' : 'Tags'
    const fields = kind === 'variable' ? ['name','value'] : ['name','description','icon']
    const dialog = document.createElement('dialog')
    dialog.setAttribute('aria-label',title)
    const list = document.createElement('div')
    async function load() {
        const response = await fetch(endpoint,{cache:'no-store'})
        if (!response.ok) throw Error('Could not load '+title.toLowerCase())
        const rows = await response.json()
        list.replaceChildren(...rows.map(entry=>{
            const row = item(entry.name,kind === 'tag' ? entry.description || '' : '')
            const change = actionButton('Edit',()=>edit(entry))
            change.setAttribute('aria-label','Edit '+entry.name)
            row.append(change)
            return consoleShell.line(row)
        }))
        if (!rows.length) list.append(make('p',kind === 'variable' ? 'No variables yet.' : 'No tags yet.'))
    }
    function edit(entry) {
        const popup = document.createElement('dialog')
        popup.setAttribute('aria-label',entry ? 'Edit '+kind : 'New '+kind)
        const form = document.createElement('form')
        const inputs = {}
        for (const key of fields) {
            const input = document.createElement('input')
            input.value = entry?.[key] || ''
            input.required = key === 'name'
            const label = make('label',key[0].toUpperCase()+key.slice(1))
            label.append(input)
            form.append(label)
            inputs[key] = input
        }
        const status = make('p','')
        status.setAttribute('role','alert')
        const save = make('button','Save')
        const cancel = actionButton('Cancel',()=>popup.close())
        cancel.type = 'button'
        async function submit(body) {
            save.disabled = true
            try {
                await post(endpoint,body)
                await load()
                popup.close()
            } catch (error) { status.textContent = error.message }
            finally { save.disabled = false }
        }
        form.onsubmit = event => {
            event.preventDefault()
            submit({uid:entry?.uid,...Object.fromEntries(fields.map(key=>[key,inputs[key].value]))})
        }
        const remove = entry && actionButton('Delete',()=>{
            if (window.confirm('Delete “'+entry.name+'”?')) return submit({action:'delete',uid:entry.uid})
        })
        form.append(status,consoleShell.foot(cancel,save,remove))
        popup.append(make('h2',entry ? 'Edit '+kind : 'New '+kind),form)
        popup.onclose = () => popup.remove()
        document.body.append(popup)
        popup.showModal()
    }
    await load()
    dialog.append(consoleShell.head(title,actionButton('New '+kind,()=>edit(null))),list,consoleShell.foot(actionButton('Close',()=>dialog.close())))
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
}

async function editMediaConnections() {
    const response = await fetch('/media-connections')
    if (!response.ok) throw await refusal(response,'Could not load these settings.')
    const configs = await response.json(), dialog = document.createElement('dialog')
    const service = document.createElement('select'), mappings = make('div',''), error = make('p','')
    for (const name of Object.keys(configs)) service.add(new Option(name,name))
    function field(labelText, control) {
        const label = make('label',labelText)
        label.append(control)
        return label
    }
    const server = document.createElement('input'), token = document.createElement('input')
    const credentialLabel = field('Access token',token)
    const ignoreCertificate = document.createElement('input')
    ignoreCertificate.type = 'checkbox'
    const certificateLabel = field('Ignore certificate errors',ignoreCertificate)
    const embyUser = document.createElement('input')
    const embyUserLabel = field('Username',embyUser)
    server.type = 'url'
    token.type = 'password'
    token.autocomplete = 'new-password'
    function addMapping(pair = {}) {
        const row = make('div',''), key = document.createElement('input'), value = document.createElement('input')
        key.value = pair.Key || ''
        value.value = pair.Value || ''
        row.append(field('From',key), field('To',value), actionButton('Remove',()=>row.remove()))
        row.className = 'manual-variable'
        mappings.append(row)
    }
    function selectService() {
        const config = configs[service.value]
        certificateLabel.hidden = service.value !== 'Plex'
        embyUserLabel.hidden = !['Emby','Kodi','Navidrome'].includes(service.value)
        embyUser.value = config.user || ''
        ignoreCertificate.checked = Boolean(config.ignore_certificate_errors)
        server.value = config.server_url
        token.value = ''
        const secret = {Radarr:'API key',Sonarr:'API key',Lidarr:'API key',Readarr:'API key',Kodi:'Password',Navidrome:'Password',Audiobookshelf:'API key'}[service.value] || 'Access token'
        credentialLabel.firstChild.textContent = secret
        token.placeholder = config.has_token ? 'Saved ' + (secret === 'API key' ? secret : secret.toLowerCase()) : ''
        mappings.replaceChildren()
        for (const pair of config.mapping) addMapping(pair)
        error.textContent = ''
    }
    async function save(reset) {
        const body = {service:service.value, reset}
        if (!reset) {
            if (service.value === 'Plex') body.ignore_certificate_errors = ignoreCertificate.checked
            if (!embyUserLabel.hidden) body.user = embyUser.value
            body.server_url = server.value
            if (token.value) body.access_token = token.value
            body.mapping = Array.from(mappings.children, row => {
                const [key,value] = row.querySelectorAll('input')
                return {Key:key.value, Value:value.value}
            })
        }
        try { await post('/media-connections',body); dialog.close() }
        catch (err) { error.textContent = err.message }
    }
    service.onchange = selectService
    selectService()
    dialog.append(make('h2','Media connections'), field('Service',service), field('Server URL',server),
        credentialLabel, embyUserLabel, certificateLabel, make('h3','Path mappings'), mappings, actionButton('Add mapping',()=>addMapping()),
        error, consoleShell.foot(actionButton('Cancel',()=>dialog.close()), actionButton('Save',()=>save(false)),
            actionButton('Use environment settings',()=>save(true))))
    dialog.onclose = ()=>dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
}

async function showSettingsFile() {
    const response = await fetch('/settings-file', {cache:'no-store'})
    if (!response.ok) throw await refusal(response,'Could not load the settings file.')
    const dialog = document.createElement('dialog'), body = make('div',''), notice = make('p','')
    dialog.setAttribute('aria-label','Settings file')
    notice.setAttribute('role','status')
    function draw(state) {
        body.replaceChildren(make('p',state.path ? 'The file ' + state.path + ' is applied each time the server starts. An entry is applied when it is new or has changed there.'
            : 'Set NOCTIFLUX_SETTINGS_FILE to the path of a YAML file to set up variables, integrations, blueprints and libraries from it.'))
        const wrong = state.entries.filter(entry => entry.problem), list = make('ul','')
        for (const entry of wrong) list.append(make('li',entry.name + ': ' + entry.problem))
        if (state.path) body.append(make('p',`${state.entries.length - wrong.length} entries are applied` + (wrong.length ? `, ${wrong.length} have a problem:` : '.')), list)
        again.hidden = !state.path
    }
    const again = actionButton('Apply the file now', async () => {
        again.disabled = true
        try { const state = await (await post('/settings-file',{})).json(); draw(state); notice.textContent = state.done ? `${state.done} entries were new or changed.` : 'Nothing has changed.' }
        catch (error) { notice.textContent = error.message }
        finally { again.disabled = false }
    })
    const save = make('a','Download current settings')
    save.className = 'button'
    save.href = '/settings-file/export'
    save.download = 'noctiflux.yaml'
    draw(await response.json())
    dialog.append(make('h2','Settings file'),body,make('p','The download leaves out accounts. In place of each password of an integration it has the name of an environment variable. The values of variables are in it.'),notice,consoleShell.foot(actionButton('Close',()=>dialog.close()),null,save,again))
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
}

async function editApiSettings() {
    const response = await fetch('/api-settings', {cache:'no-store'})
    if (!response.ok) throw Error('Could not load API settings')
    const settings = await response.json()
    const dialog = document.createElement('dialog')
    const enabled = document.createElement('input')
    enabled.type = 'checkbox'
    enabled.checked = settings.enabled
    const enabledLabel = make('label','Enabled')
    enabledLabel.prepend(enabled)
    const token = document.createElement('input')
    token.type = 'password'
    token.autocomplete = 'new-password'
    token.placeholder = settings.hasToken ? 'Saved token' : 'Generated on enable if empty'
    token.setAttribute('aria-label', 'API token')
    const tokenLabel = make('label','API token')
    tokenLabel.append(token)
    const documentation = make('a','API documentation')
    documentation.href = '/api/help'
    documentation.target = '_blank'
    documentation.rel = 'noopener'
    documentation.hidden = !settings.enabled
    const terminal = make('a','Download the command line program')
    terminal.href = '/command-line'
    terminal.download = 'noctiflux_cli.py'
    const places = make('p','')
    places.append(documentation,' ',terminal)
    const feedback = make('p','')
    feedback.setAttribute('role','status')
    const generated = document.createElement('input')
    generated.readOnly = true
    generated.hidden = true
    generated.setAttribute('aria-label', 'Generated API token')

    async function save(options) {
        for (const button of buttons) button.disabled = true
        try {
            const response = await post('/api-settings', options)
            const next = await response.json()
            enabled.checked = next.enabled
            documentation.hidden = !next.enabled
            token.value = ''
            token.placeholder = next.hasToken ? 'Saved token' : 'Generated on enable if empty'
            generated.value = next.token || ''
            generated.hidden = !next.token
            feedback.textContent = next.token ? 'Copy your new API token before closing.' : 'API settings saved.'
            if (next.token) {
                generated.focus()
                generated.select()
            }
        } catch (error) {
            feedback.textContent = error.message
        } finally {
            for (const button of buttons) button.disabled = false
        }
    }

    const assistants = make('div','')
    async function showAssistants() {
        const known = (await (await post('/api-settings',{assistants:true})).json()).assistants
        assistants.replaceChildren()
        if (!known) { feedback.textContent = 'Turn on the API first.'; return }
        for (const [title,value] of [['Address for AI assistants (MCP)',location.origin + '/mcp'],['Token that may only look',known.look],['Token that may also process, cancel and pause',known.work]]) {
            const input = document.createElement('input'), label = make('label',title)
            input.readOnly = true
            input.value = value
            input.onfocus = () => input.select()
            label.append(input)
            assistants.append(label)
        }
        assistants.append(make('p','Both change when you replace the API token. Use them only over HTTPS or in your own network.'))
    }

    const buttons = [
        actionButton('Save', () => save({enabled:enabled.checked, token:token.value})),
        actionButton('Replace token', () => save({enabled:enabled.checked, rotate:true})),
        actionButton('Use environment settings', () => save({reset:true})),
        actionButton('AI assistants', () => showAssistants().catch(error => { feedback.textContent = error.message })),
    ]
    dialog.append(make('h2','API settings'), enabledLabel, tokenLabel, places,
                  feedback, generated, assistants, consoleShell.foot(actionButton('Close', () => dialog.close()), ...buttons))
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
}

async function editSignInSettings() {
    const response = await fetch('/sign-in-settings', {cache:'no-store'})
    if (!response.ok) throw await refusal(response,'Could not load these settings.')
    const settings = await response.json()
    const dialog = document.createElement('dialog')
    dialog.setAttribute('aria-label','Sign-in settings')
    const form = document.createElement('form')
    const fields = {}
    const labels = {tokenExpiryMinutes:'Session lifetime in minutes', maxAttempts:'Failed attempts before lockout',
        lockoutMinutes:'Lockout duration in minutes'}
    for (const [key,title] of Object.entries(labels)) {
        const input = document.createElement('input')
        input.type = 'number'
        input.min = '1'
        input.max = '2147483647'
        input.required = true
        input.value = settings[key]
        const label = make('label',title)
        label.append(input)
        form.append(label)
        fields[key] = input
    }
    const feedback = make('p','')
    feedback.setAttribute('role','alert')
    const save = make('button','Save')
    save.type = 'submit'
    const cancel = actionButton('Cancel',()=>dialog.close())
    cancel.type = 'button'
    form.append(feedback,consoleShell.foot(cancel,save))
    form.onsubmit = async event => {
        event.preventDefault()
        save.disabled = true
        try {
            await post('/sign-in-settings',Object.fromEntries(Object.entries(fields).map(([key,input])=>[key,input.valueAsNumber])))
            dialog.close()
        } catch (error) {
            feedback.textContent = error.message
        } finally {
            save.disabled = false
        }
    }
    const ways = make('div','')
    ways.className = 'row'
    ways.append(actionButton('Local accounts',editLocalAccounts),
        actionButton('Recovery email addresses',editRecoveryAddresses),
        actionButton('OpenID Connect',editOpenIdSettings),
        actionButton('LDAP directory',editDirectorySettings))
    dialog.append(make('h2','Sign-in settings'),make('h3','Who can sign in'),ways,make('h3','Sessions and lockout'),form)
    document.body.append(dialog)
    dialog.onclose=()=>dialog.remove()
    dialog.showModal()
}

const accountRoleNames = {viewer:'Viewer', operator:'Operator', admin:'Administrator', custom:'Custom permissions'}
const permissionLabels = {PauseProcessing:'Pause processing', DockerMods:'Docker Mods'}

async function editLocalAccounts() {
    const response = await fetch('/local-accounts', {cache:'no-store'})
    if (!response.ok) throw await refusal(response,'Could not load these settings.')
    const state = await response.json()
    const dialog = document.createElement('dialog')
    dialog.setAttribute('aria-label','Local accounts')
    const list = document.createElement('div')
    const update = accounts => {
        state.accounts = accounts
        render()
    }
    function render() {
        list.replaceChildren()
        if (!state.accounts.length) list.append(make('p','Create an administrator to enable local sign-in.'))
        for (const account of state.accounts) {
            const entry = item(account.name, accountRoleNames[account.role] || account.role)
            if (account.email) entry.append(make('small',account.email))
            if (account.directory) entry.append(make('small','From the LDAP directory'))
            if (account.oidc) entry.append(make('small','OpenID Connect linked'))
            if (account.twoStep) entry.append(make('small','Two-step sign-in'))
            if (account.passkeys) entry.append(make('small',account.passkeys+(account.passkeys===1?' passkey':' passkeys')))
            const edit = actionButton('Edit',()=>editLocalAccount(account,state,update))
            edit.setAttribute('aria-label','Edit '+account.name)
            entry.append(edit)
            list.append(consoleShell.line(entry))
        }
    }
    const add = actionButton('New account',()=>editLocalAccount(null,state,update,state.accounts.length===0))
    dialog.append(consoleShell.head('Local accounts',add),list,consoleShell.foot(actionButton('Close',()=>dialog.close())))
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    render()
    dialog.showModal()
}

function editLocalAccount(account, state, update, first = false) {
    const title = account ? 'Edit account' : 'New account'
    const dialog = document.createElement('dialog')
    dialog.setAttribute('aria-label',title)
    const form = document.createElement('form')
    const name = document.createElement('input')
    name.required = true
    name.maxLength = 254
    name.autocomplete = 'off'
    name.value = account?.name || ''
    const role = document.createElement('select')
    for (const key of state.roles) role.add(new Option(accountRoleNames[key],key))
    role.value = account?.role || (first ? 'admin' : 'viewer')
    const email = document.createElement('input')
    email.type = 'email'
    email.maxLength = 254
    email.value = account?.email || ''
    const password = document.createElement('input')
    password.type = 'password'
    password.minLength = 12
    password.autocomplete = 'new-password'
    const subject = document.createElement('input')
    subject.maxLength = 255
    subject.autocomplete = 'off'
    subject.value = account?.oidc?.subject || ''
    const permissions = document.createElement('fieldset')
    permissions.className = 'activation-options'
    permissions.append(make('legend','Permissions'))
    const flags = []
    for (const [area,bit] of Object.entries(state.permissionFlags || {})) {
        const check = document.createElement('input')
        check.type = 'checkbox'
        check.checked = Boolean((account?.permissionMask || 0) & bit)
        flags.push([check,bit])
        const title = make('label',permissionLabels[area] || area)
        title.prepend(check)
        permissions.append(title)
    }
    permissions.hidden = role.value !== 'custom'
    role.onchange = () => {permissions.hidden = role.value !== 'custom'}
    const label = (title,input) => {
        const field = make('label',title)
        field.append(input)
        return field
    }
    const feedback = make('p','')
    feedback.setAttribute('role','alert')
    const save = make('button','Save')
    save.type = 'submit'
    const cancel = actionButton('Cancel',()=>dialog.close())
    const remove = actionButton('Delete account',()=>{
        if (window.confirm('Delete the local account “'+account.name+'”?')) {
            submit({action:'delete',originalName:account.name})
        }
    })
    const reset = actionButton('Remove two-step sign-in and passkeys',()=>{
        if (window.confirm('Let “'+account.name+'” sign in with the password alone? This also signs the account out everywhere.')) {
            submit({action:'reset-sign-in',originalName:account.name})
        }
    })
    cancel.type = remove.type = reset.type = 'button'
    let busy = false
    let signInRequired = false
    async function submit(details) {
        busy = save.disabled = cancel.disabled = remove.disabled = reset.disabled = true
        try {
            const response = await fetch('/local-accounts',{
                method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(details)
            })
            const result = await response.json().catch(()=>({}))
            if (!response.ok) throw new Error(result.error || 'Could not change the account.')
            signInRequired = result.signInRequired
            if (result.accounts) update(result.accounts)
            if (result.initialPassword) {
                const credential = document.createElement('input')
                credential.readOnly = true
                credential.value = result.initialPassword
                credential.onfocus = () => credential.select()
                const next = actionButton(signInRequired ? 'Sign in' : 'Done',()=>dialog.close())
                const notice = make('p','Copy the generated password before closing.')
                form.replaceWith(notice,label('Generated password',credential),consoleShell.foot(null,next))
                credential.focus()
            } else dialog.close()
        } catch (error) {
            feedback.textContent = error.message
        } finally {
            busy = save.disabled = cancel.disabled = remove.disabled = reset.disabled = false
        }
    }
    form.onsubmit = event => {
        event.preventDefault()
        const changes = {action:account ? 'edit' : 'create',originalName:account?.name,
            name:name.value,role:role.value,email:email.value,password:password.value}
        if (subject.value !== (account?.oidc?.subject || '')) {
            changes.oidcSubject = subject.value
            changes.oidcIssuer = state.oidcAuthority
        }
        if (role.value === 'custom') {
            changes.permissionMask = flags.reduce((value,[check,bit])=>value + (check.checked ? bit : 0),0)
        }
        submit(changes)
    }
    form.append(label('Username',name),label('Role',role),permissions,label('Recovery email address',email),
        label(account ? 'New password' : 'Password',password),
        make('p',account ? 'Leave the password blank to keep it.' : 'Leave the password blank to generate one.'))
    if (state.oidcAuthority || account?.oidc) {
        form.append(label('OpenID Connect subject',subject))
        if (account?.oidc) form.append(make('small','Linked issuer '+account.oidc.issuer))
        if (state.oidcAuthority && state.oidcAuthority !== account?.oidc?.issuer) {
            form.append(make('small','Current issuer '+state.oidcAuthority))
        }
    }
    form.append(feedback,consoleShell.foot(cancel,save,(account?.twoStep || account?.passkeys) && reset,account && remove))
    dialog.oncancel = event => { if (busy) event.preventDefault() }
    dialog.onclose = () => {
        dialog.remove()
        if (signInRequired) location.reload()
    }
    dialog.append(make('h2',title),form)
    document.body.append(dialog)
    dialog.showModal()
}

async function editDirectorySettings() {
    const response = await fetch('/directory-settings', {cache:'no-store'})
    if (!response.ok) throw await refusal(response,'Could not load these settings.')
    const settings = await response.json(), dialog = document.createElement('dialog'), form = document.createElement('form'), inputs = {}
    dialog.setAttribute('aria-label','LDAP directory')
    const fields = {
        enabled:['Sign in with the names and passwords of the directory'], address:['Address','ldaps://directory.example.org'], starttls:['Encrypt an ldap:// address with STARTTLS'],
        certificate:['Certificate of its authority, if it is your own (PEM)','-----BEGIN CERTIFICATE-----'], bind_name:['Account that searches (its full name)','cn=reader,dc=example,dc=org'], bind_password:['Password of that account'],
        base:['Where the people are','ou=people,dc=example,dc=org'], filter:['How a name is looked up'], admins:['Group of the administrators','cn=admins,ou=groups,dc=example,dc=org'],
        operators:['Group of the operators'], viewers:['Group of those who may only look'], everybody:['Everybody else in the directory may look'],
        try_user:['Try a name (optional)'], try_password:['And its password'],
    }
    for (const [key,[title,example]] of Object.entries(fields)) {
        const input = document.createElement(key === 'certificate' ? 'textarea' : 'input'), label = make('label',title)
        if (typeof settings[key] === 'boolean') { input.type = 'checkbox'; input.checked = settings[key] }
        else {
            if (key.endsWith('password')) { input.type = 'password'; input.autocomplete = 'new-password' }
            else input.autocomplete = 'off'
            input.value = settings[key] ?? ''
            input.placeholder = key === 'bind_password' && settings.has_password ? 'Saved password' : example || ''
            input.spellcheck = false
        }
        inputs[key] = input
        label.append(input)
        form.append(label)
    }
    const notice = make('p',''), save = make('button','Save'), attempt = actionButton('Test',()=>void send(true)), cancel = actionButton('Cancel',()=>dialog.close())
    notice.setAttribute('role','alert')
    save.type = 'submit'
    attempt.type = cancel.type = 'button'
    async function send(only) {
        save.disabled = attempt.disabled = true
        notice.textContent = ''
        try {
            const values = Object.fromEntries(Object.entries(inputs).map(([key,input])=>[key,input.type === 'checkbox' ? input.checked : input.value]))
            const answer = await (await post('/directory-settings',{...values, only_try:only})).json()
            notice.textContent = (only ? '' : 'Saved. ') + (answer.tried || '')
            if (!only) inputs.bind_password.value = ''
        } catch (error) { notice.textContent = error.message }
        finally { save.disabled = attempt.disabled = false }
    }
    form.onsubmit = event => { event.preventDefault(); void send(false) }
    form.append(notice,consoleShell.foot(cancel,save,attempt))
    dialog.append(make('h2','LDAP directory'),make('p','People get an account here when they first sign in. Their role follows their group each time. A local account with the same name keeps its own password, so keep one administrator who does not depend on the directory.'),form)
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
}

async function editOpenIdSettings() {
    const response = await fetch('/oidc-settings', {cache:'no-store'})
    if (!response.ok) throw await refusal(response,'Could not load these settings.')
    const settings = await response.json()
    const managed = new Set(settings.environmentManaged)
    const dialog = document.createElement('dialog')
    dialog.setAttribute('aria-label','OpenID Connect')
    const form = document.createElement('form')
    const inputs = {}
    const labels = {
        enabled:'Enable OpenID Connect',
        authority:'Authority URL',
        clientId:'Client ID',
        clientSecret:'Client secret',
        callbackAddress:'Callback address',
        requiredGroup:'Required group',
        linkedOnly:'Require linked local accounts',
    }
    for (const [key,title] of Object.entries(labels)) {
        const input = document.createElement('input')
        input.type = ({enabled:'checkbox', linkedOnly:'checkbox', authority:'url',
            callbackAddress:'url', clientSecret:'password'})[key] || 'text'
        input.disabled = managed.has(key)
        if (input.type === 'checkbox') input.checked = settings[key]
        else if (key === 'clientSecret') {
            input.autocomplete = 'new-password'
            if (settings.hasSecret) input.placeholder = 'Saved secret'
        } else {
            input.value = settings[key]
            if (key === 'callbackAddress') input.placeholder = location.origin
        }
        inputs[key] = input
        const label = make('label',title)
        label.append(input)
        form.append(label)
    }
    const clear = document.createElement('input')
    clear.type = 'checkbox'
    const clearLabel = make('label','Clear saved client secret')
    clearLabel.append(clear)
    if (settings.hasSecret && !managed.has('clientSecret')) form.append(clearLabel)
    const notice = make('p','')
    notice.setAttribute('role','alert')
    const save = make('button','Save')
    save.type = 'submit'
    const cancel = actionButton('Cancel',()=>dialog.close())
    cancel.type = 'button'
    form.append(notice,consoleShell.foot(cancel,save))
    form.onsubmit = async event => {
        event.preventDefault()
        const values = {}
        for (const [key,input] of Object.entries(inputs)) {
            if (input.disabled || key === 'clientSecret' && !input.value && !clear.checked) continue
            values[key] = input.type === 'checkbox' ? input.checked : key === 'clientSecret' && clear.checked ? '' : input.value
        }
        save.disabled = true
        try {
            await post('/oidc-settings',values)
            location.reload()
        } catch (error) {
            notice.textContent = error.message
            save.disabled = false
        }
    }
    dialog.append(make('h2','OpenID Connect'))
    if (managed.size) dialog.append(make('p','Locked fields are configured by environment variables.'))
    dialog.append(form)
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
}

async function editRecoveryAddresses() {
    const response = await fetch('/recovery-emails', {cache:'no-store'})
    if (!response.ok) throw await refusal(response,'Could not load these settings.')
    const accounts = await response.json()
    const dialog = document.createElement('dialog')
    dialog.setAttribute('aria-label','Recovery email addresses')
    dialog.append(make('h2','Recovery email addresses'))
    if (accounts.length) {
        const form = document.createElement('form')
        const selector = document.createElement('select')
        for (const {name} of accounts) selector.add(consoleLanguage.named(new Option(name,name)))
        const choice = make('label','Local account')
        choice.append(selector)
        const email = document.createElement('input')
        email.type = 'email'
        email.maxLength = 254
        const label = make('label','Recovery email address')
        label.append(email)
        const load = () => {email.value = accounts.find(item=>item.name===selector.value).email}
        selector.onchange = load
        load()
        const feedback = make('p','')
        feedback.setAttribute('role','alert')
        const save = make('button','Save')
        save.type = 'submit'
        form.append(choice,label,feedback,consoleShell.foot(actionButton('Cancel',()=>dialog.close()),save))
        form.onsubmit = async event => {
            event.preventDefault()
            save.disabled = true
            try {
                await post('/recovery-emails',{name:selector.value,email:email.value})
                dialog.close()
            } catch (error) {
                feedback.textContent = error.message
            } finally {
                save.disabled = false
            }
        }
        dialog.append(form)
    } else {
        dialog.append(make('p','Create a local account to assign a recovery email address.'),consoleShell.foot(actionButton('Close',()=>dialog.close())))
    }
    dialog.onclose=()=>dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
}

function editOwnPassword() {
    const dialog = document.createElement('dialog')
    dialog.setAttribute('aria-label','Change password')
    const form = document.createElement('form')
    const fields = {}
    for (const [key,title] of Object.entries({current:'Current password',password:'New password',confirmation:'Confirm new password'})) {
        const field = document.createElement('input')
        field.required = true
        field.type = 'password'
        field.autocomplete = key === 'current' ? 'current-password' : 'new-password'
        if (key !== 'current') field.minLength = 5
        const label = make('label',title)
        label.append(field)
        form.append(label)
        fields[key] = field
    }
    const status = make('p','')
    status.setAttribute('role','alert')
    const save = make('button','Save')
    save.type = 'submit'
    const cancel = actionButton('Cancel',()=>dialog.close())
    cancel.type = 'button'
    form.append(status,consoleShell.foot(cancel,save))
    form.onsubmit = async event => {
        event.preventDefault()
        save.disabled = true
        try {
            await post('/change-password',Object.fromEntries(Object.entries(fields).map(([key,input])=>[key,input.value])))
            dialog.close()
        } catch (error) {
            status.textContent = error.message
        } finally {
            save.disabled = false
        }
    }
    dialog.append(make('h2','Change password'),form)
    dialog.onclose=()=>dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
}

async function editEmailSettings() {
    const response=await fetch('/smtp-settings')
    if (!response.ok) throw await refusal(response,'Could not load these settings.')
    const settings=await response.json(), dialog=document.createElement('dialog'), fields={}
    dialog.append(make('h2','Email settings'))
    for (const [key,title] of Object.entries({HOST:'SMTP server',PORT:'Port',SECURITY:'Security',USERNAME:'Username',PASSWORD:'Password',FROM_NAME:'Sender name',FROM:'Sender address'})) {
        const label=make('label',title)
        const input=document.createElement(key==='SECURITY'?'select':'input')
        if (key==='SECURITY') {
            for (const [mode,name] of [['starttls','STARTTLS'],['tls','TLS'],['auto','Automatic'],['plain','None']]) input.add(new Option(name,mode))
        }
        if (key==='PASSWORD') {
            input.type='password'
            input.autocomplete='new-password'
            if (settings.has_password) input.placeholder='Saved password'
        }
        input.value=settings[key] || (key==='SECURITY'?'starttls':'')
        fields[key]=input
        label.append(input)
        dialog.append(label)
    }
    const clear=document.createElement('input'), clearLabel=make('label','Clear saved password')
    clear.type='checkbox'
    clearLabel.append(clear)
    const error=make('p','')
    async function save(reset,test=false) {
        const data=Object.fromEntries(Object.entries(fields).map(([k,input])=>[k,input.value]))
        if (!data.PASSWORD && !clear.checked) delete data.PASSWORD
        if (test) {
            data.action='test'
            error.textContent='Sending test email to '+data.FROM
            testButton.disabled=true
        }
        try {
            await post('/smtp-settings',reset?{reset:true}:data)
            if (test) error.textContent='Test email sent to '+data.FROM
            else dialog.close()
        }
        catch (err) {error.textContent=err.message}
        finally {testButton.disabled=false}
    }
    const testButton=actionButton('Send a test',()=>save(false,true))
    dialog.append(clearLabel,error,consoleShell.foot(actionButton('Cancel',()=>dialog.close()),actionButton('Save',()=>save(false)),testButton,actionButton('Use environment settings',()=>save(true))))
    dialog.onclose=()=>dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
}

async function editFileServer() {
    const response = await fetch('/file-server-settings', {cache:'no-store'})
    if (!response.ok) throw Error('Could not load File server settings')
    const config = await response.json()
    const dialog = document.createElement('dialog')
    const form = document.createElement('form')
    const control = (title, tag, options) => {
        const label = make('label', title)
        const field = Object.assign(document.createElement(tag), options)
        label.append(field)
        form.append(label)
        return field
    }
    const enabled = control('Enable File server', 'input', {type:'checkbox', checked:config.enabled})
    const folders = control('Additional allowed directories, one per line', 'textarea',
                            {rows:4, value:config.paths.join('\n'), spellcheck:false})
    if (config.libraryPaths.length) {
        const libraries = document.createElement('details')
        const list = document.createElement('ul')
        for (const path of config.libraryPaths) list.append(make('li', path))
        libraries.append(make('summary', 'Watched library directories'), list)
        form.append(libraries)
    }
    const status = make('p', '')
    status.setAttribute('role', 'status')
    const cancel = actionButton('Cancel', () => dialog.close())
    cancel.type = 'button'
    const save = make('button', 'Save')
    form.append(status, consoleShell.foot(cancel, save))
    form.onsubmit = async event => {
        event.preventDefault()
        save.disabled = true
        try {
            const updated = {enabled:enabled.checked, paths:folders.value.split('\n').map(path=>path.trim()).filter(Boolean)}
            await post('/file-server-settings', updated)
            dialog.close()
        } catch (error) {
            status.textContent = error.message
        } finally {
            save.disabled = false
        }
    }
    dialog.append(make('h2', 'File server'), form)
    dialog.addEventListener('close', () => dialog.remove())
    document.body.append(dialog)
    dialog.showModal()
}

async function editAccessRules() {
    const response=await fetch('/access-rules')
    if (!response.ok) throw await refusal(response,'Could not load the access rules.')
    const rules=await response.json()
    const dialog=document.createElement('dialog'), fields={}
    dialog.append(make('h2','Network access'),make('p','Enter one allow or block rule per line followed by an IP address or CIDR. The first match wins. Empty lists allow all connections.'))
    for (const [scope,title] of [['console','Web console'],['agent','Remote services']]) {
        const label=make('label',title), field=document.createElement('textarea')
        field.rows=5
        field.value=rules[scope].map(rule=>(rule.allow?'allow ':'block ')+rule.network).join('\n')
        label.append(field);dialog.append(label);fields[scope]=field
    }
    const error=make('p','')
    dialog.append(error,consoleShell.foot(actionButton('Cancel',()=>dialog.close()),actionButton('Save',async()=>{
        try {
            const updated={}
            for(const [scope,field] of Object.entries(fields)){
                updated[scope]=field.value.split('\n').filter(line=>line.trim()).map(line=>{
                    const match=/^(allow|block)\s+(\S+)$/i.exec(line.trim())
                    if(!match)throw Error('Use allow or block followed by an address.')
                    return {allow:match[1].toLowerCase()==='allow',network:match[2]}
                })
            }
            await post('/access-rules',updated);dialog.close()
        } catch(e){error.textContent=e.message}
    })))
    dialog.addEventListener('close',()=>dialog.remove());document.body.append(dialog);dialog.showModal()
}

async function editProcessingAgents() {
    const dialog = document.createElement('dialog')
    const form = document.createElement('form')
    const status = make('p','')
    status.setAttribute('role','status')
    const control = (text,kind) => {
        const label = make('label',text)
        const field = document.createElement(kind==='select' ? 'select' : 'input')
        if (kind!=='select') field.type = kind
        field.setAttribute('aria-label',text)
        label.append(field)
        return {label,field}
    }
    const agent = control('Agent','select')
    const installed = make('p','')
    installed.hidden = true
    const enabled = control('Enabled','checkbox')
    const precheck = control('Pre-execution script','select')
    precheck.field.add(new Option('None',''))
    const workdir = control('Temporary directory','text')
    workdir.field.placeholder = 'Agent default'
    const owner = control('Change output owner on Linux','checkbox')
    const permissions = control('Set output permissions on Linux','checkbox')
    const fileMode = control('File permissions','text')
    const folderMode = control('Folder permissions','text')
    for (const [entry, placeholder] of [[fileMode,'644'],[folderMode,'755']]) {
        entry.field.inputMode = 'numeric'
        entry.field.maxLength = 3
        entry.field.pattern = '[0-7]{1,3}'
        entry.field.placeholder = placeholder
    }
    const filesystem = document.createElement('fieldset')
    filesystem.style.minWidth = '0'
    filesystem.append(make('legend','Workspace and output files'),workdir.label,owner.label,
                      permissions.label,fileMode.label,folderMode.label)
    const pathMappings = document.createElement('fieldset')
    pathMappings.style.minWidth = '0'
    const mappingList = make('div','')
    const isPathMapping = ({key}) => key.startsWith('/') || key.startsWith('\\') || /^[A-Za-z]:/.test(key)
    const addMapping = (mapping={}) => {
        const row = make('div','')
        const serverPath = control('Server path','text')
        const agentPath = control('Agent path','text')
        serverPath.field.value = mapping.key || ''
        agentPath.field.value = mapping.value || ''
        serverPath.field.required = agentPath.field.required = true
        serverPath.field.title = agentPath.field.title = 'Enter an absolute POSIX, Windows drive, or UNC path'
        const remove = actionButton('Remove',()=>row.remove())
        remove.type = 'button'
        row.className = 'manual-variable'
        row.append(serverPath.label,agentPath.label,remove)
        mappingList.append(row)
    }
    const addPath = actionButton('Add mapping',()=>addMapping())
    addPath.type = 'button'
    pathMappings.append(make('legend','Path mappings'),mappingList,addPath)
    const codecs = control('Allowed video codecs (comma-separated)','text')
    codecs.field.placeholder = 'All codecs'
    const resolutions = document.createElement('fieldset')
    resolutions.style.minWidth = '0'
    resolutions.append(make('legend','Allowed video resolutions'))
    const resolutionFields = ['Unknown','SD','720p','1080p','1440p','4K'].map(name => control(name,'checkbox'))
    resolutions.append(...resolutionFields.map(({label})=>label))
    const values = Object.entries({flowRunners:'Runner capacity',priority:'Priority',maxFileSizeMb:'Maximum file size (MB)',
        costSD:'SD runner cost',cost720p:'720p runner cost',cost1080p:'1080p and 1440p runner cost',
        cost4k:'4K runner cost',costUndetermined:'Undetermined video runner cost'}).map(([key,label])=>{
        const entry = control(label,'number')
        entry.field.min = key==='priority' ? '-2147483648' : '0'
        entry.field.max = key==='flowRunners' ? '100' : key==='maxFileSizeMb' ? '10000000' : '2147483647'
        entry.field.required = true
        return {...entry,key}
    })
    const save = make('button','Save')
    const history = make('span')
    const close = actionButton('Close',()=>dialog.close())
    close.type = 'button'
    save.disabled = true
    let items = new Map()
    function show(item) {
        if (!item) return
        history.replaceChildren(window.auditObjectButton('Agent',item.uid))
        installed.hidden = !item.version
        installed.textContent = item.version ? 'Installed version ' + item.version : ''
        enabled.field.checked = item.enabled
        precheck.field.value = item.preExecuteScript || ''
        workdir.field.value = item.tempPath || ''
        owner.field.checked = !item.dontChangeOwner
        permissions.field.checked = !item.dontSetPermissions
        fileMode.field.value = item.permissionsFiles ?? ''
        folderMode.field.value = item.permissionsFolders ?? ''
        mappingList.replaceChildren()
        for (const mapping of (item.mappings || []).filter(isPathMapping)) addMapping(mapping)
        codecs.field.value = (item.videoCodecs || []).join(', ')
        resolutionFields.forEach(({field},index)=>{field.checked=(item.videoResolutions || []).includes(index)})
        for (const {key,field} of values) field.value = item[key] ?? 0
    }
    agent.field.onchange = () => show(items.get(agent.field.value))
    form.onsubmit = async event => {
        event.preventDefault()
        save.disabled = true
        status.textContent = ''
        const existing = items.get(agent.field.value)
        const mappings = (existing.mappings || []).filter(mapping => !isPathMapping(mapping))
        for (const row of mappingList.children) {
            const [serverPath,agentPath] = row.querySelectorAll('input')
            mappings.push({key:serverPath.value.trim(),value:agentPath.value.trim()})
        }
        const payload = {uid:agent.field.value,enabled:enabled.field.checked,
            mappings,
            preExecuteScript:precheck.field.value || null,
            tempPath:workdir.field.value.trim() || null,dontChangeOwner:!owner.field.checked,
            dontSetPermissions:!permissions.field.checked,permissionsFiles:fileMode.field.value || null,
            permissionsFolders:folderMode.field.value || null,
            videoCodecs:codecs.field.value.split(',').map(value=>value.trim()).filter(Boolean),
            videoResolutions:resolutionFields.flatMap(({field},index)=>field.checked?[index]:[]),
            ...Object.fromEntries(values.map(({key,field})=>[key,field.valueAsNumber]))}
        try {
            const response = await fetch('/agent-settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)})
            const data = await response.json()
            if (!response.ok) throw Error(data.error || 'Could not save the agent settings.')
            items.set(data.uid,data)
            show(data)
            status.textContent = 'Agent settings saved.'
        } catch (error) {
            status.textContent = error.message
        } finally {
            save.disabled = false
        }
    }
    form.append(agent.label,installed,enabled.label,precheck.label,...values.slice(0,3).map(({label})=>label),codecs.label,resolutions,
        ...values.slice(3).map(({label})=>label),filesystem,pathMappings,status,consoleShell.foot(close,save,history))
    dialog.append(make('h2','Processing agents'),form)
    dialog.onclose = () => dialog.remove()
    document.body.append(dialog)
    dialog.showModal()
    try {
        const [response, state] = await Promise.all([fetch('/agent-settings',{cache:'no-store'}),fetch('/api?jobs=view',{cache:'no-store'})])
        if (!response.ok || !state.ok) throw Error('Could not load processing agents.')
        for (const script of (await state.json()).taskScripts.filter(script=>script.type===1))
            precheck.field.add(consoleLanguage.named(new Option(script.name,script.uid)))
        items = new Map((await response.json()).map(item=>[item.uid,item]))
        for (const item of items.values()) agent.field.add(consoleLanguage.named(new Option(item.name,item.uid)))
        show(items.get(agent.field.value))
        save.disabled = false
    } catch (error) {
        status.textContent = error.message
    }
}
