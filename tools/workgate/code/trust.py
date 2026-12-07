#!/usr/bin/env python3
"""Owner-controlled enrollment. Private signing keys never enter this service.
Initial trust is an explicit out-of-band owner decision, not inferred from a
GitHub/SSH login credential. Subsequent roles need owner approval AND proof of
possession. This module does not claim that distinct keys prove distinct people.
"""
import argparse
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

from gate import Reject, require, decode, canonical, exact_keys, save_new, file_under, sha

ROLES=("owner","reviewer","live-runner")
ENROLL_NS="masterskaya-workgate-enroll-v1"
APPROVE_NS="masterskaya-workgate-enroll-approval-v1"
def parse_public(value):
    require(isinstance(value,str) and len(value)<512,"Expected a public Ed25519 SSH key")
    a=value.strip().split()
    require(len(a)>=2 and a[0]=="ssh-ed25519","Only Ed25519 SSH public keys are supported")
    try:b=base64.b64decode(a[1],validate=True)
    except (ValueError,TypeError):raise Reject("Invalid public key") from None
    alg=b"ssh-ed25519"
    prefix=len(alg).to_bytes(4,"big")+alg+(32).to_bytes(4,"big")
    require(b.startswith(prefix) and len(b)==len(prefix)+32,"Malformed Ed25519 key")
    fp="SHA256:"+base64.b64encode(hashlib.sha256(b).digest()).decode().rstrip("=")
    return a[0]+" "+a[1],fp
def ssh_verify(public,namespace,body,sig):
    public,_=parse_public(public)
    require(0<len(body)<=16*1024*1024 and isinstance(sig,bytes) and 0<len(sig)<=16384,"Invalid signature input")
    with tempfile.TemporaryDirectory(prefix="workgate-verify-") as t:
        p=Path(t);(p/"allowed").write_text("workgate "+public+"\n");(p/"signature").write_bytes(sig)
        r=subprocess.run(["ssh-keygen","-Y","verify","-f",str(p/"allowed"),"-I","workgate","-n",namespace,"-s",str(p/"signature")],
                         input=body,capture_output=True,timeout=15)
        require(r.returncode==0,"Invalid signature for namespace "+namespace)
def namespace(role):
    require(role in ROLES,"Unknown trust role")
    return "masterskaya-workgate-"+role+"-v1"

class TrustStore:
    def __init__(self,root):
        self.root=Path(root).resolve()
        self.store=self.root/"trusted-keys"
        self.policy_path=self.root/"trust-policy.json"
        require(self.policy_path.is_file() and not self.policy_path.is_symlink(),"Trust policy not installed")
        self.policy=decode(self.policy_path.read_bytes())
        exact_keys(self.policy,["schema","instance","excluded_fingerprints"])
        require(self.policy["schema"]=="masterskaya-trust/1" and re.fullmatch(r"[0-9a-f]{32}",self.policy["instance"]),"Invalid trust policy")
        require(isinstance(self.policy["excluded_fingerprints"],list),"Invalid exclusion list")
        self.challenges=self.store/"challenges"
        self.roles=self.store/"roles"
        for p in (self.store,self.challenges,self.roles):
            require(p.is_dir() and not p.is_symlink(),"Trust storage missing or replaced")
    def _challenge(self,nonce):
        require(isinstance(nonce,str) and re.fullmatch(r"[0-9a-f]{32}",nonce),"Invalid nonce")
        return decode(file_under(self.challenges,nonce+".json").read_bytes())
    def issue(self,role,ttl=604800):
        require(role in ROLES and type(ttl) is int and 60<=ttl<=604800,"Invalid challenge")
        require(not (self.roles/role).exists(),"Role already enrolled; rotation needs separate approved procedure")
        now=int(time.time())
        d={"schema":"masterskaya-enrollment-challenge/1","instance":self.policy["instance"],"role":role,"nonce":uuid.uuid4().hex,
           "issued":now,"expires":now+ttl}
        save_new(self.challenges/(d["nonce"]+".json"),canonical(d))
        return d
    def parse_response(self,raw):
        d=decode(raw)
        exact_keys(d,["challenge","identity","public_key"])
        c=d["challenge"]
        exact_keys(c,["schema","instance","role","nonce","issued","expires"])
        require(c["schema"]=="masterskaya-enrollment-challenge/1" and c["instance"]==self.policy["instance"] and c["role"] in ROLES,"Wrong enrollment challenge")
        require(c==self._challenge(c["nonce"]),"Unknown or altered challenge")
        require(type(c["issued"]) is int and type(c["expires"]) is int and 60<=c["expires"]-c["issued"]<=604800,"Invalid challenge validity")
        identity=d["identity"]
        require(isinstance(identity,str) and 2<=len(identity.strip())<=160 and not any(ord(x)<32 for x in identity),"Invalid signer identity")
        public,fp=parse_public(d["public_key"])
        require(fp not in self.policy["excluded_fingerprints"],"Key belongs to managed infrastructure; independent signing forbidden")
        return d,c,public,fp
    def registered(self):
        result={}
        for role in ROLES:
            p=self.roles/role
            if not p.exists():continue
            require(p.is_dir() and not p.is_symlink(),"Invalid role record")
            raw=file_under(p,"response.json").read_bytes()
            d,c,public,fp=self.parse_response(raw)
            meta=decode(file_under(p,"record.json").read_bytes())
            exact_keys(meta,["schema","role","fingerprint","identity","enrolled_at","response_sha256","owner_confirmed_fingerprint"])
            require(meta["schema"]=="masterskaya-enrolled-role/1" and meta["role"]==c["role"]==role and meta["fingerprint"]==fp
                    and meta["identity"]==d["identity"] and meta["response_sha256"]==sha(raw) and type(meta["enrolled_at"]) is int
                    and c["issued"]<=meta["enrolled_at"]<=c["expires"],"Enrollment record mismatch")
            ssh_verify(public,ENROLL_NS,raw,file_under(p,"possession.sig").read_bytes())
            if role=="owner":
                require(meta["owner_confirmed_fingerprint"]==fp,"No explicit owner bootstrap confirmation")
            else:
                require("owner" in result,"Owner must be enrolled before delegated signers")
                ssh_verify(result["owner"]["public_key"],APPROVE_NS,raw,file_under(p,"approval.sig").read_bytes())
                require(meta["owner_confirmed_fingerprint"]==result["owner"]["fingerprint"],"Wrong approving owner")
            require(all(r["fingerprint"]!=fp and r["identity"].casefold()!=d["identity"].casefold() for r in result.values()),"Roles share a key or identity")
            result[role]={**meta,"public_key":public}
        return result
    def enroll(self,raw,poss,approval=None,confirm=None):
        d,c,public,fp=self.parse_response(raw)
        role=c["role"];now=int(time.time());existing=self.registered()
        require(role not in existing and not (self.roles/role).exists(),"Role already enrolled")
        require(c["issued"]<=now<=c["expires"],"Enrollment challenge expired or not yet valid")
        require(all(r["fingerprint"]!=fp and r["identity"].casefold()!=d["identity"].casefold() for r in existing.values()),"Roles share a key or identity")
        ssh_verify(public,ENROLL_NS,raw,poss)
        if role=="owner":
            require(not existing and confirm==fp and approval is None,"Owner fingerprint must be explicitly confirmed out of band")
            approver=fp
        else:
            require("owner" in existing and approval is not None and confirm is None,"Owner-signed delegation required")
            ssh_verify(existing["owner"]["public_key"],APPROVE_NS,raw,approval)
            approver=existing["owner"]["fingerprint"]
        record={"schema":"masterskaya-enrolled-role/1","role":role,"fingerprint":fp,"identity":d["identity"],"enrolled_at":now,
                "response_sha256":sha(raw),"owner_confirmed_fingerprint":approver}
        tmp=Path(tempfile.mkdtemp(prefix=".enroll-",dir=self.roles))
        try:
            save_new(tmp/"response.json",raw);save_new(tmp/"possession.sig",poss)
            save_new(tmp/"record.json",canonical(record))
            if approval is not None:save_new(tmp/"approval.sig",approval)
            require(not (self.roles/role).exists(),"Concurrent enrollment")
            os.rename(tmp,self.roles/role)
        except BaseException:
            if tmp.exists():shutil.rmtree(tmp)
            raise
        require(self.registered()[role]["fingerprint"]==fp,"Enrollment readback failed")
        return record
    def verify(self,role,body,sig):
        require(role in ROLES,"Invalid signer role")
        roles=self.registered()
        require(role in roles,"No trusted "+role+" public key enrolled")
        ssh_verify(roles[role]["public_key"],namespace(role),body,sig)
    def status(self):
        roles=self.registered()
        return {"instance":self.policy["instance"],"roles":{r:{"status":"ENROLLED","fingerprint":roles[r]["fingerprint"],"identity":roles[r]["identity"]} if r in roles else {"status":"AWAITING_EXTERNAL_SIGNER"} for r in ROLES}}

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    s=p.add_subparsers(dest="action",required=True)
    s.add_parser("status")
    c=s.add_parser("challenge");c.add_argument("--role",choices=ROLES,required=True);c.add_argument("--ttl",type=int,default=604800)
    e=s.add_parser("enroll");e.add_argument("--response",required=True);e.add_argument("--possession",required=True);e.add_argument("--approval");e.add_argument("--confirm-fingerprint")
    a=p.parse_args(argv);root=Path(__file__).resolve().parent.parent
    try:
        with (root/"execution.lock").open("a+b") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            store=TrustStore(root)
            if a.action=="status":r=store.status()
            elif a.action=="challenge":r=store.issue(a.role,a.ttl)
            else:
                r=store.enroll(Path(a.response).read_bytes(),Path(a.possession).read_bytes(),Path(a.approval).read_bytes() if a.approval else None,a.confirm_fingerprint)
            print(canonical(r).decode(),end="")
        return 0
    except (Reject,ValueError,TypeError,KeyError,OSError,subprocess.SubprocessError) as e:
        print(canonical({"decision":"REJECTED","reason":str(e)}).decode(),end="")
        return 2
if __name__=="__main__":sys.exit(main())
