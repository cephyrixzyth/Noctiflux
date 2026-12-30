"use strict"
// The first-visit walkthrough: one tour of the console and one of the Blueprint editor.
// A step points at real controls. Steps whose page or buttons the account cannot see are left out.
;(() => {
    const inEditor = location.pathname === '/blueprints/editor'
    const byId = id => document.getElementById(id)
    const node = (tag, props = {}, ...kids) => {
        const created = Object.assign(document.createElement(tag), props)
        created.append(...kids)
        return created
    }

    // ----- what the tours say. `me` is the account: {admin, viewer, may(area)}
    const adminButton = title => [...document.querySelectorAll('#identity button,#account button')]
        .find(button => button.dataset.label === title)
    const pageLink = page => document.querySelector(`#rail nav a[href="#${page}"]`)
    const editorLink = () => document.querySelector('#rail nav a[href="/blueprints/editor"]')
    const sectionOf = id => byId(id)?.closest('section')

    function consoleSteps(me) {
        const files = me.may('Files') && !me.viewer
        const list = [
            {title: 'Getting around', target: () => [document.querySelector('#rail nav')],
                text: 'Each page of Noctiflux is listed here. You only see the pages your account may open.'},
            {title: 'Search and colors', target: () => [byId('commandOpen'), document.querySelector('#themes summary')],
                text: 'Search finds any page, setting or action by name. Theme changes the colors of the console on this device.'},
            {page: 'dashboard', title: 'The dashboard', target: () => [document.querySelector('#dashboard .dash-tiles')],
                text: 'What Noctiflux is doing now, what is waiting and what went wrong. Click a number to see those files.'},
            {page: 'dashboard', title: 'Move the panels', target: () => [document.querySelector('#layouts:not([hidden])>summary'), document.querySelector('#dashboard [data-panel=running]:not([data-off]) .panel-head')],
                text: 'Drag a panel by its title to move it, and drag its corner to resize it. The buttons in its title also fold it, hide it or open it in its own window. Layout keeps an arrangement under a name and brings hidden panels back. The Queue and the Blueprint editor work the same way.'},
            {page: 'libraries', title: 'Libraries', target: () => [sectionOf('lib-list')],
                text: me.may('Libraries') && !me.viewer ? 'A library is a folder Noctiflux watches. Press New library and answer three short questions: where the files are, what should happen to them, and where the results go.'
                    : 'A library is a folder Noctiflux watches. New files in it are processed without anyone queueing them.'},
            {page: 'blueprints', needs: me.may('Flows'), title: 'Your blueprints', target: () => [sectionOf('library')],
                text: me.viewer ? 'A blueprint is the list of steps Noctiflux runs on a file. Every saved one is listed here. Use Show to narrow the list to one kind, such as Video or Audio.'
                    : 'A blueprint is the list of steps Noctiflux runs on a file. You can copy, export and edit them here, and History keeps the earlier versions. Add starter blueprints brings in the ready-made ones.'},
            {page: 'blueprints', needs: me.may('Files'), title: 'Try one file', target: () => [sectionOf('run')],
                text: files ? 'Choose a file, choose a blueprint and press Queue file to see what the blueprint does.'
                    : 'A file and a blueprint are chosen here to start a job. Your account can look but not start jobs.'},
            {needs: Boolean(editorLink()), title: 'The Blueprint editor', target: () => [editorLink()],
                text: 'Blueprints are drawn here as connected steps. The editor has its own short tour the first time you open it.'},
            {page: 'queue', title: 'Follow your files', target: () => [byId('queueViewTabs'), byId('queueFilters')],
                text: 'These lists sort your files by state. Processing failed is the one to check when something looks wrong. Filter and sort finds a single file.'},
            {page: 'queue', needs: files, title: 'Add several files', target: () => [byId('manualOpen')],
                text: 'Add jobs queues many files at once: paths on the server, web addresses or uploads from your own device.'},
            {page: 'queue', needs: me.may('PauseProcessing', me.admin), title: 'Control the pace', target: () => [byId('pause'), byId('runners')?.closest('label')],
                text: 'Pause queue stops new jobs from starting. Local runners sets how many jobs this server works on at the same time.'},
            {page: 'safeguards', needs: me.admin, title: 'Safeguards', target: () => [byId('safeguards')],
                text: 'Try a blueprint on a copy before it touches your files, approve results, and take originals back from the recycle bin. Checks for damaged files and pause rules are here too.'},
            {page: 'agentResources', title: 'Agents', target: () => [byId('agentResources')],
                text: 'Agents are the machines that do the work. This server is one, and other computers can join. The charts show how busy each one is.'},
            {page: 'reports', title: 'Reports', target: () => [byId('reports')],
                text: 'See what was processed and how much space it saved. Results can be filtered and exported.'
                    + (me.may('Reports', me.admin) ? ' Schedule report sets up a recurring report.' : '')},
            {page: 'repository', title: 'Repository', target: () => [byId('repository')],
                text: 'Keeps versions of shared files and of blueprint templates, so a good setup can be reused.'},
            {page: 'tasks', title: 'Tasks', target: () => [byId('tasks')],
                text: 'Tasks are jobs for the server itself, such as a scheduled script. The run history shows how each run went.'},
            {page: 'failures', title: 'When something fails', target: () => [byId('failures')],
                text: 'A failure handler is a blueprint that runs when a job fails, for example to send a message. Notifications are collected here too.'},
            {page: 'duplicates', needs: me.admin, title: 'Duplicates', target: () => [byId('duplicates')],
                text: 'Find copies of the same file, and movies or episodes you have in several versions. Nothing is removed until you pick it.'},
            {page: 'watched', needs: me.admin, title: 'Watched', target: () => [byId('watched')],
                text: 'Let Plex, Jellyfin, Emby or Trakt tell what was watched, and clear it away after some time. Nothing is removed unless you allow it.'},
            {page: 'discs', needs: me.admin, title: 'Discs', target: () => [byId('discs')],
                text: 'Put a DVD, a Blu-ray or a music CD into the drive of the server, and its movies or songs are saved as files. Copy-protected discs are left alone.'},
            {page: 'player', title: 'Player', target: () => [byId('player')],
                text: me.admin ? 'Watch movies and series and listen to music from your libraries, on any device with a browser. Choose under Setup which libraries can be played, and by whom.' : 'Watch movies and series and listen to music. The player remembers where you stopped.'},
            {page: 'explore', needs: me.admin, title: 'Explore', target: () => [byId('explore')],
                text: 'Search in names and texts, see what fills your disks, and find pictures and videos that look alike. Choose the libraries to go through first.'},
            {page: 'requests', title: 'Requests', target: () => [byId('requests')],
                text: me.admin ? 'Everybody with an account can ask for movies and series here. You approve or decline, and Radarr or Sonarr fetches what you approve. Request settings has limits and messages.'
                    : 'Search for a movie or a series and ask for it. An administrator decides, and you see here when it is available.'},
            {page: 'feeds', needs: me.admin, title: 'Feeds', target: () => [byId('feeds')],
                text: 'Follow a podcast, a channel or a playlist. New items are downloaded to a folder, where a library can pick them up.'},
            {page: 'torrents', needs: me.admin, title: 'Torrents', target: () => [byId('torrents')],
                text: 'Download torrents to a folder, where a library can pick them up. It is off until you turn it on under Torrent settings.'},
            {page: 'storage', needs: me.admin, title: 'Storage', target: () => [byId('storage')],
                text: 'Connect S3, SFTP, FTP, WebDAV, Dropbox, Google Drive or a mailbox. Files can be fetched from there for a library, and a blueprint can send results back.'},
            {page: 'webhooks', needs: me.may('Webhooks', me.admin), title: 'Webhooks', target: () => [byId('webhooks')],
                text: 'A webhook is an address another program can call to start something in Noctiflux.'},
            {page: 'dropAdmin', title: 'Drop forms', target: () => [byId('dropAdmin')],
                text: me.admin ? 'Publish a blueprint here and people can submit files through a separate portal, without a console account. You also manage its look, accounts and sign-in.'
                    : 'The submission portal lets people send files to a published blueprint without a console account.'},
        ]
        const setup = [
            ['Who can sign in', {'Sign-in settings': 'add accounts, choose what each person may do, and set session and lockout limits'}],
            ['Processing setup', {
                'Processing agents': 'this server and any other machines that process files',
                'Integrations': 'settings for the services blueprints can use',
                'Media connections': 'media servers and managers such as Plex, Emby, Radarr and Sonarr',
                'Workshop': 'a separate service for heavy work such as quality scoring',
                'Draftboard connections': 'desktop apps that send files here from another computer',
                'Docker Mods': 'scripts that add tools to the container'}],
            ['Shared values', {
                'Variables': 'values that any blueprint can use',
                'Tags': 'labels for sorting files and blueprints',
                'Blueprint revisions': 'earlier versions of blueprints'}],
            ['Access', {
                'Network access': 'which addresses may connect',
                'API settings': 'let other programs use Noctiflux with a token',
                'Audit log': 'who changed what'}],
            ['The server', {
                'Server maintenance': 'updates, restarts and the database connection',
                'Backups': 'save and restore the whole setup',
                'Email settings': 'the mail server for messages and password resets',
                'File server': 'let workers deliver finished files to folders on this server',
                'Server and agent logs': 'what the server and agents wrote',
                'Logging settings': 'how much is logged'}],
            ['Make it yours', {
                'Look and density': 'theme, accent color, text size, spacing, hidden names and motion',
                'Language': 'the language of the console, for you or for everybody'}],
            ['Your account', {
                'My devices': 'see where you are signed in, and sign out elsewhere',
                'Change password': 'choose a new password',
                'Two-step sign-in and passkeys': 'protect your account with a code from your phone, or sign in with a fingerprint'}],
        ]
        for (const [title, entries] of setup) {
            const shown = Object.entries(entries).filter(([name]) => adminButton(name))
            if (!shown.length) continue
            const open = title === 'Who can sign in' && !me.secured
            list.push({title, target: () => shown.map(([name]) => adminButton(name)), items: shown,
                text: open ? 'Nobody has to sign in to this desk yet. Create an administrator here to change that.' : ''})
        }
        list.push({title: 'That is the tour', target: () => [byId('walkthroughReplay')],
            text: me.admin ? 'A good first step is your first library: press Add a library on the dashboard. Open this walkthrough again here at any time.'
                : 'Open this walkthrough again here at any time.'})
        return list.filter(step => step.needs !== false && (!step.page || pageLink(step.page)))
    }

    function editorSteps(me) {
        return [
            {title: 'Elements', target: () => [byId('palette')],
                text: 'Every kind of step is listed here, by group or by search. Click one to add it after the selected step, or drag it onto the canvas or onto a line.'},
            {title: 'The canvas', target: () => [byId('stage')],
                text: 'An empty blueprint asks what it should work on. After that, each step ends in an outcome, such as Yes or No: press the dot beside it to choose what happens next, or drag the dot to another step. Point at a line to add a step in between or to remove it.'},
            {title: 'Three ways to look', target: () => [...document.querySelectorAll('#tabs [role=tab]')],
                text: 'Canvas shows the drawing, Outline shows a tree, and Rules shows sentences you can change with lists. They are the same blueprint.'},
            {title: 'Settings', target: () => [byId('inspector')],
                text: 'Select a step to see its settings here, each with a short explanation. A setting that is still needed is marked, and File detail puts in things such as the name or size of the file. With nothing selected you see the summary, tags and inputs of the blueprint.'},
            {title: 'Name and kind', target: () => [byId('name'), byId('kind'), byId('enabled')?.closest('label')],
                text: 'Process handles files. Failure handler runs when a job fails. Module is a part other blueprints can reuse. Drop form is for the submission portal.'},
            {title: 'Check, save and try', target: () => [byId('run'), byId('check'), byId('save')],
                text: me.viewer ? 'Check lists anything missing. Your account can look at blueprints but not save them.'
                    : 'The number beside Check says how many things are missing. Save keeps a new version. Run on a file tries the saved blueprint on one file.'},
            {title: 'Your other blueprints', target: () => [byId('open')],
                text: 'Open any saved blueprint from this menu. More has copies, import, export and the keyboard shortcuts. The Noctiflux name on the left goes back to the console. Layout moves, folds or hides the panels on the sides.'},
        ]
    }

    // ----- the overlay
    const style = `
#walkthrough{position:fixed;inset:0;width:100vw;height:100vh;height:100dvh;max-width:none;max-height:none;margin:0;padding:0;border:0;border-radius:0;background:none;overflow:hidden;color:var(--text);font:calc(14px*var(--text-scale))/1.5 var(--sans)}
#walkthrough::backdrop{background:none;backdrop-filter:none}
#walkthrough svg{position:absolute;inset:0;width:100%;height:100%}
#walkthrough .shade{fill:#060C16;fill-opacity:.72;fill-rule:evenodd}
#walkthrough .ring{fill:none;stroke:var(--accent);stroke-width:2}
#walkthrough article{position:absolute;box-sizing:border-box;width:min(380px,calc(100vw - 24px));max-height:calc(100dvh - 24px);overflow:auto;padding:18px 20px 16px;background:var(--chip);border:1px solid var(--line2);border-radius:12px;box-shadow:0 14px 40px #000a}
#walkthrough h2{margin:0 0 8px;color:inherit;font:600 calc(18px*var(--text-scale)) var(--head);letter-spacing:0;text-transform:none}
#walkthrough h2:focus{outline:none}
#walkthrough p{margin:0 0 12px}
#walkthrough dl{margin:0 0 12px}
#walkthrough dt{font-weight:600}
#walkthrough dd{margin:0 0 6px;color:var(--muted)}
#walkthrough .place{margin:0;color:var(--muted);font-size:calc(13px*var(--text-scale));font-variant-numeric:tabular-nums}
#walkthrough footer{display:flex;align-items:center;flex-wrap:wrap;gap:8px;margin:4px 0 0}
#walkthrough footer .place{margin-right:auto}
#walkthrough button{margin:0;padding:7px 12px;border:1px solid var(--line2);border-radius:8px;background:var(--chip2);color:var(--text);font:inherit;cursor:pointer}
#walkthrough button.next{background:var(--accent);border-color:var(--accent);color:var(--accent-ink);font-weight:600}
#walkthrough button.skip{background:none;border-color:transparent;color:var(--muted)}
#walkthrough button:focus-visible{outline:2px solid var(--link);outline-offset:2px}`

    const svg = (tag, props) => {
        const shape = document.createElementNS('http://www.w3.org/2000/svg', tag)
        for (const [key, value] of Object.entries(props)) shape.setAttribute(key, value)
        return shape
    }

    const headerHeight = () => document.querySelector('body>header').offsetHeight

    function reveal(target) {
        if (inEditor) return
        if (consoleShell.reveal(target)) return target.scrollIntoView({block: 'center'})
        const box = target.getBoundingClientRect(), top = headerHeight(), room = innerHeight - top
        if (box.top >= top && box.bottom <= innerHeight) return
        scrollBy(0, box.top - top - Math.max(16, (room - box.height) / 2))
    }

    // The visible part of an element, cut to the scrolling panel that holds it.
    function visibleBox(target) {
        if (!target?.isConnected) return null
        let {left, top, right, bottom} = target.getBoundingClientRect()
        if (right - left < 1 || bottom - top < 1) return null
        const rail = target.closest('#rail')
        // The console's header stays on top of whatever scrolls below it.
        const framed = inEditor || target.closest('#rail,body>header')
        const limits = [{left: 0, top: framed ? 0 : headerHeight(), right: innerWidth, bottom: innerHeight}]
        if (rail) limits.push((target.closest('.rail-scroll') || rail).getBoundingClientRect())
        for (const limit of limits) {
            left = Math.max(left, limit.left); top = Math.max(top, limit.top)
            right = Math.min(right, limit.right); bottom = Math.min(bottom, limit.bottom)
        }
        return right - left < 4 || bottom - top < 4 ? null : {left, top, right, bottom}
    }

    // Buttons stacked or lined up next to each other share one frame.
    function joined(boxes) {
        const result = []
        for (const box of boxes.toSorted((a, b) => a.top - b.top || a.left - b.left)) {
            const last = result.at(-1)
            if (last && Math.abs(last.left - box.left) < 2 && Math.abs(last.right - box.right) < 2 && box.top - last.bottom < 6) {
                last.bottom = Math.max(last.bottom, box.bottom)
            } else if (last && Math.abs(last.top - box.top) < 2 && Math.abs(last.bottom - box.bottom) < 2 && box.left - last.right < 12) {
                last.right = Math.max(last.right, box.right)
            } else result.push({...box})
        }
        return result
    }

    function cardPosition(boxes, width, height) {
        const gap = 14, edge = 12
        const clampX = x => Math.max(edge, Math.min(x, innerWidth - width - edge))
        const clampY = y => Math.max(edge, Math.min(y, innerHeight - height - edge))
        if (!boxes.length) return [clampX((innerWidth - width) / 2), clampY((innerHeight - height) / 2)]
        const left = Math.min(...boxes.map(box => box.left)), right = Math.max(...boxes.map(box => box.right))
        const top = Math.min(...boxes.map(box => box.top)), bottom = Math.max(...boxes.map(box => box.bottom))
        if (right + gap + width + edge <= innerWidth) return [right + gap, clampY(top)]
        if (bottom + gap + height + edge <= innerHeight) return [clampX(left), bottom + gap]
        if (left - gap - width >= edge) return [left - gap - width, clampY(top)]
        if (top - gap - height >= edge) return [clampX(left), top - gap - height]
        // The target fills the window: keep the card in the corner, over its emptiest part.
        return [clampX(innerWidth), clampY(innerHeight)]
    }

    let running = false

    // Resolves to 'done' after the last step and to 'skipped' when the person leaves earlier.
    function play(steps, welcome) {
        if (running) return Promise.resolve('')
        running = true
        const origin = location.hash
        const shapes = svg('svg', {'aria-hidden': 'true'})
        const heading = node('h2', {id: 'walkthroughTitle', tabIndex: -1})
        const body = node('div', {id: 'walkthroughBody'})
        const place = node('p', {className: 'place'})
        const skip = node('button', {type: 'button', className: 'skip'})
        const back = node('button', {type: 'button', textContent: 'Back'})
        const next = node('button', {type: 'button', className: 'next'})
        const card = node('article', {}, heading, body, node('footer', {}, place, skip, back, next))
        const dialog = node('dialog', {id: 'walkthrough'}, shapes, card)
        dialog.setAttribute('aria-labelledby', 'walkthroughTitle')
        dialog.setAttribute('aria-describedby', 'walkthroughBody')
        let at = welcome ? -1 : 0, drawn = ''

        // Lists behind the overlay redraw themselves, so the target is looked up again on every pass.
        function position() {
            const step = steps[at]
            let boxes = step ? step.target().map(visibleBox).filter(Boolean) : []
            if (!boxes.length && step?.page) boxes = [visibleBox(pageLink(step.page))].filter(Boolean)
            boxes = joined(boxes).map(box => ({left: Math.max(2, box.left - 5), top: Math.max(2, box.top - 5),
                right: Math.min(innerWidth - 2, box.right + 5), bottom: Math.min(innerHeight - 2, box.bottom + 5)}))
            const [x, y] = cardPosition(boxes, card.offsetWidth, card.offsetHeight)
            const now = JSON.stringify([boxes, x, y, innerWidth, innerHeight])
            if (now === drawn) return
            drawn = now
            card.style.left = x + 'px'; card.style.top = y + 'px'
            const holes = boxes.map(box => `M${box.left} ${box.top}H${box.right}V${box.bottom}H${box.left}Z`)
            shapes.replaceChildren(svg('path', {class: 'shade', d: `M0 0H${innerWidth}V${innerHeight}H0Z` + holes.join('')}),
                ...boxes.map(box => svg('rect', {class: 'ring', x: box.left, y: box.top, rx: 6,
                    width: box.right - box.left, height: box.bottom - box.top})))
        }

        function show() {
            const step = steps[at]
            if (step?.page && location.hash !== '#' + step.page) location.hash = step.page
            heading.textContent = step ? step.title : welcome.title
            const lines = step ? [step.text].filter(Boolean) : welcome.text
            body.replaceChildren(...lines.map(line => node('p', {textContent: line})))
            if (step?.items) body.append(node('dl', {}, ...step.items.flatMap(([name, use]) =>
                [node('dt', {textContent: name}), node('dd', {textContent: use})])))
            place.textContent = step ? `${at + 1} of ${steps.length}` : ''
            const last = at === steps.length - 1
            skip.textContent = step ? 'End tour' : 'Skip the tour'
            skip.className = step ? 'skip' : ''
            skip.hidden = last
            back.hidden = at <= 0
            next.textContent = !step ? 'Start the tour' : last ? 'Done' : 'Next'
            card.scrollTop = 0
            // A page opened just now is shown by its own hashchange listener first.
            setTimeout(() => {
                if (!dialog.open) return
                const targets = step ? step.target().filter(Boolean) : []
                const middle = targets[Math.floor((targets.length - 1) / 2)]
                if (middle) reveal(middle)
                position()
            })
            position()
            heading.focus({preventScroll: true})
        }

        return new Promise(resolve => {
            const watch = setInterval(position, 250)
            const finish = result => {
                if (!running) return
                running = false
                clearInterval(watch)
                removeEventListener('resize', position)
                removeEventListener('scroll', position, true)
                dialog.close()
                dialog.remove()
                if (!inEditor && location.hash !== origin) {
                    if (origin) location.hash = origin
                    else { history.replaceState(null, '', location.pathname + location.search); dispatchEvent(new HashChangeEvent('hashchange')) }
                }
                if (!inEditor) consoleShell.reveal(null)
                scrollTo(0, 0)
                resolve(result)
            }
            const move = by => {
                if (at + by >= steps.length) return finish('done')
                if (at + by < 0) return
                at += by
                show()
            }
            skip.onclick = () => finish('skipped')
            back.onclick = () => move(-1)
            next.onclick = () => move(1)
            dialog.addEventListener('cancel', event => { event.preventDefault(); finish('skipped') })
            // The browser can close a dialog itself on a repeated Escape.
            dialog.addEventListener('close', () => finish('skipped'))
            dialog.addEventListener('keydown', event => {
                event.stopPropagation()
                if (event.key === 'ArrowRight' && at >= 0 && at < steps.length - 1) { event.preventDefault(); move(1) }
                if (event.key === 'ArrowLeft' && at > 0) { event.preventDefault(); move(-1) }
            })
            addEventListener('resize', position)
            addEventListener('scroll', position, true)
            document.body.append(dialog)
            dialog.showModal()
            show()
        })
    }

    // ----- when it runs
    async function until(ready) {
        while (!ready()) await new Promise(resolve => setTimeout(resolve, 150))
    }

    async function remember(tours) {
        const reply = await fetch('/walkthrough', {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({seen: tours})}).catch(() => null)
        if (!reply?.ok) console.warn('The walkthrough could not be marked as seen, so it will be offered again.')
    }

    function account(state) {
        // The console page keeps the account's permissions in `deskAccess`.
        const data = inEditor ? {} : deskAccess
        return {admin: state.role === 'admin', viewer: state.role === 'viewer', secured: data.secured !== false,
            may: (area, otherwise = true) => Array.isArray(data.permissions) ? data.permissions.includes(area) : otherwise}
    }

    const steps = state => (inEditor ? editorSteps : consoleSteps)(account(state))

    const welcomes = {
        admin: {title: 'Welcome to Noctiflux', text: ['Noctiflux watches folders and runs each file through a blueprint, a list of steps you choose.',
            'This tour shows every page and then the administrator settings. You can end it at any point.']},
        user: {title: 'Welcome to Noctiflux', text: ['Noctiflux runs files through blueprints, which are lists of steps such as checking, converting or copying.',
            'This tour shows the pages your account can use. You can end it at any point.']},
        editor: {title: 'The Blueprint editor', text: ['A short tour of how a blueprint is put together.']},
    }

    async function begin() {
        // A panel in its own window is part of a page, not a place to start.
        if (consoleShell.solo) return
        const reply = await fetch('/walkthrough', {cache: 'no-store'})
        if (!reply.ok) return
        const state = await reply.json()
        await until(() => inEditor ? byId('groups').childElementCount : deskAccess.role && byId('rail').querySelector('nav a'))
        document.head.append(node('style', {textContent: style}))
        const replay = node('button', {type: 'button', id: inEditor ? 'walkthroughAgain' : 'walkthroughReplay', textContent: 'Walkthrough'})
        replay.onclick = () => play(steps(state))
        if (inEditor) { replay.className = 'quiet'; byId('tidy').before(replay) } else byId('rail').querySelector('.rail-foot').append(consoleShell.dress(replay, 'help'))
        const tour = inEditor ? 'editor' : state.tour
        if (!state.pending.includes(tour)) return
        await until(() => !document.querySelector('dialog[open]'))
        const result = await play(steps(state), welcomes[tour])
        // Someone who skips the console's tour does not want the editor's either.
        if (result) await remember(result === 'skipped' && !inEditor ? state.pending : [tour])
    }
    begin().catch(error => console.warn('The walkthrough could not start:', error))
})()
