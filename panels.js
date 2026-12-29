"use strict"
// Pages made of panels: each one can be moved, resized, folded, hidden or opened in its own window,
// and an arrangement can be kept as a named layout. Used by the Dashboard, the Queue and the Blueprint editor.
const panelBoards = (() => {
    const {node, icon, prefs, solo} = consoleShell
    const FORMAT = 'noctiflux.layout'
    const COLUMNS = 6
    const small = () => matchMedia('(max-width:900px)').matches
    const clamp = (value, low, high) => Math.min(high, Math.max(low, value))
    const same = (one, two) => JSON.stringify(one) === JSON.stringify(two)
    const boards = []

    // ----- what just changed, said aloud for screen readers. With `undo` or `always` it is also shown.
    let said, saidTimer
    function say(text, {undo, always} = {}) {
        said ??= node('div', {className: 'panel-said'})
        // Nothing outside an open dialog can be reached, so the message goes inside it.
        const home = document.querySelector('dialog[open]') || document.body
        if (said.parentElement !== home) home.append(said)
        said.setAttribute('role', 'status')
        const shown = Boolean(undo || always)
        said.classList.toggle('shown', shown)
        said.replaceChildren(node('span', {textContent: text}), ...(undo ? [node('button', {type: 'button', textContent: 'Undo', onclick: () => { said.classList.remove('shown'); undo() }})] : []))
        clearTimeout(saidTimer)
        saidTimer = setTimeout(() => { if (!said.contains(document.activeElement)) said.classList.remove('shown') }, 7000)
    }

    // ----- a small menu under a button. entries: {text, run, checked, off}, or null for a line.
    function openMenu(button, label, entries) {
        const home = button.ownerDocument
        const list = node('div', {className: 'panel-menu', popover: 'auto'})
        list.setAttribute('role', 'menu')
        list.setAttribute('aria-label', label)
        list.append(...entries.map(entry => {
            if (!entry) return node('hr')
            const row = node('button', {type: 'button', textContent: entry.text, disabled: Boolean(entry.off), onclick: () => { list.hidePopover(); button.focus({preventScroll: true}); entry.run() }})
            row.setAttribute('role', entry.checked === undefined ? 'menuitem' : 'menuitemradio')
            if (entry.checked !== undefined) row.setAttribute('aria-checked', String(entry.checked))
            return row
        }))
        list.addEventListener('keydown', event => {
            const rows = [...list.querySelectorAll('button:enabled')], at = rows.indexOf(home.activeElement)
            const next = {ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: rows.length - 1}[event.key]
            if (next !== undefined) { event.preventDefault(); rows.at(next % rows.length)?.focus() }
            if (event.key === 'Tab') { event.preventDefault(); list.hidePopover(); button.focus() }
        })
        const view = home.defaultView
        function position() {
            const under = button.getBoundingClientRect()
            if (under.bottom < 0 || under.top > view.innerHeight) return list.hidePopover()
            list.style.left = clamp(under.right - list.offsetWidth, 8, view.innerWidth - list.offsetWidth - 8) + 'px'
            list.style.top = (under.bottom + 4 + list.offsetHeight > view.innerHeight ? Math.max(8, under.top - 4 - list.offsetHeight) : under.bottom + 4) + 'px'
        }
        list.addEventListener('toggle', event => {
            if (event.newState !== 'closed') return
            view.removeEventListener('scroll', position, true)
            button.setAttribute('aria-expanded', 'false')
            if (list.contains(home.activeElement)) button.focus({preventScroll: true})
            list.remove()
        })
        home.body.append(list)
        list.showPopover()
        position()
        button.setAttribute('aria-expanded', 'true')
        list.querySelector('[aria-checked=true]:enabled,button:enabled')?.focus({preventScroll: true})
        view.addEventListener('scroll', position, true)
    }

    function dialog(title, ...content) {
        const box = node('dialog', {className: 'tool-dialog'}, node('h2', {textContent: title}), ...content)
        box.setAttribute('aria-label', title)
        box.onclose = () => box.remove()
        document.body.append(box)
        box.showModal()
        return box
    }

    // kind 'grid': rows of six columns that fill the page. kind 'columns': panels beside one main area that always stays.
    // panels: {id, title, element, w, needed, floating, main}. `needed` ones can be folded but not hidden.
    // layouts: {name: [{id, w, h, fold, hide}, ...]}; the first is the one a page starts with.
    function board({id, name, host, panels, layouts, kind = 'grid'}) {
        const columns = kind === 'columns'
        const known = new Map(panels.map(panel => [panel.id, panel]))
        const builtIn = Object.keys(layouts)
        const away = new Map()
        const past = []
        let state

        // ----- arrangements
        const [least, most] = columns ? [180, 640] : [2, COLUMNS]
        function tidy(entry, panel) {
            const width = Number.isFinite(entry.w) ? clamp(Math.round(entry.w), least, most) : panel.w
            const kept = {id: panel.id, w: width}
            if (!columns && !panel.floating && Number.isFinite(entry.h) && entry.h > 0) kept.h = clamp(Math.round(entry.h), 140, 2000)
            if (entry.fold === true && !panel.main) kept.fold = true
            if (entry.hide === true && !panel.main && !panel.needed) kept.hide = true
            return panel.main ? {id: panel.id} : kept
        }
        // A panel the arrangement does not name yet, such as one added by an update, goes where the page normally has it.
        function complete(list) {
            const usual = layouts[builtIn[0]], result = []
            for (const entry of Array.isArray(list) ? list : []) {
                const panel = known.get(entry?.id)
                if (panel && !result.some(other => other.id === panel.id)) result.push(tidy(entry, panel))
            }
            usual.forEach((entry, index) => {
                if (result.some(other => other.id === entry.id)) return
                const before = usual.slice(0, index).findLast(other => result.some(kept => kept.id === other.id))
                result.splice(before ? result.findIndex(other => other.id === before.id) + 1 : 0, 0, tidy(entry, known.get(entry.id)))
            })
            return result
        }
        const goodName = text => typeof text === 'string' && text.trim().length > 0 && text.trim().length <= 60
        function read() {
            const kept = prefs.get(id)
            const saved = (Array.isArray(kept.saved) ? kept.saved : []).filter(layout => goodName(layout?.name) && Array.isArray(layout.panels))
                .map(layout => ({name: layout.name.trim(), panels: complete(layout.panels)}))
            const name = builtIn.includes(kept.name) || saved.some(layout => layout.name === kept.name) ? kept.name : builtIn[0]
            state = {name, saved, now: []}
            state.now = kept.now ? complete(kept.now) : complete(panelsOf(name))
        }
        const panelsOf = name => layouts[name] || state.saved.find(layout => layout.name === name)?.panels || layouts[builtIn[0]]
        const changed = () => !same(complete(state.now), complete(panelsOf(state.name)))
        const keep = () => prefs.set(id, structuredClone(state))
        const usable = entry => !known.get(entry.id).element.hidden
        const visible = entry => usable(entry) && !entry.hide && !away.has(entry.id)
        const find = panel => state.now.find(entry => entry.id === panel)

        function change(text, edit, options = {}) {
            const before = structuredClone(state)
            edit()
            if (same(before, state)) return
            past.push(before)
            if (past.length > 30) past.shift()
            keep()
            apply()
            say(text, options.offer ? {undo} : options)
        }
        function undo() {
            if (!past.length) return
            state = past.pop()
            keep()
            apply()
            say('The last layout change was undone.', {always: true})
        }

        // ----- drawing an arrangement
        function apply() {
            const focused = document.activeElement
            const main = panels.find(panel => panel.main)?.element
            // The main area is never taken out of the page, so it keeps its place and scroll position.
            let next = host.firstElementChild
            for (const entry of state.now) {
                const {element} = known.get(entry.id)
                if (away.get(entry.id)?.moved) continue
                if (next !== element) {
                    if (main && next === main) host.insertBefore(element, main)
                    else if (element === main) { while (next && next !== main) { const after = next.nextElementSibling; host.append(next); next = after } }
                    else host.insertBefore(element, next)
                }
                next = element.nextElementSibling
            }
            for (const entry of state.now) {
                const {element, tools, handle, main} = known.get(entry.id)
                if (main) continue
                element.toggleAttribute('data-off', solo ? solo[1] !== entry.id : Boolean(entry.hide || away.has(entry.id)))
                element.classList.toggle('folded', !solo && Boolean(entry.fold))
                element.style.setProperty('--w', solo ? COLUMNS : entry.w || COLUMNS)
                element.style.height = entry.h && !entry.fold && !solo && !small() ? entry.h + 'px' : ''
                element.classList.toggle('sized', Boolean(element.style.height))
                tools.fold.setAttribute('aria-expanded', String(!entry.fold))
                tools.fold.title = entry.fold ? 'Unfold' : 'Fold'
                tools.fold.setAttribute('aria-label', tools.fold.title + ' ' + known.get(entry.id).title)
                tools.fold.replaceChildren(icon(entry.fold ? 'unfold' : 'fold', 16))
                if (columns) handle.classList.toggle('before', state.now.indexOf(entry) > state.now.findIndex(other => known.get(other.id).main))
            }
            if (columns) host.style.gridTemplateColumns = small() ? '' : state.now.filter(entry => visible(entry)).map(entry =>
                known.get(entry.id).main ? 'minmax(0,1fr)' : entry.fold ? '44px' : entry.w + 'px').join(' ')
            empty.hidden = columns || Boolean(solo) || state.now.some(entry => usable(entry) && !entry.hide)
            if (focused && focused !== document.activeElement && focused.isConnected && focused.offsetParent) focused.focus({preventScroll: true})
        }
        const empty = node('p', {className: 'panels-empty', hidden: true}, 'Every panel is hidden. ', node('button', {type: 'button', textContent: 'Show all panels', onclick: showAll}))

        // ----- what can be done with a panel
        const title = panel => known.get(panel).title
        function move(panel, to) {
            const others = state.now.filter(entry => visible(entry) || entry.id === panel)
            const from = others.findIndex(entry => entry.id === panel)
            const target = {earlier: from - 1, later: from + 1, start: 0, end: others.length - 1}[to]
            const beside = others[target]
            if (!beside || target === from) return say(title(panel) + (target < from ? ' is already first.' : ' is already last.'))
            place(panel, beside.id, target > from)
        }
        function place(panel, beside, after) {
            change(title(panel) + ' moved ' + (after ? 'after ' : 'before ') + title(beside) + '.', () => {
                const [entry] = state.now.splice(state.now.findIndex(other => other.id === panel), 1)
                state.now.splice(state.now.findIndex(other => other.id === beside) + (after ? 1 : 0), 0, entry)
            })
        }
        const widths = columns ? [[200, 'Narrow'], [260, 'Medium'], [360, 'Wide'], [520, 'Extra wide']]
            : [[2, 'One third'], [3, 'Half'], [4, 'Two thirds'], [6, 'Full width']]
        const widthName = w => widths.find(([value]) => value === w)?.[1].toLowerCase() || (columns ? w + ' pixels' : w + ' of ' + COLUMNS + ' columns')
        const setWidth = (panel, w) => change(title(panel) + ' is now ' + widthName(clamp(w, least, most)) + '.', () => { const entry = find(panel); entry.w = clamp(w, least, most); delete entry.fold })
        function setHeight(panel, h) {
            change(title(panel) + (h ? ' has a set height.' : ' fits its content.'), () => { const entry = find(panel); if (h) entry.h = clamp(Math.round(h / 20) * 20, 140, 2000); else delete entry.h })
        }
        const taller = (panel, by) => setHeight(panel, (find(panel).h || known.get(panel).element.offsetHeight) + by)
        const fold = panel => change(title(panel) + (find(panel).fold ? ' unfolded.' : ' folded.'), () => { const entry = find(panel); if (entry.fold) delete entry.fold; else entry.fold = true })
        function setHidden(panel, off) {
            change(title(panel) + (off ? ' is hidden. Layout brings it back.' : ' is shown.'), () => { const entry = find(panel); if (off) entry.hide = true; else { delete entry.hide; delete entry.fold } }, {offer: off})
            if (!off && !small()) known.get(panel).element.scrollIntoView({block: 'nearest'})
            if (off) document.querySelector('#layouts>summary')?.focus({preventScroll: true})
        }
        function showAll() { change('Every panel is shown.', () => { for (const entry of state.now) delete entry.hide }) }

        // ----- a panel in its own window
        function openWindow(panel) {
            const there = away.get(panel)
            if (there && !there.win.closed) return there.win.focus()
            const {element} = known.get(panel)
            const size = `popup,width=${Math.round(clamp(element.offsetWidth, 340, 1200))},height=${Math.round(clamp(element.offsetHeight + 30, 320, 900))}`
            const win = window.open(columns ? '' : '/#' + id, `noctiflux-panel:${id}:${panel}`, size)
            if (!win) return say('Your browser blocked the window, so ' + title(panel) + ' stays here. Allow pop-ups for this site to use it.', {always: true})
            away.set(panel, {win, moved: columns})
            if (columns) moveInto(win, panel)
            apply()
            say(title(panel) + ' is open in its own window. It comes back when that window closes.', {always: true})
        }
        // The editor's panels work on the unsaved blueprint in this page, so the real panel moves to the new window.
        function moveInto(win, panel) {
            const {element} = known.get(panel), page = win.document
            page.open()
            page.write('<!doctype html><html lang="en"><head><meta charset="utf-8"></head><body></body></html>')
            page.close()
            page.title = title(panel) + ' · Noctiflux'
            for (const style of document.querySelectorAll('head link[rel=stylesheet],head style')) {
                const copy = page.importNode(style, true)
                if (copy.href) copy.href = style.href
                page.head.append(copy)
            }
            dress(win)
            page.body.className = 'panel-window'
            page.body.append(element)
            page.addEventListener('keydown', event => {
                if (!(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== 's') return
                event.preventDefault()
                dispatchEvent(new KeyboardEvent('keydown', {key: event.key, ctrlKey: event.ctrlKey, metaKey: event.metaKey}))
            })
            win.addEventListener('pagehide', () => bringBack(panel))
        }
        function dress(win) {
            const from = document.documentElement, to = win.document.documentElement
            Object.assign(to.dataset, from.dataset)
            to.style.cssText = from.style.cssText
        }
        function bringBack(panel) {
            const there = away.get(panel)
            if (!there) return
            away.delete(panel)
            if (there.moved) { const {element} = known.get(panel); if (element.ownerDocument !== document) document.adoptNode(element) }
            apply()
            say(title(panel) + ' is back in its place.')
        }
        setInterval(() => { for (const [panel, there] of away) if (there.win.closed) bringBack(panel) }, 700)
        addEventListener('themechange', () => { for (const there of away.values()) if (there.moved && !there.win.closed) dress(there.win) })
        addEventListener('pagehide', () => { for (const there of away.values()) if (there.moved) there.win.close() })

        // ----- the controls in a panel's title
        function equip(panel) {
            const {element} = panel
            element.classList.add('panel')
            element.dataset.panel = panel.id
            const head = element.querySelector('.panel-head')
            const tool = (name, picture, label, run) => {
                const created = node('button', {type: 'button', className: 'panel-tool ' + name, title: label, onclick: run}, icon(picture, 16))
                created.setAttribute('aria-label', label + ' ' + panel.title)
                return created
            }
            const moves = () => [['earlier', small() ? 'Move up' : 'Move earlier'], ['later', small() ? 'Move down' : 'Move later'], ['start', 'Move to the start'], ['end', 'Move to the end']]
                .map(([to, text]) => ({text, run: () => move(panel.id, to)}))
            const sizes = () => [...widths.map(([w, text]) => ({text, checked: find(panel.id).w === w, run: () => setWidth(panel.id, w)})),
                ...(columns || panel.floating ? [] : [null, {text: 'Taller', run: () => taller(panel.id, 80)}, {text: 'Shorter', run: () => taller(panel.id, -80)}, {text: 'Fit the content', off: !find(panel.id).h, run: () => setHeight(panel.id, 0)}])]
            const tools = panel.tools = {
                move: tool('move', 'grip', 'Move', event => { if (!dragged) openMenu(event.currentTarget, 'Move ' + panel.title, moves()) }),
                width: tool('width', 'width', 'Size of', event => openMenu(event.currentTarget, 'Size of ' + panel.title, sizes())),
                fold: tool('fold', 'fold', 'Fold', () => fold(panel.id)),
                window: tool('window', 'window', 'Open in its own window:', () => openWindow(panel.id)),
                hide: panel.needed ? null : tool('hide', 'close', 'Hide', () => setHidden(panel.id, true)),
                more: tool('more', 'more', 'Panel options for', event => openMenu(event.currentTarget, panel.title, [...moves(), ...(small() ? [] : [null, ...sizes()]), null,
                    {text: find(panel.id).fold ? 'Unfold' : 'Fold', run: () => fold(panel.id)},
                    ...(small() ? [] : [{text: 'Open in its own window', run: () => openWindow(panel.id)}]),
                    ...(panel.needed ? [] : [{text: 'Hide', run: () => setHidden(panel.id, true)}])])),
            }
            for (const name of ['move', 'width', 'more']) { tools[name].setAttribute('aria-haspopup', 'menu'); tools[name].setAttribute('aria-expanded', 'false') }
            tools.move.title = 'Move: drag, click or use the arrow keys'
            tools.width.title = 'Size: click or use the arrow keys'
            tools.window.title = 'Open in its own window'
            // The arrow keys do what a drag does.
            const keys = (button, does) => button.addEventListener('keydown', event => {
                if (!does[event.key] || event.ctrlKey || event.metaKey || event.altKey) return
                event.preventDefault()
                does[event.key]()
                button.focus({preventScroll: true})
                element.scrollIntoView({block: 'nearest'})
            })
            keys(tools.move, {ArrowLeft: () => move(panel.id, 'earlier'), ArrowUp: () => move(panel.id, 'earlier'), ArrowRight: () => move(panel.id, 'later'), ArrowDown: () => move(panel.id, 'later')})
            const step = columns ? 20 : 1
            keys(tools.width, {ArrowLeft: () => setWidth(panel.id, find(panel.id).w - step), ArrowRight: () => setWidth(panel.id, find(panel.id).w + step),
                ...(columns || panel.floating ? {} : {ArrowUp: () => taller(panel.id, -20), ArrowDown: () => taller(panel.id, 20)})})
            const group = node('div', {className: 'panel-tools'}, ...Object.values(tools).filter(Boolean))
            group.setAttribute('role', 'group')
            group.setAttribute('aria-label', panel.title + ' panel')
            head.append(group)
            panel.handle = node('i', {className: 'panel-size', title: columns ? 'Drag to resize' : 'Drag to resize. Double-click to fit the content.'})
            panel.handle.setAttribute('aria-hidden', 'true')
            element.append(panel.handle)

            let dragged = false
            head.addEventListener('pointerdown', event => {
                const grip = event.target.closest('.panel-tool.move')
                if (event.button || small() || away.has(panel.id) || !grip && (event.pointerType !== 'mouse' || event.target.closest('a,button,input,select,label'))) return
                dragged = false
                dragPanel(event, panel, () => { dragged = true; setTimeout(() => { dragged = false }) })
            })
            panel.handle.addEventListener('pointerdown', event => { if (!event.button && !small()) dragSize(event, panel) })
            panel.handle.addEventListener('dblclick', () => { if (!columns && !panel.floating) setHeight(panel.id, 0) })
        }

        // Follows one pointer until it is let go. Escape, or a lost pointer, leaves everything as it was.
        function follow(event, moved, done) {
            const stop = result => {
                for (const [name, listener] of listeners) removeEventListener(name, listener, true)
                document.documentElement.classList.remove('panel-dragging')
                done(result)
            }
            const listeners = [
                ['pointermove', now => { if (now.pointerId === event.pointerId) moved(now) }],
                ['pointerup', now => { if (now.pointerId === event.pointerId) stop(true) }],
                ['pointercancel', now => { if (now.pointerId === event.pointerId) stop(false) }],
                ['blur', now => { if (now.target === window) stop(false) }],
                ['keydown', now => { if (now.key === 'Escape') { now.preventDefault(); now.stopPropagation(); stop(false) } }],
            ]
            for (const [name, listener] of listeners) addEventListener(name, listener, true)
        }
        function dragPanel(event, panel, started) {
            const {element} = panel
            let active = false, goal = null
            const unmark = () => { for (const other of host.querySelectorAll('.drop-before,.drop-after')) other.classList.remove('drop-before', 'drop-after', 'drop-across') }
            follow(event, now => {
                if (!active) {
                    if (Math.hypot(now.clientX - event.clientX, now.clientY - event.clientY) < 6) return
                    active = true
                    document.documentElement.classList.add('panel-dragging')
                    element.classList.add('dragging')
                }
                now.preventDefault()
                if (!columns) { if (now.clientY < 90) scrollBy(0, -14); else if (now.clientY > innerHeight - 50) scrollBy(0, 14) }
                const over = document.elementFromPoint(now.clientX, now.clientY)?.closest('.panel,.panel-main')
                unmark()
                goal = null
                const target = over !== element && over?.parentElement === host && panels.find(other => other.element === over)
                if (!target) return
                const box = over.getBoundingClientRect()
                // A panel as wide as the page is passed above or below; others on the left or right.
                const across = !columns && box.width > host.clientWidth * .7
                const after = across ? now.clientY > box.top + box.height / 2 : now.clientX > box.left + box.width / 2
                goal = [target.id, after]
                over.classList.add(after ? 'drop-after' : 'drop-before')
                over.classList.toggle('drop-across', across)
            }, dropped => {
                element.classList.remove('dragging')
                unmark()
                if (!active) return
                started()
                if (dropped && goal) place(panel.id, ...goal)
            })
        }
        function dragSize(event, panel) {
            event.preventDefault()
            const {element, handle} = panel, entry = find(panel.id), box = element.getBoundingClientRect()
            const gap = parseFloat(getComputedStyle(host).columnGap) || 0
            const toward = handle.classList.contains('before') ? -1 : 1
            let w = entry.w, h = entry.h
            document.documentElement.classList.add('panel-dragging')
            follow(event, now => {
                const x = (now.clientX - event.clientX) * toward, y = now.clientY - event.clientY
                w = columns ? clamp(Math.round(entry.w + x), least, most) : clamp(Math.round((box.width + x + gap) / ((host.clientWidth + gap) / COLUMNS)), least, most)
                if (!columns && !panel.floating && !entry.fold && Math.abs(y) > 10) h = clamp(Math.round((box.height + y) / 20) * 20, 140, 2000)
                if (columns) host.style.gridTemplateColumns = state.now.filter(visible).map(other => known.get(other.id).main ? 'minmax(0,1fr)' : other === entry ? w + 'px' : other.fold ? '44px' : other.w + 'px').join(' ')
                else { element.style.setProperty('--w', w); if (h) { element.style.height = h + 'px'; element.classList.add('sized') } }
            }, done => {
                if (!done || w === entry.w && h === entry.h) return apply()
                change(panel.title + ' resized.', () => { Object.assign(find(panel.id), h ? {w, h} : {w}) })
            })
        }

        // ----- layouts
        const names = () => [...builtIn, ...state.saved.map(layout => layout.name)]
        function use(name) {
            change('Layout: ' + name + '.', () => { state.now = complete(structuredClone(panelsOf(name))); state.name = name }, {offer: true})
        }
        const put = (name, list) => { const old = state.saved.find(layout => layout.name === name); if (old) old.panels = list; else state.saved.push({name, panels: list}) }
        function problem(name, except) {
            if (!goodName(name)) return 'Give the layout a name of up to 60 characters.'
            if (names().some(other => other !== except && other.toLowerCase() === name.trim().toLowerCase())) return 'There is already a layout with that name.'
            if (!except && state.saved.length >= 40) return 'You can keep 40 layouts for a page. Delete one first.'
            return ''
        }
        // Asks for a name; `done` gets one that is free.
        function askName(heading, value, action, except, done) {
            const field = node('input', {type: 'text', maxLength: 60, value, required: true, autocomplete: 'off'})
            const error = node('p', {className: 'tool-error'})
            error.setAttribute('role', 'alert')
            const form = node('form', {}, node('label', {}, 'Name', field), error, node('footer', {},
                node('button', {type: 'button', textContent: 'Cancel', onclick: () => box.close()}), node('button', {className: 'hot primary', textContent: action})))
            form.onsubmit = event => {
                event.preventDefault()
                error.textContent = problem(field.value, except)
                if (error.textContent) return field.focus()
                box.close()
                done(field.value.trim())
            }
            const box = dialog(heading, form)
            field.select()
        }
        function saveAs() {
            askName('Save this layout', state.saved.some(layout => layout.name === state.name) || changed() ? '' : state.name + ' copy', 'Save', undefined, name =>
                change('Layout ' + name + ' is saved.', () => { put(name, structuredClone(state.now)); state.name = name }, {always: true}))
        }
        const update = () => change('Layout ' + state.name + ' is updated.', () => put(state.name, structuredClone(state.now)), {always: true})

        function exportLayouts() {
            const document_ = {format: FORMAT, page: id, layouts: [...(changed() ? [{name: state.name + ' (changed)', panels: state.now}] : []), ...state.saved]}
            if (!document_.layouts.length) document_.layouts.push({name: state.name, panels: state.now})
            const link = node('a', {download: `noctiflux-${id}-layouts.json`, href: URL.createObjectURL(new Blob([JSON.stringify(document_, null, 2)], {type: 'application/json'}))})
            link.click()
            setTimeout(() => URL.revokeObjectURL(link.href), 1000)
        }
        // Everything in the file is checked before anything changes.
        function readFile(text) {
            let file
            try { file = JSON.parse(text) } catch { throw Error('This file is damaged or is not a layout file. Nothing was changed.') }
            if (file?.format !== FORMAT || !Array.isArray(file.layouts) || !file.layouts.length) throw Error('This is not a Noctiflux layout file. Nothing was changed.')
            if (file.page !== id) throw Error(`These layouts are for another page (${{dashboard: 'Dashboard', queue: 'Queue', editor: 'Blueprint editor'}[file.page] || 'unknown'}). Open that page to import them.`)
            const fits = layout => goodName(layout?.name) && Array.isArray(layout.panels) && layout.panels.every(entry => typeof entry?.id === 'string') && layout.panels.some(entry => known.has(entry.id))
            if (!file.layouts.every(fits)) throw Error('A layout in this file is damaged. Nothing was changed.')
            if (state.saved.length + file.layouts.length > 40) throw Error('You can keep 40 layouts for a page. Delete some first.')
            return file.layouts.map(layout => ({name: layout.name.trim(), panels: complete(layout.panels)}))
        }
        async function importLayouts(file) {
            const added = readFile(await file.text())
            change(added.length === 1 ? 'One layout was imported.' : added.length + ' layouts were imported.', () => {
                for (const {name, panels} of added) {
                    let free = name
                    for (let count = 2; names().some(other => other.toLowerCase() === free.toLowerCase()); count++) free = name.slice(0, 54) + ' ' + count
                    put(free, panels)
                }
            }, {always: true})
        }
        function manage() {
            const list = node('div', {className: 'tool-list'})
            const error = node('p', {className: 'tool-error'})
            error.setAttribute('role', 'alert')
            function draw() {
                list.replaceChildren(...(state.saved.length ? state.saved.map(layout => {
                    const button = (text, run) => {
                        const created = node('button', {type: 'button', textContent: text, onclick: run})
                        created.setAttribute('aria-label', text + ' ' + layout.name)
                        return created
                    }
                    return node('div', {}, node('strong', {textContent: layout.name}),
                        button('Rename', () => askName('Rename ' + layout.name, layout.name, 'Rename', layout.name, name => {
                            change('Renamed to ' + name + '.', () => { const kept = state.saved.find(other => other.name === layout.name); if (state.name === kept.name) state.name = name; kept.name = name })
                            draw()
                        })),
                        button('Delete', () => {
                            change('Layout ' + layout.name + ' was deleted.', () => { state.saved = state.saved.filter(other => other.name !== layout.name); if (state.name === layout.name) state.name = builtIn[0] }, {offer: true})
                            draw()
                            box.querySelector('button').focus()
                        }))
                }) : [node('p', {textContent: 'You have not saved a layout for this page yet. Arrange the panels, then choose Save as in the Layout menu.'})]))
            }
            const picker = node('input', {type: 'file', accept: 'application/json,.json', hidden: true, onchange: async event => {
                const file = event.target.files[0]
                event.target.value = ''
                error.textContent = ''
                if (file) await importLayouts(file).then(draw, failure => { error.textContent = failure.message })
            }})
            const box = dialog('Layouts for ' + name, list, error, picker, node('footer', {},
                node('button', {type: 'button', textContent: 'Export', title: 'Save these layouts as a file', onclick: exportLayouts}),
                node('button', {type: 'button', textContent: 'Import', title: 'Add layouts from a file', onclick: () => picker.click()}),
                node('button', {type: 'button', className: 'hot primary', textContent: 'Done', onclick: () => box.close()})))
            draw()
        }

        // ----- the Layout menu and what Search finds
        function menuContent() {
            const row = (text, run, props = {}) => node('button', {type: 'button', className: 'rail-link', textContent: text, onclick: run, ...props})
            const own = state.saved.some(layout => layout.name === state.name)
            return [node('small', {textContent: name + ' layout'}),
                ...names().map(layout => {
                    const created = row(layout, () => use(layout))
                    created.setAttribute('aria-pressed', String(layout === state.name))
                    if (layout === state.name && changed()) created.append(node('small', {textContent: 'Changed. Choose it again to go back.'}))
                    return created
                }), node('hr'),
                ...(own && changed() ? [row('Save changes to ' + state.name, update)] : []),
                row('Save as…', saveAs), row('Undo the last change', undo, {disabled: !past.length}),
                row('Reset to ' + builtIn[0], () => use(builtIn[0]), {disabled: state.name === builtIn[0] && !changed()}),
                row('Rename, delete, export, import…', manage), node('hr'), node('small', {textContent: 'Panels'}),
                ...state.now.filter(entry => usable(entry) && !known.get(entry.id).main).map(entry => {
                    const panel = known.get(entry.id)
                    const box = node('input', {type: 'checkbox', checked: !entry.hide, disabled: Boolean(panel.needed), onchange: event => setHidden(panel.id, !event.target.checked)})
                    return node('label', {title: panel.needed ? 'This panel shows problems, so it can be folded but not hidden.' : ''}, box, panel.title, away.has(panel.id) ? node('small', {textContent: 'in its own window'}) : null)
                })]
        }
        const commands = () => [...names().map(layout => ({name: layout + ' layout', place: 'Layout', picture: icon('layout'), run: () => use(layout)})),
            {name: 'Save layout as…', place: 'Layout', picture: icon('layout'), run: saveAs}, {name: 'Manage layouts', place: 'Layout', picture: icon('layout'), run: manage},
            ...(past.length ? [{name: 'Undo the last layout change', place: 'Layout', picture: icon('layout'), run: undo}] : []),
            ...state.now.filter(entry => usable(entry) && !known.get(entry.id).main && !known.get(entry.id).needed).map(entry =>
                ({name: (entry.hide ? 'Show ' : 'Hide ') + title(entry.id), place: 'Panel', picture: icon('layout'), run: () => setHidden(entry.id, !entry.hide)}))]

        host.classList.add('panels', 'panels-' + kind)
        for (const panel of panels) {
            host.append(panel.element)
            if (panel.main) panel.element.classList.add('panel-main')
            else equip(panel)
        }
        host.after(empty)
        if (solo?.[0] === id && known.has(solo[1])) document.title = title(solo[1]) + ' · Noctiflux'
        read()
        apply()
        prefs.listen(id, () => { read(); apply() })
        matchMedia('(max-width:900px)').addEventListener('change', apply)
        const made = {id, menuContent, commands, away, known}
        boards.push(made)
        return made
    }

    // The Layout menu in the bar. `current` says which page is open; without a board there is nothing to lay out.
    function layoutMenu(current) {
        const created = consoleShell.menu('layouts', 'Layout', 'layout')
        const now = () => boards.find(entry => entry.id === current())
        const draw = () => created.querySelector('div').replaceChildren(...(now()?.menuContent() || []))
        created.addEventListener('toggle', () => { if (created.open) draw() })
        created.show = () => { created.hidden = !now() || Boolean(solo); if (created.hidden) created.open = false }
        created.show()
        consoleShell.more.push(() => now()?.commands() || [])
        return created
    }

    // A control that has moved to another window with its panel.
    function lookup(key) {
        for (const {away, known} of boards) for (const [panel, there] of away) {
            if (!there.moved) continue
            const {element} = known.get(panel)
            const found = element.id === key ? element : element.querySelector('#' + CSS.escape(key))
            if (found) return found
        }
        return null
    }

    // In a panel's own window a link to another page opens it in the main window.
    if (solo) document.addEventListener('click', event => {
        const link = event.target.closest?.('a[href^="#"],a[href^="/blueprints"]')
        if (!link || !window.opener || window.opener.closed) return
        event.preventDefault()
        event.stopImmediatePropagation()
        window.opener.postMessage({noctiflux: 'open', address: link.getAttribute('href'), status: link.dataset.status}, location.origin)
        window.opener.focus()
    }, true)

    return {board, layoutMenu, lookup, dialog, say, menu: openMenu}
})()
