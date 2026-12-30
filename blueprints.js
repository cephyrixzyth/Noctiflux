"use strict"
// Blueprint editor: one document, three views (canvas, outline, rules) and a step inspector. The setting controls are in blueprint_fields.js.
// A side panel can be open in its own window, and its controls with it.
const $ = id => document.getElementById(id) || panelBoards.lookup(id)
const el = (tag, props = {}, ...kids) => {
    const node = Object.assign(document.createElement(tag), props)
    node.append(...kids.filter(kid => kid !== null && kid !== undefined))
    return node
}
// `picked` holds every chosen step; `selected` is the one whose settings are open, so it is empty when several are picked.
// Marks a text that a person typed or named, so that the console's translation leaves it alone.
const own = (node, typed = true) => { if (typed) node.dataset.own = ""; return node }
const state = {elements: new Map(), list: [], choices: {workers: [], libraries: [], tags: []}, doc: null, selected: null, picked: new Set(), wire: null, view: "canvas", zoom: 1,
    dirty: false, problems: new Map(), past: [], future: [], latest: "", saving: false, copied: []}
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

function status(text, tone = "") { if (tone === "bad") say(text, {always: true}); const pill = $("status"); pill.textContent = text; pill.className = "pill " + tone; pill.title = text }
const say = (text, options) => panelBoards.say(text, options)
// Each change keeps the version before it, so it can be undone. Typing counts as one change until it pauses.
function touch() {
    const now = JSON.stringify(state.doc), time = Date.now()
    if (now !== state.latest) {
        const typing = window.event?.type === "input"
        if (!typing || !state.typing || time - state.changed > 1000 || !state.past.length) { state.past.push(state.latest); if (state.past.length > 100) state.past.shift() }
        state.latest = now; state.changed = time; state.typing = typing
    }
    state.future = []; changed()
}
function changed() {
    $("undo").disabled = !state.past.length; $("redo").disabled = !state.future.length
    state.dirty = true; status("Unsaved changes", "warn"); showProblems()
}
function travel(from, to) {
    if (!from.length) return
    to.push(state.latest)
    const saved = {id: state.doc.id, revision: state.doc.revision}
    state.doc = JSON.parse(from.pop()); state.typing = false
    // The server's id and revision belong to the last save, not to the version being brought back.
    for (const key of ["id", "revision"]) if (saved[key] === undefined) delete state.doc[key]; else state.doc[key] = saved[key]
    state.latest = JSON.stringify(state.doc); state.wire = null
    pick([...state.picked].filter(step)); changed(); render()
}
const undo = () => travel(state.past, state.future), redo = () => travel(state.future, state.past)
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
const short = (text, most) => text.length > most ? text.slice(0, most - 1) + "…" : text
function outcomeText(item, name) {
    const settings = item.settings || {}, number = Number(name)
    if (item.element === "logic.matches" && number) {
        const row = (settings.match_conditions || [])[number - 1]
        if (number > (settings.match_conditions || []).length) return "No match"
        return row?.Key || row?.Value ? short(`${row.Key || "?"} is ${row.Value || "?"}`, 26) : "Condition " + name
    }
    if (item.element === "logic.if_text" && number && settings.options?.[number - 1]) return short(String(settings.options[number - 1]), 26)
    const known = kindOf(item); return (known && known.outcome_labels && known.outcome_labels[name]) || name }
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
// ----- changing steps
const WIDE = 200, COLUMN = 264
const tall = item => 56 + (summaryOf(item) ? 20 : 0) + 24 * (outcomes(item).length + 1)
const snapped = at => at.map(value => Math.max(0, Math.round(value / 12) * 12))
const covers = ([x, y], high, but) => steps().some(item => item !== but && item.at && Math.abs(item.at[0] - x) < WIDE + 16 && y < item.at[1] + tall(item) + 16 && y + high + 16 > item.at[1])
// The first free place at or under a position.
function freeAt([x, y], high = 130) {
    const at = snapped([x, y])
    for (let tries = 0; tries < 200 && covers(at, high); tries++) at[1] += 24
    return at
}
function seen() { const stage = $("stage"); return [stage.scrollLeft / state.zoom, stage.scrollTop / state.zoom, stage.clientWidth / state.zoom, stage.clientHeight / state.zoom] }
const openOutcome = item => outcomes(item).find(name => !(item.routes || {})[name])
const targetOf = (item, key) => key === "!" ? item.on_error : (item.routes || {})[key]
function link(item, key, to) {
    if (key === "!") { if (to) item.on_error = to; else delete item.on_error }
    else { item.routes = item.routes || {}; if (to) item.routes[key] = to; else { delete item.routes[key]; if (!Object.keys(item.routes).length) delete item.routes } }
}
function route(from, key, to) { link(step(from), key, to); state.wire = null; touch(); render() }
// Adds a step. `from` and `key` name the outcome that leads to it; what that outcome led to before comes after the new step.
function addStep(element, {at, from, key} = {}) {
    const known = state.elements.get(element)
    if (known.source && steps().some(isSource)) { status("A blueprint has one source step. Remove the one it has first.", "bad"); return }
    const item = {id: uuid(), element}, before = !known.source && from && step(from)
    if (Object.keys(known.defaults).length) item.settings = structuredClone(known.defaults)
    const after = before ? targetOf(before, key) : null
    if (before) {
        const place = [before.at[0] + COLUMN, before.at[1]]
        if (after && !at) {
            // Make room in the row: everything from the next step on moves one column to the right.
            const next = step(after)
            if (next?.at && next.at[0] >= place[0]) { place[1] = next.at[1]; if (next.at[0] < place[0] + COLUMN) for (const other of following(after, before.id)) if (other.at && other.at[0] >= next.at[0]) other.at[0] += COLUMN }
        }
        item.at = at ? snapped(at) : freeAt(place, tall(item))
        link(before, key, item.id)
        const onward = outcomes(item)[0]
        if (after && onward) link(item, onward, after)
    } else {
        const [x, y] = seen()
        item.at = at ? snapped(at) : freeAt(steps().length ? [x + 48, y + 48] : [96, 96], tall(item))
    }
    steps().push(item); state.wire = null; pick([item.id]); touch(); render(); bringIntoView(item.id)
    recent(element)
    say(before ? `Added ${title(item)} after ${title(before)}, ${outcomeText(before, key === "!" ? "On error" : key)}` : `Added ${title(item)}`)
    return item
}
function following(id, but) {
    const found = new Set(), queue = [id]
    while (queue.length) { const next = queue.pop(), item = step(next); if (!item || next === but || found.has(item)) continue; found.add(item); queue.push(...Object.values(item.routes || {}), ...(item.on_error ? [item.on_error] : [])) }
    return found
}
// From the list of elements: the new step follows the chosen one, when that has an outcome that leads nowhere yet.
function addFromList(element) {
    const last = state.selected ? step(state.selected) : steps().length === 1 ? steps()[0] : null, key = last && openOutcome(last)
    return addStep(element, key ? {from: last.id, key} : {})
}
function removeSteps(ids) {
    const gone = new Set(ids); if (!gone.size) return
    const names = [...gone].map(id => title(step(id)))
    // A single step in a row leaves its place to the one after it.
    const only = gone.size === 1 ? step([...gone][0]) : null, onward = only && new Set(Object.values(only.routes || {})), next = onward?.size === 1 && !onward.has(only.id) ? [...onward][0] : null
    state.doc.steps = steps().filter(item => !gone.has(item.id))
    for (const item of steps()) for (const key of [...Object.keys(item.routes || {}), "!"]) if (gone.has(targetOf(item, key))) link(item, key, next !== item.id ? next : null)
    pick([]); touch(); render()
    const mark = state.latest
    say(names.length === 1 ? `Removed ${names[0]}` : `Removed ${names.length} steps`, {undo: () => { if (state.latest === mark) undo(); else say("Something changed since. Use Undo instead.", {always: true}) }})
}
// Copies of steps under new ids, with the routes among them.
function clones(list) {
    const ids = new Map(list.map(item => [item.id, uuid()]))
    return list.map(item => {
        const copy = structuredClone(item); copy.id = ids.get(item.id)
        for (const key of [...Object.keys(copy.routes || {}), "!"]) if (targetOf(copy, key)) link(copy, key, ids.get(targetOf(copy, key)))
        return copy
    })
}
function putCopies(list, shift) {
    const wanted = steps().some(isSource) ? list.filter(item => !isSource(item)) : list, added = clones(wanted)
    if (!added.length) return say(list.length ? "A blueprint has one source step, so it cannot be copied here" : "Copy a step first", {always: true})
    const move = [...shift]
    for (let tries = 0; tries < 200 && added.some(item => covers([item.at[0] + move[0], item.at[1] + move[1]], tall(item))); tries++) move[1] += 24
    for (const item of added) item.at = snapped([item.at[0] + move[0], item.at[1] + move[1]])
    steps().push(...added); pick(added.map(item => item.id)); touch(); render(); bringIntoView(added[0].id)
    say(added.length === 1 ? `Added a copy of ${title(added[0])}` : `Added ${added.length} copies`)
}
const pickedSteps = () => steps().filter(item => state.picked.has(item.id))
const duplicate = () => putCopies(pickedSteps(), [0, 24])
function copySteps() { state.copied = structuredClone(pickedSteps()); if (state.copied.length) say(state.copied.length === 1 ? `Copied ${title(state.copied[0])}` : `Copied ${state.copied.length} steps`, {always: true}) }
function paste(at) {
    if (!at || !state.copied.length) return putCopies(state.copied, [0, 24])
    putCopies(state.copied, [at[0] - Math.min(...state.copied.map(item => item.at[0])), at[1] - Math.min(...state.copied.map(item => item.at[1]))])
}

// ----- checks
function needs(item, field) { return (field.checks || []).some(rule => rule.type === "required") && isEmpty((item.settings || {})[field.name]) && shown(field, item.settings || {}) }
function check() {
    const found = [], sources = steps().filter(isSource)
    state.problems = new Map()
    const note = (text, id, field) => { found.push({text, id, field}); if (id && !state.problems.has(id)) state.problems.set(id, text) }
    if (!state.doc.name.trim()) note("Give the blueprint a name.")
    if (sources.length !== 1) note(sources.length ? "Keep only one source step." : "Add a source step: it says which files the blueprint receives.")
    const reached = new Set(), queue = sources.map(item => item.id)
    while (queue.length) {
        const id = queue.pop(); if (reached.has(id)) continue
        reached.add(id); const item = step(id); if (!item) continue
        queue.push(...Object.values(item.routes || {}), ...(item.on_error ? [item.on_error] : []))
    }
    for (const item of steps()) {
        const known = kindOf(item)
        if (sources.length === 1 && !reached.has(item.id)) note(`"${title(item)}" is not connected: no step leads to it.`, item.id)
        if (!known && !/^(module|script):/.test(item.element)) note(`"${item.element}" is not an element this server knows.`, item.id)
        for (const field of known?.settings || []) if (needs(item, field)) note(`"${title(item)}" still needs: ${words(field.name)}.`, item.id, field.name)
    }
    return found
}
const problemRow = ({text, id, field}) => id ? el("button", {type: "button", textContent: text, onclick: () => { select(id, true); if (field) focusSettings(field) }})
    : el("button", {type: "button", textContent: text, onclick: () => /name/.test(text) ? $("name").focus() : null})
// The number beside Check and the marks on the steps follow every change; the list opens with Check.
function showProblems(always) {
    const found = check(), box = $("checks"), started = steps().length > 0
    $("problems").textContent = started && found.length ? found.length : ""; $("problems").hidden = !(started && found.length)
    for (const node of $("surface").querySelectorAll(".node[data-id]")) {
        const text = state.problems.get(node.dataset.id), badge = node.querySelector(".badge")
        node.classList.toggle("problem", Boolean(text)); badge.hidden = !text; badge.title = text || ""
    }
    if (always || box.childElementCount) box.replaceChildren(...found.map(problemRow), ...(found.length ? [] : [el("div", {textContent: "No problems found. Outcomes without a route end the blueprint there."})]))
    return found
}
function focusSettings(name) {
    const field = name && $("fields")?.querySelector(`[data-field="${CSS.escape(name)}"]`), target = field || $("inspector").querySelector("#fields :is(input,select,textarea),input")
    target?.closest("details")?.setAttribute("open", "")
    target?.focus()
}

// ----- finding elements
const GLYPHS = {
    Source: "M12 3v11M8 10l4 4 4-4M4 15v5h16v-5", Check: "M12 3l9 9-9 9-9-9zM9.5 10a2.5 2.5 0 1 1 3.5 2.3c-.7.3-1 .7-1 1.2M12 16h.01", Finish: "M5 21V4h12l-2 4 2 4H5",
    AI: "M12 3l2 6 6 2-6 2-2 6-2-6-6-2 6-2zM19 16v4M17 18h4", Archives: "M3 4h18v5H3zM5 9v11h14V9M10 13h4", Audio: "M9 18V5l10-2v13M9 18a3 3 0 1 1-3-3 3 3 0 0 1 3 3M19 16a3 3 0 1 1-3-3 3 3 0 0 1 3 3",
    Books: "M5 4h12a2 2 0 0 1 2 2v14H7a2 2 0 0 1-2-2zM5 18a2 2 0 0 1 2-2h12", Checksums: "M9 4L7 20M17 4l-2 16M4 9h16M4 15h16", Cloud: "M7 18a4 4 0 0 1-.6-7.95A6 6 0 0 1 18 9.5a4.3 4.3 0 0 1-.5 8.5zM12 17v-6M9.5 13.5L12 11l2.5 2.5",
    Control: "M4 4h6v5H4zM14 15h6v5h-6zM7 9v4a3 3 0 0 0 3 3h4", Data: "M9 4c-3 0-3 2-3 4s0 4-2 4c2 0 2 2 2 4s0 4 3 4M15 4c3 0 3 2 3 4s0 4 2 4c-2 0-2 2-2 4s0 4-3 4",
    Encode: "M3 5h18v14H3zM7 5v14M17 5v14M3 12h18M3 8.5h4M3 15.5h4M17 8.5h4M17 15.5h4", Files: "M6 3h8l4 4v14H6zM14 3v4h4", Folders: "M3 7a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v9H3z",
    Images: "M4 5h16v14H4zM4 16l5-5 4 4 2-2 5 5M15.5 9h.01", Library: "M4 4v16M8 4v16M12 4h4v16h-4zM18 5l3 14", Logging: "M5 4h14v16H5zM8 8h8M8 12h8M8 16h5", "Media Managers": "M4 6h16M4 12h11M4 18h7M17 15l4 3-4 3z",
    "Media Servers": "M4 5h16v11H4zM8 20h8M10.5 8.5l4 2-4 2z", Metadata: "M4 4h8l8 8-8 8-8-8zM8 8h.01", Modules: "M12 3l8 4v10l-8 4-8-4V7zM4 7l8 4 8-4M12 11v10", Notify: "M6 17V11a6 6 0 0 1 12 0v6l2 1H4zM10 21h4",
    PDF: "M6 3h8l4 4v14H6zM9 12h6M9 16h6M14 3v4h4", Programs: "M4 5h16v14H4zM7 9l3 3-3 3M12 15h4", Scripts: "M8 7l-5 5 5 5M16 7l5 5-5 5M13.5 5l-3 14", System: "M4 4h16v6H4zM4 14h16v6H4zM8 7h.01M8 17h.01",
    Text: "M5 6V4h14v2M12 4v16M9 20h6", Video: "M3 6h12v12H3zM15 10l6-3v10l-6-3", Web: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18"}
Object.assign(GLYPHS, {Comics: GLYPHS.Books, "Saved scripts": GLYPHS.Scripts, Drop: GLYPHS.Source, Retired: GLYPHS.Archives})
function sort(known) {
    if (!known) return ""
    return known.source ? "source" : known.outcomes.length === 2 && known.outcomes[0] === "Yes" || known.id.startsWith("logic.") ? "check" : known.outcomes.length ? "" : "finish"
}
function glyph(known, group = known?.group) {
    const picture = consoleShell.icon("box", 16)
    picture.firstChild.setAttribute("d", known && known.id === "flow.complete" ? GLYPHS.Finish : GLYPHS[group] || GLYPHS.Modules)
    return el("span", {className: "glyph " + sort(known)}, picture)
}
// How well an element answers a search: its name counts most, then its group and id, then what its settings say. 0 is no match.
function score(known, query) {
    // In English and in the language on the page.
    known.names ??= [...new Set([known.label, consoleLanguage.text(known.label)])].join(" ").toLowerCase()
    known.said ??= known.settings.flatMap(field => [words(field.name), field.help || ""]).flatMap(text => [text, consoleLanguage.text(text)]).join(" ").toLowerCase()
    const name = known.names, rest = `${known.group} ${consoleLanguage.text(known.group)} ${known.id}`.toLowerCase()
    let total = known.group === "Drop" && state.doc.kind !== "drop" ? -.5 : 0
    for (const word of query) {
        const points = name.startsWith(word) ? 8 : name.includes(" " + word) ? 6 : name.includes(word) ? 4 : rest.includes(word) ? 3 : word.length > 2 && known.said.includes(word) ? 1 : 0
        if (!points) return 0
        total += points
    }
    return total
}
const asQuery = text => text.trim().toLowerCase().split(/\s+/).filter(Boolean)
const usable = () => [...state.elements.values()].filter(known => !known.retired)
const RECENT = "noctiflux.editor.recent"
function recent(add) {
    let list = []
    try { list = JSON.parse(localStorage.getItem(RECENT)) || []; if (add) { list = [add, ...list.filter(id => id !== add)].slice(0, 6); localStorage.setItem(RECENT, JSON.stringify(list)) } } catch { /* storage is off */ }
    return Array.isArray(list) ? list.filter(id => state.elements.has(id) && !state.elements.get(id).retired) : []
}
// What usually comes next, from the step it follows and the files the blueprint works on.
const FIRST = {process: ["video.input", "audio.input", "image.input", "book.input", "file.input", "folder.input", "web.input_url"], failure: ["flow.failure_input"], module: ["subflow.input"], drop: ["image.input", "video.input", "audio.input", "file.input"]}
const WORK = {"video.input": ["video.is_hevc", "video.resolution", "build.start", "video.fit_to_size", "subtitle.extract", "subtitle.download"], "audio.input": ["audio.codec_is", "audio.convert", "audio.to_mp3", "audio.normalize", "audio.tag"],
    "image.input": ["image.convert", "image.resize", "image.auto_crop", "image.remove_details", "image.set_photo_date"], "book.input": ["file.extension_is", "book.convert", "comic.convert", "comic.write_info"],
    "file.input": ["file.extension_is", "file.size_check", "file.name_matches", "file.rename", "pdf.make_searchable"], "folder.input": ["loop.folder", "folder.date_check", "folder.move"],
    "web.input_url": ["web.download", "web.links", "web.image_links"], "flow.failure_input": ["notify.discord", "notify.email", "notify.ntfy", "notify.telegram", "flow.fail_reason_matches"], "subflow.input": ["subflow.output_1", "file.extension_is"]}
const DELIVER = ["library.deliver", "file.replace_source", "file.move", "file.copy", "notify.desk"]
function nextFor(item, key) {
    const source = steps().find(isSource)?.element, known = kindOf(item)
    let list
    if (key === "!") list = ["notify.desk", "file.select", "log.write", "flow.fail"]
    else if (source === "flow.failure_input") list = WORK[source]
    else if (item.element.startsWith("build.") && item.element !== "build.run") list = ["build.video_encode_simple", "build.audio_convert", "build.scaler", "build.track_remover", "build.remux_to_mkv", "build.remux_to_mp4", "build.run"]
    else if (isSource(item) || sort(known) === "check") list = [...(WORK[source] || WORK["file.input"]), "library.deliver"]
    else if (["notify", "library"].includes(item.element.split(".")[0])) list = ["notify.desk", "jellyfin.refresh", "plex.refresh", "file.delete_source"]
    else list = [...DELIVER, ...(source === "video.input" ? ["file.size_changed", "jellyfin.refresh", "plex.refresh"] : [])]
    return [...new Set(list)].filter(id => id !== item.element && state.elements.has(id) && !state.elements.get(id).retired).slice(0, 7)
}

// ----- a list to choose from, with a search field. rows(query) gives [{label, small, group, icon, run}]
function chooser({anchor, x, y, label, placeholder, rows}) {
    const home = anchor?.ownerDocument || document, view = home.defaultView
    const field = el("input", {type: "search", placeholder, ariaLabel: label, autocomplete: "off", id: "chooserField"}), list = el("div", {id: "chooserList", className: "chooser-list"})
    const box = el("div", {className: "chooser", popover: "auto"}, el("div", {className: "chooser-title", textContent: label}), field, list)
    let found = [], at = 0
    field.setAttribute("role", "combobox"); field.setAttribute("aria-controls", "chooserList"); field.setAttribute("aria-expanded", "true")
    list.setAttribute("role", "listbox"); list.setAttribute("aria-label", label)
    const mark = next => {
        const options = list.querySelectorAll("[role=option]"); if (!options.length) return field.removeAttribute("aria-activedescendant")
        at = (next + options.length) % options.length
        options.forEach((row, index) => row.setAttribute("aria-selected", index === at))
        field.setAttribute("aria-activedescendant", options[at].id); options[at].scrollIntoView({block: "nearest"})
    }
    const close = () => box.hidePopover()
    const choose = row => { close(); row.run() }
    const draw = () => {
        found = rows(asQuery(field.value)).slice(0, 400)
        let group = null
        list.replaceChildren(...found.flatMap((row, index) => {
            const line = el("div", {id: "chooser" + index, className: "chooser-row" + (row.tone ? " " + row.tone : ""), onclick: () => choose(row), onpointermove: () => { if (at !== index) mark(index) }}, row.icon || null,
                own(el("span", {}, row.label), row.own), row.small ? el("small", {textContent: row.small}) : null)
            line.setAttribute("role", "option")
            const head = row.group && row.group !== group ? [el("div", {className: "chooser-group", textContent: row.group, role: "presentation"})] : []
            group = row.group
            return [...head, line]
        }), ...(found.length ? [] : [el("div", {className: "empty", textContent: "Nothing matches. Try another word."})]))
        list.scrollTop = 0; mark(0)
    }
    field.addEventListener("input", draw)
    box.addEventListener("keydown", event => {
        event.stopPropagation()
        const step = {ArrowDown: at + 1, ArrowUp: at - 1}[event.key]
        if (step !== undefined) { event.preventDefault(); mark(step) }
        else if (event.key === "Enter") { event.preventDefault(); if (found[at]) choose(found[at]) }
        else if (event.key === "Tab") { event.preventDefault(); close() }
    })
    const back = home.activeElement
    box.addEventListener("toggle", event => { if (event.newState === "closed") { const inside = box.contains(home.activeElement); box.remove(); if (inside && back?.isConnected) back.focus({preventScroll: true}) } })
    home.body.append(box); draw(); box.showPopover()
    const under = anchor?.getBoundingClientRect(), left = under ? under.left : x, top = under ? under.bottom + 4 : y
    box.style.left = Math.max(8, Math.min(left, view.innerWidth - box.offsetWidth - 8)) + "px"
    box.style.top = Math.max(8, top + box.offsetHeight > view.innerHeight - 8 ? Math.min(under ? under.top - 4 - box.offsetHeight : view.innerHeight - 8 - box.offsetHeight, view.innerHeight - 8 - box.offsetHeight) : top) + "px"
    field.focus()
}
const elementRow = (known, group, run) => ({label: known.label, small: group === known.group ? "" : known.group, group, icon: glyph(known), run})
// Asks what comes next. With `from` and `key` the new step follows that outcome; with `into` it goes between two steps.
function askStep({anchor, x, y, from, key, at, into}) {
    const before = from && step(from), led = before && !into && targetOf(before, key)
    const add = known => () => addStep(known.id, {at, from, key})
    const fits = known => before ? !known.source && (!into || known.outcomes.length > 0) : !(known.source && steps().some(isSource))
    chooser({anchor, x, y, label: into ? "Add a step in between" : before ? (key === "!" ? "If this step fails" : `What happens after "${outcomeText(before, key)}"?`) : "Add a step", placeholder: "Search, for example mp3, rename or email", rows: query => {
        const elements = usable().filter(fits)
        if (query.length) {
            const here = before && !into ? steps().filter(item => item.id !== from && !isSource(item) && query.every(word => `${title(item)} ${consoleLanguage.text(title(item))}`.toLowerCase().includes(word))) : []
            return [...elements.map(known => [score(known, query), known]).filter(([points]) => points).sort(([one], [two]) => two - one).map(([, known]) => ({...elementRow(known, "Elements", add(known)), small: known.group})),
                ...here.map(item => ({label: title(item), own: Boolean(item.title), group: "Steps already here", icon: glyph(kindOf(item)), run: () => route(from, key, item.id)}))]
        }
        const wanted = !before ? steps().some(isSource) ? recent() : FIRST[state.doc.kind] || FIRST.process : nextFor(before, key)
        const here = before && !into ? steps().filter(item => item.id !== from && !isSource(item) && item.id !== led) : []
        return [...(led ? [{label: "Remove this connection", group: "Now", icon: null, tone: "danger", small: `leads to ${title(step(led))}`, run: () => route(from, key, null)}] : []),
            ...wanted.map(id => state.elements.get(id)).filter(known => known && fits(known)).map(known => elementRow(known, "Suggested", add(known))),
            ...here.map(item => ({label: title(item), own: Boolean(item.title), group: "Go to a step already here", icon: glyph(kindOf(item)), run: () => route(from, key, item.id)})),
            ...elements.map(known => elementRow(known, known.group, add(known)))]
    }})
}

// ----- palette
function paletteItem(known, small) {
    const row = el("button", {type: "button", className: "item", draggable: true, title: `${known.id}\nClick to add it, or drag it onto the canvas or onto a line`, onclick: () => addFromList(known.id)},
        glyph(known), el("span", {}, el("div", {textContent: known.label}), small ? el("small", {textContent: small}) : null))
    row.dataset.element = known.id
    row.addEventListener("dragstart", event => { event.dataTransfer.setData("text/plain", known.id); event.dataTransfer.effectAllowed = "copy" })
    return row
}
function drawPalette() {
    const query = asQuery($("search").value)
    if (query.length) {
        const found = usable().map(known => [score(known, query), known]).filter(([points]) => points).sort(([one], [two]) => two - one)
        $("groups").replaceChildren(...found.map(([, known]) => paletteItem(known, known.group)), ...(found.length ? [] : [el("div", {className: "empty", textContent: "No element matches. Try another word, such as the kind of file."})]))
        return
    }
    const groups = new Map()
    for (const known of usable()) { if (!groups.has(known.group)) groups.set(known.group, []); groups.get(known.group).push(known) }
    // Sources stand in several groups; together on top they show where to begin.
    const sources = steps().some(isSource) ? [] : usable().filter(known => known.source && (FIRST[state.doc.kind] || FIRST.process).includes(known.id)), last = recent().map(id => state.elements.get(id)).filter(known => !known.source)
    const all = [["Start with", sources], ["Used lately", last], ...groups].filter(([, items]) => items.length)
    const opened = drawPalette.opened || (drawPalette.opened = new Set(["Start with", "Used lately"]))
    $("groups").replaceChildren(...all.map(([name, items]) => {
        const open = opened.has(name)
        const head = el("button", {type: "button", className: "head", onclick: () => { open ? opened.delete(name) : opened.add(name); drawPalette(); [...$("groups").querySelectorAll(".head")].find(other => other.dataset.group === name)?.focus() }},
            name === "Start with" || name === "Used lately" ? null : glyph(null, name), el("span", {textContent: name}), el("small", {textContent: items.length}))
        head.dataset.group = name; head.setAttribute("aria-expanded", open)
        return el("div", {className: "group"}, head, ...(open ? items.map(known => paletteItem(known, name === "Used lately" ? known.group : "")) : []))
    }))
}

// ----- canvas
// One line under a step's name that says how it is set up: the settings that differ from how the element comes.
function summaryOf(item) {
    const known = kindOf(item), settings = item.settings || {}, parts = []
    for (const field of known?.settings || []) {
        const value = settings[field.name]
        if (isEmpty(value) || value === false || field.input === 5 || !shown(field, settings) || field.kind === "reference" || field.kind === "references" || item.element === "logic.matches") continue
        const option = field.options?.find(option => option.value === value)
        if (JSON.stringify(value) === JSON.stringify(known.defaults[field.name]) && !(option && field.input === 3 && !parts.length)) continue
        if (field.kind === "date_rule") { parts.push(dateText(value)); continue }
        parts.push(option ? option.label ?? String(option.value) : value === true ? words(field.name) : Array.isArray(value) ? typeof value[0] === "object" ? `${value.length} ${value.length === 1 ? "line" : "lines"}` : value.join(", ")
            : typeof value === "object" ? "Value" in value ? `${value.Value} ${value.Percentage ? "%" : unitName(field.unit)}` : words(field.name) : field.kind === "text" ? String(value).split("\n")[0] : `${words(field.name)} ${value}`)
        if (parts.length === 2) break
    }
    return parts.join(" · ")
}
function subline(item) {
    const known = kindOf(item)
    return !known ? item.element.replace(/^(module|script):.*/, "Saved $1") : item.title ? known.label : known.group
}
function drawStep(item) {
    const known = kindOf(item), source = isSource(item), node = el("div", {className: "node " + sort(known) + (state.picked.has(item.id) ? " selected" : "")})
    node.dataset.id = item.id; node.style.left = item.at[0] + "px"; node.style.top = item.at[1] + "px"
    node.tabIndex = 0; node.setAttribute("role", "group"); node.setAttribute("aria-label", `Step ${title(item)}`)
    if (!source) node.append(el("span", {className: "in"}))
    const summary = summaryOf(item), more = el("button", {type: "button", className: "node-more", textContent: "⋯", title: "What you can do with this step", ariaLabel: `Actions for ${title(item)}`})
    node.append(el("header", {}, glyph(known), el("div", {}, own(el("b", {textContent: title(item), title: title(item)}), Boolean(item.title)), el("small", {textContent: subline(item)})), el("span", {className: "badge", textContent: "!", hidden: true}), more))
    if (summary) node.append(own(el("div", {className: "gist", textContent: summary, title: summary})))
    const row = (key, text, look) => {
        const to = targetOf(item, key), dot = el("button", {type: "button", className: "dot" + (to ? " led" : ""), title: to ? `Leads to ${title(step(to) || item)}. Click to change it, or drag to another step.` : "Click to add the next step, or drag to a step",
            ariaLabel: to ? `${text}: leads to ${title(step(to) || item)}` : `${text}: add the next step`})
        dot.dataset.key = key
        return el("div", {className: "out " + look}, el("span", {textContent: text}), dot)
    }
    outcomes(item).forEach((name, position) => node.append(row(name, outcomeText(item, name), tone(position))))
    if (known?.outcomes.length || outcomes(item).length || !known) node.append(row("!", "On error", "err"))
    else if (item.on_error) node.append(row("!", "On error", "err"))
    return node
}
function drawCanvas() {
    const surface = $("surface"), active = document.activeElement?.closest?.("#surface .node[data-id]"), focus = active && [active.dataset.id, document.activeElement.dataset.key]
    surface.querySelectorAll(".node").forEach(node => node.remove())
    steps().forEach((item, index) => { if (!item.at) item.at = [96 + (index % 5) * COLUMN, 72 + Math.floor(index / 5) * 168] })
    surface.append(...steps().map(drawStep))
    if (focus) { const node = nodeOf(focus[0]); (focus[1] && node?.querySelector(`[data-key="${CSS.escape(focus[1])}"]`) || node)?.focus({preventScroll: true}) }
    sizeSurface(); drawWires(); drawStart(); showProblems()
}
let drawTimer
function drawSoon() { clearTimeout(drawTimer); drawTimer = setTimeout(drawView, 200) }
const nodeOf = id => $("surface").querySelector(`.node[data-id="${CSS.escape(id)}"]`)
function sizeSurface() {
    const stage = $("stage"), surface = $("surface"), zoom = state.zoom
    const right = Math.max(0, ...steps().map(item => item.at[0])) + 900, low = Math.max(0, ...steps().map(item => item.at[1])) + 700
    const width = Math.max(stage.clientWidth, right * zoom), height = Math.max(stage.clientHeight, low * zoom)
    $("sizer").style.width = width + "px"; $("sizer").style.height = height + "px"
    surface.style.width = width / zoom + "px"; surface.style.height = height / zoom + "px"; surface.style.transform = `scale(${zoom})`
}
const canvasPoint = event => { const box = $("surface").getBoundingClientRect(); return [(event.clientX - box.left) / state.zoom, (event.clientY - box.top) / state.zoom] }
const svg = (tag, props) => { const shape = document.createElementNS("http://www.w3.org/2000/svg", tag); for (const [key, value] of Object.entries(props)) shape.setAttribute(key, value); return shape }
// The curve between two points, and its middle. A line that goes back crosses at the height `low`.
function curve([x1, y1], [x2, y2], low) {
    if (x2 >= x1 - 24) { const bend = Math.max(36, Math.min(200, Math.abs(x2 - x1) / 2)); return [`M${x1},${y1} C${x1 + bend},${y1} ${x2 - bend},${y2} ${x2},${y2}`, [(x1 + x2) / 2, (y1 + y2) / 2]] }
    const middle = [(x1 + x2) / 2, low]
    return [`M${x1},${y1} C${x1 + 80},${y1} ${x1 + 80},${middle[1]} ${middle[0]},${middle[1]} S${x2 - 80},${y2} ${x2},${y2}`, middle]
}
// Where a line that goes back crosses: between the two steps when one is under the other, and otherwise under both.
function under(one, two) {
    const [a, b] = [one, two].map(node => [node.offsetTop, node.offsetTop + node.offsetHeight])
    return b[0] - a[1] > 24 ? (a[1] + b[0]) / 2 : a[0] - b[1] > 24 ? (b[1] + a[0]) / 2 : Math.max(a[1], b[1]) + 36
}
function dotPlace(dot) { const a = dot.getBoundingClientRect(), b = $("surface").getBoundingClientRect(); return [(a.left - b.left + a.width / 2) / state.zoom, (a.top - b.top + a.height / 2) / state.zoom] }
const middles = new Map()
const wireId = (from, key) => from + "|" + key
function drawWires() {
    const surface = $("surface"), lines = [], nodes = new Map([...surface.querySelectorAll(".node[data-id]")].map(node => [node.dataset.id, node]))
    middles.clear()
    for (const [id, node] of nodes) {
        const item = step(id)
        for (const dot of node.querySelectorAll(".dot")) {
            const key = dot.dataset.key, target = targetOf(item, key), other = target && nodes.get(target)
            if (!other) continue
            const [d, middle] = curve(dotPlace(dot), [other.offsetLeft, other.offsetTop + 26], under(node, other))
            const chosen = state.wire && state.wire.from === id && state.wire.key === key
            const group = svg("g", {class: "wire " + (key === "!" ? "err" : tone(outcomes(item).indexOf(key))) + (chosen ? " selected" : "")})
            group.dataset.from = id; group.dataset.key = key
            group.append(svg("path", {class: "line", d}), svg("path", {class: "hit", d}))
            middles.set(wireId(id, key), middle); lines.push(group)
        }
    }
    $("wires").replaceChildren(...lines)
    if (state.wire && !middles.has(wireId(state.wire.from, state.wire.key))) state.wire = null
    wireTools(state.wire)
}
// Two buttons in the middle of a line: add a step there, or take the line away.
let toolWire = null, toolTimer
function wireTools(wire) {
    clearTimeout(toolTimer); toolWire = wire
    const box = $("wireTools"), middle = wire && middles.get(wireId(wire.from, wire.key))
    box.hidden = !middle
    if (middle) { box.style.left = middle[0] + "px"; box.style.top = middle[1] + "px" }
}
const hideTools = () => { clearTimeout(toolTimer); toolTimer = setTimeout(() => wireTools(state.wire), 250) }

// ----- zoom and moving around
function setZoom(next, x, y) {
    const stage = $("stage"), box = stage.getBoundingClientRect(), before = state.zoom
    const px = (x ?? box.left + box.width / 2) - box.left, py = (y ?? box.top + box.height / 2) - box.top
    const left = (stage.scrollLeft + px) / before, top = (stage.scrollTop + py) / before
    state.zoom = Math.min(2, Math.max(.25, next)); sizeSurface()
    stage.scrollTo({left: left * state.zoom - px, top: top * state.zoom - py, behavior: "instant"})
    $("zoomLevel").textContent = Math.round(state.zoom * 100) + "%"
}
function fit(least = .25) {
    const nodes = [...$("surface").querySelectorAll(".node[data-id]")], stage = $("stage")
    if (!nodes.length) { setZoom(1); stage.scrollTo({left: 0, top: 0, behavior: "instant"}); return }
    const left = Math.min(...nodes.map(node => node.offsetLeft)), top = Math.min(...nodes.map(node => node.offsetTop))
    const right = Math.max(...nodes.map(node => node.offsetLeft + node.offsetWidth)), low = Math.max(...nodes.map(node => node.offsetTop + node.offsetHeight)), edge = 40
    setZoom(Math.max(least, Math.min(1, (stage.clientWidth - 2 * edge) / (right - left), (stage.clientHeight - 2 * edge - 40) / (low - top))))
    stage.scrollTo({left: left * state.zoom - edge, top: top * state.zoom - edge, behavior: "instant"})
}
function bringIntoView(id) {
    const node = state.view === "canvas" && nodeOf(id), stage = $("stage"); if (!node) return
    const box = node.getBoundingClientRect(), frame = stage.getBoundingClientRect(), edge = 48
    const over = (low, high, from, to) => low < from + edge ? low - from - edge : high > to - edge ? high - to + edge : 0
    stage.scrollBy({left: over(box.left, box.right + 80, frame.left, frame.right), top: over(box.top, box.bottom + 40, frame.top, frame.bottom), behavior: "smooth"})
}
// Holding something near the edge of the canvas moves the canvas along.
function edgeScroll(event) {
    const stage = $("stage"), box = stage.getBoundingClientRect(), near = 28
    stage.scrollBy({left: event.clientX > box.right - near ? 14 : event.clientX < box.left + near ? -14 : 0, top: event.clientY > box.bottom - near ? 14 : event.clientY < box.top + near ? -14 : 0, behavior: "instant"})
}
// Follows the pointer until it is let go. `stop` hears whether it was let go or taken away.
function follow(event, move, stop) {
    const id = event.pointerId, moved = next => { if (next.pointerId === id) move(next) }
    const end = last => { if (last.pointerId !== id) return; removeEventListener("pointermove", moved); removeEventListener("pointerup", end); removeEventListener("pointercancel", end); stop(last, last.type === "pointerup") }
    addEventListener("pointermove", moved); addEventListener("pointerup", end); addEventListener("pointercancel", end)
}
const wireAt = (x, y) => document.elementsFromPoint(x, y).map(found => found.closest?.(".wire")).find(Boolean)
const far = (one, two) => Math.abs(one.clientX - two.clientX) + Math.abs(one.clientY - two.clientY) > 5

// A list opened while a button of the mouse is still down would be closed again by letting it go.
const afterPress = (event, run) => event.type === "contextmenu" && event.buttons ? addEventListener("pointerup", () => setTimeout(run), {once: true}) : setTimeout(run)
function dragLine(event, node, key) {
    const item = step(node.dataset.id), start = dotPlace(event.target), line = svg("path", {class: "drawing"}); let over = null, moved = false
    $("wires").append(line); document.body.classList.add("linking")
    follow(event, now => {
        if (!moved && !far(event, now)) return
        moved = true; edgeScroll(now)
        const next = document.elementFromPoint(now.clientX, now.clientY)?.closest(".node[data-id]")
        over?.classList.remove("target")
        over = next && next !== node && !isSource(step(next.dataset.id)) ? next : null
        over?.classList.add("target")
        line.setAttribute("d", curve(start, over ? [over.offsetLeft, over.offsetTop + 26] : canvasPoint(now), over ? under(node, over) : (start[1] + canvasPoint(now)[1]) / 2)[0])
    }, (last, done) => {
        line.remove(); document.body.classList.remove("linking"); over?.classList.remove("target")
        if (!done) return
        if (over) return route(item.id, key, over.dataset.id)
        const place = {x: last.clientX, y: last.clientY}, inside = document.elementFromPoint(place.x, place.y)?.closest("#stage")
        if (!moved) afterPress(last, () => askStep({...place, from: item.id, key}))
        else if (inside && !document.elementFromPoint(place.x, place.y).closest(".node")) { const [x, y] = canvasPoint(last); afterPress(last, () => askStep({...place, from: item.id, key, at: [x, y - 26]})) }
    })
}
function dragSteps(event, node) {
    const item = step(node.dataset.id), add = event.shiftKey || event.ctrlKey || event.metaKey
    if (add) { const next = new Set(state.picked); next.has(item.id) ? next.delete(item.id) : next.add(item.id); state.wire = null; pick([...next]); render(); return }
    const group = state.picked.has(item.id) ? pickedSteps() : [item], begin = canvasPoint(event), places = group.map(one => [...one.at]); let moved = false, over = null
    const alone = group.length === 1 && !isSource(item) && outcomes(item).length && !Object.keys(item.routes || {}).length && !steps().some(other => [...Object.values(other.routes || {}), other.on_error].includes(item.id))
    follow(event, now => {
        if (!moved && !far(event, now)) return
        moved = true; edgeScroll(now)
        const [x, y] = canvasPoint(now), dx = Math.max(x - begin[0], -Math.min(...places.map(place => place[0]))), dy = Math.max(y - begin[1], -Math.min(...places.map(place => place[1])))
        group.forEach((one, index) => { one.at = snapped([places[index][0] + dx, places[index][1] + dy]); const card = nodeOf(one.id); card.style.left = one.at[0] + "px"; card.style.top = one.at[1] + "px"; card.classList.add("moving") })
        sizeSurface(); drawWires()
        over = alone ? wireAt(now.clientX, now.clientY) : null
        over?.classList.add("target")
    }, (last, done) => {
        if (!done) { group.forEach((one, index) => one.at = places[index]); return render() }
        if (moved && over) {
            const {from, key} = over.dataset, after = targetOf(step(from), key)
            link(step(from), key, item.id); link(item, outcomes(item)[0], after)
            say(`Put ${title(item)} between ${title(step(from))} and ${title(step(after))}`)
        }
        if (moved) touch()
        state.wire = null; if (!moved || group.length === 1) pick([item.id]); render()
    })
}
function dragEmpty(event) {
    const stage = $("stage")
    if (event.shiftKey) {
        const [x, y] = canvasPoint(event), frame = el("div", {id: "frame"}), had = [...state.picked]; $("surface").append(frame)
        follow(event, now => {
            const [x2, y2] = canvasPoint(now), box = [Math.min(x, x2), Math.min(y, y2), Math.abs(x2 - x), Math.abs(y2 - y)]
            Object.assign(frame.style, {left: box[0] + "px", top: box[1] + "px", width: box[2] + "px", height: box[3] + "px"})
            const inside = [...$("surface").querySelectorAll(".node[data-id]")].filter(node => node.offsetLeft < box[0] + box[2] && node.offsetLeft + node.offsetWidth > box[0] && node.offsetTop < box[1] + box[3] && node.offsetTop + node.offsetHeight > box[1]).map(node => node.dataset.id)
            state.picked = new Set([...had, ...inside]); for (const node of $("surface").querySelectorAll(".node[data-id]")) node.classList.toggle("selected", state.picked.has(node.dataset.id))
        }, () => { frame.remove(); pick([...state.picked]); render() })
        return
    }
    // A finger moves the canvas by itself.
    if (event.pointerType === "touch") return follow(event, () => {}, (last, done) => { if (done && !far(event, last)) { state.wire = null; select(null) } })
    const left = stage.scrollLeft, top = stage.scrollTop; let moved = false
    follow(event, now => { if (!moved && !far(event, now)) return; moved = true; stage.classList.add("panning"); stage.scrollTo({left: left + event.clientX - now.clientX, top: top + event.clientY - now.clientY, behavior: "instant"}) },
        () => { stage.classList.remove("panning"); if (!moved && (state.picked.size || state.wire)) { state.wire = null; select(null) } })
}
let menuSpot
function menuAt(x, y, label, entries) {
    menuSpot ??= document.body.appendChild(el("span", {id: "menuSpot", tabIndex: -1}))
    menuSpot.style.left = x + "px"; menuSpot.style.top = y + "px"
    panelBoards.menu(menuSpot, label, entries)
}
function stepMenu(id, x, y) {
    if (!state.picked.has(id)) select(id)
    const item = step(id), many = state.picked.size > 1, key = openOutcome(item)
    menuAt(x, y, "Step", [...(many ? [] : [{text: "Add a step after this", off: !outcomes(item).length, run: () => askStep({anchor: nodeOf(id), from: id, key: key || outcomes(item)[0]})}, {text: "Rename", run: () => { select(id); $("stepTitle").focus(); $("stepTitle").select() }}, null]),
        {text: many ? `Duplicate ${state.picked.size} steps` : "Duplicate", run: duplicate}, {text: "Copy", run: copySteps}, ...(state.copied.length ? [{text: "Paste", run: () => paste()}] : []), null,
        {text: many ? `Remove ${state.picked.size} steps` : "Remove", run: () => removeSteps(state.picked)}])
}
function canvasEvents() {
    const surface = $("surface"), stage = $("stage"), tools = $("wireTools")
    let hoverWire = null
    const unmark = () => { hoverWire?.classList.remove("target"); hoverWire = null; stage.classList.remove("dropping") }
    stage.addEventListener("dragover", event => {
        if (state.view !== "canvas") return
        event.preventDefault(); const wire = wireAt(event.clientX, event.clientY)
        if (wire !== hoverWire) { unmark(); hoverWire = wire; wire?.classList.add("target") }
        stage.classList.add("dropping")
    })
    stage.addEventListener("dragleave", event => { if (!stage.contains(event.relatedTarget)) unmark() })
    stage.addEventListener("drop", event => {
        if (state.view !== "canvas") return
        event.preventDefault(); const id = event.dataTransfer.getData("text/plain"), known = state.elements.get(id), wire = hoverWire?.dataset; unmark()
        if (!known) return
        const [x, y] = canvasPoint(event)
        if (wire && !known.source && known.outcomes.length) addStep(id, {from: wire.from, key: wire.key}); else addStep(id, {at: [x - WIDE / 2, y - 26]})
    })
    surface.addEventListener("pointerdown", event => {
        if (event.target.closest("#wireTools,.node-more")) return
        if (event.button === 1) { event.preventDefault(); return dragEmpty(event) }
        if (event.button !== 0) return
        const node = event.target.closest(".node[data-id]"), wire = event.target.closest(".wire")
        if (event.target.matches(".dot")) { event.preventDefault(); return dragLine(event, node, event.target.dataset.key) }
        if (node) return dragSteps(event, node)
        if (wire) { pick([]); state.wire = {from: wire.dataset.from, key: wire.dataset.key}; return render() }
        dragEmpty(event)
    })
    surface.addEventListener("click", event => {
        // Enter or Space on a dot; the pointer is handled above.
        if (event.target.matches(".dot") && event.detail === 0) askStep({anchor: event.target, from: event.target.closest(".node").dataset.id, key: event.target.dataset.key})
        if (event.target.matches(".node-more")) { const box = event.target.getBoundingClientRect(); stepMenu(event.target.closest(".node").dataset.id, box.right, box.bottom) }
    })
    surface.addEventListener("dblclick", event => {
        if (event.target.closest("#wireTools,.dot,.node-more,.wire")) return
        const node = event.target.closest(".node[data-id]")
        if (node) { select(node.dataset.id); focusSettings(); return }
        const [x, y] = canvasPoint(event); askStep({x: event.clientX, y: event.clientY, at: [x - 20, y - 26]})
    })
    surface.addEventListener("contextmenu", event => {
        event.preventDefault()
        const node = event.target.closest(".node[data-id]"), box = node?.getBoundingClientRect()
        // The keyboard's menu key gives no useful place of its own.
        const x = event.clientX || box?.right || 0, y = event.clientY || box?.top || 0, at = canvasPoint(event)
        if (node) return afterPress(event, () => stepMenu(node.dataset.id, x, y))
        afterPress(event, () => menuAt(x, y, "Canvas", [{text: "Add a step here", run: () => askStep({x, y, at})}, {text: "Paste", off: !state.copied.length, run: () => paste(at)}, null,
            {text: "Select all", off: !steps().length, run: pickAll}, {text: "Tidy", off: !steps().length, run: tidy}, {text: "Show everything", off: !steps().length, run: () => fit()}]))
    })
    $("wires").addEventListener("pointerover", event => { const wire = event.target.closest(".wire"); if (wire && !document.body.classList.contains("linking")) wireTools(wire.dataset) })
    $("wires").addEventListener("pointerout", hideTools)
    tools.addEventListener("pointerenter", () => clearTimeout(toolTimer)); tools.addEventListener("pointerleave", hideTools)
    $("wireAdd").addEventListener("click", event => { const wire = toolWire; if (wire) askStep({anchor: event.currentTarget, from: wire.from, key: wire.key, into: true}) })
    $("wireCut").addEventListener("click", () => { if (toolWire) { route(toolWire.from, toolWire.key, null); say("Removed the connection") } })
    stage.addEventListener("wheel", event => {
        if (state.view !== "canvas" || !(event.ctrlKey || event.metaKey)) return
        event.preventDefault(); setZoom(state.zoom * Math.exp(-Math.max(-60, Math.min(60, event.deltaY)) / 240), event.clientX, event.clientY)
    }, {passive: false})
    new ResizeObserver(() => { if (state.doc && state.view === "canvas") sizeSurface() }).observe(stage)
}
const pickAll = () => { pick(steps().map(item => item.id)); render() }

// ----- an empty blueprint: choose what it works on, or start from a copy
const STARTS = {"video.input": ["Videos", "Movies, series and clips"], "audio.input": ["Music and audio", "Songs, podcasts and audiobooks"], "image.input": ["Pictures", "Photos and other images"], "book.input": ["Books and comics", "EPUB, CBZ and others"],
    "file.input": ["Any file", "Documents or a mix of files"], "folder.input": ["Whole folders", "One job for each folder"], "web.input_url": ["A web address", "Something to download"], "flow.failure_input": ["A failed job", "Runs when another blueprint fails"], "subflow.input": ["The start of a module", "Steps that other blueprints reuse"]}
function drawStart() {
    const box = $("start"), empty = state.view === "canvas" && !steps().length
    box.hidden = !empty; $("zoomBar").hidden = empty || state.view !== "canvas"; if (!empty) return
    const cards = (FIRST[state.doc.kind] || FIRST.process).map(id => state.elements.get(id)).filter(Boolean).map(known => el("button", {type: "button", className: "start-card", onclick: () => { addStep(known.id); nodeOf(state.selected)?.querySelector(".dot")?.focus({preventScroll: true}) }},
        glyph(known), el("span", {}, el("strong", {textContent: STARTS[known.id]?.[0] || known.label}), el("small", {textContent: STARTS[known.id]?.[1] || known.group}))))
    const same = state.list.filter(item => item.kind === state.doc.kind && item.steps)
    const copies = same.length ? [el("h3", {textContent: "Or start from a copy"}), el("div", {className: "start-copies"}, ...same.slice(0, 8).map(item => own(el("button", {type: "button", textContent: item.name, title: item.summary || "", onclick: () => copyOf(item.id)}))),
        same.length > 8 ? el("button", {type: "button", className: "quiet", textContent: `All ${same.length}…`, onclick: event => chooser({anchor: event.currentTarget, label: "Start from a copy", placeholder: "Search blueprints", rows: query => same
            .filter(item => query.every(word => `${item.name} ${item.summary || ""}`.toLowerCase().includes(word))).map(item => ({label: item.name, own: true, small: `${item.steps} steps`, run: () => copyOf(item.id)}))})}) : null)] : []
    box.replaceChildren(el("div", {}, el("h3", {textContent: "What should this blueprint work on?"}), el("p", {textContent: "Choose one to place the first step. Then press the dot beside an outcome to say what happens next."}), el("div", {className: "start-cards"}, ...cards), ...copies))
}
async function copyOf(id) {
    try {
        const doc = await call("GET", "/blueprints/" + encodeURIComponent(id))
        for (const key of ["id", "revision", "created", "modified", "default", "locked"]) delete doc[key]
        doc.steps = clones(doc.steps || []); doc.name = `${doc.name} copy`; doc.enabled = false
        if (state.dirty && steps().length && !leave()) return
        show(doc); state.dirty = true; status("A copy, not saved yet", "warn"); $("name").focus(); $("name").select()
    } catch (error) { status(error.message, "bad") }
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
    for (const [level, items] of columns) { let y = 96; for (const item of items) { item.at = [96 + level * COLUMN, y]; y += tall(item) + 40 } }
    touch(); render(); fit(.6)
}

// ----- outline
const addButton = (item, key) => { const button = el("button", {type: "button", className: "small", textContent: "+ Add a step", onclick: () => askStep({anchor: button, from: item.id, key})}); return button }
function drawOutline() {
    const seen = new Set()
    const line = (item, lead) => {
        const row = el("div", {className: "row" + (state.picked.has(item.id) ? " selected" : ""), onclick: () => select(item.id)}, lead,
            glyph(kindOf(item)), own(el("strong", {textContent: title(item)}), Boolean(item.title)), el("span", {className: "note", textContent: [subline(item), summaryOf(item)].filter(Boolean).join(" · ")}))
        return row
    }
    const branch = (id, lead) => {
        const item = step(id); if (!item) return el("div")
        if (seen.has(id)) return el("div", {className: "row", onclick: () => select(id)}, lead, el("span", {textContent: "↩ back to"}), own(el("strong", {textContent: title(item)}), Boolean(item.title)))
        seen.add(id)
        const kids = el("div", {className: "branch"})
        outcomes(item).forEach((name, position) => {
            const target = (item.routes || {})[name], tag = el("span", {className: "tag " + tone(position), textContent: outcomeText(item, name)})
            kids.append(target ? branch(target, tag) : el("div", {className: "row still"}, tag, el("span", {textContent: "ends here"}), addButton(item, name)))
        })
        if (item.on_error) kids.append(branch(item.on_error, el("span", {className: "tag err", textContent: "On error"})))
        return el("div", {}, line(item, lead), kids)
    }
    const parts = steps().filter(isSource).map(item => branch(item.id, null))
    const loose = steps().filter(item => !seen.has(item.id))
    if (loose.length) { parts.push(el("h2", {textContent: "Not connected"})); for (const item of loose) if (!seen.has(item.id)) parts.push(branch(item.id, null)) }
    $("outline").replaceChildren(...(parts.length ? parts : [el("div", {className: "empty", textContent: "Nothing here yet. Choose what the blueprint works on in the Canvas view, or add a source from the list of elements."})]))
}

// ----- rules
function picker(item, key, current) {
    const choice = el("select", {ariaLabel: `Where ${key === "!" ? "an error" : outcomeText(item, key)} leads`, onchange: () => {
        if (choice.value !== "+") return route(item.id, key, choice.value || null)
        choice.value = current || ""; askStep({anchor: choice, from: item.id, key})
    }}, el("option", {value: "", textContent: key === "!" ? "stop with a failure" : "finish"}), el("option", {value: "+", textContent: "+ add a new step…"}))
    for (const other of steps()) if (other.id !== item.id && !isSource(other)) choice.append(own(el("option", {value: other.id, textContent: title(other), selected: other.id === current}), Boolean(other.title)))
    return choice
}
function drawRules() {
    const rows = []
    for (const item of steps()) {
        const names = outcomes(item), name = () => own(el("strong", {textContent: title(item), style: "cursor:pointer", onclick: () => select(item.id)}), Boolean(item.title))
        names.forEach((label, position) => rows.push(el("div", {className: "rule"}, el("span", {textContent: isSource(item) && names.length === 1 ? "When a file arrives at" : "When"}), name(),
            ...(isSource(item) && names.length === 1 ? [] : [el("span", {textContent: "gives"}), el("span", {className: "tag " + tone(position), textContent: outcomeText(item, label)})]),
            el("span", {textContent: "go to"}), picker(item, label, (item.routes || {})[label]))))
        if (item.on_error) rows.push(el("div", {className: "rule"}, el("span", {textContent: "If"}), name(), el("span", {className: "tag err", textContent: "fails"}), el("span", {textContent: "then"}), picker(item, "!", item.on_error)))
    }
    $("rules").replaceChildren(...(rows.length ? rows : [el("div", {className: "empty", textContent: "Rules appear once the blueprint has steps."})]))
}

// ----- the settings side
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
        kinds.forEach(([value, label]) => kind.append(el("option", {value, textContent: label, selected: value === current})))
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
function outcomeTag(item, name, position) { const tag = el("span", {className: "tag " + tone(position), textContent: outcomeText(item, name)}); tag.dataset.outcome = name; return tag }
function drawInspector() {
    const side = $("inspector"), item = state.selected && step(state.selected)
    if (state.picked.size > 1) return side.replaceChildren(el("h3", {textContent: `${state.picked.size} steps selected`}), el("p", {className: "note", textContent: "Drag one of them to move them all."}),
        el("div", {className: "step-end"}, el("button", {textContent: "Duplicate", onclick: duplicate}), el("button", {textContent: "Copy", onclick: copySteps}), el("button", {className: "danger", textContent: "Remove", onclick: () => removeSteps(state.picked)})))
    if (!item) {
        const doc = state.doc
        side.replaceChildren(own(el("h3", {textContent: doc.name || "New blueprint"}), Boolean(doc.name)), el("div", {className: "note", textContent: !doc.id ? "Not saved yet" : steps().length === 1 ? `1 step · revision ${doc.revision ?? 1}` : `${steps().length} steps · revision ${doc.revision ?? 1}`}),
            el("label", {className: "field"}, el("span", {textContent: "Summary"}), el("textarea", {value: doc.summary || "", rows: 3, style: "font-family:var(--sans)",
                oninput: event => { if (event.target.value) doc.summary = event.target.value; else delete doc.summary; touch() }})),
            el("label", {className: "field"}, el("span", {textContent: "Tags"}), el("input", {type: "text", value: (doc.tags || []).join(", "), placeholder: "Comma separated",
                oninput: event => { const tags = event.target.value.split(",").map(tag => tag.trim()).filter(Boolean); if (tags.length) doc.tags = tags; else delete doc.tags; touch() }})),
            ...(doc.kind === "drop" ? inputsPanel(doc, true) : []), ...inputsPanel(doc, false),
            el("h2", {textContent: "How it works"}),
            el("p", {style: "color:var(--muted)", textContent: "Every step ends in an outcome, such as Yes or No, and each outcome leads to the next step. Press the dot beside an outcome to add what comes next, or drag it to a step. Select a step to change its settings."}),
            el("button", {textContent: "Keyboard shortcuts", onclick: shortcuts}))
        return
    }
    const known = kindOf(item), name = el("input", {id: "stepTitle", type: "text", value: item.title || "", placeholder: known ? known.label : "", oninput: event => { if (event.target.value) item.title = event.target.value; else delete item.title; touch(); drawSoon() }})
    const routes = outcomes(item).map((outcome, position) => el("div", {className: "route"}, outcomeTag(item, outcome, position), picker(item, outcome, (item.routes || {})[outcome])))
    if (outcomes(item).length || item.on_error) routes.push(el("div", {className: "route"}, el("span", {className: "tag err", textContent: "On error"}), picker(item, "!", item.on_error)))
    side.replaceChildren(
        el("div", {className: "step-head"}, glyph(known), el("div", {}, el("h3", {textContent: known ? known.label : title(item)}), el("div", {className: "note", title: item.element, textContent: known ? known.group : `Unknown element ${item.element}`}))),
        el("label", {className: "field"}, el("span", {textContent: "Name on the canvas"}), name),
        el("h2", {textContent: "Settings"}), el("div", {id: "fields"}),
        el("h2", {textContent: "What happens next"}), ...(routes.length ? routes : [el("div", {className: "note", textContent: "The blueprint ends here."})]),
        el("div", {className: "step-end"}, el("button", {textContent: "Duplicate", onclick: duplicate}), el("button", {className: "danger", textContent: "Remove step", onclick: () => removeSteps([item.id])})))
    drawFields(item)
}

// ----- frame
function pick(ids) { state.picked = new Set(ids); state.selected = state.picked.size === 1 ? ids[0] : null }
function select(id, reveal) {
    pick(id ? [id] : []); if (id) state.wire = null; render()
    if (reveal && id) bringIntoView(id)
}
function drawView() {
    clearTimeout(drawTimer)
    if (state.selected) for (const tag of $("inspector").querySelectorAll("[data-outcome]")) tag.textContent = outcomeText(step(state.selected), tag.dataset.outcome)
    if (state.view === "canvas") drawCanvas(); else { if (state.view === "outline") drawOutline(); else drawRules(); drawStart(); showProblems() }
}
function render() {
    const doc = state.doc
    if (document.activeElement !== $("name")) $("name").value = doc.name
    $("kind").value = doc.kind || "process"; $("enabled").checked = Boolean(doc.enabled)
    $("count").textContent = `${steps().length} step${steps().length === 1 ? "" : "s"}`
    for (const tab of $("tabs").querySelectorAll("[data-view]")) tab.setAttribute("aria-selected", tab.dataset.view === state.view)
    $("sizer").hidden = $("zoomBar").hidden = state.view !== "canvas"; $("stage").classList.toggle("canvas", state.view === "canvas"); $("outline").hidden = state.view !== "outline"; $("rules").hidden = state.view !== "rules"
    drawView()
    drawInspector()
    if (drawPalette.sourced !== steps().some(isSource)) { drawPalette.sourced = steps().some(isSource); drawPalette() }
}
// `kept` is what stays when the document shown is the one just saved: what is picked and what can be undone.
function show(doc, kept) {
    state.doc = doc; doc.steps = doc.steps || []; pick((kept?.picked || []).filter(step)); state.wire = null; state.dirty = false; state.problems = new Map()
    state.past = kept?.past || []; state.future = kept?.future || []; state.latest = JSON.stringify(doc); $("undo").disabled = !state.past.length; $("redo").disabled = !state.future.length
    $("checks").replaceChildren(); history.replaceState(null, "", doc.id ? "#" + doc.id : "#")
    status(doc.id ? `Saved · revision ${doc.revision ?? 1}` : "New blueprint", doc.id ? "good" : ""); render()
    drawPalette()
    if (!kept) { if (state.view === "canvas") fit(.8); else $("stage").scrollTo(0, 0) }
}
const leave = () => !state.dirty || confirm("Leave this blueprint without saving your changes?")
async function refreshList() { state.list = await call("GET", "/blueprints") }
async function openList() {
    const menu = $("list")
    if (!menu.hidden) { menu.hidden = true; return }
    try { await refreshList() } catch (error) { return status(error.message, "bad") }
    const names = {process: "Process", failure: "Failure handler", module: "Module", drop: "Drop form"}, rows = el("div")
    const draw = query => rows.replaceChildren(...state.list.filter(item => query.every(word => `${item.name} ${item.summary || ""}`.toLowerCase().includes(word)))
        .map(item => el("button", {title: item.summary || "", ariaCurrent: item.id === state.doc.id ? "true" : null, onclick: async () => { menu.hidden = true; if (item.id !== state.doc.id && leave()) await load(item.id) }},
            own(el("span", {textContent: item.name})), el("small", {textContent: `${names[item.kind] || item.kind} · ${item.steps} steps${item.enabled ? "" : " · off"}`}))))
    draw([])
    menu.replaceChildren(el("button", {className: "new", textContent: "+ New blueprint", onclick: () => { menu.hidden = true; if (leave()) show(blank()) }}),
        ...(state.list.length > 8 ? [el("input", {type: "search", placeholder: "Search blueprints", ariaLabel: "Search blueprints", oninput: event => draw(asQuery(event.target.value))})] : []), rows)
    if (!state.list.length) menu.append(el("div", {className: "empty", textContent: "No blueprints saved yet."}))
    menu.hidden = false; menu.querySelector("input,button").focus()
}
async function load(id) {
    try { show(await call("GET", "/blueprints/" + encodeURIComponent(id))) } catch (error) { status(error.message, "bad") }
}
async function save() {
    if (state.saving) return
    const found = showProblems()
    if (found.some(item => !item.id)) { if (!state.doc.name.trim()) $("name").focus(); return status(found.find(item => !item.id).text, "bad") }
    status("Saving…"); state.saving = $("save").disabled = true
    try {
        const doc = state.doc, sent = JSON.stringify(doc), kept = {picked: [...state.picked], past: state.past, future: state.future}
        const saved = await call("POST", "/blueprints", state.doc,
            state.doc.id && Number.isInteger(state.doc.revision) ? {"X-Blueprint-Revision": String(state.doc.revision)} : {})
        if (state.doc.id !== doc.id) return // another blueprint was opened meanwhile
        if (JSON.stringify(state.doc) !== sent) {
            // Something changed while the save was on its way: keep it, on top of the revision just saved.
            state.doc.id = saved.id; state.doc.revision = saved.revision
            state.latest = JSON.stringify(state.doc); history.replaceState(null, "", "#" + saved.id)
            status("Saved · newer changes not saved yet", "warn")
        } else show(saved, kept)
    } catch (error) { status(error.message, "bad") } finally { state.saving = $("save").disabled = false }
}
function arrange() {
    const side = name => document.querySelector(`main>[data-panel=${name}]`)
    const layouts = panelBoards.layoutMenu(() => "editor")
    $("more").before(layouts, consoleShell.themeMenu())
    panelBoards.board({id: "editor", name: "Blueprint editor", kind: "columns", host: document.querySelector("main"),
        panels: [{id: "elements", title: "Elements", element: side("elements"), w: 248}, {id: "canvas", title: "Canvas", element: $("centre"), main: true},
            {id: "settings", title: "Settings", element: side("settings"), w: 320}],
        layouts: {Default: [{id: "elements"}, {id: "canvas"}, {id: "settings"}], "Canvas only": [{id: "elements", fold: true}, {id: "canvas"}, {id: "settings", fold: true}],
            "Wide settings": [{id: "elements", fold: true}, {id: "canvas"}, {id: "settings", w: 520}], "Settings on the left": [{id: "settings"}, {id: "canvas"}, {id: "elements"}]}})
    layouts.show()
    consoleShell.prefs.load()
}
function askHere() {
    const last = state.selected ? step(state.selected) : null, key = last && openOutcome(last)
    if (state.view !== "canvas") { state.view = "canvas"; render() }
    askStep({anchor: key && nodeOf(last.id) || $("add"), from: key ? last.id : undefined, key})
}
function removeChosen() { if (state.wire) route(state.wire.from, state.wire.key, null); else removeSteps(state.picked) }
function shortcuts() {
    const rows = [["A", "Add a step, after the selected one if there is one"], ["Double-click", "Add a step there, or open the settings of a step"], ["Drag the canvas", "Move around"], ["Ctrl + wheel, + and -", "Zoom"], ["F", "Show everything"],
        ["Shift + drag", "Select several steps"], ["Shift + click", "Add a step to the selection"], ["Arrow keys", "Move the selected steps"], ["Ctrl + C, X, V", "Copy, cut and paste steps, also into another blueprint"], ["Ctrl + D", "Duplicate"], ["Delete", "Remove the selected steps or line"],
        ["Ctrl + Z, Ctrl + Shift + Z", "Undo and redo"], ["Ctrl + S", "Save"], ["Right-click", "Everything you can do with a step"]]
    const box = panelBoards.dialog("Shortcuts in the Blueprint editor", el("dl", {className: "keys"}, ...rows.flatMap(([keys, text]) => [el("dt", {textContent: keys}), el("dd", {textContent: text})])), el("button", {textContent: "Close", onclick: () => box.close()}))
}
function exportFile() {
    const link = el("a", {download: (state.doc.name || "blueprint").replace(/[^\w.-]+/g, "_") + ".blueprint.json",
        href: URL.createObjectURL(new Blob([JSON.stringify(state.doc, null, 2)], {type: "application/json"}))})
    link.click(); setTimeout(() => URL.revokeObjectURL(link.href), 1000)
}
async function removeBlueprint() {
    if (!state.doc.id || !confirm(`Delete "${state.doc.name}"? You can bring it back from Deleted blueprints on the Blueprints page.`)) return
    try { await call("DELETE", "/blueprints/" + encodeURIComponent(state.doc.id)); await refreshList(); show(blank()); status("Deleted", "good") } catch (error) { status(error.message, "bad") }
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
        if (!entry.enabled) return status("Select Enabled and save before running", "warn")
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
    $("add").addEventListener("click", askHere)
    $("fit").addEventListener("click", () => fit())
    $("zoomIn").addEventListener("click", () => setZoom(state.zoom * 1.2)); $("zoomOut").addEventListener("click", () => setZoom(state.zoom / 1.2)); $("zoomLevel").addEventListener("click", () => setZoom(1))
    $("redo").addEventListener("click", redo)
    $("undo").addEventListener("click", undo)
    $("check").addEventListener("click", async () => {
        const found = showProblems(true)
        status(found.length ? `${found.length} thing${found.length === 1 ? "" : "s"} to look at` : "Checks passed", found.length ? "warn" : "good"); render()
        if (found.length) return
        try {
            const reply = await call("POST", "/blueprints/check", state.doc)
            if (reply.problems.length) { $("checks").replaceChildren(...reply.problems.map(text => el("div", {textContent: "• " + text}))); status(`${reply.problems.length} thing${reply.problems.length === 1 ? "" : "s"} to look at`, "warn") }
            else status(reply.runnable ? "Checks passed, ready to run" : "Checks passed, not runnable yet", reply.runnable ? "good" : "warn")
        } catch (error) { $("checks").replaceChildren(el("div", {textContent: "• " + error.message})); status("1 thing to look at", "warn") }
    })
    $("name").addEventListener("input", event => { state.doc.name = event.target.value; touch() })
    $("kind").addEventListener("change", event => { state.doc.kind = event.target.value; touch(); render(); drawPalette() })
    $("enabled").addEventListener("change", event => { state.doc.enabled = event.target.checked; touch() })
    $("tabs").addEventListener("click", event => { const view = event.target.dataset && event.target.dataset.view; if (view) { state.view = view; render() } })
    $("more").addEventListener("click", () => panelBoards.menu($("more"), "Blueprint", [
        {text: "Duplicate blueprint", off: !state.doc.id, run: () => { if (leave()) { state.dirty = false; copyOf(state.doc.id) } }}, {text: "Import a file…", run: () => $("file").click()}, {text: "Export as a file", off: !steps().length, run: exportFile}, null,
        {text: "Keyboard shortcuts", run: shortcuts}, null, {text: "Delete blueprint…", off: !state.doc.id, run: removeBlueprint}]))
    $("file").addEventListener("change", async event => {
        const file = event.target.files[0]; event.target.value = ""
        if (!file || !leave()) return
        try {
            const doc = JSON.parse(await file.text())
            if (!doc || doc.format !== FORMAT || !Array.isArray(doc.steps)) throw new Error("That file is not a Noctiflux blueprint")
            show(doc); touch()
        } catch (error) { status(error.message, "bad") }
    })
    addEventListener("keydown", event => {
        if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") { event.preventDefault(); save(); return }
        const typing = event.target.closest?.("input:not([type=checkbox]),textarea,select"), command = event.ctrlKey || event.metaKey, key = event.key.toLowerCase()
        if (event.key === "Escape") $("list").hidden = true
        if (typing || document.querySelector("dialog[open]")) return
        if (command && key === "z") { event.preventDefault(); event.shiftKey ? redo() : undo(); return }
        if (command && key === "y") { event.preventDefault(); redo(); return }
        if (event.target !== document.body && !event.target.closest?.("#stageBox") || state.view !== "canvas" && key !== "delete" && key !== "backspace") return
        const nudge = {arrowleft: [-12, 0], arrowright: [12, 0], arrowup: [0, -12], arrowdown: [0, 12]}[key], button = event.target.closest?.("button")
        const run = command ? {a: pickAll, d: duplicate, v: () => paste(), c: String(getSelection()) ? null : copySteps, x: () => { copySteps(); removeSteps(state.picked) }}[key]
            : event.altKey ? null : nudge && state.picked.size ? () => { for (const item of pickedSteps()) item.at = snapped([item.at[0] + nudge[0], item.at[1] + nudge[1]]); touch(); drawCanvas() }
            : {a: askHere, f: () => fit(), "+": () => setZoom(state.zoom * 1.2), "=": () => setZoom(state.zoom * 1.2), "-": () => setZoom(state.zoom / 1.2), "?": shortcuts,
                delete: removeChosen, backspace: removeChosen, escape: () => { state.wire = null; select(null) }, enter: button ? null : () => { const node = event.target.closest?.(".node[data-id]"); if (node) { select(node.dataset.id); focusSettings() } }}[key]
        if (run && (!command || !["d", "c", "x"].includes(key) || state.picked.size)) { event.preventDefault(); run() }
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
