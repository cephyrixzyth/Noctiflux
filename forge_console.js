const make = (tag, value = '') => {
    const node = document.createElement(tag)
    node.textContent = value
    return node
}

const notice = document.getElementById('error')
const panel = document.getElementById('forge-panel')

function actionButton(name, run) {
    const button = make('button', name)
    button.type = 'button'
    button.addEventListener('click', async () => {
        try {
            notice.textContent = ''
            await run()
        } catch (error) {
            notice.textContent = error.message
        }
    })
    return button
}

function forgeWorkerKey(section, status) {
    const current = forgeField({label:'Current worker key',kind:'text'},'')
    current.input.type = 'password'
    current.input.readOnly = true
    current.input.autocomplete = 'off'
    current.label.hidden = true
    const reveal = actionButton('Reveal current key', async () => {
        if (!current.label.hidden) {
            current.input.value = ''
            current.label.hidden = true
            reveal.textContent = 'Reveal current key'
            return
        }
        const result = await (await forgeDeskRequest({action:'reveal-worker-key'})).json()
        current.input.type = 'text'
        current.input.value = result.key
        current.label.hidden = false
        reveal.textContent = 'Hide current key'
    })
    const next = forgeField({label:'New worker key',kind:'text',required:true,maxLength:512},'')
    next.input.type = 'password'
    next.input.minLength = 16
    next.input.autocomplete = 'new-password'
    const form = make('form')
    const submit = make('button','Save worker key')
    submit.type = 'submit'
    form.append(next.label, submit)
    form.addEventListener('submit', async event => {
        event.preventDefault()
        submit.disabled = true
        try {
            await forgeDeskRequest({action:'save-worker-key',key:next.input.value})
            next.input.value = current.input.value = ''
            current.label.hidden = true
            reveal.textContent = 'Reveal current key'
            status.textContent = 'Forge worker key saved.'
        } catch (error) {
            status.textContent = error.message
        } finally {
            submit.disabled = false
        }
    })
    section.replaceChildren(make('h3','Worker API key'),reveal,current.label,form)
}

async function forgeConfiguration() {
    const tabs = make('nav')
    tabs.setAttribute('aria-label', 'Settings sections')
    const settings = make('section')
    const sections = {
        Service: forgeServiceOptions,
        'Worker API key': forgeWorkerKey,
        Tasks: (element, status) => forgeTaskEditor(element, 'settings', null, status),
        Providers: forgeProviders,
        'Speech models': forgeModels
    }
    for (const [name, open] of Object.entries(sections)) {
        tabs.append(actionButton(name, async () => {
            settings.replaceChildren()
            await open(settings, notice)
        }))
    }
    panel.replaceChildren(tabs, settings)
    await forgeServiceOptions(settings, notice)
}

const routes = {
    '/': forgeDashboard,
    '/processing': (section, status) => forgeQueue(section, status, 'processing'),
    '/upcoming': (section, status) => forgeQueue(section, status, 'upcoming'),
    '/recent': (section, status) => forgeQueue(section, status, 'recent'),
    '/uploads': forgeUploadStorage,
    '/config': forgeConfiguration,
    '/config/global': forgeServiceOptions,
    '/create-task': (section, status) => forgeTaskEditor(section, 'create', () => {}, status)
}
const route = document.querySelector('[data-forge-live]').dataset.forgeLive
if (route === '/log') {
    const filter = document.getElementById('forge-log-filter')
    filter.elements.logLevel.addEventListener('change', () => filter.requestSubmit())
} else {
    routes[route](panel, notice).catch(error => { notice.textContent = error.message })
}
