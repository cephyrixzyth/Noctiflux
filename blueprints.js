"use strict"
// Blueprint editor: one document, three views (canvas, outline, rules) and a step inspector.
// A side panel can be open in its own window, and its controls with it.
const $ = id => document.getElementById(id) || panelBoards.lookup(id)
const el = (tag, props = {}, ...kids) => {
    const node = Object.assign(document.createElement(tag), props)
    node.append(...kids.filter(kid => kid !== null && kid !== undefined))
    return node
}
const state = {elements: new Map(), list: [], choices: {workers: [], libraries: []}, doc: null, selected: null, view: "canvas", dirty: false, problems: new Map(), past: [], latest: "", saving: false}
const FORMAT = "noctiflux.blueprint"

async function call(method, path, body, extra = {}) {
    const reply = await fetch(path, {method, credentials: "same-origin",
        headers: body === undefined ? {} : {"Content-Type": "application/json", ...extra},
        body: body === undefined ? undefined : JSON.stringify(body)})
    if (reply.status === 401) {
        if (state.dirty) throw new Error("Your session has ended. Sign in again in another tab, then save here.")
        location.href = "/"; throw new Error("Sign in first")
    }
    let data = null
    try { data = await reply.json() } catch { /* no body */ }
    if (!reply.ok) throw new Error(data && data.error || (reply.status === 403 ? "Your account may not change blueprints" : `Request failed (${reply.status})`))
    return data
}

function status(text, tone = "") { const pill = $("status"); pill.textContent = text; pill.className = "pill " + tone; pill.title = text }
// Each change keeps the version before it, so it can be undone. Typing counts as one change until it pauses.
function touch() {
    const now = JSON.stringify(state.doc), time = Date.now()
    if (now !== state.latest) {
        const typing = window.event?.type === "input"
        if (!typing || !state.typing || time - state.changed > 1000 || !state.past.length) { state.past.push(state.latest); if (state.past.length > 100) state.past.shift() }
        state.latest = now; state.changed = time; state.typing = typing
    }
    $("undo").disabled = !state.past.length
    state.dirty = true; status("Unsaved changes", "warn")
}
function undo() {
    if (!state.past.length) return
    const saved = {id: state.doc.id, revision: state.doc.revision}
    state.doc = JSON.parse(state.past.pop()); state.typing = false
    // The server's id and revision belong to the last save, not to the version being brought back.
    for (const key of ["id", "revision"]) if (saved[key] === undefined) delete state.doc[key]; else state.doc[key] = saved[key]
    state.latest = JSON.stringify(state.doc)
    if (state.selected && !step(state.selected)) state.selected = null
    $("undo").disabled = !state.past.length
    state.dirty = true; status("Unsaved changes", "warn"); render()
}
function uuid() { return crypto.randomUUID() }

// ----- document helpers
const steps = () => state.doc.steps
const step = id => steps().find(item => item.id === id)
const kindOf = item => state.elements.get(item.element)
function title(item) {
    if (item.title) return item.title
    const known = kindOf(item)
    if (known) return known.label
    return item.element.replace(/^(module|script):/, (_, word) => word[0].toUpperCase() + word.slice(1) + " ")
}
function outcomeText(item, name) { const known = kindOf(item); return (known && known.outcome_labels && known.outcome_labels[name]) || name }
function outcomes(item) {
    const known = kindOf(item), names = known ? [...known.outcomes] : []
    const settings = item.settings || {}
    const chosen = item.element === "logic.matches" ? (settings.match_conditions || []).length + 1
        : item.element === "docker.run" ? (settings.additional_outputs || []).length + 1
        : known && known.settings.some(field => field.name === "outputs") && settings.outputs
    if (Number.isInteger(chosen) && chosen > 0) {
        // The step's own settings say how many outcomes it has. One that still has a route stays visible, so it can be removed.
        const routed = Object.keys(item.routes || {}).map(key => names.includes(key) ? names.indexOf(key) + 1 : Number(key) || 0)
        const count = Math.min(255, Math.max(chosen, ...routed))
        while (names.length < count) names.push(String(names.length + 1))
        return names.slice(0, count)
    }
    const wanted = Number.isInteger(item.outcomes) ? item.outcomes : names.length
    for (const key of Object.keys(item.routes || {})) if (!names.includes(key) && /^\d+$/.test(key)) while (names.length < Number(key)) names.push(String(names.length + 1))
    while (names.length < wanted) names.push(String(names.length + 1))
    return names.slice(0, Math.max(wanted, names.length))
}
const isSource = item => Boolean(kindOf(item) && kindOf(item).source)
function tone(index) { return index === 0 ? "" : "alt" }

function blank() {
    return {format: FORMAT, name: "", kind: "process", enabled: false, steps: []}
}
function addStep(element, at) {
    const known = state.elements.get(element)
    if (known.source && steps().some(isSource)) { status("A blueprint has one source step", "bad"); return }
    const item = {id: uuid(), element, at: at.map(value => Math.max(0, Math.round(value / 24) * 24))}
    if (Object.keys(known.defaults).length) item.settings = structuredClone(known.defaults)
    steps().push(item); state.selected = item.id; touch(); render()
}
function removeStep(id) {
    state.doc.steps = steps().filter(item => item.id !== id)
    for (const item of steps()) {
        for (const [key, target] of Object.entries(item.routes || {})) if (target === id) delete item.routes[key]
        if (item.on_error === id) delete item.on_error
    }
    if (state.selected === id) state.selected = null
    touch(); render()
}
function route(from, key, to) {
    const item = step(from)
    if (key === "!") { if (to) item.on_error = to; else delete item.on_error }
    else { item.routes = item.routes || {}; if (to) item.routes[key] = to; else delete item.routes[key] }
    touch(); render()
}

// ----- checks
function check() {
    const found = [], sources = steps().filter(isSource)
    state.problems = new Map()
    const note = (text, id) => { found.push({text, id}); if (id) state.problems.set(id, text) }
    if (!state.doc.name.trim()) note("Give the blueprint a name.")
    if (sources.length !== 1) note(sources.length ? "Keep only one source step." : "Add a source step: it says which files the blueprint receives.")
    const seen = new Set(), queue = sources.map(item => item.id)
    while (queue.length) {
        const id = queue.pop(); if (seen.has(id)) continue
        seen.add(id); const item = step(id); if (!item) continue
        queue.push(...Object.values(item.routes || {}), ...(item.on_error ? [item.on_error] : []))
    }
    for (const item of steps()) {
        if (sources.length === 1 && !seen.has(item.id)) note(`"${title(item)}" is never reached.`, item.id)
        if (!kindOf(item) && !/^(module|script):/.test(item.element)) note(`"${item.element}" is not an element this server knows.`, item.id)
    }
    return found
}
function showChecks(always) {
    const found = check(), box = $("checks")
    box.replaceChildren(...found.map(item => el("div", {textContent: "• " + item.text, onclick: () => item.id && select(item.id, true)})))
    if (always && !found.length) { box.replaceChildren(el("div", {textContent: "No problems found. Outcomes without a route end the blueprint there."})) }
    return found
}

// ----- palette
function drawPalette() {
    const words = $("search").value.trim().toLowerCase().split(/\s+/).filter(Boolean), groups = new Map()
    for (const item of state.elements.values()) {
        if (item.retired) continue
        const text = `${item.label} ${item.id} ${item.group}`.toLowerCase()
        if (!words.every(word => text.includes(word))) continue
        if (!groups.has(item.group)) groups.set(item.group, [])
        groups.get(item.group).push(item)
    }
    const closed = drawPalette.closed || (drawPalette.closed = new Set([...groups.keys()].filter(name => name !== "Files" && name !== "Control")))
    $("groups").replaceChildren(...[...groups].map(([name, items]) => {
        const open = words.length > 0 || !closed.has(name)
        const head = el("button", {type: "button", className: "head", onclick: () => { closed.has(name) ? closed.delete(name) : closed.add(name); drawPalette() }},
            el("span", {textContent: name}), el("span", {textContent: `${items.length} ${open ? "−" : "+"}`}))
        head.setAttribute("aria-expanded", open)
        return el("div", {className: "group"}, head, ...(open ? items.map(item => {
            const row = el("button", {type: "button", className: "item", draggable: true, title: "Click or drag onto the canvas",
                onclick: () => addStep(item.id, freeSpot())},
                el("span", {className: "dot", style: item.source ? "background:var(--warn)" : ""}),
                el("span", {}, el("div", {textContent: item.label}), el("small", {textContent: item.id})))
            row.addEventListener("dragstart", event => event.dataTransfer.setData("text/plain", item.id))
            return row
        }) : []))
    }))
    if (!groups.size) $("groups").replaceChildren(el("div", {className: "empty", textContent: "No element matches."}))
}
function freeSpot() {
    const stage = $("stage"); let x = stage.scrollLeft + 96, y = stage.scrollTop + 72
    while (steps().some(item => item.at && Math.abs(item.at[0] - x) < 24 && Math.abs(item.at[1] - y) < 24)) { x += 48; y += 48 }
    if (state.selected && step(state.selected) && step(state.selected).at) { const [sx, sy] = step(state.selected).at; x = sx + 240; y = sy
        while (steps().some(item => item.at && Math.abs(item.at[0] - x) < 24 && Math.abs(item.at[1] - y) < 24)) y += 96 }
    return [x, y]
}

// ----- canvas
function drawCanvas() {
    const surface = $("surface"), wires = $("wires")
    surface.querySelectorAll(".node").forEach(node => node.remove())
    if (!steps().length) surface.append(el("div", {className: "node", style: "left:72px;top:72px;width:300px;cursor:default;padding:14px;color:var(--muted)",
        textContent: "Start with a source element from the list on the left, for example File Source."}))
    steps().forEach((item, index) => {
        if (!item.at) item.at = [96 + (index % 5) * 240, 72 + Math.floor(index / 5) * 168]
        const node = el("div", {className: "node" + (item.id === state.selected ? " selected" : "") + (isSource(item) ? " source" : "") + (state.problems.has(item.id) ? " problem" : "")})
        node.dataset.id = item.id; node.style.left = item.at[0] + "px"; node.style.top = item.at[1] + "px"
        node.tabIndex = 0
        if (!isSource(item)) node.append(el("span", {className: "in"}))
        node.append(el("header", {}, el("b", {textContent: title(item)}), el("span", {className: "mono", textContent: item.element.replace(/^(module|script):.*/, "saved $1")})))
        const names = outcomes(item)
        names.forEach((name, position) => {
            const dot = el("i"); dot.dataset.key = name
            node.append(el("div", {className: "out " + tone(position)}, el("span", {textContent: outcomeText(item, name)}), dot))
        })
        const fail = el("i"); fail.dataset.key = "!"
        node.append(el("div", {className: "out err"}, el("span", {textContent: "On error"}), fail))
        surface.append(node)
    })
    const anchor = (node, dot) => { const a = dot.getBoundingClientRect(), b = surface.getBoundingClientRect(); return [a.left - b.left + a.width / 2, a.top - b.top + a.height / 2] }
    const paths = []
    for (const node of surface.querySelectorAll(".node[data-id]")) {
        const item = step(node.dataset.id)
        for (const dot of node.querySelectorAll(".out i")) {
            const key = dot.dataset.key, target = key === "!" ? item.on_error : (item.routes || {})[key]
            const other = target && surface.querySelector(`.node[data-id="${CSS.escape(target)}"]`)
            if (!other) continue
            const [x1, y1] = anchor(node, dot), x2 = other.offsetLeft, y2 = other.offsetTop + 20, bend = Math.max(48, Math.abs(x2 - x1) / 2)
            const path = document.createElementNS("http://www.w3.org/2000/svg", "path")
            path.setAttribute("d", `M${x1},${y1} C${x1 + bend},${y1} ${x2 - bend},${y2} ${x2},${y2}`)
            path.setAttribute("stroke", getComputedStyle(dot).backgroundColor)
            path.append(Object.assign(document.createElementNS("http://www.w3.org/2000/svg", "title"), {textContent: "Click to remove this route"}))
            path.addEventListener("click", () => route(item.id, key, null))
            paths.push(path)
        }
    }
    wires.replaceChildren(...paths)
}
function canvasEvents() {
    const surface = $("surface"), wires = $("wires")
    const point = event => { const box = surface.getBoundingClientRect(); return [event.clientX - box.left, event.clientY - box.top] }
    surface.addEventListener("dragover", event => event.preventDefault())
    surface.addEventListener("drop", event => {
        event.preventDefault(); const id = event.dataTransfer.getData("text/plain")
        if (state.elements.has(id)) { const [x, y] = point(event); addStep(id, [x - 84, y - 20]) }
    })
    surface.addEventListener("pointerdown", event => {
        const node = event.target.closest(".node[data-id]")
        if (!node) { if (event.target === surface && state.selected) select(null); return }
        const item = step(node.dataset.id)
        if (event.target.matches(".out i")) {
            event.preventDefault()
            const key = event.target.dataset.key, [x1, y1] = point(event)
            const line = document.createElementNS("http://www.w3.org/2000/svg", "path"); line.style.stroke = "var(--link)"; line.setAttribute("stroke-dasharray", "6 4"); wires.append(line)
            let over = null
            const move = moved => {
                const [x, y] = point(moved); line.setAttribute("d", `M${x1},${y1} L${x},${y}`)
                const hit = document.elementFromPoint(moved.clientX, moved.clientY), next = hit && hit.closest(".node[data-id]")
                if (over) over.classList.remove("target")
                over = next && next !== node && !isSource(step(next.dataset.id)) ? next : null
                if (over) over.classList.add("target")
            }
            const up = () => { removeEventListener("pointermove", move); line.remove(); if (over) route(item.id, key, over.dataset.id) }
            addEventListener("pointermove", move); addEventListener("pointerup", up, {once: true})
            return
        }
        const [sx, sy] = point(event), [ox, oy] = item.at; let moved = false
        const move = now => {
            const [x, y] = point(now)
            if (!moved && Math.abs(x - sx) + Math.abs(y - sy) < 4) return
            moved = true; item.at = [Math.max(0, Math.round((ox + x - sx) / 12) * 12), Math.max(0, Math.round((oy + y - sy) / 12) * 12)]
            node.style.left = item.at[0] + "px"; node.style.top = item.at[1] + "px"
        }
        const up = () => { removeEventListener("pointermove", move); if (moved) touch(); select(item.id) }
        addEventListener("pointermove", move); addEventListener("pointerup", up, {once: true})
    })
    surface.addEventListener("keydown", event => {
        const node = event.target.closest && event.target.closest(".node[data-id]")
        if (node && event.key === "Enter") select(node.dataset.id)
    })
}

function tidy() {
    const depth = new Map(), queue = steps().filter(isSource).map(item => [item.id, 0])
    while (queue.length) {
        const [id, level] = queue.shift(); if (depth.has(id) || !step(id)) continue
        depth.set(id, level); const item = step(id)
        for (const name of outcomes(item)) if ((item.routes || {})[name]) queue.push([item.routes[name], level + 1])
        if (item.on_error) queue.push([item.on_error, level + 1])
    }
    const last = Math.max(-1, ...depth.values()) + 1, columns = new Map()
    for (const item of steps()) { const level = depth.get(item.id) ?? last; if (!columns.has(level)) columns.set(level, []); columns.get(level).push(item) }
    for (const [level, items] of columns) { let y = 96; for (const item of items) { item.at = [96 + level * 264, y]; y += 108 + 24 * outcomes(item).length } }
    touch(); render()
}

// ----- outline
function drawOutline() {
    const seen = new Set()
    const line = (item, lead) => {
        const row = el("div", {className: "row" + (item.id === state.selected ? " selected" : ""), onclick: () => select(item.id)}, lead,
            el("strong", {textContent: title(item)}), el("span", {className: "mono", textContent: item.element.replace(/^(module|script):.*/, "saved $1")}))
        return row
    }
    const branch = (id, lead) => {
        const item = step(id); if (!item) return el("div")
        if (seen.has(id)) return el("div", {className: "row", onclick: () => select(id)}, lead, el("span", {textContent: "↩ back to "}), el("strong", {textContent: title(item)}))
        seen.add(id)
        const kids = el("div", {className: "branch"})
        outcomes(item).forEach((name, position) => {
            const target = (item.routes || {})[name], tag = el("span", {className: "tag " + tone(position), textContent: outcomeText(item, name)})
            kids.append(target ? branch(target, tag) : el("div", {className: "row", style: "cursor:default;color:var(--muted)"}, tag, el("span", {textContent: "ends here"})))
        })
        if (item.on_error) kids.append(branch(item.on_error, el("span", {className: "tag err", textContent: "On error"})))
        return el("div", {}, line(item, lead), kids)
    }
    const parts = steps().filter(isSource).map(item => branch(item.id, null))
    const loose = steps().filter(item => !seen.has(item.id))
    if (loose.length) { parts.push(el("h2", {textContent: "Not connected"})); for (const item of loose) if (!seen.has(item.id)) parts.push(branch(item.id, null)) }
    $("outline").replaceChildren(...(parts.length ? parts : [el("div", {className: "empty", textContent: "Nothing here yet. Add a source element to begin."})]))
}

// ----- rules
function picker(item, key, current) {
    const choice = el("select", {onchange: () => route(item.id, key, choice.value || null)}, el("option", {value: "", textContent: key === "!" ? "stop with a failure" : "finish"}))
    for (const other of steps()) if (other.id !== item.id && !isSource(other)) choice.append(el("option", {value: other.id, textContent: title(other), selected: other.id === current}))
    return choice
}
function drawRules() {
    const rows = []
    for (const item of steps()) {
        const names = outcomes(item), name = () => el("strong", {textContent: title(item), style: "cursor:pointer", onclick: () => select(item.id)})
        names.forEach((label, position) => rows.push(el("div", {className: "rule"}, el("span", {textContent: isSource(item) && names.length === 1 ? "When a file arrives at" : "When"}), name(),
            ...(isSource(item) && names.length === 1 ? [] : [el("span", {textContent: "gives"}), el("span", {className: "tag " + tone(position), textContent: outcomeText(item, label)})]),
            el("span", {textContent: "go to"}), picker(item, label, (item.routes || {})[label]))))
        if (item.on_error) rows.push(el("div", {className: "rule"}, el("span", {textContent: "If"}), name(), el("span", {className: "tag err", textContent: "fails"}), el("span", {textContent: "then"}), picker(item, "!", item.on_error)))
    }
    $("rules").replaceChildren(...(rows.length ? rows : [el("div", {className: "empty", textContent: "Rules appear once the blueprint has steps."})]))
}

// ----- inspector
function shown(field, settings) {
    return (field.show_when || []).every(rule => {
        const value = settings[rule.setting], want = rule.value
        let match
        if (typeof want === "string" && want.length > 1 && want.startsWith("/") && want.endsWith("/")) {
            try { match = new RegExp(want.slice(1, -1)).test(String(value ?? "")) } catch { match = true }
        } else match = value === want || (value === undefined || value === null) && (want === "" || want === false || want === 0 || want === null) || String(value) === String(want) && value !== undefined && value !== null
        return rule.not ? !match : match
    })
}
function words(name) { const text = name.replace(/([a-z0-9])([A-Z])/g, "$1 $2").replace(/_/g, " "); return text.charAt(0).toUpperCase() + text.slice(1) }
function control(item, field) {
    const settings = item.settings || (item.settings = {}), value = settings[field.name]
    const set = next => { if (next === undefined) delete settings[field.name]; else settings[field.name] = next; touch(); if (state.view !== "canvas" || field.name === "outputs") render(); else drawFields(item) }
    const quiet = next => { if (next === undefined) delete settings[field.name]; else settings[field.name] = next; touch() }
    if (field.options) {
        const choice = el("select", {onchange: () => set(field.options[choice.selectedIndex - offset].value)}), offset = field.options.some(option => option.value === value) ? 0 : 1
        if (offset) choice.append(el("option", {textContent: value === undefined || value === null || value === "" ? "Choose…" : String(value), disabled: true, selected: true}))
        field.options.forEach(option => choice.append(el("option", {textContent: option.label ?? String(option.value), selected: option.value === value})))
        return choice
    }
    if (field.kind === "reference" && ["blueprint", "module", "worker", "library"].includes(field.name)) {
        const others = field.name === "worker" ? state.choices.workers : field.name === "library" ? state.choices.libraries
            : state.list.filter(entry => entry.id !== state.doc.id && (entry.kind === "module") === (field.name === "module"))
        const choice = el("select", {onchange: () => set(choice.value || undefined)}, el("option", {value: "", textContent: "Choose a " + field.name + "…"}))
        others.forEach(entry => choice.append(el("option", {value: entry.id, textContent: entry.name, selected: entry.id === value})))
        if (value && !others.some(entry => entry.id === value)) choice.append(el("option", {value, textContent: "Missing " + field.name + " " + value, selected: true}))
        return choice
    }
    if (field.kind === "flag") return el("input", {type: "checkbox", checked: Boolean(value), onchange: event => set(event.target.checked)})
    if (field.kind === "integer" || field.kind === "decimal") return el("input", {type: "number", step: field.kind === "integer" ? "1" : "any", value: value ?? "",
        onchange: event => set(event.target.value === "" ? undefined : Number(event.target.value))})
    if (field.kind === "list") return el("textarea", {value: Array.isArray(value) ? value.join("\n") : value ?? "", placeholder: "One entry per line", rows: 4,
        oninput: event => quiet(event.target.value.split("\n").map(line => line.trim()).filter(Boolean))})
    if (field.kind === "text" || field.kind === "duration") {
        const text = typeof value === "string" ? value : value === undefined || value === null ? "" : JSON.stringify(value)
        const chips = el("div", {className: "chips"})
        const mark = now => chips.replaceChildren(...[...new Set(now.match(/\{[^{}\n]+\}/g) || [])].map(token => el("code", {textContent: token, title: "Filled in from the file being worked on"})))
        const long = text.includes("\n") || text.length > 60
        const box = el(long ? "textarea" : "input", {value: text, oninput: event => { quiet(event.target.value); mark(event.target.value) }})
        if (!long) box.type = "text"; else box.rows = Math.min(14, text.split("\n").length + 1)
        if (field.kind === "duration") box.placeholder = "hh:mm:ss"
        mark(text)
        return el("div", {}, box, chips)
    }
    const box = el("textarea", {value: value === undefined ? "" : JSON.stringify(value, null, 1), rows: 4, placeholder: "Structured value, written as JSON",
        oninput: () => { try { quiet(box.value.trim() === "" ? undefined : JSON.parse(box.value)); box.style.borderColor = "" } catch { box.style.borderColor = "var(--bad)" } }})
    return box
}
function drawFields(item) {
    const known = kindOf(item), host = $("fields"); if (!host) return
    const settings = item.settings || {}, fields = known ? known.settings.filter(field => shown(field, settings)) : []
    const active = host.ownerDocument.activeElement?.dataset?.field
    host.replaceChildren(...fields.map(field => {
        const input = control(item, field)
        // These lists decide how many outcomes the step has.
        if (["match_conditions", "additional_outputs"].includes(field.name)) input.addEventListener("change", () => render())
        const flag = field.kind === "flag" && !field.options
        const focus = input.matches("input,select,textarea") ? input : input.querySelector("input,textarea"); if (focus) focus.dataset.field = field.name
        return flag ? el("label", {className: "field flag"}, input, el("span", {}, el("span", {textContent: words(field.name), style: "font-weight:600"}), el("em", {textContent: field.help || "", style: "display:block;font-style:normal;color:var(--muted);font-size:12.5px"})))
            : el("label", {className: "field"}, el("span", {textContent: words(field.name)}), input, field.help ? el("em", {textContent: field.help}) : null)
    }))
    if (known && !known.settings.length) host.append(el("div", {className: "mono", textContent: "This element has no settings."}))
    if (!known) host.append(el("label", {className: "field"}, el("span", {textContent: "Settings"}), control(item, {name: "", kind: "any"})))
    if (active) { const again = host.querySelector(`[data-field="${CSS.escape(active)}"]`); if (again) again.focus() }
}
const INPUT_KINDS = [["text", "Text"], ["integer", "Whole number"], ["flag", "Yes or no"], ["folder", "Folder"], ["choice", "Choice"], ["output", "Output location"], ["slider", "Slider"], ["amount", "Amount or percent"]]
const DROP_TYPES = [["text", "Text"], ["long_text", "Long text"], ["flag", "Yes or no"], ["number", "Number"], ["choice", "Choice list"], ["slider", "Slider"], ["radio", "Choice buttons"], ["image", "Picture"]]
function inputsPanel(doc, drop) {
    const slot = drop ? "form" : "inputs", list = doc[slot] || []
    const change = (entry, key, value) => { if (value === "" || value === undefined) delete entry[key]; else entry[key] = value; touch() }
    const text = (entry, key, label, hint) => el("label", {className: "field"}, el("span", {textContent: label}),
        el("input", {type: "text", value: entry[key] ?? "", placeholder: hint || "", oninput: event => change(entry, key, event.target.value)}))
    const rows = list.map((entry, position) => {
        const kinds = drop ? DROP_TYPES : INPUT_KINDS, key = drop ? "type" : "kind", current = entry[key] ?? kinds[0][0]
        const kind = el("select", {onchange: () => { entry[key] = kinds[kind.selectedIndex][0]; touch(); drawInspector() }})
        kinds.forEach(([value, label]) => kind.append(el("option", {textContent: label, selected: value === current})))
        const parts = [text(entry, "name", "Name"), el("label", {className: "field"}, el("span", {textContent: "Kind"}), kind), text(entry, "help", "Help")]
        if (drop) {
            parts.push(text(entry, "variable", "Variable", "Name the steps read it by"))
            const extra = (key, value) => { const data = {...entry.data}; if (value === undefined) delete data[key]; else data[key] = value
                if (Object.keys(data).length) entry.data = data; else delete entry.data; touch() }
            const whole = (key, label) => el("input", {type: "number", step: 1, placeholder: label, value: entry.data?.[key] ?? "",
                oninput: event => extra(key, event.target.value === "" ? undefined : Math.trunc(Number(event.target.value)))})
            if (current === "choice" || current === "radio") parts.push(el("label", {className: "field"}, el("span", {textContent: "Options"}), el("textarea", {rows: 3, placeholder: "One per line: Label, Label|value or Label|value|tokens",
                value: (entry.data?.options || []).map(option => [option.name, ...(option.value !== option.name || option.tokens ? [option.value] : []), ...(option.tokens ? [option.tokens] : [])].join("|")).join("\n"),
                oninput: event => { const options = event.target.value.split("\n").map(line => line.trim()).filter(Boolean).map(line => { const [name, value, tokens] = line.split("|").map(part => part.trim())
                    return {name, value: value ?? name, ...(/^\d+$/.test(tokens || "") && Number(tokens) ? {tokens: Number(tokens)} : {})} }); extra("options", options.length ? options : undefined) }})))
            if (current === "number" || current === "slider") parts.push(el("div", {className: "row"}, whole("min", "Min"), whole("max", "Max")))
        }
        else {
            if (current === "choice") parts.push(el("label", {className: "field"}, el("span", {textContent: "Options"}), el("textarea", {rows: 3, placeholder: "One per line, or Label|value",
                value: (entry.options || []).join("\n"), oninput: event => change(entry, "options", event.target.value.split("\n").map(line => line.trim()).filter(Boolean))})))
            if (current === "integer" || current === "slider") parts.push(el("div", {className: "row"},
                el("input", {type: "number", placeholder: "Min", value: entry.min ?? "", oninput: event => change(entry, "min", event.target.value === "" ? undefined : Number(event.target.value))}),
                el("input", {type: "number", placeholder: "Max", value: entry.max ?? "", oninput: event => change(entry, "max", event.target.value === "" ? undefined : Number(event.target.value))})))
            if (current === "flag") parts.push(el("label", {className: "switch"}, el("input", {type: "checkbox", checked: entry.default === true, onchange: event => change(entry, "default", event.target.checked)}), document.createTextNode(" On by default")))
            else parts.push(el("label", {className: "field"}, el("span", {textContent: "Default"}), el("input", {type: current === "integer" || current === "slider" ? "number" : "text", value: entry.default ?? "",
                oninput: event => change(entry, "default", event.target.value === "" ? undefined : current === "integer" || current === "slider" ? Number(event.target.value) : event.target.value)})))
        }
        parts.push(el("button", {className: "quiet danger", textContent: drop ? "Remove field" : "Remove input", onclick: () => { list.splice(position, 1); if (!list.length) delete doc[slot]; touch(); drawInspector() }}))
        return el("div", {className: "input-row", style: "border-top:1px solid var(--line);padding-top:10px;margin-top:10px"}, ...parts)
    })
    return [el("h2", {textContent: drop ? "Form fields" : "Inputs"}),
        el("p", {style: "color:var(--muted)", textContent: drop ? "What a person fills in when they drop a file on this form." : doc.kind === "module" ? "Values a blueprint sets when it uses this module." : "Values asked for when this blueprint is started by hand."}),
        ...rows, el("button", {textContent: drop ? "+ Add field" : "+ Add input", onclick: () => { (doc[slot] || (doc[slot] = [])).push(drop ? {name: "", type: "text"} : {name: "", kind: "text"}); touch(); drawInspector() }})]
}
function drawInspector() {
    const side = $("inspector"), item = state.selected && step(state.selected)
    if (!item) {
        const doc = state.doc
        side.replaceChildren(el("h3", {textContent: doc.name || "New blueprint"}), el("div", {className: "mono", textContent: doc.id || "not saved yet"}),
            el("label", {className: "field"}, el("span", {textContent: "Summary"}), el("textarea", {value: doc.summary || "", rows: 3, style: "font-family:var(--sans)",
                oninput: event => { if (event.target.value) doc.summary = event.target.value; else delete doc.summary; touch() }})),
            el("label", {className: "field"}, el("span", {textContent: "Tags"}), el("input", {type: "text", value: (doc.tags || []).join(", "), placeholder: "Comma separated",
                oninput: event => { const tags = event.target.value.split(",").map(tag => tag.trim()).filter(Boolean); if (tags.length) doc.tags = tags; else delete doc.tags; touch() }})),
            ...(doc.kind === "drop" ? inputsPanel(doc, true) : []), ...inputsPanel(doc, false),
            el("h2", {textContent: "How it works"}),
            el("p", {style: "color:var(--muted)", textContent: "Each step is an element. Every element ends in a named outcome, and each outcome leads to the next step. Drag from an outcome dot to another step, or set the routes in the Rules view. Select a step to change its settings."}))
        return
    }
    const known = kindOf(item)
    const routes = outcomes(item).map((name, position) => el("div", {className: "route"}, el("span", {className: "tag " + tone(position), textContent: outcomeText(item, name)}), picker(item, name, (item.routes || {})[name])))
    routes.push(el("div", {className: "route"}, el("span", {className: "tag err", textContent: "On error"}), picker(item, "!", item.on_error)))
    side.replaceChildren(
        el("h3", {textContent: known ? known.label : title(item)}), el("div", {className: "mono", textContent: item.element + (known ? " · " + known.group : "")}),
        el("label", {className: "field"}, el("span", {textContent: "Title"}), el("input", {type: "text", value: item.title || "", placeholder: known ? known.label : "",
            oninput: event => { if (event.target.value) item.title = event.target.value; else delete item.title; touch() }, onchange: () => render()})),
        el("h2", {textContent: "Settings"}), el("div", {id: "fields"}),
        el("h2", {textContent: "Outcomes"}), ...routes,
        el("div", {style: "margin-top:20px"}, el("button", {className: "danger", textContent: "Remove step", onclick: () => removeStep(item.id)})))
    drawFields(item)
}

// ----- frame
function select(id, reveal) {
    state.selected = id; render()
    if (reveal && id && state.view === "canvas") { const node = $("surface").querySelector(`.node[data-id="${CSS.escape(id)}"]`); if (node) node.scrollIntoView({block: "center", inline: "center"}) }
}
function render() {
    const doc = state.doc
    if (document.activeElement !== $("name")) $("name").value = doc.name
    $("kind").value = doc.kind || "process"; $("enabled").checked = Boolean(doc.enabled)
    $("remove").disabled = !doc.id; $("count").textContent = `${steps().length} step${steps().length === 1 ? "" : "s"}`
    for (const tab of $("tabs").querySelectorAll("[data-view]")) tab.setAttribute("aria-selected", tab.dataset.view === state.view)
    $("surface").hidden = state.view !== "canvas"; $("outline").hidden = state.view !== "outline"; $("rules").hidden = state.view !== "rules"
    if ($("checks").childElementCount) showChecks(false)
    if (state.view === "canvas") drawCanvas(); else if (state.view === "outline") drawOutline(); else drawRules()
    drawInspector()
}
function show(doc) {
    state.doc = doc; doc.steps = doc.steps || []; state.selected = null; state.dirty = false; state.problems = new Map()
    state.past = []; state.latest = JSON.stringify(doc); $("undo").disabled = true
    $("checks").replaceChildren(); history.replaceState(null, "", doc.id ? "#" + doc.id : "#")
    status(doc.id ? `Saved · revision ${doc.revision ?? 1}` : "New blueprint", doc.id ? "good" : ""); render()
    $("stage").scrollTo(0, 0)
}
const leave = () => !state.dirty || confirm("Leave this blueprint without saving your changes?")
async function refreshList() { state.list = await call("GET", "/blueprints") }
async function openList() {
    const menu = $("list")
    if (!menu.hidden) { menu.hidden = true; return }
    try { await refreshList() } catch (error) { return status(error.message, "bad") }
    menu.replaceChildren(el("button", {textContent: "+ New blueprint", onclick: () => { menu.hidden = true; if (leave()) show(blank()) }}),
        ...state.list.map(item => el("button", {onclick: async () => { menu.hidden = true; if (leave()) await load(item.id) }},
            el("span", {textContent: item.name}), el("span", {className: "mono", textContent: `${item.kind} · ${item.steps} steps${item.enabled ? "" : " · off"}`}))))
    if (!state.list.length) menu.append(el("div", {className: "empty", textContent: "No blueprints saved yet."}))
    menu.hidden = false
}
async function load(id) {
    try { show(await call("GET", "/blueprints/" + encodeURIComponent(id))) } catch (error) { status(error.message, "bad") }
}
async function save() {
    if (state.saving) return
    const found = showChecks(false)
    if (found.some(item => !item.id)) return status(found.find(item => !item.id).text, "bad")
    status("Saving…"); state.saving = $("save").disabled = true
    try {
        const doc = state.doc, sent = JSON.stringify(doc), selected = state.selected, stage = $("stage"), place = [stage.scrollLeft, stage.scrollTop]
        const saved = await call("POST", "/blueprints", state.doc,
            state.doc.id && Number.isInteger(state.doc.revision) ? {"X-Blueprint-Revision": String(state.doc.revision)} : {})
        if (state.doc.id !== doc.id) return // another blueprint was opened meanwhile
        if (JSON.stringify(state.doc) !== sent) {
            // Something changed while the save was on its way: keep it, on top of the revision just saved.
            state.doc.id = saved.id; state.doc.revision = saved.revision
            state.latest = JSON.stringify(state.doc); history.replaceState(null, "", "#" + saved.id); $("remove").disabled = false
            status("Saved · newer changes not saved yet", "warn")
        } else { show(saved); if (selected && step(selected)) select(selected); stage.scrollTo(...place) }
    } catch (error) { status(error.message, "bad") } finally { state.saving = $("save").disabled = false }
}
function arrange() {
    const side = name => document.querySelector(`main>[data-panel=${name}]`)
    const layouts = panelBoards.layoutMenu(() => "editor")
    $("import").before(layouts, consoleShell.themeMenu())
    panelBoards.board({id: "editor", name: "Blueprint editor", kind: "columns", host: document.querySelector("main"),
        panels: [{id: "elements", title: "Elements", element: side("elements"), w: 248}, {id: "canvas", title: "Canvas", element: $("centre"), main: true},
            {id: "settings", title: "Settings", element: side("settings"), w: 320}],
        layouts: {Default: [{id: "elements"}, {id: "canvas"}, {id: "settings"}], "Canvas only": [{id: "elements", fold: true}, {id: "canvas"}, {id: "settings", fold: true}],
            "Wide settings": [{id: "elements", fold: true}, {id: "canvas"}, {id: "settings", w: 520}], "Settings on the left": [{id: "settings"}, {id: "canvas"}, {id: "elements"}]}})
    layouts.show()
    consoleShell.prefs.load()
}
async function start() {
    arrange()
    canvasEvents()
    $("search").addEventListener("input", drawPalette)
    $("open").addEventListener("click", openList)
    $("save").addEventListener("click", save)
    $("run").addEventListener("click", async () => {
        if (state.dirty || !state.doc.id) return status("Save the blueprint first", "warn")
        try { await refreshList() } catch (error) { return status(error.message, "bad") }
        const entry = state.list.find(item => item.id === state.doc.id)
        if (!entry || entry.kind !== "process" || !Number.isInteger(entry.run)) return status("Only a process blueprint can run on a file", "warn")
        if (!entry.enabled) return status("Tick Enabled and save before running", "warn")
        $("sample").value = ""; $("sample").click()
    })
    $("sample").addEventListener("change", async event => {
        const file = event.target.files[0], entry = state.list.find(item => item.id === state.doc.id)
        if (!file || !entry) return
        status("Sending " + file.name + "…")
        try {
            const reply = await fetch("/upload", {method: "POST", credentials: "same-origin", body: file,
                headers: {"Content-Type": "application/octet-stream", "X-Flow": String(entry.run), "X-Filename": encodeURIComponent(file.name)}})
            if (!reply.ok) throw new Error(reply.status === 403 ? "Your account may not add files" : `The file was not accepted (${reply.status})`)
            status("Queued " + file.name + ". Follow it on the Queue page.", "good")
        } catch (error) { status(error.message, "bad") }
    })
    $("tidy").addEventListener("click", tidy)
    $("undo").addEventListener("click", undo)
    $("check").addEventListener("click", async () => {
        const found = showChecks(true)
        status(found.length ? `${found.length} thing${found.length === 1 ? "" : "s"} to look at` : "Checks passed", found.length ? "warn" : "good"); render()
        if (found.length) return
        try {
            const reply = await call("POST", "/blueprints/check", state.doc)
            if (reply.problems.length) { $("checks").replaceChildren(...reply.problems.map(text => el("div", {textContent: "• " + text}))); status(`${reply.problems.length} thing${reply.problems.length === 1 ? "" : "s"} to look at`, "warn") }
            else status(reply.runnable ? "Checks passed, ready to run" : "Checks passed, not runnable yet", reply.runnable ? "good" : "warn")
        } catch (error) { $("checks").replaceChildren(el("div", {textContent: "• " + error.message})); status("1 thing to look at", "warn") }
    })
    $("name").addEventListener("input", event => { state.doc.name = event.target.value; touch() })
    $("kind").addEventListener("change", event => { state.doc.kind = event.target.value; touch(); render() })
    $("enabled").addEventListener("change", event => { state.doc.enabled = event.target.checked; touch() })
    $("tabs").addEventListener("click", event => { const view = event.target.dataset && event.target.dataset.view; if (view) { state.view = view; render() } })
    $("export").addEventListener("click", () => {
        const link = el("a", {download: (state.doc.name || "blueprint").replace(/[^\w.-]+/g, "_") + ".blueprint.json",
            href: URL.createObjectURL(new Blob([JSON.stringify(state.doc, null, 2)], {type: "application/json"}))})
        link.click(); setTimeout(() => URL.revokeObjectURL(link.href), 1000)
    })
    $("import").addEventListener("click", () => $("file").click())
    $("file").addEventListener("change", async event => {
        const file = event.target.files[0]; event.target.value = ""
        if (!file || !leave()) return
        try {
            const doc = JSON.parse(await file.text())
            if (!doc || doc.format !== FORMAT || !Array.isArray(doc.steps)) throw new Error("That file is not a Noctiflux blueprint")
            show(doc); touch()
        } catch (error) { status(error.message, "bad") }
    })
    $("remove").addEventListener("click", async () => {
        if (!state.doc.id || !confirm(`Delete "${state.doc.name}"? You can recover it from Deleted blueprints on the desk.`)) return
        try { await call("DELETE", "/blueprints/" + encodeURIComponent(state.doc.id)); show(blank()); status("Deleted", "good") } catch (error) { status(error.message, "bad") }
    })
    addEventListener("keydown", event => {
        if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") { event.preventDefault(); save(); return }
        const typing = event.target.closest?.("input:not([type=checkbox]),textarea")
        if ((event.ctrlKey || event.metaKey) && !event.shiftKey && event.key.toLowerCase() === "z" && !typing) { event.preventDefault(); undo(); return }
        if (event.key === "Escape") $("list").hidden = true
        if ((event.key === "Delete" || event.key === "Backspace") && state.selected && (event.target === document.body || event.target.closest?.("#stage")) && !event.target.closest("input,textarea,select")) { event.preventDefault(); removeStep(state.selected) }
    })
    addEventListener("hashchange", async () => {
        const id = location.hash.slice(1)
        if (!id || id === state.doc.id) return
        if (leave()) await load(id); else history.replaceState(null, "", state.doc.id ? "#" + state.doc.id : "#")
    })
    addEventListener("click", event => { if (!event.target.closest("#list,#open")) $("list").hidden = true })
    addEventListener("beforeunload", event => { if (state.dirty) event.preventDefault() })
    state.doc = blank()
    try {
        for (const item of await call("GET", "/blueprints/elements")) state.elements.set(item.id, item)
        await refreshList()
        state.choices = await call("GET", "/blueprints/choices")
    } catch (error) { return status(error.message, "bad") }
    drawPalette()
    const wanted = location.hash.slice(1)
    if (wanted.startsWith("new:")) {
        const doc = blank(), kind = wanted.slice(4)
        if (["process", "failure", "module", "drop"].includes(kind)) doc.kind = kind
        const first = {failure: ["flow.failure_input"], module: ["subflow.input", "subflow.output_1"]}[kind] || []
        first.forEach((element, position) => { if (state.elements.has(element)) doc.steps.push({id: uuid(), element, at: [96 + 264 * position, 96]}) })
        show(doc); history.replaceState(null, "", location.pathname)
    } else if (wanted) await load(wanted); else show(blank())
}
start()
