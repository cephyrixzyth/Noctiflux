// The Workshop has a console of its own that shows this, too, and comes without the languages.
const stateWord = value => window.consoleLanguage?.state(value) ?? value

async function editWorkshop() {
    const dialog = document.createElement('dialog')
    const form = document.createElement('form')
    const url = document.createElement('input')
    const key = document.createElement('input')
    const status = make('p','')
    const tasks = document.createElement('ul')
    const panel = document.createElement('section')
    let refreshTimer
    tasks.hidden = true
    status.setAttribute('role','status')
    url.placeholder = 'http://127.0.0.1:8790'
    key.type = 'password'
    key.autocomplete = 'new-password'
    const urlLabel = make('label','Workshop URL')
    const keyLabel = make('label','Workshop key')
    urlLabel.append(url)
    keyLabel.append(key)

    function display(values) {
        url.value = values.url
        key.value = ''
        key.placeholder = values.hasKey ? 'Saved key' : 'Enter key'
        test.disabled = !values.url || !values.hasKey
        refresh.disabled = queue.disabled = overview.disabled = create.disabled = preferences.disabled = service.disabled = providers.disabled = models.disabled = storage.disabled = test.disabled
        clearTimeout(refreshTimer)
        tasks.replaceChildren()
        tasks.hidden = true
        panel.replaceChildren()
    }

    function showTasks(items) {
        clearTimeout(refreshTimer)
        tasks.replaceChildren()
        tasks.hidden = !items.length
        for (const item of items) tasks.append(workshopTaskRow(item,{
            cancel:() => update({cancel:item.id}),
            results:() => openPanel(() => workshopResults(panel,item,status)),
            log:() => openPanel(() => workshopTaskLog(panel,item,status))
        }))
        if (dialog.open && items.some(item => ['Queued','Running'].includes(item.state))) {
            refreshTimer = setTimeout(async () => {
                if (!dialog.open) return
                try {
                    const response = await workshopDeskRequest({tasks:true})
                    showTasks(await response.json())
                } catch {
                    refreshTimer = undefined
                }
            },1400)
        }
    }

    async function update(body) {
        status.textContent = ''
        try {
            const response = await workshopDeskRequest(body)
            const data = await response.json()
            if (body.test) {
                status.textContent = 'Connected to the Workshop · ' + data.tasks.length + ' task types'
            } else if (body.tasks) {
                showTasks(data)
                status.textContent = data.length ? '' : 'No Workshop tasks yet.'
            } else if (body.cancel) {
                return update({tasks:true})
            } else {
                display(data)
                status.textContent = 'Workshop settings saved.'
            }
        } catch (error) {
            status.textContent = error.message
        }
    }

    async function openPanel(load) {
        status.textContent = ''
        panel.replaceChildren()
        try {
            await load()
            panel.scrollIntoView({block:'nearest'})
        } catch (error) {
            status.textContent = error.message
        }
    }

    const save = make('button','Save')
    const test = actionButton('Test connection',() => update({test:true}))
    const refresh = actionButton('Show tasks',() => update({tasks:true}))
    const overview = actionButton('Task overview',() => openPanel(() => workshopDashboard(panel,status)))
    const queue = actionButton('Task queue',() => openPanel(() => workshopQueue(panel,status)))
    const create = actionButton('New task',() =>
        openPanel(() => workshopTaskEditor(panel,'create',() => update({tasks:true}),status)))
    const preferences = actionButton('Task settings',() =>
        openPanel(() => workshopTaskEditor(panel,'settings',null,status)))
    const service = actionButton('Service settings',() => openPanel(() => workshopServiceOptions(panel,status)))
    const providers = actionButton('Language models',() => openPanel(() => workshopProviders(panel,status)))
    const models = actionButton('Speech models',() => openPanel(() => workshopModels(panel,status)))
    const storage = actionButton('Upload storage',() => openPanel(() => workshopUploadStorage(panel,status)))
    const reset = actionButton('Use environment settings',() => update({reset:true}))
    const cancel = actionButton('Close',() => dialog.close())
    for (const button of [test,refresh,reset,cancel]) button.type = 'button'
    test.disabled = refresh.disabled = queue.disabled = overview.disabled = create.disabled = preferences.disabled = service.disabled = providers.disabled = models.disabled = storage.disabled = true
    save.className = 'hot'
    const connection = make('div')
    connection.className = 'row'
    connection.append(save,test,reset)
    form.append(urlLabel,keyLabel,status,connection)
    const tools = make('div')
    tools.className = 'row workshop-tools'
    tools.append(create,overview,queue,refresh,preferences,service,providers,models,storage)
    form.onsubmit = event => {
        event.preventDefault()
        return update({url:url.value,key:key.value})
    }
    dialog.append(make('h2','Workshop'),
        make('p','The Workshop takes on heavy work for your blueprints, such as quality scoring, speech recognition and subtitle conversion. It can run on another machine.'),form,make('h3','Tasks and settings'),tools,panel,tasks,consoleShell.foot(cancel))
    dialog.onclose = () => {
        clearTimeout(refreshTimer)
        dialog.remove()
    }
    document.body.append(dialog)
    dialog.showModal()
    try {
        const response=await fetch('/workshop-settings',{cache:'no-store'})
        if (!response.ok) throw Error('Could not read Workshop settings.')
        display(await response.json())
    } catch (error) {
        status.textContent=error.message
    }
}

function workshopField(spec, value) {
    const label = make('label',spec.label)
    const input = document.createElement(spec.kind==='subtitle' ? 'textarea' : spec.kind==='select' ? 'select' : 'input')
    input.setAttribute('aria-label',spec.label)
    if (spec.kind==='select') {
        for (const choice of spec.choices) input.add(new Option(spec.choiceLabels?.[choice] || choice || 'Default',choice))
        if (value && !spec.choices.includes(value)) input.add(new Option(value+' (unavailable)',value))
    } else if (spec.kind==='check') {
        input.type = 'checkbox'
        input.checked = Boolean(value)
    } else if (spec.kind==='number' || spec.kind==='file') {
        input.type = spec.kind
        for (const name of ['min','max','step']) if (spec[name]!==undefined) input[name] = spec[name]
    } else if (spec.kind==='subtitle') {
        input.rows = 4
    }
    if (spec.maxLength) input.maxLength = spec.maxLength
    if (spec.required) input.required = true
    if (spec.kind!=='file' && spec.kind!=='check' && value!==undefined) input.value = value
    label.append(input)
    return {label,input,spec}
}

async function workshopDeskRequest(body) {
    const response = await fetch('/workshop-settings',{
        method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)
    })
    if (!response.ok) {
        const problem = await response.json().catch(() => ({}))
        throw Error(problem.error || 'Workshop request failed.')
    }
    return response
}

async function workshopUpload(file) {
    const response = await fetch('/workshop-upload',{
        method:'POST',headers:{'Content-Type':'application/octet-stream','X-Filename':encodeURIComponent(file.name)},body:file
    })
    const result = await response.json().catch(() => ({}))
    if (!response.ok) throw Error(result.error || 'Workshop upload failed.')
    return result.id
}

async function workshopInputs(fields) {
    const values = {}
    for (const {input,spec} of fields) {
        if (spec.kind==='file') values[spec.key] = await workshopUpload(input.files[0])
        else if (spec.kind==='check') values[spec.key] = input.checked
        else if (spec.kind==='number') {
            if (input.value!=='') values[spec.key] = input.valueAsNumber
        } else values[spec.key] = input.value
    }
    return values
}

function workshopSubtitleFile(field, status) {
    const label = make('label','Load subtitle file')
    const picker = document.createElement('input')
    picker.type = 'file'
    picker.setAttribute('aria-label','Load subtitle file')
    picker.onchange = async () => {
        const file = picker.files[0]
        if (!file) return
        field.input.value = ''
        try {
            if (file.size>16 * 1024 ** 2) throw Error('Subtitle files must be 16 MB or smaller.')
            const bytes = new Uint8Array(await file.arrayBuffer())
            const signature = bytes[0] * 256 + bytes[1]
            const encoding = signature===0xfffe ? 'utf-16le' : signature===0xfeff ? 'utf-16be' : 'utf-8'
            if (picker.files[0]!==file || !field.input.isConnected) return
            field.input.value = new TextDecoder(encoding,{fatal:true}).decode(bytes)
            status.textContent = ''
        } catch (error) {
            if (picker.files[0]===file && field.input.isConnected) status.textContent = error.message
        }
    }
    label.append(picker)
    return label
}

function workshopElapsed(start, now) {
    const seconds = Math.max(0, now - start)
    for (const [unit, size] of [['week',604800],['day',86400],['hour',3600],['minute',60],['second',1]]) {
        const count = Math.floor(seconds / size)
        if (count) return `${count} ${unit}${count === 1 ? '' : 's'}`
    }
    const milliseconds = Math.floor(seconds * 1000)
    return `${milliseconds} millisecond${milliseconds === 1 ? '' : 's'}`
}

function workshopTaskRow(item, actions) {
    const label = item.name || item.kind
    const row = make('li')
    const progress = item.progress ?
        (item.progress.total===null ? item.progress.completed+' '+item.progress.unit+' processed' :
         item.progress.completed+' of '+item.progress.total+' '+(item.progress.unit || 'cues')) : ''
    row.append(make('span',[label,stateWord(item.state),item.agent,item.error,progress].filter(Boolean).join(' · ')))
    if (item.state === 'Running' || item.state === 'Queued') {
        const start = item.started ?? item.created
        const elapsed = make('span', workshopElapsed(start, Date.now() / 1000))
        elapsed.dataset.workshopClockStart = start
        row.append(' · ', elapsed)
    }
    const buttons = [['Log','Log for ',actions.log]]
    if (['Queued','Running'].includes(item.state)) buttons.unshift(['Cancel task','Cancel task ',actions.cancel])
    if (item.state==='Complete') buttons.unshift(['Results','Results for ',actions.results])
    for (const [text,accessible,activate] of buttons) {
        const button = actionButton(text,activate)
        button.setAttribute('aria-label',accessible+label)
        row.append(' ',button)
    }
    return row
}

const workshopEventSources = new WeakMap()

function workshopLive(element, topic, refresh, connectionChanged, tick) {
    const dialog = element.closest('dialog,[data-workshop-live]')
    if (!dialog || typeof EventSource!=='function') return
    let stream = workshopEventSources.get(dialog)
    if (!stream || stream.readyState===EventSource.CLOSED) {
        stream = new EventSource('/workshop-events')
        workshopEventSources.set(dialog,stream)
        const openedStream = stream
        dialog.addEventListener('close',() => {
            openedStream.close()
            if (workshopEventSources.get(dialog)===openedStream) workshopEventSources.delete(dialog)
        },{once:true})
    }
    const observer = new MutationObserver(() => {
        if (!element.isConnected) close()
    })
    let busy = false
    let pending = false

    function close() {
        stream.removeEventListener(topic,receive)
        if (tick) stream.removeEventListener('clock', clock)
        stream.removeEventListener('open',up)
        stream.removeEventListener('error',down)
        observer.disconnect()
        dialog.removeEventListener('close',close)
    }
    function up() {
        if (connectionChanged) connectionChanged(true)
    }
    function down() {
        if (connectionChanged) connectionChanged(false)
    }
    async function receive() {
        pending = true
        if (busy) return
        busy = true
        try {
            while (pending && element.isConnected) {
                pending = false
                await refresh()
            }
        } finally {
            busy = false
        }
    }
    function clock(event) {
        const now = Number(event.data)
        if (Number.isFinite(now) && now > 0) tick(now)
    }
    stream.addEventListener(topic,receive)
    if (tick) stream.addEventListener('clock', clock)
    stream.addEventListener('open',up)
    stream.addEventListener('error',down)
    observer.observe(dialog,{childList:true,subtree:true})
    dialog.addEventListener('close',close,{once:true})
    if (stream.readyState===EventSource.OPEN) {
        up()
        receive()
    }
}

async function workshopQueue(panel, status, initialView = 'processing') {
    const settings = await (await workshopDeskRequest({action:'settings'})).json()
    const views = {processing:'Processing',upcoming:'Upcoming',recent:'Recent'}
    const types = {'':'All task types',...Object.fromEntries(settings.tasks.map(task=>[task.name,task.label]))}
    const outcomes = {'':'All outcomes',Completed:'Complete',Failed:'Failed'}
    const view = workshopField({kind:'select',label:'Queue view',choices:Object.keys(views),choiceLabels:views},initialView)
    const type = workshopField({kind:'select',label:'Task type',choices:Object.keys(types),choiceLabels:types},'')
    const outcome = workshopField({kind:'select',label:'Outcome',choices:Object.keys(outcomes),choiceLabels:outcomes},'')
    const results = make('ul')
    const empty = make('p','No tasks match this view.')
    const previous = actionButton('Previous page',()=>turn(false))
    const next = actionButton('Next page',()=>turn(true))
    const navigation = make('div')
    navigation.append(previous,next)
    let requestNumber = 0
    let timer
    let live = false
    let moving = false
    let cursor = null
    let after = null
    const history = []

    async function openDetail(item, viewer) {
        clearTimeout(timer)
        try {
            await viewer(panel,item,status)
        } catch (error) {
            status.textContent = error.message
        }
    }
    async function cancel(item) {
        try {
            await workshopDeskRequest({cancel:item.id})
            await refresh(cursor)
        } catch (error) {
            status.textContent = error.message
        }
    }
    async function refresh(target, move) {
        clearTimeout(timer)
        const current = ++requestNumber
        moving = Boolean(move)
        try {
            const page = await (await workshopDeskRequest({action:'queue-view',view:view.input.value,
                type:type.input.value,status:outcome.input.value,cursor:target})).json()
            if (current!==requestNumber || !results.isConnected) return
            if (move===1) history.push(cursor)
            else if (move===-1) history.pop()
            cursor = target
            after = page.nextCursor ?? null
            empty.hidden = page.items.length>0
            previous.hidden = !history.length
            next.hidden = after===null
            results.replaceChildren(...page.items.map(item=>workshopTaskRow(item,{
                cancel:()=>cancel(item),results:()=>openDetail(item,workshopResults),log:()=>openDetail(item,workshopTaskLog)
            })))
        } catch (error) {
            if (current===requestNumber && results.isConnected) status.textContent = error.message
        } finally {
            if (current===requestNumber) {
                moving = false
                if (!live && cursor===null && results.isConnected) timer=setTimeout(()=>{
                    if (results.isConnected) refresh(null)
                },1400)
            }
        }
    }
    function turn(forward) {
        const target = forward ? after : history.at(-1)
        if (target===undefined || (forward && target===null)) return
        return refresh(target,forward ? 1 : -1)
    }
    function filter() {
        cursor = null
        history.length = 0
        previous.hidden = next.hidden = true
        type.label.hidden = outcome.label.hidden = view.input.value!=='recent'
        return refresh(null)
    }
    for (const field of [view,type,outcome]) field.input.onchange = filter
    panel.replaceChildren(make('h3','Workshop task queue'),view.label,type.label,outcome.label,navigation,empty,results)
    await filter()
    workshopLive(results,'tasks',() => {
        if (cursor===null && !moving) return refresh(null)
    },connected => {
        live = connected
        if (live) clearTimeout(timer)
        else if (cursor===null && !moving && results.isConnected) refresh(null)
    }, now => {
        for (const node of results.querySelectorAll('[data-workshop-clock-start]')) {
            node.textContent = workshopElapsed(Number(node.dataset.workshopClockStart), now)
        }
    })
}

async function workshopDashboard(panel, status) {
    const settings = await (await workshopDeskRequest({action:'settings'})).json()
    const types = {'':'All task types',...Object.fromEntries(settings.tasks.map(task => [task.name,task.label]))}
    const ranges = {'24h':'Last 24 hours','7d':'Last 7 days','30d':'Last 30 days'}
    const states = {'':'All statuses',Pending:'Queued',Running:'Running',Completed:'Complete',Failed:'Failed',Cancelled:'Canceled'}
    const range = workshopField({label:'Date range',kind:'select',choices:Object.keys(ranges),choiceLabels:ranges},'7d')
    const kind = workshopField({label:'Task type',kind:'select',choices:Object.keys(types),choiceLabels:types},'')
    const state = workshopField({label:'Task status',kind:'select',choices:Object.keys(states),choiceLabels:states},'')
    const metrics = make('ul')
    const results = make('section')
    const groups = [['outcomes','Outcomes by task type'],['averageTimes','Average processing time'],['failureReasons','Top failure reasons']]
    let latest = 0

    function chart(heading, points) {
        const section = make('section')
        const list = make('ul')
        section.append(make('h4',heading))
        for (const point of points) {
            const row = make('li')
            const gauge = document.createElement('meter')
            gauge.min = 0
            gauge.max = 100
            gauge.value = point.percentage
            gauge.setAttribute('aria-label',point.label)
            row.append(make('span',point.label+' · '+point.value), gauge)
            list.append(row)
        }
        section.append(list)
        return section
    }

    async function refresh() {
        const nonce = ++latest
        try {
            const response = await workshopDeskRequest({action:'dashboard',dateRange:range.input.value,
                taskType:kind.input.value,status:state.input.value})
            const data = await response.json()
            if (nonce!==latest || !results.isConnected) return
            const {totalTasks,failedTasks,previousTasks,previousFailedTasks} = data.metrics
            metrics.replaceChildren(make('li',totalTasks+' tasks · '+previousTasks+' in the preceding period'),
                make('li',failedTasks+' failed · '+previousFailedTasks+' in the preceding period'))
            const recent = make('ul')
            for (const task of data.recent) {
                const name = task.name || task.kind
                const row = make('li')
                row.append(make('span',[name,stateWord(task.state),task.agent].filter(Boolean).join(' · ')))
                if (task.state==='Complete') {
                    const details = actionButton('Results',async () => {
                        try { await workshopResults(panel,task,status) }
                        catch (error) { status.textContent = error.message }
                    })
                    details.setAttribute('aria-label','Results for '+name)
                    row.append(details)
                }
                const log = actionButton('Log',async () => {
                    try { await workshopTaskLog(panel,task,status) }
                    catch (error) { status.textContent = error.message }
                })
                log.setAttribute('aria-label','Log for '+name)
                row.append(log)
                recent.append(row)
            }
            const visibleCharts = groups.filter(([key]) => data.charts[key].length)
                .map(([key,title]) => chart(title,data.charts[key]))
            results.replaceChildren(...visibleCharts,make('h4','Recent tasks'),
                data.recent.length ? recent : make('p','No tasks match these filters.'))
            status.textContent = ''
        } catch (error) {
            if (nonce===latest) status.textContent = error.message
        }
    }
    for (const field of [range,kind,state]) field.input.onchange = refresh
    panel.replaceChildren(make('h3','Workshop task overview'),range.label,kind.label,state.label,metrics,results)
    await refresh()
    workshopLive(results,'tasks',refresh)
}

async function workshopTaskLog(panel,task,status) {
    const title = make('h3',task.name || task.kind)
    const details = make('dl')
    const log = make('pre')
    const note = make('p')
    log.style.whiteSpace = 'pre-wrap'
    log.style.overflowWrap = 'anywhere'
    const refresh = actionButton('Refresh log',load)
    const result = actionButton('Results', async () => {
        try { await workshopResults(panel,task,status) }
        catch (error) { status.textContent = error.message }
    })
    result.hidden = true
    let active = ['Running','Queued'].includes(task.state)
    let clockStart = null
    let elapsedCell = null
    function date(timestamp) {
        return timestamp===null ? '—' : new Date(timestamp * 1000).toLocaleString()
    }
    async function load() {
        if (refresh.disabled) return
        refresh.disabled = true
        try {
            const value = await (await workshopDeskRequest({action:'task-details',id:task.id})).json()
            title.textContent = value.name || value.type
            const fields = [['Task ID',value.id], ['Task type',value.type], ['Status',stateWord(value.state)],
                ['Agent',value.agent], ['Original file',value.originalName], ['Started',date(value.started)],
                ['Completed',date(value.completed)], ['Elapsed',value.elapsed]]
            if (value.resultText) fields.push(['Result',value.resultText])
            details.replaceChildren(...fields.flatMap(([label,text]) => {
                const cell = make('dd',text || '—')
                if (label === 'Elapsed') elapsedCell = cell
                return [make('dt',label), cell]
            }))
            clockStart = ['Running','Queued'].includes(value.state) ? (value.started ?? value.created) : null
            if (Number.isFinite(clockStart)) elapsedCell.textContent = workshopElapsed(clockStart, Date.now() / 1000)
            details.style.overflowWrap = 'anywhere'
            result.hidden = value.state!=='Complete'
            active = ['Running','Queued'].includes(value.state)
            log.textContent = value.log || 'No log entries yet.'
            note.textContent = value.truncated ? 'Showing the end of this task log.' : ''
            note.hidden = !value.truncated
            status.textContent = ''
        } catch (error) {
            status.textContent = error.message
        } finally {
            refresh.disabled = false
        }
    }
    panel.replaceChildren(title,details,result,refresh,note,log)
    await load()
    if (active) workshopLive(log,'tasks',() => {
        if (active) return load()
    }, undefined, now => {
        if (Number.isFinite(clockStart) && elapsedCell) elapsedCell.textContent = workshopElapsed(clockStart, now)
    })
}

async function workshopServiceOptions(panel, status) {
    const config = await (await workshopDeskRequest({action:'service-options'})).json()
    const workers = workshopField({label:'Maximum concurrent tasks',kind:'number',min:1,max:config.maxWorkers,required:true},
        config.workers)
    const vmaf = workshopField({label:'Default VMAF threads',kind:'number',min:1,max:20},
        config.vmafThreads ?? '')
    const form = document.createElement('form')
    const submit = make('button','Save')
    vmaf.input.placeholder = String(config.defaultVmafThreads)
    form.append(workers.label,vmaf.label,submit)
    form.onsubmit = async event => {
        event.preventDefault()
        submit.disabled = true
        try {
            const result = await (await workshopDeskRequest({action:'save-service-options',values:{
                workers:workers.input.valueAsNumber,
                vmafThreads:vmaf.input.value==='' ? null : vmaf.input.valueAsNumber
            }})).json()
            workers.input.value = result.workers
            vmaf.input.value = result.vmafThreads ?? ''
            vmaf.input.placeholder = String(result.defaultVmafThreads)
            status.textContent = 'Workshop service settings saved.'
        } catch (error) {
            status.textContent = error.message
        } finally {
            submit.disabled = false
        }
    }
    panel.replaceChildren(make('h3','Workshop service settings'),form)
}

async function workshopTaskEditor(panel, mode, saved, status) {
    const config = await (await workshopDeskRequest({action:'settings'})).json()
    const isSettings = mode==='settings'
    const form = document.createElement('form')
    const typeLabel = make('label','Task type')
    const type = document.createElement('select')
    type.setAttribute('aria-label','Task type')
    const fieldsPanel = document.createElement('section')
    const name = workshopField({label:'Task name',kind:'text',key:'name',maxLength:200},'')
    const submit = make('button',isSettings ? 'Save' : 'Queue task')
    let fields
    for (const task of config.tasks) type.add(new Option(task.label,task.id))
    typeLabel.append(type)
    function render() {
        const task = config.tasks.find(item => item.id===type.value)
        fields = (isSettings ? task.settings : task.inputs).map(spec =>
            workshopField(spec,isSettings ? task.values[spec.key] : spec.value))
        fieldsPanel.replaceChildren(...fields.flatMap(field => !isSettings && field.spec.kind==='subtitle' ?
            [field.label,workshopSubtitleFile(field,status)] : [field.label]))
        if (isSettings) fieldsPanel.prepend(make('p','Set concurrent tasks to 0 to disable this task type.'))
        if (isSettings && task.id==='subtitletranslator') {
            fieldsPanel.append(workshopTranslationPreview(task,fields.find(field => field.spec.key==='provider'),status))
        }
    }
    type.onchange = render
    if (isSettings) form.append(make('p','Service worker limit '+config.workers))
    form.append(typeLabel)
    if (!isSettings) form.append(name.label)
    form.append(fieldsPanel,submit)
    form.onsubmit = async event => {
        event.preventDefault()
        const kind = type.value
        submit.disabled = true
        type.disabled = true
        try {
            status.textContent = isSettings ? 'Saving task settings…' : 'Submitting Workshop task…'
            const values = await workshopInputs(fields)
            if (isSettings) {
                const updated = await (await workshopDeskRequest({action:'save-task-settings',kind,values})).json()
                config.tasks = updated.tasks
                render()
                status.textContent = 'Workshop task settings saved.'
            } else {
                await workshopDeskRequest({action:'submit',kind,inputs:values,name:name.input.value})
                name.input.value = ''
                render()
                await saved()
                status.textContent = 'Workshop task queued.'
            }
        } catch (error) {
            status.textContent = error.message
        } finally {
            submit.disabled = false
            type.disabled = false
        }
    }
    const heading = make('h3',isSettings ? 'Workshop task settings' : 'New Workshop task')
    panel.replaceChildren(heading,form)
    render()
}

function workshopTranslationPreview(task, provider, status) {
    const section = document.createElement('section')
    const inputs = task.inputs.map(spec => workshopField({...spec,required:false},spec.value))
    const output = workshopField({label:'Translated subtitle text',kind:'subtitle'},'')
    output.input.readOnly = true
    output.label.hidden = true
    const run = actionButton('Test translation',async () => {
        run.disabled = true
        output.label.hidden = true
        try {
            const values = await workshopInputs(inputs)
            values.LlmUid = provider.input.value || null
            const response = await workshopDeskRequest({action:'preview-translation',values})
            const result = await response.json()
            output.input.value = result.translatedSrt
            output.label.hidden = false
            status.textContent = `Translated ${result.cueCount} ${result.cueCount===1 ? 'cue' : 'cues'}. ${result.errorCount} left unchanged.`
        } catch (error) {
            status.textContent = error.message
        } finally {
            run.disabled = false
        }
    })
    run.type = 'button'
    section.append(make('h4','Translation preview'),...inputs.map(item => item.label),run,output.label)
    return section
}

async function workshopResults(panel, task, status) {
    const data = await (await workshopDeskRequest({action:'result',id:task.id})).json()
    const {tracks,srtContent,translatedSrt,syncedSubtitle,debug,...summary} = data
    const title = make('h3',task.name || task.kind)
    const links = Array.isArray(tracks) ? tracks.map((track,index) => [track.name || 'Track '+(index+1),index]) :
        [srtContent,translatedSrt,syncedSubtitle].some(text => typeof text==='string' && text) ? [['Subtitles',0]] : []
    const buttons = links.map(([name,index]) => actionButton('Download '+name,async () => {
        try {
            const response = await workshopDeskRequest({action:'subtitle',id:task.id,track:index})
            const filename = /filename="([^"\r\n]+)"/.exec(response.headers.get('Content-Disposition') || '')
            const href = URL.createObjectURL(await response.blob())
            const link = document.createElement('a')
            link.href = href
            link.download = filename ? filename[1] : 'subtitles.srt'
            link.click()
            setTimeout(() => URL.revokeObjectURL(href),1000)
        } catch (error) {
            status.textContent = error.message
        }
    }))
    const details = Object.entries(summary).map(([key,value]) => make('li',key+' · '+value))
    panel.replaceChildren(title,...buttons)
    if (details.length) {
        const list = document.createElement('ul')
        list.append(...details)
        panel.append(list)
    }
    if (typeof translatedSrt==='string' && translatedSrt.length<=65536) {
        const preview = workshopField({label:'Translated subtitle text',kind:'subtitle'},translatedSrt)
        preview.input.readOnly = true
        panel.append(preview.label)
    }
    if (debug) {
        const details = document.createElement('details')
        const report = workshopField({label:'Transcription diagnostics',kind:'subtitle'},JSON.stringify(debug,null,2))
        report.input.readOnly = true
        details.append(make('summary','Transcription diagnostics'),report.label)
        panel.append(details)
    }
}

async function workshopProviders(panel, status) {
    let profiles = await (await workshopDeskRequest({action:'providers'})).json()
    const form = document.createElement('form')
    const select = document.createElement('select')
    select.setAttribute('aria-label','Provider')
    const selection = make('label','Provider')
    selection.append(select)
    const kind = workshopField({label:'Provider type',kind:'select',
        choices:['compatible','ollama','lmstudio','openrouter'],
        choiceLabels:{compatible:'OpenAI-compatible',ollama:'Ollama',lmstudio:'LM Studio',openrouter:'OpenRouter'}},'compatible')
    const defaults = {ollama:'http://127.0.0.1:11434',lmstudio:'http://127.0.0.1:1234',
        openrouter:'https://openrouter.ai/api/v1'}
    const name = workshopField({label:'Provider name',kind:'text',required:true,maxLength:100},'')
    const url = workshopField({label:'Provider base URL',kind:'text',maxLength:2000},'')
    const model = workshopField({label:'Provider model',kind:'text',required:true,maxLength:200},'')
    const models = document.createElement('datalist')
    models.id = 'workshop-provider-models'
    model.input.setAttribute('list',models.id)
    const key = workshopField({label:'Provider key',kind:'text',maxLength:1024},'')
    key.input.type = 'password'
    key.input.autocomplete = 'new-password'
    const clear = workshopField({label:'Clear saved key',kind:'check'},false)
    const prompt = workshopField({label:'Test message',kind:'text',maxLength:4096},'')
    const result = make('p','')
    result.setAttribute('role','status')
    result.hidden = true
    const save = make('button','Save')
    const remove = actionButton('Remove provider',() => submit('delete'))
    const discover = actionButton('Find models',() => submit('models'))
    const test = actionButton('Send test message',() => submit('test'))
    for (const button of [remove,discover,test]) button.type = 'button'

    function updateType() {
        url.input.placeholder = defaults[kind.input.value] || ''
        url.input.required = !defaults[kind.input.value]
        key.label.hidden = kind.input.value==='ollama'
        clear.label.hidden = key.label.hidden || !profiles.find(item => item.id===select.value)?.hasKey
        models.replaceChildren()
    }

    function load() {
        const item = profiles.find(profile => profile.id===select.value)
        kind.input.value = item?.kind || 'compatible'
        name.input.value = item?.name || ''
        url.input.value = item?.url || ''
        model.input.value = item?.model || ''
        key.input.value = ''
        key.input.placeholder = item?.hasKey ? 'Saved key' : 'Optional'
        clear.input.checked = false
        prompt.input.value = ''
        result.hidden = true
        remove.disabled = !item
        updateType()
    }

    function populate(id) {
        select.replaceChildren(new Option('New provider',''),...profiles.map(item => new Option(item.name,item.id)))
        select.value = id || ''
        load()
    }

    async function submit(action) {
        const id = select.value || undefined
        const label = name.input.value.trim()
        const controls = [save,remove,select,discover,test,kind.input,name.input,url.input,
            model.input,key.input,clear.input,prompt.input]
        for (const control of controls) control.disabled = true
        try {
            const response = await workshopDeskRequest({action:'save-provider',provider:{action,id,
                kind:kind.input.value,name:label,url:url.input.value,model:model.input.value,
                key:key.input.value,clearKey:clear.input.checked,prompt:prompt.input.value}})
            const data = await response.json()
            if (action==='models') {
                models.replaceChildren(...data.models.map(value => new Option(value,value)))
                status.textContent = data.models.length ? `Found ${data.models.length} models.` : 'No models found.'
            } else if (action==='test') {
                result.textContent = data.response
                result.hidden = false
            } else {
                profiles = data
                populate(action==='save' ? (id || profiles.find(item => item.name===label)?.id) : '')
                status.textContent = action==='save' ? 'Workshop provider saved.' : 'Workshop provider removed.'
            }
        } catch (error) {
            status.textContent = error.message
        } finally {
            for (const control of controls) control.disabled = false
            remove.disabled = !select.value
        }
    }

    select.onchange = load
    kind.input.onchange = updateType
    form.onsubmit = event => {
        event.preventDefault()
        return submit('save')
    }
    const actions = make('div')
    actions.className = 'row'
    save.className = 'hot'
    remove.className = 'danger'
    actions.append(save,remove)
    form.append(selection,kind.label,name.label,url.label,model.label,models,discover,key.label,clear.label,
        actions,prompt.label,test,result)
    panel.replaceChildren(make('h3','Language models'),form)
    populate('')
}

async function workshopUploadStorage(panel, status) {
    const config = await (await workshopDeskRequest({action:'upload-storage'})).json()
    const cap = workshopField({label:'Upload storage limit (GB)',kind:'number',min:1,max:50,required:true},
        config.maxUploadStorageGb)
    const used = make('p')
    const uploads = make('ul')
    const empty = make('p','No stored uploads.')
    const submit = make('button','Save')
    const removeAll = actionButton('Remove all uploads',() => remove())
    const newer = actionButton('Newer uploads',() => navigate(false))
    const older = actionButton('Older uploads',() => navigate(true))
    const navigation = make('div')
    navigation.append(newer,older)
    const form = document.createElement('form')
    const format = new Intl.NumberFormat(undefined,{maximumFractionDigits:2})
    let cursor = null
    let nextCursor = null
    const previous = []
    let busy = false
    let livePending = false
    let savedLimit = config.maxUploadStorageGb
    function render(state, preserveDraft=false) {
        nextCursor = state.nextCursor ?? null
        newer.hidden = previous.length===0
        older.hidden = nextCursor===null
        if (!preserveDraft || cap.input.value===String(savedLimit)) cap.input.value = state.maxUploadStorageGb
        savedLimit = state.maxUploadStorageGb
        used.textContent = size(state.usedUploadBytes) + ' in use'
        empty.hidden = state.uploads.length > 0
        empty.textContent = cursor || nextCursor ? 'No files on this page.' : 'No stored uploads.'
        removeAll.hidden = !state.uploads.length && !state.nextCursor && !state.usedUploadBytes
        uploads.replaceChildren(...state.uploads.map(upload => {
            const row = make('li')
            const expiry = new Date(upload.expires * 1000)
            const description = [upload.agent, size(upload.bytes), 'Expires ' + expiry.toLocaleString()]
            const download = make('a','Download')
            download.href = '/workshop-upload/' + encodeURIComponent(upload.id)
            download.download = upload.name
            const removeOne = actionButton('Remove',() => remove(upload))
            removeOne.setAttribute('aria-label','Remove ' + upload.name)
            row.append(make('strong',upload.name), make('p',description.filter(Boolean).join(' · ')))
            if (expiry > new Date()) row.append(download)
            row.append(removeOne)
            return row
        }))
    }
    function reset(state) {
        cursor = null
        previous.length = 0
        render(state)
    }
    function finishAction() {
        busy = false
        if (livePending) {
            livePending = false
            refreshLive()
        }
    }
    async function refreshLive() {
        if (!uploads.isConnected || cursor!==null) return
        if (busy) {
            livePending = true
            return
        }
        busy = true
        try {
            const state = await (await workshopDeskRequest({action:'upload-storage'})).json()
            if (uploads.isConnected) render(state,true)
        } catch (error) {
            if (uploads.isConnected) status.textContent = error.message
        } finally {
            finishAction()
        }
    }
    async function navigate(forward) {
        if (busy) return
        const target = forward ? nextCursor : previous.at(-1)
        if (target===undefined || (forward && target===null)) return
        busy = true
        try {
            const page = await (await workshopDeskRequest({action:'upload-storage',cursor:target})).json()
            if (forward) previous.push(cursor)
            else previous.pop()
            cursor = target
            render(page)
            navigation.scrollIntoView({block:'nearest'})
        } catch (error) {
            status.textContent = error.message
        } finally {
            finishAction()
        }
    }
    async function remove(upload) {
        if (busy) return
        if (!confirm(upload ? 'Remove ' + upload.name + ' from the Workshop?' : 'Remove all stored Workshop uploads?')) return
        const request = upload ? {action:'delete-upload',id:upload.id} : {action:'delete-all-uploads'}
        busy = true
        try {
            const result = await (await workshopDeskRequest(request)).json()
            const current = await (await workshopDeskRequest({action:'upload-storage'})).json()
            reset(current)
            const messages = [result.removed + (result.removed===1 ? ' upload removed.' : ' uploads removed.')]
            if (result.protected) messages.push(result.protected + ' kept for active tasks.')
            if (result.failed) messages.push(result.failed + ' could not be removed.')
            status.textContent = messages.join(' ')
        } catch (error) {
            status.textContent = error.message
        } finally {
            finishAction()
        }
    }
    function size(bytes) {
        if (bytes < 1024) return format.format(bytes) + ' B'
        if (bytes < 1024 ** 2) return format.format(bytes / 1024) + ' KiB'
        if (bytes < 1024 ** 3) return format.format(bytes / (1024 ** 2)) + ' MB'
        return format.format(bytes / (1024 ** 3)) + ' GB'
    }
    form.append(used,cap.label,submit)
    form.onsubmit = async event => {
        event.preventDefault()
        if (busy) return
        busy = true
        submit.disabled = true
        try {
            const response = await workshopDeskRequest({action:'save-upload-storage',
                maxUploadStorageGb:cap.input.valueAsNumber})
            reset(await response.json())
            status.textContent = 'Upload storage settings saved.'
        } catch (error) {
            status.textContent = error.message
        } finally {
            finishAction()
            submit.disabled = false
        }
    }
    panel.replaceChildren(make('h3','Workshop upload storage'),form,empty,navigation,uploads,removeAll)
    render(config)
    workshopLive(uploads,'uploads',refreshLive)
}

async function workshopModels(panel, status) {
    const list = document.createElement('ul')
    const active = model => ['Queued','Running'].includes(model.state)
    const size = bytes => new Intl.NumberFormat(undefined,{maximumFractionDigits:1}).format(bytes/1048576)+' MB'
    let timer
    panel.replaceChildren(make('h3','Speech models'),list)

    async function change(model, action, button) {
        button.disabled = true
        clearTimeout(timer)
        try {
            await workshopDeskRequest({action,model:model.model})
            status.textContent = ''
            await refresh()
        } catch (error) {
            status.textContent = error.message
            button.disabled = false
        }
    }

    async function refresh() {
        const response = await workshopDeskRequest({action:'models'})
        const data = await response.json()
        if (!list.isConnected) return
        clearTimeout(timer)
        const rows = data.models.map(model => {
            const row = document.createElement('li')
            const label = model.model+' · '+size(model.bytes)+' · '+model.state
            row.append(make('span',label))
            if (model.progress && active(model)) {
                const progress = document.createElement('progress')
                progress.max = model.bytes
                progress.value = model.progress.completed
                progress.setAttribute('aria-label',model.model+' download progress')
                row.append(' ',progress,' '+size(model.progress.completed)+' downloaded')
            }
            if (model.error) row.append(' ',make('small',model.error))
            if (model.state!=='Installed' && model.state!=='Path in use') {
                const action = active(model) ? 'cancel-model' : 'install-model'
                const button = actionButton(active(model) ? 'Cancel' : 'Download',() => change(model,action,button))
                button.setAttribute('aria-label',(active(model) ? 'Cancel ' : 'Download ')+model.model+' model')
                row.append(' ',button)
            }
            return row
        })
        list.replaceChildren(...rows)
        if (data.models.some(active)) {
            timer = setTimeout(() => {
                if (list.isConnected && list.closest('dialog')?.open) {
                    refresh().catch(error => { status.textContent = error.message })
                }
            },1200)
        }
    }

    await refresh()
}
