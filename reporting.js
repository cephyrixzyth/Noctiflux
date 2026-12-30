(() => {
  const reportLabels = {"processing-summary":"Processing summary","library-savings":"Library savings",codecs:"Codecs",languages:"Languages",files:"Files","optimized-files":"Optimized files","optimize-summary":"Optimize summary","files-processed":"Files processed","flow-element-execution":"Element runs","detected-file-types":"Detected file types"}
  const tag = (name, text) => {
    const element = document.createElement(name)
    if (text !== undefined) element.textContent = text
    return element
  }
  const options = (select, items, all) => {
    const previous = select.value
    select.replaceChildren(new Option(all, ''), ...items.map(x => new Option(consoleLanguage.state(x), x)))
    if (items.includes(previous)) select.value = previous
  }
  const formatBytes = (n, precision=2) => {
    if (n === null) return 'Unknown'
    const units = ['B','KB','MB','GB','TB']
    if (n < 0) return '−'+formatBytes(-n, precision)
    let value = n, unit = 0
    while (value >= 1000 && unit < units.length - 1) {
      value /= 1000
      unit++
    }
    return value.toFixed(precision)+' '+units[unit]
  }
  const span=seconds=>seconds<60?seconds.toLocaleString(undefined,{maximumFractionDigits:1})+' s'
    :seconds<3600?Math.floor(seconds/60)+' min '+Math.round(seconds%60)+' s'
    :Math.floor(seconds/3600).toLocaleString()+' h '+Math.floor(seconds%3600/60)+' min'
  const parseUTC = s => s ? Date.parse(s.replace(' ', 'T') + 'Z') : NaN
  let records = [], watchedStorage = [], matching = [], prev = '', views
  function mount(host) {
    const controls = tag('div')
    controls.className='report-filters'
    const filter = (name, type) => {
      const label = tag('label', name), field = tag(type)
      label.append(field); controls.append(label); field.addEventListener('input', ()=>update())
      return field
    }
    const search = filter('Filename', 'input'), flow = filter('Blueprint', 'select')
    const agent = filter('Agent','select'), state = filter('Status', 'select'), days = filter('Queued within', 'select')
    search.type = 'search'
    days.append(new Option('Any time', ''),new Option('Past 24 hours', '1'),new Option('Past 7 days','7'),new Option('Past 30 days','30'))
    const side = filter('Media breakdown', 'select')
    side.append(new Option('Input media','input_media'),new Option('Output media','output_media'))
    const finishedFrom=filter('Finished from (UTC)','input'),finishedThrough=filter('Finished through (UTC)','input')
    finishedFrom.type='date';finishedThrough.type='date'
    const metrics = tag('div'), breakdown = tag('ul'), history = tag('div'), navigation = tag('div')
    const previous = tag('button','Previous'), next = tag('button','Next'), range = tag('span')
    navigation.className='row'
    previous.onclick=()=>{views.page--; drawPage()}
    next.onclick=()=>{views.page++; drawPage()}
    navigation.append(previous,range,next)
    const download = tag('button','Export CSV')
    download.onclick = exportCSV
    const jsonLink=tag('a','Export JSON')
    jsonLink.href='/api/reports/export';jsonLink.download='noctiflux-reports.json'
    metrics.className='report-totals'
    const selectReport=tag('button','Run a report');selectReport.onclick=onDemandEditor
    jsonLink.className='button';selectReport.className='hot'
    const fileView=tag('select'),fileLabel=tag('label','File list')
    fileView.add(new Option('Job history','history'))
    fileView.add(new Option('Processed files (alphabetical)','files'))
    fileView.onchange=()=>{views.page=0;drawPage()}
    fileLabel.append(fileView)
    const trends=tag('div')
    const head=consoleShell.head('Processed files',download,jsonLink,selectReport)
    host.append(head, controls, metrics, trends, breakdown, fileLabel, history, navigation,
      periodReport("Element runs","Executed","elements",drawElementReport),
      periodReport("Detected file types","Detected","detected-file-types",drawFileTypes,true))
    return {search, state, flow, agent, days, finishedFrom, finishedThrough, side, metrics, breakdown, trends, fileView, history, previous, next, range, page:0}
  }
  function periodReport(title,dateLabel,endpoint,draw,includeTime=false){
    const area=tag('details'),form=tag('form'),result=tag('div')
    area.append(tag('summary',title),form,result)
    const dateField=name=>{
      const label=tag('label',name),input=tag('input');input.type=includeTime?'datetime-local':'date'
      label.append(input);form.append(label);return input
    }
    const from=dateField(dateLabel+' from (UTC)'),through=dateField(dateLabel+' through (UTC)')
    const email=tag('input'),address=tag('label','Email')
    email.type='email';address.append(email);form.append(address)
    const run=tag('button','Run report');run.className='hot';form.append(run);form.className='report-filters'
    form.onsubmit=async event=>{
      event.preventDefault()
      const params=new URLSearchParams()
      if(from.value)params.set('since',from.valueAsNumber/1000)
      if(through.value)params.set('until',through.valueAsNumber/1000+(includeTime?60:86400))
      if(from.value && through.value && from.value>through.value){
        result.textContent='The end date must be on or after the start date.';return
      }
      run.disabled=true
      try{
        if(email.value.trim()){
          const bounds=Object.fromEntries([...params].map(([key,value])=>[key,Number(value)]))
          await post('/report-mail',{...bounds,email:email.value.trim(),report:endpoint})
          result.textContent='Report emailed.'
        }else{
          const response=await fetch('/api/reports/'+endpoint+'?'+params)
          if(!response.ok)throw new Error('Report request failed ('+response.status+')')
          draw(result,await response.json())
        }
      }catch(error){result.textContent=error.message}
      finally{run.disabled=false}
    }
    return area
  }
  function reportTable(first, second, rows){
    const table=tag('table'),head=table.createTHead().insertRow(),body=table.createTBody()
    for(const title of [first,second]){
      const cell=tag('th',title);cell.scope='col';head.append(cell)
    }
    for(const [label,value] of rows){
      const row=body.insertRow()
      row.insertCell().textContent=label;row.insertCell().textContent=String(value)
    }
    return table
  }
  function drawElementReport(result, rows){
    if(!rows.length){result.textContent='No recorded executions during this period.';return}
    result.replaceChildren(reportTable('Element','Execution count',rows.map(({element,count})=>[element,count])))
  }
  function drawFileTypes(result, report){
    result.replaceChildren(tag('strong','Total files: '+report.totalFiles.toLocaleString()))
    for(const [key,label] of [['video','Video'],['audio','Audio'],['image','Image']]){
      const rows=report[key]
      result.append(tag('h3',label+' codecs: '+rows.length.toLocaleString()))
      if(rows.length)result.append(reportTable(label+' codec','Files',rows.map(({codec,count})=>[codec,count])))
    }
  }
  function agentTable(host,jobs,title){
    const agentCounts=new Map()
    for(const job of jobs){
      const name=job.agent || 'Unknown agent'
      agentCounts.set(name,(agentCounts.get(name)||0)+1)
    }
    if(agentCounts.size){
      const table=tag('table'),header=tag('tr')
      table.append(tag('caption',title))
      header.append(tag('th','Agent'),tag('th','Files'));table.append(header)
      for(const [name,count] of [...agentCounts].sort((a,b)=>b[1]-a[1] || a[0].localeCompare(b[0]))){
        const row=tag('tr');row.append(tag('td',name),tag('td',String(count)));table.append(row)
      }
      host.append(table)
    }
  }
  function optimizedReports(host,jobs){
    const rows=jobs.filter(job=>job.status==='Complete' && job.optimization)
    if(!rows.length)return
    const details=tag('details'),table=tag('table'),header=table.createTHead().insertRow()
    details.append(tag('summary','Optimized files ('+rows.length+')'),table)
    for(const title of ['File','Agent','Encoder','Source resolution','Evaluations','VMAF','Encoding value','Processing minutes','Storage saved']){
      header.append(tag('th',title))
    }
    const body=table.createTBody(),metrics=new Map()
    const number=n=>Number.isFinite(n)?n.toLocaleString(undefined,{maximumFractionDigits:2}):'Unknown'
    for(const job of rows){
      const m=job.optimization,minutes=(parseUTC(job.finished)-parseUTC(job.started))/60000
      const saved=job.input_bytes>0 && Number.isFinite(job.output_bytes)?100*(1-job.output_bytes/job.input_bytes):null
      const row=body.insertRow()
      for(const value of [job.name,job.agent||'Unknown',m.encoder,m.width+'×'+m.height,m.evaluations,number(m.vmaf),number(m.quality),number(minutes),saved===null?'Unknown':number(saved)+'%']){
        row.insertCell().textContent=value
      }
      for(const [label,value] of [['Encoding value',m.quality],['VMAF',m.vmaf],['Evaluations',m.evaluations],['Processing minutes',minutes],['Storage saved (%)',saved]]){
        if(!Number.isFinite(value))continue
        if(!metrics.has(label))metrics.set(label,[])
        metrics.get(label).push({value,name:job.name})
      }
    }
    const summary=tag('table'),heading=summary.createTHead().insertRow()
    summary.append(tag('caption','Optimize summary'))
    for(const label of ['Metric','Lowest','Highest','Average','Median','Lowest file','Highest file'])heading.append(tag('th',label))
    const summaryBody=summary.createTBody()
    for(const [label,entries] of metrics){
      entries.sort((a,b)=>a.value-b.value || a.name.localeCompare(b.name))
      const mid=Math.floor(entries.length/2),low=entries[0],high=entries.at(-1)
      const median=(entries[mid].value+entries[Math.floor((entries.length-1)/2)].value)/2
      const row=summaryBody.insertRow()
      for(const value of [label,number(low.value),number(high.value),number(entries.reduce((a,b)=>a+b.value,0)/entries.length),number(median),low.name,high.name])row.insertCell().textContent=value
    }
    details.append(summary)
    const measured=rows.filter(job=>Number.isFinite(job.input_bytes))
    const times=metrics.get('Processing minutes')||[]
    details.append(tag('p','Total original size: '+formatBytes(measured.length?measured.reduce((sum,j)=>sum+j.input_bytes,0):null)+
      ' · Total processing minutes: '+number(times.length?times.reduce((sum,t)=>sum+t.value,0):null)))
    agentTable(details,rows,'Optimized files by agent')
    const trends=tag('div');details.append(trends)
    drawTrends(trends,rows,'Daily optimization trends')
    const item=tag('li');item.append(details);host.append(item)
  }
  function drawTrends(host,jobs,title='Daily processing trends'){
    host.replaceChildren()
    const daily=new Map(), dayMs=86400000
    for(const job of jobs){
      const finished=parseUTC(job.finished)
      if(!Number.isFinite(finished))continue
      const day=Math.floor(finished/dayMs)
      const row=daily.get(day) || {count:0,bytes:null,seconds:null}
      row.count++
      if(Number.isFinite(job.input_bytes))row.bytes=(row.bytes||0)+job.input_bytes
      const elapsed=(finished-parseUTC(job.started))/1000
      if(Number.isFinite(elapsed) && elapsed>=0)row.seconds=(row.seconds||0)+elapsed
      daily.set(day,row)
    }
    const dates=[...daily.keys()].sort((a,b)=>a-b)
    if(!dates.length)return
    const first=dates[0],last=dates.at(-1)
    const date=day=>new Date(day*dayMs).toISOString().slice(0,10)
    const details=tag('details'),table=tag('table'),header=tag('tr')
    for(const label of ['Finished (UTC)','Files','Measured input','Measured processing time'])header.append(tag('th',label))
    table.append(header)
    host.append(tag('h3',title))
    // A consecutive stretch of idle days draws a flat zero line between its endpoints.
    const points=[]
    for(const day of dates){
      const previous=points.at(-1)?.day
      if(previous!==undefined && day>previous+1){
        points.push({day:previous+1,count:0,bytes:0,seconds:0})
        if(day>previous+2)points.push({day:day-1,count:0,bytes:0,seconds:0})
      }
      const row=daily.get(day)
      points.push({day,...row})
      const tr=tag('tr')
      for(const value of [date(day),row.count,formatBytes(row.bytes),row.seconds===null?'Unknown':span(row.seconds)])tr.append(tag('td',String(value)))
      table.append(tr)
    }
    const charts=tag('div')
    charts.className='report-trends'
    // One day is a single dot, which says less than the table does.
    if(first===last)host.append(tag('p','The charts start once jobs have finished on two different days.'))
    else host.append(charts)
    for(const [key,label,format] of first===last?[]:[['count','Files processed',String],['bytes','Measured input size',n=>formatBytes(n,0)],['seconds','Measured processing time',span]]){
      let max=0
      for(const point of points)max=Math.max(max,point[key]||0)
      const figure=tag('figure'),canvas=tag('canvas')
      canvas.width=400;canvas.height=100
      canvas.style.cssText='width:100%;height:84px;display:block'
      canvas.setAttribute('role','img');canvas.setAttribute('aria-label',label+' from '+date(first)+' to '+date(last))
      figure.append(tag('figcaption',label),canvas,tag('small',date(first)+' — '+date(last)+' UTC · scale 0–'+format(max)))
      charts.append(figure)
      const ctx=canvas.getContext('2d')
      ctx.strokeStyle=consoleShell.color('line2');ctx.beginPath();ctx.moveTo(4,94);ctx.lineTo(396,94);ctx.stroke()
      ctx.strokeStyle=ctx.fillStyle=consoleShell.color('accent');ctx.lineWidth=2
      let previous=null
      for(const point of points){
        if(point[key]===null){previous=null;continue}
        const x=4+392*(point.day-first)/(last-first),y=94-88*point[key]/(max||1)
        if(previous){ctx.beginPath();ctx.moveTo(...previous);ctx.lineTo(x,y);ctx.stroke()}
        ctx.beginPath();ctx.arc(x,y,2,0,Math.PI*2);ctx.fill()
        previous=[x,y]
      }
    }
    details.append(tag('summary','Daily measurements'),table);host.append(details)
  }
  function streamDistribution(host,measured,field,kind){
    const counts=new Map()
    for(const media of measured){
      for(const stream of media.streams){
        if(stream.kind!==kind || stream.attached_picture || !stream[field])continue
        counts.set(stream[field],(counts.get(stream[field])||0)+1)
      }
    }
    if(counts.size<(field==='language'?2:1))return
    const entries=[...counts].sort((a,b)=>b[1]-a[1] || a[0].localeCompare(b[0]))
    const total=entries.reduce((sum,entry)=>sum+entry[1],0)
    const title=kind[0].toUpperCase()+kind.slice(1)+(field==='codec'?' codecs':' languages')
    const item=tag('li'),details=tag('details'),map=tag('div'),table=tag('table')
    details.append(tag('summary',title+' · '+total+' stream occurrences'))
    map.style.cssText='position:relative;height:160px;margin:12px 0;overflow:hidden'
    map.setAttribute('aria-hidden','true')
    function partition(start,end,weight,x,y,w,h){
      if(end-start===1){
        const [name,count]=entries[start],cell=tag('div',name)
        cell.title=name+' · '+count
        cell.style.cssText='position:absolute;box-sizing:border-box;overflow:hidden;border:1px solid var(--panel);color:white;padding:2px'
        Object.assign(cell.style,{left:x+'%',top:y+'%',width:w+'%',height:h+'%',backgroundColor:'hsl('+((start*47+18)%360)+' 48% 32%)'})
        map.append(cell);return
      }
      let split=start+1,first=entries[start][1]
      while(split<end-1 && Math.abs(weight/2-first-entries[split][1])<Math.abs(weight/2-first)){
        first+=entries[split++][1]
      }
      const ratio=first/weight
      if(w>=h){
        partition(start,split,first,x,y,w*ratio,h)
        partition(split,end,weight-first,x+w*ratio,y,w*(1-ratio),h)
      }else{
        partition(start,split,first,x,y,w,h*ratio)
        partition(split,end,weight-first,x,y+h*ratio,w,h*(1-ratio))
      }
    }
    partition(0,entries.length,total,0,0,100,100)
    const header=tag('tr')
    header.append(tag('th',field==='codec'?'Codec':'Language'),tag('th','Occurrences'))
    table.append(header)
    for(const [name,count] of entries){
      const row=tag('tr');row.append(tag('td',name),tag('td',String(count)));table.append(row)
    }
    details.append(map,table)
    if(field==='codec'){
      const extremes=count=>entries.filter(entry=>entry[1]===count).map(entry=>entry[0]).join(', ')
      details.append(tag('small','Most frequent: '+extremes(entries[0][1])+' · Least frequent: '+extremes(entries.at(-1)[1])+
        ' · Average occurrences: '+(total/entries.length).toLocaleString(undefined,{maximumFractionDigits:2})))
    }
    item.append(details);host.append(item)
  }
  function libraryDistribution(libraries){
    const rows=[...libraries.values()].sort((a,b)=>b.count-a.count || a.name.localeCompare(b.name))
    const total=rows.reduce((sum,row)=>sum+row.count,0)
    const maximum=rows.reduce((max,row)=>Math.max(max,row.bytes||0),0)
    const details=tag('details'),pie=tag('div'),table=tag('table')
    details.append(tag('summary','Library distribution'))
    pie.style.cssText='width:min(140px,100%);aspect-ratio:1;border-radius:50%;margin:12px 0'
    pie.setAttribute('aria-hidden','true')
    const header=table.createTHead().insertRow()
    for(const title of ['Library','Files processed','Original file size'])header.append(tag('th',title))
    let count=0
    const stops=[],body=table.createTBody()
    rows.forEach((library,index)=>{
      const color='hsl('+((index*137+18)%360)+' 55% 43%)'
      const start=count/total*100
      count+=library.count
      stops.push(color+' '+start+'% '+(count/total*100)+'%')
      const row=body.insertRow(),name=row.insertCell(),marker=tag('span')
      marker.style.cssText='display:inline-block;width:.8em;height:.8em;margin-right:.4em;background:'+color
      name.append(marker,document.createTextNode(library.name))
      row.insertCell().textContent=String(library.count)
      const size=row.insertCell()
      size.textContent=formatBytes(library.bytes)
      if(library.bytes!==null && maximum>0){
        const bar=tag('div')
        bar.style.cssText='height:6px;background:'+color+';width:'+(100*library.bytes/maximum)+'%'
        size.append(bar)
      }
    })
    pie.style.background='conic-gradient('+stops.join(',')+')'
    details.append(pie,table)
    return details
  }
  function update(keep=false) {
    const {search,state,flow,days,metrics,breakdown} = views
    const open=new Set(keep===true?[...breakdown.querySelectorAll('details[open]>summary')].map(summary=>summary.textContent):[])
    const term=search.value.toLocaleLowerCase(), cutoff=Date.now()-Number(days.value)*86400000
    const from=views.finishedFrom.valueAsNumber, through=views.finishedThrough.valueAsNumber
    views.finishedThrough.min=views.finishedFrom.value
    views.finishedFrom.max=views.finishedThrough.value
    matching=records.filter(r=>(!state.value || r.status===state.value) && (!flow.value || r.flow===flow.value)
      && (!views.agent.value || r.agent===views.agent.value)
      && r.name.toLocaleLowerCase().includes(term) && (!days.value || parseUTC(r.queued)>=cutoff)
      && (!Number.isFinite(from) || parseUTC(r.finished)>=from)
      && (!Number.isFinite(through) || parseUTC(r.finished)<through+86400000))
    let count=0, input=0, output=0
    const counts = new Map(), flows = new Map()
    for(const job of matching){
      counts.set(job.status,(counts.get(job.status)||0)+1)
      const flowStats=flows.get(job.flow) || {jobs:0, complete:0, failed:0}
      flowStats.jobs++; if(job.status==="Complete") flowStats.complete++; if(job.status==="Failed") flowStats.failed++
      flows.set(job.flow,flowStats)
      if(job.status==='Complete' && Number.isFinite(job.input_bytes) && Number.isFinite(job.output_bytes)){
        count++;input+=job.input_bytes;output+=job.output_bytes
      }
    }
    const total=(label,value,detail)=>{
      const tile=tag('div')
      tile.append(tag('span',label),tag('strong',value),tag('small',detail))
      return tile
    }
    const files=n=>n+(n===1?' file':' files')
    metrics.replaceChildren(total('Jobs',matching.length.toLocaleString(),[...counts].map(([s,n])=>n+' '+consoleLanguage.state(s).toLowerCase()).join(' · ')||'None match these filters'),
      total(output>input?'Space added':'Space saved',count?formatBytes(Math.abs(input-output)):'–',
        count?formatBytes(input)+' in, '+formatBytes(output)+' out, '+files(count)+' measured':'No completed jobs with measured file sizes'))
    const processed=matching.filter(job=>job.status==='Complete' || job.status==='Failed')
    drawTrends(views.trends,processed)
    // SQLite report rankings use binary filename and ID order to resolve ties.
    function tie(a,b){
      const compare=(x,y)=>{
        const left=Array.from(String(x??'')),right=Array.from(String(y??''))
        for(let i=0;i<Math.min(left.length,right.length);i++){
          const difference=left[i].codePointAt(0)-right[i].codePointAt(0)
          if(difference)return difference
        }
        return left.length-right.length
      }
      return compare(a.name,b.name)||compare(a.id,b.id)
    }
    const timed=processed.map(job=>({job,seconds:(parseUTC(job.finished)-parseUTC(job.started))/1000}))
      .filter(row=>Number.isFinite(row.seconds) && row.seconds>=0).sort((a,b)=>b.seconds-a.seconds||tie(a.job,b.job))
    const sized=processed.filter(job=>Number.isFinite(job.input_bytes)).sort((a,b)=>b.input_bytes-a.input_bytes||tie(a,b))
    const savings=processed.filter(job=>job.status==='Complete' && Number.isFinite(job.input_bytes) && Number.isFinite(job.output_bytes))
      .map(job=>({job,bytes:job.input_bytes-job.output_bytes})).filter(row=>row.bytes>0).sort((a,b)=>b.bytes-a.bytes||tie(a.job,b.job))
    breakdown.replaceChildren()
    optimizedReports(breakdown,processed)
    if(watchedStorage.length){
      const item=tag('li'),detail=tag('details'),table=tag('table'),header=tag('tr')
      detail.append(tag('summary','All-time watched library storage'))
      for(const label of ['Library','Files','Original size','Final size','Net saved'])
        header.append(tag('th',label))
      table.append(header)
      let files=0,original=0,final=0
      const storageRow=(name,count,input,output)=>{
        const row=tag('tr'),saved=input-output
        for(const value of [name,count,formatBytes(input),formatBytes(output),(saved<0?'−':'')+formatBytes(Math.abs(saved))])
          row.append(tag('td',String(value)))
        table.append(row)
      }
      for(const library of watchedStorage){
        files+=library.totalFiles;original+=library.originalSize;final+=library.finalSize
        storageRow(library.library,library.totalFiles,library.originalSize,library.finalSize)
      }
      storageRow('Total',files,original,final)
      detail.append(table);item.append(detail);breakdown.append(item)
    }
    const inputBytes=sized.reduce((sum,job)=>sum+job.input_bytes,0),elapsed=timed.reduce((sum,row)=>sum+row.seconds,0)
    metrics.append(total('Input size',sized.length?formatBytes(inputBytes):'–',
        sized.length?formatBytes(inputBytes/sized.length)+' on average, '+files(sized.length):'No measured files'),
      total('Processing time',timed.length?span(elapsed):'–',
        timed.length?span(elapsed/timed.length)+' on average, '+span(timed.at(-1).seconds)+' to '+span(timed[0].seconds):'No finished jobs'))
    const libraryTotals=new Map()
    for(const job of processed){
      if(!job.library_uid)continue
      const library=libraryTotals.get(job.library_uid) || {name:job.library_name || job.library_uid,count:0,measured:0,saved:0,bytes:null}
      library.count++
      if(Number.isFinite(job.input_bytes))library.bytes=(library.bytes??0)+job.input_bytes
      if(job.status==='Complete' && Number.isFinite(job.input_bytes) && Number.isFinite(job.output_bytes)){
        library.measured++
        library.saved+=job.input_bytes-job.output_bytes
      }
      libraryTotals.set(job.library_uid,library)
    }
    if(processed.length){
      const item=tag('li'),table=tag('table'),header=tag('tr')
      table.append(tag('caption','Library savings'))
      for(const label of ['Library','Processed','Measured completions','Net savings'])header.append(tag('th',label))
      table.append(header)
      for(const library of [...libraryTotals.values()].sort((a,b)=>Number(!!b.measured)-Number(!!a.measured) || b.saved-a.saved || a.name.localeCompare(b.name))){
        const row=tag('tr')
        for(const value of [library.name,library.count,library.measured,library.measured?formatBytes(library.saved):'Unknown'])row.append(tag('td',String(value)))
        table.append(row)
      }
      item.append(table)
      if(libraryTotals.size)item.append(libraryDistribution(libraryTotals))
      breakdown.append(item)
    }
    function ranking(title,entries){
      if(!entries.length)return
      const details=tag('details'),list=tag('ol'),item=tag('li')
      details.append(tag('summary',title),list)
      for(const text of entries.slice(0,10))list.append(tag('li',text))
      item.append(details);breakdown.append(item)
    }
    if(processed.length){
      const item=tag('li')
      agentTable(item,processed,'Files processed by agent');breakdown.append(item)
    }
    ranking('Largest processed files',sized.map(job=>job.name+' · '+formatBytes(job.input_bytes)))
    ranking('Top storage savings',savings.map(row=>row.job.name+' · '+formatBytes(row.bytes)))
    ranking('Longest processing times',timed.map(row=>row.job.name+' · '+span(row.seconds)))
    if(flows.size){
      const item=tag('li'),table=tag('table'),header=table.createTHead().insertRow(),body=table.createTBody()
      table.append(tag('caption','Jobs by blueprint'))
      for(const label of ['Blueprint','Jobs','Complete','Failed'])header.append(tag('th',label))
      for(const [name,stats] of [...flows].sort((a,b)=>b[1].jobs-a[1].jobs)){
        const row=body.insertRow()
        for(const value of [name,stats.jobs,stats.complete,stats.failed])row.insertCell().textContent=String(value)
      }
      item.append(table);breakdown.append(item)
    }
    const measured = matching.map(job=>job[views.side.value]).filter(media=>media?.status==='measured')
    if(measured.length){
      const resolutions=new Map()
      let seconds=0, timed=0
      for(const media of measured){
        const streams=media.streams
        const sizes=new Set(streams.filter(s=>s.kind==='video' && !s.attached_picture && s.width && s.height).map(s=>s.width+'×'+s.height))
        for(const size of sizes)resolutions.set(size,(resolutions.get(size)||0)+1)
        if(media.duration_seconds!==null){seconds+=media.duration_seconds;timed++}
      }
      const direction=views.side.value==='input_media'?'Input':'Output'
      breakdown.append(tag('li',direction+' media measured in '+measured.length+' jobs'))
      if(timed) breakdown.append(tag('li','Total media duration '+span(seconds)+' across '+timed+' jobs'))
      for(const field of ['codec','language']){
        for(const kind of ['video','audio','subtitle'])streamDistribution(breakdown,measured,field,kind)
      }
      if(resolutions.size)breakdown.append(tag('li','Resolution (jobs) · '+[...resolutions].sort((a,b)=>b[1]-a[1]).map(([k,v])=>k+' ('+v+')').join(', ')))
    } else breakdown.append(tag('li', 'No measured '+(views.side.value==='input_media'?'input':'output')+' media in this selection.'))
    for(const detail of breakdown.querySelectorAll('details'))if(open.has(detail.querySelector('summary')?.textContent))detail.open=true
    // New records must not send a reader back to the first page.
    views.page=keep===true?Math.min(views.page||0,Math.max(0,Math.ceil(fileRows().length/15)-1)):0
    drawPage()
  }
  function fileRows(){
    return views.fileView.value==='files'?matching.filter(job=>['Complete','Failed'].includes(job.status))
      .sort((a,b)=>a.name.localeCompare(b.name,undefined,{sensitivity:'base'}) || String(a.id).localeCompare(String(b.id))):matching
  }
  function drawPage(){
    const {page,history,previous,next,range}=views
    const files=views.fileView.value==='files'
    const source=fileRows()
    const start=page*15, rows=source.slice(start,start+15)
    if(files){
      const table=tag('table'),head=table.createTHead().insertRow()
      table.append(tag('caption','Processed files'))
      for(const label of ['Filename','Blueprint','Status','Agent','Finished (UTC)','Original size','Output size'])head.append(tag('th',label))
      const body=table.createTBody()
      for(const job of rows){
        const row=body.insertRow()
        const filename=row.insertCell()
        if(job.id!=null && consoleArea(deskAccess,'Files'))filename.append(actionButton(job.name,()=>showJobViewer(job,'info')))
        else filename.textContent=job.name
        for(const value of [job.flow,consoleLanguage.state(job.status),job.agent,job.finished,formatBytes(job.input_bytes??null),formatBytes(job.output_bytes??null)]){
          row.insertCell().textContent=value??'Unknown'
        }
      }
      history.replaceChildren(table)
    } else history.replaceChildren(...rows.map(row=>{
      const box=tag('div');box.className='item'
      const stamp=row.queued?new Date(parseUTC(row.queued)).toLocaleString():'Queue time unknown'
      box.append(tag('strong',row.name),tag('small',[row.flow,consoleLanguage.state(row.status),stamp].join(' · ')))
      const media=row[views.side.value]
      if(media?.status==='measured'){
        const detail=tag('details'), streams=tag('ul')
        detail.append(tag('summary','Media streams'))
        for(const stream of media.streams){
          const resolution=stream.width && stream.height ? stream.width+'×'+stream.height : null
          streams.append(tag('li',[stream.kind,stream.codec,stream.language,resolution,
            stream.duration_seconds!=null ? span(stream.duration_seconds) : null].filter(Boolean).join(' · ')))
        }
        detail.append(streams); box.append(detail)
      }
      return box
    }))
    previous.disabled=!page;next.disabled=start+15>=source.length
    range.textContent=rows.length?(start+1)+'–'+(start+rows.length)+' of '+source.length:(files?'0 files':'0 jobs')
  }
  function exportCSV(){
    const fields=['id','name','flow','status','queued','started','finished','input_bytes','output_bytes','input_media','output_media','library_uid','library_name']
    const csvCell=v=>{
      let text=v && typeof v==='object'?JSON.stringify(v):String(v??'')
      if(/^[\s]*[=+@-]/.test(text)) text="'"+text
      return '"'+text.replaceAll('"','""')+'"'
    }
    const lines=[fields,...fileRows().map(r=>fields.map(k=>r[k]))]
    const link=tag('a');link.download='noctiflux-jobs.csv';link.href=URL.createObjectURL(new Blob([lines.map(r=>r.map(csvCell).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'}))
    link.click();setTimeout(()=>URL.revokeObjectURL(link.href),1000)
  }
  const directions={input:'Inbound',output:'Outbound',both:'Both'}
  const weekdays=['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday']
  function scheduleDescription(schedule){
    const clock=[schedule.hour,schedule.minute].map(v=>String(v).padStart(2,'0')).join(':')
    const timing=schedule.timing==='server'?' · Server calendar':' at '+clock+' UTC'
    if(schedule.frequency==='weekly')return 'Every '+weekdays[schedule.day-1]+timing
    if(schedule.frequency==='monthly')return 'Monthly on day '+schedule.day+(schedule.day>28?' (or the last day of the month)':'')+timing
    return 'Daily'+timing
  }

  async function reportOptions(){
    const response=await fetch('/report-schedule-options')
    if(!response.ok)throw new Error('Report filters are unavailable ('+response.status+')')
    return response.json()
  }
  function reportFileButton(name,id){
    const button=actionButton(name,()=>showJobViewer({id,name},'info'))
    button.type='button'
    return button
  }
  function reportPoint(value,unit,axis=false){
    if(value==null)return 'Unknown'
    if(axis&&!value)return ''
    if(unit!=='bytes')return String(Math.round(value*10)/10)
    if(!value)return '0'
    const units=['B','KB','MB','GB','TB']
    let index=0
    while(value>=1000&&index<units.length-1){value/=1000;index++}
    return value.toFixed(axis?0:2)+' '+units[index]
  }
  const plotColors=['#6FD3F5','#ebad65','#b3a4f2','#87bdea','#dc8eae','#a6cb7a']
  function processingAxis(lower,upper,unit,bar=false){
    if(bar){
      lower=Math.min(0,lower)
      upper=Math.max(0,upper)
    }else if(lower>=0){
      if(!upper)return Array.from({length:unit==='bytes'?6:2},(_,index)=>index)
      if(lower===upper)lower=0
      else if(lower>10){
        const padding=(upper-lower)*.05
        lower=Math.max(0,lower-padding)
        upper+=padding
      }
    }
    const span=upper-lower
    let intervals=span>1&&span<5?span+1:5
    if(unit!=='bytes')intervals=Math.min(intervals,Math.max(1,Math.ceil(span)))
    if(span>2){
      const estimate=span/(intervals-1)
      const magnitude=10**Math.floor(Math.log10(estimate))
      const step=Math.round(estimate/magnitude)*magnitude
      const first=Math.floor(lower/step)
      const last=Math.ceil(upper/step)
      return Array.from({length:last-first+1},(_,index)=>(first+index)*step)
    }
    if(lower===upper){
      if(!upper)upper=2
      else{lower-=.5;upper+=.5}
    }
    const step=(upper-lower)/intervals
    const ticks=[lower]
    for(let index=0;index<=intervals&&ticks.at(-1)<upper;index++)ticks.push(ticks.at(-1)+step)
    return ticks
  }
  function reportBarChart(model,figure,show,summary){
    const graph=tag('div')
    graph.className='report-bar-chart'
    const values=model.points.map(([,value])=>value)
    const minimum=summary?Math.min(0,...values):0
    const maximum=Math.max(summary?0:1,...values)
    const ticks=summary?processingAxis(minimum,maximum,model.unit,true):[minimum,maximum]
    const lower=ticks[0],upper=ticks.at(-1),span=upper-lower||1
    for(const [label,value] of model.points){
      const bar=tag('button'),fill=tag('span'),caption=tag('span',label)
      bar.type='button'
      bar.setAttribute('aria-label',label+' · '+reportPoint(value,model.unit))
      fill.style.setProperty('--bar-height',(100*(summary?Math.abs(value):value)/span)+'%')
      if(summary){
        const track=tag('span')
        track.className='report-bar-track'
        fill.style.setProperty('--bar-bottom',(100*(Math.min(0,value)-lower)/span)+'%')
        track.append(fill);bar.append(track,caption)
      }else bar.append(fill,caption)
      bar.onpointerenter=bar.onfocus=bar.onclick=()=>show(label,[value])
      graph.append(bar)
    }
    if(!summary){figure.append(graph);return}
    const panel=tag('div'),axis=tag('div')
    panel.className='report-scaled-bars';axis.className='report-bar-axis'
    axis.setAttribute('aria-hidden','true')
    for(const tick of ticks){
      const label=tag('span',reportPoint(tick,model.unit,true))
      label.style.bottom=(100*(tick-lower)/span)+'%'
      axis.append(label)
    }
    panel.append(axis,graph);figure.append(panel)
  }
  function reportDonutChart(model,figure,show){
    const graph=tag('div'),legend=tag('div')
    graph.className='report-donut-chart'
    graph.setAttribute('aria-hidden','true')
    legend.className='report-chart-controls'
    const items=model.points.map(([label,value],index)=>{
      const color=plotColors[index%plotColors.length]
      const key=tag('button',label)
      key.type='button'
      key.style.setProperty('--series-color',color)
      const item={label,value,color,key,visible:true}
      key.onfocus=key.onpointerenter=()=>{
        if(item.visible)show(label,[value])
      }
      legend.append(key)
      return item
    })
    let slices=[]
    function draw(){
      const visible=items.filter(item=>item.visible)
      const total=visible.reduce((sum,item)=>sum+item.value,0)
      let start=0
      slices=total?visible.map(item=>{
        const end=start+item.value/total
        const slice={...item,start,end}
        start=end
        return slice
      }):[]
      graph.style.background=slices.length?'conic-gradient('+slices.map(slice=>
        slice.color+' '+slice.start+'turn '+slice.end+'turn').join(', ')+')':''
    }
    for(const item of items){
      const {key,label,value}=item
      if(items.length===1){
        key.onclick=()=>show(label,[value])
        continue
      }
      key.setAttribute('aria-pressed','true')
      key.onclick=()=>{
        item.visible=!item.visible
        key.setAttribute('aria-pressed',String(item.visible))
        draw()
        if(item.visible)show(label,[value])
        else show('',[])
      }
    }
    draw()
    graph.onpointermove=event=>{
      const box=graph.getBoundingClientRect()
      const x=(event.clientX-box.left)/box.width-.5,y=(event.clientY-box.top)/box.height-.5
      const radius=Math.hypot(x,y)
      if(radius<.27||radius>.5)return
      const angle=(Math.atan2(x,-y)/(2*Math.PI)+1)%1
      const slice=slices.find(({start,end})=>angle>=start&&angle<end)
      if(slice)show(slice.label,[slice.value])
    }
    figure.append(graph,legend)
  }
  function reportTrendChart(model,figure,show,summary){
    const controls=tag('div'),canvas=tag('canvas'),range=tag('small')
    controls.className='report-chart-controls'
    range.className='report-chart-range'
    canvas.width=800;canvas.height=180
    canvas.tabIndex=0
    const hourly=model.interval==='hour'
    canvas.setAttribute('aria-label',model.title+' '+(hourly?'hourly':'daily')+' trend. Use arrow keys for values.')
    const pointLabel=point=>hourly?model.labels[point].slice(0,16).replace('T',' ')+' UTC':model.labels[point]
    const context=canvas.getContext('2d'),last=model.labels.length-1
    const dates=model.labels.map(date=>Date.parse(date))
    const left=50,right=780,top=8,bottom=146
    let first=0,end=last,selected=null,drag=null,mode='Zoom'
    const active=model.series.map(()=>true)
    const actions={}
    for(const label of ['Zoom','Pan','Reset']){
      const button=tag('button',label)
      button.type='button'
      if(label!=='Reset')button.setAttribute('aria-pressed',String(label===mode))
      button.onclick=()=>{
        if(label==='Reset'){
          first=0;end=last;draw();return
        }
        mode=label
        for(const name of ['Zoom','Pan'])actions[name].setAttribute('aria-pressed',String(name===mode))
      }
      controls.append(button);actions[label]=button
    }
    const seriesControls=tag('div')
    seriesControls.className='report-chart-controls'
    if(model.series.length>1)model.series.forEach(({label},index)=>{
      const button=tag('button',label)
      button.type='button'
      button.style.setProperty('--series-color',plotColors[index%plotColors.length])
      button.setAttribute('aria-pressed','true')
      button.onclick=()=>{
        active[index]=!active[index]
        button.setAttribute('aria-pressed',String(active[index]))
        draw()
        if(selected!==null)inspect(selected)
      }
      seriesControls.append(button)
    })
    function draw(){
      range.textContent=pointLabel(first)+' – '+pointLabel(end)
      context.clearRect(0,0,canvas.width,canvas.height)
      context.font='12px system-ui'
      context.textBaseline='middle'
      context.fillStyle=consoleShell.color('muted');context.strokeStyle=consoleShell.color('line2');context.lineWidth=1
      let minimum=Infinity,maximum=-Infinity
      model.series.forEach(({values},index)=>{
        if(active[index])for(let point=first;point<=end;point++){
          const value=values[point]||0
          minimum=Math.min(minimum,value);maximum=Math.max(maximum,value)
        }
      })
      if(maximum===-Infinity)minimum=maximum=0
      const ticks=summary?processingAxis(minimum,maximum,model.unit):[0,Math.max(1,maximum)]
      const lower=ticks[0],upper=ticks.at(-1),span=upper-lower||1
      const yFor=value=>bottom-(bottom-top)*(value-lower)/span
      for(const value of ticks){
        const y=yFor(value)
        context.fillText(reportPoint(value,model.unit,summary),2,y+5,45)
        context.beginPath();context.moveTo(left,y);context.lineTo(right,y);context.stroke()
      }
      model.series.forEach(({values},index)=>{
        if(!active[index])return
        context.strokeStyle=plotColors[index%plotColors.length];context.lineWidth=2
        context.beginPath()
        for(let point=first;point<=end;point++){
          const x=first===end?(left+right)/2:left+(right-left)*(dates[point]-dates[first])/(dates[end]-dates[first])
          const y=yFor(values[point]||0)
          if(point===first)context.moveTo(x,y)
          else context.lineTo(x,y)
          if(first===end)context.lineTo(x+1,y)
        }
        context.stroke()
      })
      context.fillText(pointLabel(first),left,bottom+18)
      if(first!==end){
        context.textAlign='right';context.fillText(pointLabel(end),right,bottom+18);context.textAlign='left'
      }
    }
    function pointAt(clientX){
      const box=canvas.getBoundingClientRect()
      const x=(clientX-box.left)*canvas.width/box.width
      const fraction=Math.max(0,Math.min(1,(x-left)/(right-left)))
      const date=dates[first]+(dates[end]-dates[first])*fraction
      let low=first,high=end
      while(high-low>1){
        const middle=Math.floor((low+high)/2)
        if(dates[middle]<date)low=middle
        else high=middle
      }
      return date-dates[low]<=dates[high]-date?low:high
    }
    function inspect(point){
      selected=point
      const values=model.series.flatMap(({values,label},index)=>active[index]?[{value:values[point],label}]:[])
      show(pointLabel(point),values.map(({value})=>value),model.series.length>1?values.map(({label})=>label):[])
    }
    canvas.onpointermove=event=>inspect(pointAt(event.clientX))
    canvas.onpointerdown=event=>{
      if(event.button!==0)return
      drag={point:pointAt(event.clientX),x:event.clientX}
      canvas.setPointerCapture(event.pointerId)
    }
    canvas.onpointercancel=()=>{drag=null}
    canvas.onpointerup=event=>{
      if(!drag)return
      const from=drag.point,to=pointAt(event.clientX)
      const moved=Math.abs(event.clientX-drag.x)>5
      drag=null
      if(!moved||from===to)return
      if(mode==='Pan'){
        const length=end-first
        first=Math.max(0,Math.min(last-length,first+from-to))
        end=first+length
      }else{
        first=Math.min(from,to);end=Math.max(from,to)
      }
      draw()
    }
    canvas.onkeydown=event=>{
      if(event.key!=='ArrowLeft'&&event.key!=='ArrowRight')return
      event.preventDefault()
      const step=event.key==='ArrowLeft'?-1:1
      inspect(Math.max(first,Math.min(end,(selected??first)+step)))
    }
    figure.append(controls,canvas,range,seriesControls)
    draw()
  }
  function reportTreemapChart(model,figure,show){
    const graph=tag('div')
    graph.className='report-treemap'
    for(const [index,tile] of model.tiles.entries()){
      const button=tag('button',tile.label)
      button.type='button'
      button.setAttribute('aria-label',tile.label+' · '+tile.value)
      button.style.left=tile.left*100+'%'
      button.style.top=tile.top*100+'%'
      button.style.width=tile.width*100+'%'
      button.style.height=tile.height*100+'%'
      button.style.setProperty('--tile-color',plotColors[index%plotColors.length])
      button.onpointerenter=button.onfocus=button.onclick=()=>show(tile.label,[tile.value])
      graph.append(button)
    }
    figure.append(graph)
  }
  function interactiveReportChart(model,report){
    const figure=tag('figure'),value=tag('output')
    figure.className='report-interactive-chart'
    figure.append(tag('figcaption',model.title),value)
    function show(label,values,names=[]){
      value.textContent=[label,...values.map((number,index)=>
        [names[index],reportPoint(number,model.unit)].filter(Boolean).join(' '))].join(' · ')
    }
    const draw={bar:reportBarChart,donut:reportDonutChart,trend:reportTrendChart,treemap:reportTreemapChart}[model.type]
    draw(model,figure,show,report==='processing-summary')
    return figure
  }
  function renderReportPreview(result,data,report){
    if(data.empty){
      result.replaceChildren(tag('p',data.body))
      return
    }
    const text=data.table?.summary ?? data.body
    const body=tag('pre','')
    body.style.cssText='white-space:pre-wrap;overflow-wrap:anywhere'
    const rowLinks=new Map(),labels=[]
    for(const link of data.fileLinks??[]){
      if(link.start==null)rowLinks.set(`${link.section}:${link.row}`,link.id)
      else labels.push(link)
    }
    if(labels.length){
      const chars=Array.from(text)
      let offset=0
      for(const {start,length,id} of labels){
        body.append(chars.slice(offset,start).join(''),reportFileButton(chars.slice(start,start+length).join(''),id))
        offset=start+length
      }
      body.append(chars.slice(offset).join(''))
    }else body.textContent=text
    result.replaceChildren(body)
    const sections=data.table?.sections ?? (data.table ? [data.table] : [])
    for(const [section,[caption,headers,rows]] of sections.entries()){
      const table=tag('table')
      table.createCaption().textContent=caption
      const heading=table.createTHead().insertRow(),content=table.createTBody()
      for(const label of headers){const cell=tag('th',label);cell.scope='col';heading.append(cell)}
      for(const [index,values] of rows.entries()){
        const row=content.insertRow()
        for(const value of values)row.insertCell().textContent=String(value??'')
        const id=rowLinks.get(`${section}:${index}`)
        if(id!=null)row.cells[0].replaceChildren(reportFileButton(row.cells[0].textContent,id))
      }
      const container=tag('div');container.style.overflowX='auto';container.append(table);result.append(container)
    }
    for(const chart of report==='optimized-files'?[]:data.charts){
      if(chart.plot){result.append(interactiveReportChart(chart.plot,report));continue}
      const picture=tag('img');picture.alt=chart.label;picture.src='data:image/png;base64,'+chart.data
      picture.style.maxWidth='100%'
      const figure=tag('figure')
      figure.style.marginInline='0'
      figure.append(picture,tag('figcaption',chart.label))
      result.append(figure)
    }
  }
  async function onDemandEditor(){
    let catalog
    try{catalog=await reportOptions()}
    catch(error){document.getElementById('error').textContent=error.message;return}
    const dialog=tag('dialog'),form=tag('form'),notice=tag('p'),result=tag('div')
    notice.setAttribute('role','alert');notice.hidden=true
    let noticeTimer
    function hideNotice(){
      clearTimeout(noticeTimer);notice.hidden=true;notice.textContent=''
    }
    dialog.className='report-schedule-dialog';dialog.append(form,notice,result)
    form.append(tag('h2','Run a report'))
    function field(title,control){
      const label=tag('label',title);label.append(control);form.append(label);return control
    }
    const kind=field('Report',tag('select')),direction=field('Media direction',tag('select'))
    for(const [value,label] of Object.entries(reportLabels))kind.add(new Option(label,value))
    for(const value of ['input','output'])direction.add(new Option(directions[value],value))
    const selection=reportFilterFields(form,{...catalog,types:catalog.onDemandTypes},{})
    function refresh(){
      selection.show(kind.value)
      direction.parentElement.hidden=!['codecs','languages'].includes(kind.value)
    }
    kind.onchange=refresh;refresh()
    const period=field('Period',tag('select'))
    for(const item of catalog.periods)period.add(new Option(item.name,item.id))
    period.add(new Option('Custom range','custom'));period.value='last31'
    const start=field('From (server time)',tag('input')),end=field('Through (server time)',tag('input'))
    const email=field('Email',tag('input'))
    start.type=end.type='datetime-local';email.type='email'
    function periodVisibility(){start.parentElement.hidden=end.parentElement.hidden=period.value!=='custom'}
    period.onchange=periodVisibility;periodVisibility()
    const close=tag('button','Close'),run=tag('button','Run report')
    close.onclick=()=>dialog.close();form.append(consoleShell.foot(close,run))
    result.setAttribute('aria-live','polite')
    form.onsubmit=async event=>{
      event.preventDefault();hideNotice();run.disabled=true
      try{
        const model={report:kind.value,direction:direction.parentElement.hidden?'both':direction.value,filters:selection.selected()}
        const preset=catalog.periods.find(item=>item.id===period.value)
        if(preset){
          model.period=preset.id
          if(preset.sinceMs!==undefined){model.sinceMs=preset.sinceMs;model.untilMs=preset.untilMs}
          else{model.since=preset.since;model.until=preset.until}
        }
        else if(start.value||end.value){
          model.period='custom'
          if(start.value)model.sinceLocal=start.value
          if(end.value)model.untilLocal=end.value
        }
        if(email.value.trim()){
          const response=await post('/report-mail',{...model,email:email.value.trim()})
          const delivery=await response.json()
          result.textContent=delivery.sent?'Report emailed.':delivery.message
        }else{
          const {filters,...bounds}=model,query=new URLSearchParams(bounds)
          for(const [key,values] of Object.entries(filters))for(const value of values)query.append(key,value)
          const response=await fetch('/report-preview?'+query)
          if(!response.ok)throw new Error('Could not run the report ('+response.status+')')
          const preview=await response.json()
          if(preview.empty&&model.report==='processing-summary'){
            result.replaceChildren();notice.textContent=preview.body;notice.hidden=false
            noticeTimer=setTimeout(hideNotice,5000)
          }else{
            renderReportPreview(result,preview,model.report)
            result.scrollIntoView({block:'nearest'})
          }
        }
      }catch(error){result.textContent=error.message}
      finally{run.disabled=false}
    }
    dialog.onclose=()=>{hideNotice();dialog.remove()};document.body.append(dialog);dialog.showModal()
  }
  function reportFilterFields(form,catalog,current){
    const fields=tag('div');fields.className='report-schedule-filters';form.append(fields)
    const controls={}
    for(const [key,title] of [['agents','Agents'],['libraries','Libraries'],['flows','Blueprints'],['tags','Tags'],['resolutions','Resolutions']]){
      const label=tag('label',title),select=tag('select'),chosen=new Set(current[key]||[])
      label.append(select);fields.append(label);select.multiple=true;select.size=4
      const available=new Set()
      for(const {name,uid} of catalog.options[key]){
        select.add(consoleLanguage.named(new Option(name,uid,false,chosen.has(uid))));available.add(uid)
      }
      for(const uid of chosen)if(!available.has(uid))select.add(new Option(uid,uid,false,true))
      controls[key]=select
    }
    const breakdown={}
    for(const [key,title] of [['agents','Agent breakdown'],['libraries','Library breakdown']]){
      const label=tag('label',title),select=tag('select')
      select.add(new Option('Combined','combined'))
      select.add(new Option('Separately','separate'))
      select.value=current.breakdown?.includes(key)?'separate':'combined'
      label.append(select);fields.append(label);breakdown[key]=select
    }
    return {show(kind){
      const applicable=catalog.types[kind]||[]
      for(const [key,control] of Object.entries(controls))control.parentElement.hidden=!applicable.includes(key)
      for(const control of Object.values(breakdown))control.parentElement.hidden=!applicable.includes('breakdown')
    },selected(){
      const chosen=Object.fromEntries(Object.entries(controls).filter(([,control])=>!control.parentElement.hidden)
        .map(([key,control])=>[key,[...control.selectedOptions].map(option=>option.value)]))
      const groups=Object.entries(breakdown).filter(([,control])=>!control.parentElement.hidden&&control.value==='separate')
      if(groups.length)chosen.breakdown=groups.map(([key])=>key)
      return chosen
    }}
  }
  async function scheduleEditor(schedule){
    let catalog
    try{catalog=await reportOptions()}
    catch(error){
      document.getElementById('error').textContent=error.message
      return
    }
    const dialog=tag('dialog'),form=tag('form'),error=tag('small')
    dialog.className='report-schedule-dialog'
    dialog.append(form)
    form.append(tag('h2',schedule?'Edit scheduled report':'Schedule report'))
    function field(title,control,destination=form){
      const label=tag('label',title)
      label.append(control);destination.append(label)
      return control
    }
    const name=field('Report name',tag('input'))
    name.required=true;name.maxLength=200
    const reportType=field('Report',tag('select'))
    for(const [value,label] of Object.entries(reportLabels))reportType.add(new Option(label,value))
    const direction=field('Media direction',tag('select'))
    for(const [value,label] of Object.entries(directions))direction.add(new Option(label,value))
    const savedFilters={...schedule?.filters}
    if(schedule?.agent&&!savedFilters.agents){
      const original=catalog.options.agents.find(item=>item.name===schedule.agent)
      if(original)savedFilters.agents=[original.uid]
    }
    const selection=reportFilterFields(form,catalog,savedFilters)
    function showOptions(){
      selection.show(reportType.value)
      direction.parentElement.hidden=!['codecs','languages'].includes(reportType.value)
    }
    reportType.onchange=showOptions;showOptions()
    const recipients=field('Email recipients',tag('textarea'))
    recipients.rows=3;recipients.required=true;recipients.placeholder='One address per line'
    const frequency=field('Frequency',tag('select'))
    for(const [value,label] of [['daily','Daily'],['weekly','Weekly'],['monthly','Monthly']])frequency.add(new Option(label,value))
    frequency.value=schedule?.frequency||'weekly'
    const day=field('Day',tag('select'))
    const timing=field('Delivery time',tag('select'))
    timing.add(new Option('Server calendar','server'))
    timing.add(new Option('Custom UTC time','utc'))
    timing.value=schedule?(schedule.timing||'utc'):'server'
    const clock=field('Time (UTC)',tag('input'))
    clock.type='time';clock.value='08:00';clock.required=true
    function showClock(){
      clock.disabled=timing.value!=='utc'
      clock.parentElement.hidden=clock.disabled
    }
    timing.onchange=showClock;showClock()
    function days(){
      const weekly=frequency.value==='weekly'
      day.parentElement.hidden=frequency.value==='daily'
      const labels=weekly?weekdays:Array.from({length:31},(_,i)=>String(i+1))
      day.replaceChildren(...labels.map((name,i)=>new Option(name,String(i+1))))
      if(weekly)day.value='7'
    }
    frequency.onchange=days;days()
    const enabled=field('Enabled',tag('input'))
    enabled.type='checkbox';enabled.checked=schedule?.enabled??true
    if(schedule){
      reportType.value=schedule.report_type;showOptions()
      name.value=schedule.name||reportLabels[schedule.report_type]||''
      direction.value=schedule.direction
      recipients.value=(schedule.recipients||[schedule.recipient]).join('\n')
      frequency.value=schedule.frequency;days();day.value=String(schedule.day)
      clock.value=[schedule.hour,schedule.minute].map(v=>String(v).padStart(2,'0')).join(':')
    }
    const save=tag('button',schedule?'Save':'Schedule'),cancel=tag('button','Cancel')
    cancel.onclick=()=>dialog.close()
    form.append(error,consoleShell.foot(cancel,save))
    form.onsubmit=async event=>{
      event.preventDefault();save.disabled=true
      try{
        await post('/report-schedules',{id:schedule?.id,name:name.value,enabled:enabled.checked,
          report_type:reportType.value,filters:selection.selected(),
          direction:direction.parentElement.hidden?'both':direction.value,
          recipients:recipients.value.split(/\r?\n/).map(address=>address.trim()).filter(Boolean),
          frequency:frequency.value,day:Number(day.value),timing:timing.value,time:clock.disabled?undefined:clock.value})
        dialog.close()
      }
      catch(e){error.textContent=e.message;save.disabled=false}
    }
    dialog.onclose=()=>dialog.remove()
    document.body.append(dialog);dialog.showModal()
  }
  function schedules(host,data){
    if(!consoleArea(data,'Reports',data.role==='admin'))return
    let area=host.querySelector('.report-schedules')
    const signature=JSON.stringify(data.reportSchedules||[])
    if(area?.dataset.signature===signature)return
    if(!area){area=tag('div');area.className='report-schedules';host.append(area)}
    area.dataset.signature=signature
    const add=tag('button','Schedule report');add.onclick=()=>scheduleEditor(null)
    area.replaceChildren(consoleShell.head('Scheduled reports',add))
    if(!data.reportSchedules?.length)area.append(tag('small','No scheduled reports yet.'))
    for(const s of data.reportSchedules||[]){
      const row=tag('div'),edit=tag('button','Edit'),remove=tag('button','Delete')
      const toggle=tag('button',s.enabled?'Disable':'Enable')
      edit.onclick=()=>scheduleEditor(s)
      row.className='item'
      const report=reportLabels[s.report_type]||s.report_type
      const details=[report,s.name?s.recipients.join(', '):'',
        ['codecs','languages'].includes(s.report_type)?directions[s.direction]||s.direction:'',s.agent,scheduleDescription(s),
        s.enabled?(s.timing==='server'?'Next check ':'Next ')+new Date(s.due*1000).toISOString().slice(0,16).replace('T',' ')+' UTC':'Disabled',consoleLanguage.state(s.status)]
      row.append(tag('strong',s.name||s.recipient),tag('small',details.filter(Boolean).join(' · ')),edit,toggle,remove)
      toggle.onclick=async()=>{
        toggle.disabled=true
        try{await post('/report-schedules',{action:'state',id:s.id,enabled:!s.enabled})}
        catch(e){row.append(tag('small',e.message))}
        finally{toggle.disabled=false}
      }
      remove.onclick=async()=>{if(confirm('Delete the scheduled report '+(s.name||s.recipient)+'?')){try{await post('/report-schedules',{action:'delete',id:s.id})}catch(e){row.append(tag('small',e.message))}}}
      area.append(consoleShell.line(row))
    }
  }
  window.renderReports = data => {
    const host=document.getElementById('reports')
    if(!host) return
    if(!Array.isArray(data.reports)){
      // Most replies leave out the history, but a changed schedule has to show at once.
      if(views) schedules(host,data)
      return
    }
    if(!views) views=mount(host)
    schedules(host,data)
    const signature=JSON.stringify([data.reports,data.watchedStorage])
    if(signature===prev) return
    prev=signature;records=data.reports;watchedStorage=data.watchedStorage||[]
    options(views.state,[...new Set(records.map(r=>r.status))].sort(),'All statuses')
    options(views.agent,[...new Set(records.map(r=>r.agent).filter(Boolean))].sort(),'All agents')
    options(views.flow,[...new Set(records.map(r=>r.flow))].sort(),'All blueprints')
    update(true)
  }
})()
