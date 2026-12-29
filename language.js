"use strict"
// Shows the console in another language. The page is written in English, and this replaces each text it knows as soon as it appears.
// Loaded after shell.js. The choice belongs to the account, like the rest of its look.
window.consoleLanguage = (() => {
    const shell = consoleShell, attributes = ['placeholder', 'aria-label', 'title']
    // What people typed or named themselves, and what a program printed, stays as it is.
    const untouched = 'script,style,textarea,pre,code,[contenteditable],.item>strong,[data-own]'
    let texts = null, patterns = [], observer = null, current = ''
    const made = new WeakMap()

    function translated(text) {
        const plain = text.replace(/\s+/g, ' ').trim()
        if (!plain || plain.length > 600) return null
        let found = Object.hasOwn(texts, plain) ? texts[plain] : null
        if (found === null) for (const [pattern, result] of patterns) {
            const match = pattern.exec(plain)
            if (match) { found = result.replace('{}', () => Object.hasOwn(texts, match[1]) ? texts[match[1]] : match[1]); break }
        }
        return found === null ? null : text.match(/^\s*/)[0] + found + text.match(/\s*$/)[0]
    }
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
        if (element.closest(untouched) && !element.matches('textarea')) return
        for (const name of attributes) {
            const value = element.getAttribute(name), known = made.get(element) || {}
            if (!value || known[name] === value) continue
            const found = translated(value)
            if (found === null || found === value) continue
            made.set(element, {...known, [name]: found})
            element.setAttribute(name, found)
        }
    }
    function walk(root) {
        if (root.nodeType === Node.TEXT_NODE) return word(root)
        if (root.nodeType !== Node.ELEMENT_NODE) return
        label(root)
        for (const element of root.querySelectorAll('[placeholder],[aria-label],[title]')) label(element)
        const all = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
        const nodes = []
        while (all.nextNode()) nodes.push(all.currentNode)
        nodes.forEach(word)
    }
    function start(document_) {
        texts = document_.texts
        patterns = Object.entries(texts).filter(([key]) => key.includes('{}')).map(([key, value]) =>
            [new RegExp('^' + key.split('{}').map(part => part.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('(.{1,200}?)') + '$'), value])
        observer = new MutationObserver(changes => {
            for (const change of changes) {
                if (change.type === 'childList') change.addedNodes.forEach(walk)
                else if (change.type === 'characterData') word(change.target)
                else label(change.target)
            }
        })
        observer.observe(document.body, {subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: attributes})
        walk(document.body)
    }
    async function use(code) {
        if (code === current) return
        // The English page is not kept, so another choice needs a fresh one.
        if (observer) return location.reload()
        current = code
        if (!code) return
        const reply = await fetch('/languages/' + encodeURIComponent(code)).catch(() => null)
        if (!reply?.ok) return
        const document_ = await reply.json()
        if (current !== code) return
        document.documentElement.lang = code
        start(document_)
    }
    const wanted = () => { const kept = shell.prefs.get('look').language; return typeof kept === 'string' ? kept : '' }
    addEventListener('DOMContentLoaded', () => { void use(wanted()); shell.prefs.listen('look', () => void use(wanted())) })
    return {list: async () => { const reply = await fetch('/languages').catch(() => null); return reply?.ok ? reply.json() : [] }, wanted,
        choose: code => { const look = {...shell.prefs.get('look')}; if (code) look.language = code; else delete look.language; shell.prefs.set('look', look); void use(code) }}
})()
