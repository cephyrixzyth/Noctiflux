(() => {
  const el=(tag,text)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;return n}
  const button=(label,fn)=>{const b=el('button',label);b.type='button';b.onclick=fn;return b}
  const pick=(s,options,value)=>{s.append(...options.map(o=>new Option(o,o)));s.value=value}
  function input(parent,label,tag,value=''){
    const l=el('label',label),f=el(tag);f.value=value;l.append(f);parent.append(l);return f
  }
  async function api(data){
    const res=await fetch('/webhooks',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)})
    if(!res.ok)throw Error((await res.json().catch(()=>({}))).error||'Webhook request failed')
    const result=await res.json()
    if(!['history','repository','preview-webhook'].includes(data.action)) await refresh()
    return result
  }
  function modal(title){
    const d=el('dialog'),heading=el('h2',title),error=el('p')
    d.append(heading);document.body.append(d);d.addEventListener('close',()=>d.remove())
    d.style.width='min(680px,94vw)';d.style.maxHeight='85vh';error.setAttribute('role','alert')
    return {d,error}
  }
  function secret(value,title='Webhook credential'){
    const {d}=modal(title)
    d.append(el('p','Copy this credential for the calling service.'))
    const f=input(d,'Credential','input',value);f.readOnly=true
    d.append(consoleShell.foot(null,button('Done',()=>d.close())));d.showModal();f.select()
  }
  function edit(h={}){
    const {d,error}=modal(h.id?'Edit webhook':'New webhook'),form=el('form');d.append(form)
    const name=input(form,'Name','input',h.name),route=input(form,'Route under /webhook/','input',h.route)
    name.required=route.required=true
    const desc=input(form,'Description','input',h.description)
    const method=input(form,'HTTP method','select');pick(method,['GET','POST','PUT','DELETE'],h.method||'POST')
    const mode=input(form,'Response','select');pick(mode,['None','Text','JSON'],h.mode||'None')
    const timeout=input(form,'Timeout in seconds','input',h.timeout||30);timeout.type='number';timeout.min=1;timeout.max=300
    const auth=input(form,'Authentication','select');pick(auth,['Token','Signature','None'],h.auth||'Token')
    const sig=el('div');form.append(sig)
    const header=input(sig,'Signature header','input',h.signatureHeader||'X-Signature')
    const alg=input(sig,'HMAC algorithm','select');pick(alg,['SHA-1','SHA-256','SHA-512'],h.algorithm||'SHA-256')
    const ips=input(form,'Allowed IPs · one address, range, wildcard or CIDR per line','textarea',(h.ips||[]).join('\n'))
    const origins=input(form,'Outbound HTTP origins · one scheme, host and optional port per line','textarea',(h.httpOrigins||[]).join('\n'))
    origins.placeholder='http://sonarr:8989'
    const code=input(form,'JavaScript','textarea',h.code??'return noctiflux.status();');code.rows=9
    const help=input(form,'Help (Markdown source)','textarea',h.help)
    const enabled=input(form,'Enabled','input');enabled.type='checkbox';enabled.style.width='auto';enabled.checked=h.enabled??true
    function fields(){sig.hidden=auth.value!=='Signature';timeout.disabled=mode.value==='None'}
    auth.onchange=mode.onchange=fields;fields()
    const footer=el('footer'),save=el('button','Save');save.className='hot'
    footer.append(button('Cancel',()=>d.close()),save);form.append(error,footer)
    form.onsubmit=async e=>{e.preventDefault();save.disabled=true
      try{
        const result=await api({action:'save',id:h.id,name:name.value,route:route.value,description:desc.value,
          method:method.value,mode:mode.value,timeout:Number(timeout.value),auth:auth.value,algorithm:alg.value,
          signatureHeader:header.value,ips:ips.value.split(/\n/).map(x=>x.trim()).filter(Boolean),code:code.value,
          httpOrigins:origins.value.split(/\n/).map(x=>x.trim()).filter(Boolean),
          help:help.value,enabled:enabled.checked})
        d.close();if(result.credential)secret(result.credential)
      }catch(err){error.textContent=err.message}finally{save.disabled=false}}
    d.showModal()
  }
  async function history(h,id){
    const {d,error}=modal('Webhook run'),out=el('pre');out.style.cssText='white-space:pre-wrap;overflow-wrap:anywhere'
    d.append(out,error,consoleShell.foot(button('Close',()=>d.close())));d.showModal()
    try{const result=await api({action:'history',id:h.id,run:id});out.textContent=JSON.stringify(result,null,2)}
    catch(err){error.textContent=err.message}
  }
  async function webhookRepository(){
    const {d,error}=modal('Shared webhooks'),list=el('div'),status=el('p')
    const file=input(d,'Webhook package','input');file.type='file';file.accept='.json,application/json'
    status.setAttribute('role','status')
    const load=button('Import',async()=>{
      const selected=file.files[0]
      if(!selected)return
      await attempt(load,async()=>{
        if(selected.size>1048576)throw Error('Maximum webhook package size is 1 MB')
        await importPackage({document:JSON.parse(await selected.text())})
      })
    })
    load.disabled=true
    file.onchange=()=>{load.disabled=file.files.length===0}
    d.append(list,error,status,consoleShell.foot(button('Close',()=>d.close()),load));d.showModal()
    try{
      const entries=await api({action:'repository'})
      list.replaceChildren(...entries.map(item=>{
        const card=el('div');card.className='item';card.append(el('strong',item.name))
        const version=input(card,'Version','select')
        pick(version,item.versions.map(row=>row.version),item.versions[0].version)
        const preview=button('Preview',()=>attempt(preview,async()=>{
          const selection={item:item.id,version:Number(version.value)}
          const document=await api({action:'preview-webhook',...selection})
          previewPackage(document,selection)
        }))
        card.append(preview);return card
      }))
      if(!entries.length)list.append(el('p','No shared webhooks yet.'))
    }catch(err){error.textContent=err.message}

    async function attempt(control,work){
      control.disabled=true;error.textContent='';status.textContent=''
      try{await work()}catch(err){error.textContent=err.message}finally{control.disabled=false}
    }
    async function importPackage(selection){
      const result=await api({action:'import-webhook',...selection})
      status.textContent=(result.updated?'Updated ':'Imported ')+'/webhook/'+result.route
      if(result.credential)secret(result.credential)
    }
    function previewPackage(document,selection){
      const {d:preview,error:previewError}=modal(document.name)
      const code=el('pre',document.webhook.code);code.style.whiteSpace='pre-wrap'
      const download=button('Download',()=>{
        const objectUrl=URL.createObjectURL(new Blob([JSON.stringify(document,null,2)],{type:'application/json'}))
        const link=el('a');link.href=objectUrl;link.download='webhook.json';link.click()
        setTimeout(()=>URL.revokeObjectURL(objectUrl),1000)
      })
      const install=button('Import',async()=>{
        install.disabled=true
        try{await importPackage(selection);preview.close()}catch(err){previewError.textContent=err.message}
        finally{install.disabled=false}
      })
      preview.append(el('p',document.description),el('p',document.webhook.method+' /webhook/'+document.webhook.route))
      if(document.help)preview.append(el('p',document.help))
      preview.append(code,previewError,consoleShell.foot(button('Close',()=>preview.close()),install,download));preview.showModal()
    }
  }
  async function fenrusSettings(){
    const {d,error}=modal('Fenrus dashboard'), form=el('form')
    const url=input(form,'Dashboard URL','input');url.readOnly=true
    const enabled=input(form,'Enabled','input');enabled.type='checkbox';enabled.style.width='auto'
    const token=input(form,'Existing token (optional)','input');token.type='password';token.autocomplete='new-password'
    const save=el('button','Save'),rotate=button('Replace token',()=>send(true))
    const show=button('Show token',async()=>{
      show.disabled=true;error.textContent=''
      try{
        const result=await request({showToken:true})
        if(result.token)secret(result.token,'Fenrus token')
      }catch(err){error.textContent=err.message}
      finally{show.disabled=false}
    })
    save.type='submit'
    form.append(error,consoleShell.foot(button('Close',()=>d.close()),save,show,rotate));d.append(form)
    enabled.disabled=token.disabled=save.disabled=rotate.disabled=show.disabled=true
    d.showModal()

    async function read(response){
      const result=await response.json().catch(()=>({}))
      if(!response.ok)throw Error(result.error||'Fenrus settings are unavailable')
      return result
    }
    async function request(options){
      return read(await fetch('/fenrus-settings',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify(options)}))
    }
    try{
      const current=await read(await fetch('/fenrus-settings',{cache:'no-store'}))
      url.value=location.origin+current.route;enabled.checked=current.enabled
      enabled.disabled=token.disabled=save.disabled=false
      show.disabled=rotate.disabled=!current.hasToken
      form.onsubmit=e=>{e.preventDefault();send(false)}
    }catch(err){error.textContent=err.message}

    async function send(rotating){
      if(rotating&&!confirm('Replace the token used by your Fenrus dashboard?'))return
      const canRotate=!rotate.disabled,canShow=!show.disabled
      save.disabled=rotate.disabled=show.disabled=true;error.textContent=''
      const options={enabled:enabled.checked,rotate:rotating}
      if(!rotating&&token.value)options.token=token.value
      try{
        const result=await request(options)
        d.close()
        if(result.token)secret(result.token,'Fenrus token')
      }catch(err){error.textContent=err.message}
      finally{save.disabled=false;rotate.disabled=!canRotate;show.disabled=!canShow}
    }
  }
  function editAddress(a={}){
    const {d,error}=modal(a.uid?'Edit address':'New address'),form=el('form');d.append(form)
    const name=input(form,'Name','input',a.name);name.required=true
    const url=input(form,a.uid?'Address (leave empty to keep '+a.host+'/…)':'Address','input');url.type='url';url.required=!a.uid;url.placeholder='https://example.org/hook'
    const secret=input(form,a.hasSecret?'Secret for the signature (leave empty to keep it)':'Secret for the signature (optional)','input');secret.type='password';secret.autocomplete='new-password'
    const headers=input(form,'More headers · one "Name: value" per line'+(a.headers?.length?' (leave empty to keep '+a.headers.join(', ')+')':' (optional)'),'textarea')
    headers.placeholder='Authorization: Bearer …'
    const footer=el('footer'),save=el('button','Save');save.className='hot'
    footer.append(button('Cancel',()=>d.close()),save);error.setAttribute('role','alert');form.append(error,footer)
    form.onsubmit=async e=>{e.preventDefault();save.disabled=true
      try{
        const lines=headers.value.split(/\n/).map(x=>x.trim()).filter(Boolean)
        if(lines.some(x=>x.indexOf(':')<1))throw Error('Write each header as "Name: value"')
        await api({action:'save-address',uid:a.uid,name:name.value,url:url.value||undefined,secret:secret.value||undefined,
          headers:lines.length?Object.fromEntries(lines.map(x=>[x.slice(0,x.indexOf(':')).trim(),x.slice(x.indexOf(':')+1).trim()])):undefined})
        d.close()
      }catch(err){error.textContent=err.message}finally{save.disabled=false}}
    d.showModal()
  }
  function addressRow(a){
    const card=el('div'),error=el('p'),last=a.deliveries[0];card.className='item';error.setAttribute('role','alert')
    const run=(control,data)=>async()=>{control.disabled=true;error.textContent='';try{await api({uid:a.uid,...data})}catch(err){error.textContent=err.message}finally{control.disabled=false}}
    const attempt=button('Send a test'),remove=button('Delete')
    attempt.onclick=run(attempt,{action:'try-address'})
    remove.onclick=()=>confirm('Delete '+a.name+'?')&&run(remove,{action:'remove-address'})()
    card.append(el('strong',a.name),el('small',[a.host,a.hasSecret?'Signed':'Not signed',...a.headers].join(' · ')),button('Edit',()=>editAddress(a)),attempt,remove,error)
    if(a.deliveries.length){
      const runs=el('details');runs.append(el('summary','Events · latest 20'))
      for(const x of a.deliveries)runs.append(el('p',[new Date(x.created*1000).toLocaleString(),x.event,x.status,x.attempts>1&&x.attempts+' attempts',x.detail].filter(Boolean).join(' · ')))
      card.append(runs)
    }
    return consoleShell.line(card,last?{Delivered:['Working','good'],Failed:['Last event failed','bad'],Waiting:['Sending','busy']}[last.status]:['Not used yet','off'])
  }
  let prev='', prevAddresses='', list, addresses, fenrusButton
  window.renderWebhooks=data=>{
    const host=document.getElementById('webhooks')
    if(!host)return
    if(!consoleArea(data,'Webhooks',data.role==='admin')){
      if(host.dataset.access!=='restricted')host.replaceChildren(el('p','Administrator access is required to manage webhooks.'))
      host.dataset.access='restricted';list=null;prev=prevAddresses='';return
    }
    if(host.dataset.access==='restricted')host.replaceChildren()
    delete host.dataset.access
    if(!Array.isArray(data.webhooks))return
    if(!list){
      list=el('div');fenrusButton=button('Fenrus dashboard',fenrusSettings)
      const incoming=el('section'),outgoing=el('section'),make=button('New webhook',()=>edit())
      make.className='hot'
      incoming.append(consoleShell.head('Incoming webhooks',fenrusButton,button('Shared webhooks',webhookRepository),make),list)
      addresses=el('div')
      const about=el('p','Tell other programs when a file is added, starts, succeeds or fails. Add the address here, then choose it in a task with the action Send event.')
      about.className='guard-about'
      outgoing.append(consoleShell.head('Outgoing events',button('New address',()=>editAddress())),about,addresses)
      host.append(incoming,outgoing)
    }
    const known=JSON.stringify(data.eventAddresses||[])
    if(known!==prevAddresses){
      const open=addresses.querySelector('details[open]')?.closest('.item')?.querySelector('strong')?.textContent
      prevAddresses=known
      addresses.replaceChildren(...(data.eventAddresses||[]).map(addressRow))
      for(const row of addresses.querySelectorAll('.item'))if(open&&row.querySelector('strong').textContent===open)row.querySelector('details').open=true
      if(!data.eventAddresses?.length)addresses.append(el('small','No addresses yet.'))
    }
    fenrusButton.hidden=data.role!=='admin'
    const version=JSON.stringify(data.webhooks);if(version===prev)return;prev=version
    list.replaceChildren(...data.webhooks.map(h=>{
      const card=el('div');card.className='item'
      card.append(el('strong',h.name),el('small',[h.method,location.origin+'/webhook/'+h.route,h.auth,h.mode].join(' · ')),
        button('Edit',()=>edit(h)))
      const error=el('p');error.setAttribute('role','alert')
      const share=button('Share',async()=>{
        share.disabled=true;error.textContent=''
        try{await api({action:'share-webhook',id:h.id});await webhookRepository()}
        catch(err){error.textContent=err.message}finally{share.disabled=false}
      })
      card.append(share)
      if(h.auth!=='None')card.append(button('Replace credential',async()=>{
        if(!confirm('Replace this webhook credential?'))return
        try{const r=await api({action:'rotate',id:h.id});secret(r.credential)}catch(e){error.textContent=e.message}
      }))
      card.append(button('Delete',async()=>{if(!confirm('Delete '+h.name+' and its run history?'))return
        try{await api({action:'delete',id:h.id})}catch(e){error.textContent=e.message}}),error)
      if(h.runs.length){
        const runs=el('details');runs.append(el('summary','Run history · latest 20'))
        for(const run of h.runs){
          const state=run.importedSuccess==null ? (run.status||'Running') : (run.importedSuccess?'Succeeded':'Failed')
          runs.append(button(new Date(run.started*1000).toLocaleString()+' · '+state,()=>history(h,run.id)))
        }
        card.append(runs)
      }card.append(window.auditObjectButton('Webhook',h.id))
      return consoleShell.line(card,h.enabled?['Enabled','good']:['Disabled','off'])
    }))
    if(!data.webhooks.length)list.append(el('small','No webhooks yet.'))
  }
})()
