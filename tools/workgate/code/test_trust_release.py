"""Trust and release admission: controlled, disposable Linux fixtures only."""
import copy
import os
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
import uuid
from contextlib import closing

import test_gate as fixtures
from gate import Gate, Reject, canonical, sha, save_new
from trust import TrustStore, parse_public, ssh_verify, namespace, ENROLL_NS, APPROVE_NS
from release_guard import ReleaseControl, tree_digest, hash_file, immutable, set_flag, protect_tree

def cmd(*args):
    return subprocess.run(list(map(str,args)),check=True,capture_output=True,text=True).stdout
def setup_trust(root,excluded=()):
    root=Path(root)
    for d in ("trusted-keys/challenges","trusted-keys/roles"):(root/d).mkdir(parents=True,exist_ok=True)
    (root/"trust-policy.json").write_bytes(canonical({"schema":"masterskaya-trust/1","instance":uuid.uuid4().hex,"excluded_fingerprints":list(excluded)}))
    return TrustStore(root)
def make_key(root,role):
    p=Path(root)/(role+".testkey")
    cmd("ssh-keygen","-q","-t","ed25519","-N","","-f",p)
    return p,p.with_suffix(".testkey.pub").read_text().strip()
def sign(key,body,ns,root):
    with tempfile.TemporaryDirectory(dir=root) as t:
        p=Path(t)/"body";p.write_bytes(body)
        cmd("ssh-keygen","-Y","sign","-f",key,"-n",ns,p)
        return p.with_suffix(".sig").read_bytes()
def response(store,role,identity,public):
    return canonical({"challenge":store.issue(role),"identity":identity,"public_key":public})
def enroll_all(root):
    store=setup_trust(root);keys={}
    for role in ("owner","reviewer","live-runner"):
        k,pub=make_key(root,role);keys[role]=k
        raw=response(store,role,"fixture-"+role,pub)
        poss=sign(k,raw,ENROLL_NS,root)
        if role=="owner":store.enroll(raw,poss,confirm=parse_public(pub)[1])
        else:store.enroll(raw,poss,approval=sign(keys["owner"],raw,APPROVE_NS,root))
    return store,keys

class TrustTests(unittest.TestCase):
    def setUp(self):
        t=self.enterContext(tempfile.TemporaryDirectory(prefix="wg-trust-test-"));self.root=Path(t)
        self.store=setup_trust(self.root)
        self.owner,self.owner_pub=make_key(self.root,"owner")
        self.review,self.review_pub=make_key(self.root,"reviewer")
    def enroll_owner(self):
        raw=response(self.store,"owner","fixture-owner",self.owner_pub);poss=sign(self.owner,raw,ENROLL_NS,self.root)
        return self.store.enroll(raw,poss,confirm=parse_public(self.owner_pub)[1])
    def test_no_key_no_signature(self):
        self.assertTrue(all(v["status"]=="AWAITING_EXTERNAL_SIGNER" for v in self.store.status()["roles"].values()))
        with self.assertRaisesRegex(Reject,"No trusted owner"):self.store.verify("owner",b"approval",b"x")
    def test_bootstrap_needs_exact_fingerprint_and_possession(self):
        raw=response(self.store,"owner","fixture-owner",self.owner_pub);poss=sign(self.owner,raw,ENROLL_NS,self.root)
        with self.assertRaisesRegex(Reject,"explicitly confirmed"):self.store.enroll(raw,poss)
        with self.assertRaisesRegex(Reject,"explicitly confirmed"):self.store.enroll(raw,poss,confirm="wrong")
        with self.assertRaisesRegex(Reject,"Invalid signature"):self.store.enroll(raw,b"x",confirm=parse_public(self.owner_pub)[1])
        self.store.enroll(raw,poss,confirm=parse_public(self.owner_pub)[1])
        self.assertEqual(self.store.status()["roles"]["owner"]["status"],"ENROLLED")
        with self.assertRaisesRegex(Reject,"already enrolled"):self.store.enroll(raw,poss,confirm=parse_public(self.owner_pub)[1])
    def test_reviewer_requires_owner_and_distinct_key(self):
        raw=response(self.store,"reviewer","fixture-reviewer",self.review_pub);poss=sign(self.review,raw,ENROLL_NS,self.root)
        with self.assertRaisesRegex(Reject,"Owner-signed"):self.store.enroll(raw,poss)
        self.enroll_owner()
        with self.assertRaisesRegex(Reject,"Owner-signed"):self.store.enroll(raw,poss)
        with self.assertRaisesRegex(Reject,"Invalid signature"):self.store.enroll(raw,poss,approval=sign(self.review,raw,APPROVE_NS,self.root))
        duplicate=response(self.store,"reviewer","other identity",self.owner_pub)
        with self.assertRaisesRegex(Reject,"share a key"):self.store.enroll(duplicate,sign(self.owner,duplicate,ENROLL_NS,self.root),approval=sign(self.owner,duplicate,APPROVE_NS,self.root))
        self.store.enroll(raw,poss,approval=sign(self.owner,raw,APPROVE_NS,self.root))
        self.assertEqual(len(self.store.registered()),2)
    def test_managed_infrastructure_key_rejected(self):
        p=self.root/"trust-policy.json";d=json.loads(p.read_bytes());d["excluded_fingerprints"]=[parse_public(self.owner_pub)[1]];p.write_bytes(canonical(d))
        self.store=TrustStore(self.root)
        raw=response(self.store,"owner","fixture-owner",self.owner_pub)
        with self.assertRaisesRegex(Reject,"managed infrastructure"):self.store.enroll(raw,sign(self.owner,raw,ENROLL_NS,self.root),confirm=parse_public(self.owner_pub)[1])
    def test_scope_namespace_and_tampered_message(self):
        self.enroll_owner();body=b'{"purpose":"deploy"}\n';sig=sign(self.owner,body,namespace("owner"),self.root)
        self.store.verify("owner",body,sig)
        with self.assertRaisesRegex(Reject,"Invalid signature"):self.store.verify("owner",body+b"x",sig)
        with self.assertRaisesRegex(Reject,"Invalid signature"):self.store.verify("owner",body,sign(self.owner,body,ENROLL_NS,self.root))
        self.assertFalse(Gate(self.root).trust_status()["reviewer"])
        Gate(self.root).signature("owner",body,sig)
    def test_expired_or_wrong_challenge(self):
        raw=response(self.store,"owner","fixture-owner",self.owner_pub);d=json.loads(raw)
        d["challenge"]["expires"]=d["challenge"]["issued"]+61
        raw=canonical(d)
        with self.assertRaisesRegex(Reject,"altered challenge"):self.store.enroll(raw,sign(self.owner,raw,ENROLL_NS,self.root),confirm=parse_public(self.owner_pub)[1])
        c=self.store.issue("owner",60);d={"challenge":c,"identity":"fixture-owner","public_key":self.owner_pub}
        from unittest.mock import patch
        raw=canonical(d)
        with patch("trust.time.time",return_value=c["expires"]+1),self.assertRaisesRegex(Reject,"expired"):
            self.store.enroll(raw,sign(self.owner,raw,ENROLL_NS,self.root),confirm=parse_public(self.owner_pub)[1])
    def test_tampered_registered_evidence_and_no_pem_fallback(self):
        self.enroll_owner()
        p=self.store.roles/"owner/response.json";p.chmod(0o600);p.write_bytes(p.read_bytes()+b"x")
        with self.assertRaises((Reject,ValueError)):self.store.status()
        p=self.root/"trust-policy.json";p.unlink()
        (self.root/"production-base-path.txt").write_text("fixture")
        with self.assertRaisesRegex(Reject,"Production trust policy missing"):Gate(self.root).signature("owner",b"x",b"x")

class TestControl(ReleaseControl):
    # Only the systemd boundary is simulated. Git, crypto, immutable files,
    # directory exchange, SQLite backup, acceptance validation are real.
    def unit_paths(self):return [self.root/"fixture.service"]
    def inactive(self):
        if getattr(self,"running",False):raise Reject("Stop the service")
    def verify_live(self):
        r=super().verify_live()
        if getattr(self,"fail_new_head",None)==r["head"]:raise Reject("Injected post-exchange failure")
        return r

@unittest.skipUnless(os.geteuid()==0 and shutil.which("chattr"),"requires immutable ext4 fixture")
class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="wg-release-test-");self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.addCleanup(self.unlock_fixture)
        shutil.copytree(fixtures.SOURCE,self.root/"contracts")
        self.g=Gate(self.root);self.repo=fixtures.make_repo(self.root)
        (self.repo/"implementation.py").write_text('def route(x):\n    return "parser" if x=="wb" else "fetch"\n')
        app=self.repo/"products/harness-platform/platform_core";app.mkdir(parents=True)
        (app/"podmasterye_serve.py").write_text("# synthetic application only\n")
        self.base=fixtures.commit(self.repo,"fixture baseline")
        self.brief=self.root/"brief.txt";self.brief.write_text("Synthetic release control fixture.\n")
        self.live=self.root/"live";self.live.mkdir()
        (self.live/"RELEASE_COMMIT").write_text(self.base+"\n")
        (self.live/"old.py").write_text("old bytes\n")
        self.dep=self.root/"dep";self.dep.mkdir();(self.dep/"package.py").write_text("dependency\n")
        self.dbroot=self.root/"state";self.dbroot.mkdir()
        with closing(sqlite3.connect(self.dbroot/"stage.sqlite3")) as c:
            c.execute("create table usage_grants(expires_at integer)")
            c.execute("create table timer_runs(state text)")
            c.execute("create table preserved(value text)");c.execute("insert into preserved values('never restore automatically')")
            c.commit()
        self.unit=self.root/"fixture.service";self.unit.write_text("fixture configuration\n")
        ctrl=self.root/"release-control"
        for d in ("admissions/"+self.base,"activations"):(ctrl/d).mkdir(parents=True)
        (ctrl/"release.lock").touch()
        receipt={"schema":"masterskaya-release-admission/1","kind":"legacy","head":self.base,"tree":tree_digest(self.live),"admitted_at":int(time.time())}
        raw=canonical(receipt);save_new(ctrl/"admissions"/self.base/"receipt.json",raw)
        policy={"schema":"masterskaya-release-policy/1","live":str(self.live),"unit":"fixture.service","state":str(self.dbroot),
            "dependency_roots":[str(self.dep)],"dependency_pins":{str(self.dep):{"resolved":str(self.dep),**tree_digest(self.dep,strict=False)}},
            "legacy_sha":self.base,"legacy_manifest_sha256":sha(raw),"unit_config_pins":{str(self.unit):hash_file(self.unit)}}
        save_new(ctrl/"policy.json",canonical(policy));protect_tree(self.live)
        self.c=TestControl(self.root)
    def unlock_fixture(self):
        for p in [self.root,*self.root.rglob("*")]:
            if p.exists() and not p.is_symlink() and immutable(p):set_flag(p,False)
    def test_legacy_restart_only_for_exact_immutable_bytes(self):
        self.assertEqual(self.c.verify_live()["admission"],"legacy")
        with self.assertRaises(PermissionError):(self.live/"old.py").write_text("bad")
        with self.assertRaises(PermissionError):(self.live/"injected.py").write_text("bad")
        p=self.live/"old.py";set_flag(p,False)
        with self.assertRaisesRegex(Reject,"Source is writable"):self.c.verify_live()
        p.write_text("wrong");set_flag(p,True)
        with self.assertRaisesRegex(Reject,"bytes or modes"):self.c.verify_live()
    def test_unknown_revision_and_extra_path_rejected(self):
        p=self.live/"RELEASE_COMMIT";set_flag(p,False);p.write_text("a"*40+"\n");set_flag(p,True)
        with self.assertRaisesRegex(Reject,"No Workgate admission"):self.c.verify_live()
        set_flag(p,False);p.write_text(self.base+"\n");set_flag(p,True)
        set_flag(self.live,False);(self.live/"extra.py").write_text("unexpected");set_flag(self.live/"extra.py",True);set_flag(self.live,True)
        with self.assertRaisesRegex(Reject,"bytes or modes"):self.c.verify_live()
    def test_dependency_and_unit_drift_rejected(self):
        p=self.dep/"package.py";p.write_text("changed")
        with self.assertRaisesRegex(Reject,"Shared runtime changed"):self.c.verify_live()
        p.write_text("dependency\n");self.unit.write_text("changed")
        with self.assertRaisesRegex(Reject,"configuration changed"):self.c.verify_live()
    def test_forged_legacy_admission_rejected(self):
        p=self.c.admissions/self.base/"receipt.json";p.chmod(0o600)
        r=json.loads(p.read_bytes());r["admitted_at"]+=1;p.write_bytes(canonical(r))
        with self.assertRaisesRegex(Reject,"cannot be reissued"):self.c.verify_live()
    def test_running_service_or_active_work_cannot_activate(self):
        self.c.running=True
        with self.assertRaisesRegex(Reject,"Stop the service"):self.c.activate("unused","unused",self.repo,"unused","unused")
        self.c.running=False
        with closing(sqlite3.connect(self.dbroot/"stage.sqlite3")) as db:
            db.execute("insert into usage_grants values(?)",(int(time.time())+600,));db.commit()
        with self.assertRaisesRegex(Reject,"Active operation"):self.c.activate("unused","unused",self.repo,"unused","unused")
    def accepted(self):
        store,keys=enroll_all(self.root)
        p=fixtures.GateTests.docs_plan(self)
        lock=self.g.freeze(p,self.brief,self.repo)["lock_sha256"]
        (self.repo/"README.md").write_text("synthetic approved document\n")
        head=fixtures.commit(self.repo,"fixture candidate")
        self.assertEqual(self.g.run("fixture",lock,self.repo,"controlled")["status"],"PASS")
        with self.assertRaisesRegex(Reject,"Full acceptance"):self.c.prepare("fixture",lock,self.repo,600)
        check=next(c for c in p["checks"] if c["id"]=="review")
        # Use existing controlled-review fixture structure, sign with the
        # actually enrolled reviewer key and role-specific namespace.
        d=fixtures.GateTests.external_fixture(self,check,"fixture",lock,head,keys["reviewer"])
        self.assertEqual(self.g.import_external("fixture",lock,self.repo,"review",d)["status"],"PASS")
        self.assertEqual(self.g.finish("fixture",lock,self.repo)["decision"],"ACCEPTED")
        approval=self.c.prepare("fixture",lock,self.repo,600)
        return lock,head,keys,approval
    def sign(self,key,path,sig):
        # Method used only by the synthetic external review helper.
        path=Path(path);Path(sig).write_bytes(sign(key,path.read_bytes(),namespace("reviewer"),self.root))
    def approval_files(self,approval,owner):
        p=self.root/"deployment.json";s=self.root/"deployment.sig"
        p.write_bytes(canonical(approval));s.write_bytes(sign(owner,p.read_bytes(),namespace("owner"),self.root));return p,s
    def test_signed_full_gate_and_source_exchange_preserve_state(self):
        lock,head,keys,approval=self.accepted()
        before=tree_digest(self.dbroot,strict=False)
        wrong=copy.deepcopy(approval);wrong["release_tree_sha256"]="0"*64
        a,s=self.approval_files(wrong,keys["owner"])
        with self.assertRaisesRegex(Reject,"exact release tree"):self.c.activate("fixture",lock,self.repo,a,s)
        self.assertEqual(self.c.verify_live()["head"],self.base)
        a,s=self.approval_files(approval,keys["owner"])
        out=self.c.activate("fixture",lock,self.repo,a,s)
        self.assertEqual(out["decision"],"SOURCE_ACTIVATED_SERVICE_STOPPED")
        self.assertEqual(self.c.verify_live()["head"],head)
        self.assertEqual(tree_digest(self.dbroot,strict=False),before)
        transaction=self.c.control/"activations"/out["transaction"]
        self.assertEqual(self.c.marker(transaction/"source"),self.base)
        self.assertEqual(tree_digest(transaction/"state-before",strict=False),before)
        self.assertEqual(self.c.verify_tree(transaction/"source")["kind"],"legacy")
        # Restart admission checks the original authorization timestamp rather
        # than requiring a fresh signature for every ordinary restart.
        self.assertEqual(self.c.admission(head)["kind"],"accepted")
    def accepted_without_keys(self):
        # Actual review command in the frozen plan; no imported PASS XML.
        p=fixtures.GateTests.docs_plan(self)
        review=next(c for c in p["checks"] if c["id"]=="review")
        script=r"""import os, pathlib, xml.etree.ElementTree as E
out=pathlib.Path(os.environ['WORKGATE_ARTIFACTS'])
root=E.Element('testsuite')
source=pathlib.Path('implementation.py').read_text()
document=pathlib.Path('README.md').read_text()
checks={'CW-01':'def route' in source,'CW-02':'parser' in source and 'fetch' in source,
'CW-03':'if x==' in source,'CW-11':bool(document.strip()),'CW-12':document=='synthetic ordinary approval\n'}
for name,ok in checks.items():
 t=E.SubElement(root,'testcase',classname='fixture',name=name)
 if not ok:E.SubElement(t,'failure',message='review assertion failed')
E.ElementTree(root).write(out/'junit.xml',encoding='utf-8')
(out/'review.txt').write_text(repr(checks))
print(checks)
raise SystemExit(0 if all(checks.values()) else 1)
"""
        review["argv"]=["python3","-c",script]
        seal=self.g.freeze(p,self.brief,self.repo)["lock_sha256"]
        (self.repo/"README.md").write_text("synthetic ordinary approval\n")
        head=fixtures.commit(self.repo,"ordinary approval fixture")
        self.assertEqual(self.g.run("fixture",seal,self.repo,"controlled")["status"],"PASS")
        with self.assertRaisesRegex(Reject,"Full acceptance"):self.c.prepare("fixture",seal,self.repo,600)
        run=self.g.run("fixture",seal,self.repo,"review")
        self.assertEqual(run["status"],"PASS",run)
        self.assertEqual(self.g.finish("fixture",seal,self.repo)["decision"],"ACCEPTED")
        approval=self.c.prepare("fixture",seal,self.repo,600)
        return seal,head,approval
    def test_ordinary_chat_approval_complete_activation_without_keys(self):
        # Real Git/tree/sealing/SQLite/exchange, disposable fixture only.
        seal,head,approval=self.accepted_without_keys()
        before=tree_digest(self.dbroot,strict=False)
        self.assertFalse(any(self.g.trust_status().values()))
        a=self.root/"ordinary-approval.json";a.write_bytes(canonical(approval))
        with self.assertRaises(Reject):self.c.activate("fixture",seal,self.repo,a,None)
        self.assertEqual(self.c.marker(self.live),self.base)
        approval["owner_approval"]={"source":"owner-chat","message_ref":"fixture:3","text":"TEST fixture deploy approval","recorded_at":int(time.time())}
        bad=copy.deepcopy(approval);bad["head"]="a"*40;a.write_bytes(canonical(bad))
        with self.assertRaisesRegex(Reject,"does not match"):self.c.activate("fixture",seal,self.repo,a,None)
        bad=copy.deepcopy(approval);bad["release_tree_sha256"]="0"*64;a.write_bytes(canonical(bad))
        with self.assertRaisesRegex(Reject,"exact release tree"):self.c.activate("fixture",seal,self.repo,a,None)
        a.write_bytes(canonical(approval))
        out=self.c.activate("fixture",seal,self.repo,a,None)
        self.assertEqual(out["decision"],"SOURCE_ACTIVATED_SERVICE_STOPPED")
        self.assertEqual(self.c.verify_live()["head"],head)
        self.assertEqual(tree_digest(self.dbroot,strict=False),before)
        self.assertFalse((self.c.admissions/head/"approval.sig").exists())
        self.assertEqual(self.c.admission(head)["kind"],"accepted")
        p=self.c.admissions/head/"approval.json"
        set_flag(p,False);p.chmod(0o600);p.write_bytes(p.read_bytes()+b"\n");p.chmod(0o400);set_flag(p,True)
        with self.assertRaisesRegex(Reject,"approval changed"):self.c.verify_live()

    def test_failure_after_exchange_restores_previous_source(self):
        lock,head,keys,approval=self.accepted();before=tree_digest(self.dbroot,strict=False)
        a,s=self.approval_files(approval,keys["owner"])
        self.c.fail_new_head=head
        with self.assertRaisesRegex(Reject,"Injected post-exchange failure"):self.c.activate("fixture",lock,self.repo,a,s)
        self.assertEqual(self.c.verify_live()["head"],self.base)
        self.assertEqual(tree_digest(self.dbroot,strict=False),before)

if __name__=="__main__":unittest.main(verbosity=2)
