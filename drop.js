(() => {
  const byId=id=>document.getElementById(id)
  let choices = ''
  window.renderDropAdmin = data => {
    const root=byId('dropAdmin')
    if(!root || !data.drop) return
    const signature=JSON.stringify([data.flows.map(f=>[f.id,f.name,f.steps.blueprint?.enabled]),data.drop])
    if(signature===choices)return
    choices=signature
    const title=document.createElement('h2');title.textContent='Submission portal'
    const link=document.createElement('a');link.href=(data.drop.origin||'http://127.0.0.1:'+data.drop.port).replace('//127.0.0.1','//'+location.hostname)+'/';link.textContent='Open submission portal';link.target='_blank';link.rel='noopener'
    root.replaceChildren(title,link)
    if(data.role!=="admin")return
    for(const f of data.flows){
      const published=data.drop.flows.some(p=>p.id===f.id)
      const label=document.createElement('label');label.style.display='flex';label.style.alignItems='center'
      const input=document.createElement('input');input.type='checkbox';input.style.width='auto';input.checked=published
      input.onchange=async()=>{
        input.disabled=true
        try{
          const doc=f.steps.blueprint
          if(doc?.kind==="drop") await post('/flows',{action:'flow-state',uid:doc.id,enabled:input.checked})
          else await post('/drop-settings',{flow:f.id,published:input.checked})
        }catch(error){input.checked=published;byId('error').textContent=error.message}
        finally{input.disabled=false}
      }
      label.append(input,document.createTextNode('Publish '+f.name));root.append(label)
      if (published) {
        const settings=data.drop.flows.find(p=>p.id===f.id)
        const modeLabel=document.createElement('label'),mode=document.createElement('select')
        modeLabel.textContent='Result presentation for '+f.name
        for(const [i,name] of ['List','Images','Thumbnails'].entries())mode.add(new Option(name,String(i)))
        mode.value=String(settings.preview_mode||0)
        mode.onchange=async()=>{try{await post('/drop-settings',{action:'preview-mode',flow:f.id,mode:Number(mode.value)})}
          catch(error){mode.value=String(settings.preview_mode||0);byId('error').textContent=error.message}}
        modeLabel.append(mode);root.append(modeLabel)
        const panel=document.createElement('details'), heading=document.createElement('summary')
        heading.textContent='Upload limits for '+f.name;panel.append(heading)
        const extensions=document.createElement('input'), limit=document.createElement('input')
        extensions.value=(settings.extensions||[]).join(', ');limit.type='number';limit.min='0'
        limit.max=String(Number.MAX_SAFE_INTEGER);limit.value=settings.max_bytes??''
        for(const [caption,field] of [['Allowed extensions (blank allows all)',extensions],['Maximum bytes (blank uses upload defaults)',limit]]){
          const wrap=document.createElement('label');wrap.textContent=caption;wrap.append(field);panel.append(wrap)
        }
        panel.append(actionButton('Save upload limits',()=>post('/drop-settings',{action:'upload-limits',flow:f.id,
          extensions:extensions.value.trim()?extensions.value.split(',').map(e=>e.trim().toLowerCase()):null,
          max_bytes:limit.value===''?null:Number(limit.value)})))
        root.append(panel)
      }
    }
    const branding=document.createElement('details'),summary=document.createElement('summary')
    summary.textContent='Portal appearance';branding.append(summary)
    const fields={}
    for(const [key,label] of [['name','Portal name'],['heading','Heading'],['accent','Accent color']]){
      const wrap=document.createElement('label'),input=document.createElement('input')
      wrap.textContent=label;input.type=key==='accent'?'color':'text';input.maxLength=100
      input.value=data.drop.brand[key];fields[key]=input;wrap.append(input);branding.append(wrap)
    }
    for(const [key,label] of [['css','Custom CSS'],['home','Signed-in home page HTML']]){
      const wrap=document.createElement('label'),field=document.createElement('textarea')
      wrap.textContent=label;field.rows=5;field.value=data.drop.brand[key]||''
      fields[key]=field;wrap.append(field);branding.append(wrap)
    }
    branding.append(actionButton('Save appearance' ,()=>post('/drop-settings',{action:'branding',
      name:fields.name.value,heading:fields.heading.value,accent:fields.accent.value,css:fields.css.value,home:fields.home.value})))
    root.append(branding)
    window.dropAccountAdmin?.(root,data)
  }
  const form=byId('submission')
  if(!form) return
  const themeToggle=byId('darkMode')
  let theme='dark'
  try{theme=localStorage.getItem('noctiflux.drop.theme')||theme}catch{}
  function applyTheme(dark){
    themeToggle.checked=dark
    document.documentElement.dataset.theme=dark?'dark':'light'
  }
  applyTheme(theme!=='light')
  themeToggle.onchange=()=>{
    applyTheme(themeToggle.checked)
    try{localStorage.setItem('noctiflux.drop.theme',document.documentElement.dataset.theme)}catch{}
  }
  const statusMessage=byId('error')
  let current='', timer, previewUrl, imageMime
  const previewButton=byId('previewImage'), resultImage=byId('resultImage')
  function clearPreview(){
    resultImage.hidden=true
    resultImage.removeAttribute('src')
    if(previewUrl)URL.revokeObjectURL(previewUrl)
    previewUrl=null
    imageMime=null
    previewButton.hidden=true
    previewButton.disabled=false
  }
  previewButton.onclick=async()=>{
    const token=current, mime=imageMime
    previewButton.disabled=true
    try{
      const response=await fetch('/download',{headers:{Authorization:'Bearer '+token}})
      if(!response.ok)throw Error('Could not load image preview.')
      const blob=await response.blob()
      if(token!==current)return
      previewUrl=URL.createObjectURL(blob.slice(0,blob.size,mime))
      resultImage.src=previewUrl
      await resultImage.decode()
      if(token!==current)return
      resultImage.hidden=false
      previewButton.hidden=true
    }catch(error){
      if(token===current){clearPreview();statusMessage.textContent='Could not display the image preview.'}
    }
  }
  async function check(token) {
    clearTimeout(timer)
    if(!token || token!==current) return
    try {
      const response=await fetch('/status',{headers:{Authorization:'Bearer '+token}})
      if(token!==current)return
      if(response.status===404){byId('receipt').hidden=true;statusMessage.textContent='This private link is invalid or has expired.';return}
      if(!response.ok)throw Error('Could not read submission status.')
      const job=await response.json();if(token!==current)return
      statusMessage.textContent=''
      byId('receipt').hidden=false
      const hasOutput=job.status==='Complete'&&Boolean(job.result)
      byId('details').textContent=[job.name,job.flow,job.status==='Complete'&&!hasOutput?'Complete (no output file)':consoleLanguage.state(job.status)].join(' · ')
      byId('retrieve').textContent=job.result?'Download '+job.result:'Download output'
      byId('privateLink').href='#'+token
      byId('retrieve').hidden=!hasOutput
      imageMime=job.MimeType
      previewButton.hidden=!hasOutput||!job.IsImage
      if(job.status==='Queued'||job.status==='Running')timer=setTimeout(()=>check(token),1500)
    }catch(e){if(token===current){statusMessage.textContent=e.message;timer=setTimeout(()=>check(token),3000)}}
  }
  function openReceipt(){clearPreview();current=location.hash.slice(1);byId('receipt').hidden=true;byId('retrieve').hidden=true;check(current)}
  window.addEventListener('hashchange',openReceipt);openReceipt()
  const picker=byId('upload'), flowSelect=byId('published')
  let publications=[]
  const controls=new Map(), fieldsHost=byId('uploadFields')
  const requiredKinds=new Set(['text','long_text','number','image'])
  const imagePreviews=new Set()
  fieldsHost.addEventListener('input',updateFields)
  function selectedPublication(){
    return publications.find(flow=>String(flow.id)===flowSelect.value)
  }
  function controlValue(field, control){
    if(field.type==='flag') return control.checked
    if(field.type==='image') return control.files[0]
    if(field.type==='number'||field.type==='slider') return control.valueAsNumber
    return control.value
  }
  function matchesUploadCondition(expression, value){
    if(!expression || !value) return false
    const negations=expression.match(/^!+/)?.[0].length??0
    const rule=expression.slice(negations)
    const startsWithWildcard=rule.startsWith('*'), endsWithWildcard=rule.endsWith('*')
    let matches=false
    if(rule.startsWith('=')){
      matches=value===rule.slice(1)
    }else if(rule.startsWith('/') && rule.endsWith('/')){
      try{matches=new RegExp(rule.slice(1,-1),'i').test(value)}catch{}
    }else if(startsWithWildcard && endsWithWildcard){
      matches=value.includes(rule.slice(1,-1))
    }else if(startsWithWildcard){
      matches=value.endsWith(rule.slice(1))
    }else if(endsWithWildcard){
      matches=value.startsWith(rule.slice(0,-1))
    }else if(rule){
      matches=value.includes(rule)
    }
    return negations%2===0 ? matches : !matches
  }
  function updateFields(){
    const flow=selectedPublication()
    const values=Object.fromEntries([...controls].map(([key,{field,control}])=>[key,controlValue(field,control)]))
    let tokens=flow?.base_tokens??0
    for(const [key,{field,control,wrapper}] of controls){
      const choice=field.options?.find(item=>item.value===values[key])
      tokens+=choice?.tokens??0
      const controller=controls.get(field.conditionField)
      if(controller && controller.field.type!=='image')
        wrapper.hidden=!matchesUploadCondition(field.conditionValue,controller.control.value)
      if(requiredKinds.has(field.type)) control.required=!wrapper.hidden
    }
    byId('uploadTokens').hidden=!tokens
    byId('uploadTokens').textContent=tokens?tokens+' tokens':''
  }
  function choiceLabel(choice){
    return choice.tokens ? choice.name+' (+'+choice.tokens+' tokens)' : choice.name
  }
  function imageField(input){
    const preview=document.createElement('img')
    preview.className='upload-image-preview'
    preview.alt=''
    preview.hidden=true
    const notice=document.createElement('small')
    notice.setAttribute('role','status')
    notice.hidden=true
    let url
    function clear(){
      if(url) URL.revokeObjectURL(url)
      url=undefined
      preview.hidden=true
      preview.removeAttribute('src')
    }
    imagePreviews.add(clear)
    preview.onload=()=>{if(url) preview.hidden=false}
    preview.onerror=()=>{preview.hidden=true}
    input.addEventListener('change',()=>{
      clear()
      notice.textContent=''
      notice.hidden=true
      const file=input.files[0]
      if(!file) return
      if(file.size>512000){
        notice.textContent='Image is too large. Maximum size is 512 KB.'
        notice.hidden=false
        input.value=''
        return
      }
      if(file.type.startsWith('image/')){
        url=URL.createObjectURL(file)
        preview.src=url
      }
    })
    return [notice,preview]
  }
  function renderFields(){
    for(const clear of imagePreviews) clear()
    imagePreviews.clear()
    fieldsHost.replaceChildren()
    controls.clear()
    for(const field of selectedPublication()?.fields??[]){
      const name='field_'+field.variable
      const radio=field.type==='radio'
      const wrapper=document.createElement(radio?'fieldset':'label')
      let control
      if(radio){
        wrapper.className='upload-options'
        const legend=document.createElement('legend')
        legend.textContent=field.name
        wrapper.append(legend)
        for(const [index,choice] of field.options.entries()){
          const label=document.createElement('label'), input=document.createElement('input')
          input.type='radio';input.name=name;input.value=choice.value
          input.defaultChecked=index===0
          label.append(input,document.createTextNode(choiceLabel(choice)))
          wrapper.append(label)
        }
      }else{
        wrapper.textContent=field.name
        control=document.createElement(field.options?'select':field.type==='long_text'?'textarea':'input')
        control.name=name
        if(field.options){
          for(const choice of field.options) control.add(new Option(choiceLabel(choice),choice.value))
        }else if(field.type==='flag'){
          control.type='checkbox'
        }else if(field.type==='number' || field.type==='slider'){
          control.type=field.type==='slider'?'range':'number'
          if(field.minimum!==null) control.min=String(field.minimum)
          if(field.maximum!==null) control.max=String(field.maximum)
          if(field.default != null) control.value=String(field.default)
        }else if(field.type==='image'){
          control.type='file'
          control.name='image:'+name
          control.accept='image/*'
        }else{
          control.autocomplete='off'
        }
        wrapper.append(control)
        if(field.type==='image') wrapper.append(...imageField(control))
      }
      if(field.description){
        const help=document.createElement('small')
        help.textContent=field.description
        wrapper.append(help)
      }
      fieldsHost.append(wrapper)
      controls.set(field.variable,{field,control:radio?form.elements.namedItem(name):control,wrapper})
    }
    updateFields()
  }
  function selectedLimits(){
    const flow=selectedPublication()
    const publicationLimit=flow?.max_bytes??null
    const limit=window.fileDropUpload?publicationLimit:Math.min(publicationLimit??2**31,2**31)
    return {limit, extensions:flow?.extensions?.map(ext=>ext.startsWith('.')?ext:'.'+ext)}
  }
  function showLimits(){
    const {limit,extensions}=selectedLimits()
    picker.accept=extensions?.join(',')||''
    const message=limit===null?'No publication size limit':limit===2**31?'Maximum size 2 GB':'Maximum size '+limit.toLocaleString()+' bytes'
    byId('uploadLimits').textContent=extensions?message+' · '+(extensions.join(', ')||'No extensions allowed'):message
  }
  window.updateDropUploadLimits=showLimits
  flowSelect.addEventListener('change',()=>{
    showLimits()
    renderFields()
  })
  fetch('/flows?view=portal').then(r=>r.json()).then(flows=>{
    publications=flows
    byId('published').replaceChildren(...flows.map(f=>{
      const option=consoleLanguage.named(new Option(f.name,f.id))
      option.dataset.uid=f.uid
      return option
    }))
    flowSelect.dispatchEvent(new Event('change'))
    byId('empty').hidden=!!flows.length;byId('send').disabled=!flows.length
  }).catch(()=>statusMessage.textContent='Could not list published blueprints.')
  form.onsubmit=async e=>{
    e.preventDefault();statusMessage.textContent='';byId('send').disabled=true
    try{
      const f=picker.files[0], {limit,extensions}=selectedLimits()
      if(limit!==null&&f.size>limit)throw Error('Maximum upload size is '+limit.toLocaleString()+' bytes.')
      const dot=f.name.lastIndexOf('.'), suffix=dot>0?f.name.slice(dot).toLowerCase():''
      if(extensions&&!extensions.includes(suffix))throw Error('Choose a file with an allowed extension.')
      const proof=window.fileDropUpload
      let res, token
      if(proof){
        const body=new FormData()
        body.set('__RequestVerificationToken',proof)
        body.set('File',f)
        for(const [key,{field,control}] of controls){
          const value=controlValue(field,control)
          if(value instanceof File)body.set('image:field_'+key,value)
          else if(value!=null)body.set('field_'+key,
            typeof value==='boolean'?'bool:'+value:typeof value==='number'?'int:'+value:value)
        }
        res=await fetch('/service/upload/'+encodeURIComponent(selectedPublication().uid),{method:'POST',body})
        if(!res.ok){
          const isJson=res.headers.get('Content-Type')?.startsWith('application/json')
          const message=isJson?await res.json():await res.text()
          throw Error(message||'Submission failed. Check the account and file.')
        }
        token=res.headers.get('X-Noctiflux-Receipt')
      }else{
        const headers={'Content-Type':'application/octet-stream','X-Flow':flowSelect.value,'X-Filename':encodeURIComponent(f.name)}
        if(controls.size){
          const values={}
          for(const [key,{field,control}] of controls){
            const value=controlValue(field,control)
            values[key]=value instanceof File?await new Promise((resolve,reject)=>{
              const reader=new FileReader()
              reader.onload=()=>resolve(reader.result)
              reader.onerror=()=>reject(Error('Could not read the image selection.'))
              reader.readAsDataURL(value)
            }):value
          }
          headers['X-Fields']=encodeURIComponent(JSON.stringify(values))
        }
        res=await fetch('/submit',{method:'POST',headers,body:f})
        if(!res.ok){
          const detail=await res.json().catch(()=>({}))
          // A refused large file can cut the connection before the reason arrives.
          throw Error(detail.error||(res.status===429?'Too many files from this address. Try again later.'
            :'Submission failed. Check the account and file.'))
        }
        token=(await res.json()).token
      }
      if(!token)throw Error('The server did not return a private receipt.')
      location.hash=token
      const selected=flowSelect.value
      form.reset()
      flowSelect.value=selected
      showLimits()
      renderFields()
    }catch(e){statusMessage.textContent=e.message}finally{byId('send').disabled=false}
  }
  byId('retrieve').onclick=()=>{
    const download=document.createElement('form'), input=document.createElement('input')
    download.method='post';download.action='/download';input.type='hidden';input.name='token';input.value=current
    download.append(input);document.body.append(download);download.submit();download.remove()
  }
})()
