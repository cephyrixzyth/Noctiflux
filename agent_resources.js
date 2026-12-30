(() => {
    const view = () => document.getElementById('agentResources')
    let current = null
    let request = null
    let saving = false
    const state = ['Offline', 'Ready', 'Processing', 'Disabled', 'Out of schedule']
    const measure = [
        ['CPU', 'cpuusage', null, 'series'],
        ['Memory', 'memoryused', 'memorytotal', 'accent'],
        ['Work volume', 'storageused', 'storagetotal', 'good']
    ]

    function size(value) {
        const suffix = ['B', 'KB', 'MB', 'GB', 'TB', 'PB', 'EB']
        let unit = 0
        while (value >= 1024 && unit < suffix.length - 1) {
            value /= 1024
            unit++
        }
        const localized = value.toLocaleString(undefined, {maximumFractionDigits: unit ? 1 : 0})
        return localized + ' ' + suffix[unit]
    }

    function graph([name, used, total, color], series, end, interval) {
        const card = make('article')
        card.className = 'agent-resource-card'
        card.append(make('h2', name))
        const points = series.filter(row => row[used] != null && (!total || row[total] > 0))
        if (!points.length) {
            card.append(make('small', 'No recent samples'))
            return card
        }
        const value = row => total ? size(row[used]) + ' of ' + size(row[total])
                                   : row[used].toLocaleString(undefined, {maximumFractionDigits: 1}) + '%'
        const latest = make('p', value(points.at(-1)))
        latest.className = 'agent-resource-reading'
        card.append(latest)
        const canvas = document.createElement('canvas')
        canvas.width = 480
        canvas.height = 104
        canvas.dataset.samples = String(points.length)
        canvas.setAttribute('role', 'img')
        canvas.setAttribute('aria-label', name + ' over the last ' + interval + ' seconds')
        const detail = make('small', 'Last ' + interval + ' seconds')
        card.append(canvas, detail)
        const ctx = canvas.getContext('2d')
        const x = row => Math.min(canvas.width - 5, Math.max(5, (row.at - end + interval) / interval * canvas.width))
        const ratio = row => total ? row[used] / row[total] : row[used] / 100
        const y = row => 5 + (1 - Math.min(1, Math.max(0, ratio(row)))) * (canvas.height - 10)
        ctx.strokeStyle = 'rgba(140, 158, 183, .3)'
        ctx.lineWidth = 1
        for (const grid of [5, 52, 99]) {
            ctx.beginPath()
            ctx.moveTo(0, grid)
            ctx.lineTo(canvas.width, grid)
            ctx.stroke()
        }
        ctx.strokeStyle = ctx.fillStyle = consoleShell.color(color)
        ctx.lineWidth = 2
        ctx.beginPath()
        points.forEach((row, index) => {
            if (!index || row.at - points[index - 1].at > 6) ctx.moveTo(x(row), y(row))
            else ctx.lineTo(x(row), y(row))
        })
        ctx.stroke()
        const endPoint = points.at(-1)
        ctx.beginPath()
        ctx.arc(x(endPoint), y(endPoint), 3, 0, 2 * Math.PI)
        ctx.fill()
        canvas.onpointermove = event => {
            const bounds = canvas.getBoundingClientRect()
            const position = (event.clientX - bounds.left) / bounds.width * canvas.width
            const found = points.reduce((best, next) => Math.abs(x(next) - position) < Math.abs(x(best) - position)
                ? next : best, points[0])
            detail.textContent = new Date(found.at * 1000).toLocaleTimeString() + ' · ' + value(found)
        }
        canvas.onpointerleave = () => { detail.textContent = 'Last ' + interval + ' seconds' }
        return card
    }

    function draw() {
        if (!current || view().hidden) return
        const select = el('resourceAgent')
        const optionKey = JSON.stringify(current.agents.map(agent => [agent.uid, agent.name]))
        if (select.dataset.options !== optionKey) {
            const selected = select.value
            select.replaceChildren(...current.agents.map(agent => consoleLanguage.named(new Option(agent.name, agent.uid))))
            if (current.agents.some(agent => agent.uid === selected)) select.value = selected
            select.dataset.options = optionKey
        }
        el('enableAgentCharts').checked = current.enabled
        const agent = current.agents.find(row => row.uid === select.value)
        el('resourceAgentState').textContent = agent
            ? (state[agent.status] || (agent.status === 8 ? 'No runners' : 'Unavailable')) + ' · ' +
              agent.flowRunners + (agent.flowRunners === 1 ? ' runner' : ' runners')
            : 'No processing agents'
        const output = el('agentResourceCharts')
        if (!current.enabled || !agent) {
            output.replaceChildren(make('p', current.enabled ? 'No processing agents' : 'Agent charts are off'))
        } else {
            output.replaceChildren(...measure.map(metric => graph(metric, agent.samples, current.now, current.window)))
        }
    }

    async function refresh() {
        if (view().hidden || request || saving) return
        request = new AbortController()
        try {
            const result = await fetch('/agent-resources', {cache: 'no-store', signal: request.signal})
            if (!result.ok) throw Error('Could not load agent resources')
            const reading = await result.json()
            if (!saving) {
                current = reading
                el('agentResourcesError').textContent = ''
                draw()
            }
        } catch (error) {
            if (error.name !== 'AbortError' && !view().hidden) el('agentResourcesError').textContent = error.message
        } finally {
            request = null
        }
    }

    window.loadAgentResources = refresh
    window.bindAgentResources = () => {
        el('resourceAgent').onchange = draw
        el('enableAgentCharts').onchange = async event => {
            const toggle = event.target
            saving = toggle.disabled = true
            request?.abort()
            try {
                const result = await fetch('/agent-resources', {method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({enabled: toggle.checked})})
                if (!result.ok) throw Error('Could not save the agent chart setting')
                if (current) {
                    current.enabled = toggle.checked
                    current.agents.forEach(agent => { agent.samples = [] })
                    draw()
                }
                el('agentResourcesError').textContent = ''
            } catch (error) {
                el('agentResourcesError').textContent = error.message
                if (current) toggle.checked = current.enabled
            } finally {
                saving = toggle.disabled = false
            }
        }
    }
})()
