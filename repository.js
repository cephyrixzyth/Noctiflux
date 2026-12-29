(() => {
  const element=(tag,text)=>{const node=document.createElement(tag);if(text!==undefined)node.textContent=text;return node}
  function field(form,label,type){
    const wrapper=element('label',label), input=element(type)
    wrapper.append(input);form.append(wrapper);return input
  }
  const button=(label,click)=>{const b=element('button',label);b.type='button';b.onclick=click;return b}
  let state, views, previous=''
  function publish(kind,item){
    const dialog=element('dialog'),form=element('form'),error=element('p')
    dialog.append(form);document.body.append(dialog)
    form.append(element('h2',item?'Publish new version':'Publish '+kind))
    const name=field(form,'Repository name','input');name.required=true;name.maxLength=200;name.value=item?.name||'';name.readOnly=Boolean(item)
    const input=kind==='resource'?field(form,'File · up to 1 MiB','input'):field(form,'Source blueprint','select')
    input.required=true
    if(kind==='resource')input.type='file'
    else input.append(...state.flows.map(f=>new Option(f.name,f.id)))
    const footer=element('footer'),submit=element('button','Publish')
    submit.className='hot';footer.append(button('Cancel',()=>dialog.close()),submit);form.append(error,footer)
    error.setAttribute('role','alert')
    form.onsubmit=async e=>{
      e.preventDefault();submit.disabled=true
      try{
        const data={action:'publish',name:name.value,kind,expected:item?.versions[0].version||0}
        if(kind==='resource'){
          const file=input.files[0]
          if(file.size>1048576)throw Error('Choose a file up to 1 MiB.')
          const bytes=new Uint8Array(await file.arrayBuffer())
          const digest=new Uint8Array(await crypto.subtle.digest('SHA-256',bytes))
          data.filename=file.name;data.digest=Array.from(digest,b=>b.toString(16).padStart(2,'0')).join('')
          let binary=''
          for(let i=0;i<bytes.length;i+=8192)binary+=String.fromCharCode(...bytes.subarray(i,i+8192))
          data.contents=btoa(binary)
        }else data.flow=Number(input.value)
        await post('/repository',data);dialog.close()
      }catch(err){error.textContent=err.message}finally{submit.disabled=false}
    }
    dialog.addEventListener('close',()=>dialog.remove());dialog.showModal()
  }
  function chooseOutput(hasPatterns) {
    return new Promise(resolve=>{
      const dialog=element('dialog'), form=element('form')
      form.append(element('h2','Template output'))
      const mode=field(form,'Output file','select'), folder=field(form,'Destination folder','input')
      mode.append(new Option('Choose a destination',''),new Option('Save to Folder'),new Option('Replace Original'))
      const remove=field(form,'Delete original','input');remove.type='checkbox'
      const cleanup=field(form,'Delete source directory if empty','input');cleanup.type='checkbox'
      mode.required=true
      const update=()=>{folder.parentNode.hidden=mode.value!=='Save to Folder';folder.required=!folder.parentNode.hidden;remove.parentNode.hidden=folder.parentNode.hidden;cleanup.parentNode.hidden=!hasPatterns||remove.parentNode.hidden||!remove.checked}
      mode.onchange=update;remove.onchange=update;update()
      const create=element('button','Create blueprint')
      form.append(button('Cancel',()=>dialog.close()),create)
      let choice=null
      form.onsubmit=e=>{e.preventDefault();choice={outputMode:mode.value,outputFolder:folder.value,deleteOriginal:!remove.parentNode.hidden&&remove.checked,deleteDirectoryIfEmpty:!cleanup.parentNode.hidden&&cleanup.checked};dialog.close()}
      dialog.append(form);document.body.append(dialog)
      dialog.onclose=()=>{dialog.remove();resolve(choice)}
      dialog.showModal()
    })
  }
  function card(item){
    const root=element('div');root.className='item'
    root.append(element('strong',item.name),element('small',item.kind==='template'?'Blueprint template':'Resource'))
    const select=field(root,'Version','select')
    select.append(...item.versions.map(v=>new Option('v'+v.version+' · '+v.created+' UTC',v.version)))
    const source=element('a','Download'),digest=element('small'),result=element('p');result.setAttribute('role','status')
    function change(){
      const v=item.versions.find(x=>x.version===Number(select.value))
      source.href='/repository-file/'+item.id+'/'+v.version
      digest.textContent=v.bytes.toLocaleString()+' bytes · SHA-256 '+v.digest
    }
    select.onchange=change;change()
    const actions=element('div');actions.style.cssText='display:flex;gap:8px;align-items:center;flex-wrap:wrap'
    actions.append(source,button('New version',()=>publish(item.kind,item)))
    if(item.kind==='template'){
      actions.append(button('Create blueprint',async e=>{
        const b=e.currentTarget,v=item.versions.find(x=>x.version===Number(select.value))
        b.disabled=true;result.textContent=''
        try{
          const response=await fetch(source.href)
          if(!response.ok)throw Error('Could not load template')
          const bundle=await response.json()
          const placeholder='path.template'
          const needsOutput=Object.values(bundle.flows).some(({steps})=>
            steps.nodes?.some(n=>n.native===placeholder) || steps.blueprint?.steps?.some(p=>p.element===placeholder) ||
            steps.blueprint?.properties?.fields?.some(f=>f.type==='choice'&&f.name==='Output_File'&&JSON.stringify(f.options)===JSON.stringify(['Replace Original','Save to Folder'])))
          const choice=needsOutput?await chooseOutput(Object.values(bundle.flows).some(({steps})=>steps.blueprint?.properties?.fields?.some(f=>(f.type==='output'&&f.options?.length)||(f.type==='flag'&&f.name==='Delete_Directory_If_Empty')))):{}
          if(!choice)return
          await post('/repository',{action:'instantiate',id:item.id,version:v.version,digest:v.digest,name:item.name,...choice})
          result.textContent='Created '+item.name+' in the blueprint library.'
        }catch(err){result.textContent=err.message}finally{b.disabled=false}
      }))
    }
    root.append(digest,actions,result);return root
  }
  // Collections: templates and resources that people share as one file on a web server.
  function sharing(){
    const {node,button:control,size,field:labelled,part,edit}=window.pageKit
    const error=node('p','guard-error');error.setAttribute('role','alert')
    async function send(body){
      const response=await fetch('/shared-collections',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
      if(!response.ok)throw await refusal(response)
      return response.json()
    }
    const run=action=>async event=>{
      const pressed=event.currentTarget;pressed.disabled=true;error.textContent=''
      try{await action()}catch(failure){error.textContent=failure.message}finally{pressed.disabled=false}
    }
    const line=(title,details,...actions)=>node('div','item',node('strong','',title),...details.filter(Boolean).map(text=>node('small','',text)),...actions)
    const act=(text,action,label)=>{const made=control(text,()=>{});made.onclick=run(action);if(label)made.setAttribute('aria-label',label);return made}
    function draw(answer){
      section.list.replaceChildren(...answer.collections.map(entry=>line(entry.name,[entry.address],
        act('Open',async()=>show(await send({action:'open',address:entry.address})),'Open '+entry.name),
        act('Remove',async()=>draw(await send({action:'remove',address:entry.address})),'Remove '+entry.name))))
      if(!answer.collections.length)section.list.append(node('small','','No collections yet.'))
    }
    function show(answer){
      draw(answer)
      const opened=answer.opened,dialog=node('dialog','storage-dialog'),heading=node('h2','',opened.name),list=node('div'),problem=node('p','guard-error')
      heading.id='collectionTitle';dialog.setAttribute('aria-labelledby',heading.id);problem.setAttribute('role','alert')
      const fill=items=>list.replaceChildren(...items.map(item=>{
        const take=control(item.state==='here'?'Already here':item.state==='other'?'Take as new version':'Take over',async()=>{
          take.disabled=true;problem.textContent=''
          try{
            const next=await send({action:'take',address:opened.address,kind:item.kind,name:item.name,digest:item.digest})
            fill(next.opened.items);await refresh().catch(()=>{})
          }catch(failure){problem.textContent=failure.message;take.disabled=false}
        })
        take.disabled=item.state==='here';take.setAttribute('aria-label',take.textContent+': '+item.name)
        return line(item.name,[(item.kind==='template'?'Blueprint template':'Resource')+' · '+size(item.bytes),item.description,
          item.scripts&&'Contains scripts. They run with the rights of this server, so take them only from people you trust.'],take)
      }))
      fill(opened.items)
      dialog.append(heading,node('p','',opened.description),list,problem,node('footer','',control('Close',()=>dialog.close())))
      dialog.onclose=()=>dialog.remove();document.body.append(dialog);dialog.showModal()
    }
    function add(){
      const address=node('input');Object.assign(address,{type:'url',required:true,placeholder:'https://example.org/blueprints.json'})
      edit('Add collection',async()=>{const answer=await send({action:'add',address:address.value});setTimeout(()=>show(answer))},
        labelled('Address of the collection',address),node('small','','Nothing is taken over until you pick it. The address of a file page on GitHub works, too.'))
    }
    function save(){
      const name=node('input'),about=node('textarea');name.required=true;name.maxLength=200;about.maxLength=2000
      const boxes=state.repository.map(item=>{const box=node('input');box.type='checkbox';box.value=item.id;return node('label','guard-check',box,document.createTextNode(item.name))})
      edit('Save a collection',async()=>{
        const answer=await send({action:'save-file',name:name.value,description:about.value,items:boxes.map(label=>label.firstChild).filter(box=>box.checked).map(box=>Number(box.value))})
        const link=node('a');link.href=URL.createObjectURL(new Blob([JSON.stringify(answer.file,null,1)],{type:'application/json'}))
        link.download='noctiflux-collection.json';link.click();setTimeout(()=>URL.revokeObjectURL(link.href),60000)
      },labelled('Name',name),labelled('Description (optional)',about),...(boxes.length?boxes:[node('small','','Add a resource or template first.')]),
      node('small','','The newest version of each is saved. Look through them first: blueprints can hold folder names, addresses and passwords that you typed into an element.'))
    }
    const section=part('Shared collections','Blueprints and resources from other people. To share your own, save a collection and put the file on a website or into a public code repository.',
      control('Add collection',add),control('Save a collection',save))
    section.section.prepend(error)
    fetch('/shared-collections',{cache:'no-store'}).then(async response=>{if(!response.ok)throw await refusal(response);draw(await response.json())}).catch(failure=>{error.textContent=failure.message})
    return section.section
  }
  window.renderRepository=data=>{
    const root=document.getElementById('repository')
    if(!root || !Array.isArray(data.repository))return
    state=data
    if(!views){
      const header=element('div'),add=element('div'),list=element('div')
      header.append(element('h2','Repository'))
      add.style.cssText='display:flex;gap:8px;flex-wrap:wrap'
      const resource=button('Add resource',()=>publish('resource')),template=button('Add template',()=>publish('template'))
      add.append(resource,template)
      root.append(header,add,list);views={list,resource,template}
      if(data.role==='admin')root.append(sharing())
    }
    views.resource.hidden=!consoleArea(data,'Resources')
    views.template.hidden=!consoleArea(data,'Flows')
    const signature=JSON.stringify(data.repository)
    if(signature===previous)return
    previous=signature
    views.list.replaceChildren(...data.repository.map(card))
    if(!data.repository.length)views.list.append(element('small','No saved resources or templates.'))
  }
})()
