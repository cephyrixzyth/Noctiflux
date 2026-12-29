"use strict"
// The Look and density page: everything about how the console looks, in one place. Changes show at once.
window.lookPage = (() => {
    const shell = consoleShell, {node} = shell
    const words = {
        size: ['Text size', {small: 'Small', normal: 'Normal', large: 'Large', largest: 'Largest'}],
        density: ['Density', {compact: 'Compact', normal: 'Normal', roomy: 'Roomy'}],
        labels: ['Panel titles and button names', {shown: 'Shown', hover: 'When pointed at', hidden: 'Hidden'}],
        corners: ['Corners', {sharp: 'Sharp', normal: 'Normal', round: 'Round'}],
        width: ['Page width', {normal: 'Limited', full: 'Whole window'}],
        motion: ['Motion', {device: 'As this device asks', reduced: 'Reduced'}],
    }
    const hints = {labels: 'Hidden names stay available to screen readers, and buttons still show theirs as a tooltip. Warnings and errors always show.',
        menu: 'Only on this device. Ctrl+\\ switches names and icons, Ctrl+Shift+\\ hides the menu.'}
    const hex = color => '#' + (color.match(/[\d.]+/g) || []).slice(0, 3).map(part => Math.round(color.startsWith('color(') ? part * 255 : Number(part)).toString(16).padStart(2, '0')).join('')

    function group(name, title, options, value, choose) {
        const box = node('fieldset', {}, node('legend', {textContent: title}))
        const row = box.appendChild(node('div', {className: 'look-options'}))
        for (const [key, text] of options) {
            const input = node('input', {type: 'radio', name: 'look-' + name, value: key, checked: key === value, onchange: () => choose(key)})
            row.append(node('label', {}, input, node('span', {textContent: text})))
        }
        if (hints[name]) box.append(node('small', {textContent: hints[name]}))
        return box
    }

    function open() {
        if (document.querySelector('dialog[open]')) return
        const themes = node('div', {className: 'look-themes'})
        const accent = node('input', {type: 'color'})
        const warning = node('p', {className: 'look-warning'})
        warning.setAttribute('role', 'status')
        const themeColor = node('button', {type: 'button', textContent: "Use the theme's own", onclick: () => { shell.changeLook({accent: ''}); draw() }})
        const settings = node('div')

        function check() {
            const worst = Math.min(...['bg', 'panel', 'chip'].map(role => shell.contrast(hex(shell.color('accent')), hex(shell.color(role)))))
            warning.textContent = shell.look().accent && worst < 4.5 ? `This color is hard to read on the ${shell.themes.find(([key]) => key === shell.look().theme)[1]} background (${worst.toFixed(1)} to 1; 4.5 is comfortable). Try a ${shell.light(hex(shell.color('bg'))) > .4 ? 'darker' : 'lighter'} one.` : ''
        }
        function draw() {
            const now = shell.look()
            themes.replaceChildren(...shell.themes.map(([key, name, ground, color, text]) => {
                const sample = node('i', {className: 'theme-chip'})
                sample.style.cssText = `--swatch:${ground};--swatch-accent:${color}`
                const input = node('input', {type: 'radio', name: 'look-theme', value: key, checked: key === now.theme, onchange: () => { shell.changeLook({theme: key, accent: ''}); refresh() }})
                return node('label', {}, input, sample, node('span', {}, name, node('small', {textContent: text})))
            }))
            const small = matchMedia('(max-width:900px)').matches || !document.getElementById('rail')
            settings.replaceChildren(...Object.entries(words).flatMap(([name, [title, options]]) => [
                group(name, title, Object.entries(options), now[name], value => shell.changeLook({[name]: value})),
                ...(name === 'labels' && !small ? [group('menu', 'Side menu', [['labels', 'Names and icons'], ['icons', 'Icons only'], ['hidden', 'Hidden']], shell.menuSize(), shell.setMenu)] : []),
            ]))
            refresh()
        }
        function refresh() {
            accent.value = hex(shell.color('accent'))
            themeColor.disabled = !shell.look().accent
            check()
        }
        accent.oninput = () => { shell.changeLook({accent: accent.value}); refresh() }
        const accentRow = node('fieldset', {}, node('legend', {textContent: 'Accent color'}), node('div', {className: 'look-accent'}, accent, themeColor), warning)
        accent.setAttribute('aria-label', 'Accent color')
        const language = node('select', {}, node('option', {value: '', textContent: 'English'})), spoken = window.consoleLanguage
        const languageRow = node('fieldset', {}, node('legend', {textContent: 'Language'}), language, node('small', {textContent: 'What has no translation yet stays in English. More languages can be added as files.'}))
        language.setAttribute('aria-label', 'Language')
        language.onchange = () => spoken.choose(language.value)
        void spoken.list().then(known => { language.append(...known.map(({code, name}) => { const option = node('option', {value: code, textContent: name}); option.lang = code; return option })); language.value = spoken.wanted() })
        const box = panelBoards.dialog('Look and density', node('p', {className: 'look-intro', textContent: 'Changes show at once and follow your account to other devices.'}),
            node('fieldset', {}, node('legend', {textContent: 'Theme'}), themes), accentRow, languageRow, settings,
            node('footer', {}, node('button', {type: 'button', textContent: 'Reset everything', onclick: () => {
                const before = shell.look()
                shell.changeLook({theme: 'blueprint', accent: '', ...Object.fromEntries(Object.entries(shell.choices).map(([name, values]) => [name, values[0]]))})
                draw()
                panelBoards.say('The look is back to how Noctiflux comes.', {always: true, undo: () => shell.changeLook(before)})
            }}), node('button', {type: 'button', className: 'hot primary', textContent: 'Done', onclick: () => box.close()})))
        box.classList.add('look-dialog')
        draw()
        box.querySelector('input:checked')?.focus()
    }
    return {open}
})()
