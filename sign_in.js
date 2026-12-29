// How the signed-in account signs in: codes from an authenticator app, recovery codes and passkeys.
window.editSignIn = async () => {
    const {node, button, when, field, many} = window.pageKit
    async function request(body) {
        const response = await fetch('/two-step', body ? {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body)} : {cache: 'no-store'})
        if (!response.ok) throw await refusal(response, 'Could not read how you sign in')
        return state = await response.json()
    }
    let state
    await request()
    const bytes = text => Uint8Array.from(atob(text.replace(/-/g, '+').replace(/_/g, '/')), char => char.charCodeAt(0))
    const text = raw => btoa(String.fromCharCode(...new Uint8Array(raw))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')

    const shown = node('dialog', 'storage-dialog'), heading = node('h2', '', 'Two-step sign-in and passkeys'), body = node('div'), error = node('p', 'guard-error')
    heading.id = 'signInTitle'
    shown.setAttribute('aria-labelledby', heading.id)
    error.setAttribute('role', 'alert')
    const say = (...lines) => lines.map(line => node('p', 'guard-about', line))

    // One step at a time: a form with its own button, and a way back to the overview.
    function step(title, action, submit, ...content) {
        const go = node('button', 'hot', action)
        const form = node('form', '', node('h3', '', title), ...content, node('footer', '', button('Back', overview), go))
        form.onsubmit = async event => {
            event.preventDefault()
            go.disabled = true
            error.textContent = ''
            try { await submit() } catch (failure) {
                error.textContent = failure.name === 'NotAllowedError' ? 'No passkey was made.'
                    : failure.name === 'InvalidStateError' ? 'This device already holds a passkey for your account.' : failure.message
            } finally { go.disabled = false }
        }
        error.textContent = ''
        body.replaceChildren(form)
        form.querySelector('input')?.focus()
    }
    function secretInput() {
        const input = node('input')
        Object.assign(input, {type: 'password', required: true, autocomplete: 'current-password'})
        return input
    }
    function ask(title, action, lines, use) {
        const password = secretInput()
        step(title, action, () => use(password.value), ...say(...lines), field('Your password', password))
    }

    function overview() {
        error.textContent = ''
        const codes = state.on
            ? [...say('On. After your password you enter a code from your authenticator app. ' + many(state.recovery, 'recovery code') + ' left.'),
                node('div', 'sign-in-actions', button('New recovery codes', () => ask('New recovery codes', 'Make new codes', ['The codes you have now stop working.'],
                    async password => showCodes((await request({action: 'codes', password})).codes))),
                button('Change phone', begin),
                button('Turn off', () => ask('Turn off two-step sign-in', 'Turn off', ['Your password alone is then enough to sign in.'],
                    async password => { await request({action: 'off', password}); overview() })))]
            : [...say('Off. Turn it on to be asked for a code from your phone after your password.'),
                node('div', 'sign-in-actions', button('Turn on', begin, 'hot'))]
        const keys = state.passkeys.map(key => {
            const remove = button('Remove', async () => {
                if (!confirm('Remove the passkey “' + key.label + '”? You can no longer sign in with it.')) return
                remove.disabled = true
                try { await request({action: 'remove-passkey', id: key.id}); overview() }
                catch (failure) { error.textContent = failure.message; remove.disabled = false }
            })
            remove.setAttribute('aria-label', 'Remove ' + key.label)
            return node('div', 'sign-in-key', node('div', '', node('strong', '', key.label), node('small', '', 'For ' + key.host + ' · added ' + when(key.added) +
                (key.used ? ' · last used ' + when(key.used) : ' · not used yet'))), remove)
        })
        const possible = window.isSecureContext && window.PublicKeyCredential && !/^[\d.]+$|^\[/.test(location.hostname)
        body.replaceChildren(node('h3', '', 'Two-step sign-in'), ...codes, node('h3', '', 'Passkeys'),
            ...say('Sign in with a fingerprint, a face, a PIN or a security key in place of the password and code.'), ...keys,
            ...(possible ? [node('div', 'sign-in-actions', button('Add a passkey', addKey))]
                : say('This browser cannot add one here. Passkeys need an https:// address with a host name, or localhost.')),
            node('footer', '', button('Close', () => shown.close())))
    }

    function begin() {
        ask(state.on ? 'Change phone' : 'Turn on two-step sign-in', 'Continue',
            state.on ? ['Your current app keeps working until you have confirmed the new one.'] : ['You need an authenticator app on your phone.'], async password => {
                const {key, link, picture} = await request({action: 'begin', password})
                const code = node('input'), image = node('img', 'sign-in-picture')
                Object.assign(code, {required: true, inputMode: 'numeric', autocomplete: 'one-time-code', maxLength: 10})
                Object.assign(image, {src: picture || '', alt: 'QR code for your authenticator app'})
                const open = node('a', '', 'Open it on this device')
                open.href = link
                step('Add Noctiflux to your app', 'Confirm', async () => showCodes((await request({action: 'confirm', code: code.value})).codes),
                    ...say(picture ? 'Scan this picture with your authenticator app, or type in the key.' : 'Type this key into your authenticator app.'),
                    picture ? image : null, node('p', '', 'Key: ', node('code', '', key)), node('p', '', open), field('Code the app shows now', code))
            })
    }

    function showCodes(codes) {
        const list = node('pre', 'sign-in-codes', codes.join('\n'))
        const save = node('a', 'button', 'Save as a file')
        save.href = 'data:text/plain;charset=utf-8,' + encodeURIComponent('Noctiflux recovery codes. Each one works once.\n\n' + codes.join('\n') + '\n')
        save.download = 'noctiflux-recovery-codes.txt'
        error.textContent = ''
        body.replaceChildren(node('h3', '', 'Your recovery codes'),
            ...say('Each code signs you in once when you do not have your phone. They are not shown again, so save or print them now.'),
            list, node('p', '', save), node('footer', '', button('I have saved them', overview, 'hot')))
    }

    function addKey() {
        const label = node('input'), password = secretInput()
        Object.assign(label, {maxLength: 80, autocomplete: 'off', placeholder: 'Such as My laptop'})
        step('Add a passkey', 'Continue', async () => {
            const {offer} = await request({action: 'passkey', password: password.value})
            const made = await navigator.credentials.create({publicKey: {
                challenge: bytes(offer.challenge), rp: {id: offer.host, name: 'Noctiflux'},
                user: {id: bytes(offer.handle), name: offer.account, displayName: offer.account},
                pubKeyCredParams: offer.algorithms.map(alg => ({type: 'public-key', alg})),
                excludeCredentials: offer.known.map(id => ({type: 'public-key', id: bytes(id)})),
                authenticatorSelection: {residentKey: 'required', requireResidentKey: true, userVerification: 'required'},
                attestation: 'none', timeout: 240000}})
            const key = made.response.getPublicKey?.()
            if (!key) throw Error('This browser is too old for passkeys here.')
            await request({action: 'add-passkey', id: text(made.rawId), client: text(made.response.clientDataJSON),
                device: text(made.response.getAuthenticatorData()), key: text(key), handle: offer.handle, label: label.value})
            overview()
        }, field('Your password', password), field('Name (optional)', label))
    }

    shown.append(heading, body, error)
    shown.onclose = () => shown.remove()
    document.body.append(shown)
    overview()
    shown.showModal()
}
