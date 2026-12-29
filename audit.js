(() => {
  let state = null;
  window.auditDesk = data => { state=data; };
  const tags = (tag,text) => {const el=document.createElement(tag); if(text!==undefined)el.textContent=text; return el;};
  function button(text,call){const b=tags('button',text);b.type='button';b.onclick=call;return b;}
  const objectTypes = ['Flow','Library','Agent','Plugin','Task','Script','Webhook','Failure flow','Processing settings','Email settings','Scheduled report','Media connection','Authentication'];
  const typeName = kind => ({Flow:'Blueprint','Failure flow':'Failure handler'})[kind] || kind;
  async function namedKey(text){
    const data=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(text));
    return Array.from(new Uint8Array(data),x=>x.toString(16).padStart(2,'0')).join('');
  }
  window.auditReferences = data => {
    const nodes=document.getElementById('nodeList'), plugins=document.getElementById('pluginAuditList');
    if(!nodes || !plugins)return;
    const row=(type,name,summary,uid)=>{
      const line=tags('div',summary+' ');
      if(data.role==='admin')line.append(button('Audit log',async()=>window.openAudit(type,uid || await namedKey(name))));
      return line;
    };
    nodes.replaceChildren(...data.nodes.map(n=>row('Agent',n.name,n.name+' · last seen '+new Date(n.seen*1000).toLocaleString(),n.uid)));
    nodes.closest('section').hidden=!(data.nodes.length || (data.role==='admin' && data.ops.some(n=>n.startsWith('Plugin · '))));
    const names=data.ops.filter(n=>n.startsWith('Plugin · '));
    plugins.replaceChildren(...(names.length && data.role==='admin' ? [tags('h3','Installed plugins'),...names.map(n=>row('Plugin',n,n.slice('Plugin · '.length)))] : []));
  };
  async function get(path){
    const r=await fetch(path);if(!r.ok)throw Error('Audit request failed ('+r.status+')');return r.json();
  }
  function viewDetails(data,history){
    const dialog=tags('dialog');dialog.style.width='min(740px,95vw)';
    dialog.append(tags('h2','Audit event '+data.id));
    const lines=[['Time (UTC)',data.stamp],['Action',data.action],['Person',data.actor],['Account type',data.operator_type],['Account UID',data.operator_uid],['Role',data.actor_type],
      ['IP address',data.ip],['Object type',typeName(data.kind)],['Object ID',data.object_key],['Object UID',data.uid],['Blueprint revision',data.revision],['Revision UID',data.revision_uid],['Noctiflux record ID',data.source_row_id],['Route',data.parameters?.route],['Requested action',data.parameters?.operation],['Archived parameters',data.parameters?.archived]];
    const dl=tags('dl');
    for(const [k,v] of lines)if(v!==null && v!==undefined){dl.append(tags('dt',k),tags('dd',String(v)));}
    dialog.append(dl);
    if(data.changes.length){
      const table=tags('table'),head=tags('tr');['Field','Before','After'].forEach(s=>head.append(tags('th',s)));table.append(head);
      for(const c of data.changes){const row=tags('tr');for(const v of [c.field,c.before,c.after])row.append(tags('td',v===undefined?'—':v===null?'None':String(v)));table.append(row);}
      dialog.append(table);
    }else dialog.append(tags('p','Field changes were not recorded for this event.'));
    dialog.append(consoleShell.foot(button('Close',()=>dialog.close()),null,data.uid && button('History of this object',()=>{dialog.close();history(data.kind,data.uid);})));
    document.body.append(dialog);dialog.onclose=()=>dialog.remove();dialog.showModal();
  }
  window.auditObjectButton = (kind,key) => state?.role==='admin' ? button('Audit log',()=>window.openAudit(kind,String(key))) : document.createDocumentFragment();
  window.openAudit = async (initialType='',initialKey='') => {
    const dialog=tags('dialog');dialog.className='audit-dialog';
    dialog.innerHTML='<form><h2>Audit log</h2><div class="audit-filters"><label>Object type<select name="type"></select></label><label>Object<select name="object"></select></label><label>Action<select name="action"></select></label><label>Person<input name="actor"></label><label>From (UTC)<input type="date" name="from"></label><label>Before (UTC)<input type="date" name="until"></label></div><div class="row filter-actions"><button class="hot">Apply filters</button><button type="button" name="clear">Clear filters</button></div></form><p role="status"></p><div class="audit-results"></div>';
    const form=dialog.querySelector('form'), status=dialog.querySelector('[role=status]'), list=dialog.querySelector('.audit-results');
    const type=form.elements.type, object=form.elements.object;
    const older=button('Older events',()=>load(true)), close=button('Close',()=>dialog.close());
    dialog.append(consoleShell.foot(close,null,older));document.body.append(dialog);dialog.showModal();dialog.onclose=()=>dialog.remove();
    type.append(new Option('All types',''),...objectTypes.map(v=>new Option(typeName(v),v)));
    form.elements.action.append(new Option('All actions',''),...['Created','Updated','Deleted','Discovered','Configuration observed','Removed','Registered','Signed in','Signed in (OIDC)','Sign-in failed','Sign-in blocked by lockout','Test email sent'].map(v=>new Option(v,v)));
    let next=null,uid=null,seq=0,objectSeq=0;
    async function objects(key=''){
      const token=++objectSeq;
      const known={Flow:state.flows,Library:state.libraries,Task:state.tasks?.definitions,Script:state.taskScripts,Webhook:state.webhooks};
      let rows=(known[type.value]||[]).map(v=>[type.value==='Script'?v.uid:v.id,v.name]);
      if(type.value==='Agent')rows=(await get('/agent-settings')).map(agent=>[agent.uid,agent.name]);
      if(type.value==='Scheduled report')rows=(state.reportSchedules||[]).map(s=>[s.id,s.report_type+' #'+s.id]);
      if(type.value==='Media connection')rows=Object.keys(await get('/media-connections')).map(name=>[name,name]);
      if(type.value==='Plugin')rows=await Promise.all(state.ops.filter(v=>v.startsWith('Plugin · ')).map(async n=>[await namedKey(n),n]));
      if(token!==objectSeq||!dialog.isConnected)return;
      object.replaceChildren(new Option('All objects',''),...rows.map(([id,n])=>new Option(n,id)));
      if(key&&!rows.some(([id])=>String(id)===key))object.add(new Option('Object '+key,key));
      object.value=key;
    }
    async function load(append=false){
      const token=++seq;
      try {
        const p=new URLSearchParams();
        for(const k of ['type','object','action','actor','from','until'])if(form.elements[k].value)p.set(k,form.elements[k].value);
        if(uid){p.delete('object');p.set('uid',uid);}
        if(append&&next)p.set('before',next);
        if(!append)list.replaceChildren();
        older.hidden=true;status.textContent='Loading…';
        const data=await get('/audit/events?'+p);
        if(token!==seq||!dialog.isConnected)return;
        for(const e of data.events){
          const row=tags('div');row.className='item';
          const desc=[e.stamp+' UTC',e.action,typeName(e.kind),e.object_key && e.object_key.length<25?'#'+e.object_key:null,e.actor].filter(Boolean).join(' · ');
          const parts=desc.split(' · ');
          row.append(tags('strong',parts.slice(1).join(' · ')),tags('small',parts[0]));
          const look=button('Details',async()=>{
            try{viewDetails(await get('/audit/events/'+e.id),async(k,id)=>{
              uid=id;type.value=k;await objects();await load();
            });}catch(err){status.textContent=err.message;}
          });look.setAttribute('aria-label','Details: '+desc);
          row.append(look);list.append(consoleShell.line(row));
        }
        const limit=p.has('object')||p.has('uid')?100:1000;
        next=list.childElementCount<limit?data.next:null;older.hidden=!next;
        status.textContent=!list.children.length?'No matching events.':uid?'Showing the selected object’s history.':'';
      }catch(err){if(token===seq)status.textContent=err.message;}
    }
    type.value=initialType;
    type.onchange=async()=>{uid=null;await objects();};
    object.onchange=()=>{uid=null;};
    form.onsubmit=e=>{e.preventDefault();load();};
    form.elements.clear.onclick=async()=>{uid=null;form.reset();await objects();await load();};
    await objects(initialKey);await load();
  };
  const style=tags('style');style.textContent='.audit-dialog{width:min(950px,96vw);max-height:90vh;overflow:auto}.audit-filters{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:12px}.audit-filters label{margin:0}.audit-results .item{padding:6px 0}.audit-results{margin-bottom:12px}dialog dd{overflow-wrap:anywhere}dialog td,dialog th{padding:4px 8px;text-align:left;overflow-wrap:anywhere}';document.head.append(style);
})();
