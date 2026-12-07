#!/usr/bin/env python3
"""Fail-closed work gate. Standard library; no product, wallet or provider calls.

Run the gate outside the candidate tree. It never deploys. Trust boundary:
the pinned catalogue, work root, runner and reviewer keys must not be controlled
by the candidate. It checks evidence integrity and coverage, not semantic truth.
"""
import argparse
import csv
import hashlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET

from catalog import catalogue, expanded, impact_floor, read_sources, PINS, METHODS, sha

class Reject(Exception): pass
def require(condition, message):
    if not condition: raise Reject(message)
def pairs(items):
    d={}
    for k,v in items:
        require(k not in d,"Duplicate JSON key: "+k);d[k]=v
    return d
def decode(b):
    return json.loads(b,object_pairs_hook=pairs,parse_constant=lambda x:(_ for _ in ()).throw(Reject("Non-finite JSON")))
def canonical(d):
    return (json.dumps(d,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False)+"\n").encode()
def load(p): return decode(Path(p).read_bytes())
def digest(p): return sha(Path(p).read_bytes())
def save_new(p,data):
    p=Path(p)
    with p.open("xb") as f:
        f.write(data);f.flush();os.fsync(f.fileno())
    p.chmod(0o400)
def exact_keys(d, required, optional=()):
    require(type(d) is dict and set(required)<=set(d) and set(d)<=set(required)|set(optional),"Invalid/missing fields: "+str(sorted(set(d) if isinstance(d,dict) else [])))
def key(s):
    require(isinstance(s,str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}",s) is not None and s not in (".",".."),"Invalid identifier")
    return s
def ishash(s):return isinstance(s,str) and re.fullmatch(r"[0-9a-f]{64}",s) is not None
def iscommit(s):return isinstance(s,str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}",s) is not None
def nonempty(s):return isinstance(s,str) and bool(s.strip())
def file_under(root,relative):
    require(isinstance(relative,str) and relative and not Path(relative).is_absolute(),"Invalid relative path")
    p=root
    for part in Path(relative).parts:
        require(part not in ("..",".",""),"Traversal in evidence path")
        p=p/part
        require(not p.is_symlink(),"Symlink rejected: "+relative)
    require(p.is_file(),"Missing evidence: "+relative)
    require(p.resolve().is_relative_to(root.resolve()),"Evidence escapes root")
    return p
def git(repo,*args):
    r=subprocess.run(["git","-c","core.fsmonitor=false","-c","core.hooksPath=/dev/null","-C",str(repo),*args],capture_output=True,check=False,timeout=60,
        env={"PATH":"/usr/local/bin:/usr/bin:/bin","HOME":"/nonexistent","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null","LC_ALL":"C"})
    require(r.returncode==0,"Git failed: "+" ".join(args)+" "+r.stderr.decode(errors="replace")[:300])
    return r.stdout
def state(repo):
    repo=Path(repo).resolve()
    require(repo.is_dir() and not any(repo.is_relative_to(Path(p)) for p in ("/srv","/var/lib/private","/etc")),"Use an isolated Git candidate, not production")
    require(Path(git(repo,"rev-parse","--show-toplevel").decode().strip()).resolve()==repo,"Use repository root")
    require(not git(repo,"status","--porcelain=v1","--untracked-files=all"),"Dirty candidate")
    head=git(repo,"rev-parse","HEAD").decode().strip()
    require(iscommit(head),"Invalid commit")
    return repo,head
def git_ancestor(repo,base,head):
    require(iscommit(base) and iscommit(head),"Invalid revisions")
    require(git(repo,"merge-base",base,head).decode().strip()==base,"Candidate does not descend from frozen base")
def diff_paths(repo,base,head):
    return [x.decode("utf-8") for x in git(repo,"diff","--no-renames","--name-only","-z",base,head).split(b"\0") if x]
def parse_junit(b):
    require(0<len(b)<=32*1024*1024 and b"<!DOCTYPE" not in b.upper() and b"<!ENTITY" not in b.upper(),"Invalid XML")
    try: root=ET.fromstring(b)
    except ET.ParseError as e: raise Reject("Invalid JUnit XML: "+str(e)) from e
    require(root.tag in {"testsuite","testsuites"},"Not JUnit")
    out={}
    for n in root.iter("testcase"):
        c=n.get("classname",""); name=n.get("name","")
        require(nonempty(c) and nonempty(name),"Unnamed testcase")
        ident=c+"::"+name
        require(ident not in out,"Duplicate testcase: "+ident)
        tags={x.tag for x in n}
        status="skip" if tags&{"skipped","xfail","xpass"} else "error" if "error" in tags else "fail" if "failure" in tags else "pass"
        require(not tags&{"unexpected-success","expected-failure"},"Unexpected test outcome")
        out[ident]=status
    require(out,"Empty test report")
    # A suite may carry setup failures not represented by individual testcases.
    for n in root.iter("testsuite"):
        if "tests" in n.attrib:
            require(n.attrib["tests"].isdigit() and int(n.attrib["tests"])==sum(1 for _ in n.iter("testcase")),"JUnit test count mismatch")
        for attr in ("errors","failures","skipped","disabled"):
            if attr in n.attrib:
                try: declared=int(n.attrib[attr])
                except ValueError: raise Reject("Invalid suite counters")
                actual=sum(1 for t in n.iter("testcase") if t.find({"errors":"error","failures":"failure","skipped":"skipped","disabled":"skipped"}[attr]) is not None)
                require(declared==actual,"JUnit suite counter mismatch: "+attr)
    return out

def evidence_modes(method):
    return method in {"review","live_model","live_provider"}

class Gate:
    def __init__(self, root):
        self.root=Path(root).resolve()
        self.contracts=self.root/"contracts"
        self.tasks=self.root/"runs"
        self.keys=self.root/"trusted-keys"
        self.tasks.mkdir(parents=True,exist_ok=True,mode=0o700)
    def catalogue(self, profiles): return catalogue(self.contracts,profiles)
    def code_hash(self):
        here=Path(__file__).resolve().parent
        return sha(canonical({n:digest(here/n) for n in ("gate.py","catalog.py","trust.py","release_guard.py")}))
    def plan(self,plan,source_text,requirements,extra=None):
        exact_keys(plan,["task_id","profiles","task_requirements","checks","work_kind"],["sources","defects"])
        require(plan["work_kind"] in {"feature","fix","optimization","documents","audit"},"Invalid work kind")
        key(plan["task_id"])
        require(type(plan["profiles"]) is list,"profiles must be list")
        require(type(plan["task_requirements"]) is list and plan["task_requirements"],"No task-specific requirements")
        texts={"brief":source_text,**(extra or {})}
        covered={k:set() for k in texts}
        for item in plan["task_requirements"]:
            exact_keys(item,["id","first_line","last_line","expected","methods"],["source"])
            source=item.get("source","brief")
            require(source in texts,"Unknown task source")
            lines=texts[source].splitlines()
            ident=key(item["id"])
            require(ident.startswith("TASK-") and ident not in requirements,"Invalid/duplicate task criterion")
            a,b=item["first_line"],item["last_line"]
            require(type(a) is int and type(b) is int and 1<=a<=b<=len(lines),"Invalid source span")
            require(nonempty(item["expected"]),"Missing independent expected result")
            methods=item["methods"]
            require(type(methods) is list and methods and set(methods)<=METHODS and len(set(methods))==len(methods),"Missing/invalid required method")
            quote="\n".join(lines[a-1:b])
            require(quote.strip(),"Empty source span")
            covered[source].update(range(a,b+1))
            requirements[ident]={"id":ident,"expected":item["expected"],"source":source+":"+str(a)+"-"+str(b),"quote":quote,"methods":methods,"parent":None}
        missing={k:[i for i,line in enumerate(t.splitlines(),1) if line.strip() and i not in covered[k]] for k,t in texts.items()}
        missing={k:v for k,v in missing.items() if v}
        require(not missing,"Unmapped original task lines: "+str(missing))
        require(type(plan["checks"]) is list and plan["checks"],"No planned checks")
        checks={}
        coverage={i:set() for i in requirements}
        negative_pairs=[]
        candidate_cases=set()
        for check in plan["checks"]:
            exact_keys(check,["id","method","phase","argv","timeout","cases","artifacts"],["control"])
            ident=key(check["id"]);method=check["method"];phase=check["phase"]
            require(ident not in checks,"Duplicate check ID")
            require(method in METHODS and phase in {"base","candidate","mutation"},"Bad method/phase")
            require(not evidence_modes(method) or phase=="candidate","External evidence must target candidate")
            require((phase=="mutation")==(method=="mutation"),"Mutation must have mutation phase")
            require(type(check["argv"]) is list and all(nonempty(x) and "\0" not in x for x in check["argv"]),"Bad argv")
            require(bool(check["argv"]) or evidence_modes(method),"No command")
            require(type(check["timeout"]) is int and 1<=check["timeout"]<=86400,"Bad timeout")
            artifacts=check["artifacts"]
            require(type(artifacts) is dict and artifacts,"No planned evidence artifacts")
            require(len(set(artifacts.values()))==len(artifacts),"Duplicate artifact paths")
            for role,p in artifacts.items():
                key(role)
                require(role not in {"stdout","junit","receipt","signature","authorization"},"Reserved evidence role")
                require(isinstance(p,str) and p and not Path(p).is_absolute() and ".." not in Path(p).parts and p not in {"junit.xml","stdout.log","receipt.json","signature.bin","authorization.json","authorization.sig"},"Bad evidence path")
            if method=="review":require("review" in artifacts,"Independent review artifact required")
            if method in {"live_model","live_provider"}:require({"wire","finance","result"}<=set(artifacts),"Live wire/finance/result required")
            if method=="e2e":require({"input","output","state"}<=set(artifacts),"E2E input/output/state required")
            if method=="performance":require("metrics" in artifacts,"Performance measurements required")
            if method=="negative":require("state" in artifacts,"Negative tests must preserve evidence of actual state")
            names=set()
            require(type(check["cases"]) is list and check["cases"],"Empty check cases")
            for c in check["cases"]:
                exact_keys(c,["name","requirement","expect"])
                require(nonempty(c["name"]) and "::" in c["name"] and c["name"] not in names,"Duplicate/invalid test name")
                names.add(c["name"])
                if phase=="candidate":
                    require(c["name"] not in candidate_cases,"One candidate assertion cannot substitute multiple requirements")
                    candidate_cases.add(c["name"])
                req=c["requirement"]
                require(req in requirements,"Unknown criterion: "+str(req))
                want="pass" if phase=="candidate" else "fail"
                require(c["expect"]==want,"Wrong expected status for phase")
                if phase=="candidate" or phase=="mutation":coverage[req].add(method)
            if phase!="candidate":
                require("control" in check,"Negative proof must have candidate control")
                negative_pairs.append(check)
            checks[ident]=check
        for c in negative_pairs:
            control=checks.get(c["control"])
            require(control and control["phase"]=="candidate" and control["argv"]==c["argv"],"Negative proof control command mismatch")
            require({(x["name"],x["requirement"]) for x in c["cases"]}=={(x["name"],x["requirement"]) for x in control["cases"]},"Negative proof test identities mismatch")
        defects=plan.get("defects",[])
        require(type(defects) is list and len(set(defects))==len(defects) and all(x.startswith("TASK-") and x in requirements for x in defects),"Invalid defect requirements")
        if plan["work_kind"]=="fix":
            require(defects,"Fix must identify original defects")
            reproduced={case["requirement"] for c in checks.values() if c["phase"]=="base" for case in c["cases"]}
            require(set(defects)<=reproduced,"Fix lacks reproducible baseline failure for "+str(sorted(set(defects)-reproduced)))
        gaps={i:sorted(set(r["methods"])-coverage[i]) for i,r in requirements.items() if set(r["methods"])-coverage[i]}
        require(not gaps,"Uncovered mandatory requirements/methods ("+str(len(gaps))+"): "+json.dumps(gaps,ensure_ascii=False))
        return requirements
    def active(self):
        p=self.root/"active.json"
        return load(p) if p.exists() else None
    def require_active(self,task,seal):
        require(self.active()=={"task":task,"lock_sha256":seal},"Not the active work contract")
    def write_active(self,task,seal,previous=None):
        require(self.active()==previous,"Active contract changed")
        tmp=self.root/("active."+uuid.uuid4().hex+".tmp")
        save_new(tmp,canonical({"task":task,"lock_sha256":seal}))
        os.replace(tmp,self.root/"active.json")
    def extra_sources(self,plan,dest=None):
        entries=plan.get("sources",[])
        require(type(entries) is list,"Invalid additional sources")
        result={}
        for item in entries:
            exact_keys(item,["id","path","sha256"])
            ident=key(item["id"])
            require(ident!="brief" and ident not in result and ishash(item["sha256"]),"Invalid/duplicate source ID")
            p=Path(item["path"]) if dest is None else file_under(dest,"source-"+ident+".txt")
            b=p.read_bytes()
            require(0<len(b)<=16*1024*1024 and sha(b)==item["sha256"],"Additional source digest mismatch: "+ident)
            b.decode("utf-8-sig")
            result[ident]=b
        return result
    def freeze(self,plan,brief,repo,parent=None):
        read_sources(self.contracts)
        repo,head=state(repo)
        source=Path(brief).read_bytes()
        require(0<len(source)<=8*1024*1024,"Invalid original task")
        text=source.decode("utf-8-sig")
        dest=self.tasks/key(plan["task_id"])
        require(not dest.exists(),"Task already frozen; cannot replace baseline")
        previous=self.active()
        parent_record=None
        source_ids=[x["id"] for x in plan.get("sources",[])]
        require(len(source_ids)==len(set(source_ids)),"Duplicate source IDs")
        if parent:
            require(previous==parent,"Only the active contract may be extended")
            parent_dest,parent_record=self.locked(parent["task"],parent["lock_sha256"])
            require(sha(source)==parent_record["brief_sha256"],"Extension changed original task")
            base=parent_record["base"];git_ancestor(repo,base,head)
            extras=self.extra_sources(parent_record["task"],parent_dest)
            # Existing source paths are merely provenance; bytes come from
            # the immutable snapshot, not a mutable original attachment.
            for item in plan.get("sources",[]):
                ident=item["id"]
                if ident in extras:
                    require(sha(extras[ident])==item["sha256"],"Extension changed source")
                else:
                    extras.update(self.extra_sources({"sources":[item]}))
            require(set(extras)=={x["id"] for x in plan.get("sources",[])},"Extension removed source")
        else:
            require(previous is None,"Another work contract is active; extend or close it first")
            base=head;extras=self.extra_sources(plan)
            marker=self.root/"production-base-path.txt"
            if marker.is_file() and set(plan["profiles"])-{"documents","audit"}:
                actual=Path(marker.read_text().strip()).read_text().strip()
                require(iscommit(actual) and base==actual,"Initial product task must freeze the verified live baseline, or extend its existing contract")
        req=self.plan(plan,text,self.catalogue(plan["profiles"]),{k:v.decode("utf-8-sig") for k,v in extras.items()})
        if parent_record:
            old=parent_record["requirements"]
            require(plan["work_kind"]==parent_record["task"]["work_kind"] and set(parent_record["task"].get("defects",[]))<=set(plan.get("defects",[])),"Extension removed original defect obligations")
            require(all(req.get(k)==v for k,v in old.items()),"Extension removed or weakened original requirement")
            new_checks={c["id"]:c for c in plan["checks"]}
            require(all(new_checks.get(c["id"])==c for c in parent_record["task"]["checks"]),"Extension removed or weakened original test")
        record={"schema":"core-work-lock/1","task":plan,"base":base,"brief_sha256":sha(source),"catalogue_pins":PINS,
                "code_sha256":self.code_hash(),"requirements":req,"created_at":int(time.time()),"parent":parent}
        body=canonical(record);seal=sha(body)
        dest.mkdir(mode=0o700)
        try:
            save_new(dest/"brief.txt",source);save_new(dest/"lock.json",body)
            for ident,b in extras.items():save_new(dest/("source-"+ident+".txt"),b)
            (dest/"evidence").mkdir(mode=0o700)
            self.write_active(plan["task_id"],seal,previous)
        except BaseException:
            shutil.rmtree(dest);raise
        return {"task_id":plan["task_id"],"lock_sha256":seal,"base_sha":base,"mandatory":len(req),"status":"NOT_RUN","parent":parent}
    def locked(self,task,seal):
        require(ishash(seal),"Supply the original frozen lock SHA-256")
        dest=self.tasks/key(task)
        require(dest.is_dir() and not dest.is_symlink(),"Unknown task")
        p=file_under(dest,"lock.json"); raw=p.read_bytes()
        require(sha(raw)==seal,"Frozen contract changed")
        d=decode(raw)
        require(d.get("schema")=="core-work-lock/1" and d["task"]["task_id"]==task,"Wrong frozen task")
        require(d["catalogue_pins"]==PINS and d["code_sha256"]==self.code_hash(),"Trusted gate or catalogue version changed")
        brief=file_under(dest,"brief.txt").read_bytes()
        require(sha(brief)==d["brief_sha256"],"Original task changed")
        extras=self.extra_sources(d["task"],dest)
        rebuilt=self.plan(d["task"],brief.decode("utf-8-sig"),self.catalogue(d["task"]["profiles"]),{k:v.decode("utf-8-sig") for k,v in extras.items()})
        require(rebuilt==d["requirements"],"Contract no longer matches source catalogue")
        return dest,d
    def candidate(self,lock,repo,phase="candidate",target=None):
        repo,head=state(repo);base=lock["base"]
        git_ancestor(repo,base,head)
        if phase=="base": require(head==base,"Baseline check must run on original revision")
        else:
            changes=diff_paths(repo,base,head)
            require(impact_floor(changes)<=expanded(lock["task"]["profiles"]),"Changed paths exceed frozen scope; freeze applicable full scope before implementation")
            if phase=="mutation":
                require(iscommit(target) and target!=head,"Mutation must have distinct target candidate")
                git_ancestor(repo,target,head)
                modified=diff_paths(repo,target,head)
                require(modified and all(not (p.startswith(("tests/","tools/","docs/")) or "/tests/" in p or "/test_" in p or p.endswith((".test.js",".test.mjs"))) for p in modified),"Mutation may not edit the tests or gate")
        return repo,head
    def check_spec(self,lock,ident):
        checks={c["id"]:c for c in lock["task"]["checks"]}
        require(ident in checks,"Check not in frozen plan")
        return checks[ident]
    def verify_cases(self,check,b,rc):
        actual=parse_junit(b)
        expected={c["name"]:c["expect"] for c in check["cases"]}
        require(actual==expected,"Actual test cases/outcomes differ from plan: "+json.dumps({"expected":expected,"actual":actual},ensure_ascii=False))
        require(type(rc) is int and ((rc==0) if check["phase"]=="candidate" else (rc!=0 and rc>0)),"Wrong process exit status")
        return actual
    def package(self,dest,check,source,receipt):
        require(source.is_dir(),"Evidence directory missing")
        run_id=uuid.uuid4().hex
        run_dir=dest/"evidence"/run_id
        run_dir.mkdir(mode=0o700)
        try:
            names={"junit":"junit.xml","stdout":"stdout.log",**check["artifacts"]}
            require(len(names)==len(check["artifacts"])+2,"Reserved evidence role")
            hashes={}
            for role,p in names.items():
                f=file_under(source,p);b=f.read_bytes()
                require(len(b)>0,"Empty evidence: "+p)
                require(len(b)<=128*1024*1024,"Evidence too large: "+p)
                safe=role+".data"
                save_new(run_dir/safe,b);hashes[role]={"path":safe,"sha256":sha(b),"bytes":len(b)}
            receipt["files"]=hashes
            receipt["run_id"]=run_id
            return run_dir,receipt
        except BaseException:
            shutil.rmtree(run_dir);raise
    def run(self,task,seal,repo,ident,target=None):
        self.require_active(task,seal)
        dest,lock=self.locked(task,seal);check=self.check_spec(lock,ident)
        require(check["method"] not in {"live_model","live_provider"},"Live checks require actual external evidence; offline runner cannot claim them")
        require(check["argv"],"Run the planned review command or import actual review evidence")
        repo,head=self.candidate(lock,repo,check["phase"],target)
        require(os.geteuid()==0 and all(shutil.which(x) for x in ("unshare","ip","setpriv")),"Isolated offline runner unavailable; no unsafe fallback")
        start=int(time.time())
        with tempfile.TemporaryDirectory(prefix="workgate-") as t:
            tmp=Path(t);tmp.chmod(0o755)
            source=tmp/"source";source.mkdir(mode=0o755)
            # Use exactly the committed candidate, not current mutable files.
            # No private runtime data, git config, or credentials are copied.
            with tempfile.TemporaryFile() as archive:
                p=subprocess.run(["git","-C",str(repo),"archive","--format=tar",head],stdout=archive,stderr=subprocess.PIPE,timeout=120)
                require(p.returncode==0,"Cannot archive exact candidate")
                archive.seek(0)
                with tarfile.open(fileobj=archive) as tar:
                    tar.extractall(source,filter="data")
            expected={}
            for record in git(repo,"ls-tree","-r","-z",head).split(b"\0"):
                if not record:continue
                meta,name=record.split(b"\t",1);mode,typ,oid=meta.decode().split()
                require(typ=="blob","Submodule/non-blob requires a reviewed snapshot contract")
                expected[name.decode("utf-8")]=(mode,oid)
            actual={str(p.relative_to(source)):p for p in source.rglob("*") if p.is_symlink() or p.is_file()}
            require(set(actual)==set(expected),"Git archive omitted or added tracked paths")
            algorithm=git(repo,"rev-parse","--show-object-format").decode().strip()
            for name,p in actual.items():
                mode,oid=expected[name]
                body=os.readlink(p).encode() if p.is_symlink() else p.read_bytes()
                require(p.is_symlink()==(mode=="120000") and hashlib.new(algorithm,b"blob "+str(len(body)).encode()+b"\0"+body).hexdigest()==oid,"Archive content differs from committed blob: "+name)
            for p in sorted(source.rglob("*"),key=lambda p:len(p.parts),reverse=True):
                if not p.is_symlink(): p.chmod(0o555 if p.is_dir() or p.stat().st_mode&0o111 else 0o444)
            source.chmod(0o555)
            out=tmp/"out";out.mkdir(mode=0o700);os.chown(out,65534,65534)
            home=tmp/"home";home.mkdir(mode=0o700);os.chown(home,65534,65534)
            env={"PATH":"/usr/local/bin:/usr/bin:/bin:/usr/sbin","HOME":str(home),"TMPDIR":str(home),"LANG":"C.UTF-8","PYTHONDONTWRITEBYTECODE":"1",
                 "WORKGATE_REPORT":str(out/"junit.xml"),"WORKGATE_ARTIFACTS":str(out),"WORKGATE_CANDIDATE_SHA":head}
            argv=[x.replace("{report}",env["WORKGATE_REPORT"]).replace("{artifacts}",str(out)) for x in check["argv"]]
            # Fixed shell only for loopback setup; argv are not interpolated into shell source.
            wrapper=["unshare","--net","--pid","--mount-proc","--fork","--kill-child","/bin/sh","-c",'ulimit -f 262144; ip link set lo up && exec setpriv --reuid=65534 --regid=65534 --clear-groups --no-new-privs "$@"',"workgate",*argv]
            log=tmp/"runner.log"
            with log.open("wb") as f:
                proc=subprocess.Popen(wrapper,cwd=source,env=env,stdout=f,stderr=subprocess.STDOUT,start_new_session=True)
                try:rc=proc.wait(timeout=check["timeout"])
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid,signal.SIGKILL);proc.wait()
                    rc=-124
            # Do not accept a candidate changed while running, even if tests passed.
            require(state(repo)[1]==head,"Candidate changed during execution")
            # Always preserve failed/missing reports as evidence; they cannot pass.
            rdir=dest/"evidence"/uuid.uuid4().hex;rdir.mkdir(mode=0o700)
            b=log.read_bytes() or b"(no stdout)\n"
            save_new(rdir/"stdout.data",b)
            hashes={"stdout":{"path":"stdout.data","sha256":sha(b),"bytes":len(b)}}
            problems=[]
            names={"junit":"junit.xml",**check["artifacts"]}
            for role,rel in names.items():
                try:
                    p=file_under(out,rel);data=p.read_bytes()
                    require(0<len(data)<=128*1024*1024,"Invalid evidence length")
                    name=role+".data";save_new(rdir/name,data);hashes[role]={"path":name,"sha256":sha(data),"bytes":len(data)}
                except (Reject,OSError) as e:problems.append(str(e))
            try:
                if not problems:self.verify_cases(check,(rdir/"junit.data").read_bytes(),rc)
            except Reject as e:problems.append(str(e))
            receipt={"schema":"core-work-run/1","lock_sha256":seal,"check_id":ident,"head":head,"target":target,"phase":check["phase"],"method":check["method"],
                     "check_sha256":sha(canonical(check)),"started":start,"finished":int(time.time()),"returncode":rc,"files":hashes,"run_id":rdir.name,
                     "runner":"offline-netns-nobody","problems":problems}
            save_new(rdir/"receipt.json",canonical(receipt))
            return {"run_id":rdir.name,"check":ident,"status":"PASS" if not problems else "FAIL","problems":problems,"head":head}
    def trust_status(self):
        if (self.root/"trust-policy.json").exists():
            from trust import TrustStore
            return {k:v["status"]=="ENROLLED" for k,v in TrustStore(self.root).status()["roles"].items()}
        require(not (self.root/"production-base-path.txt").exists(),"Production trust policy missing")
        return {k:(self.keys/(k+".pem")).is_file() for k in ("owner","reviewer","live-runner")}
    def signature(self,kind,body,sig):
        if (self.root/"trust-policy.json").exists():
            from trust import TrustStore
            TrustStore(self.root).verify(kind,body,sig)
            return
        require(not (self.root/"production-base-path.txt").exists(),"Production trust policy missing")
        pub=self.keys/(kind+".pem")
        require(pub.is_file() and not pub.is_symlink(),"No trusted "+kind+" public key configured")
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);(p/"body").write_bytes(body);(p/"sig").write_bytes(sig)
            r=subprocess.run(["openssl","dgst","-sha256","-verify",str(pub),"-signature",str(p/"sig"),str(p/"body")],capture_output=True,timeout=10)
            require(r.returncode==0,"Invalid "+kind+" signature")
    def owner_authorization(self,body,sig=None,at=None):
        """Ordinary owner instruction recorded by the authorized operator.
        This is an audit record, not cryptographic authentication of the chat.
        A supplied signature is still verified; never silently downgrade it.
        """
        a=decode(body)
        require(type(a) is dict,"Invalid owner authorization")
        if sig is not None:
            self.signature("owner",body,sig)
            return a
        c=a.get("owner_approval")
        exact_keys(c,["source","message_ref","text","recorded_at"])
        require(c["source"]=="owner-chat" and nonempty(c["message_ref"]) and nonempty(c["text"])
            and type(c["recorded_at"]) is int and 0<c["recorded_at"]<=(int(time.time()) if at is None else at),
            "Explicit owner instruction must be recorded; preparation is not approval")
        return a
    def check_live_authorization(self,seal,check,head,body,sig,started,finished):
        a=self.owner_authorization(body,sig,at=started)
        exact_keys(a,["purpose","lock_sha256","check_id","head","expires","budget","provider"],["owner_approval"])
        require(a["purpose"]=="live_test" and a["lock_sha256"]==seal and a["check_id"]==check["id"] and a["head"]==head
                and type(a["expires"]) is int and started<=finished<=a["expires"] and nonempty(a["budget"]) and nonempty(a["provider"]),
                "Live test not authorized for this exact candidate/check/budget")
        return a
    def live_check(self,task,seal,repo,ident,approval,sig):
        self.require_active(task,seal)
        _,lock=self.locked(task,seal);check=self.check_spec(lock,ident)
        require(check["method"] in {"live_model","live_provider"},"Not a live check")
        _,head=self.candidate(lock,repo)
        now=int(time.time())
        body=Path(approval).read_bytes()
        a=self.check_live_authorization(seal,check,head,body,Path(sig).read_bytes() if sig else None,now,now)
        if not sig:
            directory=self.tasks/task/"live-approvals";directory.mkdir(mode=0o700,exist_ok=True)
            path=directory/(sha(body)+".json")
            if not path.exists():save_new(path,canonical({"approval_sha256":sha(body),"admitted_at":now}))
        return {"decision":"LIVE_AUTHORIZED","head":head,"check":ident,"budget":a["budget"],"provider":a["provider"],"expires":a["expires"],"authorization":"signature" if sig else "owner-chat-record"}
    def recorded_live_authorization(self,task,body,started):
        p=self.tasks/task/"live-approvals"/(sha(body)+".json")
        require(p.is_file() and not p.is_symlink(),"No pre-execution owner approval recorded for this live check")
        r=load(p)
        require(r.get("approval_sha256")==sha(body) and type(r.get("admitted_at")) is int and r["admitted_at"]<=started,"Live approval was not recorded before execution")
    def import_external(self,task,seal,repo,ident,directory):
        self.require_active(task,seal)
        dest,lock=self.locked(task,seal);check=self.check_spec(lock,ident)
        require(evidence_modes(check["method"]),"External claims cannot replace automated checks")
        repo,head=self.candidate(lock,repo)
        src=Path(directory).resolve()
        raw=file_under(src,"attestation.json").read_bytes()
        sig=file_under(src,"signature.bin").read_bytes() if (src/"signature.bin").exists() else None
        att=decode(raw)
        if sig is not None:
            self.signature("reviewer" if check["method"]=="review" else "live-runner",raw,sig)
        else:
            require(att.get("origin")==("operator-review" if check["method"]=="review" else "actual-live-run"),"Missing actual evidence provenance; fixtures are not live evidence")
        exact_keys(att,["schema","task","lock_sha256","check_id","head","method","check_sha256","started","finished","returncode","files","reviewer"],["authorization_sha256","origin"])
        require(att["schema"]=="core-work-external/1" and att["task"]==task and att["lock_sha256"]==seal and att["check_id"]==ident and att["head"]==head and att["method"]==check["method"] and att["check_sha256"]==sha(canonical(check)),"External attestation binding mismatch")
        require(nonempty(att["reviewer"]) and type(att["started"]) is int and type(att["finished"]) is int and lock["created_at"]<=att["started"]<=att["finished"]<=int(time.time())+60,"External timestamp/identity mismatch")
        names={"junit":"junit.xml","stdout":"stdout.log",**check["artifacts"]}
        require(att["files"]=={role: digest(file_under(src,p)) for role,p in names.items()},"External artifact digest mismatch")
        self.verify_cases(check,file_under(src,"junit.xml").read_bytes(),att["returncode"])
        auth=None;authsig=None
        if check["method"]!="review":
            auth=file_under(src,"authorization.json").read_bytes()
            authsig=file_under(src,"authorization.sig").read_bytes() if (src/"authorization.sig").exists() else None
            self.check_live_authorization(seal,check,head,auth,authsig,att["started"],att["finished"])
            if authsig is None:self.recorded_live_authorization(task,auth,att["started"])
            require(att.get("authorization_sha256")==sha(auth),"Live authorization hash mismatch")
        receipt={"schema":"core-work-run/1","lock_sha256":seal,"check_id":ident,"head":head,"target":None,"phase":"candidate","method":check["method"],
                 "check_sha256":sha(canonical(check)),"started":att["started"],"finished":att["finished"],"returncode":att["returncode"],"runner":"signed-external" if sig is not None else "operator-recorded-external","problems":[],"attestation_sha256":sha(raw)}
        rdir,receipt=self.package(dest,check,src,receipt)
        save_new(rdir/"attestation.json",raw)
        if sig is not None:save_new(rdir/"signature.bin",sig)
        if auth is not None:save_new(rdir/"authorization.json",auth)
        if authsig is not None:save_new(rdir/"authorization.sig",authsig)
        save_new(rdir/"receipt.json",canonical(receipt))
        return {"run_id":rdir.name,"status":"PASS","head":head,"check":ident}
    def validate_receipt(self,rdir,check,lock,seal,head,repo):
        r=load(file_under(rdir,"receipt.json"))
        require(r.get("schema")=="core-work-run/1" and r["run_id"]==rdir.name and r["lock_sha256"]==seal and r["check_id"]==check["id"] and r["check_sha256"]==sha(canonical(check)) and r["method"]==check["method"] and r["phase"]==check["phase"],"Receipt not bound to plan")
        require(lock["created_at"]<=r["started"]<=r["finished"]<=int(time.time())+60,"Receipt time mismatch")
        phase=check["phase"]
        require((r["head"]==head if phase=="candidate" else r["head"]==lock["base"] if phase=="base" else r["target"]==head and r["head"]!=head),"Receipt for wrong revision")
        if phase=="mutation":
            git_ancestor(repo,head,r["head"])
            modified=diff_paths(repo,head,r["head"])
            require(modified and all(not (p.startswith(("tests/","tools/","docs/")) or "/tests/" in p or "/test_" in p or p.endswith((".test.js",".test.mjs"))) for p in modified),"Invalid mutation diff")
        require(not r["problems"],"Recorded failed check")
        require(set(r["files"])=={"junit","stdout",*check["artifacts"]},"Incomplete evidence roles")
        for role,v in r["files"].items():
            require(v["path"]==role+".data","Unexpected evidence path")
            p=file_under(rdir,v["path"]);b=p.read_bytes()
            require(len(b)==v["bytes"] and len(b)>0 and sha(b)==v["sha256"],"Evidence changed")
        self.verify_cases(check,(rdir/"junit.data").read_bytes(),r["returncode"])
        if r["runner"] in {"signed-external","operator-recorded-external"}:
            require(evidence_modes(check["method"]),"Imported evidence cannot replace an executable check")
            raw=file_under(rdir,"attestation.json").read_bytes();att=decode(raw)
            require(sha(raw)==r["attestation_sha256"],"External attestation changed")
            if r["runner"]=="signed-external":
                self.signature("reviewer" if check["method"]=="review" else "live-runner",raw,file_under(rdir,"signature.bin").read_bytes())
            else:
                require(att.get("origin")==("operator-review" if check["method"]=="review" else "actual-live-run"),"Invalid external evidence provenance")
            for k in ("lock_sha256","check_id","head","method","check_sha256","started","finished","returncode"):
                require(att[k]==r[k],"Signed evidence binding changed")
            require(att["task"]==lock["task"]["task_id"] and att["files"]=={k:v["sha256"] for k,v in r["files"].items()},"Signed evidence mismatch")
            if check["method"]!="review":
                a=file_under(rdir,"authorization.json").read_bytes()
                authsig=file_under(rdir,"authorization.sig").read_bytes() if (rdir/"authorization.sig").exists() else None
                self.check_live_authorization(seal,check,head,a,authsig,r["started"],r["finished"])
                if authsig is None:self.recorded_live_authorization(lock["task"]["task_id"],a,r["started"])
                require(sha(a)==att["authorization_sha256"],"Live authorization changed")
        else:
            require(r["runner"]=="offline-netns-nobody" and check["method"] not in {"live_model","live_provider"},"Live checks cannot be replaced by offline evidence")
        return r
    def verify(self,task,seal,repo):
        dest,lock=self.locked(task,seal);repo,head=self.candidate(lock,repo)
        checks={c["id"]:c for c in lock["task"]["checks"]}
        # No arbitrary results file is accepted. Re-derive from frozen checks
        # and actual immutable evidence for this exact revision.
        found={i:[] for i in checks}
        problems=[]
        chain=[(dest,lock,seal)]
        seen={task}
        while chain[-1][1].get("parent"):
            parent=chain[-1][1]["parent"];pid=parent["task"];ps=parent["lock_sha256"]
            require(pid not in seen and len(chain)<100,"Invalid extension chain")
            seen.add(pid);pd,pl=self.locked(pid,ps)
            require(pl["base"]==lock["base"] and pl["brief_sha256"]==lock["brief_sha256"],"Invalid original baseline chain")
            require(all(lock["requirements"].get(k)==v for k,v in pl["requirements"].items()),"Extension lost requirement")
            require(all(checks.get(c["id"])==c for c in pl["task"]["checks"]),"Extension lost planned check")
            chain.append((pd,pl,ps))
        for evidence_root,evidence_lock,evidence_seal in chain:
            for rdir in sorted((evidence_root/"evidence").iterdir()):
                if not rdir.is_dir() or rdir.is_symlink():problems.append("Unexpected evidence entry");continue
                try:
                    raw=load(file_under(rdir,"receipt.json"));c=checks[raw["check_id"]]
                    phase=c["phase"]
                    relevant=(raw.get("head")==head if phase=="candidate" else raw.get("head")==lock["base"] if phase=="base" else raw.get("target")==head)
                    if not relevant:continue
                    try:r=self.validate_receipt(rdir,c,evidence_lock,evidence_seal,head,repo);found[c["id"]].append((r["finished"],evidence_root.name+"/"+rdir.name,True,"",r["started"]))
                    except (Reject,ValueError,KeyError,OSError) as e:found[c["id"]].append((raw.get("finished",0),evidence_root.name+"/"+rdir.name,False,str(e),raw.get("started",0)))
                except (Reject,ValueError,KeyError,OSError) as e:problems.append(rdir.name+": "+str(e))
        status={};selected={};origins={}
        for i,values in found.items():
            if not values:status[i]="BLOCKED" if evidence_modes(checks[i]["method"]) else "NOT_RUN";continue
            # Fail closed on contradictory attempts at the same revision.
            # A repaired test needs a new committed candidate, not an erased failure.
            bad=[x for x in values if not x[2]]
            if bad:status[i]="FAIL";problems.extend(i+": "+x[3] for x in bad)
            else:
                status[i]="PASS";selected[i]=sorted(values)[-1][1]
                task_name,run_id=selected[i].split("/",1)
                origins[i]=load(self.tasks/task_name/"evidence"/run_id/"receipt.json")["runner"]
        for i,c in checks.items():
            if c["phase"]!="candidate" and status[i]=="PASS" and status[c["control"]]!="PASS":status[i]="BLOCKED"
            if c["phase"]=="base" and status[i]=="PASS":
                earliest=min(x[0] for x in found[i] if x[2])
                if not any(earliest<=x[4] for x in found[c["control"]] if x[2]):
                    status[i]="FAIL";problems.append(i+": baseline failure was recorded after candidate control")
        ranks={"PASS":0,"NOT_RUN":1,"BLOCKED":2,"FAIL":3}
        rows={}
        for ident,req in lock["requirements"].items():
            linked=[c["id"] for c in checks.values() if any(x["requirement"]==ident for x in c["cases"])]
            rows[ident]={"status":max((status[i] for i in linked),key=lambda v:ranks[v]),"checks":linked}
        counts={k:sum(x["status"]==k for x in rows.values()) for k in ranks}
        parents={}
        for ident,r in lock["requirements"].items():
            if r["parent"]:parents.setdefault(r["parent"],[]).append(rows[ident]["status"])
        aggregate={p:max(values+([rows[p]["status"]] if p in rows else []),key=lambda v:ranks[v]) for p,values in parents.items()}
        ok=counts["PASS"]==len(rows) and not problems and all(v=="PASS" for v in status.values())
        report={"schema":"core-work-decision/1","task":task,"lock_sha256":seal,"candidate_sha":head,"base_sha":lock["base"],"counts":counts,"mandatory":len(rows),
                "criteria":rows,"parents":aggregate,"checks":status,"evidence":selected,"evidence_origins":origins,"independent_external_audit_claimed":False,"problems":problems,"decision":"ACCEPTED" if ok else "NOT_ACCEPTED"}
        require(state(repo)[1]==head,"Candidate changed during acceptance verification")
        return report
    def finish(self,task,seal,repo):
        self.require_active(task,seal)
        report=self.verify(task,seal,repo)
        require(report["decision"]=="ACCEPTED","Mandatory acceptance is not closed")
        dest=self.tasks/task
        save_new(dest/"accepted.json",canonical(report))
        (self.root/"active.json").unlink()
        return report
    def abandon(self,task,seal,approval,sig):
        self.require_active(task,seal);self.locked(task,seal)
        body=Path(approval).read_bytes();a=self.owner_authorization(body,Path(sig).read_bytes() if sig else None)
        require(a.get("purpose")=="abandon" and a.get("task")==task and a.get("lock_sha256")==seal and nonempty(a.get("reason")) and type(a.get("expires")) is int and a["expires"]>=int(time.time()),"Invalid abandonment approval")
        save_new(self.tasks/task/"abandoned.json",body)
        if sig:save_new(self.tasks/task/"abandoned.sig",Path(sig).read_bytes())
        (self.root/"active.json").unlink()
        return {"decision":"ABANDONED_NOT_ACCEPTED","task":task}
    def deploy_check(self,task,seal,repo,approval,sig,target):
        report=self.verify(task,seal,repo)
        require(report["decision"]=="ACCEPTED","Mandatory acceptance is not closed")
        require(not (self.tasks/task/"abandoned.json").exists(),"Abandoned task")
        current=self.active()
        require(current is None or current=={"task":task,"lock_sha256":seal},"Another work contract is active")
        body=Path(approval).read_bytes()
        a=self.owner_authorization(body,Path(sig).read_bytes() if sig else None)
        require(a.get("purpose")=="deploy" and a.get("task")==task and a.get("lock_sha256")==seal and a.get("head")==report["candidate_sha"] and a.get("report_sha256")==sha(canonical(report)) and a.get("target")==target and type(a.get("expires")) is int and a["expires"]>=int(time.time()),"Owner approval does not match exact acceptance/target")
        require(state(repo)[1]==report["candidate_sha"],"Candidate changed before deployment authorization")
        return {"decision":"AUTHORIZED","head":report["candidate_sha"],"report_sha256":sha(canonical(report)),"target":target}

def main(argv=None):
    p=argparse.ArgumentParser(description="CORE-WORK-01 acceptance gate")
    sub=p.add_subparsers(dest="action",required=True)
    s=sub.add_parser("status")
    s=sub.add_parser("catalogue");s.add_argument("profiles",nargs="+")
    s=sub.add_parser("freeze");s.add_argument("--plan",required=True);s.add_argument("--brief",required=True);s.add_argument("--repo",required=True);s.add_argument("--parent-task");s.add_argument("--parent-lock")
    for a in ("run","import","verify","finish","live-check","deploy-check","abandon"):
        s=sub.add_parser(a);s.add_argument("--task",required=True);s.add_argument("--lock",required=True)
        if a!="abandon":s.add_argument("--repo",required=True)
        if a in ("run","import","live-check"):s.add_argument("--check",required=True)
        if a=="run":s.add_argument("--target")
        if a=="import":s.add_argument("--evidence",required=True)
        if a in ("live-check","deploy-check","abandon"):
            s.add_argument("--approval",required=True);s.add_argument("--signature")
        if a=="deploy-check":s.add_argument("--target",required=True)
    args=p.parse_args(argv)
    g=Gate(Path(__file__).resolve().parent.parent)
    try:
        guard=(g.root/"execution.lock").open("a+b")
        try:fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise Reject("Another gate operation is running")
        if args.action=="status":
            read_sources(g.contracts)
            r={"gate":"CORE-WORK-01","code_sha256":g.code_hash(),"active":g.active(),"sources_verified":len(PINS),
               "catalogue_counts":{p:len(g.catalogue([p])) for p in ("documents","audit","cards","markets","accounting","platform","full")},
                "trusted_keys":g.trust_status(),"authorization_mode":"owner-chat-record","external_keys_required":False,
               "production_base":Path((g.root/"production-base-path.txt").read_text().strip()).read_text().strip() if (g.root/"production-base-path.txt").is_file() else None}
        elif args.action=="catalogue":r={"requirements":g.catalogue(args.profiles),"pins":PINS}
        elif args.action=="freeze":
            require(bool(args.parent_task)==bool(args.parent_lock),"Supply both parent fields")
            parent={"task":args.parent_task,"lock_sha256":args.parent_lock} if args.parent_task else None
            r=g.freeze(load(args.plan),args.brief,args.repo,parent)
        elif args.action=="run":r=g.run(args.task,args.lock,args.repo,args.check,args.target)
        elif args.action=="import":r=g.import_external(args.task,args.lock,args.repo,args.check,args.evidence)
        elif args.action=="verify":r=g.verify(args.task,args.lock,args.repo)
        elif args.action=="finish":r=g.finish(args.task,args.lock,args.repo)
        elif args.action=="abandon":r=g.abandon(args.task,args.lock,args.approval,args.signature)
        elif args.action=="live-check":r=g.live_check(args.task,args.lock,args.repo,args.check,args.approval,args.signature)
        else:r=g.deploy_check(args.task,args.lock,args.repo,args.approval,args.signature,args.target)
        print(canonical(r).decode(),end="")
        return 1 if r.get("decision")=="NOT_ACCEPTED" or r.get("status")=="FAIL" else 0
    except (Reject,ValueError,KeyError,TypeError,OSError,subprocess.SubprocessError) as e:
        print(canonical({"decision":"REJECTED","reason":str(e)}).decode(),end="")
        return 2
    finally:
        if "guard" in locals():guard.close()
if __name__=="__main__":
    sys.modules.setdefault("gate",sys.modules[__name__])
    sys.exit(main())
