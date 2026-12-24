// Only this outer process sees Node. All authored code runs inside QuickJS WASM.
import fs from 'node:fs'
import {randomUUID} from 'node:crypto'
import variant from './webhook_vendor/wasm/index.mjs'
import {newQuickJSWASMModuleFromVariant} from './webhook_vendor/core/index.mjs'
import {createScriptFiles, createScriptHttp, createScriptNotify} from './script_helpers.mjs'
const hostName='noctiflux'
const cacheChannel=process.argv[2]==='--script-cache'
const webhookChannel=process.argv[2]==='--webhook-helpers'
const interactive=cacheChannel||webhookChannel
let pending=Buffer.alloc(0)
function readLine(){
  const chunks=[]
  for(;;){
    const newline=pending.indexOf(10)
    if(newline>=0){
      chunks.push(pending.subarray(0,newline))
      pending=pending.subarray(newline+1)
      return Buffer.concat(chunks).toString('utf8')
    }
    chunks.push(pending)
    const block=Buffer.allocUnsafe(8192)
    const read=fs.readSync(0,block,0,block.length,null)
    if(!read)throw Error('The script channel closed')
    pending=block.subarray(0,read)
  }
}
function writeLine(line){
  const data=Buffer.from(line+'\n')
  for(let written=0;written<data.length;){
    written+=fs.writeSync(1,data,written,data.length-written)
  }
}
const input=JSON.parse(interactive ? readLine() : fs.readFileSync(0,'utf8'))
function output(document){
  if(interactive)writeLine('{"result":'+document+'}')
  else process.stdout.write(document)
}

const systemScript=input.mode==="SystemTask" || input.mode==="AgentPreflight"
const module=await newQuickJSWASMModuleFromVariant(variant)
const runtime=module.newRuntime()
runtime.setMemoryLimit(24*1024*1024)
runtime.setMaxStackSize(512*1024)
const deadline=input.timeout===null ? Infinity : Date.now()+input.timeout*1000
let terminalFlowResponse=null
let terminalFlowResult=null
let fileTransferHostTime=0, flowProcessHostTime=0
const timedOut=()=>Date.now()>=deadline+fileTransferHostTime+flowProcessHostTime
const monitorFlow=cacheChannel && input.mode==="FlowScript"
let nextHeartbeat=monitorFlow ? performance.now()+5000 : Infinity
runtime.setInterruptHandler(()=>{
  if(monitorFlow){
    const now=performance.now()
    if(now>=nextHeartbeat){
      writeLine('{"flowHeartbeat":true}')
      nextHeartbeat=now+5000
    }
  }
  return terminalFlowResult!==null || timedOut()
})
const ctx=runtime.newContext()

async function modulePreparer(dynamic){
  if(!dynamic)return source=>source;
  const {init,parse}=await import("./webhook_vendor/module-lexer/lexer.mjs");
  await init;
  return source=>{
    const [references]=parse(source);
    const requests=references.filter(ref=>ref.d>=0);
    if(!requests.length)return source;
    let name="__noctifluxImportShared";
    while(source.includes(name))name+="_";
    const chunks=[];
    let offset=0;
    for(const request of requests){
      chunks.push(source.slice(offset,request.ss),name);
      offset=request.ss+"import".length;
    }
    chunks.push(source.slice(offset),`
function ${name}(specifier, options) {
  const requested = \`\${specifier}\`;
  if (!(requested.startsWith("./") || requested.startsWith("../")))
    throw Error("Dynamic import requires a relative Shared path: " + requested);
  if (!requested.endsWith(".js"))
    throw Error("Dynamic import requires a .js module: " + requested);
  return import(requested, options);
}
`);
    return chunks.join("");
  };
}

function setSharedLoader(modules,prepare,bootstrap,loadBootstrap){
  runtime.setModuleLoader(name=>{
    if(bootstrap && name===bootstrap)return loadBootstrap();
    const key=name.endsWith(".js")?name.slice(0,-3):name;
    if(Object.hasOwn(modules,key))return prepare(modules[key]);
    return {error:"Shared script is unavailable: "+name};
  });
}

function sharedEntry(modules,kind){
  let filename="Shared/.noctiflux-"+kind+".mjs";
  while(Object.hasOwn(modules,filename))filename+="_";
  return filename;
}

function reportGuestError(handle){
  try{
    if(terminalFlowResult!==null){output(JSON.stringify(terminalFlowResult));return}
    const error=ctx.dump(handle);
    output(JSON.stringify({ok:false,timeout:timedOut(),
      error:String(error?.message||"Script failed").slice(0,2000),log:[],
      ...(input.mode==="SystemTask"&&error?.name==="SyntaxError"?{taskErrorType:"SyntaxError"}:{})}));
  }finally{handle.dispose()}
}

function evaluateModule(source,filename,drain){
  const started=ctx.evalCode(source,filename,{type:"module"});
  if(started.error){reportGuestError(started.error);return}
  started.value.dispose();
  const result=ctx.getProp(ctx.global,"__noctifluxResult");
  try{
    if(!drain){
      output(ctx.getString(result)||JSON.stringify({ok:false,error:"Script returned no result"}));
      return;
    }
    const pending=runtime.executePendingJobs();
    if(pending.error){reportGuestError(pending.error);return}
    const finished=ctx.callFunction(result,ctx.undefined);
    if(finished.error){reportGuestError(finished.error);return}
    try{output(ctx.getString(finished.value))}
    finally{finished.value.dispose()}
  }finally{result.dispose()}
}

try {
  if(cacheChannel){
    const bridge=ctx.newFunction('cacheRequest',request=>{
      if(terminalFlowResponse!==null)return ctx.newString(terminalFlowResponse);
      const cache=JSON.parse(ctx.getString(request))
      writeLine(JSON.stringify({cache}))
      return ctx.newString(readLine())
    })
    try{ctx.setProp(ctx.global,'__noctifluxCacheRequest',bridge)}finally{bridge.dispose()}
    const installed=ctx.evalCode(String.raw`{
      const request=globalThis.__noctifluxCacheRequest;
      delete globalThis.__noctifluxCacheRequest;
      const encode=JSON.stringify, decode=JSON.parse;
      const call=(operation,key,value,minutes)=>{
        const reply=decode(request(encode({operation,key:key==null?null:String(key),value,minutes})));
        if(reply.error)throw Error(reply.error);
        return reply.value;
      };
      function expiration(minutes){
        const number=Number(minutes);
        if(!Number.isFinite(number) || number<0 || number>2147483647)throw TypeError('Expected a number of minutes');
        return Math.round(number);
      }
      Object.defineProperty(globalThis,'cache',{value:Object.freeze({
        get:key=>{
          const raw=call('get',key);
          if(raw==null || !String(raw).trim())return null;
          try{return decode(raw)}catch{return raw}
        },
        set:(key,value,minutes=0)=>{
          const text=encode(value===undefined?null:value);
          call('set',key,text,expiration(minutes));
        }
      })});
    }`)
    if(installed.error){installed.error.dispose();throw Error('Could not initialize Cache Store')}
    installed.value.dispose()
  }
  if(input.mode==="FlowScript" || systemScript){
    if(cacheChannel && input.notificationAccess===true){
      const bridge=ctx.newFunction('notify',request=>{
        writeLine(JSON.stringify({notify:JSON.parse(ctx.getString(request))}));
        return ctx.newString(readLine());
      });
      try{ctx.setProp(ctx.global,'__noctifluxNotificationRequest',bridge)}finally{bridge.dispose()}
    }
    if(cacheChannel && input.mode==="FlowScript" && Array.isArray(input.helpers)){
      const bridge=ctx.newFunction('helper',(operation,request)=>{
        writeLine(JSON.stringify({[ctx.getString(operation)]:JSON.parse(ctx.getString(request))}));
        return ctx.newString(readLine());
      });
      try{ctx.setProp(ctx.global,'__noctifluxHelperRequest',bridge)}finally{bridge.dispose()}
    }
    if(input.mode==="FlowScript"){
      const newId=ctx.newFunction('newId',()=>ctx.newString(randomUUID()));
      try{ctx.setProp(ctx.global,'__noctifluxNewId',newId)}finally{newId.dispose()}
    }
    if(cacheChannel && input.mode==="FlowScript"){
      if(input.streamFlowLog===true){
        const bridge=ctx.newFunction("flowLog",message=>{
          writeLine(JSON.stringify({flowLog:ctx.getString(message)}));
        });
        try{ctx.setProp(ctx.global,"__noctifluxFlowLog",bridge)}finally{bridge.dispose()}
      }
      for(const [enabled,channel,name] of [
        [input.workingFileAccess,'workingFile','__noctifluxWorkingFileRequest'],
        [input.variableAccess,'flowVariables','__noctifluxVariableRequest'],
        [input.filePropertyAccess,'fileProperty','__noctifluxFilePropertyRequest'],
        [Boolean(input.flowProcessHostTime),'flowProcess','__noctifluxFlowProcessRequest']
      ]){
        if(enabled!==true)continue;
        const bridge=ctx.newFunction(channel,(request,guestLog)=>{
          if(terminalFlowResponse!==null)return ctx.newString(terminalFlowResponse);
          const call=JSON.parse(ctx.getString(request));
          const transfer=channel==="workingFile" && ["set-thumbnail","download-file","log-image"].includes(call.operation);
          const processRequest=channel==="flowProcess";
          const started=transfer || processRequest ? Date.now() : 0;
          writeLine(JSON.stringify({[channel]:call}));
          const reply=readLine();
          if(transfer)fileTransferHostTime=Math.min(input.fileTransferHostTime*1000,fileTransferHostTime+Date.now()-started);
          if(processRequest)flowProcessHostTime=Math.min(input.flowProcessHostTime*1000,flowProcessHostTime+Date.now()-started);
          const response=JSON.parse(reply);
          if(response.terminal===true){
            terminalFlowResponse=reply;
            terminalFlowResult={ok:false,error:response.error.slice(0,2000),log:ctx.dump(guestLog)};
          }
          return ctx.newString(reply);
        });
        try{ctx.setProp(ctx.global,name,bridge)}finally{bridge.dispose()}
      }
    }
    const {modules = {}, ...guestInput}=input;
    const dynamic=Boolean(input.dynamicImports) || systemScript;
    const parameterNames=input.entry && Array.isArray(input.parameterNames) ? input.parameterNames : [];
    const named=input.entry && (parameterNames.length>0 || Boolean(input.imports) || dynamic);
    const scopeSetup=named || dynamic;
    if(named && (parameterNames.length!==input.parameters.length ||
        parameterNames.some(name=>typeof name!=="string" || !/^[A-Za-z_$][A-Za-z0-9_$]*$/.test(name)))){
      throw Error("Invalid named script parameter");
    }
    const prepare=await modulePreparer(dynamic);
    const runtimeModule="noctiflux:flow-runtime";
    setSharedLoader(modules,prepare,scopeSetup ? runtimeModule : null,()=>runtimeSource);
    const hasFFmpeg=Array.isArray(input.ffmpegArgs);
    const args=named ? "" : systemScript ? hostName+",log,vars" : hostName+(hasFFmpeg?",ffmpeg":"")+",log,job,vars";
    const end=named ? `return Script(${parameterNames.join(",")});` : input.entry ? "return Script;" : hasFFmpeg ? "return 1;" : "";
    const run=`function(${args}){\n${prepare(input.code)}\n${end}\n}`;
    const setup=`
  const payload=JSON.parse(${JSON.stringify(JSON.stringify(guestInput))});
  const scope=globalThis;
  const stringify=JSON.stringify;
  const serialize=stringify;
  const textValue=String;
  const numeric=Number;
  const arrayFrom=Array.from;
  const GuestTypeError=TypeError;
  const GuestError=Error;
  const GuestReferenceError=ReferenceError;
  const GuestPromise=Promise;
  const log=[];
  const emitFlowLog=scope.__noctifluxFlowLog;
  delete scope.__noctifluxFlowLog;
  let terminalFlowError=null;
  function append(level,v){
    if(terminalFlowError!==null || log.length>=80)return;
    const message=level+" "+textValue(v).slice(0,1000);
    log.push(message);
    if(emitFlowLog)emitFlowLog(message);
  }
  const logSink={info:v=>append("INFO",v),warn:v=>append("WARN",v),error:v=>append("ERROR",v),debug:v=>append("DEBUG",v)};
  const logApi=Object.freeze({info:logSink.info,warn:logSink.warn,error:logSink.error,debug:logSink.debug});
  const notificationRequest=scope.__noctifluxNotificationRequest;
  delete scope.__noctifluxNotificationRequest;
  const sendNotification=notificationRequest ? (_operation,data)=>{
    const reply=JSON.parse(notificationRequest(stringify(data)));
    if(reply.error)throw GuestError(reply.error);
  } : null;
  Object.defineProperty(scope,"notify",{
    value:(${createScriptNotify})(sendNotification,logSink),writable:true,enumerable:true,configurable:true
  });
  const helperRequest=scope.__noctifluxHelperRequest;
  delete scope.__noctifluxHelperRequest;
  if(helperRequest){
    const sendHelper=(operation,data)=>{
      const reply=JSON.parse(helperRequest(operation,stringify(data)));
      if(reply.error)throw GuestError(reply.error);
      return reply.value;
    };
    const offered={files:${createScriptFiles},http:${createScriptHttp}};
    for(const name of payload.helpers){
      if(name in offered)Object.defineProperty(scope,name,{
        value:offered[name](sendHelper),writable:true,enumerable:true,configurable:true
      });
    }
  }
  const hostApi=Object.freeze({status:()=>({...payload.status})});
  function variableSlot(values,key,create=false){
    const parts=key.split(".");
    const leaf=parts.pop();
    for(const part of parts){
      if(!Object.hasOwn(values,part) || values[part]==null || typeof values[part]!=="object"){
        if(!create)return null;
        Object.defineProperty(values,part,{value:{},configurable:true,enumerable:true,writable:true});
      }
      values=values[part];
    }
    return [values,leaf];
  }
  const variableKeys=new Set(payload.flow.variable_keys??Object.keys(payload.variables));
  const rawVariables=Object.assign(Object.create(null),payload.flow.variable_aliases);
  const variableStore=${input.mode === "FlowScript" || input.retainOnError === true} ? new Proxy(payload.variables,{
    get(values,key,receiver){
      if(typeof key!=="string" || !key.includes(".") || Object.hasOwn(values,key))
        return Reflect.get(values,key,receiver);
      const slot=variableSlot(values,key);
      return slot && Object.hasOwn(...slot) ? Reflect.get(...slot) : undefined;
    },
    set(values,key,value,receiver){
      if(typeof key!=="string")return Reflect.set(values,key,value,receiver);
      const inlineProjection=${input.mode==="FlowScript" && input.retainOnError===true && !input.entry} && !variableKeys.has(key.split(".",1)[0]);
      const slot=key.includes(".") && (variableKeys.has(key) || inlineProjection) && !Object.hasOwn(values,key)
        ? variableSlot(values,key,true) : [values,key];
      Object.defineProperty(slot[0],slot[1],{value,configurable:true,enumerable:true,writable:true});
      variableKeys.add(key);
      if(Object.hasOwn(rawVariables,key))rawVariables[key]=value;
      return true;
    },
    has(values,key){
      if(typeof key!=="string" || !key.includes(".") || Object.hasOwn(values,key))
        return Reflect.has(values,key);
      const slot=variableSlot(values,key);
      return slot ? Object.hasOwn(...slot) : false;
    },
    deleteProperty(values,key){
      const slot=typeof key==="string" && key.includes(".") && !Object.hasOwn(values,key)
        ? variableSlot(values,key) : [values,key];
      const removed=slot ? Reflect.deleteProperty(...slot) : true;
      if(removed){
        variableKeys.delete(key);
        delete rawVariables[key];
      }
      return removed;
    }
  }) : payload.variables;
  const parameters=Object.assign(Object.create(null),payload.scriptParameters);
  let failure="";
  const {plugin_names,tool_paths,processor_count,cpu_threads_override,variable_keys,variable_aliases,
    workflow_metadata,task_file_event,...facts}=payload.flow;
  // The host answers a working-file change under these keys.
  const working={WorkingFile:facts.working_file,WorkingFileName:facts.working_file_name,
    WorkingFileSize:facts.working_file_size,LastValidWorkingFileSize:facts.last_valid_working_file_size,
    IsDirectory:facts.is_directory,OriginalIsDirectory:facts.original_is_directory};
  const workingRequest=scope.__noctifluxWorkingFileRequest;
  const variableRequest=scope.__noctifluxVariableRequest;
  const propertyRequest=scope.__noctifluxFilePropertyRequest;
  const newId=scope.__noctifluxNewId;
  const processRequest=scope.__noctifluxFlowProcessRequest;
  delete scope.__noctifluxFlowProcessRequest;
  delete scope.__noctifluxNewId;
  delete scope.__noctifluxWorkingFileRequest;
  delete scope.__noctifluxVariableRequest;
  delete scope.__noctifluxFilePropertyRequest;
  const parse=JSON.parse;
  function requestFlowValue(bridge,request,encode=stringify){
    if(terminalFlowError!==null)throw GuestError(terminalFlowError);
    const response=parse(bridge(encode(request),log));
    if(response.terminal===true){
      terminalFlowError=response.error;
      try{terminalMetadata=parse(stringify(workflowMetadata()))}catch{}
    }
    if(response.error)throw GuestError(response.error);
    return response.value;
  }
  function updateWorkingFile(request){
    const {variables, operationResult, ...file}=requestFlowValue(workingRequest,request);
    Object.assign(working,file);
    for(const [key,value] of Object.entries(variables||{}))variableStore[key]=value;
    return operationResult ? {ok:!operationResult.IsFailed,error:operationResult.Error??null} : undefined;
  }
  function changeWorkingFile(operation,path,keepPrevious){
    return updateWorkingFile({operation,path,keepPrevious});
  }
  const metaTextFields=new Set(["metaid","title","subtitle","rating","overview","originallanguage",
                                "poster","backgroundimage","logoimage"]);
  const metaArrayFields=new Set(["creators","genres","tags"]);
  const metaIntegers=new Set(["seasonnumber","episodenumber","lastepisodenumber"]);
  const metaTypes=new Map([["movie",0],["tv",1],["music",2]]);
  function integer(value,subject){
    const number=typeof value==="string" && value.trim() ? numeric(value) : value;
    if(typeof number!=="number" || !Number.isFinite(number))throw GuestTypeError("Expected "+subject+" as a number");
    return Math.round(number);
  }
  function recordStatistic(name,value,average){
    const series=name==null?"":textValue(name);
    const bucket=average?integer(value,"the value"):(value==null?"":textValue(value));
    if(!series.trim() || (typeof bucket==="string" && !bucket.trim()))return null;
    return requestFlowValue(propertyRequest,{action:average?"record-average":"record-running-total",
      name:series,value:bucket});
  }
  function metaDate(value){
    if(value instanceof Date && !Number.isNaN(value.getTime()))return value.toISOString();
    if(typeof value==="string" && !Number.isNaN(Date.parse(value)))return value;
    throw GuestTypeError("Expected release_date as a date");
  }
  function metaArray(value){
    if(!Array.isArray(value))throw GuestTypeError("Expected a list");
    return arrayFrom(value,item=>item==null?null:textValue(item));
  }
  function metaCast(value){
    if(!Array.isArray(value))throw GuestTypeError("Expected cast as a list");
    return arrayFrom(value,member=>{
      if(member==null)return null;
      if(typeof member!=="object" || Array.isArray(member))throw GuestTypeError("Expected each cast member as an object");
      const fields=Object.fromEntries(Object.entries(member).map(([key,item])=>[key.toLowerCase(),item]));
      const field=(name,fallback)=>fields[name]==null ? fallback : textValue(fields[name]);
      return {actor:field("actor",""),role:field("role",""),photo:field("photo",null)};
    });
  }
  function setMetaReference(id,additionalId,metadata){
    if(metadata!=null && (typeof metadata!=="object" || Array.isArray(metadata)))
      throw GuestTypeError("Expected an object of metadata");
    if(id==null || metadata==null)return null;
    const uid=textValue(id);
    if(!uid.trim())return null;

    const fields=Object.create(null);
    for(const [key,value] of Object.entries(metadata)){
      if(value==null)continue;
      const field=key.toLowerCase().replaceAll("_","");
      if(metaTextFields.has(field))fields[field]=textValue(value);
      else if(metaArrayFields.has(field))fields[field]=metaArray(value);
      else if(metaIntegers.has(field))fields[field]=integer(value,key);
      else if(field==="type"){
        const label=typeof value==="string"?value.trim().toLowerCase():null;
        fields[field]=metaTypes.has(label)?metaTypes.get(label):integer(value,key);
      }else if(field==="releasedate")fields[field]=metaDate(value);
      else if(field==="duration"){
        if(typeof value!=="number" || !Number.isFinite(value))throw GuestTypeError("Expected duration as a number of seconds");
        fields[field]=value;
      }else if(field==="cast")fields[field]=metaCast(value);
    }
    return requestFlowValue(propertyRequest,{action:"set-script-meta-reference",
      value:{metaId:uid,metaIdAdditional:additionalId==null?"":textValue(additionalId),metadata:fields}});
  }
  function scriptStringList(values){
    const names=values.length===1 && Array.isArray(values[0]) ? values[0] : values;
    return Array.from(names,name=>name==null?null:textValue(name));
  }
  function recordStepInfo(name,value,steps=0,expiry=null){
    if(name==null)throw GuestTypeError("Expected a name");
    const count=Math.round(numeric(steps));
    if(!Number.isFinite(count))throw GuestTypeError("Expected steps as a number");
    if(expiry!=null && (typeof expiry!=="number" || !Number.isFinite(expiry)))
      throw GuestTypeError("Expected expiry as a number of seconds");
    const request={action:'step-info',name:textValue(name),value,steps:count,expiry:expiry??null};
    return propertyRequest ? requestFlowValue(propertyRequest,request) : null;
  }
  function runProcess(options){
    if(options===null || typeof options!=="object" || Array.isArray(options))
      throw GuestTypeError("Expected the options of the command to run");
    if(!processRequest)throw GuestError("job.run requires an identical operator-installed script and Shared modules on this worker");
    for(const name of ["on_output","on_error"]){
      if(options[name]!=null && typeof options[name]!=="function")throw GuestTypeError("Expected a function for "+name);
    }
    const listeners={standardOutput:options.on_output,standardError:options.on_error};
    const finished=result=>Object.freeze({
      exit_code:result.exitCode,completed:result.completed,output:result.standardOutput??result.output??"",
      error:result.standardError??""});
    let event=requestFlowValue(processRequest,{action:"start",command:options.command,
      arguments:typeof options.args==="string"?options.args:undefined,
      argumentList:Array.isArray(options.args)?options.args:undefined,
      timeout:options.timeout,directory:options.folder,
      callbacks:Boolean(options.on_output || options.on_error)});
    if(event.result)return finished(event.result);
    const id=event.id;
    try{
      while(true){
        event=requestFlowValue(processRequest,{action:"next",id});
        if(event.result)return finished(event.result);
        listeners[event.stream]?.(event.line);
      }
    }catch(error){
      try{requestFlowValue(processRequest,{action:"close",id})}catch{}
      throw error;
    }
  }
  const backslash=String.fromCharCode(92);
  const invalidFilenameCharacter=char=>char==="/" || char.charCodeAt(0)===0 ||
    (facts.is_windows && (char.charCodeAt(0)<32 || '<>:"|?*'.includes(char) || char===backslash));
  function safeFilename(value){
    if(value==null)return "";
    const raw=textValue(value).replaceAll(":"," - ");
    return [...raw].filter(char=>char!=='"' && !invalidFilenameCharacter(char)).join("").replace(/\\s{2,}/g," ").trim();
  }
  function safeName(value){
    if(value==null)throw GuestTypeError("Expected a name");
    const raw=textValue(value);
    const hasSlash=raw.includes("/");
    const hasBackslash=raw.includes(backslash);
    const separator=hasSlash===hasBackslash ? (facts.is_windows?backslash:"/") : (hasSlash?"/":backslash);
    const index=raw.lastIndexOf(separator);
    let directory=index<0?"":raw.slice(0,index);
    let name=raw.slice(index+1);
    const clean=char=>invalidFilenameCharacter(char)?(char===":"?" - ":""):char;
    if(facts.is_windows){
      const colon=value=>value.replaceAll(" : "," - ").replaceAll(": "," - ");
      directory=colon(directory);
      name=colon(name);
    }
    name=[...name].map(clean).join("");
    directory=[...directory].map(char=>char===(facts.is_windows?backslash:"/")?char:clean(char)).join("")
      .replace(/^([a-z]) - /i,"$1:");
    const outputSeparator=directory.includes(backslash)?backslash:"/";
    if(directory.endsWith(outputSeparator))directory=directory.slice(0,-1);
    return directory+outputSeparator+name;
  }
  function getCpuThreads(){
    if(cpu_threads_override!==undefined)return cpu_threads_override;
    const key=Object.keys(variableStore).find(name=>name.toLowerCase()==="cputhreads");
    const value=variableStore[key];
    if(typeof value==="number")return Math.trunc(value);
    if(typeof value==="string"){
      const text=value.trim().replaceAll(",","");
      if(/^[+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:e[+-]?\\d+)?$/i.test(text))return Math.trunc(Number(text));
    }
    return (processor_count??1)===1?6:processor_count;
  }
  function logContains(value){
    const pattern=value==null?"":textValue(value).trim();
    const negate=pattern.startsWith("!");
    const expression=negate?pattern.slice(1):pattern;
    const regex=expression.length>2 && expression.startsWith("/") && expression.endsWith("/");
    const response=requestFlowValue(workingRequest,{operation:"log-contains",pattern,lines:log,regex});
    if(!regex)return response;
    if(response.toLowerCase().includes(expression.toLowerCase()))return !negate;
    try{return new RegExp(expression.slice(1,-1),"i").test(response)!==negate}
    catch{return negate}
  }
  const toolPaths=Object.assign(Object.create(null),tool_paths);
  for(const [key,value] of Object.entries(variableStore)){
    if(typeof value==="string")toolPaths[key.toLowerCase()]=value;
  }
  function getToolPath(name){
    if(name==null)return null;
    const key=textValue(name).toLowerCase();
    const match=Object.keys(variableStore).find(variable=>variable.toLowerCase()===key);
    const local=match===undefined?null:variableStore[match];
    const path=typeof local==="string" && local ? local : toolPaths[key];
    if(path==null || !workingRequest)return path??null;
    return requestFlowValue(workingRequest,{operation:"map-path",path});
  }
  function getVariable(name){
    if(name==null || !textValue(name).trim())return null;
    const folded=textValue(name).toLowerCase();
    for(const key of variableKeys){
      if(key.toLowerCase()===folded)return (Object.hasOwn(rawVariables,key)?rawVariables[key]:variableStore[key])??null;
    }
    return null;
  }
  function updateFlowVariables(value){
    if(value==null)return null;
    if(typeof value!=="object" || Array.isArray(value))throw GuestTypeError("Expected an object of variables");
    for(const [key,item] of Object.entries(value)){
      if(item==null){
        if(variableKeys.has(key))delete variableStore[key];
      }else variableStore[key]=item;
    }
    return null;
  }
  function replaceVariables(value,stripMissing=false){
    const text=value==null?"":textValue(value);
    return requestFlowValue(variableRequest,{text,stripMissing:Boolean(stripMissing),variables:variableStore,rawVariables});
  }
  function matchesVariable(name,value){
    const text=value==null?"":textValue(value);
    if(!text.trim()){
      append("INFO","Input not set, does not match anything");
      return false;
    }
    if(name==null)throw GuestTypeError("Expected a variable name");
    const variable=getVariable(name);
    const match=typeof variable==="string"?variable:tool_paths?.[textValue(name).toLowerCase()];
    if(!match){
      append("WARN","Variable not found: "+textValue(name));
      return false;
    }
    for(const candidate of match.split(/\\r\\n|\\n|\\r/)){
      if(candidate.toLowerCase()===text.toLowerCase())return true;
      const end=candidate.lastIndexOf("/");
      if(!candidate.startsWith("/") || end<=0)continue;
      const flags=candidate.slice(end+1).includes("i")?"i":"";
      try{if(new RegExp(candidate.slice(1,end),flags).test(text))return true}
      catch{}
    }
    return false;
  }
  if(payload.mode==="SystemTask" && payload.flow.task_file_event){
    const file=variableStore.file;
    const library=variableStore.library;
    function restoreDates(record,fields){
      for(const field of fields){
        const value=record?.[field];
        if(typeof value==="string")record[field]=new Date(value);
      }
    }
    restoreDates(file,["started","finished","created","modified","hold_until","source_created","source_modified"]);
    restoreDates(library,["created","modified"]);
    restoreDates(library?.scan,["last"]);
  }
  function setTagsByUid(tags,replace=false){
    if(!Array.isArray(tags) || !tags.every(value=>typeof value==="string"))
      throw GuestTypeError("Expected a list of tag ids");
    return requestFlowValue(propertyRequest,{action:replace?"replace-tags-by-uid":"append-tags-by-uid",value:[...tags]});
  }
  // Metadata is a plain object. Passing one back to set_metadata keeps it the same object in the next step.
  let terminalMetadata=null;
  let originalMetadata=workflow_metadata?.original??null;
  let currentMetadata=workflow_metadata?.same ? originalMetadata : workflow_metadata?.current??null;
  function setMetadata(value){
    if(value!=null && (typeof value!=="object" || Array.isArray(value) || value instanceof Date))
      throw GuestTypeError("Expected an object of metadata");
    let document=value??null;
    if(document!==null && document!==originalMetadata && document!==currentMetadata)document=parse(stringify(document));
    if(originalMetadata===null)originalMetadata=document;
    else currentMetadata=document;
  }
  function workflowMetadata(){
    return {original:originalMetadata,current:currentMetadata,same:originalMetadata!==null && originalMetadata===currentMetadata,
            originalKeys:originalMetadata && Object.keys(originalMetadata),currentKeys:currentMetadata && Object.keys(currentMetadata)};
  }
  const normalizedPlugin=name=>textValue(name).toLowerCase().replace(/[^a-z]/g,'');
  const availablePlugins=new Set((plugin_names||['Basic']).map(normalizedPlugin));
  const text=value=>value==null?null:textValue(value);
  const jobApi=Object.freeze({...facts,
    run:runProcess,
    get_tool_path:getToolPath,
    get original_metadata(){return originalMetadata},
    get metadata(){return currentMetadata},
    set_metadata:setMetadata,
    get_variable:getVariable,
    update_variables:updateFlowVariables,
    matches_variable:matchesVariable,
    ...(variableRequest ? {replace_variables:replaceVariables} : {}),
    get_safe_filename:safeFilename,
    get_safe_name:safeName,
    get_cpu_threads:()=>getCpuThreads(),
    record_additional_info:recordStepInfo,
    has_plugin:name=>name!=null && availablePlugins.has(normalizedPlugin(name)),
    get working_file(){return working.WorkingFile},
    get working_file_name(){return working.WorkingFileName},
    get working_file_size(){return working.WorkingFileSize},
    get last_valid_working_file_size(){return working.LastValidWorkingFileSize},
    get is_directory(){return working.IsDirectory},
    get original_is_directory(){return working.OriginalIsDirectory},
    ...(newId ? {new_id:()=>newId()} : {}),
    ...(workingRequest ? {
      file_exists:path=>requestFlowValue(workingRequest,{operation:"file-exists",path:text(path)}),
      copy_file:(source,path,setWorking=false)=>updateWorkingFile({operation:"copy-file",source:text(source),
        path:text(path),setWorking:Boolean(setWorking)}),
      has_thumbnail_been_set:()=>requestFlowValue(workingRequest,{operation:"has-thumbnail"}),
      log_contains:logContains,
      log_image:path=>requestFlowValue(workingRequest,{operation:"log-image",path:text(path)}),
      set_working_file:(path,keepPrevious=false)=>{changeWorkingFile("select",path,keepPrevious)},
      reset_working_file:()=>{changeWorkingFile("reset")},
      move_file:path=>changeWorkingFile("move-file",text(path)),
      set_thumbnail:path=>requestFlowValue(workingRequest,{operation:"set-thumbnail",path:text(path)}),
      download_file:url=>requestFlowValue(workingRequest,{operation:"download-file",url:text(url)}),
      map_path:path=>requestFlowValue(workingRequest,{operation:"map-path",path:text(path)??""}),
      un_map_path:path=>requestFlowValue(workingRequest,{operation:"unmap-path",path:text(path)??""}),
      create_directory_if_not_exists:path=>requestFlowValue(workingRequest,{operation:"create-directory",path:text(path)}),
      get_directory_size:path=>requestFlowValue(workingRequest,{operation:"directory-size",path:text(path)}),
      copy_to_temp:path=>requestFlowValue(workingRequest,{operation:"copy-to-temp",path:text(path)??working.WorkingFile})
    } : {}),
    ...(propertyRequest ? {
      get_property:name=>{
        if(name==null)throw GuestTypeError("Expected a property name");
        return requestFlowValue(propertyRequest,{action:'get',name:textValue(name)});
      },
      set_meta_reference:setMetaReference,
      record_statistic_running_totals:(name,value)=>recordStatistic(name,value,false),
      record_statistic_average:(name,value)=>recordStatistic(name,value,true),
      set_display_name:value=>{
        const name=text(value);
        requestFlowValue(propertyRequest,{action:'set-display-name',value:name});
        append("INFO","Updating display name to : "+(name??"null"));
      },
      set_mime_type:value=>requestFlowValue(propertyRequest,{action:'set-output-mime',value:text(value)}),
      set_traits:value=>{
        if(value!=null && !Array.isArray(value))throw GuestTypeError("Expected a list of traits");
        const traits=value==null?[]:scriptStringList([value]);
        requestFlowValue(propertyRequest,{action:'set-traits',value:traits});
        append("INFO","Setting file traits: "+traits.join(", "));
      },
      add_tags:(...names)=>requestFlowValue(propertyRequest,{action:'append-tags-by-name',value:scriptStringList(names)}),
      set_tags:(...names)=>requestFlowValue(propertyRequest,{action:'set-tags-by-name',value:scriptStringList(names)}),
      set_tags_by_uid:setTagsByUid,
      set_original_size:value=>{
        const supported=['boolean','number','string'].includes(typeof value);
        const size=requestFlowValue(propertyRequest,{action:'set-original-size',value:supported?value:null});
        append('INFO','Setting original size: '+size);
      },
      set_property:(name,value)=>{
        if(value===undefined)throw GuestTypeError("set_property needs a name and a value");
        return requestFlowValue(propertyRequest,{action:'set',name:text(name)??'',value:text(value)});
      }
    } : {}),
    fail:reason=>{failure=textValue(reason);return -1},
    get_parameter:key=>parameters[key],
    set_parameter:(key,value)=>{parameters[key]=value}
  });
  const storedVariable=name=>textValue(name);
  const varsApi=Object.freeze({
    get:name=>{
      const key=storedVariable(name);
      if(!key.includes(".") || key in variableStore)return variableStore[key];
      let value=variableStore;
      for(const part of key.split(".")){
        if(value===null || typeof value!=="object" || !Object.hasOwn(value,part))return undefined;
        value=value[part];
      }
      return value;
    },
    set:(name,value)=>{variableStore[storedVariable(name)]=value},
    has:name=>storedVariable(name) in variableStore,
    remove:name=>delete variableStore[storedVariable(name)],
    names:()=>Object.keys(variableStore)
  });
  function argumentList(list){
    if(!Array.isArray(list))throw GuestTypeError("ffmpeg.args must be a list");
    return list;
  }
  const initialArgs=${hasFFmpeg}?[...payload.ffmpegArgs]:undefined;
  let args=initialArgs;
  const hookEnvironment=Object.defineProperty({},"args",{
    get:()=>args, set:value=>{args=argumentList(value)}, enumerable:true
  });
  if(${scopeSetup}){
    const define=Object.defineProperty;
    const describe=Object.getOwnPropertyDescriptor;
    function bind(name,value){
      const existing=describe(scope,name);
      if(!existing || existing.configurable)define(scope,name,{value,writable:true,enumerable:true,configurable:true});
      else if(existing.writable)define(scope,name,{value});
    }
    const values=payload.parameters;
    bind("log",logApi);
    bind("vars",varsApi);
    bind(${JSON.stringify(hostName)},hostApi);
    for(const [index,name] of (payload.parameterNames||[]).entries())bind(name,values[index]);
    if(!${systemScript}){
      bind("job",jobApi);
    }
    if(${hasFFmpeg})bind("ffmpeg",hookEnvironment);
  }
  function report(error){
    const result={ok:false,error:textValue(terminalFlowError??error).slice(0,2000),log,
                  workflowMetadata:terminalMetadata??workflowMetadata()};
    if(payload.mode==="SystemTask"){
      result.taskErrorMessage=textValue(error instanceof GuestError ? error.message : error).slice(0,2000);
      if(error instanceof GuestReferenceError)result.taskErrorType="ReferenceError";
    }
    if(terminalFlowError===null && ${input.retainOnError === true}){
      try{
        const captured=serialize({...result,variables:variableStore,rawVariables,parameters,failure});
        if(captured.length<=1048576)return captured;
      }catch{}
    }
    return serialize(result);
  }
  function finish(value){
    if(terminalFlowError!==null)return report(terminalFlowError);
    try{
      let taskScalar;
      if(payload.mode==="SystemTask"){
        if(typeof value==="number")
          taskScalar=Number.isNaN(value) ? 0 : Math.min(2147483647,Math.max(-2147483648,Math.trunc(value)));
        else if(typeof value==="boolean")
          taskScalar=value;
      }
      if(${systemScript} && value instanceof GuestPromise)value=true;
      if(!${systemScript} && value && typeof value.then==="function")throw GuestError("Promise results are unsupported");
      if(payload.mode==="AgentPreflight")return serialize({ok:true,value:value!==false,log});
      // Edits made in the list itself apply quietly. A list that replaces it counts as a change unless it is empty.
      const changed=${hasFFmpeg} && args.length>0 && args.join(" ")!==initialArgs.join(" ");
      const ffmpegArgs=${hasFFmpeg}?arrayFrom(changed?args:initialArgs,arg=>{
        if(arg==null)throw GuestTypeError("Missing FFmpeg argument");
        return textValue(arg);
      }):undefined;
      const output=serialize({ok:true,value:value??null,log,variables:variableStore,rawVariables,
        parameters,failure,workflowMetadata:workflowMetadata(),taskScalar,
        ...(${hasFFmpeg}?{ffmpegArgs,changed}:{})});
      if(output.length>1048576)throw GuestError("Script result exceeds 1 MiB");
      return output;
    }catch(error){return report(error)}
  }
  function execute(run){
    try{
      const result=${systemScript} ? run(hostApi,logApi,varsApi)
        : run(hostApi,...(${hasFFmpeg}?[hookEnvironment]:[]),logApi,jobApi,varsApi);
      const value=payload.entry && !${named} ? result(...payload.parameters) : result;
      return ${dynamic} ? () => finish(value) : finish(value);
    }catch(error){return ${dynamic} ? () => report(error) : report(error)}
  }`;
    const runtimeSource=`${setup}\nexport default function (run){scope.__noctifluxResult=execute(run)}`;
    const imports=input.imports||"";
    let executeName="__noctifluxRunFlow";
    while(imports.includes(executeName))executeName+="_";
    const source=scopeSetup
      ? `import ${executeName} from ${JSON.stringify(runtimeModule)};\n${imports}\n${executeName}((${run}));`
      : `${imports}\nglobalThis.__noctifluxResult=(()=>{${setup}\nreturn execute((${run}));})();`;
    const filename=dynamic ? sharedEntry(modules,"guest") : "noctiflux-guest.mjs";
    evaluateModule(source,filename,dynamic);
    process.exitCode=0;
  }else{
  if(webhookChannel){
    const bridge=ctx.newFunction("webhookRequest",(operation,data)=>{
      writeLine(JSON.stringify({[ctx.getString(operation)]:JSON.parse(ctx.getString(data))}))
      return ctx.newString(readLine())
    })
    try{ctx.setProp(ctx.global,'__noctifluxWebhookRequest',bridge)}finally{bridge.dispose()}
  }
  const {modules = {}, ...guestInput}=input;
  const prepare=await modulePreparer(true);
  const runtimeModule="noctiflux:webhook-runtime";
  const bootstrap=`
    const payload=JSON.parse(${JSON.stringify(JSON.stringify(guestInput))});
    const serialize=JSON.stringify;
    const fromEntries=Object.fromEntries;
    const textValue=String;
    const GuestPromise=Promise;
    const isNaNValue=Number.isNaN, {min,max,trunc}=Math;
    const isBackground=payload.mode==="None";
    const log=[], headers=new Map();
    function append(level,v){if(log.length<80)log.push(level+" "+textValue(v).slice(0,1000))}
    const logSink={info:v=>append("INFO",v),warn:v=>append("WARN",v),error:v=>append("ERROR",v),debug:v=>append("DEBUG",v)};
    const response=isBackground?undefined:{status:null,set_header:(name,value)=>{
      const original=textValue(name).slice(0,80), key=original.toLowerCase();
      if(headers.size<32 || headers.has(key))headers.set(key,[original,textValue(value).slice(0,2000)]);
    }};
    const webhookRequest=globalThis.__noctifluxWebhookRequest;
    delete globalThis.__noctifluxWebhookRequest;
    const send=(operation,data)=>{
      const reply=JSON.parse(webhookRequest(operation,JSON.stringify(data)));
      if(reply.error)throw Error(reply.error);
      return reply.value;
    };
    const helpers=payload.helpers??[];
    const hostMembers={status:()=>({...payload.status})};
    if(helpers.includes("process_file"))hostMembers.process_file=filename=>{
      if(typeof filename!=="string" || filename.length>8192)throw TypeError("Expected a filename");
      return send("process_file",{filename});
    };
    const hostApi=Object.freeze(hostMembers);
    const webhookLog=Object.freeze({info:logSink.info,warn:logSink.warn,error:logSink.error,debug:logSink.debug});
    const webhookVars=Object.freeze({get:name=>payload.variables[name],set:(name,value)=>{payload.variables[name]=value},has:name=>name in payload.variables,remove:name=>delete payload.variables[name],names:()=>Object.keys(payload.variables)});
    const provided={request:payload.request,log:webhookLog,noctiflux:hostApi,vars:webhookVars};
    if(response)provided.response=response;
    if(helpers.includes("files"))provided.files=(${createScriptFiles})(send);
    if(helpers.includes("http"))provided.http=(${createScriptHttp})(send);
    provided.notify=(${createScriptNotify})(helpers.includes("notify")?send:null,logSink);
    Object.assign(globalThis,provided);
    function report(error){return serialize({ok:false,error:textValue(error).slice(0,2000),log})}
    function responseText(value){
      return typeof value==="object" ? serialize(value) : textValue(value);
    }
    function finish(value){
      try{
        if(isBackground){
          const success=value!==false;
          let body=success?"true":"false";
          if(typeof value==="number"){
            const number=isNaNValue(value)?0:trunc(max(-2147483648,min(2147483647,value)));
            body=textValue(number);
          }
          return serialize({ok:true,body,status:success?200:500,headers:{},log});
        }
        if(value instanceof GuestPromise)value={};
        const has=value!==undefined && value!==null;
        const body=has?(payload.mode==="JSON"?serialize(value):payload.mode==="Text"?responseText(value):textValue(value)):"";
        if(body.length>1048576)throw Error("Response exceeds 1 MiB");
        return serialize({ok:true,body,status:response.status??(has?200:204),headers:fromEntries(headers.values()),log});
      }catch(error){return report(error)}
    }
    export default function run(fn){
      try{
        const value=fn(payload.request,response,hostApi,webhookVars,webhookLog);
        return ()=>finish(value);
      }catch(error){return ()=>report(error)}
    }
  `;
  setSharedLoader(modules,prepare,runtimeModule,()=>bootstrap);
  const imports=input.imports||"";
  let executeName="__noctifluxRunWebhook";
  while(imports.includes(executeName))executeName+="_";
  const source=`import ${executeName} from ${JSON.stringify(runtimeModule)};\n${imports}\n
    globalThis.__noctifluxResult=${executeName}(function(request,response,noctiflux,vars,log){
      ${prepare(input.code)}
    });`;
  evaluateModule(source,sharedEntry(modules,"webhook"),true);
  }
}finally{ctx.dispose();runtime.dispose()}
