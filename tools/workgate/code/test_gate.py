"""Independent tests of the work gate. All product/provider actions are synthetic.
No keys, requests, production state or paid provider are used.
"""
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from gate import Gate, Reject, canonical, decode, digest, sha, parse_junit, state
from catalog import catalogue, impact_floor

SOURCE=Path(__file__).resolve().parent.parent/"contracts"
# A real assertion runner. Its expected value is independent of the target.
# The fixture produces a JUnit report from actual executed assertions, not an
# example XML supplied to the work gate as proof of product execution.
FIXTURE=r'''
import importlib.util, json, os, pathlib, socket, xml.etree.ElementTree as E
out=pathlib.Path(os.environ["WORKGATE_ARTIFACTS"])
spec=importlib.util.spec_from_file_location("implementation",pathlib.Path("implementation.py"))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
ids=["CW-04","CW-05","CW-06","CW-07","CW-08","CW-09","CW-10","TASK-001"]
root=E.Element("testsuite");failed=0
for ident in ids:
    t=E.SubElement(root,"testcase",classname="fixture",name=ident)
    try:
        assert os.geteuid()==65534
        assert m.route("wb")=="parser"
        assert m.route("ordinary")=="fetch"
        assert os.environ.get("DEEPSEEK_API_KEY") is None
        s=socket.socket();s.settimeout(.2)
        assert s.connect_ex(("192.0.2.1",443))!=0
        s.close()
    except AssertionError as e:
        failed+=1;E.SubElement(t,"failure",message="route or isolation invariant").text=str(e)
root.set("tests",str(len(ids)));root.set("failures",str(failed));root.set("errors","0");root.set("skipped","0")
E.ElementTree(root).write(out/"junit.xml",encoding="utf-8")
for p in ["input","output","state","metrics"]:
    (out/(p+".txt")).write_text(json.dumps({"fixture":True,"actual":m.route("wb"),"assertions":len(ids)}))
print("executed",len(ids),"assertions; failures",failed)
raise SystemExit(1 if failed else 0)
'''
def command(*args,cwd=None):
    return subprocess.run(args,cwd=cwd,check=True,capture_output=True,text=True).stdout.strip()
def commit(repo,message):
    command("git","add","-A",cwd=repo)
    command("git","-c","user.name=Workgate Test","-c","user.email=fixture@example.invalid","commit","-qm",message,cwd=repo)
    return command("git","rev-parse","HEAD",cwd=repo)
def make_repo(root):
    r=root/"repo";r.mkdir()
    command("git","init","-q",cwd=r)
    (r/"implementation.py").write_text('def route(x):\n    return "fetch"\n')
    (r/"check.py").write_text(FIXTURE)
    commit(r,"base with reproduced bug")
    return r
def make_plan(g,profiles=("full",),task="fixture"):
    req=g.catalogue(list(profiles))
    req["TASK-001"]={"methods":["controlled"]}
    checks=[]
    for i,r in req.items():
        for method in r["methods"]:
            phase="mutation" if method=="mutation" else "candidate"
            c={"id":"c-"+i+"-"+method,"method":method,"phase":phase,"argv":["python3","check.py"],"timeout":20,
               "cases":[{"name":"fixture::"+i+"-"+method,"requirement":i,"expect":"fail" if phase=="mutation" else "pass"}],
               "artifacts":{"state":"state.txt","input":"input.txt","output":"output.txt","metrics":"metrics.txt","review":"review.txt","wire":"wire.txt","finance":"finance.txt","result":"result.txt"}}
            if phase=="mutation":
                control=copy.deepcopy(c);control.update(id="control-"+i,method="controlled",phase="candidate")
                control["cases"][0]["expect"]="pass";c["control"]=control["id"];checks.append(control)
            checks.append(c)
    return {"task_id":task,"work_kind":"feature","profiles":list(profiles),"task_requirements":[{"id":"TASK-001","first_line":1,"last_line":1,"expected":"exact route and evidence","methods":["controlled"]}],"checks":checks}

class GateTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="workgate-test-")
        self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        shutil.copytree(SOURCE,self.root/"contracts")
        self.g=Gate(self.root);self.repo=make_repo(self.root)
        self.brief=self.root/"brief.txt";self.brief.write_text("Route all sources correctly.\n")
    def plan(self):return make_plan(self.g,("full",))
    def freeze(self,plan=None):return self.g.freeze(plan or self.plan(),self.brief,self.repo)
    def test_source_catalogue_and_exact_original_count(self):
        r=self.g.catalogue(["cards"]);mc=[x for x in r.values() if x["source"]=="MC002.csv"]
        self.assertEqual(len(mc),375)
        self.assertEqual(len([x for x in mc if x["id"].startswith("NEG-")]),79)
        self.assertEqual(len([x for x in mc if x["parent"]]),172)
        self.assertEqual(len(set(x["parent"] for x in mc if x["parent"])),58)
        self.assertEqual(len(self.g.catalogue(["full"])),953)
    def test_mutated_source_fails(self):
        p=self.root/"contracts/MC002.csv";p.write_bytes(p.read_bytes()+b"\n")
        with self.assertRaisesRegex(ValueError,"Trusted source changed"):self.g.catalogue(["cards"])
    def test_one_missing_requirement_rejects_before_development(self):
        p=self.plan();p["checks"]=[c for c in p["checks"] if c["cases"][0]["requirement"]!="NEG-01"]
        with self.assertRaisesRegex(Reject,"NEG-01"):self.freeze(p)
        self.assertFalse((self.root/"runs/fixture").exists())
    def test_all_375_cannot_be_replaced_by_partial_checks(self):
        p=make_plan(self.g,("cards",));p["checks"]=p["checks"][:13]
        with self.assertRaisesRegex(Reject,"Uncovered mandatory requirements"):self.freeze(p)
    def test_empty_plan(self):
        p=self.plan();p["checks"]=[]
        with self.assertRaisesRegex(Reject,"No planned checks"):self.freeze(p)
    def test_unmapped_task_line(self):
        self.brief.write_text("Route correctly.\nAlso verify automatic monitoring.\n")
        with self.assertRaisesRegex(Reject,"Unmapped original task lines"):self.freeze()
    def test_duplicate_check(self):
        p=self.plan();p["checks"].append(copy.deepcopy(p["checks"][0]))
        with self.assertRaisesRegex(Reject,"Duplicate check"):self.freeze(p)
    def test_duplicate_json_key(self):
        with self.assertRaisesRegex(Reject,"Duplicate JSON key"):decode(b'{"id":1,"id":2}')
    def test_duplicate_assertion_across_requirements(self):
        p=self.plan();p["checks"][1]["cases"][0]["name"]=p["checks"][0]["cases"][0]["name"]
        with self.assertRaisesRegex(Reject,"cannot substitute"):self.freeze(p)
    def test_frozen_task_cannot_be_replaced(self):
        self.freeze()
        with self.assertRaisesRegex(Reject,"already frozen"):self.freeze()
    def test_wrong_lock(self):
        self.freeze()
        with self.assertRaisesRegex(Reject,"Frozen contract changed"):self.g.verify("fixture","0"*64,self.repo)
    def test_original_brief_tamper(self):
        r=self.freeze();p=self.root/"runs/fixture/brief.txt";p.chmod(0o600);p.write_text("Different task")
        with self.assertRaisesRegex(Reject,"Original task changed"):self.g.verify("fixture",r["lock_sha256"],self.repo)
    def test_missing_evidence_blocks_release(self):
        r=self.freeze();o=self.g.verify("fixture",r["lock_sha256"],self.repo)
        self.assertEqual(o["decision"],"NOT_ACCEPTED");self.assertEqual(o["mandatory"],954);self.assertEqual(o["counts"]["PASS"],0)
    def test_dirty_candidate(self):
        r=self.freeze();(self.repo/"implementation.py").write_text("x=1")
        with self.assertRaisesRegex(Reject,"Dirty candidate"):self.g.verify("fixture",r["lock_sha256"],self.repo)
    def test_document_scope_cannot_hide_product_diff(self):
        p=make_plan(self.g,("documents",));r=self.freeze(p)
        (self.repo/"implementation.py").write_text("x=2");commit(self.repo,"product change")
        with self.assertRaisesRegex(Reject,"exceed frozen scope"):self.g.verify("fixture",r["lock_sha256"],self.repo)
    def test_profile_impact_floor(self):
        self.assertEqual(impact_floor(["products/harness-platform/platform_core/purchase_batches.py"]),{"cards"})
        self.assertEqual(impact_floor(["products/harness-platform/native/chat-worker.mjs"]),{"full"})
        self.assertEqual(impact_floor(["docs/ACCEPTANCE.md"]),set())
    def test_empty_xml_and_skipped_and_errors(self):
        with self.assertRaisesRegex(Reject,"Empty test report"):parse_junit(b"<testsuite/>")
        c={"phase":"candidate","cases":[{"name":"c::t","expect":"pass"}]}
        for tag in ("skipped","error","failure"):
            with self.subTest(tag=tag),self.assertRaisesRegex(Reject,"outcomes differ"):
                self.g.verify_cases(c,("<testsuite><testcase classname='c' name='t'><"+tag+"/></testcase></testsuite>").encode(),0)
    def test_bad_mutation_must_be_real_assertion_failure(self):
        c={"phase":"mutation","cases":[{"name":"c::t","expect":"fail"}]}
        for xml,rc in [(b"<testsuite><testcase classname='c' name='t'/></testsuite>",1),
                       (b"<testsuite><testcase classname='c' name='t'><error/></testcase></testsuite>",1),
                       (b"<testsuite><testcase classname='c' name='t'><failure/></testcase></testsuite>",0)]:
            with self.assertRaises(Reject):self.g.verify_cases(c,xml,rc)
    def test_live_not_substituted_by_offline_runner(self):
        r=self.freeze();d=self.g.locked("fixture",r["lock_sha256"])[1]
        c=next(c for c in d["task"]["checks"] if c["method"]=="live_model")
        with self.assertRaisesRegex(Reject,"actual external evidence"):self.g.run("fixture",r["lock_sha256"],self.repo,c["id"])
    def test_missing_owner_key_rejects(self):
        with self.assertRaisesRegex(Reject,"No trusted owner"):self.g.signature("owner",b"x",b"x")
    def test_invalid_signed_external_rejected(self):
        r=self.freeze();d=self.g.locked("fixture",r["lock_sha256"])[1]
        c=next(c for c in d["task"]["checks"] if c["method"]=="review")
        s=self.root/"external";s.mkdir();(s/"attestation.json").write_text("{}");(s/"signature.bin").write_bytes(b"x")
        with self.assertRaisesRegex(Reject,"No trusted reviewer"):self.g.import_external("fixture",r["lock_sha256"],self.repo,c["id"],s)
    def test_release_before_acceptance_rejected(self):
        r=self.freeze()
        with self.assertRaisesRegex(Reject,"Mandatory acceptance"):self.g.deploy_check("fixture",r["lock_sha256"],self.repo,"unused","unused","production")

    @unittest.skipUnless(os.geteuid()==0 and all(shutil.which(x) for x in ("unshare","ip","setpriv")),"requires isolated Linux root test runner")
    def test_real_runner_detects_bug_and_accepts_fix_and_rejects_mutation_and_stale_evidence(self):
        # Full catalogue is frozen, not replaced by this small fixture. One
        # real test group is exercised; all other rows correctly remain open.
        p=self.plan()
        ids=["CW-04","CW-05","CW-06","CW-07","CW-08","CW-09","CW-10","TASK-001"]
        p["checks"]=[c for c in p["checks"] if c["cases"][0]["requirement"] not in ids]
        # One combined fixture command returns eight distinct actual testcases.
        cases=[{"name":"fixture::"+i,"requirement":i,"expect":"pass"} for i in ids]
        arts={x:x+".txt" for x in ("input","output","state","metrics")}
        good={"id":"fixture-control","method":"controlled","phase":"candidate","argv":["python3","check.py"],"timeout":20,"cases":cases,"artifacts":arts}
        # To exercise the same assertions with different method labels, the
        # independent contract uses a distinct suite invocation for each
        # method. For this gate test, use one custom requirement that covers
        # the real group, and leave the standard method-specific checks open.
        p=self.plan()
        p["checks"]=[c for c in p["checks"] if c["cases"][0]["requirement"]!="TASK-001"]
        good["cases"]=[{"name":"fixture::"+i,"requirement":"TASK-001","expect":"pass"} for i in ids]
        bad=copy.deepcopy(good);bad.update(id="fixture-base",phase="base",control=good["id"])
        for c in bad["cases"]:c["expect"]="fail"
        mutation=copy.deepcopy(bad);mutation.update(id="fixture-mutation",phase="mutation",method="mutation")
        p["checks"] += [good,bad,mutation]
        p["work_kind"]="fix";p["defects"]=["TASK-001"]
        r=self.freeze(p);seal=r["lock_sha256"]
        a=self.g.run("fixture",seal,self.repo,"fixture-base")
        self.assertEqual(a["status"],"PASS",a)
        (self.repo/"implementation.py").write_text('def route(x):\n    return "parser" if x=="wb" else "fetch"\n')
        head=commit(self.repo,"fixed shared route")
        b=self.g.run("fixture",seal,self.repo,"fixture-control")
        self.assertEqual(b["status"],"PASS",b)
        (self.repo/"implementation.py").write_text('def route(x):\n    return "fetch"\n')
        mutant=commit(self.repo,"deliberate mutation")
        c=self.g.run("fixture",seal,self.repo,"fixture-mutation",head)
        self.assertEqual(c["status"],"PASS",c)
        command("git","checkout","-q",head,cwd=self.repo)
        o=self.g.verify("fixture",seal,self.repo)
        self.assertEqual(o["checks"]["fixture-control"],"PASS")
        self.assertEqual(o["checks"]["fixture-mutation"],"PASS")
        self.assertEqual(o["criteria"]["TASK-001"]["status"],"PASS")
        self.assertEqual(o["decision"],"NOT_ACCEPTED")
        e=self.root/"runs/fixture/evidence"/b["run_id"]/"junit.data"
        e.chmod(0o600);e.write_bytes(e.read_bytes()+b"\n")
        o=self.g.verify("fixture",seal,self.repo)
        self.assertEqual(o["checks"]["fixture-control"],"FAIL")
        command("git","checkout","-q",mutant,cwd=self.repo)
        o=self.g.verify("fixture",seal,self.repo)
        self.assertEqual(o["checks"]["fixture-control"],"NOT_RUN")
        self.assertEqual(o["decision"],"NOT_ACCEPTED")


    def docs_plan(self,task="fixture"):
        req=self.g.catalogue(["documents"])
        req["TASK-001"]={"methods":["controlled"]}
        checks=[]
        for method in ("controlled","review"):
            cases=[{"name":"fixture::"+i,"requirement":i,"expect":"pass"} for i,r in req.items() if method in r["methods"]]
            checks.append({"id":method,"method":method,"phase":"candidate","argv":["python3","check.py"] if method=="controlled" else [],
                           "timeout":20,"cases":cases,"artifacts":{x:x+".txt" for x in (("input","output","state","metrics") if method=="controlled" else ("review",))}})
        return {"task_id":task,"work_kind":"documents","profiles":["documents"],"task_requirements":[{"id":"TASK-001","first_line":1,"last_line":1,"expected":"correct route fixture","methods":["controlled"]}],"checks":checks}
    def correct_base(self):
        (self.repo/"implementation.py").write_text('def route(x):\n    return "parser" if x=="wb" else "fetch"\n')
        return commit(self.repo,"fixture setup before document task")
    def keys(self):
        # These private keys are temporary test fixtures, never installed in
        # the real gate's trusted key directory.
        self.g.keys.mkdir()
        keys={}
        for name in ("owner","reviewer","live-runner"):
            p=self.root/(name+".key")
            command("openssl","genpkey","-algorithm","RSA","-pkeyopt","rsa_keygen_bits:2048","-out",str(p))
            command("openssl","pkey","-in",str(p),"-pubout","-out",str(self.g.keys/(name+".pem")))
            keys[name]=p
        return keys
    def sign(self,key,path,sig):
        command("openssl","dgst","-sha256","-sign",str(key),"-out",str(sig),str(path))
    def external_fixture(self,check,task,seal,head,signing_key,owner_key=None,expired=False):
        # A controlled external-runner contract test, NOT a live API test.
        d=self.root/("external-"+check["id"]);d.mkdir()
        xml=ET.Element("testsuite")
        for c in check["cases"]:
            cls,name=c["name"].split("::",1)
            ET.SubElement(xml,"testcase",classname=cls,name=name)
        ET.ElementTree(xml).write(d/"junit.xml",encoding="utf-8")
        (d/"stdout.log").write_text("Synthetic signature contract test; no provider call.")
        for role,path in check["artifacts"].items():
            (d/path).write_text("Synthetic fixture "+role)
        now=int(time.time())
        att={"schema":"core-work-external/1","task":task,"lock_sha256":seal,"check_id":check["id"],"head":head,"method":check["method"],
             "check_sha256":sha(canonical(check)),"started":now,"finished":now,"returncode":0,"reviewer":"TEST ONLY",
             "files":{role:digest(d/path) for role,path in {"junit":"junit.xml","stdout":"stdout.log",**check["artifacts"]}.items()}}
        if owner_key:
            auth={"purpose":"live_test","lock_sha256":seal,"check_id":check["id"],"head":head,"expires":now-1 if expired else now+60,"budget":"0 fixture units","provider":"synthetic"}
            (d/"authorization.json").write_bytes(canonical(auth))
            self.sign(owner_key,d/"authorization.json",d/"authorization.sig")
            att["authorization_sha256"]=digest(d/"authorization.json")
        (d/"attestation.json").write_bytes(canonical(att))
        self.sign(signing_key,d/"attestation.json",d/"signature.bin")
        return d
    def test_fix_cannot_skip_original_negative_reproduction(self):
        p=self.plan();p["work_kind"]="fix";p["defects"]=["TASK-001"]
        with self.assertRaisesRegex(Reject,"lacks reproducible baseline failure"):self.freeze(p)
    def test_single_active_work_contract(self):
        self.freeze()
        with self.assertRaisesRegex(Reject,"Another work contract"):self.freeze(make_plan(self.g,("full",),task="second"))
    def test_extra_source_must_be_mapped_and_preserved(self):
        p=self.plan();supp=self.root/"attached.txt";supp.write_text("All price notifications must be tested.")
        p["sources"]=[{"id":"supp","path":str(supp),"sha256":digest(supp)}]
        with self.assertRaisesRegex(Reject,"Unmapped original task lines"):self.freeze(p)
        p["task_requirements"].append({"id":"TASK-002","source":"supp","first_line":1,"last_line":1,"expected":"notification correctly tested","methods":["controlled"]})
        c=copy.deepcopy(p["checks"][0]);c.update(id="extra",method="controlled",argv=["python3","check.py"])
        c["cases"]=[{"name":"fixture::additional","requirement":"TASK-002","expect":"pass"}];p["checks"].append(c)
        r=self.freeze(p);self.assertEqual(r["mandatory"],955)
        supp.write_text("Mutable source changed after freeze.")
        self.g.locked("fixture",r["lock_sha256"])
        q=self.root/"runs/fixture/source-supp.txt";q.chmod(0o600);q.write_text("tampered")
        with self.assertRaisesRegex(Reject,"source digest mismatch"):self.g.locked("fixture",r["lock_sha256"])
    def test_extension_cannot_drop_prior_requirement_or_check(self):
        p=self.plan();r=self.freeze(p);parent={"task":"fixture","lock_sha256":r["lock_sha256"]}
        q=copy.deepcopy(p);q["task_id"]="revision2";q["task_requirements"][0]["expected"]="Weaker requirement"
        with self.assertRaisesRegex(Reject,"weakened original requirement"):self.g.freeze(q,self.brief,self.repo,parent)
        q=copy.deepcopy(p);q["task_id"]="revision2";q["checks"][0]["timeout"]+=1
        with self.assertRaisesRegex(Reject,"weakened original test"):self.g.freeze(q,self.brief,self.repo,parent)
    def test_wrong_initial_product_base(self):
        (self.root/"production-base-path.txt").write_text(str(self.root/"release"))
        (self.root/"release").write_text("a"*40)
        with self.assertRaisesRegex(Reject,"verified live baseline"):self.freeze()
    def test_active_work_cannot_be_closed_with_open_rows(self):
        r=self.freeze()
        with self.assertRaisesRegex(Reject,"Mandatory acceptance"):self.g.finish("fixture",r["lock_sha256"],self.repo)
        self.assertEqual(self.g.active()["task"],"fixture")
    @unittest.skipUnless(os.geteuid()==0 and all(shutil.which(x) for x in ("unshare","ip","setpriv","openssl")),"requires Linux isolation and OpenSSL")
    def test_positive_complete_gate_review_finish_and_exact_deploy_authorization(self):
        self.correct_base();p=self.docs_plan();r=self.freeze(p);seal=r["lock_sha256"]
        (self.repo/"README.md").write_text("Documentation result.\n");head=commit(self.repo,"document candidate")
        result=self.g.run("fixture",seal,self.repo,"controlled")
        self.assertEqual(result["status"],"PASS",result)
        self.assertEqual(self.g.verify("fixture",seal,self.repo)["decision"],"NOT_ACCEPTED")
        keys=self.keys();review=next(c for c in p["checks"] if c["id"]=="review")
        evidence=self.external_fixture(review,"fixture",seal,head,keys["reviewer"])
        result=self.g.import_external("fixture",seal,self.repo,"review",evidence)
        self.assertEqual(result["status"],"PASS")
        report=self.g.finish("fixture",seal,self.repo)
        self.assertEqual(report["decision"],"ACCEPTED");self.assertEqual(report["counts"]["PASS"],13)
        self.assertIsNone(self.g.active())
        auth={"purpose":"deploy","task":"fixture","lock_sha256":seal,"head":head,"report_sha256":sha(canonical(report)),"target":"synthetic","expires":int(time.time())+60}
        body=self.root/"deploy.json";sig=self.root/"deploy.sig";body.write_bytes(canonical(auth));self.sign(keys["owner"],body,sig)
        with self.assertRaisesRegex(Reject,"does not match"):self.g.deploy_check("fixture",seal,self.repo,body,sig,"production")
        self.assertEqual(self.g.deploy_check("fixture",seal,self.repo,body,sig,"synthetic")["decision"],"AUTHORIZED")
        body.write_bytes(canonical({**auth,"expires":int(time.time())-1}));self.sign(keys["owner"],body,sig)
        with self.assertRaisesRegex(Reject,"does not match"):self.g.deploy_check("fixture",seal,self.repo,body,sig,"synthetic")
        body.write_bytes(canonical(auth));sig.write_bytes(b"forged")
        with self.assertRaisesRegex(Reject,"Invalid owner signature"):self.g.deploy_check("fixture",seal,self.repo,body,sig,"synthetic")
        self.assertTrue((self.root/"runs/fixture/accepted.json").is_file())
    @unittest.skipUnless(os.geteuid()==0 and all(shutil.which(x) for x in ("unshare","ip","setpriv")),"requires isolated runner")
    def test_extension_reuses_only_same_revision_evidence(self):
        self.correct_base();p=self.docs_plan();r=self.freeze(p);seal=r["lock_sha256"]
        (self.repo/"README.md").write_text("Candidate\n");commit(self.repo,"docs")
        self.assertEqual(self.g.run("fixture",seal,self.repo,"controlled")["status"],"PASS")
        q=copy.deepcopy(p);q["task_id"]="revision2";q["task_requirements"].append({"id":"TASK-002","first_line":1,"last_line":1,"expected":"additional assertion","methods":["controlled"]})
        q["checks"].append({"id":"extra","method":"controlled","phase":"candidate","argv":["python3","check.py"],"timeout":20,"cases":[{"name":"fixture::new","requirement":"TASK-002","expect":"pass"}],"artifacts":{"state":"state.txt"}})
        new=self.g.freeze(q,self.brief,self.repo,{"task":"fixture","lock_sha256":seal})
        o=self.g.verify("revision2",new["lock_sha256"],self.repo)
        self.assertEqual(o["checks"]["controlled"],"PASS")
        self.assertEqual(o["criteria"]["TASK-002"]["status"],"NOT_RUN")
        self.assertEqual(o["decision"],"NOT_ACCEPTED")
        self.assertTrue(o["evidence"]["controlled"].startswith("fixture/"))
        (self.repo/"README.md").write_text("New candidate\n");commit(self.repo,"changed SHA")
        o=self.g.verify("revision2",new["lock_sha256"],self.repo)
        self.assertEqual(o["checks"]["controlled"],"NOT_RUN")
    def test_live_evidence_requires_current_signed_owner_budget(self):
        r=self.freeze();seal=r["lock_sha256"];head=state(self.repo)[1]
        p=self.g.locked("fixture",seal)[1]["task"]
        check=next(c for c in p["checks"] if c["method"]=="live_model")
        keys=self.keys();src=self.external_fixture(check,"fixture",seal,head,keys["live-runner"],keys["owner"],expired=True)
        with self.assertRaisesRegex(Reject,"Live test not authorized"):self.g.import_external("fixture",seal,self.repo,check["id"],src)
        with self.assertRaisesRegex(Reject,"Live test not authorized"):
            self.g.live_check("fixture",seal,self.repo,check["id"],src/"authorization.json",src/"authorization.sig")
        # Correctly signed synthetic authorization tests verification, not real external access.
        auth=json.loads((src/"authorization.json").read_text());auth["expires"]=int(time.time())+60
        (src/"authorization.json").write_bytes(canonical(auth));self.sign(keys["owner"],src/"authorization.json",src/"authorization.sig")
        att=json.loads((src/"attestation.json").read_text());att["authorization_sha256"]=digest(src/"authorization.json")
        (src/"attestation.json").write_bytes(canonical(att));self.sign(keys["live-runner"],src/"attestation.json",src/"signature.bin")
        self.assertEqual(self.g.live_check("fixture",seal,self.repo,check["id"],src/"authorization.json",src/"authorization.sig")["decision"],"LIVE_AUTHORIZED")
        self.assertEqual(self.g.import_external("fixture",seal,self.repo,check["id"],src)["status"],"PASS")
        self.assertEqual(self.g.verify("fixture",seal,self.repo)["checks"][check["id"]],"PASS")
        self.assertEqual(self.g.verify("fixture",seal,self.repo)["decision"],"NOT_ACCEPTED")
    def test_ordinary_live_approval_requires_pre_execution_record_and_actual_origin(self):
        r=self.freeze();seal=r["lock_sha256"];head=state(self.repo)[1]
        plan=self.g.locked("fixture",seal)[1]["task"]
        check=next(c for c in plan["checks"] if c["method"]=="live_model")
        src=self.root/"unsigned-live-fixture";src.mkdir()
        import xml.etree.ElementTree as ET
        xml=ET.Element("testsuite")
        for case in check["cases"]:
            cls,name=case["name"].split("::",1);ET.SubElement(xml,"testcase",classname=cls,name=name)
        ET.ElementTree(xml).write(src/"junit.xml",encoding="utf-8")
        (src/"stdout.log").write_text("Controlled approval contract fixture; not a real provider call.")
        for role,path in check["artifacts"].items():(src/path).write_text("Controlled fixture "+role)
        now=int(time.time())
        auth={"purpose":"live_test","lock_sha256":seal,"check_id":check["id"],"head":head,"expires":now+60,"budget":"0 test units","provider":"synthetic",
              "owner_approval":{"source":"owner-chat","message_ref":"fixture:owner:1","text":"TEST fixture approval only","recorded_at":now}}
        (src/"authorization.json").write_bytes(canonical(auth))
        att={"schema":"core-work-external/1","task":"fixture","lock_sha256":seal,"check_id":check["id"],"head":head,"method":check["method"],
             "check_sha256":sha(canonical(check)),"started":now,"finished":now,"returncode":0,"reviewer":"TEST ONLY","origin":"synthetic",
             "authorization_sha256":digest(src/"authorization.json"),"files":{role:digest(src/path) for role,path in {"junit":"junit.xml","stdout":"stdout.log",**check["artifacts"]}.items()}}
        (src/"attestation.json").write_bytes(canonical(att))
        with self.assertRaisesRegex(Reject,"provenance"):self.g.import_external("fixture",seal,self.repo,check["id"],src)
        # Exercise the live-import protocol with synthetic evidence in a disposable
        # gate only; never a live provider PASS in the actual project.
        att["origin"]="actual-live-run";(src/"attestation.json").write_bytes(canonical(att))
        with self.assertRaisesRegex(Reject,"pre-execution owner approval"):self.g.import_external("fixture",seal,self.repo,check["id"],src)
        self.assertEqual(self.g.live_check("fixture",seal,self.repo,check["id"],src/"authorization.json",None)["authorization"],"owner-chat-record")
        att["started"]=att["finished"]=int(time.time());(src/"attestation.json").write_bytes(canonical(att))
        self.assertEqual(self.g.import_external("fixture",seal,self.repo,check["id"],src)["status"],"PASS")
        report=self.g.verify("fixture",seal,self.repo)
        self.assertEqual(report["evidence_origins"][check["id"]],"operator-recorded-external")
        self.assertFalse(report["independent_external_audit_claimed"])
        self.assertEqual(report["decision"],"NOT_ACCEPTED")
    def test_ordinary_approval_record_must_exist_and_not_be_future_dated(self):
        now=int(time.time())
        with self.assertRaises(Reject):self.g.owner_authorization(canonical({"purpose":"deploy"}))
        a={"purpose":"deploy","owner_approval":{"source":"owner-chat","message_ref":"fixture:2","text":"TEST only","recorded_at":now+60}}
        with self.assertRaisesRegex(Reject,"Explicit owner instruction"):self.g.owner_authorization(canonical(a))
        a["owner_approval"]["recorded_at"]=now
        self.assertEqual(self.g.owner_authorization(canonical(a)),a)
        with self.assertRaisesRegex(Reject,"No trusted owner"):self.g.owner_authorization(canonical(a),b"bad")

    def test_abandon_needs_owner_signature_and_keeps_not_accepted_history(self):
        r=self.freeze();seal=r["lock_sha256"];keys=self.keys()
        p=self.root/"abandon.json";s=self.root/"abandon.sig"
        p.write_bytes(canonical({"purpose":"abandon","task":"fixture","lock_sha256":seal,"reason":"Synthetic blocker","expires":int(time.time())+60}))
        self.sign(keys["owner"],p,s)
        out=self.g.abandon("fixture",seal,p,s)
        self.assertEqual(out["decision"],"ABANDONED_NOT_ACCEPTED");self.assertIsNone(self.g.active())
        self.assertTrue((self.root/"runs/fixture/lock.json").is_file())
        self.assertTrue((self.root/"runs/fixture/abandoned.json").is_file())

if __name__=="__main__":unittest.main(verbosity=2)
