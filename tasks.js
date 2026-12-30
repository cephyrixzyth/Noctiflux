(() => {
  const el=(tag,text)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=text;return e}
  const button=(text,click)=>{const b=el('button',text);b.type='button';b.onclick=click;return b}
  function field(form,text,type){
    const wrap=el('label',text),input=el(type)
    wrap.append(input);form.append(wrap);return input
  }
  function menu(control, list, value){
    control.replaceChildren(...list.map(([name,id])=>new Option(name,id)))
    if(value!==undefined)control.value=value
  }
  const schedulePresets=[['Hourly',1],['Every 3 hours',3],['Every 6 hours',6],['Every 12 hours',12],['Daily',24]]
    .map(([name,hours])=>({name,id:String(hours),mask:('1'+'0'.repeat(hours*4-1)).repeat(168/hours)}))
  const presetFor=mask=>schedulePresets.find(preset=>preset.mask===mask)
  const quarterLabel=quarter=>String(Math.floor(quarter/4)).padStart(2,'0')+':'+String(quarter%4*15).padStart(2,'0')
  const quarterTimes=value=>value.split(',').map(x=>x.trim()).filter(Boolean)
  const languages=['JavaScript','Shell','Batch','PowerShell']
  const extensions=['.js','.sh','.bat','.ps1']
  let state, refs, last=''
  function runWindow(title){
    const dialog=el('dialog'),heading=el('h2',title),close=button('Close',()=>dialog.close())
    dialog.setAttribute('aria-label',title)
    dialog.style.width='min(680px,94vw)'
    dialog.style.maxHeight='90vh'
    dialog.style.boxSizing='border-box'
    dialog.style.overflow='auto'
    const end=consoleShell.foot(close)
    dialog.append(heading,end)
    dialog.addEventListener('close',()=>dialog.remove(),{once:true})
    document.body.append(dialog)
    dialog.showModal()
    return [dialog,end]
  }
  const outcome=run=>run.success?'Complete':'Failed'
  const runValue=run=>run.returnValue==null?'':String(run.returnValue)
  function showRun(name,run){
    const [dialog,close]=runWindow(name)
    const fields=el('p',[outcome(run),run.runAt,runValue(run)].filter(Boolean).join(' · '))
    dialog.insertBefore(fields,close)
    if(run.log){
      const log=el('pre',run.log)
      log.style.cssText='white-space:pre-wrap;overflow-wrap:anywhere;max-height:55vh;overflow:auto'
      dialog.insertBefore(log,close)
    }
  }
  async function runHistory(task){
    const response=await fetch('/tasks/history/'+task.id)
    if(!response.ok)throw Error('Could not load task history ('+response.status+')')
    const {name,runs}=await response.json()
    const [dialog,close]=runWindow(name+' run history')
    if(!runs.length){
      dialog.insertBefore(el('p','No runs yet.'),close)
      return
    }
    const table=el('table'),header=el('thead'),columns=el('tr'),body=el('tbody')
    columns.append(...['Started','Status','Result','Log'].map(label=>el('th',label)))
    header.append(columns);table.append(header,body)
    for(const run of runs){
      const row=el('tr'),log=el('td')
      if(run.log)log.append(button('View log',()=>showRun(name,run)))
      row.append(el('td',run.runAt||''),el('td',outcome(run)),el('td',runValue(run)),log)
      body.append(row)
    }
    dialog.insertBefore(table,close)
  }
  function scriptEditor(script={}){
    const dialog=el('dialog'),form=el('form'),error=el('p')
    dialog.append(form);document.body.append(dialog)
    form.append(el('h2',script.uid?'Edit script':'New script'))
    const name=field(form,'Name','input');name.value=script.name||'';name.required=true;name.maxLength=200
    const kind=field(form,'Script type','select')
    menu(kind,[['System',1],['Blueprint',0],['Shared',2]],script.type??1)
    kind.disabled=!!script.uid
    const language=field(form,'Language','select')
    language.setAttribute('aria-label','Language')
    menu(language,languages.map((name,index)=>[name,index]),script.language??0)
    const code=field(form,'Script source','textarea');code.rows=10;code.value=script.code||'';code.required=true
    const parameters=field(form,'Parameters (JSON)','textarea');parameters.rows=3
    parameters.value=JSON.stringify(script.parameters||[],null,2)
    const outputs=field(form,'Output labels, one per line','textarea');outputs.rows=3
    outputs.value=(script.outputs||[]).map(item=>item.value).join('\n')
    const visibility=()=>{
      parameters.parentElement.hidden=kind.value!=='0'||language.value!=='0'
      outputs.parentElement.hidden=kind.value!=='0'
      language.parentElement.hidden=kind.value==='2'
    }
    kind.onchange=language.onchange=visibility;visibility()
    const footer=el('footer'),save=el('button','Save');save.className='hot'
    footer.append(button('Cancel',()=>dialog.close()),save);form.append(error,footer);error.setAttribute('role','alert')
    form.onsubmit=async event=>{
      event.preventDefault();save.disabled=true
      try{
        const model={uid:script.uid,name:name.value,code:code.value,type:Number(kind.value),language:kind.value==='2'?0:Number(language.value),
          author:script.author,description:script.description,help:script.help}
        if(kind.value==='0'){
          model.parameters=language.value==='0'?JSON.parse(parameters.value):script.parameters||[]
          model.outputs=outputs.value.split('\n').map(line=>line.trim()).filter(Boolean)
            .map((value,index)=>({key:index+1,value}))
        }
        await post('/system-scripts',model)
        dialog.close()
      }catch(err){error.textContent=err.message}finally{save.disabled=false}
    }
    dialog.addEventListener('close',()=>dialog.remove());dialog.showModal()
  }
  function importScript(){
    const dialog=el('dialog'),form=el('form'),error=el('p')
    dialog.append(form);document.body.append(dialog)
    form.append(el('h2','Import script'))
    const file=field(form,'Script file','input');file.type='file';file.required=true
    const kind=field(form,'Script type','select');menu(kind,[['Blueprint',0],['System',1],['Shared',2]],0)
    kind.onchange=()=>{file.accept=kind.value==='2'?'.js':extensions.join(',')}
    kind.onchange()
    const footer=el('footer'),save=el('button','Import');save.className='hot'
    footer.append(button('Cancel',()=>dialog.close()),save);form.append(error,footer);error.setAttribute('role','alert')
    form.onsubmit=async event=>{
      event.preventDefault();save.disabled=true
      try{
        const source=file.files[0]
        await post('/system-scripts',{action:'import',type:Number(kind.value),filename:source.name,code:await source.text()})
        dialog.close()
      }catch(err){error.textContent=err.message}finally{save.disabled=false}
    }
    dialog.addEventListener('close',()=>dialog.remove());dialog.showModal()
  }
  function quarterSchedule(mask){
    const slots=Array.from({length:672},(_,i)=>mask?.[i]==='1'?'1':'0')
    let edited=false
    const panel=el('div'),day=field(panel,'Day','select'),grid=el('div')
    const days=['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday']
    menu(day,days.map((label,index)=>[label,index]),0)
    grid.style.cssText='max-height:260px;overflow:auto'
    panel.append(grid)
    function render(){
      const index=Number(day.value),rows=[]
      for(let hour=0;hour<24;hour++){
        const row=el('div'),first=hour*4
        row.style.cssText='display:grid;grid-template-columns:3.5rem repeat(4,minmax(2.5rem,1fr));align-items:center;gap:4px'
        row.append(el('strong',quarterLabel(first)))
        for(let minute=0;minute<4;minute++){
          const quarter=first+minute,key=index*96+quarter,label=el('label'),box=el('input')
          box.type='checkbox';box.checked=slots[key]==='1';box.style.width='auto'
          box.setAttribute('aria-label',days[index]+' '+quarterLabel(quarter))
          box.onchange=()=>{slots[key]=box.checked?'1':'0';edited=true}
          label.style.cssText='display:inline-flex;align-items:center;gap:3px'
          label.append(box,el('span',quarterLabel(quarter).slice(3)))
          row.append(label)
        }
        rows.push(row)
      }
      grid.replaceChildren(...rows)
      grid.scrollTop=0
    }
    day.onchange=render;render()
    return {panel,value:()=>edited||mask===undefined?slots.join(''):mask}
  }
  function editor(task={}){
    const dialog=el('dialog'),form=el('form'),error=el('p')
    dialog.append(form);document.body.append(dialog)
    form.append(el('h2',task.id?'Edit task':'New task'))
    const name=field(form,'Task name','input');name.required=true;name.maxLength=200;name.value=task.name||''
    const trigger=field(form,'Trigger','select');menu(trigger,state.tasks.triggers.map(x=>[x,x]),task.trigger||'Schedule')
    const timing=el('div');form.append(timing)
    const mode=field(timing,'Schedule mode','select')
    menu(mode,[['Server time','server'],['Specific time zone','zone'],['Cron text','cron']],task.schedule?.cron?'cron':task.schedule?.timezone?'zone':'server')
    const weekly=el('div');timing.append(weekly)
    const tz=field(weekly,'Time zone','input');tz.value=task.schedule?.timezone||Intl.DateTimeFormat().resolvedOptions().timeZone||'UTC'
    const cron=field(weekly,'Minute, hour, day of the month, month, day of the week','input')
    cron.placeholder='30 3 * * 1-5';cron.spellcheck=false;cron.value=task.schedule?.cron||''
    const days=el('fieldset');days.append(el('legend','Weekdays'));weekly.append(days)
    const weekdays=['Mon','Tue','Wed','Thu','Fri','Sat','Sun'].map((title,index)=>{
      const label=el('label'),box=el('input');box.type='checkbox';box.checked=(task.schedule?.days||[0,1,2,3,4,5,6]).includes(index)
      box.style.width='auto';label.style.display='inline-flex';label.style.marginRight='10px';label.append(box,el('span',title));days.append(label);return box
    })
    const times=field(weekly,'Quarter-hour times, separated by commas','input')
    times.placeholder='09:00, 17:15';times.value=(task.schedule?.times||['09:00']).join(', ')
    const serverSchedule=el('div');timing.append(serverSchedule)
    const preset=field(serverSchedule,'Repeat','select'),savedMask=task.schedule?.quarters
    const defaultPreset=task.id?(presetFor(savedMask)?.id||(savedMask==='0'.repeat(672)?'1':'custom')):'24'
    menu(preset,[...schedulePresets.map(({name,id})=>[name,id]),['Custom schedule','custom']],defaultPreset)
    const quarters=quarterSchedule(savedMask)
    serverSchedule.append(quarters.panel)
    function scheduleVisibility(){
      weekly.hidden=mode.value==='server'
      cron.parentElement.hidden=mode.value!=='cron'
      days.hidden=times.parentElement.hidden=mode.value!=='zone'
      serverSchedule.hidden=mode.value!=='server'
      quarters.panel.hidden=preset.value!=='custom'
    }
    preset.onchange=mode.onchange=scheduleVisibility;scheduleVisibility()
    const action=field(form,'Action','select');menu(action,state.tasks.actions.map(x=>[x,x]),task.action)
    const availableLibraries=state.taskLibraries || state.libraries
    const target=field(form,'Library','select');menu(target,availableLibraries.map(l=>[l.name,l.id]),task.library??undefined)
    const script=field(form,'System script','select')
    menu(script,[['Select a script',''],...(state.taskScriptChoices || state.taskScripts || []).filter(s=>s.type===1).map(s=>[s.name,s.uid])],task.script||'')
    const address=field(form,'Send to','select')
    menu(address,[['Select an address',''],...(state.taskAddressChoices||[]).map(a=>[a.name,a.uid])],task.action==='Send event'?task.script||'':'')
    const libraries=field(form,'Libraries','select');libraries.multiple=true
    const manual=state.tasks.manualLibrary
    menu(libraries,[...(manual?[[manual.name,manual.uid]]:[]),...availableLibraries.map(l=>[l.name,l.library_uid])])
    for(const option of libraries.options)option.selected=(task.libraryFilter||[]).includes(option.value)
    const enabled=field(form,'Enabled','input');enabled.type='checkbox';enabled.style.width='auto';enabled.checked=task.enabled??true
    function visibility(){
      timing.hidden=trigger.value!=='Schedule'
      target.parentElement.hidden=action.value!=='Rescan library'
      script.parentElement.hidden=action.value!=='Run script'
      libraries.parentElement.hidden=!trigger.value.startsWith('File ')
      script.required=action.value==='Run script'
      address.parentElement.hidden=!(address.required=action.value==='Send event')
    }
    trigger.onchange=visibility;action.onchange=visibility;visibility()
    const footer=el('footer'),save=el('button','Save');save.className='hot'
    footer.append(button('Cancel',()=>dialog.close()),save);form.append(error,footer);error.setAttribute('role','alert')
    form.onsubmit=async e=>{
      e.preventDefault();save.disabled=true
      try{
        const presetMask=schedulePresets.find(item=>item.id===preset.value)?.mask
        const schedule=mode.value==='server'?{quarters:presetMask??quarters.value()}:mode.value==='cron'?{timezone:tz.value.trim(),cron:cron.value}:
          {timezone:tz.value.trim(),days:weekdays.flatMap((x,i)=>x.checked?[i]:[]),times:quarterTimes(times.value)}
        await post('/tasks',{id:task.id,name:name.value,enabled:enabled.checked,trigger:trigger.value,action:action.value,
          library:Number(target.value),script:action.value==='Send event'?address.value:script.value,libraryFilter:[...libraries.selectedOptions].map(o=>o.value),schedule})
        dialog.close()
      }catch(e){error.textContent=e.message}finally{save.disabled=false}
    }
    dialog.addEventListener('close',()=>dialog.remove());dialog.showModal()
  }
  window.renderTasks = data => {
    const host=document.getElementById('tasks')
    if(!host || !data.tasks)return
    state=data
    if(!refs){
      const add=button('New task',()=>editor());add.className='hot'
      const list=el('div'),runs=el('section'),history=el('div'),scripts=el('section'),scriptList=el('div'),header=el('section')
      header.append(consoleShell.head('Scheduled and triggered tasks',add),list)
      scripts.append(consoleShell.head('Scripts',button('Import script',importScript),button('New script',()=>scriptEditor())),scriptList)
      const past=el('details');past.append(el('summary','Latest 100 runs'),history);runs.append(consoleShell.head('Run history'),past)
      host.append(header,scripts,runs);refs={header,list,history,runs,scripts,scriptList}
    }
    const signature=JSON.stringify([data.tasks,data.taskScripts,data.taskAddressChoices,data.role,data.permissions])
    if(signature===last)return
    last=signature
    refs.list.replaceChildren(...data.tasks.definitions.map(t=>{
      const row=el('div');row.className='item'
      const schedule=t.trigger==='Schedule'&&!t.schedule?.timezone
        ? presetFor(t.schedule?.quarters)?.name||'Custom schedule' : null
      row.append(el('strong',t.name),el('small',[t.trigger,t.action,t.trigger==='Schedule'&&t.schedule?.cron||schedule,t.action==='Send event'&&state.taskAddressChoices?.find(a=>a.uid===t.script)?.name].filter(Boolean).join(' · ')),
        button('Edit',()=>editor(t)),button('Run now',async()=>{
          try{showRun(t.name,await (await post('/tasks',{id:t.id,run:true})).json())}
          catch(e){document.getElementById('error').textContent=e.message}
        }),button('Run history',async()=>{
          try{await runHistory(t)}catch(e){document.getElementById('error').textContent=e.message}
        }),button('Delete',async()=>{
          if(!confirm('Delete task '+t.name+'?'))return
          try{await post('/tasks',{id:t.id,remove:true})}catch(e){document.getElementById('error').textContent=e.message}
        }))
      row.append(button(t.enabled?'Disable':'Enable',async event=>{
        const control=event.currentTarget;control.disabled=true
        try{await post('/tasks',{id:t.id,toggleEnabled:!t.enabled})}
        catch(e){document.getElementById('error').textContent=e.message}
        finally{control.disabled=false}
      }))
      const script=state.taskScripts?.find(item=>item.uid===t.script)
      if(script&&consoleArea(data,'Scripts',data.role==='admin'))row.append(button('Edit script',()=>scriptEditor(script)))
      row.append(window.auditObjectButton('Task',t.id))
      return consoleShell.line(row,t.enabled?['Enabled','good']:['Disabled','off'])
    }))
    if(!data.tasks.definitions.length)refs.list.append(el('small','No tasks yet.'))
    const showTasks=consoleArea(data,'Tasks')
    refs.header.hidden=refs.list.hidden=refs.runs.hidden=!showTasks
    refs.scripts.hidden=!consoleArea(data,'Scripts',data.role==='admin')
    refs.scriptList.replaceChildren(...(data.taskScripts||[]).map(script=>{
      const row=el('div');row.className='item'
      const language=script.language??0
      const download=el('a','Download');download.href='/system-scripts/'+script.uid+extensions[language]
      row.append(el('strong',script.name),el('small',[['Blueprint','System','Shared'][script.type],languages[language]].join(' · ')),
        button('Edit',()=>scriptEditor(script)),download,window.auditObjectButton('Script',script.uid),button('Delete',async()=>{
        if(!confirm('Delete script '+script.name+'?'))return
        try{await post('/system-scripts',{uid:script.uid,remove:true})}catch(e){document.getElementById('error').textContent=e.message}
      }))
      return consoleShell.line(row)
    }))
    if(!data.taskScripts?.length)refs.scriptList.append(el('small','No scripts yet.'))
    refs.history.replaceChildren(...data.tasks.runs.map(r=>{
      const row=el('div');row.className='item'
      row.append(el('strong',r.name+' · '+consoleLanguage.state(r.status)),el('small',[r.queued+' UTC',r.cause,r.slot,r.job,r.detail||r.action].filter(Boolean).join(' · ')))
      return row
    }))
    if(!data.tasks.runs.length)refs.history.append(el('small','No runs yet.'))
  }
})()
