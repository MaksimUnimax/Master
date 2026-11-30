"""Whole available return collections and explicit Ozon identifier domains."""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from platform_core import market_quantity as q
from platform_core import podmasterye_market_analytics as analytics
from tests import test_market_quantity_runtime as runtime
from tests import test_podmasterye_market_analytics as facts
from tests.fixtures import market_quantity_cases as fixtures


class AvailableCollections(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=runtime.Runtime.asyncSetUp
    asyncTearDown=runtime.Runtime.asyncTearDown
    create=runtime.Runtime.create
    job=runtime.Runtime.job
    step=runtime.Runtime.step
    finish=runtime.Runtime.finish

    async def test_new_scope_keeps_bounded_cursor_and_cooldown_and_uses_one_distinct_job(self):
        for tid in ("OZ-04","YM-04"):
            with self.subTest(template=tid):
                old,cid,sid=self.create(tid)
                with self.identity._write() as db:
                    gid=q.ensure_group(db,self.ws,sid,purpose="initial",now=self.clock())
                    cp={"cursor":123,"report_id":"preserved-report"}
                    db.execute("UPDATE market_data_tasks SET state='waiting_retry',due=?,checkpoint=?,step=5,context=? WHERE id=?",
                        (self.clock()+120,q.encode(cp),q.encode({"history_discovery":True,"group_id":gid}),old))
                    db.execute("UPDATE market_data_schedule SET initial_version=1,next_due=? WHERE store=?",(self.clock()+86400,sid))
                before=self.job(old);http=len(self.lab.events)
                self.assertEqual(self.backend.maintenance_once(),1)
                current=self.identity._db.execute("SELECT id,sku,since,until FROM market_data_tasks WHERE store=? AND source=? AND id<>?",(sid,tid,old)).fetchall()
                self.assertEqual(len(current),1);self.assertEqual(current[0][1:],("all_available","",""))
                self.assertEqual(self.job(old),before);self.assertEqual(len(self.lab.events),http)
                self.assertEqual(self.backend.maintenance_once(),0)
                with self.identity._write() as db:
                    selected=q._request_window(db,q.selected_stores(db,self.ws,sid)[0],tid,"2026-01-01","2026-01-31",reason="user",group_id=gid)
                self.assertEqual(len(selected),2)
                self.assertNotIn(current[0][0],selected)
                self.assertEqual([(self.job(item)["since"],self.job(item)["until"]) for item in selected],
                                 [("2026-01-01","2026-01-30"),("2026-01-31","2026-01-31")])
                # A 31-day request may use more than one provider-sized window;
                # every returned job must have a calendar proof scope.
                self.assertTrue(all(self.job(item)["sku"]=="" for item in selected))
                self.assertEqual(self.job(current[0][0])["step"],0)

    async def test_existing_manual_full_job_joins_initial_history_without_restarting(self):
        jid,_,sid=self.create("OZ-04",context={"from":"","to":"","history_enumeration":"all_available"})
        with self.identity._write() as db:
            db.execute("UPDATE market_data_tasks SET state='waiting_retry',due=?,checkpoint=?,step=4 WHERE id=?",
                       (self.clock()+3600,q.encode({"cursor":8001}),jid))
            db.execute("UPDATE market_data_schedule SET initial_version=1,next_due=? WHERE store=?",(self.clock()+86400,sid))
        before=self.job(jid)
        self.assertEqual(self.backend.maintenance_once(),1)
        self.assertEqual(self.job(jid),before)
        self.assertEqual(self.identity._db.execute("SELECT count(*) FROM market_data_group_tasks link JOIN market_data_groups g ON g.id=link.group_id WHERE task_id=? AND g.purpose='initial'",(jid,)).fetchone()[0],1)
        self.assertEqual(self.backend.maintenance_once(),0)

    async def test_new_store_seeds_both_collection_and_dated_return_coverage(self):
        for tid in ("OZ-04","YM-04"):
            with self.subTest(template=tid):
                full,_,sid=self.create(tid,context={"from":"","to":"","history_enumeration":"all_available"})
                provider=self.job(full)["provider"]
                with patch.dict(q.TEMPLATES,{provider:(tid,)}),self.identity._write() as db:
                    self.backend.seed(db,q.selected_stores(db,self.ws,sid)[0])
                jobs=self.identity._db.execute("SELECT id,since,until,sku,context FROM market_data_tasks WHERE store=? AND source=?",(sid,tid)).fetchall()
                self.assertEqual(len(jobs),2)
                dated=next(row for row in jobs if row[3]=="")
                end=q.today(self.clock())-q.timedelta(days=1)
                self.assertEqual((dated[1],dated[2]),(str(end-q.timedelta(days=29)),str(end)))
                self.assertNotIn("history_discovery",json.loads(dated[4]))
                self.assertEqual((await self.finish(dated[0]))["state"],"ready")
                with q.local(self.identity._db,self.ws,provider) as db:
                    proof=db.execute("SELECT body FROM quantity_coverage WHERE store=? AND source=? AND since=? AND until=?",(sid,tid,dated[1],dated[2])).fetchone()
                    self.assertTrue(json.loads(proof[0])["complete"])

    async def test_addressed_lookup_inherits_later_attached_initial_group_and_stop(self):
        jid,_,sid=self.create("OZ-04",context={"from":"","to":"","history_enumeration":"all_available"})
        with self.identity._write() as db:
            db.execute("UPDATE market_data_schedule SET initial_version=1,next_due=? WHERE store=?",(self.clock()+86400,sid))
        self.assertEqual(self.backend.maintenance_once(),1)
        self.assertNotIn("group_id",json.loads(self.job(jid)["context"]))
        self.assertEqual((await self.finish(jid))["state"],"ready")
        group=self.identity._db.execute("SELECT id FROM market_data_groups WHERE source=? AND purpose='initial'",(sid,)).fetchone()[0]
        lookup=self.identity._db.execute("SELECT id FROM market_data_tasks WHERE store=? AND source='OZ-05'",(sid,)).fetchone()[0]
        self.assertEqual(self.identity._db.execute("SELECT task_id FROM market_data_group_tasks WHERE group_id=? AND task_id=?",(group,lookup)).fetchone(),(lookup,))
        with self.identity._write() as db:q.market_sync_control(db,self.ws,group,"stop")
        self.assertEqual(self.job(lookup)["state"],"stopped")
        self.assertIsNone(self.backend.claim(job_id=lookup))

    async def test_reverification_reuses_collected_wb_year_and_only_adds_uncovered_days(self):
        _,_,sid=self.create("WB-03")
        with patch.dict(q.TEMPLATES,{"wb":("WB-03",)}):
            with self.identity._write() as db:
                self.backend.seed(db,q.selected_stores(db,self.ws,sid)[0])
                db.execute("UPDATE market_data_tasks SET state='ready',checkpoint=? WHERE store=? AND source='WB-03'",
                           (q.encode({"complete":True}),sid))
            before={r[0]:r for r in self.identity._db.execute("SELECT * FROM market_data_tasks WHERE store=? AND source='WB-03'",(sid,))}
            previous_end=q.today(self.clock())-q.timedelta(days=1)
            self.clock.advance(self.clock()+2*86400)
            with self.identity._write() as db:self.backend.seed(db,q.selected_stores(db,self.ws,sid)[0])
            after={r[0]:r for r in self.identity._db.execute("SELECT * FROM market_data_tasks WHERE store=? AND source='WB-03'",(sid,))}
            self.assertEqual({k:after[k] for k in before},before)
            added=[self.job(jid) for jid in set(after)-set(before)]
            initial=[j for j in added if json.loads(j["context"]).get("reason")=="initial"]
            self.assertEqual([(j["since"],j["until"]) for j in initial],
                             [(str(previous_end+q.timedelta(days=1)),str(previous_end+q.timedelta(days=2)))])
            self.assertEqual(len(added),3)  # The two explicit indivisible-interval edges are preserved separately.

    async def test_shifted_wb04_seed_and_continuation_do_not_replay_completed_history(self):
        _,cid,sid=self.create("WB-04")
        old_end=q.today(self.clock())-q.timedelta(days=1)
        with self.identity._write() as db:
            gid=q.ensure_group(db,self.ws,sid,purpose="initial",now=self.clock())
            context={"history_discovery":True,"history_boundary":"2024-01-29","group_id":gid}
            for a,b in q.windows("WB-04","2024-01-29",str(old_end)):
                self.backend._history_job(db,sid,"WB-04",a,b,cid,1,context)
            db.execute("UPDATE market_data_tasks SET state='ready',checkpoint=? WHERE store=? AND source='WB-04'",
                       (q.encode({"complete":True}),sid))
        before={r[0] for r in self.identity._db.execute("SELECT id FROM market_data_tasks WHERE store=? AND source='WB-04'",(sid,))}
        self.clock.advance(self.clock()+2*86400)
        with patch.dict(q.TEMPLATES,{"wb":("WB-04",)}),self.identity._write() as db:
            self.backend.seed(db,q.selected_stores(db,self.ws,sid)[0])
        after={r[0] for r in self.identity._db.execute("SELECT id FROM market_data_tasks WHERE store=? AND source='WB-04'",(sid,))}
        added=after-before;self.assertEqual(len(added),1)
        tail=self.job(next(iter(added)))
        self.assertEqual((tail["since"],tail["until"]),(str(old_end+q.timedelta(days=1)),str(old_end+q.timedelta(days=2))))
        self.assertEqual((await self.finish(tail["id"]))["state"],"ready")
        self.assertEqual({r[0] for r in self.identity._db.execute("SELECT id FROM market_data_tasks WHERE store=? AND source='WB-04'",(sid,))},after)
        self.assertEqual(self.identity._db.execute("SELECT count(*) FROM market_data_tasks WHERE store=? AND source='WB-04' AND state NOT IN ('ready','no_data_confirmed')",(sid,)).fetchone()[0],0)

    async def test_shifted_continuation_reuses_pending_frontier_cursor_and_cooldown(self):
        pending,cid,sid=self.create("WB-04",context={"from":"2026-09-29","to":"2026-10-28"})
        with self.identity._write() as db:
            gid=q.ensure_group(db,self.ws,sid,purpose="initial",now=self.clock())
            ctx={"history_discovery":True,"history_boundary":"2024-01-29","group_id":gid}
            self.backend._history_job(db,sid,"WB-04","2026-09-29","2026-10-28",cid,1,ctx)
            old=self.backend._history_job(db,sid,"WB-04","2026-10-29","2026-11-27",cid,1,ctx)
            current=self.backend._history_job(db,sid,"WB-04","2026-10-31","2026-11-29",cid,1,ctx)
            db.execute("UPDATE market_data_tasks SET state='ready' WHERE id IN (?,?)",(old["id"],current["id"]))
            db.execute("UPDATE market_data_tasks SET state='waiting_retry',checkpoint=?,due=?,step=3,requests=4 WHERE id=?",
                       (q.encode({"cursor":987654}),self.clock()+3600,pending))
        before=self.job(pending)
        with self.identity._write() as db:self.backend._continue_history(db,self.job(current["id"]))
        self.assertEqual(self.job(pending),before)
        self.assertEqual(self.identity._db.execute("SELECT count(*) FROM market_data_tasks WHERE store=? AND source='WB-04'",(sid,)).fetchone()[0],3)
        self.assertEqual(self.lab.events,[])

    async def test_late_bounded_pages_neither_delete_nor_regress_new_full_collection(self):
        old_row=fixtures.ozon_return(exemplars=[{"exemplar_id":6001}])
        old,cid,sid=self.create("OZ-04",context={"return_pages":[[old_row],[fixtures.ozon_return(id=8002)]]})
        await self.step(old)
        self.assertEqual(self.job(old)["step"],1)
        self.clock.advance(self.clock()+10)
        with self.identity._write() as db:
            full=q.enqueue(db,sid,"OZ-04",cid=cid,version=1,context={"history_enumeration":"all_available",
                "return_pages":[[fixtures.ozon_return(),fixtures.ozon_return(id=8003)]]},now=self.clock())
        self.assertEqual((await self.finish(full))["state"],"ready")
        def rows():
            with q.local(self.identity._db,self.ws,"ozon") as db:
                return {json.loads(body)["event_id"]:json.loads(body) for body, in db.execute("SELECT body FROM quantity_rows WHERE store=? AND source='OZ-04'",(sid,))}
        newer=rows();self.assertEqual(set(newer),{"8001","8003"})
        lookups=self.identity._db.execute("SELECT context FROM market_data_tasks WHERE store=? AND source='OZ-05'",(sid,)).fetchall()
        self.assertEqual(len(lookups),1)
        self.assertEqual(json.loads(lookups[0][0])["posting_number"],"111111-0001-1")
        self.assertEqual(json.loads(lookups[0][0])["reason"],"orphan_return")
        self.assertEqual((await self.finish(old,restart=True))["state"],"ready")
        final=rows();self.assertEqual(set(final),{"8001","8002","8003"})
        self.assertEqual(final["8001"],newer["8001"])
        self.assertEqual(final["8003"],newer["8003"])
        self.assertEqual(final["8001"]["unit_id_kind"],"ozon_return_exemplar_id")

    async def test_empty_available_collection_is_complete_for_this_scope_not_a_historical_zero(self):
        for tid in ("OZ-04","YM-04"):
            with self.subTest(template=tid):
                jid,cid,sid=self.create(tid,context={"from":"","to":"","history_enumeration":"all_available"})
                provider=self.job(jid)["provider"]
                with self.identity._write() as db:
                    gid=q.ensure_group(db,self.ws,sid,purpose="initial",now=self.clock())
                    q.enqueue(db,sid,tid,cid=cid,version=1,context={"history_enumeration":"all_available","group_id":gid})
                    db.execute("UPDATE market_data_schedule SET initial_version=1 WHERE store=?",(sid,))
                self.lab.fault=lambda event:{"status_code":200,"headers":{},"payload":{"returns":[],"has_next":False} if event["template"]=="OZ-04" else {"result":{"returns":[]}}}
                with patch.dict(q.TEMPLATES,{provider:(tid,)}):done=await self.finish(jid,restart=True)
                self.assertEqual(done["state"],"ready")
                with q.local(self.identity._db,self.ws,provider) as db:
                    proof=json.loads(db.execute("SELECT body FROM quantity_coverage WHERE store=? AND source=? AND since='' AND until=''",(sid,tid)).fetchone()[0])
                self.assertTrue(proof["available_collection_complete"]);self.assertTrue(proof["available_collection_empty"])
                self.assertFalse(proof["zero_confirmed"]);self.assertFalse(proof["calendar_complete"])
                self.assertEqual(self.identity._db.execute("SELECT history_state FROM market_data_schedule WHERE store=?",(sid,)).fetchone()[0],"complete")
                self.assertEqual(self.identity._db.execute("SELECT count(*) FROM market_data_tasks WHERE store=? AND source=?",(sid,tid)).fetchone()[0],1)

    async def test_whole_collection_does_not_erase_retained_fact_absent_from_current_api(self):
        for tid in ("OZ-04","YM-04"):
            with self.subTest(template=tid):
                jid,_,sid=self.create(tid,context={"from":"","to":"","history_enumeration":"all_available"})
                provider=self.job(jid)["provider"]
                retained={"natural_key":"retained","sku":"101","quantity_basis":"return_event","event_date":"2020-01-01","observed_at":1}
                with q.local(self.identity._db,self.ws,provider,True) as db:
                    db.execute("INSERT INTO quantity_rows VALUES(?,?,?,?,?,?,?,?,?)",(sid,tid,"retained","2020-01-01","2020-01-01",1,q.encode(retained),"old-receipt",1))
                self.lab.fault=lambda event:{"status_code":200,"headers":{},"payload":{"returns":[],"has_next":False} if event["template"]=="OZ-04" else {"result":{"returns":[]}}}
                self.assertEqual((await self.finish(jid))["state"],"ready")
                with q.local(self.identity._db,self.ws,provider) as db:
                    self.assertEqual(json.loads(db.execute("SELECT body FROM quantity_rows WHERE store=? AND source=? AND natural_key='retained'",(sid,tid)).fetchone()[0]),retained)

    async def test_available_scope_does_not_claim_other_sources_history_complete(self):
        jid,_,sid=self.create("YM-04",context={"from":"","to":"","history_enumeration":"all_available"})
        with self.identity._write() as db:
            gid=q.ensure_group(db,self.ws,sid,purpose="initial",now=self.clock())
            db.execute("INSERT OR IGNORE INTO market_data_group_tasks VALUES(?,?)",(gid,jid))
            db.execute("UPDATE market_data_schedule SET initial_version=1 WHERE store=?",(sid,))
        self.lab.fault=lambda event:{"status_code":200,"headers":{},"payload":{"result":{"returns":[]}}}
        self.assertEqual((await self.finish(jid))["state"],"ready")
        self.assertNotEqual(self.identity._db.execute("SELECT history_state FROM market_data_schedule WHERE store=?",(sid,)).fetchone()[0],"complete")


def event(key,units,kind=None,pairs=None,**changes):
    row={"provider":"ozon","store_id":"store-a","sku":"100","quantity_basis":"return_event","natural_key":key,
        "order_id":"old","scheme":"FBO","event_date":"2026-11-27","loss_event_qty":len(units),
        "physical_return_qty":len(units),"physical_returns_known":True,"unit_ids":units,
        "return_type":"ClientReturn","terminal":True,"complete":True,"observed_at":facts.ASOF.isoformat()}
    if kind:row["unit_id_kind"]=kind
    if pairs is not None:row["unit_identity_pairs"]=pairs
    row.update(changes);return row


class OzonIdentifierDomains(unittest.TestCase):
    def report(self,*events):
        original=facts.order(units=100,losses=0)
        return analytics.sales_snapshot(facts.snapshot([original,*events]),from_="2026-09-01",to="2026-09-30",as_of=facts.ASOF)

    def test_observed_pair_deduplicates_legacy_and_official_domain(self):
        old=event("old-event",["6001"])
        new=event("new-event",["7001"],"ozon_return_exemplar_id",[{"id":"7001","exemplar_id":"6001"}])
        out=self.report(old,new)
        self.assertTrue(out["complete"],out["problems"])
        self.assertEqual((out["totals"]["physical_returns"],out["totals"]["losses"],out["totals"]["ordered"]),(1,1,100))

    def test_equal_numbers_across_unmapped_domains_do_not_prove_identity_or_two_returns(self):
        out=self.report(event("old-event",["7"]),event("new-event",["7"],"ozon_return_exemplar_id"))
        self.assertFalse(out["complete"]);self.assertIsNone(out["totals"]["physical_returns"])
        self.assertIsNone(out["totals"]["losses"]);self.assertEqual(out["totals"]["ordered"],100)
        self.assertTrue(any("идентификатор" in p["reason"] for p in out["problems"]))

    def test_conflicting_pairs_do_not_choose_an_arbitrary_identity(self):
        old=event("old-event",["6"])
        one=event("one",["7"],"ozon_return_exemplar_id",[{"id":"7","exemplar_id":"6"}])
        two=event("two",["8"],"ozon_return_exemplar_id",[{"id":"8","exemplar_id":"6"}])
        out=self.report(old,one,two)
        self.assertFalse(out["complete"]);self.assertIsNone(out["totals"]["physical_returns"])

    def test_same_domain_stays_compatible_and_pairs_do_not_cross_original_orders(self):
        out=self.report(event("one",["7"],"ozon_return_exemplar_id"),event("two",["7"],"ozon_return_exemplar_id"))
        self.assertEqual(out["totals"]["physical_returns"],1)
        unknown=self.report(event("one",["6"]),event("two",["7"],"ozon_return_exemplar_id"),
            event("other",["7"],"ozon_return_exemplar_id",[{"id":"7","exemplar_id":"6"}],order_id="another-order"))
        self.assertFalse(unknown["complete"]);self.assertIsNone(unknown["totals"]["physical_returns"])

    def test_int64_exemplar_ids_do_not_inherit_the_quantity_size_limit(self):
        official="1019562967545956"
        out=self.report(event("old-event",["6001"]),event("new-event",[official],"ozon_return_exemplar_id",
            [{"id":official,"exemplar_id":"6001"}]))
        self.assertTrue(out["complete"],out["problems"])
        self.assertEqual(out["totals"]["physical_returns"],1)
        self.assertEqual(analytics._unit_identifier(str(2**63-1)),str(2**63-1))
        with self.assertRaises(analytics.QuantityError):analytics._unit_identifier(str(2**63))
        with self.assertRaises(analytics.QuantityError):analytics._integer(10**15+1)

    def test_zero_loss_legacy_event_does_not_require_a_namespace_mapping(self):
        for zero in (0,"0"):
            with self.subTest(zero=zero):
                rejected=event("rejected",["6001"],loss_event_qty=zero,physical_return_qty=0,
                    return_status="Rejected")
                current=event("current",["7001"],"ozon_return_exemplar_id")
                out=self.report(rejected,current)
                self.assertTrue(out["complete"],out["problems"])
                self.assertEqual((out["totals"]["physical_returns"],out["totals"]["losses"]),(1,1))

    def test_zero_loss_pairs_cannot_contaminate_or_supply_a_loss_mapping(self):
        old=event("old-event",["6001"])
        current=event("current",["7001"],"ozon_return_exemplar_id",
            [{"id":"7001","exemplar_id":"6001"}])
        rejected=event("rejected",["8001"],"ozon_return_exemplar_id",
            [{"id":"8001","exemplar_id":"6001"}],loss_event_qty=0,physical_return_qty=0)
        out=self.report(old,current,rejected)
        self.assertTrue(out["complete"],out["problems"])
        self.assertEqual((out["totals"]["physical_returns"],out["totals"]["losses"]),(1,1))
        unmapped=self.report(old,event("current",["8001"],"ozon_return_exemplar_id"),rejected)
        self.assertFalse(unmapped["complete"])
        self.assertIsNone(unmapped["totals"]["physical_returns"])
        self.assertIsNone(unmapped["totals"]["losses"])

    def test_only_zero_loss_events_keep_the_loss_union_empty(self):
        out=self.report(event("legacy-rejected",["6001"],loss_event_qty=0,physical_return_qty=0),
            event("official-rejected",["7001"],"ozon_return_exemplar_id",loss_event_qty=0,physical_return_qty=0))
        self.assertTrue(out["complete"],out["problems"])
        self.assertEqual((out["totals"]["physical_returns"],out["totals"]["losses"]),(0,0))


if __name__=="__main__":unittest.main()
