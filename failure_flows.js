(() => {
 const feedback=document.createElement('small')
 feedback.setAttribute('role','status')
 let last=''
 window.renderFailures=data=>{
  const host=document.getElementById('failures');const fs=data.failures;if(!host||!fs)return
  const state=JSON.stringify(fs);if(state===last)return;last=state
  async function editGraph(flow){
   try{
    if(flow){
     const response=await fetch('/failure-graph/'+flow.id)
     const state=await response.json()
     if(!response.ok)throw Error(state.error||'Unable to load the handler graph.')
     if(state.document.read_only)throw Error('This failure blueprint is read-only.')
     location.href='/blueprints/editor#'+state.document.id
    }else{
     location.href='/blueprints/editor#new:failure'
    }
    feedback.textContent=''
   }catch(e){feedback.textContent=e.message}
  }
  async function editActions(flow){
   const modal=document.createElement('dialog'),name=document.createElement('input'),steps=document.createElement('textarea'),defaultBox=document.createElement('input')
   const field=(title,input)=>{const l=make('label',title);l.append(input);return l}
   name.value=flow?.name||'';steps.rows=7;steps.style.width='100%'
   steps.value=JSON.stringify(flow?.steps||[{action:'Notify',message:'{FlowName} failed for {Filename} at {FailedElement}: {FailureReason}'}],null,2)
   defaultBox.type='checkbox';defaultBox.checked=!!flow?.is_default;defaultBox.style.width='auto'
   const error=make('p','')
   modal.append(make('h2',flow?'Edit failure handler':'New failure handler'),field('Name',name),field('Default for failed jobs',defaultBox),
    field('Failure actions (JSON)',steps),make('small','Actions include Log, Notify, Apprise, Discord, Gotify, Pushbullet, Pushover, Telegram, ntfy, Slack, Teams and Matrix. Available variables: {FailedElement}, {FlowName}, {FailureReason}, {Filename}, {JobId}'),error,
    consoleShell.foot(actionButton('Cancel',()=>modal.close()),actionButton('Save',async()=>{try{
     const obj={name:name.value,default:defaultBox.checked,steps:JSON.parse(steps.value)}
     if(flow)obj.id=flow.id;await post('/failures',obj);modal.close()
    }catch(e){error.textContent=e.message}})))
   document.body.append(modal);modal.onclose=()=>modal.remove();modal.showModal()
  }
  async function showRevisions(flow){
   const response=await fetch('/failure-revisions/'+flow.id)
   if(!response.ok)throw Error('Unable to load failure handler revisions.')
   const revisions=await response.json(),stamp=JSON.parse(response.headers.get('ETag'))
   const dialog=document.createElement('dialog')
   dialog.append(make('h2',flow.name+' revisions'))
   let others=[],restore=null
   if(!revisions.length)dialog.append(make('p','No earlier revisions.'))
   else{
    const select=document.createElement('select'),source=make('pre','')
    select.setAttribute('aria-label','Handler revision')
    for(let i=revisions.length-1;i>=0;i--){
     const doc=revisions[i],option=make('option',String(doc.name||flow.name)+' · '+(doc.revision?'Revision '+doc.revision:'Version '+(i+1)))
     option.value=String(i);select.append(option)
    }
    const display=()=>{source.textContent=JSON.stringify(revisions[Number(select.value)],null,2)}
    select.onchange=display;display()
    const error=make('p','')
    error.setAttribute('role','alert')
    const compare=actionButton('Compare with current',async()=>{
     try{
      const previous=revisions[Number(select.value)]
      let current
      if(previous.steps){
       const res=await fetch('/failure-export/'+flow.id)
       const body=await res.json()
       if(!res.ok)throw Error(body.error||'Unable to export the current handler.')
       current=body
      }else{
       const res=await fetch('/api?jobs=view')
       if(!res.ok)throw Error('Unable to load the current handler.')
       const active=(await res.json()).failures.flows.find(f=>f.id===flow.id)
       if(!active)throw Error('The handler was deleted.')
       current={Name:active.name,Steps:active.steps}
      }
      showText('Changes since selected revision',compareDefinitions(previous,current))
     }catch(e){error.textContent=e.message}
    })
    others=[compare]
    restore=actionButton('Restore',async()=>{
     try{
      await post('/failures',{action:'restore',id:flow.id,index:Number(select.value),stamp})
      dialog.close();feedback.textContent='Failure handler revision restored.'
     }catch(e){error.textContent=e.message}
    })
    dialog.append(select,source,error)
   }
   dialog.append(consoleShell.foot(actionButton('Close',()=>dialog.close()),restore,...others))
   dialog.onclose=()=>dialog.remove();document.body.append(dialog);dialog.showModal()
  }
  const handlers=make('section',''),messages=make('section',''),top=[]
  if(consoleArea(data,'Flows',data.role==='admin')){
   const upload=document.createElement('input');upload.type='file';upload.accept='.json,application/json';upload.hidden=true
   upload.onchange=async()=>{try{
    const document=JSON.parse(await upload.files[0].text())
    const response=await fetch('/failures',{method:'POST',headers:{'Content-Type':'application/json'},
     body:JSON.stringify({action:'import',document})})
    const result=await response.json()
    if(!response.ok)throw Error(result.error||'Import failed')
    feedback.textContent=result.result==='unchanged'?'This version was already imported.':'Failure handler imported.'
    await refresh()
   }catch(e){feedback.textContent=e.message}finally{upload.value=''}}
   top.push(actionButton('Import handler',()=>upload.click()),actionButton('New simple handler',()=>editActions(null)),actionButton('New handler',()=>editGraph(null)))
   top.at(-1).className='hot'
   handlers.append(upload)
  }
  handlers.prepend(consoleShell.head('Failure handlers',...top))
  handlers.append(feedback)
  const defaultCount=fs.flows.filter(flow=>flow.is_default).length
  for(const f of fs.flows){
   const detail=f.active_default?'Default':f.is_default?(f.enabled?'Marked default':'Marked default · Disabled'):(f.enabled?'Available':'Disabled')
   const row=item(f.name,detail)
   if(consoleArea(data,'Flows',data.role==='admin'))row.append(
    actionButton('Open in editor',()=>editGraph(f)),actionButton('Edit as text',()=>editActions(f)))
   if(consoleArea(data,'Flows',data.role==='admin'))row.append(actionButton('Export',async()=>{
    try{await exportDefinition(f,'/failure-export/')}catch(e){row.append(make('small',e.message))}
   }))
   if(consoleArea(data,'Flows',data.role==='admin')){
    if(consoleArea(data,'Revisions')) row.append(actionButton('Revisions',async()=>{
     try{await showRevisions(f)}catch(e){row.append(make('small',e.message))}
    }))
    row.append(actionButton('Duplicate',()=>post('/failures',{action:'duplicate',id:f.id})))
    if(!f.is_default||defaultCount>1)row.append(actionButton('Make default',()=>post('/failures',{action:'default',id:f.id})))
    const remove=actionButton('Delete',()=>{
     if(window.confirm('Delete the failure handler “'+f.name+'”?'))return post('/failures',{action:'delete',id:f.id})
    })
    remove.disabled=Boolean(f.used_by?.length)
    row.append(remove)
   }
   if(f.used_by?.length)row.append(make('small','In use by '+f.used_by.map(caller=>caller.name).join(', ')))
   if(f.configuration?.length)row.append(make('small',f.configuration.join(', ')))
   handlers.append(consoleShell.line(row))
  }
  if(!fs.flows.length)handlers.append(make('small','No failure handlers yet. Without one, a failed job waits in the queue until you look at it.'))
  if(consoleArea(data,'Flows',data.role==='admin') && fs.deleted?.length){
   const deleted=document.createElement('details')
   deleted.append(make('summary','Deleted failure handlers'))
   for(const handler of fs.deleted){
    const row=item(handler.name,handler.deleted+' UTC')
    row.append(actionButton('Recover',()=>post('/failures',{action:'recover',id:handler.id})))
    deleted.append(consoleShell.line(row))
   }
   handlers.append(deleted)
  }
  host.replaceChildren(handlers,messages)
  messages.append(consoleShell.head('Notifications'))
  if(!fs.notifications.length)messages.append(make('small','No notifications yet.'))
  for(const n of fs.notifications){
   const row=item(n.title || n.message,[n.severity,n.created+' UTC'].filter(Boolean).join(' · '))
   if(n.title && n.message)row.append(make('p',n.message))
   const actions=JSON.parse(n.actions || '{}')
   for(const [path,label] of [[actions.url,'View details'],[actions.actionurl,actions.actionlabel],
       [actions.secondaryactionurl,actions.secondaryactionlabel]]){
    if(path && label){
     const action=make('a',label)
     action.href=path
     row.append(action)
    }
   }
   if(!n.seen && consoleArea(data,'Flows',data.role==='admin'))row.append(actionButton('Mark read',()=>post('/failures',{action:'read',id:n.id})))
   host.append(row)
  }
  for(const entry of fs.deliveries||[])host.append(make('p',entry.provider+' · '+consoleLanguage.state(entry.status)+' · Run '+entry.run))

 }
})()
