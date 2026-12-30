(() => {
  const tag=(type,text)=>{const e=document.createElement(type);if(text!==undefined)e.textContent=text;return e}
  function field(form,label,value,type='text'){
    const l=tag('label',label),i=tag('input')
    i.type=type
    if(type==='checkbox'){i.checked=!!value;i.style.width='auto'}else i.value=value??''
    l.append(i);form.append(l);return i
  }
  function push(text,run){
    const b=tag('button',text);b.type='button'
    b.onclick=async()=>{try{await run()}catch(err){document.querySelector('#error').textContent=err.message}}
    return b
  }
  window.dropAccountAdmin=(root,data)=>{
    const a=data.drop.accounts
    if(!a)return
    const panel=tag('details'),f=tag('form'),p=a.policy
    panel.append(tag('summary','Portal accounts and tokens'),f)
    const portal=field(f,'Enable the submission portal',p.portal_enabled,'checkbox')
    const port=field(f,'Portal port',data.drop.portLocked?data.drop.port:p.custom_port,'number')
    port.min='1';port.max='65535';port.step='1';port.placeholder=String(data.drop.port)
    port.readOnly=data.drop.portLocked
    const lifetime=field(f,'Session length (minutes)',p.session_minutes,'number')
    lifetime.min='1';lifetime.max='2147483647';lifetime.step='1'
    f.append(push('Save portal settings',()=>post('/drop-settings',{action:'general',
      enabled:portal.checked,session_minutes:+lifetime.value,
      ...(port.readOnly?{}:{custom_port:port.value===''?null:Number(port.value)})})))
    const required=field(f,'Require a portal account',p.required,'checkbox')
    const registrations=field(f,'Allow new accounts to register',p.allow_registrations,'checkbox')
    const verification=field(f,'Require email verification',p.verify_email,'checkbox')
    const length=field(f,'Minimum password length',p.minlength,'number')
    const digit=field(f,'Require a digit',p.digit,'checkbox'),mixed=field(f,'Require mixed case',p.mixed,'checkbox')
    const special=field(f,'Require a special character',p.special,'checkbox')
    const initial=field(f,'Tokens on registration',p.initial_tokens,'number')
    f.append(push('Save account policy',()=>post('/drop-settings',{action:'policy',required:required.checked,allow_registrations:registrations.checked,verify_email:verification.checked,minlength:+length.value,
      digit:digit.checked,mixed:mixed.checked,special:special.checked,initial_tokens:+initial.value})))
    const grants=tag('fieldset')
    grants.append(tag('legend','Automatic tokens'))
    const autoTokens=field(grants,'Enable automatic tokens',p.grant_enabled,'checkbox')
    const size=field(grants,'Tokens per grant period',p.grant_size,'number'),cap=field(grants,'Grant balance limit',p.cap,'number')
    const period=field(grants,'Grant interval (minutes)',({day:1440,week:10080})[p.period]??p.period,'number')
    period.min='60';period.max='2147483647';period.step='1'
    for(const amount of [size,cap]){amount.min='0';amount.max='1000000000';amount.step='1'}
    grants.append(push('Save automatic tokens',()=>post('/drop-settings',{action:'auto-tokens',enabled:autoTokens.checked,
      grant_size:+size.value,cap:+cap.value,period:+period.value})))
    f.append(grants)
    const captchaSite=field(f,'hCaptcha site ID',p.captcha_site)
    const captchaSecret=field(f,'hCaptcha secret','','password')
    captchaSecret.autocomplete='new-password'
    captchaSecret.placeholder=p.captcha_secret_set?'Secret saved':''
    f.append(push('Save registration challenge',async()=>{
      await post('/drop-settings',{action:'registration-captcha',site:captchaSite.value,secret:captchaSecret.value})
      captchaSecret.value=''
    }))
    const blocked=tag('textarea'),blockedLabel=tag('label','Email domains that cannot register, one per line')
    blocked.value=p.blocked_domains;blocked.rows=6;blockedLabel.append(blocked);f.append(blockedLabel)
    f.append(push('Save blocked email domains',()=>post('/drop-settings',{action:'blocked-domains',domains:blocked.value})))
    const purchase=field(f,'Token purchase URL',p.purchase_url,'url')
    const popup=field(f,'Open purchase link in a popup',p.purchase_popup,'checkbox')
    f.append(push('Save purchase link',()=>post('/drop-settings',{action:'purchase',url:purchase.value,popup:popup.checked})))
    for(const flow of data.drop.flows){
      const row=tag('div');const cost=field(row,flow.name+' · submission cost',a.prices[flow.id]??0,'number')
      row.append(push('Set cost',()=>post('/drop-settings',{action:'price',flow:flow.id,cost:+cost.value})));panel.append(row)
    }
    for(const user of a.users){
      const row=tag('div');row.className='item'
      row.append(tag('strong',user.name||user.email),tag('small',user.email))
      if(user.provider!=='forms')row.append(tag('small',data.drop.signInProviders?.[user.provider]?.name||user.provider))
      const enabled=field(row,'Enabled',user.enabled,'checkbox'),tokens=field(row,'Token balance',user.tokens,'number')
      row.append(push('Update account',()=>post('/drop-settings',{action:'user',id:user.id,enabled:enabled.checked,tokens:+tokens.value})));panel.append(row)
    }
    root.append(panel)
    if(data.drop.signInProviders){
      const settings=tag('details')
      settings.append(tag('summary','Single sign-on'))
      for(const [provider,cfg] of Object.entries(data.drop.signInProviders)){
        const group=tag('fieldset')
        group.append(tag('legend',provider==='custom'?'Custom OpenID Connect':cfg.name))
        const enabled=field(group,'Enabled',cfg.enabled,'checkbox')
        const name=provider==='custom'?field(group,'Provider name',cfg.name):null
        const authority=provider==='custom'?field(group,'Authority URL',cfg.authority,'url'):null
        const allowUnverified=provider==='custom'?field(group,'Allow unverified provider email',cfg.allow_unverified_email,'checkbox'):null
        const client=field(group,'Client ID',cfg.client)
        const secret=field(group,'Client secret','','password')
        secret.autocomplete='new-password'
        secret.placeholder=cfg.hasSecret?'Secret saved':''
        const clear=field(group,'Clear saved secret',false,'checkbox')
        group.append(push('Save '+(provider==='custom'?'custom provider':cfg.name),async()=>{
          await post('/drop-settings',{action:'sign-in-provider',provider,enabled:enabled.checked,
            name:name?.value??cfg.name,authority:authority?.value??'',client:client.value,
            secret:secret.value,clearSecret:clear.checked,
            ...(allowUnverified?{allow_unverified_email:allowUnverified.checked}:{})})
          secret.value=''
        }))
        settings.append(group)
      }
      root.append(settings)
    }
  }
  const host=document.querySelector('#portalAccount')
  if(!host)return
  const notice=tag('p')
  notice.id='uploadNotice'
  notice.setAttribute('role','status')
  notice.hidden=true
  document.querySelector('#error').before(notice)
  async function account(action,body){
    const res=await fetch('/account/'+action,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
    if(!res.ok)throw Error((await res.json()).error||'Account request failed')
    if(action==='register' && /^\/login(?:\/|$)/.test(location.pathname))location.replace('/'+location.hash)
    else await refresh()
  }
  function openSlideshow(images,selected){
    const dialog=tag('dialog'),picture=tag('img'),controls=tag('nav'),fallback=tag('p')
    fallback.className='slideshow-fallback'
    dialog.setAttribute('aria-label','Image slideshow')
    dialog.className='image-slideshow'
    let index=selected
    function show(offset){
      index=(index+offset+images.length)%images.length
      const job=images[index]
      fallback.textContent='Preview unavailable for '+job.name
      picture.alt=job.name
      picture.hidden=!job.image_available
      fallback.hidden=job.image_available
      if(job.image_available)picture.src='/my-image/'+job.id
      else picture.removeAttribute('src')
    }
    const previous=push('Previous',()=>show(-1)),next=push('Next',()=>show(1))
    previous.hidden=next.hidden=images.length<2
    const fullscreen=push('Full screen',async()=>{
      if(document.fullscreenElement)await document.exitFullscreen()
      else await document.documentElement.requestFullscreen()
    })
    fullscreen.hidden=!document.fullscreenEnabled
    const wasFullscreen=Boolean(document.fullscreenElement)
    controls.append(previous,next,fullscreen,push('Close',()=>dialog.close()))
    picture.onerror=()=>{
      picture.hidden=true
      fallback.hidden=false
    }
    dialog.append(picture,fallback,controls);document.body.append(dialog)
    dialog.onkeydown=e=>{
      if(e.key==='ArrowLeft'||e.key==='ArrowRight'){
        e.preventDefault();show(e.key==='ArrowLeft'?-1:1)
      }
    }
    dialog.onclose=()=>{
      if(!wasFullscreen&&document.fullscreenElement)document.exitFullscreen().catch(()=>{})
      dialog.remove()
    }
    show(0);dialog.showModal()
  }

  const themeChoice=document.querySelector(".theme-choice")
  const portalHeader=themeChoice.parentElement
  let refreshVersion=0, stream, captchaLoad, captchaWidget=null
  function loadCaptcha(){
    if(window.hcaptcha)return Promise.resolve(window.hcaptcha)
    if(!captchaLoad)captchaLoad=new Promise((resolve,reject)=>{
      const script=tag('script')
      const fail=()=>{
        clearTimeout(timeout)
        script.remove()
        delete window.noctifluxCaptchaReady
        reject(Error('Could not load the registration challenge.'))
      }
      const timeout=setTimeout(fail,15000)
      window.noctifluxCaptchaReady=()=>{
        clearTimeout(timeout)
        delete window.noctifluxCaptchaReady
        resolve(window.hcaptcha)
      }
      script.src='https://js.hcaptcha.com/1/api.js?onload=noctifluxCaptchaReady&render=explicit'
      script.onerror=fail
      document.head.append(script)
    }).catch(error=>{captchaLoad=null;throw error})
    return captchaLoad
  }
  function purchaseLink(label, url, popup){
    const link=tag('a',label)
    link.href=url
    link.target='_blank'
    link.rel='noopener noreferrer'
    if(popup)link.addEventListener('click',event=>{
      if(window.innerWidth<768 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey)return
      event.preventDefault()
      const width=600,height=700
      const left=Math.round((screen.width-width)/2),top=Math.round((screen.height-height)/2)
      window.open(link.href,'_blank',`popup,noopener,noreferrer,width=${width},height=${height},left=${left},top=${top},resizable=yes,scrollbars=yes`)
    })
    return link
  }
  async function refresh(){
    const version=++refreshVersion
    stream?.close()
    const loginPage=/^\/login(?:\/|$)/.test(location.pathname)
    const state=await(await fetch(loginPage?'/account?view=login':'/account')).json()
    if(version!==refreshVersion)return
    window.fileDropUpload=state.multipartUpload?state.formToken:null
    window.updateDropUploadLimits?.()
    notice.hidden=true
    const form=document.querySelector('#submission')
    document.querySelector('#published').onchange=null
    document.querySelector('#price').textContent=''
    portalHeader.append(themeChoice)
    form.parentElement.hidden=state.required&&!state.user
    if(captchaWidget!==null){
      window.hcaptcha.remove(captchaWidget)
      captchaWidget=null
    }
    host.replaceChildren()
    if(!state.required&&!state.user){host.hidden=true;return}
    host.hidden=false
    if(state.user && state.home?.trim()){
      const response=await fetch("/api/home")
      if(version!==refreshVersion)return
      if(response.redirected){location.replace('/login');return}
      const home=response.ok?await response.text():""
      if(version!==refreshVersion)return
      const frame=document.createElement('iframe')
      frame.setAttribute('sandbox','');frame.title='Home';frame.style.width='100%'
      frame.srcdoc='<meta http-equiv="Content-Security-Policy" content="default-src &apos;none&apos;; style-src &apos;unsafe-inline&apos;; img-src data:">'+home
      host.append(frame)
    }
    if(!state.user){
      const login=tag('form')
      login.id='form-login-form';login.action='/auth/forms';login.method='post'
      function credentials(form,prefix){
        const email=field(form,'Email','','email'),password=field(form,'Password','','password')
        email.name='email';email.id=prefix+'-email';email.placeholder='Enter your email'
        password.name='password';password.id=prefix+'-password';password.placeholder='Enter your password'
        email.required=password.required=true
        password.autocomplete=prefix==='login'?'current-password':'new-password'
        return {email,password}
      }
      const {email,password}=credentials(login,'login')
      login.append(tag('button','Sign in'))
      host.append(login)
      const sso=tag('form')
      sso.method='post';sso.action='/auth/external'
      const proof=tag('input')
      proof.type='hidden';proof.name='__RequestVerificationToken';proof.value=state.formToken
      sso.append(proof)
      for(const provider of state.signInProviders||[]){
        const button=tag('button','Sign in with '+provider.name)
        button.name='provider';button.value=provider.id
        sso.append(button)
      }
      if(state.signInProviders?.length)host.append(sso)
      const recovery=tag('form'),address=field(recovery,'Email','','email')
      recovery.hidden=true;address.required=true
      const resetNotice='If the provided email address is associated with an account, a password reset email has been sent.'
      recovery.append(tag('button','Reset password'),push('Back to login',()=>{
        recovery.hidden=true;login.hidden=false;sso.hidden=false;email.focus()
      }))
      login.append(push('Forgot Password?',()=>{
        login.hidden=true;sso.hidden=true;recovery.hidden=false;address.focus()
      }))
      recovery.onsubmit=async event=>{
        event.preventDefault()
        try{
          const response=await fetch('/auth/forgot-password',{method:'POST',body:new URLSearchParams({
            email:address.value,__RequestVerificationToken:state.formToken
          })})
          if(!response.ok)throw Error('Could not request a password reset.')
          recovery.hidden=true;login.hidden=false;sso.hidden=false;email.focus()
          document.querySelector('#error').textContent=resetNotice
        }catch(error){document.querySelector('#error').textContent=error.message}
      }
      host.append(recovery)
      if(state.allowRegistrations){
        const register=tag('form'),fields=credentials(register,'register')
        register.id='form-register';register.hidden=true
        const challenge=tag('div'),submit=tag('button','Register')
        const requirements=['At least '+state.minLength+' characters',state.digit?'a digit':'',state.mixed?'uppercase and lowercase':'',state.special?'a special character':''].filter(Boolean)
        register.append(tag('small',requirements.join(', ')),challenge,submit)
        challenge.hidden=!state.hCaptchaSiteId
        async function showRegistration(open){
          register.hidden=!open;login.hidden=open;sso.hidden=open
          document.querySelector('#error').textContent=''
          const activeEmail=open?fields.email:email
          activeEmail.focus()
          if(open&&state.hCaptchaSiteId&&captchaWidget===null){
            submit.disabled=true
            try{
              const sdk=await loadCaptcha()
              if(version===refreshVersion&&captchaWidget===null&&register.isConnected&&!register.hidden)
                captchaWidget=sdk.render(challenge,{sitekey:state.hCaptchaSiteId})
            }finally{submit.disabled=false}
          }
        }
        login.append(push('Register',()=>showRegistration(true)))
        register.append(push('Back to login',()=>showRegistration(false)))
        register.onsubmit=async event=>{
          event.preventDefault()
          submit.disabled=true
          try{
            const body=new URLSearchParams({
              email:fields.email.value,password:fields.password.value,__RequestVerificationToken:state.formToken
            })
            if(state.hCaptchaSiteId){
              const proof=captchaWidget===null?'':window.hcaptcha.getResponse(captchaWidget)
              if(!proof)throw Error('Complete the registration challenge.')
              body.set('h-captcha-response',proof)
            }
            const response=await fetch('/auth/register',{method:'POST',body})
            const message=await response.text()
            if(!response.ok)throw Error(message)
            email.autocomplete='off'
            showRegistration(false)
            if(/you can now log in/i.test(message)){
              email.value=fields.email.value
              password.value=fields.password.value
            }
            document.querySelector('#error').textContent=message||'If your email is valid, you will receive further instructions.'
          }
          catch(error){document.querySelector('#error').textContent=error.message}
          finally{
            if(captchaWidget!==null)window.hcaptcha.reset(captchaWidget)
            submit.disabled=false
          }
        }
        host.append(register)
      }
      login.onsubmit=async e=>{e.preventDefault();try{
        const response=await fetch('/auth/forms',{method:'POST',body:new URLSearchParams({
          email:email.value,password:password.value,__RequestVerificationToken:state.formToken
        })})
        if(!response.ok)throw Error(await response.text())
        if(location.pathname.startsWith('/login'))location.replace('/'+location.hash)
        else await refresh()
      }catch(err){document.querySelector('#error').textContent=err.message}}
      email.focus();return
    }
    const balanceLabel=state.user.tokens+' tokens'
    const balance=state.purchaseUrl
      ? purchaseLink(balanceLabel,state.purchaseUrl,state.purchaseInPopup)
      : tag('p',balanceLabel)
    const menu=tag('details'),name=state.user.name||state.user.email
    const initials=(state.user.name||'').trim().split(/ +/).slice(0,2).map(word=>word.charAt(0)).join('')
    const summary=tag('summary',initials||name)
    summary.setAttribute('aria-label','User menu for '+name)
    if(state.user.picture){
      const picture=tag('img')
      picture.alt=''
      picture.className='account-picture'
      picture.width=36;picture.height=36
      Object.assign(picture.style,{borderRadius:'50%',objectFit:'cover',verticalAlign:'middle'})
      picture.onload=()=>summary.replaceChildren(picture)
      picture.src=state.user.picture
    }
    menu.append(summary,tag('strong',name))
    host.append(balance,menu)
    const change=tag('details'),passwordForm=tag('form')
    change.append(tag('summary','Change password'),passwordForm)
    const current=field(passwordForm,'Current password','','password')
    const next=field(passwordForm,'New password','','password')
    const confirm=field(passwordForm,'Confirm new password','','password')
    current.autocomplete='current-password';next.autocomplete=confirm.autocomplete='new-password'
    current.required=next.required=confirm.required=true
    passwordForm.append(tag('button','Save password'))
    passwordForm.onsubmit=async event=>{
      event.preventDefault()
      try{
        if(next.value!==confirm.value)throw new Error('New passwords do not match')
        const response=await fetch('/api/change-password',{method:'POST',body:new URLSearchParams({
          currentPassword:current.value,newPassword:next.value,confirmPassword:confirm.value,
          __RequestVerificationToken:state.formToken
        })})
        if(!response.ok)throw new Error(response.headers.get('Content-Type')==='application/json'
          ? await response.json() : 'Password change failed')
        document.querySelector('#error').textContent=''
        await refresh()
      }
      catch(error){document.querySelector('#error').textContent=error.message}
    }
    if(state.user.provider==='forms')menu.append(change)
    if(state.purchaseUrl)menu.append(purchaseLink('Buy Tokens',state.purchaseUrl,state.purchaseInPopup))
    const logout=tag('a','Sign out')
    logout.href='/auth/logout'
    menu.append(themeChoice,logout)
    const select=document.querySelector('#published'),price=document.querySelector('#price')
    const files=tag('section');host.append(files)
    let lastHistory
    function renderHistory(history){
      const signature=JSON.stringify([select.value,history])
      if(signature===lastHistory)return
      lastHistory=signature
      files.replaceChildren()
      const slides=history.filter(job=>job.status==='Complete'&&job.preview_mode===1)
      for(const job of history){
        const p=tag('p',job.name+' · '+consoleLanguage.state(job.status)+' · '+job.cost+' tokens ')
        if(job.mime_type)p.append(document.createTextNode(job.mime_type+' '))
        const size=job.status==='Complete'?job.output_bytes:job.input_bytes
        if(size!=null)p.append(document.createTextNode(size.toLocaleString()+' bytes '))
        if(job.status==='Queued'||job.status==='Running'){
          p.append(push('Cancel',async()=>{
            const response=await fetch('/cancel/'+job.id,{method:'POST'})
            if(!response.ok)throw Error('This submission could not be canceled.')
            // The stream publishes the updated queue after cancellation.
          }))
        }
        if(job.status==='Complete'){
          const link=job.output_available ? tag('a','Download') : null
          if(link)link.href='/download/'+job.id
          if(job.preview_mode){
            const thumbnail=job.preview_mode===2
            const previewAvailable=thumbnail?job.thumbnail_available:job.image_available
            let preview=tag('span','Preview unavailable')
            if(previewAvailable){
              const image=tag('img')
              image.loading='lazy';image.alt=job.name
              image.style.maxWidth=thumbnail?'8rem':'100%';image.style.height='auto'
              image.src=(thumbnail?'/thumbnail/':'/my-image/')+job.id
              const fallback=preview
              image.onerror=()=>image.replaceWith(fallback)
              preview=image
            }
            if(thumbnail){
              if(link)link.prepend(preview)
              else p.append(preview)
            }else{
              const open=push('',()=>openSlideshow(slides,slides.indexOf(job)))
              open.setAttribute('aria-label','View '+job.name)
              open.className='history-image-preview'
              open.append(preview)
              p.append(open)
            }
          }
          p.append(link||document.createTextNode('Output unavailable'))
        }
        files.append(p)
      }
    }
    const page=crypto.randomUUID()
    const connection=new EventSource('/sse?uid='+page)
    stream=connection
    const watching=()=>stream===connection&&version===refreshVersion
    let selection=Promise.resolve()
    function selectFlow(){
      const uid=select.selectedOptions[0]?.dataset.uid
      selection=selection.then(async()=>{
        if(!uid || !watching() || connection.readyState!==EventSource.OPEN ||
           uid!==select.selectedOptions[0]?.dataset.uid)return
        const response=await fetch('/api/rflow/'+encodeURIComponent(uid)+'/'+page)
        if(response.redirected&&watching()){await refresh();return}
        if(!response.ok&&watching()&&uid===select.selectedOptions[0]?.dataset.uid)
          throw Error('Could not load live status for this blueprint.')
      }).catch(error=>{
        if(watching())document.querySelector('#error').textContent=error.message
      })
    }
    function watchFlow(){
      files.replaceChildren()
      lastHistory=undefined
      price.textContent=(state.prices[select.value]||0)+' tokens per submission'
      selectFlow()
    }
    connection.onopen=selectFlow
    connection.addEventListener('token-count',event=>{
      if(watching())balance.textContent=event.data+' tokens'
    })
    connection.addEventListener('custom',event=>{
      if(!watching())return
      const message=/^toast-(success|info|warning|error): (.+)$/.exec(event.data)
      if(!message)return
      notice.dataset.severity=message[1]
      notice.textContent=message[2]
      notice.hidden=false
    })
    connection.addEventListener('flow-state',event=>{
      if(!watching())return
      const update=JSON.parse(event.data)
      if(String(update.flow)!==select.value)return
      price.textContent=update.price+' tokens per submission'
      renderHistory(update.history)
    })
    connection.onerror=async()=>{
      if(!watching()||connection.readyState!==EventSource.CLOSED)return
      try{
        const response=await fetch('/account')
        if(!response.ok || !watching())return
        if(!(await response.json()).user&&watching())await refresh()
      }catch(error){
        if(watching())document.querySelector('#error').textContent=error.message
      }
    }
    connection.addEventListener('signout',()=>{
      if(watching())refresh().catch(error=>document.querySelector('#error').textContent=error.message)
    })
    select.onchange=watchFlow
    watchFlow()
  }
  window.refreshDropAccount=refresh
  refresh().catch(e=>document.querySelector('#error').textContent=e.message)
})()
