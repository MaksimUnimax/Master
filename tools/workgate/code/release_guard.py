#!/usr/bin/env python3
"""Workgate release admission for the existing Workshop systemd service.

A legacy byte-for-byte baseline permits restart of the already running version
without calling it ACCEPTED. Any new revision must pass the original Workgate
and owner-signature check. The app state is never restored automatically.
"""
import argparse
import array
import ctypes
from contextlib import closing
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

from gate import Gate, Reject, require, decode, canonical, exact_keys, save_new, sha, git, state, iscommit, file_under
from trust import TrustStore

# Linux/ext4: read the immutable bit without altering the inode.
def immutable(p):
    fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC)
    try:
        a=array.array("L",[0]);fcntl.ioctl(fd,0x80086601,a,True)
        return bool(a[0]&0x10)
    finally:os.close(fd)
def set_flag(p,enabled):
    r=subprocess.run(["chattr","+i" if enabled else "-i",str(p)],capture_output=True,timeout=10)
    require(r.returncode==0 and immutable(p)==enabled,"Immutable flag failed: "+str(p))
def hash_file(p):
    h=hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda:f.read(1024*1024),b""):h.update(b)
    return h.hexdigest()
def inventory(root,*,strict=True,flags=False):
    root=Path(root)
    require(root.is_dir() and not root.is_symlink(),"Missing or linked tree: "+str(root))
    rows=[]
    for p in [root,*sorted(root.rglob("*"))]:
        st=p.lstat();rel=str(p.relative_to(root))
        mode=stat.S_IMODE(st.st_mode)
        if strict:
            require(st.st_uid==0 and st.st_gid==0 and not stat.S_ISLNK(st.st_mode),"Non-root-owned or linked source object: "+rel)
        if stat.S_ISREG(st.st_mode):
            if strict:require(st.st_nlink==1,"Hardlinked source file: "+rel)
            value=["file",mode,st.st_size,hash_file(p)]
        elif stat.S_ISDIR(st.st_mode):value=["dir",mode]
        elif not strict and stat.S_ISLNK(st.st_mode):
            dest=p.resolve()
            require(dest.exists() and dest.is_relative_to(root.resolve()),"External/broken dependency symlink: "+rel)
            value=["link",os.readlink(p)]
        else:raise Reject("Special filesystem object: "+rel)
        if flags:require(immutable(p),"Source is writable: "+rel)
        rows.append([rel,value])
    return rows
def tree_digest(root,**kw):
    rows=inventory(root,**kw)
    return {"sha256":sha(canonical(rows)),"objects":len(rows),"files":sum(x[1][0]=="file" for x in rows)}
def protect_tree(root):
    root=Path(root);inventory(root,strict=True)
    changed=[]
    try:
        for p in sorted([root,*root.rglob("*")],key=lambda p:(-len(p.parts),str(p))):
            if not immutable(p):set_flag(p,True);changed.append(p)
        require(all(immutable(p) for p in [root,*root.rglob("*")]),"Tree was not fully protected")
    except BaseException:
        # Restore only flags set by this invocation. Existing protections stay.
        for p in reversed(changed):set_flag(p,False)
        raise
    return len(changed)
def exchange(a,b):
    require(a.stat().st_dev==b.stat().st_dev,"Release directories must be on the same filesystem")
    libc=ctypes.CDLL(None,use_errno=True)
    require(hasattr(libc,"renameat2"),"Atomic exchange unavailable")
    if libc.renameat2(-100,os.fsencode(a),-100,os.fsencode(b),2):
        raise OSError(ctypes.get_errno(),"Atomic release exchange failed")
    for parent in {a.parent,b.parent}:
        fd=os.open(parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)

class ReleaseControl:
    def __init__(self,root):
        self.root=Path(root).resolve()
        self.control=self.root/"release-control"
        self.policy=decode((self.control/"policy.json").read_bytes())
        exact_keys(self.policy,["schema","live","unit","state","dependency_roots","dependency_pins","legacy_sha","legacy_manifest_sha256","unit_config_pins"])
        require(self.policy["schema"]=="masterskaya-release-policy/1" and iscommit(self.policy["legacy_sha"]),"Invalid release policy")
        self.live=Path(self.policy["live"])
        self.state_path=Path(self.policy["state"])
        self.unit=self.policy["unit"]
        self.admissions=self.control/"admissions"
        self.gate=Gate(self.root)
    def marker(self,root):
        p=Path(root)/"RELEASE_COMMIT"
        require(p.is_file() and not p.is_symlink(),"Release marker missing")
        s=p.read_text().strip();require(iscommit(s),"Invalid release marker");return s
    def unit_paths(self):
        p=Path("/etc/systemd/system")/self.policy["unit"]
        return [p,*sorted(Path(str(p)+".d").glob("*.conf"))]
    def dependencies(self):
        actual={}
        for raw in self.policy["dependency_roots"]:
            p=Path(raw);resolved=p.resolve()
            actual[raw]={"resolved":str(resolved),**tree_digest(resolved,strict=False)}
        require(actual==self.policy["dependency_pins"],"Shared runtime changed; re-acceptance required")
        # Check the selected systemd unit and its drop-ins, not secret data or
        # private state. The file hashes remain in the local control store.
        actual_units={}
        for f in self.unit_paths():
            require(f.is_file() and not f.is_symlink(),"Unit configuration missing/linked")
            actual_units[str(f)]=hash_file(f)
        require(actual_units==self.policy["unit_config_pins"],"Workshop service configuration changed; re-acceptance required")
    def admission(self,head):
        p=self.admissions/head
        require(p.is_dir() and not p.is_symlink(),"No Workgate admission for revision "+head)
        r=decode(file_under(p,"receipt.json").read_bytes())
        exact_keys(r,["schema","kind","head","tree","admitted_at"],["task","lock_sha256","report_sha256"])
        require(r["schema"]=="masterskaya-release-admission/1" and r["head"]==head and type(r["admitted_at"]) is int,"Invalid release admission")
        if r["kind"]=="legacy":
            require(head==self.policy["legacy_sha"] and hash_file(p/"receipt.json")==self.policy["legacy_manifest_sha256"],"Legacy baseline is not an accepted release and cannot be reissued")
        else:
            require(r["kind"]=="accepted","Unknown admission type")
            report_raw=file_under(p,"report.json").read_bytes();report=decode(report_raw)
            approval=file_under(p,"approval.json").read_bytes();signature=file_under(p,"approval.sig").read_bytes()
            TrustStore(self.root).verify("owner",approval,signature)
            a=decode(approval)
            require(sha(report_raw)==r["report_sha256"]==a.get("report_sha256") and report.get("decision")=="ACCEPTED"
                and report.get("candidate_sha")==head==a.get("head") and report.get("task")==r["task"]==a.get("task")
                and report.get("lock_sha256")==r["lock_sha256"]==a.get("lock_sha256")
                and a.get("purpose")=="deploy" and a.get("target")=="production"
                and a.get("release_tree_sha256")==r["tree"]["sha256"]
                and a.get("release_policy_sha256")==hash_file(self.control/"policy.json")
                and type(a.get("expires")) is int and r["admitted_at"]<=a["expires"],"Admission approval/report mismatch")
        return r
    def verify_tree(self,root):
        head=self.marker(root);r=self.admission(head)
        require(tree_digest(root,strict=True,flags=True)==r["tree"],"Release bytes or modes differ from admitted revision")
        return r
    def verify_live(self):
        r=self.verify_tree(self.live);self.dependencies()
        return {"decision":"START_AUTHORIZED","head":r["head"],"admission":r["kind"],"tree":r["tree"]}
    def inactive(self):
        r=subprocess.run(["systemctl","show",self.unit,"-p","ActiveState","-p","MainPID","--value"],capture_output=True,text=True,timeout=10)
        require(r.returncode==0 and set(r.stdout.splitlines())=={"inactive","0"},"Stop the service under approved maintenance before activation")
    def state_idle(self):
        db=self.state_path/"stage.sqlite3"
        require(db.is_file(),"Missing production state")
        with closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)) as c:
            for q in (
                "SELECT count(*) FROM usage_grants WHERE expires_at>unixepoch()",
                "SELECT count(*) FROM timer_runs WHERE state NOT IN ('done','failed','cancelled')",
            ):
                require(c.execute(q).fetchone()[0]==0,"Active operation prevents activation")
    def snapshot(self,repo,head,stage):
        # Exact Git archive with independent blob equality, including all paths.
        with tempfile.TemporaryFile() as ar:
            proc=subprocess.run(["git","-c","core.hooksPath=/dev/null","-C",str(repo),"archive","--format=tar",head],
                stdout=ar,stderr=subprocess.PIPE,timeout=120,env={"PATH":"/usr/bin:/bin","HOME":"/nonexistent","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null"})
            require(proc.returncode==0,"Cannot archive candidate")
            ar.seek(0)
            with tarfile.open(fileobj=ar) as tar:
                for m in tar:
                    require(m.isfile() or m.isdir(),"Release archive must contain only regular files and directories")
                ar.seek(0)
            with tarfile.open(fileobj=ar) as tar:tar.extractall(stage,filter="data")
        expected={}
        for raw in git(repo,"ls-tree","-r","-z",head).split(b"\0"):
            if not raw:continue
            meta,name=raw.split(b"\t",1);mode,typ,oid=meta.decode().split()
            require(typ=="blob" and mode in ("100644","100755"),"Unsupported Git entry")
            expected[name.decode()]=(mode,oid)
        actual={str(p.relative_to(stage)):p for p in stage.rglob("*") if p.is_file()}
        require(set(actual)==set(expected),"Git archive differs from committed paths")
        algorithm=git(repo,"rev-parse","--show-object-format").decode().strip()
        for n,p in actual.items():
            mode,oid=expected[n];b=p.read_bytes()
            require(hashlib.new(algorithm,b"blob "+str(len(b)).encode()+b"\0"+b).hexdigest()==oid,"Committed blob mismatch: "+n)
            os.chown(p,0,0);p.chmod(0o755 if mode=="100755" else 0o644)
        for p in [stage,*stage.rglob("*")]:
            if p.is_dir():os.chown(p,0,0);p.chmod(0o755)
        require((stage/"products/harness-platform/platform_core/podmasterye_serve.py").is_file(),"Not a Workshop runtime candidate")
        (stage/"RELEASE_COMMIT").write_text(head+"\n")
        # These two files are deployment metadata, generated only after the
        # entire tracked tree has been matched to its Git objects.
        manifest={}
        for p in sorted(stage.rglob("*")):
            if p.is_file() and p!=stage/"release-manifest.json":
                b=p.read_bytes();manifest[str(p.relative_to(stage))]=hashlib.sha1(b"blob "+str(len(b)).encode()+b"\0"+b).hexdigest()
        (stage/"release-manifest.json").write_bytes(canonical(manifest))
        return tree_digest(stage,strict=True)
    def backup_state(self,dest):
        # Called only with service inactive; no rollback of business data.
        before=tree_digest(self.state_path,strict=False)
        r=subprocess.run(["cp","-a",str(self.state_path),str(dest)],capture_output=True,timeout=300)
        require(r.returncode==0,"State backup failed")
        require(tree_digest(dest,strict=False)==before==tree_digest(self.state_path,strict=False),"State backup/source changed")
        checks=0
        for p in dest.rglob("*.sqlite3"):
            with tempfile.TemporaryDirectory(prefix="workgate-db-check-") as t:
                copy=Path(t)/p.name;shutil.copy2(p,copy)
                for suffix in ("-wal","-shm","-journal"):
                    side=p.with_name(p.name+suffix)
                    if side.exists():shutil.copy2(side,copy.with_name(copy.name+suffix))
                with closing(sqlite3.connect(copy.as_uri()+"?mode=ro",uri=True)) as c:
                    require(c.execute("PRAGMA quick_check").fetchone()==("ok",),"Backup database quick_check failed")
                checks+=1
        require(tree_digest(dest,strict=False)==before,"Backup changed during verification")
        return {"tree":before,"sqlite_checked":checks}
    def prepare(self,task,seal,repo,ttl):
        require(type(ttl) is int and 60<=ttl<=3600,"Approval expiry must be between one minute and one hour")
        roles=TrustStore(self.root).registered()
        require("owner" in roles and "reviewer" in roles,"Independent owner and reviewer must be enrolled")
        old=self.verify_live();repo,head=state(repo)
        report=self.gate.verify(task,seal,repo)
        require(report["decision"]=="ACCEPTED" and report["base_sha"]==old["head"] and head!=old["head"],"Full acceptance on current live base is required")
        require(not (self.admissions/head).exists(),"Revision already admitted")
        with tempfile.TemporaryDirectory(prefix="workgate-prepare-") as t:
            stage=Path(t)/"source";stage.mkdir()
            tree=self.snapshot(repo,head,stage)
        return {"purpose":"deploy","task":task,"lock_sha256":seal,"head":head,"report_sha256":sha(canonical(report)),
            "target":"production","expires":int(time.time())+ttl,"release_tree_sha256":tree["sha256"],"release_policy_sha256":hash_file(self.control/"policy.json")}
    def activate(self,task,seal,repo,approval,sig):
        # No direct shell deploy or restart. Service must be explicitly stopped
        # by an operator in a maintenance window, after the approved backup/
        # migration/rollback plan in the Workgate report.
        self.inactive();self.state_idle();old=self.verify_live()
        roles=TrustStore(self.root).registered()
        require("owner" in roles and "reviewer" in roles,"Independent owner and reviewer must be enrolled")
        repo,head=state(repo)
        allowed=self.gate.deploy_check(task,seal,repo,approval,sig,"production")
        require(allowed["head"]==head and head!=old["head"],"No new authorized revision")
        report=self.gate.verify(task,seal,repo);report_raw=canonical(report)
        require(report["base_sha"]==old["head"] and sha(report_raw)==allowed["report_sha256"],"Accepted base/report changed")
        require(not (self.admissions/head).exists(),"Revision already admitted; separate reviewed recovery required")
        transaction=self.control/"activations"/uuid.uuid4().hex;transaction.mkdir(mode=0o700)
        stage=transaction/"source";stage.mkdir()
        stage_tree=self.snapshot(repo,head,stage)
        signed=decode(Path(approval).read_bytes())
        require(signed.get("release_tree_sha256")==stage_tree["sha256"] and signed.get("release_policy_sha256")==hash_file(self.control/"policy.json"),"Owner did not approve exact release tree/runtime policy")
        protect_tree(stage)
        require(tree_digest(stage,strict=True,flags=True)==stage_tree,"Candidate changed during sealing")
        backup=self.backup_state(transaction/"state-before")
        self.inactive();self.state_idle();self.verify_live()
        require(tree_digest(self.state_path,strict=False)==backup["tree"],"State changed before activation")
        # Revalidate exact acceptance and unexpired owner authorization after
        # staging/backup. Never use an authorization issued for another base.
        require(self.gate.deploy_check(task,seal,repo,approval,sig,"production")==allowed,"Authorization changed")
        body=Path(approval).read_bytes();signature=Path(sig).read_bytes()
        TrustStore(self.root).verify("owner",body,signature)
        a=decode(body);now=int(time.time())
        require(a.get("report_sha256")==sha(report_raw) and a.get("head")==head and a.get("target")=="production" and a.get("purpose")=="deploy"
            and a.get("task")==task and a.get("lock_sha256")==seal and type(a.get("expires")) is int and now<=a["expires"]
            and a.get("release_tree_sha256")==stage_tree["sha256"] and a.get("release_policy_sha256")==hash_file(self.control/"policy.json"),"Final authorization mismatch")
        ad=self.admissions/head;ad.mkdir(mode=0o700)
        receipt={"schema":"masterskaya-release-admission/1","kind":"accepted","head":head,"tree":stage_tree,
                 "admitted_at":now,"task":task,"lock_sha256":seal,"report_sha256":sha(report_raw)}
        save_new(ad/"receipt.json",canonical(receipt));save_new(ad/"report.json",report_raw)
        save_new(ad/"approval.json",body);save_new(ad/"approval.sig",signature);protect_tree(ad)
        save_new(transaction/"pre-activation.json",canonical({"old":old["head"],"new":head,"backup":backup,"state":"prepared"}))
        swapped=False
        try:
            set_flag(self.live,False);set_flag(stage,False)
            exchange(self.live,stage);swapped=True
            set_flag(self.live,True);set_flag(stage,True)
            self.verify_live()
            require(tree_digest(self.state_path,strict=False)==backup["tree"],"Unexpected state mutation during source switch")
            save_new(transaction/"activation.json",canonical({"old":old["head"],"new":head,"state":"SOURCE_ACTIVATED_SERVICE_STOPPED"}))
        except BaseException:
            # Roll back source only. The service has not been started here.
            self.inactive()
            if self.marker(self.live)==head:
                set_flag(self.live,False);set_flag(stage,False);exchange(self.live,stage)
            else:require(self.marker(self.live)==old["head"],"Unexpected live revision; manual recovery required")
            set_flag(self.live,True);set_flag(stage,True)
            self.verify_live()
            raise
        return {"decision":"SOURCE_ACTIVATED_SERVICE_STOPPED","head":head,"previous":old["head"],"transaction":transaction.name,"database_restore":False}

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest="action",required=True)
    sub.add_parser("verify-live")
    for action in ("prepare","activate"):
        x=sub.add_parser(action)
        for a in ("task","lock","repo"):x.add_argument("--"+a,required=True)
        if action=="prepare":x.add_argument("--ttl",type=int,default=3600)
        else:
            for a in ("approval","signature"):x.add_argument("--"+a,required=True)
    args=p.parse_args(argv);root=Path(__file__).resolve().parent.parent
    try:
        c=ReleaseControl(root)
        if args.action=="verify-live":
            # A shared lock prevents reading the two directories while their
            # top-level immutable bits are deliberately cleared for exchange.
            with (root/"release-control"/"release.lock").open("rb") as lock:
                fcntl.flock(lock,fcntl.LOCK_SH|fcntl.LOCK_NB);r=c.verify_live()
        else:
            with (root/"execution.lock").open("a+b") as wg,(root/"release-control"/"release.lock").open("rb") as lock,(root.parent/"shared-core-deploy.lock").open("a+b") as shared:
                for f in (wg,lock,shared):fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
                r=c.prepare(args.task,args.lock,args.repo,args.ttl) if args.action=="prepare" else c.activate(args.task,args.lock,args.repo,args.approval,args.signature)
        print(canonical(r).decode(),end="");return 0
    except (Reject,ValueError,KeyError,TypeError,OSError,sqlite3.Error,subprocess.SubprocessError) as e:
        print(canonical({"decision":"REJECTED","reason":str(e)}).decode(),end="");return 2
if __name__=="__main__":sys.exit(main())
