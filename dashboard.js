"use strict"
// The Dashboard page: what Noctiflux is doing now, what went wrong and what it has done lately.
;(() => {
    const host = () => document.getElementById('dashboard')
    const node = (tag, className, ...kids) => {
        const created = document.createElement(tag)
        if (className) created.className = className
        created.append(...kids.filter(kid => kid !== null && kid !== undefined))
        return created
    }
    const many = (count, one, more = one + 's') => count.toLocaleString() + ' ' + (count === 1 ? one : more)
    const agentStates = {0: ['Offline', 'bad'], 1: ['Ready', 'good'], 2: ['Working', 'busy'], 3: ['Disabled', 'off'], 4: ['Outside its schedule', 'off'], 8: ['Set to run no jobs', 'off']}
    let built = null

    function size(bytes) {
        const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
        let value = Math.abs(bytes), unit = 0
        while (value >= 1000 && unit < units.length - 1) { value /= 1000; unit++ }
        return value.toLocaleString(undefined, {maximumFractionDigits: unit && value < 100 ? 1 : 0}) + ' ' + units[unit]
    }
    function ago(seconds) {
        const passed = Math.max(0, Date.now() / 1000 - seconds)
        if (passed < 60) return 'just now'
        const format = new Intl.RelativeTimeFormat(document.documentElement.lang || 'en', {numeric: 'auto'})
        if (passed < 3600) return format.format(-Math.floor(passed / 60), 'minute')
        if (passed < 86400) return format.format(-Math.floor(passed / 3600), 'hour')
        return format.format(-Math.floor(passed / 86400), 'day')
    }
    function change(before, after) {
        if (!(before > 0) || !(after > 0)) return ''
        const part = Math.round((1 - after / before) * 100)
        return size(before) + ' to ' + size(after) + (part > 0 ? ', ' + part + '% smaller' : part < 0 ? ', ' + -part + '% larger' : '')
    }
    const link = (text, page, status) => {
        const created = node('a', '', text)
        created.href = '#' + page
        if (status !== undefined) created.dataset.status = status
        if (status !== undefined) created.onclick = () => queueViews.open(status)
        return created
    }

    function panel(title, className, ...rest) {
        const body = node('div', 'dash-body panel-body')
        const count = node('span', 'dash-count')
        const section = node('section', className, node('div', 'panel-head', node('h2', '', title), count, ...rest), body)
        return {section, body, count}
    }

    // A panel that is all picture: its title and controls lie over it.
    function bare(title) {
        return node('div', 'panel-bare', node('div', 'panel-head', node('h2', '', title)))
    }

    let arrange = null
    function build() {
        const parts = {
            cover: node('div', 'dash-cover'), says: node('div', ''), actions: node('div', 'dash-actions'), start: panel('Get started', 'dash-start'), paused: node('section', 'dash-paused'),
            tiles: node('div', 'dash-tiles'),
            overview: bare('Overview'), numbers: bare('Numbers'),
            running: panel('In progress', ''), attention: panel('Needs attention', ''),
            activity: panel('Last 14 days', ''), finished: panel('Just finished', '', link('See all', 'queue', '1')),
            libraries: panel('Libraries', 'dash-libraries', link('Manage libraries', 'libraries')), agents: panel('Agents', 'dash-agents', link('See agents', 'agentResources')),
        }
        parts.cover.append(drawing(), parts.says, parts.actions)
        parts.overview.append(parts.cover)
        parts.numbers.append(parts.tiles)
        const board = node('div')
        // The notice that the queue is paused is no panel: it stays on top in every layout.
        host().append(parts.paused, board)
        const panels = [['overview', 'Overview', parts.overview, 6], ['start', 'Get started', parts.start.section, 6], ['numbers', 'Numbers', parts.numbers, 6],
            ['running', 'In progress', parts.running.section, 3], ['attention', 'Needs attention', parts.attention.section, 3], ['activity', 'Last 14 days', parts.activity.section, 3],
            ['finished', 'Just finished', parts.finished.section, 3], ['libraries', 'Libraries', parts.libraries.section, 6], ['agents', 'Agents', parts.agents.section, 6]]
            .map(([id, title, element, w]) => ({id, title, element, w, needed: id === 'attention', floating: ['overview', 'numbers'].includes(id)}))
        arrange = () => panelBoards.board({id: 'dashboard', name: 'Dashboard', host: board, panels, layouts: {
            Default: panels.map(({id}) => ({id})),
            'Watch the work': [{id: 'overview', hide: true}, {id: 'start'}, {id: 'running', w: 4}, {id: 'attention', w: 2}, {id: 'numbers'}, {id: 'finished'}, {id: 'activity'}, {id: 'agents'}, {id: 'libraries', fold: true}],
            'Numbers first': [{id: 'overview', hide: true}, {id: 'start'}, {id: 'numbers'}, {id: 'activity', w: 4}, {id: 'attention', w: 2}, {id: 'finished'}, {id: 'running'}, {id: 'libraries'}, {id: 'agents'}],
        }})
        return parts
    }

    // The cover's picture: a blueprint seen at night. It lights up while files are being worked on.
    function drawing() {
        const shape = (tag, props, ...kids) => {
            const created = document.createElementNS('http://www.w3.org/2000/svg', tag)
            for (const [key, value] of Object.entries(props)) created.setAttribute(key, value)
            created.append(...kids)
            return created
        }
        const lines = []
        for (let x = 600; x <= 1200; x += 30) lines.push(`M${x} 0V260`)
        for (let y = 10; y < 260; y += 30) lines.push(`M600 ${y}H1200`)
        const step = ([x, y]) => [shape('rect', {class: 'cover-node', x, y, width: 96, height: 44, rx: 9}),
            shape('rect', {class: 'cover-label', x: x + 14, y: y + 13, width: 46, height: 6, rx: 3}), shape('rect', {class: 'cover-label', x: x + 14, y: y + 25, width: 30, height: 5, rx: 2.5})]
        const picture = shape('svg', {class: 'cover-art', viewBox: '0 0 1200 260', preserveAspectRatio: 'xMaxYMid slice', 'aria-hidden': 'true'},
            shape('path', {class: 'cover-grid', d: lines.join('')}),
            shape('path', {class: 'cover-moon', d: 'M1112 22a40 40 0 1 0 38 56 34 34 0 1 1-38-56z'}),
            shape('path', {class: 'cover-wire', d: 'M786 142c40 0 40-52 84-52M966 90c40 0 34 60 78 60'}),
            shape('path', {class: 'cover-wire', d: 'M786 142c40 0 40 52 84 52M966 194c40 0 34-44 78-44'}),
            ...[[690, 120], [870, 68], [870, 172], [1044, 128]].flatMap(step))
        return picture
    }

    function job(data, record, kind) {
        const saved = data.jobs.find(entry => entry.id === record.id)
        if (!saved) return null
        const files = consoleArea(data, 'Files'), logs = consoleArea(data, 'Log')
        const row = node('div', 'dash-job')
        row.dataset.row = record.id
        const name = saved.display_name || saved.name
        const details = [saved.flow, record.library]
        if (kind === 'finished') details.push(change(record.input_bytes, record.output_bytes))
        if (record.finished) details.push(ago(record.finished))
        // A stage is sometimes the identifier of a step, which says nothing to a reader.
        if (kind === 'running' && saved.stage && !/^[a-z_]+(\.[a-z_0-9]+)+$/.test(saved.stage)) details.push(saved.stage)
        const text = node('div', 'dash-job-text', node('strong', '', name), node('small', '', details.filter(Boolean).join(' · ')))
        if (kind === 'failed' && saved.stage) text.append(node('small', 'dash-reason', saved.stage))
        if (kind === 'running') {
            const percent = saved.overall_percent > 0 ? saved.overall_percent : saved.step_percent
            const bar = node('progress')
            bar.max = 100
            if (percent > 0) bar.value = percent
            bar.setAttribute('aria-label', name + ' progress')
            const left = saved.step_info?.ETA
            text.append(node('div', 'dash-progress', bar, node('span', '', [percent > 0 ? Math.floor(percent) + '%' : 'Working',
                left ? (typeof left === 'string' ? left : JSON.stringify(left)) + ' left' : ''].filter(Boolean).join(' · '))))
        }
        const actions = node('div', 'dash-job-actions')
        if (files && data.role !== 'viewer' && kind === 'failed') actions.append(actionButton('Try again', () => post('/job-action', {id: record.id, action: 'retry'})))
        if (logs && kind !== 'finished') actions.append(actionButton('Log', () => showJobViewer(saved, 'runner')))
        else if (files) actions.append(actionButton('Details', () => showJobViewer(saved, 'info')))
        row.append(text, actions)
        return row
    }

    function tile(label, value, detail, page, status, tone = '') {
        const created = link('', page, status)
        created.className = 'dash-tile' + (tone ? ' ' + tone : '')
        created.dataset.row = label
        created.append(node('span', 'dash-tile-label', label), node('strong', '', value), node('small', '', detail || '\u00a0'))
        return created
    }

    // One bar per day in the browser's own time zone.
    function days(activity, length) {
        const today = new Date()
        const list = Array.from({length}, (_, index) => {
            const date = new Date(today.getFullYear(), today.getMonth(), today.getDate() - (length - 1 - index))
            return {date, key: date.toDateString(), finished: 0, failed: 0}
        })
        const byKey = new Map(list.map(day => [day.key, day]))
        for (const slot of activity) {
            const day = byKey.get(new Date(slot.at * 1000).toDateString())
            if (day) { day.finished += slot.finished; day.failed += slot.failed }
        }
        return list
    }

    function chart(list) {
        const top = Math.max(1, ...list.map(day => day.finished + day.failed))
        const label = day => day.date.toLocaleDateString(undefined, {weekday: 'short', month: 'short', day: 'numeric'})
        const reading = node('output', 'dash-reading')
        const totals = many(list.reduce((sum, day) => sum + day.finished, 0), 'file') + ' finished, '
            + list.reduce((sum, day) => sum + day.failed, 0).toLocaleString() + ' failed'
        reading.textContent = totals
        const bars = node('div', 'dash-bars', ...list.map(day => {
            const column = node('button', 'dash-bar')
            column.type = 'button'
            const text = label(day) + ': ' + many(day.finished, 'file') + ' finished, ' + day.failed.toLocaleString() + ' failed'
            column.setAttribute('aria-label', text)
            for (const [name, count] of [['failed', day.failed], ['finished', day.finished]]) {
                if (!count) continue
                const part = node('span', name)
                part.style.height = Math.max(3, count / top * 100) + '%'
                column.append(part)
            }
            column.onpointerenter = column.onfocus = () => { reading.textContent = text }
            column.onpointerleave = column.onblur = () => { reading.textContent = totals }
            return column
        }))
        const short = day => day.date.toLocaleDateString(undefined, {month: 'short', day: 'numeric'})
        const table = node('table', '', node('thead', '', node('tr', '', ...['Day', 'Finished', 'Failed'].map(name => node('th', '', name)))),
            node('tbody', '', ...list.toReversed().map(day => node('tr', '', node('td', '', label(day)),
                node('td', '', day.finished.toLocaleString()), node('td', '', day.failed.toLocaleString())))))
        return [reading, node('div', 'dash-plot', node('span', 'dash-top', top.toLocaleString()), bars),
            node('div', 'dash-axis', node('span', '', short(list[0])), node('span', '', 'Today')),
            node('div', 'dash-legend', node('span', 'finished', 'Finished'), node('span', 'failed', 'Failed')),
            node('details', '', node('summary', '', 'Show as a table'), table)]
    }

    function start(data, view) {
        const admin = data.role === 'admin'
        const steps = []
        if (admin) steps.push({done: data.secured, title: 'Protect it with a password', text: 'Nobody has to sign in yet. Create the first administrator.',
            action: ['Create an administrator', editSignInSettings]})
        if (window.librarySetup.allowed(data)) steps.push({done: data.libraries.length > 0, title: 'Add your first library',
            text: 'Pick a folder and what should happen to the files in it. Three short questions.', action: ['Add a library', window.librarySetup.open]})
        if (view.counts) {
            const finished = Boolean(view.counts[1])
            steps.push({done: finished, title: 'See your first file finish',
                text: view.running.length ? 'It is being worked on now.' : data.libraries.length ? 'New files in your library start by themselves. You can also add one by hand.'
                    : 'Files in a library start by themselves, or add one by hand.',
                action: consoleArea(data, 'Files') && data.role !== 'viewer' && data.libraries.length ? ['Add files', addFiles] : null})
        }
        return steps
    }
    function addFiles() { document.getElementById('manualOpen').click() }

    function drawStart(steps) {
        const next = steps.findIndex(step => !step.done)
        return [node('ol', 'dash-steps', ...steps.map((step, index) => {
            const row = node('li', step.done ? 'done' : '', node('div', '', node('strong', '', step.title),
                node('small', '', step.done ? 'Done' : step.text)))
            row.dataset.row = step.title
            if (!step.done && step.action) {
                const go = actionButton(...step.action)
                if (index === next) go.className = 'hot'
                row.append(go)
            }
            return row
        }))]
    }

    function attention(data, view) {
        const rows = (view.failed || []).map(record => job(data, record, 'failed')).filter(Boolean)
        const notice = (key, title, text, action) => {
            const row = node('div', 'dash-job', node('div', 'dash-job-text', node('strong', '', title), node('small', 'dash-reason', text)),
                action ? node('div', 'dash-job-actions', action) : null)
            row.dataset.row = key
            return row
        }
        const notices = data.libraries.filter(library => library.enabled && library.issue)
            .map(library => notice('library-' + library.id, 'Library ' + library.name, library.issue, link('Open libraries', 'libraries')))
        for (const flow of data.flows || []) {
            if (flow.compatibilityError && flow.in_use) notices.push(notice('flow-' + flow.id, 'Blueprint ' + flow.name, flow.compatibilityError, link('Open blueprints', 'blueprints')))
        }
        for (const agent of view.agents || []) {
            if (agent.status === 0) notices.push(notice('agent-' + agent.uid, 'Agent ' + agent.name, 'Offline', link('See agents', 'agentResources')))
        }
        for (const [index, problem] of (view.backups || []).entries()) {
            const open = node('button', '', 'Open backups')
            open.type = 'button'
            open.onclick = () => editBackups()
            notices.push(notice('backups-' + index, 'Server backups', problem, open))
        }
        const guards = view.safeguards
        if (guards?.waiting) notices.push(notice('approvals', many(guards.waiting, 'result') + (guards.waiting === 1 ? ' waits' : ' wait') + ' for your approval', 'The originals stay as they are until you decide.', link('Compare and approve', 'safeguards')))
        if (view.requests) notices.push(notice('requests', many(view.requests, 'request') + (view.requests === 1 ? ' waits' : ' wait') + ' for your answer', 'Somebody asks for a movie or a series.', link('Open Requests', 'requests')))
        if (guards?.damaged) notices.push(notice('damaged', many(guards.damaged, 'damaged file') + ' found', 'The file health check could not read ' + (guards.damaged === 1 ? 'it' : 'them') + ' without errors.', link('See the list', 'safeguards')))
        for (const hold of guards?.holds || []) notices.push(notice('hold-' + hold.kind + hold.library, 'New files wait' + (hold.library ? ' in ' + hold.library : ''), hold.reason, link('Pause rules', 'safeguards')))
        for (const [index, problem] of (view.storage || []).entries()) notices.push(notice('storage-' + index, 'Files from ' + problem.connection + ' are not arriving', problem.reason, link('Open Storage', 'storage')))
        for (const [index, problem] of (view.torrents || []).entries()) notices.push(notice('torrent-' + index, problem.name + ' needs attention', problem.reason, link('Open Torrents', 'torrents')))
        for (const [index, problem] of (view.feeds || []).entries()) notices.push(notice('feed-' + index, problem.name + ' could not be read', problem.reason, link('Open Feeds', 'feeds')))
        const others = (view.counts?.[4] || 0) - (view.cancelled || 0) - rows.length
        built.attention.count.textContent = notices.length + rows.length + Math.max(0, others) || ''
        const more = others > 0 ? [node('p', 'dash-more', link('See all failed files', 'queue', '4'))] : []
        return notices.length + rows.length ? [...notices, ...rows, ...more] : [node('p', 'dash-empty', 'Nothing needs you right now.')]
    }

    function libraryCard(data, view, library) {
        const count = view.libraries?.[library.library_uid] || {}
        const waiting = (count[0] || 0) + (count[-1] || 0) + (count[-3] || 0)
        const flow = library.formula ? (data.libraryFormulas || data.formulas || []).find(formula => formula.uid === library.formula)
            : [...(data.queueFlows || data.flows || []), ...(data.libraryFailureFlows || [])].find(entry => entry.id === library.flow)
        const state = !library.enabled ? ['Paused', 'off'] : library.issue ? ['Problem', 'bad'] : count[2] ? ['Working', 'busy'] : waiting ? ['Waiting', ''] : ['Up to date', 'good']
        const card = node('article', 'dash-library', node('div', 'dash-head', node('strong', '', library.name), node('span', 'dash-state ' + state[1], state[0])),
            node('small', '', library.path), node('small', '', flow ? 'Runs ' + flow.name : 'Its blueprint is missing'),
            node('p', 'dash-counts', [waiting ? many(waiting, 'file') + ' waiting' : '', count[2] ? count[2].toLocaleString() + ' in progress' : '',
                (count[1] || 0).toLocaleString() + ' done', count[4] ? count[4].toLocaleString() + ' failed or canceled' : ''].filter(Boolean).join(' · ')))
        card.dataset.row = library.id
        return card
    }

    window.renderDashboard = data => {
        const view = data.dashboard
        if (!view || !host()) return
        built ??= build()
        const minute = Math.floor(Date.now() / 60000)
        const access = [data.role, data.permissions]
        const files = Boolean(view.counts), counts = view.counts || {}
        const libraries = consoleArea(data, 'Libraries'), addLibrary = window.librarySetup.allowed(data)
        const list = days(view.activity || [], view.days)
        const today = list.at(-1)

        const steps = start(data, view)
        const unfinished = steps.some(step => !step.done)
        built.start.section.hidden = !unfinished || data.role === 'viewer'
        if (!built.start.section.hidden) redraw(built.start.body, steps.map(step => [step.title, step.done, step.text, Boolean(step.action)]), () => drawStart(steps))

        redraw(built.actions, access, () => {
            const row = []
            if (files && consoleArea(data, 'Files') && data.role !== 'viewer') row.push(actionButton('Add files', addFiles))
            if (addLibrary) {
                const add = actionButton('New library', window.librarySetup.open)
                add.className = 'hot'
                row.unshift(add)
            }
            if (consoleArea(data, 'Flows') && data.role !== 'viewer') {
                const draw = node('a', 'button', 'New blueprint')
                draw.href = '/blueprints/editor#new:process'
                row.push(draw)
            }
            return row
        })
        built.paused.hidden = !data.settings.paused
        redraw(built.paused, access, () => [node('strong', '', 'The queue is paused. No new files are started.'),
            ...(consoleArea(data, 'PauseProcessing', data.role !== 'viewer') ? [actionButton('Resume queue', () => document.getElementById('pause').click())] : [])])

        const waiting = (counts[0] || 0) + (counts[-1] || 0) + (counts[-3] || 0)
        const held = (counts[-1] || 0) + (counts[-3] || 0)
        const failed = Math.max(0, (counts[4] || 0) - (view.cancelled || 0))
        const saved = view.saved ? view.saved.before - view.saved.after : 0
        const tiles = files ? [
            ['Working now', (counts[2] || 0).toLocaleString(), data.settings.runners === undefined ? '' : 'Room for ' + many(data.settings.runners, 'job') + ' on this server', 'queue', '2', counts[2] ? 'busy' : ''],
            ['Waiting', waiting.toLocaleString(), held ? held.toLocaleString() + ' on hold or outside the schedule' : '', 'queue', '0'],
            ['Finished today', today.finished.toLocaleString(), (counts[1] || 0).toLocaleString() + ' in total', 'queue', '1'],
            ['Failed', failed.toLocaleString(), view.cancelled ? 'And ' + view.cancelled.toLocaleString() + ' canceled' : '', 'queue', '4', failed ? 'bad' : ''],
        ] : []
        const busyNow = counts[2] || 0
        const says = data.settings.paused && files ? 'The queue is paused' : busyNow ? 'Working on ' + many(busyNow, 'file')
            : waiting ? many(waiting, 'file') + ' waiting' : libraries && !data.libraries.length ? 'Welcome to Noctiflux' : failed ? many(failed, 'file') + ' need' + (failed === 1 ? 's' : '') + ' a look' : 'All caught up'
        const more = files ? [waiting && (busyNow || data.settings.paused) ? many(waiting, 'file') + ' waiting' : '', today.finished ? many(today.finished, 'file') + ' finished today' : '',
            failed && (busyNow || waiting || data.settings.paused) ? failed.toLocaleString() + ' failed' : ''].filter(Boolean).join(' · ') : ''
        redraw(built.says, [says, more], () => [node('h2', '', says), node('p', '', more || (libraries && !data.libraries.length ? 'Choose a folder and what should happen to the files in it.' : 'New files in your libraries start by themselves.'))])
        for (const part of built.cover.querySelectorAll('.cover-wire,.cover-node')) part.classList.toggle('lit', busyNow > 0)
        if (view.saved) tiles.push([saved < 0 ? 'Space added' : 'Space saved', size(saved), view.saved.files ? 'Across ' + many(view.saved.files, 'file') : 'Nothing measured yet', 'reports'])
        redraw(built.tiles, tiles, () => tiles.map(entry => tile(...entry)))

        for (const part of ['running', 'activity', 'finished']) built[part].section.hidden = !files
        if (files) {
            const shown = ids => data.jobs.filter(entry => ids.some(record => record.id === entry.id))
            const busy = view.running.map(record => job(data, record, 'running')).filter(Boolean)
            redraw(built.running.body, [view.running, shown(view.running)], () => busy.length ? busy
                : [node('p', 'dash-empty', waiting ? data.settings.paused ? many(waiting, 'file') + ' waiting for the queue to resume.' : many(waiting, 'file') + ' waiting to start.' : 'Nothing is running. New files in your libraries start by themselves.')], access)
            redraw(built.finished.body, [view.finished, shown(view.finished)], () => {
                const done = view.finished.map(record => job(data, record, 'finished')).filter(Boolean)
                return done.length ? done : [node('p', 'dash-empty', 'Finished files are listed here.')]
            }, [access, minute])
            redraw(built.activity.body, list.map(day => [day.key, day.finished, day.failed]), () => list.some(day => day.finished || day.failed) ? chart(list)
                : [node('p', 'dash-empty', 'A bar for each day appears here once files have been processed.')])
        }
        redraw(built.attention.body, [view.failed, view.counts?.[4], view.cancelled, view.agents, view.backups, view.safeguards, view.storage, view.feeds, view.torrents, view.requests, data.libraries.map(library => [library.id, library.name, library.enabled, library.issue]),
            (data.flows || []).filter(flow => flow.compatibilityError && flow.in_use).map(flow => [flow.id, flow.name, flow.compatibilityError]),
            data.jobs.filter(entry => (view.failed || []).some(record => record.id === entry.id))], () => attention(data, view), [access, minute])

        built.libraries.section.hidden = !libraries
        redraw(built.libraries.body, [data.libraries, view.libraries], () => data.libraries.length ? data.libraries.map(library => libraryCard(data, view, library))
            : [node('p', 'dash-empty', 'No libraries yet. A library is a folder Noctiflux watches: files in it go through a blueprint by themselves.')],
            [access, (data.queueFlows || data.flows || []).map(flow => [flow.id, flow.name])])
        built.agents.section.hidden = !view.agents
        if (view.agents) redraw(built.agents.body, view.agents, () => view.agents.map(agent => {
            const row = node('div', 'dash-agent', node('strong', '', agent.name), node('span', 'dash-state ' + (agentStates[agent.status]?.[1] || 'off'), agentStates[agent.status]?.[0] || 'Unknown'),
                node('small', '', 'Up to ' + many(agent.flowRunners, 'job') + ' at a time'))
            row.dataset.row = agent.uid
            return row
        }))
        // Laid out once the panels this account may not see are out of the way.
        if (arrange) { arrange(); arrange = null; dispatchEvent(new Event('boardready')) }
    }
})()
