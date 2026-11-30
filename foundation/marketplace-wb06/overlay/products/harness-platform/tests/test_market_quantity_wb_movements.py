"""WB seller movements: durable collection, provenance and conservative joins."""
from copy import deepcopy
from datetime import date
import io
import json
import sqlite3
import unittest
from unittest.mock import patch
import zipfile

from platform_core import market_quantity as q
from platform_core import podmasterye_market_analytics as analytics
from platform_core import podmasterye_market_operations as operations
from platform_core.market_quantity_runtime import Backend
from tests import test_market_quantity_runtime as runtime
from tests import test_market_quantity_intervals as intervals


def wire(partition="active",**changes):
    row={"sku":"barcode-101","brand":"not-retained","completedDt":None if partition=="active" else "2026-10-03T12:00:00",
         "dstOfficeAddress":"buyer-data-must-not-survive","dstOfficeId":7,"expiredDt":"2026-10-10T12:00:00",
         "kiz":None,"nmId":101,"orderDt":"2026-10-01","orderId":401,
         "readyToReturnDt":"2026-10-02T12:00:00","returnType":"Возврат по инициативе продавца",
         "shkId":301,"srid":"seller-return-401.r","returnStatus":"В пути" if partition=="active" else "Получен продавцом",
         "stickerId":"sticker-401","subjectName":"not-retained","techSize":"0"}
    row.update(changes);return row


class DurableMovements(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=runtime.Runtime.asyncSetUp
    asyncTearDown=runtime.Runtime.asyncTearDown
    create=runtime.Runtime.create
    job=runtime.Runtime.job
    step=runtime.Runtime.step
    finish=runtime.Runtime.finish

    def movements(self,sid):
        with q.local(self.identity._db,self.ws,"wb") as db:
            return [json.loads(r[0]) for r in db.execute("SELECT body FROM quantity_rows WHERE store=? AND source='WB-06' ORDER BY natural_key",(sid,))]

    def response(self,event):
        partition=self.lab.spec["params"]["status"]
        return {"status_code":200,"headers":{},"payload":{"count":1,"report":[wire(partition)]}}

    async def test_active_to_archive_one_unit_survives_restart_and_is_not_customer_return(self):
        jid,_,sid=self.create("WB-06");self.lab.fault=self.response
        done=await self.finish(jid,restart=True)
        self.assertEqual(done["state"],"ready")
        rows=self.movements(sid);self.assertEqual(len(rows),1)
        row=rows[0];self.assertEqual(row["return_partition"],"archive")
        self.assertEqual(row["observed_partitions"],["active","archive"])
        self.assertEqual(row["movement_qty"],1)
        self.assertIsNone(row["physical_return_qty"]);self.assertFalse(row["physical_returns_known"])
        self.assertNotIn("order_id",row);self.assertNotIn("ordered_at",row)
        self.assertNotIn("buyer-data-must-not-survive",json.dumps(row))
        with q.local(self.identity._db,self.ws,"wb") as db:
            proof=json.loads(db.execute("SELECT body FROM quantity_coverage WHERE store=? AND source='WB-06'",(sid,)).fetchone()[0])
            self.assertEqual(proof["unique_movement_rows"],1)
            self.assertEqual(proof["partition_transition_rows"],1)
            self.assertFalse(proof["calendar_complete"])
        self.assertEqual(len(self.lab.events),2);self.assertEqual(self.lab.errors,[])

    async def test_cross_partition_identity_conflict_preserves_last_complete_projection(self):
        jid,cid,sid=self.create("WB-06");self.lab.fault=self.response
        self.assertEqual((await self.finish(jid))["state"],"ready")
        before=self.movements(sid)
        with self.identity._write() as db:
            q.enqueue(db,sid,"WB-06","2026-10-01","2026-10-30",cid=cid,version=1,refresh=True,now=self.clock())
        def conflict(event):
            response=self.response(event)
            if self.lab.spec["params"]["status"]=="archive":response["payload"]["report"][0]["orderId"]=402
            return response
        self.lab.fault=conflict
        self.assertEqual((await self.finish(jid))["state"],"partial")
        self.assertEqual(self.movements(sid),before)

    async def test_auxiliary_identity_enrichment_does_not_create_a_second_movement(self):
        jid,_,sid=self.create("WB-06")
        def pages(event):
            response=self.response(event)
            if self.lab.spec["params"]["status"]=="active":
                response["payload"]["report"][0].update(orderId=0,stickerId="",sku="0")
            return response
        self.lab.fault=pages
        self.assertEqual((await self.finish(jid,restart=True))["state"],"ready")
        rows=self.movements(sid);self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["return_assembly_id"],"401")
        self.assertEqual(rows[0]["return_sticker_id"],"sticker-401")
        self.assertEqual(rows[0]["item_barcode"],"barcode-101")
        self.assertIsNone(rows[0]["physical_return_qty"])

    async def test_overlapping_query_membership_does_not_delete_another_window(self):
        first,cid,sid=self.create("WB-06");self.lab.fault=self.response
        self.assertEqual((await self.finish(first))["state"],"ready")
        with self.identity._write() as db:
            second=q.enqueue(db,sid,"WB-06","2026-10-15","2026-11-13",cid=cid,version=1,now=self.clock())
        self.assertEqual((await self.finish(second))["state"],"ready")
        self.assertEqual(len(self.movements(sid)),1)
        with q.local(self.identity._db,self.ws,"wb") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM quantity_row_windows WHERE store=?",(sid,)).fetchone()[0],2)
        self.lab.fault=lambda event:{"status_code":204,"headers":{}}
        for jid,lo,hi in [(first,"2026-10-01","2026-10-30"),(second,"2026-10-15","2026-11-13")]:
            with self.identity._write() as db:q.enqueue(db,sid,"WB-06",lo,hi,cid=cid,version=1,refresh=True,now=self.clock())
            self.assertEqual((await self.finish(jid))["state"],"no_data_confirmed")
            self.assertEqual(len(self.movements(sid)),1)
        with q.local(self.identity._db,self.ws,"wb") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM quantity_row_windows WHERE store=?",(sid,)).fetchone()[0],0)
        report=q.quantity_snapshot(self.identity._db,self.ws,sid)
        retained=[r for r in report["rows"] if r["source_id"]=="WB-06"]
        self.assertEqual(len(retained),1)
        self.assertTrue(retained[0]["retained_observation"])

    async def test_late_active_page_does_not_regress_newer_archive_observation(self):
        first,cid,sid=self.create("WB-06")
        def pages(event):
            params=self.lab.spec["params"]
            is_old=params["dateFrom"]=="2026-10-01"
            has_row=(is_old and params["status"]=="active") or (not is_old and params["status"]=="archive")
            return {"status_code":200,"headers":{},"payload":{"count":1,"report":[wire(params["status"])]}} if has_row else {"status_code":204,"headers":{}}
        self.lab.fault=pages
        await self.step(first);self.assertEqual(self.job(first)["step"],1)
        with self.identity._write() as db:
            second=q.enqueue(db,sid,"WB-06","2026-10-15","2026-11-13",cid=cid,version=1,now=self.clock())
        self.assertEqual((await self.finish(second))["state"],"ready")
        newer=self.movements(sid);self.assertEqual(newer[0]["return_partition"],"archive")
        self.assertEqual((await self.finish(first,restart=True))["state"],"ready")
        self.assertEqual(self.movements(sid),newer)

    async def test_completed_local_commit_recovers_without_repeating_archive_http(self):
        jid,_,sid=self.create("WB-06");self.lab.fault=self.response
        original=self.backend._ack;crashed=[]
        def crash(db,job,outcome,**kwargs):
            if outcome.get("complete") and not crashed:
                crashed.append(True);raise sqlite3.OperationalError("injected after local commit")
            return original(db,job,outcome,**kwargs)
        with patch.object(self.backend,"_ack",side_effect=crash):
            for _ in range(8):
                j=self.job(jid)
                if j["due"]>self.clock():self.clock.advance(j["due"])
                await self.step(jid)
                if crashed:break
        self.assertTrue(crashed);self.assertEqual(len(self.movements(sid)),1)
        requests=len(self.lab.events);self.clock.advance(self.job(jid)["expires"]+1)
        self.backend=Backend(self.state,clock=self.clock,jitter=0)
        self.assertEqual((await self.finish(jid))["state"],"ready")
        self.assertEqual(len(self.lab.events),requests);self.assertEqual(len(self.movements(sid)),1)

    async def test_existing_verified_store_gains_only_new_source_without_resetting_saved_progress(self):
        old,cid,sid=self.create("WB-04")
        with self.identity._write() as db:
            db.execute("UPDATE market_data_schedule SET initial_version=1,history_state='complete',next_due=? WHERE store=?",(self.clock()+86400,sid))
            db.execute("UPDATE market_data_tasks SET state='waiting_retry',due=?,checkpoint=?,step=7,requests=9 WHERE id=?",
                       (self.clock()+500,q.encode({"cursor":123,"report_id":"retained-report"}),old))
            db.execute("INSERT INTO market_data_quota VALUES('retained-seller-quota',?,?,0,?)",(self.clock()+700,self.clock()+900,self.clock()))
        before=self.job(old);quota=self.identity._db.execute("SELECT * FROM market_data_quota").fetchall()
        encrypted=self.identity._db.execute("SELECT encrypted,version FROM pm_market_connections WHERE id=?",(cid,)).fetchone()
        self.assertEqual(self.backend.maintenance_once(),1)
        added=self.identity._db.execute("SELECT id FROM market_data_tasks WHERE store=? AND source='WB-06'",(sid,)).fetchall()
        self.assertEqual(len(added),1);ctx=json.loads(self.job(added[0][0])["context"])
        self.assertEqual(ctx["reason"],"source_added");self.assertTrue(ctx["history_discovery"])
        self.assertEqual(self.job(old),before);self.assertEqual(self.identity._db.execute("SELECT * FROM market_data_quota").fetchall(),quota)
        self.assertEqual(self.identity._db.execute("SELECT encrypted,version FROM pm_market_connections WHERE id=?",(cid,)).fetchone(),encrypted)
        self.assertEqual(self.backend.maintenance_once(),0)
        self.assertEqual(self.identity._db.execute("SELECT count(*) FROM market_data_tasks WHERE store=?",(sid,)).fetchone()[0],2)
        self.assertEqual(self.identity._db.execute("SELECT history_state FROM market_data_schedule WHERE store=?",(sid,)).fetchone()[0],"discovering")
        self.assertEqual(self.lab.events,[])

    async def test_source_upgrade_honours_stopped_initial_group(self):
        _,_,sid=self.create("WB-04")
        with self.identity._write() as db:
            gid=q.ensure_group(db,self.ws,sid,purpose="initial",now=self.clock())
            db.execute("UPDATE market_data_groups SET state='stopped' WHERE id=?",(gid,))
            db.execute("UPDATE market_data_schedule SET initial_version=1,next_due=? WHERE store=?",(self.clock()+86400,sid))
        self.assertEqual(self.backend.maintenance_once(),0)
        self.assertEqual(self.identity._db.execute("SELECT count(*) FROM market_data_tasks WHERE source='WB-06'").fetchone()[0],0)

    async def test_identity_refresh_reopens_previously_complete_history_for_new_source(self):
        _,_,sid=self.create("WB-04")
        with self.identity._write() as db:
            db.execute("UPDATE market_data_schedule SET initial_version=1,history_state='complete',next_due=? WHERE store=?",
                       (self.clock()+86400,sid))
            self.backend.seed(db,q.selected_stores(db,self.ws,sid)[0])
        pending=self.identity._db.execute("SELECT id,state FROM market_data_tasks WHERE store=? AND source='WB-06'",(sid,)).fetchall()
        self.assertEqual(len(pending),1);self.assertEqual(pending[0][1],"queued")
        self.assertEqual(self.identity._db.execute("SELECT history_state FROM market_data_schedule WHERE store=?",(sid,)).fetchone()[0],"discovering")
        with self.identity._write() as db:
            self.assertEqual(self.backend._seed_added_sources(db,self.clock()),0)
            self.backend._finalize_history(db,sid)
        self.assertEqual(self.identity._db.execute("SELECT history_state FROM market_data_schedule WHERE store=?",(sid,)).fetchone()[0],"discovering")

    async def test_manual_wb06_job_does_not_prevent_initial_history_attachment(self):
        _,cid,sid=self.create("WB-04")
        end=q.today(self.clock())-q.timedelta(days=1);start=end-q.timedelta(days=29)
        with self.identity._write() as db:
            jid=q.enqueue(db,sid,"WB-06",str(start),str(end),cid=cid,version=1,context={"reason":"user"},now=self.clock())
            db.execute("UPDATE market_data_tasks SET state='waiting_retry',due=?,checkpoint=?,step=4 WHERE id=?",
                       (self.clock()+3600,q.encode({"return_partition":"archive","offset":1000}),jid))
            db.execute("UPDATE market_data_schedule SET initial_version=1,next_due=? WHERE store=?",(self.clock()+86400,sid))
        before=self.job(jid)
        self.assertEqual(self.backend.maintenance_once(),1)
        after=self.job(jid)
        self.assertTrue(json.loads(after["context"])["history_discovery"])
        self.assertEqual({k:v for k,v in after.items() if k!="context"},{k:v for k,v in before.items() if k!="context"})
        self.assertEqual(self.identity._db.execute("SELECT count(*) FROM market_data_tasks WHERE store=? AND source='WB-06'",(sid,)).fetchone()[0],1)
        self.assertEqual(self.backend.maintenance_once(),0)

    async def test_unknown_wb06_history_floor_does_not_make_complete_empty_window_a_full_history(self):
        jid,cid,sid=self.create("WB-06");self.lab.fault=lambda event:{"status_code":204,"headers":{}}
        with self.identity._write() as db:
            gid=q.ensure_group(db,self.ws,sid,purpose="initial",now=self.clock())
            self.backend._history_job(db,sid,"WB-06","2026-10-01","2026-10-30",cid,1,
                {"history_discovery":True,"history_boundary":None,"group_id":gid})
            db.execute("UPDATE market_data_schedule SET initial_version=1,next_due=? WHERE store=?",(self.clock()+86400,sid))
        self.assertEqual((await self.finish(jid))["state"],"no_data_confirmed")
        older=self.identity._db.execute("SELECT since,until,state FROM market_data_tasks WHERE store=? AND source='WB-06' AND id<>?",(sid,jid)).fetchall()
        self.assertEqual(older,[("2026-09-01","2026-09-30","queued")])
        self.assertNotEqual(self.identity._db.execute("SELECT history_state FROM market_data_schedule WHERE store=?",(sid,)).fetchone()[0],"complete")
        self.assertNotEqual(q.group_public(self.identity._db,gid,self.ws)["state"],"ready")


def movement(key="m1",unit="301",store="store-a",**changes):
    row={"provider":"wb","store_id":store,"source_id":"WB-06","quantity_basis":"seller_return_movement",
         "natural_key":key,"unit_id":unit,"sku":"101","return_order_id":"return-"+key,"return_requested_at":"2026-10-01",
         "return_partition":"archive","return_type":"Перемещение между складами","return_status":"Завершено",
         "seller_received_at":"2026-10-03T12:00:00","movement_qty":1,"observed_at":1,
         "physical_return_qty":None,"physical_returns_known":False,"customer_return_classification":"unknown"}
    row.update(changes);return row


def realization(key="f1",unit="301",store="store-a",**changes):
    row={"provider":"wb","store_id":store,"source_id":"WB-04","quantity_basis":"calendar_event",
         "natural_key":key,"line_id":unit,"sku":"101","order_id":"customer-order-1","event_id":key,
         "operation":"returned","calendar_return_qty":1}
    row.update(changes);return row


class MovementReconciliation(unittest.TestCase):
    def reconcile(self,*rows,**kwargs):
        return analytics.wb_return_movements({"rows":list(rows),"coverage":[]},start=date(2026,10,1),end=date(2026,10,30),**kwargs)

    def test_unique_unit_link_is_not_a_physical_customer_return(self):
        out=self.reconcile(movement(),realization(),realization("f2",operation="delivered",calendar_return_qty=0))
        row=out["rows"][0];self.assertEqual(row["link_status"],"matched_unit_history")
        self.assertEqual(row["wb04_event_count"],2);self.assertEqual(row["wb04_return_rows"],1)
        self.assertFalse(row["customer_order_link_proven"]);self.assertIsNone(row["physical_return_qty"])
        self.assertFalse(out["physical_customer_returns_complete"])

    def test_reused_unit_multiple_orders_and_multiple_return_cycles_are_ambiguous(self):
        for extra in (realization("f2",order_id="customer-order-2"),movement("m2")):
            with self.subTest(source=extra["source_id"]):
                out=self.reconcile(movement(),realization(),extra)
                self.assertEqual({r["link_status"] for r in out["rows"]},{"ambiguous"})
                self.assertIsNone(out["physical_customer_return_qty"])

    def test_no_cross_store_or_sku_join_and_no_srid_suffix_guess(self):
        r=movement(return_order_id="customer-order-1.r")
        for f in (realization(store="other-store"),realization(sku="102"),realization(unit="302")):
            with self.subTest(financial=f):self.assertEqual(self.reconcile(r,f)["rows"][0]["link_status"],"unmatched")

    def test_movements_do_not_change_sales_or_loss_denominator_and_export_all_rows(self):
        source=intervals.window("2026-10-01","2026-10-30",((101,120,30),))
        before=intervals.report(source,"2026-10-01","2026-10-30")
        extra=[movement("m"+str(i),str(1000+i),"test-store") for i in range(125)]
        source["rows"].extend(extra)
        after=intervals.report(source,"2026-10-01","2026-10-30")
        self.assertEqual(after["totals"],before["totals"]);self.assertEqual(after["rows"],before["rows"])
        self.assertEqual(after["wb_return_movements"]["total"],125)
        self.assertEqual(len(after["wb_return_movements"]["rows"]),30)
        complete=intervals.report(source,"2026-10-01","2026-10-30",_unpaginated=True)
        data=operations.export_archive(complete)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertEqual(len(json.loads(z.read("report.json"))["wb_return_movements"]["rows"]),125)
            self.assertEqual(len(z.read("wb_return_movements.csv").decode("utf-8-sig").splitlines()),126)
        self.assertIsNone(after["totals"]["physical_returns"])


if __name__=="__main__":unittest.main()
