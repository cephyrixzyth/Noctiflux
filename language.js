"use strict"
// Shows the console in another language. The page is written in English, and this replaces each text it knows as soon as it appears.
// Loaded after shell.js, or alone on the submission portal. An account has its own choice; without one it gets the server's language.
window.consoleLanguage = (() => {
    const shell = typeof consoleShell === 'undefined' ? null : consoleShell, attributes = ['placeholder', 'aria-label', 'title', 'alt']
    // What people typed or named themselves, and what a program printed, stays as it is.
    const untouched = 'script,style,textarea,pre,code,[contenteditable],.item>strong,.item-text>strong,[data-own],[data-page-type]'
    const English = 'en', root = document.documentElement
    let spaced = true
    let texts = null, patterns = [], observer = null, current = null
    const made = new WeakMap(), known = new Map()

    // `{}` in a translation takes the parts in their order, and {2} takes the second one.
    function filled(result, parts) {
        let next = 0
        return result.replace(/\{(\d?)\}/g, (_, number) => parts[number ? number - 1 : next++] ?? '')
    }
    function find(plain, depth) {
        if (Object.hasOwn(texts, plain)) return texts[plain]
        if (plain.includes(' · ')) {
            const parts = plain.split(' · '), found = parts.map(part => find(part, depth))
            return found.some(part => part !== null) ? found.map((part, index) => part ?? parts[index]).join(' · ') : null
        }
        const counted = /^(.+) \((\d+)\)$/.exec(plain)
        if (counted && Object.hasOwn(texts, counted[1])) return `${texts[counted[1]]} (${counted[2]})`
        // Several sentences are looked up one by one.
        const sentences = plain.split(/(?<=[.?!]) (?=[A-Z“])/)
        if (sentences.length > 1) {
            const found = sentences.map(part => find(part, depth))
            if (found.some(part => part !== null)) return found.map((part, index) => part ?? sentences[index]).join(spaced ? ' ' : '')
        }
        if (depth > 2) return null
        for (const {chunk, pattern, result, quoted} of patterns) {
            if (!plain.includes(chunk)) continue
            const match = pattern.exec(plain)
            // A part that stands in “ ” is a name somebody gave.
            if (match) return filled(result, match.slice(1).map((part, index) => quoted[index] ? part : find(part, depth + 1) ?? part))
        }
        return null
    }
    function translated(text) {
        const plain = text.replace(/\s+/g, ' ').trim()
        if (!plain || plain.length > 600 || !/\p{L}{2}/u.test(plain)) return null
        let found = known.get(plain)
        if (found === undefined) {
            found = find(plain, 0)
            if (known.size > 5000) known.clear()
            known.set(plain, found)
        }
        return found === null ? null : text.match(/^\s*/)[0] + found + text.match(/\s*$/)[0]
    }
    // The word for a state that the server calls Cancelled.
    const state = value => value === 'Cancelled' ? 'Canceled' : value
    // A choice that is called what somebody named it, so it is never translated.
    const named = option => { option.dataset.own = ''; return option }
    // The same for texts that never stand on the page, such as the words a search looks through.
    const text = value => texts && typeof value === 'string' ? translated(value) ?? value : value

    function word(node) {
        if (made.get(node) === node.data || node.parentElement?.closest(untouched)) return
        const found = translated(node.data)
        if (found === null || found === node.data) return
        // An option without a value of its own is known by its text.
        const option = node.parentElement?.closest('option')
        if (option && !option.hasAttribute('value')) option.value = option.text
        made.set(node, found)
        node.data = found
    }
    function label(element) {
        // The label of a text box or of a program's output is ours, even when what it holds is not.
        if ((element.matches('textarea,pre,code') ? element.parentElement : element)?.closest(untouched)) return
        for (const name of attributes) {
            const value = element.getAttribute(name), before = made.get(element) || {}
            if (!value || before[name] === value) continue
            const found = translated(value)
            if (found === null || found === value) continue
            made.set(element, {...before, [name]: found})
            element.setAttribute(name, found)
        }
    }
    function walk(root) {
        if (root.nodeType === Node.TEXT_NODE) return word(root)
        if (root.nodeType !== Node.ELEMENT_NODE) return
        label(root)
        for (const element of root.querySelectorAll('[placeholder],[aria-label],[title],[alt]')) label(element)
        const all = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
        const nodes = []
        while (all.nextNode()) nodes.push(all.currentNode)
        nodes.forEach(word)
    }
    function start(document_) {
        texts = document_.texts
        patterns = Object.entries(texts).filter(([key]) => key.includes('{}')).map(([key, result]) => {
            const parts = key.split('{}')
            // One that is little more than its gaps, such as “{} to {}”, would also fit half of all sentences.
            const gap = parts.length > 2 && key.replace(/\{\}|\P{L}/gu, '').length < 5 ? '(\\S+(?: \\S+){0,2}?)' : '(.{1,300}?)'
            return {result, chunk: parts.reduce((one, two) => two.length > one.length ? two : one), size: key.length - 2 * (parts.length - 1),
                quoted: parts.slice(0, -1).map(part => part.endsWith('“')),
                pattern: new RegExp('^' + parts.map(part => part.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join(gap) + '$')}
        }).sort((one, two) => two.size - one.size)
        observer = new MutationObserver(changes => {
            for (const change of changes) {
                if (change.type === 'childList') change.addedNodes.forEach(walk)
                else if (change.type === 'characterData') word(change.target)
                else label(change.target)
            }
        })
        const everything = {subtree: true, childList: true, characterData: true}
        observer.observe(document.body, {...everything, attributes: true, attributeFilter: attributes})
        const title = document.querySelector('title')
        if (title) { observer.observe(title, everything); walk(title) }
        walk(document.body)
        for (const name of ['alert', 'confirm', 'prompt']) {
            const ask = window[name].bind(window)
            window[name] = (message, ...rest) => ask(String(message ?? '').split('\n').map(text).join('\n'), ...rest)
        }
    }
    // Dates and numbers follow the language, too, wherever a page doesn't ask for a certain one.
    function dates(code) {
        for (const [kind, names] of [[Date.prototype, ['toLocaleString', 'toLocaleDateString', 'toLocaleTimeString']], [Number.prototype, ['toLocaleString']]])
            for (const name of names) {
                const plain = kind[name]
                kind[name] = function (wanted, options) { return plain.call(this, wanted ?? code, options) }
            }
    }
    const own = () => { const kept = shell?.prefs.get('look').language; return typeof kept === 'string' ? kept : '' }
    const server = () => root.dataset.language || English
    const wanted = () => own() || server()
    async function use(code) {
        if (code === current) return
        // The English page is not kept, so another choice needs a fresh one.
        if (current !== null) return location.reload()
        current = code
        if (code !== English) {
            // The page stays empty for the moment it takes to load the texts, so that nobody sees it change.
            root.style.visibility = 'hidden'
            const late = setTimeout(show, 2000)
            const reply = await fetch('/languages/' + encodeURIComponent(code)).catch(() => null)
            const document_ = reply?.ok ? await reply.json().catch(() => null) : null
            if (document_) {
                root.lang = code
                spaced = !/^(ja|zh)/.test(code)
                start(document_)
            }
            clearTimeout(late)
            show()
        }
    }
    function show() { root.style.visibility = '' }
    if (wanted() !== English) try { Intl.getCanonicalLocales(wanted()); dates(wanted()) } catch { /* a file with a name of its own */ }
    addEventListener('DOMContentLoaded', () => { void use(wanted()); shell?.prefs.listen('look', () => void use(wanted())) })

    async function list() {
        const reply = await fetch('/languages', {cache: 'no-store'}).catch(() => null)
        return reply?.ok ? reply.json() : {languages: [], server: English, admin: false}
    }
    function choose(code) {
        const look = {...shell.prefs.get('look')}
        if (code) look.language = code; else delete look.language
        shell.prefs.set('look', look)
        void use(wanted())
    }
    // The Language window: everybody's own choice, and for administrators the language of the server.
    async function open() {
        if (document.querySelector('dialog[open]')) return
        const {node} = shell, known = await list()
        if (document.querySelector('dialog[open]')) return
        const option = ({code, name}) => { const created = node('option', {value: code, textContent: name}); created.lang = code; created.dataset.own = ''; return created }
        const name = code => known.languages.find(entry => entry.code === code)?.name || code
        const mine = node('select', {}, node('option', {value: '', textContent: `Same as the server (${name(known.server)})`}), ...known.languages.map(option))
        mine.value = own()
        const status = node('p')
        status.setAttribute('role', 'alert')
        const parts = [node('label', {}, 'Your language', mine), node('small', {textContent: 'It follows your account to other devices.'})]
        let all = null
        if (known.admin) {
            all = node('select', {}, ...known.languages.map(option))
            all.value = known.server
            parts.push(node('label', {}, 'Language of the server', all),
                node('small', {textContent: 'For the sign-in page, the submission portal and everybody who has not chosen a language.'}))
        }
        parts.push(node('small', {textContent: 'Most error messages of the server and the log files are in English.'}))
        const cancel = node('button', {type: 'button', textContent: 'Cancel', onclick: () => box.close()}), save = node('button', {textContent: 'Save'})
        const box = node('dialog', {className: 'language-dialog'}, node('form', {onsubmit: async event => {
            event.preventDefault()
            save.disabled = true
            status.textContent = ''
            try {
                if (all && all.value !== known.server) {
                    const reply = await fetch('/languages', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({server: all.value})})
                    if (!reply.ok) throw Error((await reply.json().catch(() => null))?.error || 'The language could not be saved.')
                    root.dataset.language = all.value
                }
                box.close()
                choose(mine.value)
            } catch (error) { status.textContent = error.message; save.disabled = false }
        }}, node('h2', {textContent: 'Language'}), ...parts, status, shell.foot(cancel, save)))
        box.setAttribute('aria-label', 'Language')
        box.onclose = () => box.remove()
        document.body.append(box)
        box.showModal()
    }
    return {list, wanted, choose, open, text, state, named}
})()
