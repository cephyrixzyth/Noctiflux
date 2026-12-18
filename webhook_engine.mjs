// Only this outer process sees Node. All authored code runs inside QuickJS WASM.
import fs from 'node:fs'
import {randomUUID} from 'node:crypto'
import variant from './webhook_vendor/wasm/index.mjs'
import {newQuickJSWASMModuleFromVariant} from './webhook_vendor/core/index.mjs'
import {createWebhookFiles} from './webhook_files.mjs'
import {createWebhookHttp} from './webhook_http.mjs'
import {createWebhookStreams} from './webhook_streams.mjs'
import {completedTask} from './webhook_task.mjs'
import {createWebhookCancellation} from './webhook_cancellation.mjs'
const hostName='Hellfiles'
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

function createNotification(send, logger, managedArguments=false){
  const blank=text=>text==null || /^\p{White_Space}*$/u.test(text);
  const method=severity=>function(title,message=null){
    if(managedArguments && (arguments.length<1 || arguments.length>2)){
      throw Error("No public methods with the specified arguments were found.");
    }
    title=title==null ? null : String(title);
    message=message==null ? null : String(message);
    if(blank(title))logger.warn("Notification not sent, no title given");
    else if(send)send("notify",{severity,title,message:blank(message) ? null : message});
    else logger.warn("Notifications are not available, notification not sent: "+title);
    return null;
  };
  return Object.freeze({Info:method(0),Success:method(1),Warning:method(2),Error:method(3)});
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
    let name="__hellfilesImportShared";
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
  let filename="Shared/.hellfiles-"+kind+".mjs";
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
  const result=ctx.getProp(ctx.global,"__hellfilesResult");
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
    try{ctx.setProp(ctx.global,'__hellfilesCacheRequest',bridge)}finally{bridge.dispose()}
    const installed=ctx.evalCode(String.raw`{
      const request=globalThis.__hellfilesCacheRequest;
      delete globalThis.__hellfilesCacheRequest;
      const encode=JSON.stringify, decode=JSON.parse;
      const call=(operation,key,value,minutes)=>{
        const reply=decode(request(encode({operation,key:key==null?null:String(key),value,minutes})));
        if(reply.error)throw Error(reply.error);
        return reply.value;
      };
      function expiration(minutes){
        if(minutes===undefined)return 0;
        const number=Number(minutes), lower=Math.floor(number);
        const rounded=number-lower===0.5 && lower%2===0 ? lower : Math.round(number);
        if(minutes===null || !Number.isFinite(rounded) || rounded< -2147483648 || rounded>2147483647)
          throw TypeError('Expected signed 32-bit cache minutes');
        return rounded;
      }
      function quoted(value){
        value=value.replace(/[\uD800-\uDBFF][\uDC00-\uDFFF]|[\uD800-\uDFFF]/g,
          sequence=>sequence.length===2?sequence:'\uFFFD');
        return '"'+value.replace(/[\x00-\x1f\x7f-\uffff"'&+<>\x60\\]/g,(char)=>{
          const escapes={'\b':'\\b','\t':'\\t','\n':'\\n','\f':'\\f','\r':'\\r','\\':'\\\\'};
          return escapes[char]||'\\u'+char.charCodeAt(0).toString(16).toUpperCase().padStart(4,'0');
        })+'"';
      }
      function serialized(value, seen, depth){
        if(value==null)return 'null';
        if(typeof value==='string')return quoted(value);
        if(typeof value==='boolean')return String(value);
        if(typeof value==='number'){
          if(!Number.isFinite(value))return null;
          if(Object.is(value,-0))return '-0';
          if(value!==0 && (Math.abs(value)<1e-4 || Math.abs(value)>=1e17)){
            const [mantissa, exponent]=value.toExponential().split('e');
            return mantissa+'E'+exponent[0]+exponent.slice(1).padStart(2,'0');
          }
          return String(value);
        }
        if(typeof value!=='object' || depth>64)return null;
        if(seen.has(value))throw TypeError('Cyclic reference detected');
        if(value instanceof Date){
          const iso=value.toISOString().replace(/\.(\d{3})Z$/,(_,digits)=>{
            const fraction=digits.replace(/0+$/,'');
            return fraction?'.'+fraction+'Z':'Z';
          });
          return quoted(iso);
        }
        if(value instanceof RegExp){
          const options=value.unicode?0:768+Number(value.ignoreCase);
          const timeout=value.unicode?'00:00:01':'00:00:10';
          return '{"Options":'+options+',"RightToLeft":false,"MatchTimeout":"'+timeout+'"}';
        }
        seen.add(value);
        let result=null;
        if(Array.isArray(value)){
          const parts=[];
          for(let index=0;index<value.length;index++)parts.push(serialized(value[index],seen,depth+1));
          if(!parts.includes(null))result='['+parts.join(',')+']';
        }else{
          const parts=[];
          for(const key of Object.keys(value)){
            const formatted=serialized(value[key],seen,depth+1);
            if(formatted===null){seen.delete(value);return null}
            parts.push(quoted(key)+':'+formatted);
          }
          result='{'+parts.join(',')+'}';
        }
        seen.delete(value);
        return result;
      }
      const setJson=(key,json,minutes)=>{
        const duration=expiration(minutes);
        const raw=json==null?'':String(json);
        if(raw.trim()){
          try{call('set',key,raw,duration)}catch{}
        }
      };
      const setObject=(key,value,minutes)=>{
        const duration=expiration(minutes);
        if(value!=null){
          const json=serialized(value,new Set(),0);
          if(json!==null){
            try{call('set',key,json,duration)}catch{}
          }
        }
      };
      Object.defineProperty(globalThis,'CacheStore',{value:Object.freeze({
        GetJson:key=>call('get',key), SetJson:setJson, SetObject:setObject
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
      try{ctx.setProp(ctx.global,'__hellfilesNotificationRequest',bridge)}finally{bridge.dispose()}
    }
    if(input.mode==="FlowScript"){
      const newGuid=ctx.newFunction('NewGuid',()=>ctx.newString(randomUUID()));
      try{ctx.setProp(ctx.global,'__hellfilesNewGuid',newGuid)}finally{newGuid.dispose()}
    }
    if(cacheChannel && input.mode==="FlowScript"){
      if(input.streamFlowLog===true){
        const bridge=ctx.newFunction("flowLog",message=>{
          writeLine(JSON.stringify({flowLog:ctx.getString(message)}));
        });
        try{ctx.setProp(ctx.global,"__hellfilesFlowLog",bridge)}finally{bridge.dispose()}
      }
      for(const [enabled,channel,name] of [
        [input.workingFileAccess,'workingFile','__hellfilesWorkingFileRequest'],
        [input.variableAccess,'flowVariables','__hellfilesVariableRequest'],
        [input.filePropertyAccess,'fileProperty','__hellfilesFilePropertyRequest'],
        [Boolean(input.flowProcessHostTime),'flowProcess','__hellfilesFlowProcessRequest']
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
    const runtimeModule="hellfiles:flow-runtime";
    setSharedLoader(modules,prepare,scopeSetup ? runtimeModule : null,()=>runtimeSource);
    const hasFFmpeg=Array.isArray(input.ffmpegArgs);
    const args=named ? "" : systemScript ? hostName+",log,vars" : hostName+(hasFFmpeg?",FFmpeg":"")+",log,job,vars";
    const end=named ? `return Script(${parameterNames.join(",")});` : input.entry ? "return Script;" : hasFFmpeg ? "return 1;" : "";
    const run=`function(${args}){\n${prepare(input.code)}\n${end}\n}`;
    const setup=`
  const payload=JSON.parse(${JSON.stringify(JSON.stringify(guestInput))});
  const scope=globalThis;
  const stringify=JSON.stringify;
  const serialize=value=>stringify(value,(_key,item)=>timeSpans.get(item)?.text??item);
  const textValue=String;
  const numeric=Number;
  const arrayFrom=Array.from;
  const GuestTypeError=TypeError;
  const GuestError=Error;
  const GuestReferenceError=ReferenceError;
  const GuestPromise=Promise;
  const log=[];
  const emitFlowLog=scope.__hellfilesFlowLog;
  delete scope.__hellfilesFlowLog;
  let terminalFlowError=null;
  function append(level,v){
    if(terminalFlowError!==null || log.length>=80)return;
    const message=level+" "+textValue(v).slice(0,1000);
    log.push(message);
    if(emitFlowLog)emitFlowLog(message);
  }
  const logSink={info:v=>append("INFO",v),warn:v=>append("WARN",v),error:v=>append("ERROR",v),debug:v=>append("DEBUG",v)};
  const logApi=Object.freeze({info:logSink.info,warn:logSink.warn,error:logSink.error,debug:logSink.debug});
  const notificationRequest=scope.__hellfilesNotificationRequest;
  delete scope.__hellfilesNotificationRequest;
  const sendNotification=notificationRequest ? (_operation,data)=>{
    const reply=JSON.parse(notificationRequest(stringify(data)));
    if(reply.error)throw GuestError(reply.error);
  } : null;
  const Notification=(${createNotification})(sendNotification,logSink,true);
  Object.defineProperty(scope,"Notification",{
    value:Notification,writable:true,enumerable:true,configurable:true
  });
  const hostApi=Object.freeze({GetStatus:()=>({...payload.status})});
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
  const variableKeys=new Set(payload.flow.VariableKeys??Object.keys(payload.variables));
  const rawVariables=Object.assign(Object.create(null),payload.flow.VariableAliases);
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
  const working={...payload.flow};
  const workingRequest=scope.__hellfilesWorkingFileRequest;
  const variableRequest=scope.__hellfilesVariableRequest;
  const propertyRequest=scope.__hellfilesFilePropertyRequest;
  const newGuid=scope.__hellfilesNewGuid;
  const processRequest=scope.__hellfilesFlowProcessRequest;
  delete scope.__hellfilesFlowProcessRequest;
  delete scope.__hellfilesNewGuid;
  delete scope.__hellfilesWorkingFileRequest;
  delete scope.__hellfilesVariableRequest;
  delete scope.__hellfilesFilePropertyRequest;
  const parse=JSON.parse;
  function requestFlowValue(bridge,request,encode=stringify){
    if(terminalFlowError!==null)throw GuestError(terminalFlowError);
    const response=parse(bridge(encode(request),log));
    if(response.terminal===true)terminalFlowError=response.error;
    if(response.error)throw GuestError(response.error);
    return response.value;
  }
  function updateWorkingFile(request){
    const {variables, operationResult, ...file}=requestFlowValue(workingRequest,request);
    Object.assign(working,file);
    for(const [key,value] of Object.entries(variables||{}))variableStore[key]=value;
    return operationResult;
  }
  function changeWorkingFile(operation,path,keepPrevious){
    return updateWorkingFile({operation,path,keepPrevious});
  }
  function singleArgument(args){
    if(args.length!==1)throw GuestTypeError("No public methods with the specified arguments were found.");
    return args[0];
  }
  const metaTextFields=new Set(["metaid","title","subtitle","rating","overview","originallanguage",
                                "poster","backgroundimage","logoimage"]);
  const metaArrayFields=new Set(["creators","genres","tags"]);
  const metaIntegers=new Set(["seasonnumber","episodenumber","lastepisodenumber"]);
  const metaTypes=new Map([["movie",0],["tv",1],["music",2]]);
  const managedBindingError=()=>new GuestTypeError("No public methods with the specified arguments were found.");
  const managedText=value=>typeof value==="boolean" ? (value?"True":"False") : textValue(value);
  function managedInt32(value){
    if(typeof value==="string" && !/^[+-]?\\d+$/.test(value.trim()))throw managedBindingError();
    if(!["number","string","boolean"].includes(typeof value))throw managedBindingError();
    const number=numeric(value);
    const floor=Math.floor(number);
    const rounded=number-floor===0.5 ? (floor%2===0?floor:floor+1) : Math.round(number);
    if(!Number.isInteger(rounded) || rounded< -2147483648 || rounded>2147483647)throw managedBindingError();
    return rounded;
  }
  function recordStatistic(args,average){
    if(args.length!==2)throw managedBindingError();
    const [name,value]=args;
    const series=name==null?"":textValue(name);
    const bucket=average?managedInt32(value):(value==null?"":textValue(value));
    if(!series.trim() || (typeof bucket==="string" && !bucket.trim()))return null;
    return requestFlowValue(propertyRequest,{action:average?"record-average":"record-running-total",
      name:series,value:bucket});
  }
  function metaDate(value){
    if(typeof value!=="string" && !(value instanceof Date))throw managedBindingError();
    try{
      const localIso=typeof value==="string" && /^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}(?::\\d{2}(?:\\.\\d{1,7})?)?$/.test(value);
      const input=localIso?value+"Z":value;
      const date=new Date(input).toISOString().replace(/(\\.\\d*?[1-9])0+Z$/,'$1Z').replace(/\\.000Z$/,'Z');
      const hasZone=typeof value!=="string" || /(?:Z|[+-]\\d{2}:?\\d{2})$/i.test(value);
      return hasZone?date:date.slice(0,-1);
    }catch(error){throw managedBindingError()}
  }
  function metaArray(value){
    if(!Array.isArray(value))throw managedBindingError();
    return arrayFrom(value,item=>item==null?null:managedText(item));
  }
  function metaCast(value){
    if(!Array.isArray(value))throw managedBindingError();
    return arrayFrom(value,member=>{
      if(member==null)return null;
      if(typeof member!=="object" || Array.isArray(member))throw managedBindingError();
      const fields=Object.fromEntries(Object.entries(member).map(([key,item])=>[key.toLowerCase(),item]));
      const field=(name,fallback)=>fields[name]==null ? fallback : managedText(fields[name]);
      return {actor:field("actor",""),role:field("role",""),photo:field("photo",null)};
    });
  }
  function setMetaReference(args){
    const [metaId,metaIdAdditional,metadata]=args;
    if(args.length!==3 || (metadata!=null && (typeof metadata!=="object" || Array.isArray(metadata))))
      throw managedBindingError();
    if(metaId==null || metadata==null)return null;
    const uid=managedText(metaId);
    if(!uid.trim())return null;

    const fields=Object.create(null);
    for(const [key,value] of Object.entries(metadata)){
      if(value==null)continue;
      const field=key.toLowerCase();
      if(metaTextFields.has(field))fields[field]=managedText(value);
      else if(metaArrayFields.has(field))fields[field]=metaArray(value);
      else if(metaIntegers.has(field))fields[field]=managedInt32(value);
      else if(field==="type"){
        const label=typeof value==="string"?value.trim().toLowerCase():null;
        fields[field]=metaTypes.has(label)?metaTypes.get(label):managedInt32(value);
      }else if(field==="releasedate")fields[field]=metaDate(value);
      else if(field==="duration"){
        const span=timeSpans.get(value);
        if(!span)throw managedBindingError();
        fields[field]=span.text;
      }else if(field==="cast")fields[field]=metaCast(value);
    }
    return requestFlowValue(propertyRequest,{action:"set-script-meta-reference",
      value:{metaId:uid,metaIdAdditional:metaIdAdditional==null?"":managedText(metaIdAdditional),metadata:fields}});
  }
  function scriptStringList(values){
    const names=values.length===1 && Array.isArray(values[0]) ? values[0] : values;
    return Array.from(names,name=>name==null?null:textValue(name));
  }
  function recordStepInfo(strict,args){
    const [name,value,steps,expiry]=args;
    const expirySpan=timeSpans.get(expiry);
    if(strict && (args.length!==4 || (expiry!=null && !expirySpan)))
      throw GuestTypeError("No public methods with the specified arguments were found.");
    if(steps===null)throw GuestError("Unable to convert null to 'System.Int32'");
    const expiryType=expiry!=null && !expirySpan
      ? ({string:"System.String",number:"System.Double",boolean:"System.Boolean"}[typeof expiry]??"System.Object") : null;
    const stepCount=numeric(steps===undefined?0:steps);
    const floor=Math.floor(stepCount);
    const rounded=stepCount-floor===0.5 ? (floor%2===0?floor:floor+1) : Math.round(stepCount);
    const span=timeSpans.get(value);
    const request={action:'step-info',name:name==null?null:textValue(name),value:span?value.TotalSeconds:value,
                   timeSpan:!!span,steps:rounded,expiryType,expiry:expirySpan ? expiry.TotalSeconds : null};
    return propertyRequest ? requestFlowValue(propertyRequest,request) : null;
  }
  const processCallbacks=new WeakMap();
  class ExecuteArgs {
    constructor(){processCallbacks.set(this,{standardOutput:[],standardError:[]})}
    add_Output(callback){this.add("standardOutput",callback)}
    add_Error(callback){this.add("standardError",callback)}
    add(stream,callback){
      if(typeof callback!=="function")throw GuestTypeError("Expected a process output callback");
      processCallbacks.get(this)[stream].push(callback);
      return null;
    }
  }
  function processResult(result){
    for(const [key,value] of Object.entries(result)){
      Object.defineProperty(result,key[0].toUpperCase()+key.slice(1),{value});
    }
    return result;
  }
  function executeProcess(args){
    if(args===null || typeof args!=="object" || Array.isArray(args))
      throw GuestTypeError("Expected process execution arguments");
    if(!processRequest)throw GuestError("job.execute requires an identical operator-installed script and Shared modules on this worker");
    const callbacks=processCallbacks.get(args);
    const read=(lower,upper)=>args[lower]??args[upper];
    let event=requestFlowValue(processRequest,{action:"start",command:read("command","Command"),
      arguments:read("arguments","Arguments"),argumentList:read("argumentList","ArgumentList"),
      timeout:read("timeout","Timeout"),directory:read("workingDirectory","WorkingDirectory"),
      callbacks:Boolean(callbacks?.standardOutput.length || callbacks?.standardError.length)});
    if(event.result)return processResult(event.result);
    const id=event.id;
    try{
      while(true){
        event=requestFlowValue(processRequest,{action:"next",id});
        if(event.result)return processResult(event.result);
        for(const callback of callbacks?.[event.stream]??[])callback(event.line);
      }
    }catch(error){
      try{requestFlowValue(processRequest,{action:"close",id})}catch{}
      throw error;
    }
  }
  const runnerUid=payload.flow.RunnerUid;
  const runnerIdentity=runnerUid==null?null:Object.freeze({
    toString:()=>runnerUid, ToString:()=>runnerUid, valueOf:()=>runnerUid, toJSON:()=>runnerUid
  });
  const {PluginNames,ConfiguredToolPaths,ProcessorCount,CpuThreadsOverride,VariableKeys,VariableAliases,
    WorkflowMetadata,...flowFields}=payload.flow;
  const backslash=String.fromCharCode(92);
  const invalidFilenameCharacter=char=>char==="/" || char.charCodeAt(0)===0 ||
    (flowFields.IsWindows && (char.charCodeAt(0)<32 || '<>:"|?*'.includes(char) || char===backslash));
  function safeFilename(value){
    if(value==null)return "";
    const raw=textValue(value).replaceAll(":"," - ");
    return [...raw].filter(char=>char!=='"' && !invalidFilenameCharacter(char)).join("").replace(/\\s{2,}/g," ").trim();
  }
  function safeName(value){
    if(value==null){
      if(workingRequest)return requestFlowValue(workingRequest,{operation:"has-plugin-null"});
      throw GuestError("Object reference not set to an instance of an object.");
    }
    const raw=textValue(value);
    const hasSlash=raw.includes("/");
    const hasBackslash=raw.includes(backslash);
    const separator=hasSlash===hasBackslash ? (flowFields.IsWindows?backslash:"/") : (hasSlash?"/":backslash);
    const index=raw.lastIndexOf(separator);
    let directory=index<0?"":raw.slice(0,index);
    let name=raw.slice(index+1);
    const clean=char=>invalidFilenameCharacter(char)?(char===":"?" - ":""):char;
    if(flowFields.IsWindows){
      const colon=value=>value.replaceAll(" : "," - ").replaceAll(": "," - ");
      directory=colon(directory);
      name=colon(name);
    }
    name=[...name].map(clean).join("");
    directory=[...directory].map(char=>char===(flowFields.IsWindows?backslash:"/")?char:clean(char)).join("")
      .replace(/^([a-z]) - /i,"$1:");
    const outputSeparator=directory.includes(backslash)?backslash:"/";
    if(directory.endsWith(outputSeparator))directory=directory.slice(0,-1);
    return directory+outputSeparator+name;
  }
  function getCpuThreads(){
    if(CpuThreadsOverride!==undefined)return CpuThreadsOverride;
    const key=Object.keys(variableStore).find(name=>name.toLowerCase()==="cputhreads");
    const value=variableStore[key];
    if(typeof value==="number")return Math.trunc(value);
    if(typeof value==="string"){
      const text=value.trim().replaceAll(",","");
      if(/^[+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:e[+-]?\\d+)?$/i.test(text))return Math.trunc(Number(text));
    }
    return (ProcessorCount??1)===1?6:ProcessorCount;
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
  const toolPaths=Object.assign(Object.create(null),ConfiguredToolPaths);
  for(const [key,value] of Object.entries(variableStore)){
    if(typeof value==="string")toolPaths[key.toLowerCase()]=value;
  }
  function getToolPath(name){
    if(name==null){
      if(workingRequest)return requestFlowValue(workingRequest,{operation:"has-plugin-null"});
      throw GuestError("Object reference not set to an instance of an object.");
    }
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
    if(typeof value!=="object" || Array.isArray(value))throw managedBindingError();
    for(const [key,item] of Object.entries(value)){
      if(item==null){
        if(variableKeys.has(key))delete variableStore[key];
      }else variableStore[key]=item;
    }
    return null;
  }
  function variableFlag(value){
    if(typeof value==="boolean" || typeof value==="number")return Boolean(value);
    if(typeof value==="string"){
      const lower=value.trim().toLowerCase();
      if(lower==="true" || lower==="false")return lower==="true";
    }
    throw managedBindingError();
  }
  function replaceVariables(args){
    if(args.length<1 || args.length>2)throw managedBindingError();
    const text=args[0]==null?"":textValue(args[0]);
    const stripMissing=args.length===2?variableFlag(args[1]):false;
    return requestFlowValue(variableRequest,{text,stripMissing,variables:variableStore,rawVariables,
                                              variableTimeSpans:timeSpanPaths()},serialize);
  }
  function matchesVariable(args){
    if(args.length!==2)throw managedBindingError();
    const [name,value]=args;
    const text=value==null?"":textValue(value);
    if(!text.trim()){
      append("INFO","Input not set, does not match anything");
      return false;
    }
    if(name==null){
      terminalFlowError="Object reference not set to an instance of an object.";
      throw GuestError(terminalFlowError);
    }
    const variable=getVariable(name);
    const match=typeof variable==="string"?variable:ConfiguredToolPaths?.[textValue(name).toLowerCase()];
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
  const guidValues=new WeakMap();
  const emptyGuid="00000000-0000-0000-0000-000000000000";
  function parseGuid(value){
    if(value==null)throw GuestError("Value cannot be null. (Parameter 'input')");
    let body=textValue(value).trim().toLowerCase();
    if(body.startsWith("{") && body.endsWith("}") && body.includes(",")){
      const pieces=body.replaceAll("{","").replaceAll("}","").split(",").map(piece=>piece.trim());
      const widths=[8,4,4,2,2,2,2,2,2,2,2];
      if(pieces.length===widths.length && pieces.every((part,index)=>/^0x[0-9a-f]+$/.test(part) && part.length<=widths[index]+2))
        body=pieces.map((part,index)=>part.slice(2).padStart(widths[index],"0")).join("");
    }else if((body.startsWith("{") && body.endsWith("}")) || (body.startsWith("(") && body.endsWith(")"))){
      body=body.slice(1,-1);
    }
    if(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(body))return body;
    if(/^[0-9a-f]{32}$/.test(body))return [body.slice(0,8),body.slice(8,12),body.slice(12,16),body.slice(16,20),body.slice(20)].join("-");
    throw GuestError("Unrecognized Guid format.");
  }
  const GuidType=class Guid {
    constructor(...args){
      if(args.length>1)throw managedBindingError();
      guidValues.set(this,args.length ? parseGuid(args[0]) : emptyGuid);
      Object.freeze(this);
    }
    static Parse(value){return new Guid(value)}
    static NewGuid(){return new Guid(newGuid())}
    ToString(format){
      const value=guidValues.get(this);
      switch(format==null?"d":textValue(format).toLowerCase()||"d"){
        case "d":return value;
        case "n":return value.replaceAll("-","");
        case "b":return "{"+value+"}";
        case "p":return "("+value+")";
        case "x":{
          const [a,b,c,d,e]=value.split("-");
          const bytes=(d+e).match(/[0-9a-f]{2}/g).map(part=>"0x"+part).join(",");
          return "{0x"+a+",0x"+b+",0x"+c+",{"+bytes+"}}";
        }
        default:throw GuestError("Format string can be only 'D', 'N', 'P', 'B', or 'X'.");
      }
    }
    toString(){return this.ToString()}
    Equals(other){return guidValues.has(other) && guidValues.get(this)===guidValues.get(other)}
  };
  Object.defineProperty(GuidType,"Empty",{value:new GuidType()});
  Object.freeze(GuidType.prototype);
  Object.freeze(GuidType);
  const System=Object.freeze(Object.assign(function System(){throw managedBindingError()},{Guid:GuidType}));
  if(payload.mode==="SystemTask" && payload.flow.TaskFileEvent){
    const file=variableStore.LibraryFile;
    const library=variableStore.Library;
    function restoreGuids(record,fields){
      for(const field of fields){
        const value=record?.[field];
        if(typeof value==="string" && /^[0-9a-f-]{36}$/i.test(value))
          record[field]=new GuidType(value);
      }
    }
    function restoreDates(record,fields){
      for(const field of fields){
        const value=record?.[field];
        if(typeof value==="string")record[field]=new Date(value);
      }
    }
    restoreGuids(file,["Uid","LibraryUid","FlowUid","AgentUid","WorkerUid","ProcessOnAgentUid"]);
    restoreGuids(library,["Uid"]);
    restoreGuids(file?.Agent,["Uid"]);
    restoreGuids(file?.Flow,["Uid"]);
    restoreGuids(file?.Library,["Uid"]);
    restoreDates(file,["ProcessingStarted","ProcessingEnded","DateCreated","DateModified",
                       "HoldUntil","CreationTime","LastWriteTime"]);
    restoreDates(library,["DateCreated","DateModified","LastScanned"]);
  }
  function setTagsByUid(args){
    if(args.length!==2)throw managedBindingError();
    const [tags,mode]=args;
    const replace=variableFlag(mode);
    if(tags==null){
      terminalFlowError="Value cannot be null. (Parameter 'source')";
      throw GuestError(terminalFlowError);
    }
    if(!Array.isArray(tags) || !tags.every(value=>guidValues.has(value)))throw managedBindingError();
    return requestFlowValue(propertyRequest,{action:replace?"replace-tags-by-uid":"append-tags-by-uid",
                                            value:tags.map(value=>guidValues.get(value))});
  }
  const metadataDictionaries=new WeakSet();
  function assertFlowActive(){
    if(terminalFlowError!==null)throw GuestError(terminalFlowError);
  }
  function metadataDictionary(data,order){
    if(data==null)return null;
    const store=Object.assign(Object.create(null),data);
    const keys=order ? [...order] : Object.keys(store);
    const slots=new Map(keys.map((key,index)=>[key,index]));
    const vacant=[];
    const names=()=>keys.filter(key=>key!==null);
    const values=()=>names().map(key=>store[key]);
    function dictionaryKey(key){
      assertFlowActive();
      if(key==null){
        terminalFlowError="Value cannot be null. (Parameter 'key')";
        throw GuestError(terminalFlowError);
      }
      return textValue(key);
    }
    function remember(key){
      if(typeof key!=="string" || slots.has(key))return;
      const index=vacant.length ? vacant.pop() : keys.length;
      keys[index]=key;
      slots.set(key,index);
    }
    function remove(key){
      if(!Reflect.deleteProperty(store,key))return false;
      if(slots.has(key)){
        const index=slots.get(key);
        keys[index]=null;
        vacant.push(index);
        slots.delete(key);
      }
      return true;
    }
    function collection(items){
      return Object.defineProperties({},{
        Count:{get:()=>slots.size,enumerable:true},
        length:{get:()=>slots.size},
        [Symbol.iterator]:{value:function*(){yield* items()}},
        toJSON:{value:()=>Array(slots.size).fill(null)}
      });
    }
    const api={
      ContainsKey:key=>Object.hasOwn(store,dictionaryKey(key)),
      Add:(key,value)=>{
        const name=dictionaryKey(key);
        if(Object.hasOwn(store,name)){
          terminalFlowError="An item with the same key has already been added. Key: "+name;
          throw GuestError(terminalFlowError);
        }
        store[name]=value??null;
        remember(name);
        return null;
      },
      Remove:key=>{
        const name=dictionaryKey(key);
        return Object.hasOwn(store,name) && remove(name);
      },
      Clear:()=>{
        assertFlowActive();
        for(const key of names())remove(key);
        keys.length=vacant.length=0;
        return null;
      }
    };
    const keysView=collection(names), valuesView=collection(values);
    const dictionary=new Proxy(store,{
      get(values,key){
        if(Object.hasOwn(values,key))return values[key];
        if(key==="Count")return slots.size;
        if(key==="Keys")return keysView;
        if(key==="Values")return valuesView;
        return Object.hasOwn(api,key)?api[key]:undefined;
      },
      set(values,key,value){
        assertFlowActive();
        if(!Reflect.set(values,key,value??null))return false;
        remember(key);
        return true;
      },
      defineProperty(values,key,descriptor){
        assertFlowActive();
        if(!Reflect.defineProperty(values,key,descriptor))return false;
        remember(key);
        return true;
      },
      deleteProperty(_values,key){assertFlowActive();return remove(key)},
      ownKeys(values){return [...names(), ...Object.getOwnPropertySymbols(values)]}
    });
    metadataDictionaries.add(dictionary);
    return dictionary;
  }
  let originalMetadata=metadataDictionary(WorkflowMetadata?.original,WorkflowMetadata?.originalKeys);
  let currentMetadata=WorkflowMetadata?.same ? originalMetadata :
    metadataDictionary(WorkflowMetadata?.current,WorkflowMetadata?.currentKeys);
  function setMetadata(value){
    assertFlowActive();
    if(value!=null && (typeof value!=="object" || Array.isArray(value) || guidValues.has(value) || value instanceof Date))
      throw managedBindingError();
    let document=null;
    if(value!=null)
      document=metadataDictionaries.has(value) ? value : metadataDictionary(parse(serialize(value)));
    if(originalMetadata===null)originalMetadata=document;
    else currentMetadata=document;
    return null;
  }
  function workflowMetadata(){
    return {original:originalMetadata,current:currentMetadata,same:originalMetadata!==null && originalMetadata===currentMetadata,
            originalKeys:originalMetadata && Object.keys(originalMetadata),currentKeys:currentMetadata && Object.keys(currentMetadata)};
  }
  const normalizedPlugin=name=>textValue(name).toLowerCase().replace(/[^a-z]/g,'');
  const availablePlugins=new Set((PluginNames||['Basic']).map(normalizedPlugin));
  const jobHost=Object.freeze({...flowFields,
    Execute:executeProcess,
    GetToolPath:getToolPath,
    get OriginalMetadata(){return originalMetadata},
    get Metadata(){return currentMetadata},
    SetMetadata:(...args)=>setMetadata(singleArgument(args)),
    GetVariable:(...args)=>getVariable(singleArgument(args)),
    UpdateVariables:(...args)=>updateFlowVariables(singleArgument(args)),
    MatchesVariable:(...args)=>matchesVariable(args),
    ...(variableRequest ? {ReplaceVariables:(...args)=>replaceVariables(args)} : {}),
    GetSafeFilename:(...args)=>safeFilename(singleArgument(args)),
    GetSafeName:(...args)=>safeName(singleArgument(args)),
    GetCpuThreads:(...args)=>{
      if(args.length)throw managedBindingError();
      return getCpuThreads();
    },
    AdditionalInfoRecorder:(...args)=>recordStepInfo(false,args),
    RecordAdditionalInfo:(...args)=>recordStepInfo(true,args),
    RunnerUid:runnerIdentity,
    HasPlugin:name=>{
      if(name!=null)return availablePlugins.has(normalizedPlugin(name));
      return workingRequest ? requestFlowValue(workingRequest,{operation:"has-plugin-null"}) : false;
    },
    get WorkingFile(){return working.WorkingFile},
    get WorkingFileName(){return working.WorkingFileName},
    get WorkingFileSize(){return working.WorkingFileSize},
    get LastValidWorkingFileSize(){return working.LastValidWorkingFileSize},
    get IsDirectory(){return working.IsDirectory},
    get OriginalIsDirectory(){return working.OriginalIsDirectory},
    ...(newGuid ? {NewGuid:newGuid} : {}),
    ...(workingRequest ? {
      FileExists:(...args)=>{
        const path=singleArgument(args);
        return requestFlowValue(workingRequest,{operation:"file-exists",path:path==null?null:textValue(path)});
      },
      CopyFile:(...args)=>{
        if(args.length<2 || args.length>3)throw managedBindingError();
        const [source,path]=args;
        const setWorking=args.length===3?variableFlag(args[2]):false;
        return updateWorkingFile({operation:"copy-file",source:source==null?null:textValue(source),
                                  path:path==null?null:textValue(path),setWorking});
      },
      HasThumbnailBeenSet:(...args)=>{
        if(args.length)throw managedBindingError();
        return requestFlowValue(workingRequest,{operation:"has-thumbnail"});
      },
      LogContains:(...args)=>logContains(singleArgument(args)),
      LogImage:(...args)=>{
        const path=singleArgument(args);
        return requestFlowValue(workingRequest,{operation:"log-image",path:path==null?null:textValue(path)});
      },
      SetWorkingFile:(path,keepPrevious=false)=>changeWorkingFile("select",path,keepPrevious),
      ResetWorkingFile:()=>changeWorkingFile("reset"),
      MoveFile:path=>changeWorkingFile("move-file",path==null?null:textValue(path)),
      SetThumbnail:path=>requestFlowValue(workingRequest,{
        operation:"set-thumbnail",path:path==null?null:textValue(path)}),
      DownloadFile:url=>requestFlowValue(workingRequest,{
        operation:"download-file",url:url==null?null:textValue(url)}),
      MapPath:path=>requestFlowValue(workingRequest,{
        operation:"map-path",path:path==null?"":textValue(path)}),
      UnMapPath:path=>requestFlowValue(workingRequest,{
        operation:"unmap-path",path:path==null?"":textValue(path)}),
      CreateDirectoryIfNotExists:path=>requestFlowValue(workingRequest,{
        operation:"create-directory",path:path==null?null:textValue(path)}),
      GetDirectorySize:path=>requestFlowValue(workingRequest,{
        operation:"directory-size",path:path==null?null:textValue(path)}),
      CopyToTemp:path=>requestFlowValue(workingRequest,{
        operation:"copy-to-temp",path:path==null?working.WorkingFile:textValue(path)})
    } : {}),
    ...(propertyRequest ? {
      GetProperty:name=>requestFlowValue(propertyRequest,{action:'get',name:name==null?null:textValue(name)}),
      SetMetaReference:(...args)=>setMetaReference(args),
      RecordStatisticRunningTotals:(...args)=>recordStatistic(args,false),
      RecordStatisticAverage:(...args)=>recordStatistic(args,true),
      SetDisplayName:(...args)=>{
        const value=singleArgument(args);
        const name=value==null?null:textValue(value);
        requestFlowValue(propertyRequest,{action:'set-display-name',value:name});
        append("INFO","Updating display name to : "+(name??"null"));
        return null;
      },
      SetMimeType:(...args)=>{
        const value=singleArgument(args);
        return requestFlowValue(propertyRequest,{action:'set-output-mime',value:value==null?null:textValue(value)});
      },
      SetTraits:(...args)=>{
        const value=singleArgument(args);
        if(value!=null && !Array.isArray(value))
          throw GuestTypeError("No public methods with the specified arguments were found.");
        const traits=value==null?[]:scriptStringList([value]);
        requestFlowValue(propertyRequest,{action:'set-traits',value:traits});
        append("INFO","Setting file traits: "+traits.join(", "));
        return null;
      },
      AddTags:(...names)=>requestFlowValue(propertyRequest,{action:'append-tags-by-name',value:scriptStringList(names)}),
      SetTags:(...names)=>requestFlowValue(propertyRequest,{action:'set-tags-by-name',value:scriptStringList(names)}),
      SetTagsByUid:(...args)=>setTagsByUid(args),
      SetOriginalSize:value=>{
        const supported=['boolean','number','string'].includes(typeof value);
        const size=requestFlowValue(propertyRequest,{action:'set-original-size',value:supported?value:null});
        append('INFO','Setting original size: '+size);
        return null;
      },
      SetProperty:(...args)=>{
        if(args.length<2)throw new TypeError('SetProperty requires a name and value');
        const [name,value]=args;
        return requestFlowValue(propertyRequest,{action:'set',
          name:name==null?'':textValue(name),value:value==null?null:textValue(value)});
      }
    } : {}),
    Fail:reason=>{failure=textValue(reason);return -1},
    GetParameter:key=>parameters[key],
    SetParameter:(key,value)=>{parameters[key]=value}
  });
  const jobApi={};
  for(const key of Object.keys(jobHost)){
    const name=key.replace(/([a-z0-9])([A-Z])/g,"$1_$2").replace(/([A-Z]+)([A-Z][a-z])/g,"$1_$2").toLowerCase();
    Object.defineProperty(jobApi,name,{get:()=>jobHost[key],enumerable:true});
  }
  Object.freeze(jobApi);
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
  function checkedIndex(index,length,subject){
    const position=numeric(index);
    if(!Number.isInteger(position)||position<0||position>=length)throw RangeError(subject+" index out of range");
    return position;
  }
  function argumentList(list){
    if(list==null)return null;
    if(!Array.isArray(list))throw TypeError("FFmpeg.Args must be a list");
    const text=value=>value==null?null:String(value);
    const values=Array.from(list,text);
    Object.defineProperties(values,{
      Count:{get:()=>values.length},
      Add:{value:value=>{values.push(text(value));return null}},
      AddRange:{value:list=>{for(const value of Array.from(list,text))values.push(value);return null}},
      Insert:{value:(index,value)=>{values.splice(checkedIndex(index,values.length+1,"FFmpeg argument"),0,text(value));return null}},
      IndexOf:{value:value=>values.indexOf(text(value))},
      Contains:{value:value=>values.includes(text(value))},
      Remove:{value:value=>{
        const index=values.indexOf(text(value));
        if(index<0)return false;
        values.splice(index,1);
        return true;
      }},
      RemoveAt:{value:index=>{values.splice(checkedIndex(index,values.length,"FFmpeg argument"),1);return null}},
      Clear:{value:()=>{values.length=0;return null}}
    });
    return values;
  }
  const timeSpans=new WeakMap();
  const minSpanTicks=-9223372036854775808n, maxSpanTicks=9223372036854775807n;
  let hasTimeSpans=false;
  function builderDuration(text){
    if(typeof text!=="string")return text;
    const parts=/^(-)?(?:(\\d+)\\.)?(\\d{2}):(\\d{2}):(\\d{2})(?:\\.(\\d{1,7}))?$/.exec(text);
    if(!parts)return text;
    const seconds=BigInt(parts[2]||0)*86400n+BigInt(parts[3])*3600n+BigInt(parts[4])*60n+BigInt(parts[5]);
    const ticks=seconds*10000000n+BigInt((parts[6]||"").padEnd(7,"0"));
    return timeSpan(parts[1]?-ticks:ticks);
  }
  function customSpanFormat(format,days,hours,minutes,seconds,fraction){
    const chunks={d:[days,8],h:[hours,2],m:[minutes,2],s:[seconds,2]};
    const escape=String.fromCharCode(92);
    const invalid=()=>new GuestError("Input string was not in a correct format");
    let text="";
    for(let i=0;i<format.length;){
      let token=format[i++];
      if(token===escape){
        if(i===format.length)throw invalid();
        text+=format[i++];
        continue;
      }
      if(token==="'" || token==='"'){
        while(i<format.length && format[i]!==token){
          if(format[i]===escape && ++i===format.length)throw invalid();
          text+=format[i++];
        }
        if(format[i++]!==token)throw invalid();
        continue;
      }
      let count=1;
      if(token==="%"){
        token=format[i++];
      }else{
        while(format[i]===token){i++;count++}
      }
      if(Object.hasOwn(chunks,token) && count<=chunks[token][1]){
        text+=chunks[token][0].padStart(count,"0");
      }else if((token==="f" || token==="F") && count<=7){
        const digits=fraction.slice(0,count);
        text+=token==="F"?digits.replace(/0+$/,""):digits;
      }else{
        throw invalid();
      }
    }
    return text;
  }
  function timeSpan(ticks){
    if(ticks<minSpanTicks || ticks>maxSpanTicks)throw RangeError("TimeSpan is outside the supported range");
    const abs=ticks<0n?-ticks:ticks;
    const sign=ticks<0n?"-":"";
    const days=String(abs/864000000000n), hours=String(abs/36000000000n%24n);
    const minutes=String(abs/600000000n%60n), seconds=String(abs/10000000n%60n);
    const fraction=String(abs%10000000n).padStart(7,"0");
    const tail=minutes.padStart(2,"0")+":"+seconds.padStart(2,"0");
    const clock=hours.padStart(2,"0")+":"+tail;
    const frac=abs%10000000n?"."+fraction:"";
    const canonical=sign+(days==="0"?"":days+".")+clock+frac;
    function formatSpan(format){
      if(format==null || format==="" || ["c","t","T"].includes(format))return canonical;
      if(format==="g"){
        const shortFraction=fraction.replace(/0+$/,"");
        return sign+(days==="0"?"":days+":")+hours+":"+tail+(shortFraction?"."+shortFraction:"");
      }
      if(format==="G")return sign+days+":"+clock+"."+fraction;
      if(typeof format!=="string" || format.length===1)throw new GuestError("Input string was not in a correct format");
      return customSpanFormat(format,days,hours,minutes,seconds,fraction);
    }
    function operand(value){
      const other=timeSpans.get(value)?.ticks;
      if(other===undefined)throw GuestTypeError("Expected a TimeSpan");
      return other;
    }
    function scaled(value){
      if(!Number.isFinite(value))throw RangeError("TimeSpan is outside the supported range");
      const low=Math.floor(value), delta=value-low;
      const rounded=delta===0.5 ? (low%2===0?low:low+1) : Math.round(value);
      return timeSpan(rounded===Number(maxSpanTicks)?maxSpanTicks:BigInt(rounded));
    }
    const raw=Number(ticks);
    const span={
      Ticks:raw, Days:Number(ticks/864000000000n), Hours:Number(ticks/36000000000n%24n),
      Milliseconds:Number(ticks/10000n%1000n), Microseconds:Number(ticks/10n%1000n),
      Nanoseconds:Number(ticks%10n*100n), Minutes:Number(ticks/600000000n%60n), Seconds:Number(ticks/10000000n%60n),
      TotalDays:raw/864000000000, TotalHours:raw/36000000000, TotalMilliseconds:raw/10000,
      TotalMicroseconds:raw/10, TotalNanoseconds:raw*100, TotalMinutes:raw/600000000, TotalSeconds:raw/10000000,
      Add:value=>timeSpan(ticks+operand(value)),
      Subtract:value=>timeSpan(ticks-operand(value)),
      Duration:()=>timeSpan(abs),
      Negate:()=>timeSpan(-ticks),
      Multiply:value=>scaled(raw*numeric(value)),
      Divide:value=>timeSpans.has(value)?raw/Number(operand(value)):scaled(raw/numeric(value)),
      CompareTo:value=>{
        if(value==null)return 1;
        const other=operand(value);
        return ticks===other?0:(ticks<other?-1:1);
      },
      Equals:value=>ticks===timeSpans.get(value)?.ticks,
      ToString:formatSpan
    };
    for(const [name,value] of Object.entries(span)){
      const alias=name[0].toLowerCase()+name.slice(1);
      if(alias!==name)Object.defineProperty(span,alias,{value});
    }
    Object.freeze(span);
    timeSpans.set(span,{ticks,text:canonical});
    hasTimeSpans=true;
    return span;
  }
  for(const path of payload.variableTimeSpans??[]){
    let values=payload.variables;
    for(const key of path.slice(0,-1))values=values?.[key];
    const key=path[path.length-1];
    if(values && Object.hasOwn(values,key))values[key]=builderDuration(values[key]);
  }
  function videoList(values){
    const sourceMembers=new WeakSet(values.filter(value=>value!==null));
    function cast(value){
      if(value===null || sourceMembers.has(value))return value;
      throw GuestTypeError("Expected an item from the video metadata collection");
    }
    const list=Object.create(Array.prototype,{
      length:{get:()=>values.length},
      Count:{get:()=>values.length},
      Add:{value:value=>{values.push(cast(value))}},
      AddRange:{value:items=>{values.push(...Array.from(items,cast))}},
      Clear:{value:()=>{values.length=0}},
      Contains:{value:value=>values.includes(value)},
      IndexOf:{value:value=>values.indexOf(value)},
      Insert:{value:(index,value)=>{values.splice(checkedIndex(index,values.length+1,"Video metadata"),0,cast(value))}},
      Remove:{value:value=>{
        const index=values.indexOf(value);
        if(index<0)return false;
        values.splice(index,1);
        return true;
      }},
      RemoveAt:{value:index=>{values.splice(checkedIndex(index,values.length,"Video metadata"),1)}},
      toJSON:{value:()=>values}
    });
    const indexKey=key=>typeof key==="string" && /^(0|[1-9]\\d*)$/.test(key);
    return new Proxy(list,{
      get:(target,key,receiver)=>indexKey(key)?values[key]:Reflect.get(target,key,receiver),
      has:(target,key)=>indexKey(key)?Object.hasOwn(values,key):Reflect.has(target,key),
      set:(target,key,value,receiver)=>{
        if(!indexKey(key))return Reflect.set(target,key,value,receiver);
        values[checkedIndex(key,values.length,"Video metadata")]=cast(value);
        return true;
      },
      ownKeys:target=>Reflect.ownKeys(target).concat(Object.keys(values)),
      getOwnPropertyDescriptor:(target,key)=>indexKey(key)
        ? Object.getOwnPropertyDescriptor(values,key) : Reflect.getOwnPropertyDescriptor(target,key)
    });
  }
  const videoInfo=payload.variables?.vi?.VideoInfo;
  if(videoInfo && typeof videoInfo==="object"){
    for(const field of ["VideoStreams","AudioStreams","SubtitleStreams","Chapters","Attachments"]){
      if(Array.isArray(videoInfo[field]) && videoInfo[field].every(item=>item===null || typeof item==="object")){
        videoInfo[field]=videoList(videoInfo[field]);
      }
    }
  }
  function timeSpanPaths(){
    const paths=[];
    if(!hasTimeSpans)return paths;
    const parents=new Set();
    function collect(value,path){
      if(!value || typeof value!=="object" || parents.has(value) || path.length>=32)return;
      if(timeSpans.has(value)){paths.push(path);return}
      parents.add(value);
      for(const key of Object.keys(value))collect(value[key],[...path,key]);
      parents.delete(value);
    }
    collect(variableStore,[]);
    return paths;
  }
  const builder=payload.variables?.FfmpegBuilderModel;
  if(builder && typeof builder==="object" && !Array.isArray(builder)){
    if(Array.isArray(builder.CustomParameters))builder.CustomParameters=argumentList(builder.CustomParameters);
    for(const duration of ["CutDuration","StartTime"]){
      if(Object.hasOwn(builder,duration))builder[duration]=builderDuration(builder[duration]);
    }
    for(const kind of ["VideoStreams","AudioStreams"]){
      for(const stream of builder.VideoInfo?.[kind]??[]){
        if(Object.hasOwn(stream,"Duration"))stream.Duration=builderDuration(stream.Duration);
      }
      for(const track of builder[kind]??[]){
        if(track.Stream && Object.hasOwn(track.Stream,"Duration"))track.Stream.Duration=builderDuration(track.Stream.Duration);
      }
    }
    for(const chapter of builder.VideoInfo?.Chapters??[]){
      chapter.Start=builderDuration(chapter.Start);chapter.End=builderDuration(chapter.End);
    }
  }
  const initialArgs=${hasFFmpeg}?argumentList(payload.ffmpegArgs):undefined;
  let args=initialArgs;
  const hookEnvironment=Object.defineProperty({},"Args",{
    get:()=>args, set:value=>{args=argumentList(value)}
  });
  function scriptArgument(value){
    if(!Array.isArray(value))return value;
    const view=Object.create(Array.prototype);
    Object.defineProperties(view,{
      length:{get:()=>value.length,set:size=>{
        if(numeric(size)!==value.length)throw GuestTypeError("The script parameter array has a fixed length");
      }},
      Length:{value:value.length},
      toJSON:{value:()=>arrayFrom(view)}
    });
    value.forEach((item,index)=>Object.defineProperty(view,index,{
      value:scriptArgument(item),writable:true,enumerable:true
    }));
    return Object.preventExtensions(view);
  }
  if(${scopeSetup}){
    const define=Object.defineProperty;
    const describe=Object.getOwnPropertyDescriptor;
    function bind(name,value){
      const existing=describe(scope,name);
      if(!existing || existing.configurable)define(scope,name,{value,writable:true,enumerable:true,configurable:true});
      else if(existing.writable)define(scope,name,{value});
    }
    const values=payload.parameters.map(scriptArgument);
    bind("log",logApi);
    bind("vars",varsApi);
    bind(${JSON.stringify(hostName)},hostApi);
    bind("ExecuteArgs",ExecuteArgs);
    for(const [index,name] of (payload.parameterNames||[]).entries())bind(name,values[index]);
    if(!${systemScript}){
      bind("job",jobApi);
      bind("System",System);
    }
    if(${hasFFmpeg})bind("FFmpeg",hookEnvironment);
  }
  function report(error){
    const result={ok:false,error:textValue(terminalFlowError??error).slice(0,2000),log,
                  workflowMetadata:workflowMetadata()};
    if(payload.mode==="SystemTask"){
      result.taskErrorMessage=textValue(error instanceof GuestError ? error.message : error).slice(0,2000);
      if(error instanceof GuestReferenceError)result.taskErrorType="ReferenceError";
    }
    if(terminalFlowError===null && ${input.retainOnError === true}){
      try{
        const captured=serialize({...result,variables:variableStore,rawVariables,variableTimeSpans:timeSpanPaths(),parameters,failure});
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
      const changed=${hasFFmpeg} && args?.length>0 && args.join(" ")!==initialArgs.join(" ");
      const ffmpegArgs=${hasFFmpeg}?arrayFrom(changed?args:initialArgs,arg=>{
        if(arg==null)throw GuestTypeError("Missing FFmpeg argument");
        return textValue(arg);
      }):undefined;
      const output=serialize({ok:true,value:value??null,log,variables:variableStore,rawVariables,variableTimeSpans:timeSpanPaths(),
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
      const value=payload.entry && !${named} ? result(...payload.parameters.map(scriptArgument)) : result;
      return ${dynamic} ? () => finish(value) : finish(value);
    }catch(error){return ${dynamic} ? () => report(error) : report(error)}
  }`;
    const runtimeSource=`${setup}\nexport default function (run){scope.__hellfilesResult=execute(run)}`;
    const imports=input.imports||"";
    let executeName="__hellfilesRunFlow";
    while(imports.includes(executeName))executeName+="_";
    const source=scopeSetup
      ? `import ${executeName} from ${JSON.stringify(runtimeModule)};\n${imports}\n${executeName}((${run}));`
      : `${imports}\nglobalThis.__hellfilesResult=(()=>{${setup}\nreturn execute((${run}));})();`;
    const filename=dynamic ? sharedEntry(modules,"guest") : "hellfiles-guest.mjs";
    evaluateModule(source,filename,dynamic);
    process.exitCode=0;
  }else{
  if(webhookChannel){
    const bridge=ctx.newFunction("webhookRequest",(operation,data)=>{
      writeLine(JSON.stringify({[ctx.getString(operation)]:JSON.parse(ctx.getString(data))}))
      return ctx.newString(readLine())
    })
    try{ctx.setProp(ctx.global,'__hellfilesWebhookRequest',bridge)}finally{bridge.dispose()}
  }
  const {modules = {}, ...guestInput}=input;
  const prepare=await modulePreparer(true);
  const runtimeModule="hellfiles:webhook-runtime";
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
    const Response=isBackground?undefined:{Status:null,SetHeader:(name,value)=>{
      const original=textValue(name).slice(0,80), key=original.toLowerCase();
      if(headers.size<32 || headers.has(key))headers.set(key,[original,textValue(value).slice(0,2000)]);
    }};
    const webhookRequest=globalThis.__hellfilesWebhookRequest;
    delete globalThis.__hellfilesWebhookRequest;
    const send=(operation,data)=>{
      const reply=JSON.parse(webhookRequest(operation,JSON.stringify(data)));
      if(reply.error)throw Error(reply.error);
      return reply.value;
    };
    const helpers=payload.helpers??[];
    const task=${completedTask};
    if(helpers.includes("http"))Object.assign(globalThis,(${createWebhookHttp})(send, task));
    const hostMembers={GetStatus:()=>({...payload.status})};
    if(helpers.includes("processFile"))hostMembers.ProcessFile=filename=>{
      if(typeof filename!=="string" || filename.length>8192)throw TypeError("Expected a filename");
      return send("processFile",{filename});
    };
    const streams=helpers.includes("filesystemStream") ? (${createWebhookStreams})(send, task, (${createWebhookCancellation})()) : undefined;
    Object.assign(globalThis,(${createWebhookFiles})(send, helpers, streams, ${process.platform === "win32"}));
    const Notification=helpers.includes("notify") ? (${createNotification})(send,logSink) : undefined;
    if(Notification)globalThis.Notification=Notification;
    const hostApi=Object.freeze(hostMembers);
    const webhookLog=Object.freeze({info:logSink.info,warn:logSink.warn,error:logSink.error,debug:logSink.debug});
    const webhookVars=Object.freeze({get:name=>payload.variables[name],set:(name,value)=>{payload.variables[name]=value},has:name=>name in payload.variables,remove:name=>delete payload.variables[name],names:()=>Object.keys(payload.variables)});
    Object.assign(globalThis,{Request:payload.request,log:webhookLog,[${JSON.stringify(hostName)}]:hostApi,vars:webhookVars});
    if(Response)globalThis.Response=Response;
    function report(error){return serialize({ok:false,error:textValue(error).slice(0,2000),log})}
    const array=Array.isArray, prototypeOf=Object.getPrototypeOf, plain=Object.prototype;
    function responseText(value){
      if(typeof value==="boolean")return value?"True":"False";
      if(array(value))return "System.Object[]";
      if(typeof value==="object" && (prototypeOf(value)===plain || prototypeOf(value)===null))
        return "System.Dynamic.ExpandoObject";
      return textValue(value);
    }
    function finish(value){
      try{
        if(isBackground){
          const success=value!==false;
          let body=success?"True":"False";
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
        return serialize({ok:true,body,status:Response.Status??(has?200:204),headers:fromEntries(headers.values()),log});
      }catch(error){return report(error)}
    }
    export default function run(fn){
      try{
        const value=fn(payload.request,Response,hostApi,webhookVars,webhookLog);
        return ()=>finish(value);
      }catch(error){return ()=>report(error)}
    }
  `;
  setSharedLoader(modules,prepare,runtimeModule,()=>bootstrap);
  const imports=input.imports||"";
  let executeName="__hellfilesRunWebhook";
  while(imports.includes(executeName))executeName+="_";
  const source=`import ${executeName} from ${JSON.stringify(runtimeModule)};\n${imports}\n
    globalThis.__hellfilesResult=${executeName}(function(Request,Response,${hostName},vars,log){
      ${prepare(input.code)}
    });`;
  evaluateModule(source,sharedEntry(modules,"webhook"),true);
  }
}finally{ctx.dispose();runtime.dispose()}
