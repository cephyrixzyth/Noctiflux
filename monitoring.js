// The Monitoring dialog: numbers for Prometheus, and Home Assistant through MQTT.
window.editMonitoring = async () => {
    const {node, button, when, field, numberInput, checkbox, edit} = window.pageKit
    async function request(body) {
        const response = await fetch('/monitoring', body ? {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body)} : {cache: 'no-store'})
        if (!response.ok) throw await refusal(response, 'Could not read the monitoring settings')
        return response.json()
    }
    let state = await request()

    const token = node('p'), problem = node('p', 'guard-error'), remove = button('Turn off', () => void change('no-token')), create = button('', () => void change('token'))
    problem.setAttribute('role', 'alert')
    async function change(action) {
        if (state.prometheus && !confirm(action === 'token' ? 'The token that is in use now stops working. Create a new one?' : 'Prometheus can no longer read the numbers. Turn it off?')) return
        create.disabled = remove.disabled = true
        problem.textContent = ''
        try {
            state = await request({action})
            token.replaceChildren(...(state.token ? ['Copy this token now, it is not shown again: ', node('code', '', state.token)] : []))
            show()
        } catch (failure) { problem.textContent = failure.message }
        finally { create.disabled = remove.disabled = false }
    }
    function show() {
        create.textContent = state.prometheus ? 'Create a new token' : 'Turn on and create a token'
        remove.hidden = !state.prometheus
    }
    show()

    const saved = state.mqtt, host = node('input'), port = numberInput(1, 65535), user = node('input'), password = node('input'), prefix = node('input'), name = node('input')
    const enabled = checkbox('Send to Home Assistant'), tls = checkbox('The broker uses TLS'), control = checkbox('Let Home Assistant pause and resume processing')
    Object.assign(host, {value: saved.host, placeholder: '192.168.1.10', autocomplete: 'off', spellcheck: false})
    port.value = saved.port
    Object.assign(user, {value: saved.user, autocomplete: 'off'})
    Object.assign(password, {type: 'password', autocomplete: 'new-password', placeholder: saved.has_password ? 'Saved. Leave empty to keep it.' : ''})
    Object.assign(prefix, {value: saved.prefix, required: true})
    Object.assign(name, {value: saved.name, required: true})
    enabled.input.checked = saved.enabled
    tls.input.checked = saved.tls
    control.input.checked = saved.control
    host.required = saved.enabled
    enabled.input.onchange = () => { host.required = enabled.input.checked }
    tls.input.onchange = () => { if (port.value === (tls.input.checked ? '1883' : '8883')) port.value = tls.input.checked ? 8883 : 1883 }
    const status = saved.enabled ? state.problem ? node('p', 'guard-error', state.problem)
        : node('p', 'guard-about', state.connected ? 'Connected since ' + when(state.connected) + '.' : 'Connecting…') : null
    edit('Monitoring', async () => {
        // Without a broker there is nothing to save but the choice to leave it off.
        if (enabled.input.checked || host.value.trim()) await request({action: 'mqtt', enabled: enabled.input.checked, host: host.value, port: Number(port.value), tls: tls.input.checked,
            user: user.value, password: password.value, prefix: prefix.value, name: name.value, control: control.input.checked})
    }, node('h3', '', 'Prometheus'), node('p', 'guard-about', 'Reads the numbers from ' + location.origin + '/metrics with a token.'), token, problem, create, remove,
    node('h3', '', 'Home Assistant'), node('p', 'guard-about', 'Sends the numbers to an MQTT broker. Home Assistant adds the device by itself when its MQTT integration uses the same broker.'),
    status, enabled.label, field('Address of the broker', host), field('Port', port), tls.label, field('User name', user), field('Password', password), control.label,
    field('Name in Home Assistant', name), field('Discovery prefix', prefix))
}
