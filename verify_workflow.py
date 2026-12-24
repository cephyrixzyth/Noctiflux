import interchange
import file_properties
import libraries
import sqlite3
import os,subprocess,sys,tempfile,time,urllib.request as u, json,gzip,uuid,socket
from pathlib import Path
def free():
 with socket.socket() as s:
  s.bind(('127.0.0.1',0));return str(s.getsockname()[1])
with tempfile.TemporaryDirectory() as t:
 port=free();base='http://127.0.0.1:'+port; data=Path(t)/'data'
 remote_uid=str(uuid.uuid4())
 env=dict(os.environ,PORT=port,NOCTIFLUX_DATA=str(data),NOCTIFLUX_NODE_TOKEN=uuid.uuid4().hex,NOCTIFLUX_DROP_PORT=free())
 def read(path):return u.urlopen(base+path).read()
 def post(path,obj):
  return json.load(u.urlopen(u.Request(base+path,data=json.dumps(obj).encode(),headers={'Content-Type':'application/json'})))
 def upload():
  return json.load(u.urlopen(u.Request(base+'/upload',data=b'hello',headers={'Content-Type':'application/octet-stream','X-Flow':'1','X-Filename':'sample.txt'})))['id']
 process=subprocess.Popen([sys.executable,'app.py'],env=env,stderr=open(t+'/log','w'))
 try:
  deadline=time.monotonic()+120
  while time.monotonic()<deadline:
   try:read('/api');break
   except OSError:
    if process.poll() is not None:raise RuntimeError(Path(t+"/log").read_text())
    time.sleep(.15)
  else:raise RuntimeError(Path(t+'/log').read_text())
  with sqlite3.connect(data/'queue.sqlite') as fixture:
   manual = libraries.manual_library_settings(fixture)
   libraries.save_manual_library_settings(fixture, {**manual, "maxRunners": 0})
  post('/settings',dict(paused=True,runners=0))
  k=upload();post('/job-action',dict(id=k,action='cancel'));post('/job-action',dict(id=k,action='retry'))
  post('/settings',dict(paused=False,runners=0))
  second=upload()
  subprocess.run([sys.executable,'remote.py','--server',base,'--name','fixture','--once','--runners','2'],env=dict(env,NOCTIFLUX_AGENT_UID=remote_uid),check=True)
  for job in (k,second):assert gzip.decompress(read('/output/'+job))==b'hello'
  a=json.loads(read('/api?reports=1'));assert a['reports'][0]['input_bytes']==5 and a['nodes'][0]['name']=='fixture'
  tag_a,tag_b=str(uuid.uuid4()),str(uuid.uuid4())
  graph={"start":"tag","nodes":[
    {"id":"tag","native":file_properties.TAG,"model":{"replace":True,"tags":[tag_a]},"ports":{"1":"append-tag"}},
    {"id":"append-tag","native":file_properties.TAG,"model":{"tags":[tag_a,tag_b]},"ports":{"1":"timestamp"}},
    {"id":"timestamp","native":interchange.LOG,"model":{"message":"Queued upload year {file.modified.year} fraction {file.modified|fffffff}"},"ports":{"1":"missing"}},
    {"id":"missing","native":interchange.LOG_CONTAINS,"model":{"text":"never emitted"},"ports":{"1":None,"2":"log"}},
    {"id":"log","native":interchange.LOG,"model":{"message":"Testing "+"log "*100,"log_type":1},"ports":{"1":"contains"}},
    {"id":"contains","native":interchange.LOG_CONTAINS,"model":{"text":"TESTING LOG"},"ports":{"1":"agent","2":None}},
    {"id":"agent","native":interchange.AGENT,"model":{"worker":{"id":remote_uid,"name":"Renamed agent"}},"ports":{"1":"agent-marker","2":"local-marker"}},
    {"id":"local-marker","native":file_properties.SET,"model":{"property":"execution","value":"local"},"ports":{"1":"exists"}},
    {"id":"agent-marker","native":file_properties.SET,"model":{"property":"execution","value":"remote"},"ports":{"1":"exists"}},
    {"id":"exists","native":file_properties.EXISTS,"model":{"property":"marker"},"ports":{"1":"match","2":"first"}},
    {"id":"match","native":file_properties.MATCHES,"model":{"property":"marker","value":"=FIRST"},"ports":{"1":"repeat","2":None}},
    {"id":"first","native":file_properties.SET,"model":{"property":"marker","value":"first"},"ports":{"1":None}},
    {"id":"repeat","native":file_properties.SET,"model":{"property":"marker","value":"repeat"},"ports":{"1":None}}]}
  post('/flows',dict(id=1,name='File properties',steps=graph))
  a,b=upload(),upload()
  for job in (a,b):os.utime(data/job/"input",ns=(1000000000123456789,1000000000123456789))
  def remote_once():
   subprocess.run([sys.executable,'remote.py','--server',base,'--name','fixture','--once','--runners','2'],env=dict(env,NOCTIFLUX_AGENT_UID=remote_uid),check=True)
  remote_once()
  assert read('/output/'+a)==read('/output/'+b)==b'hello'
  for job in (a,b):
   details=json.loads(read('/job-status/'+job))
   assert details['tags']==[tag_a,tag_b] and details['properties']=={'execution':'remote','marker':'first'},details
  post('/job-action',dict(id=a,action='retry'))
  post('/settings',dict(paused=False,runners=1))
  until=time.monotonic()+120
  while json.loads(read('/job-status/'+a))['status']!='Complete':
   if time.monotonic()>until:raise RuntimeError('Property retry did not complete')
   time.sleep(.1)
  element_counts={row["element"]:row["count"] for row in json.loads(read("/api/reports/elements"))}
  # Two remote runs and a local retry each visit both log nodes and one agent condition.
  assert element_counts[interchange.LOG]==6,element_counts
  assert element_counts[interchange.AGENT]==3,element_counts
  # Only the retry takes the branch that compares the stored property.
  assert element_counts[file_properties.MATCHES]==1,element_counts
  with sqlite3.connect(data/'queue.sqlite') as check:
   # A late Polling copy belongs to the signed plaintext view.
   years=check.execute("SELECT job,count(*) FROM events WHERE source='runner' AND message LIKE '%Queued upload year 2001 fraction 1234567%' GROUP BY job").fetchall()
   assert dict(years)=={a:2,b:1},years
   logged=check.execute("SELECT message FROM events WHERE source='runner' AND job=? AND message LIKE 'Warning: Testing%'",(a,)).fetchall()
   assert logged==[("Warning: Testing "+("log "*100).strip()+" [log]",)]*2,logged
   markers=dict(check.execute("SELECT job,value FROM file_properties WHERE name='marker'"))
   assert dict(check.execute("SELECT job,value FROM file_properties WHERE name='execution'"))=={a:"local",b:"remote"}
   assert markers=={a:'repeat',b:'first'},markers
  post('/flows',dict(id=1,name='Archive new',steps=['Copy file']))
  assert json.loads(read('/revisions/1'))[0]['name']=='File properties'
  watch=Path(t)/"watch"
  nested=watch/"Album"/"Disc 1"
  nested.mkdir(parents=True)
  (nested/"track.txt").write_bytes(b"nested library fixture")
  os.utime(nested/"track.txt",(1000000000,1000000000))
  os.link(nested/"track.txt",Path(t)/"second-track-link")
  env["NOCTIFLUX_NATIVE_PATH_MAP"]=json.dumps({"/fixture-library":str(watch.resolve())})
  os.utime(nested,(1100000000,1100000000))
  relative_flow={"start":"folder-date","nodes":[
    {"id":"folder-date","native":interchange.FOLDER_DATE,"model":{"date":1,"date_comparision":{"Comparison":64,"DateValue":"2004-11-09T11:33:20Z"}},"ports":{"1":"folder-via-file","2":None}},
    {"id":"folder-via-file","native":interchange.FOLDER_DATE,"model":{"path":"/fixture-library/Album/Disc 1/track.txt","date":1,"date_comparision":{"Comparison":32,"DateValue":"2003-01-01"}},"ports":{"1":"file-date","2":None}},
    {"id":"file-date","native":interchange.FILE_DATE,"model":{"date":1,"date_comparision":{"Comparison":64,"DateValue":"2001-09-09T01:46:40Z"}},"ports":{"1":"create","2":None}},
    {"id":"create","native":interchange.CREATE_FOLDER,"model":{"path":"/fixture-library/dest/{folder.original.name}"},"ports":{"1":"create-again"}},
    {"id":"create-again","native":interchange.CREATE_FOLDER,"model":{"path":"/fixture-library/dest/{folder.original.name}"},"ports":{"1":"text"}},
    {"id":"text","native":interchange.WRITE_TEXT,"model":{"file":"/fixture-library/dest/output.CSV","text":'{file.name};a"b'},"ports":{"1":"append"}},
    {"id":"append","native":interchange.WRITE_TEXT,"model":{"file":"/fixture-library/dest/output.CSV","text":"{file.original.size}"},"ports":{"1":"touch-existing"}},
    {"id":"touch-existing","native":interchange.TOUCH,"model":{"file_name":"/fixture-library/dest/output.CSV"},"ports":{"1":"touch-new"}},
    {"id":"touch-new","native":interchange.TOUCH,"model":{"file_name":"/fixture-library/dest/{file.name}.done"},"ports":{"1":"touch-folder"}},
    {"id":"touch-folder","native":interchange.TOUCH,"model":{"file_name":"/fixture-library/dest"},"ports":{"1":"check-current"}},
    {"id":"check-current","native":"file.exists","model":{},"ports":{"1":"check-csv","2":None}},
    {"id":"check-csv","native":"file.exists","model":{"file_name":"/fixture-library/dest/output.CSV"},"ports":{"1":"check-directory","2":None}},
    {"id":"check-directory","native":"file.exists","model":{"file_name":"/fixture-library/dest"},"ports":{"1":None,"2":"default-folder"}},
    {"id":"default-folder","native":interchange.FOLDER_EXISTS,"model":{},"ports":{"1":"mapped-folder","2":None}},
    {"id":"mapped-folder","native":interchange.FOLDER_EXISTS,"model":{"path":"/fixture-library/Album/{folder.original.name}"},"ports":{"1":"absent-folder","2":None}},
    {"id":"absent-folder","native":interchange.FOLDER_EXISTS,"model":{"path":"/fixture-library/missing"},"ports":{"1":None,"2":"links"}},
    {"id":"links","native":interchange.HARD_LINKS,"model":{"count":1},"ports":{"1":"link-limit","2":None}},
    {"id":"link-limit","native":interchange.HARD_LINKS,"model":{"count":2},"ports":{"1":None,"2":"dates"}},
    {"id":"dates","native":interchange.LOG,"model":{"message":"Original year {file.modified.year}"},"ports":{"1":"year"}},
    {"id":"year","native":interchange.LOG_CONTAINS,"model":{"text":"Original year 2001"},"ports":{"1":"numeric-year","2":None}},
    {"id":"numeric-year","condition":"Variable equals","variable":"file.modified.year","value":"2001","yes":"numeric-size","no":None},
    {"id":"numeric-size","condition":"Variable equals","variable":"file.original.size","value":"22","yes":"relative","no":None},
    {"id":"relative","condition":"Variable equals","variable":"file.original.relative_name",
     "value":"Album/Disc 1/track.txt","yes":"folder","no":None},
    {"id":"folder","condition":"Variable equals","variable":"folder.original.path",
     "value":str(nested.resolve()),"yes":"select","no":None},
    {"id":"select","native":interchange.SET_WORKING_FILE,"model":{"file":"/fixture-library/dest/output.CSV"},"ports":{"1":"selected-name"}},
    {"id":"selected-name","condition":"Variable equals","variable":"file.name","value":"output.CSV","yes":"selected-path","no":None},
    {"id":"selected-path","condition":"Variable equals","variable":"file.path","value":"/fixture-library/dest/output.CSV","yes":"selected-folder","no":None},
    {"id":"selected-folder","condition":"Variable equals","variable":"folder.path","value":"/fixture-library/dest","yes":"pattern","no":None},
    {"id":"pattern","native":interchange.PATTERN_MATCH,"model":{"pattern":r"(?<=dest/)output\.csv$"},"ports":{"1":"captured","2":None}},
    {"id":"captured","condition":"Variable equals","variable":"PatternMatch","value":"output.CSV","yes":"replace","no":None},
    {"id":"replace","native":interchange.PATTERN_REPLACE,"model":{"use_working_file_name":True,"replacements":[{"Key":"(out)put","Value":"$1-report"}]},"ports":{"1":"replaced-name","2":None}},
    {"id":"replaced-name","condition":"Variable equals","variable":"file.name","value":"out-report.CSV","yes":"encode","no":None},
    {"id":"encode","op":"Gzip compress","next":None}]}
  post('/flows',dict(name='Relative filename verification',steps=relative_flow))
  flow_id=next(f['id'] for f in json.loads(read('/api?reports=1'))['flows'] if f['name']=='Relative filename verification')
  post('/settings',dict(paused=False,runners=0))
  post('/libraries',dict(name='Nested remote fixture',path=str(watch),flow=flow_id,settle=0,interval=1))
  until=time.monotonic()+60
  while True:
   with sqlite3.connect(data/'queue.sqlite') as check:
    row=check.execute("SELECT job FROM job_sources WHERE relative=?",("Album/Disc 1/track.txt",)).fetchone()
   if row:break
   if time.monotonic()>until:raise RuntimeError("Nested library file was never queued")
   time.sleep(.1)
  remote_once()
  assert (watch/"dest"/"track.txt.done").read_bytes()==b""
  assert not (watch/"dest"/"output.CSV").exists()
  renamed_csv = watch/"dest"/"out-report.CSV"
  assert renamed_csv.read_bytes()==b'"track.txt","a""b"\n"22"\n'
  assert (watch/"dest"/"Disc 1").is_dir()
  assert gzip.decompress(read('/output/'+row[0]))==renamed_csv.read_bytes()
  post('/settings',dict(paused=False,runners=5))
  input=Path(t)/'thing.txt';input.write_bytes(b'local')
  subprocess.run([sys.executable,'batch.py','--server',base,'--flow','1','--output',t+'/out',str(input)],check=True)
  assert next(Path(t+'/out').glob('*/*')).read_bytes()==b'local'
 finally:process.terminate();process.wait()
 subprocess.run([sys.executable,'backup.py','backup',str(data),t+'/copy.zip'],check=True)
 subprocess.run([sys.executable,'backup.py','restore',t+'/copy.zip',t+'/restored'],check=True)
 assert (Path(t)/'restored'/k/'input').read_bytes()==b'hello'
 print('Remote and local processing, revisions, queue actions, metrics, backup and restore passed')
