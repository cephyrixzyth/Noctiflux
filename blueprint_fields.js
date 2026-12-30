"use strict"
// The settings of a step: one control for each kind of setting. Part of the Blueprint editor, loaded before blueprints.js.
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
const FIELD_NAMES = {date_comparision: "Date rule", delete_afterwards: "Delete afterward"}
function words(name) { const text = FIELD_NAMES[name] || name.replace(/([a-z0-9])([A-Z])/g, "$1 $2").replace(/_/g, " "); return text.charAt(0).toUpperCase() + text.slice(1) }
const isEmpty = value => value === undefined || value === null || value === "" || Array.isArray(value) && !value.length
const unitName = unit => unit === "Labels.Pixels" ? "pixels" : unit || ""

// ----- file details that are filled in while a job runs
const DETAILS = [["file.name", "Name of the file, with its extension"], ["file.stem", "Name of the file, without its extension"], ["file.extension", "Extension of the file"], ["file.path", "Where the file is now"],
    ["file.size", "Size now"], ["file.original.path", "Where the file came from"], ["file.original.size", "Size before the blueprint"], ["folder.path", "Folder of the file"], ["folder.name", "Name of that folder"],
    ["library.name", "Name of the library"], ["library.path", "Folder of the library"], ["time.now", "Date and time"], ["fail.message", "Why the job failed"], ["fail.step", "The step that failed"]]
let detailNames = null
async function insertDetail(button, box, braces) {
    if (!detailNames) try { detailNames = await call("GET", "/blueprints/variables") } catch (error) { return status(error.message, "bad") }
    const known = new Map(DETAILS)
    // What earlier steps and the blueprint itself keep under a name of their own.
    const own = new Map()
    for (const item of steps()) for (const key of ["variable", "output_variable", "output_error_variable", "response_variable"]) {
        const name = item.settings?.[key]
        if (typeof name === "string" && /^[\w.]+$/.test(name) && !detailNames.includes(name)) own.set(name, `Set by ${title(item)}`)
    }
    const names = [...own.keys(), ...known.keys(), ...detailNames.filter(name => !known.has(name))]
    chooser({anchor: button, label: "File details", placeholder: "Search, for example size or artist", rows: query => names
        .map(name => ({name, label: own.get(name) || known.get(name) || words(name.replace(/\./g, " ")), group: own.has(name) ? "From your steps" : known.has(name) ? "Often used" : "All"}))
        .filter(row => query.every(word => `${row.name} ${row.label} ${consoleLanguage.text(row.label)}`.toLowerCase().includes(word)))
        .map(row => ({label: row.label, small: row.name, group: row.group, run: () => {
            box.focus()
            box.setRangeText(braces ? `{{ ${row.name} }}` : `{${row.name}}`, box.selectionStart, box.selectionEnd, "end")
            box.dispatchEvent(new Event("input", {bubbles: true}))
        }}))})
}

// ----- controls
const PAIR_WORDS = {match_conditions: ["Compare", "With", "{video.codec}", "hevc"], mapping: ["Folder here", "Folder the server sees", "/media/films", "/films"], volumes: ["Folder here", "Folder in the container", "/media", "/data"],
    headers: ["Header", "Value", "Accept", "application/json"], track_selection_options: ["Track detail", "Must be"], sorters: ["Sort by", "Value that goes first"]}
function pairWords(item, field) {
    if (field.name !== "replacements") return PAIR_WORDS[field.name] || ["Name", "Value"]
    return item.element === "build.change_language_code" ? ["Language code", "Write instead", "ger", "deu"] : ["Find", "Write instead"]
}
// The outcomes of First Match are numbered: one for each condition, then "No match". A condition that comes or goes moves the ones after it.
function moveRoutes(item, at, by) {
    if (item.element !== "logic.matches" || !item.routes) return
    const moved = {}
    for (const [key, target] of Object.entries(item.routes)) {
        const number = Number(key)
        if (by < 0 && number === at) continue
        moved[number > at || by > 0 && number === at ? number + by : key] = target
    }
    item.routes = moved
}
function control(item, field) {
    const settings = item.settings || (item.settings = {}), value = settings[field.name]
    const store = next => {
        if (next === undefined) delete settings[field.name]; else settings[field.name] = next
        touch()
    }
    // A choice can show or hide other settings, and some decide how many outcomes the step has.
    const kind = field.kind, range = (field.checks || []).find(rule => rule.type === "range")
    const set = next => { const before = outcomes(item).length; store(next); drawView(); if (outcomes(item).length !== before || kind === "pairs") drawInspector(); else drawFields(item) }
    const quiet = next => { store(next); drawSoon() }
    const jsonBox = () => {
        const box = el("textarea", {value: value === undefined || value === null ? "" : JSON.stringify(value, null, 1), rows: 4, placeholder: "Structured value, written as JSON",
            oninput: () => { try { quiet(box.value.trim() === "" ? undefined : JSON.parse(box.value)); box.style.borderColor = "" } catch { box.style.borderColor = "var(--bad)" } }})
        return box
    }
    if (kind === "pairs") return Array.isArray(value) && !value.every(row => row && typeof row === "object" && Object.keys(row).every(key => key === "Key" || key === "Value")) || value && !Array.isArray(value) ? jsonBox() : pairs(item, field, value || [], quiet, set)
    if (kind === "amount") {
        const now = value && typeof value === "object" ? value : {Value: field.default_value ?? 0, Percentage: Boolean(field.default_percentage)}
        const number = el("input", {type: "number", step: 1, value: now.Value ?? 0, oninput: () => quiet({...now, Value: Math.trunc(Number(number.value)) || 0, Percentage: unit.value === "%"})})
        const unit = el("select", {ariaLabel: "Unit", onchange: () => quiet({...now, Value: Math.trunc(Number(number.value)) || 0, Percentage: unit.value === "%"})},
            el("option", {value: "", textContent: unitName(field.unit), selected: !now.Percentage}), el("option", {value: "%", textContent: "%", selected: Boolean(now.Percentage)}))
        return el("div", {className: "pair-of"}, number, unit)
    }
    if (kind === "date_rule" && (!value || typeof value === "object")) return dateRule(value, set, quiet)
    if (kind === "references" && field.name === "tags" && (isEmpty(value) || Array.isArray(value))) {
        const chosen = value || [], known = state.choices.tags || []
        const all = [...known, ...chosen.filter(id => !known.some(tag => tag.id === id)).map(id => ({id, name: `Missing tag ${id}`}))]
        if (!all.length) return el("div", {className: "note", textContent: "No tags yet. Add them under Tags in the console settings."})
        return checks(all.map(tag => ({label: tag.name, value: tag.id})), chosen, set)
    }
    if (kind === "list" && field.options && (isEmpty(value) || Array.isArray(value))) return checks(field.options, value || [], set)
    if (field.options && field.input !== 30) {
        const choice = el("select", {onchange: () => set(field.options[choice.selectedIndex - offset].value)}), offset = field.options.some(option => option.value === value) ? 0 : 1
        if (offset) choice.append(el("option", {value: "", textContent: isEmpty(value) ? "Choose…" : String(value), disabled: true, selected: true}))
        field.options.forEach((option, index) => choice.append(el("option", {value: index, textContent: option.label ?? String(option.value), selected: option.value === value})))
        return choice
    }
    if (kind === "reference" && ["blueprint", "module", "worker", "library"].includes(field.name)) {
        const others = field.name === "worker" ? state.choices.workers : field.name === "library" ? state.choices.libraries
            : state.list.filter(entry => entry.id !== state.doc.id && (entry.kind === "module") === (field.name === "module"))
        const choice = el("select", {onchange: () => set(choice.value || undefined)}, el("option", {value: "", textContent: `Choose a ${field.name}…`}))
        others.forEach(entry => choice.append(own(el("option", {value: entry.id, textContent: entry.name, selected: entry.id === value}))))
        if (value && !others.some(entry => entry.id === value)) choice.append(el("option", {value, textContent: `Missing ${field.name} ${value}`, selected: true}))
        return choice
    }
    if (kind === "flag") return el("input", {type: "checkbox", checked: Boolean(value), onchange: event => set(event.target.checked)})
    if (kind === "integer" || kind === "decimal") {
        const read = text => text === "" ? undefined : Number(text)
        const number = el("input", {type: "number", step: kind === "integer" ? "1" : "any", value: value ?? "", oninput: () => { if (slider) slider.value = number.value; quiet(read(number.value)) }, onchange: () => set(read(number.value))})
        if (range) { number.min = range.min; number.max = range.max }
        const slider = field.input === 18 && range ? el("input", {type: "range", min: range.min, max: range.max, step: kind === "integer" ? 1 : "any", value: value ?? range.min, tabIndex: -1,
            oninput: () => { number.value = slider.value; quiet(Number(slider.value)) }}) : null
        slider?.setAttribute("aria-hidden", "true")
        return slider ? el("div", {className: "pair-of slide"}, number, slider) : number
    }
    if (kind === "list") return el("textarea", {value: Array.isArray(value) ? value.join("\n") : value ?? "", placeholder: "One entry per line", rows: 4,
        oninput: event => quiet(event.target.value.split("\n").map(line => line.trim()).filter(Boolean)), onchange: () => { drawView(); drawInspector() }})
    if (kind === "text" || kind === "duration") return textControl(item, field, value, quiet)
    return jsonBox()
}
function textControl(item, field, value, quiet) {
    const text = typeof value === "string" ? value : isEmpty(value) ? "" : JSON.stringify(value)
    // 30 is a message written with {{ }}; the texts it comes with are starting points, not the only choices.
    const message = field.input === 30, code = field.input === 5, long = message || code || field.input === 4 || text.includes("\n") || text.length > 60
    const chips = el("div", {className: "chips"})
    const mark = now => chips.replaceChildren(...(code ? [] : [...new Set(now.match(message ? /\{\{[^{}\n]+\}\}/g : /\{[^{}\n]+\}/g) || [])]).slice(0, 12)
        .map(token => el("code", {textContent: token, title: "Filled in from the file being worked on"})))
    const box = el(long ? "textarea" : "input", {value: text, oninput: event => { quiet(event.target.value); mark(event.target.value) }})
    if (!long) box.type = "text"; else box.rows = Math.max(message || code ? 5 : 3, Math.min(14, text.split("\n").length + 1))
    if (code) { box.spellcheck = false; box.wrap = "off" }
    if (field.kind === "duration") box.placeholder = "hh:mm:ss"
    mark(text)
    const tools = el("div", {className: "text-tools"})
    if (message && field.options) {
        const start = el("select", {ariaLabel: "Start from a ready-made text", onchange: () => {
            const chosen = field.options[start.selectedIndex - 1]
            start.selectedIndex = 0
            box.value = chosen.value; box.dispatchEvent(new Event("input")); box.focus()
        }}, el("option", {textContent: "Start from…", value: ""}), ...field.options.map(option => el("option", {textContent: option.label, value: option.label})))
        tools.append(start)
    }
    if (field.kind === "text" && [4, 9, 10, 13, 30].includes(field.input)) {
        const button = el("button", {type: "button", className: "small", textContent: "+ File detail", title: "Insert something about the file, such as its name or size", onclick: () => insertDetail(button, box, message)})
        tools.append(button)
    }
    return el("div", {}, box, tools.childElementCount ? tools : null, chips)
}
function checks(options, chosen, set) {
    return el("div", {className: "checks"}, ...options.map(option => el("label", {}, el("input", {type: "checkbox", checked: chosen.includes(option.value), onchange: event => {
        const next = event.target.checked ? [...chosen, option.value] : chosen.filter(value => value !== option.value)
        set(next.length ? next : undefined)
    }}), el("span", {textContent: option.label ?? option.value}))))
}
function pairs(item, field, rows, quiet, set) {
    const [first, second, one = "", two = ""] = pairWords(item, field)
    const list = rows.map(row => ({...row})), save = () => quiet(list)
    const lines = list.map((row, position) => {
        let key
        if (field.options) {
            key = el("select", {ariaLabel: first, onchange: () => { row.Key = key.value; save() }}, ...field.options.map(option => el("option", {value: option.value, textContent: option.label ?? option.value, selected: option.value === row.Key})))
            if (!field.options.some(option => option.value === row.Key)) key.prepend(el("option", {value: row.Key ?? "", textContent: row.Key || "Choose…", selected: true}))
        } else key = el("input", {type: "text", ariaLabel: first, placeholder: one, value: row.Key ?? "", oninput: () => { row.Key = key.value; save() }})
        const other = el("input", {type: "text", ariaLabel: second, placeholder: two, value: row.Value ?? "", oninput: () => { row.Value = other.value; save() }})
        key.dataset.field = field.name + ":" + position
        const remove = el("button", {type: "button", className: "small quiet", textContent: "×", title: "Remove this line", ariaLabel: `Remove line ${position + 1}`, onclick: () => {
            moveRoutes(item, position + 1, -1); list.splice(position, 1); set(list.length ? list : undefined)
        }})
        return el("div", {className: "pair"}, key, other, remove)
    })
    const add = el("button", {type: "button", className: "small", textContent: "+ Add a line", onclick: () => {
        moveRoutes(item, list.length + 1, 1)
        const key = field.options ? field.options.find(option => field.allow_duplicates || !list.some(row => row.Key === option.value))?.value ?? "" : ""
        set([...list, {Key: key, Value: ""}])
        $("fields")?.querySelector(`[data-field="${field.name}:${list.length}"]`)?.focus()
    }})
    let last = null
    const detail = field.show_variables && lines.length ? el("button", {type: "button", className: "small", textContent: "+ File detail", title: "Insert something about the file, such as its name or size", onclick: () => insertDetail(detail, last?.isConnected ? last : lines.at(-1).firstChild, false)}) : null
    for (const line of lines) line.addEventListener("focusin", event => { if (event.target.matches("input")) last = event.target })
    return el("div", {className: "pairs"}, ...(list.length ? [el("div", {className: "pair names"}, el("span", {textContent: first}), el("span", {textContent: second}))] : []), ...lines, el("div", {className: "text-tools"}, add, detail))
}
const DATE_RULES = [[2, "is newer than"], [4, "is older than"], [8, "is between"], [16, "is not between"], [32, "is after the day"], [64, "is before the day"], [1, "can be anything"]]
const TIME_UNITS = [[1440, "days"], [60, "hours"], [1, "minutes"]]
function dateText({Comparison: mode, Value1, Value2, DateValue}) {
    const span = minutes => { const [size, text] = TIME_UNITS.find(([size]) => minutes && minutes % size === 0) || TIME_UNITS[0]; return `${(minutes || 0) / size} ${text}` }
    const rule = DATE_RULES.find(([key]) => key === mode)?.[1] || "date rule"
    return rule.replace(/^is /, "") + (mode >= 32 ? " " + (DateValue || "").slice(0, 10) : mode > 4 ? ` ${span(Value1)} and ${span(Value2)}` : mode > 1 ? " " + span(Value1) : "")
}
function dateRule(value, set, quiet) {
    const now = {...value}, mode = now.Comparison
    const choice = el("select", {ariaLabel: "Rule", onchange: () => {
        const next = {Comparison: Number(choice.value)}
        if (next.Comparison >= 32) next.DateValue = now.DateValue || new Date().toISOString().slice(0, 10)
        else if (next.Comparison > 1) { next.Value1 = now.Value1 || 1440; if (next.Comparison > 4) next.Value2 = now.Value2 || 10080 }
        set(next)
    }}, ...(DATE_RULES.some(([key]) => key === mode) ? [] : [el("option", {value: "", textContent: "Choose…", disabled: true, selected: true})]), ...DATE_RULES.map(([key, text]) => el("option", {value: key, textContent: text, selected: key === mode})))
    const span = key => {
        const minutes = now[key] || 0, size = (TIME_UNITS.find(([size]) => minutes && minutes % size === 0) || [1440])[0]
        const save = () => { now[key] = Math.max(0, Math.round(Number(number.value) * Number(unit.value))); quiet({...now}) }
        const number = el("input", {type: "number", min: 0, step: "any", value: minutes / size, ariaLabel: "How long ago", oninput: save})
        const unit = el("select", {ariaLabel: "Unit", onchange: save}, ...TIME_UNITS.map(([size_, text]) => el("option", {value: size_, textContent: text + " ago", selected: size_ === size})))
        return el("div", {className: "pair-of"}, number, unit)
    }
    const parts = mode >= 32 ? [el("input", {type: "date", ariaLabel: "Day", value: (now.DateValue || "").slice(0, 10), onchange: event => { if (event.target.value) { now.DateValue = event.target.value; quiet({...now}) } }})]
        : mode > 4 ? [span("Value1"), el("span", {className: "note", textContent: "and"}), span("Value2")] : mode > 1 ? [span("Value1")] : []
    return el("div", {className: "stack"}, choice, ...parts)
}

function fieldRow(item, field) {
    const input = control(item, field), flag = field.kind === "flag" && !field.options
    const focus = input.matches("input,select,textarea") ? input : input.querySelector("input:not([type=checkbox]),select,textarea")
    if (focus && !focus.dataset.field) focus.dataset.field = field.name
    const missing = needs(item, field), help = field.help ? el("em", {textContent: field.help}) : null
    if (flag) return el("label", {className: "field flag"}, input, el("span", {}, el("span", {className: "name", textContent: words(field.name)}), help))
    // Several controls in one setting: a group, because a label would send every click to the first of them.
    const single = input === focus
    const row = el(single ? "label" : "div", {className: "field" + (missing ? " missing" : "")}, el("span", {}, words(field.name), missing ? el("i", {textContent: "needed"}) : null), input, help)
    if (!single) { row.setAttribute("role", "group"); row.setAttribute("aria-label", words(field.name)); if (focus && !focus.getAttribute("aria-label")) focus.setAttribute("aria-label", words(field.name)) }
    return row
}
const openTabs = new Set()
function drawFields(item) {
    const known = kindOf(item), host = $("fields"); if (!host) return
    const settings = item.settings || {}, fields = known ? known.settings.filter(field => shown(field, settings)) : []
    const active = host.ownerDocument.activeElement?.dataset?.field, groups = new Map()
    for (const field of fields) { const tab = field.tab || ""; if (!groups.has(tab)) groups.set(tab, []); groups.get(tab).push(field) }
    host.replaceChildren(...[...groups].flatMap(([tab, list]) => {
        const rows = list.map(field => fieldRow(item, field))
        if (!tab) return rows
        const box = el("details", {open: openTabs.has(tab) || list.some(field => needs(item, field)), ontoggle: () => box.open ? openTabs.add(tab) : openTabs.delete(tab)}, el("summary", {}, tab, el("small", {textContent: list.length})), ...rows)
        return [box]
    }))
    if (known && !known.settings.length) host.append(el("div", {className: "note", textContent: "Nothing to set here. This step works as it is."}))
    if (!known) host.append(el("label", {className: "field"}, el("span", {textContent: "Settings"}), control(item, {name: "", kind: "any"})))
    if (active) { const again = host.querySelector(`[data-field="${CSS.escape(active)}"]`); if (again) again.focus() }
}
