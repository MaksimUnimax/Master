from pathlib import Path
import sys,os,subprocess,json,hashlib,time,fcntl
root=Path('/opt/podmasterye/work-control')
sys.path.insert(0,str(root/'code'))
from gate import canonical,save_new,require
from release_guard import tree_digest,hash_file,protect_tree,immutable,set_flag,ReleaseControl
live=Path('/srv/podmasterye-stage');unit='podmasterye-stage.service'
head='64c063b571ad196f7cefbe9f62a79bc61bee1849'
ctrl=root/'release-control'
base_unit=Path('/etc/systemd/system')/unit
dropdir=Path(str(base_unit)+'.d')
drop=dropdir/'00-workgate-admission.conf'
probe=Path('/run/systemd/system/podmasterye-workgate-probe.service')
body=('[Service]\n# CORE-WORK-01: reject unknown or modified release before application startup.\n'
      'ExecStartPre=+/usr/bin/python3 -E -s -B /opt/podmasterye/work-control/code/release_guard.py verify-live\n').encode()
probe_body=('[Unit]\nDescription=Workshop release admission probe (no application execution)\n'
 '[Service]\nType=oneshot\nDynamicUser=yes\nProtectSystem=strict\nProtectHome=yes\nNoNewPrivileges=yes\n'
 'ExecStartPre=+/usr/bin/python3 -E -s -B /opt/podmasterye/work-control/code/release_guard.py verify-live\nExecStart=/usr/bin/true\n').encode()
def run(*args):
 r=subprocess.run(args,capture_output=True,text=True,timeout=90)
 require(r.returncode==0,'Command failed: '+args[0]+' '+r.stderr[:1000]+' '+r.stdout[:500])
 return r.stdout
def pid(service):return run('systemctl','show',service,'-p','MainPID','--value').strip()
with (root/'execution.lock').open('a+b') as gate_lock,(root.parent/'shared-core-deploy.lock').open('a+b') as deploy_lock:
 for f in (gate_lock,deploy_lock):fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
 require(not ctrl.exists() and not drop.exists() and not probe.exists(),'Existing release control or probe; refusing overwrite')
 require((live/'RELEASE_COMMIT').read_text().strip()==head,'Live revision changed')
 service_pids={x:pid(x) for x in (unit,'harness-prod.service','octoport-harness-engine.service','octoport-harness-gateway.service')}
 require(service_pids[unit]!='0' and run('systemctl','is-active',unit).strip()=='active','Workshop is not active')
 manifest=json.loads((live/'release-manifest.json').read_text())
 for name,expected in manifest.items():
  p=live/name
  require(p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(live),'Invalid live manifest path')
  b=p.read_bytes();require(hashlib.sha1(b'blob '+str(len(b)).encode()+b'\0'+b).hexdigest()==expected,'Live manifest drift '+name)
 print('LEGACY_SOURCE_VERIFIED',len(manifest),'objects in existing Git manifest',flush=True)
 original=tree_digest(live)
 existing_flags={str(p):immutable(p) for p in [live,*live.rglob('*')]}
 deps=['/opt/harness-prod/runtime/attachments-06f257269dd3/venv','/opt/harness-prod/runtime/native-dialog-b667280/node_modules']
 pins={}
 started=time.monotonic()
 for raw in deps:
  resolved=Path(raw).resolve()
  pins[raw]={'resolved':str(resolved),**tree_digest(resolved,strict=False)}
 print('DEPENDENCIES_PINNED',sum(v['files'] for v in pins.values()),'files',round(time.monotonic()-started,2),'seconds',flush=True)
 ctrl.mkdir(mode=0o700)
 for d in ('admissions/'+head,'activations'):(ctrl/d).mkdir(parents=True,mode=0o700)
 (ctrl/'release.lock').touch(mode=0o600)
 legacy={'schema':'masterskaya-release-admission/1','kind':'legacy','head':head,'tree':original,'admitted_at':int(time.time())}
 legacy_path=ctrl/'admissions'/head/'receipt.json';save_new(legacy_path,canonical(legacy))
 units={str(p):hash_file(p) for p in [base_unit,*sorted(dropdir.glob('*.conf'))]}
 units[str(drop)]=hashlib.sha256(body).hexdigest()
 policy={'schema':'masterskaya-release-policy/1','live':str(live),'unit':unit,'state':'/var/lib/private/podmasterye-stage',
  'dependency_roots':deps,'dependency_pins':pins,'legacy_sha':head,'legacy_manifest_sha256':hash_file(legacy_path),'unit_config_pins':units}
 save_new(ctrl/'policy.json',canonical(policy))
 new_flags=[]
 try:
  n=protect_tree(live)
  require(tree_digest(live,flags=True)==original,'Source changed while protecting')
  print('LIVE_FILESYSTEM_PROTECTED',n,'new immutable flags',flush=True)
  # Verify actual root write admission without modifying bytes.
  try:fd=os.open(live/'RELEASE_COMMIT',os.O_WRONLY)
  except PermissionError:pass
  else:os.close(fd);raise RuntimeError('Unexpected write access to live release marker')
  drop.write_bytes(body);drop.chmod(0o644)
  probe.write_bytes(probe_body);probe.chmod(0o644)
  run('systemd-analyze','verify',str(base_unit),str(probe))
  run('systemctl','daemon-reload')
  begin=time.monotonic();result=ReleaseControl(root).verify_live()
  latency=round(time.monotonic()-begin,3)
  print('ACTUAL_LIVE_GATE',json.dumps(result),'seconds',latency,flush=True)
  run('systemctl','start',probe.stem+'.service')
  journal=run('journalctl','-u',probe.stem+'.service','-n','15','--no-pager','-o','cat')
  require('START_AUTHORIZED' in journal and head in journal,'No real systemd gate receipt')
  (root/'verification/systemd-probe.log').write_text(journal)
  run('systemctl','reset-failed',probe.stem+'.service') if run('systemctl','show',probe.stem+'.service','-p','ActiveState','--value').strip()=='failed' else None
  probe.unlink();run('systemctl','daemon-reload')
  actual=run('systemctl','show',unit,'-p','ExecStartPre','--value')
  require(str(root/'code/release_guard.py') in actual and 'verify-live' in actual,'Production service does not contain gate')
  require({x:pid(x) for x in service_pids}==service_pids,'Existing services unexpectedly restarted')
  require(run('systemctl','is-active',unit).strip()=='active','Workshop not active')
  # Prevent ordinary accidental edits to the guard, its pinned inputs, and
  # all known unit files. This does not remove owner root emergency access.
  control_paths=[root/'trust-policy.json',root/'production-base-path.txt',root/'workgate',root/'trustctl',root/'releasectl',
     ctrl/'policy.json',legacy_path,ctrl/'admissions'/head,root/'code/gate.py',root/'code/catalog.py',root/'code/trust.py',root/'code/release_guard.py',
     *[Path(p) for p in units],dropdir]
  for p in control_paths:
   if not immutable(p):set_flag(p,True);new_flags.append(p)
  report={'schema':'masterskaya-release-control-install/1','live_sha':head,'live_kind':'legacy_not_accepted','tree':original,
    'existing_manifest_entries':len(manifest),'source_objects_immutable':original['objects'],'new_immutable_flags':n,
    'shared_dependency_files_pinned':sum(v['files'] for v in pins.values()),'startup_check_seconds':latency,
    'systemd_probe':'PASS','production_execstartpre':'CONNECTED','existing_service_pids_unchanged':True,
    'production_source_content_changed':False,'production_data_changed_by_installer':False,'production_restarted':False,
    'owner_keys_enrolled':0,'reviewer_keys_enrolled':0,'live_runner_keys_enrolled':0,
    'limitations':['Root can explicitly remove immutable flags or replace systemd configuration; no absolute separation from root.',
    'Shared dependencies are verified at startup, not modified or sealed during other products runtime.',
    'Live source activation not performed; activation tested only on disposable fixtures.']}
  (root/'verification/RELEASE_CONTROL_INSTALL.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
  print('RELEASE_CONTROL_INSTALLED',json.dumps(report,ensure_ascii=False),flush=True)
 except BaseException:
  for p in reversed(new_flags):
   if p.exists() and immutable(p):set_flag(p,False)
  if probe.exists():probe.unlink()
  if drop.exists():drop.unlink()
  subprocess.run(['systemctl','daemon-reload'],capture_output=True)
  for name,flag in existing_flags.items():
   p=Path(name)
   if p.exists() and immutable(p)!=flag:set_flag(p,flag)
  print('INSTALL_FAILED: prior source flags and unit restored; existing application not restarted',flush=True)
  raise
