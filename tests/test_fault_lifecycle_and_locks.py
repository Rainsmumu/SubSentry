"""
test_fault_lifecycle_and_locks.py — 全面覆盖 R1~R9 改造需求与交叉核验用例：
  - R1: 南汇与崇明通用一键「海缆已修复」（不依赖五阶段勾选）及 TPE S1S 无业务影响反向用例
  - R2: 出报前并发中断海缆（上海 + 青岛）强确认拦截
  - R3: 模拟演练 /drill 无状态试算与防外发水印 Excel，零修改 fault_state.json
  - R4 & R9: 禁止同海缆静默覆盖、录入即固化快照（换表不静默篡改、显式重算归档旧快照）、受保护软作废与恢复、自动备份
  - R5: 按实际业务中断时间（fault_time）因果排序（颠倒补录顺序归属一致）+ 3 腿电路新增断腿与串联已死腿判定
  - R6: 青岛 TPE S1N / TPE S2 段落隔离、跨出口双断（EP097/EP016）路由标注与微信 Outbound 纳入、18 条类模糊路由直推告警
  - R7: 槽路表新鲜度分级计算
"""

from __future__ import annotations

from io import BytesIO
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import openpyxl

import app as subsentry_app
import circuit_analyzer
import data_source


def _make_workbook(path: str, qingdao_leg: str = "TPE S1N", extra_circuits: list[tuple] | None = None) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "金桥机房电路"
    h = [""] * 91
    h[1], h[10], h[12], h[22] = "Site A", "Site B", "客户信息", "电路代号"
    h[26], h[27], h[28], h[29] = "第一路由", "第二路由", "第三路由", "第四路由"
    h[34], h[38], h[39], h[90] = "电路带宽", "电路性质", "合作方式", "电路状态"
    ws.append(h)
    ws.append([""] * 91)

    def add_row(cid, cust, sa, sb, bw, ctype, coop, r1, r2="", r3=""):
        r = [""] * 91
        r[1], r[10], r[12], r[22] = sa, sb, cust, cid
        r[26], r[27], r[28] = r1, r2, r3
        r[34], r[38], r[39], r[90] = bw, ctype, coop, "开通"
        ws.append(r)

    # 跨出口双断验收核心案例：EP097（上海 Outbound 100G）& EP016（上海 Inbound 1G）
    add_row("SHI/CU-TOK/CU EP097", "阿里云", "上海", "日本", "100G", "IEPL", "Outbound", "NCP S3", qingdao_leg)
    add_row("SHI/CU-SEL/CU EP016", "NTT", "上海", "韩国", "1G", "IEPL", "Inbound", qingdao_leg, "NCP S3")
    # 青岛 S2 独立段落验证电路
    add_row("SHI/CU-SEL/KT EP006", "KT韩国", "上海", "韩国", "10G", "IEPL", "Outbound", "TPE S2", "APG S4")
    # TPE S1S 电路（验证简报无业务影响段落不误判）
    add_row("SHI/CU-LAX/CU NP308", "美向专线", "上海", "美国", "10G", "IEPL", "Outbound", "TPE S1S", "")
    # 3 腿串联已死腿案例（TPE/CU-SEL/CU EP001）：TPE S4 先断后，第 2 腿 NCP S3+TPE S4 已死，NCP S3 再断无新增断腿
    add_row("TPE/CU-SEL/CU EP001", "台湾客户", "台湾", "韩国", "1G", "IEPL", "Inbound", "APG S3+TPE S4", "NCP S3+TPE S4", "APG S4")
    # 3 腿独立备用新断案例：主用 APG S4 存活，备1 TPE S4 先断（备用），备2 NCP S3 后断（新增第3腿中断，应纳入）
    add_row("SHI/CU-SNG/CU EP999", "三路由客户", "上海", "新加坡", "10G", "IEPL", "Outbound", "APG S4", "TPE S4", "NCP S3")

    for item in extra_circuits or []:
        add_row(*item)

    wb.save(path)
    wb.close()


class FaultLifecycleAndLocksTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = self._tmp.name
        self.data_dir = os.path.join(self.tmp_dir, "data")
        self.backup_dir = os.path.join(self.tmp_dir, "backups")
        self.upload_dir = os.path.join(self.data_dir, "uploads")
        os.makedirs(self.upload_dir, exist_ok=True)
        os.makedirs(self.backup_dir, exist_ok=True)

        self.state_file = os.path.join(self.data_dir, "fault_state.json")
        self.current_xlsx = os.path.join(self.upload_dir, "current_circuit_table.xlsx")
        self.meta_file = os.path.join(self.upload_dir, "current_meta.json")
        _make_workbook(self.current_xlsx, qingdao_leg="TPE S1N")
        with open(self.meta_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "original_name": "测试槽路表_v1.xlsx",
                    "uploaded_at": "2026-12-08T10:00:00",
                    "size_bytes": os.path.getsize(self.current_xlsx),
                },
                f,
            )

        self.patches = [
            patch.object(subsentry_app, "STATE_FILE", self.state_file),
            patch.object(data_source, "DATA_DIR", self.data_dir),
            patch.object(data_source, "BACKUP_DIR", self.backup_dir),
            patch.object(data_source, "UPLOAD_DIR", self.upload_dir),
            patch.object(data_source, "CURRENT_FILE", self.current_xlsx),
            patch.object(data_source, "META_FILE", self.meta_file),
        ]
        for p in self.patches:
            p.start()
        circuit_analyzer.invalidate_cache()
        self.client = subsentry_app.app.test_client()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        circuit_analyzer.invalidate_cache()
        self._tmp.cleanup()

    def test_r1_nanhui_and_chongming_manual_repair_and_reopen_lock(self):
        # 南汇海缆 NCP S3 录入后，无需任何终报流程即可一键标记修复，保留记录并解除中断红灯
        res = self.client.post("/api/fault", json={"cable_id": "NCP_S3", "fault_time": "2026-11-09T21:31"})
        self.assertEqual(res.status_code, 200)
        ev_id = res.get_json()["event_id"]

        cables = {c["id"]: c["status"] for c in self.client.get("/api/cables").get_json()}
        self.assertEqual(cables["NCP_S3"], "broken")

        # 修复时间早于故障时间 -> 拒绝
        bad = self.client.post(f"/api/fault/{ev_id}/repair", json={"repaired_at": "2026-11-08T10:00"})
        self.assertEqual(bad.status_code, 400)

        ok = self.client.post(
            f"/api/fault/{ev_id}/repair",
            json={"repaired_at": "2026-11-12T18:00", "repair_note": "南汇海缆修复"},
        )
        self.assertEqual(ok.status_code, 200)
        body = ok.get_json()
        self.assertTrue(body["workflow"]["resolved"])
        cables_after = {c["id"]: c["status"] for c in self.client.get("/api/cables").get_json()}
        self.assertEqual(cables_after["NCP_S3"], "normal")
        self.assertEqual(len(body["events"]), 1)  # 历史记录完整保留

        # 撤销修复受业务锁保护：输错海缆名被拦截
        reopen_bad = self.client.post(
            f"/api/fault/{ev_id}/reopen",
            json={"confirm_cable": "APG S4", "reason": "误点修复"},
        )
        self.assertEqual(reopen_bad.status_code, 400)

        reopen_ok = self.client.post(
            f"/api/fault/{ev_id}/reopen",
            json={"confirm_cable": "NCP S3", "reason": "核实尚未完全恢复"},
        )
        self.assertEqual(reopen_ok.status_code, 200)
        self.assertFalse(reopen_ok.get_json()["workflow"]["resolved"])

    def test_r2_r6_qingdao_segment_isolation_and_cross_landing_dual_break(self):
        # 1) 登记青岛 TPE S1N 并发中断（10-30），不登记 TPE S2；TPE S1S 无业务影响不登记
        r_ext = self.client.post(
            "/api/external-fault",
            json={"cable_id": "TPE_S1N", "fault_time": "2026-10-30T19:24", "source_note": "联通简报"},
        )
        self.assertEqual(r_ext.status_code, 200)

        # 2) R2 强确认：未传 concurrent_confirmed 时，录入上海故障必须被 409 CONCURRENT_CONFIRM_REQUIRED 拦截
        blocked = self.client.post(
            "/api/fault",
            json={"cable_id": "NCP_S3", "fault_time": "2026-11-09T21:31"},
        )
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.get_json()["code"], "CONCURRENT_CONFIRM_REQUIRED")

        # 3) 确认并发后录入 NCP S3：EP097（Outbound）与 EP016（Inbound）均升级为「主备双断」，
        #    EP097 自动进入微信通报明细，且路由展示带「TPE S1N（10-30已断）」；TPE S2 与 TPE S1S 电路不受串扰！
        confirmed = self.client.post(
            "/api/fault",
            json={
                "cable_id": "NCP_S3",
                "fault_time": "2026-11-09T21:31",
                "concurrent_confirmed": True,
            },
        )
        self.assertEqual(confirmed.status_code, 200)
        data = confirmed.get_json()
        iepl_by_id = {c["circuit_id"]: c for c in data["iepl"]}

        self.assertEqual(iepl_by_id["SHI/CU-TOK/CU EP097"]["impact_status"], "主备双断")
        self.assertIn("10-30已断", iepl_by_id["SHI/CU-TOK/CU EP097"]["route2_display"])
        self.assertEqual(iepl_by_id["SHI/CU-SEL/CU EP016"]["impact_status"], "主备双断")
        self.assertNotIn("SHI/CU-SEL/KT EP006", iepl_by_id)  # TPE S2 隔离未断
        self.assertNotIn("SHI/CU-LAX/CU NP308", iepl_by_id)  # TPE S1S 未断
        self.assertEqual(data["summary"]["iepl_broken"], 2)
        self.assertEqual(data["summary"]["iepl_broken_sh_outbound"], 1)
        self.assertIn("阿里云：上海-日本 100G", data["reports"]["follow_wechat"])

        # 4) 验证 APG S4 断时，因 TPE S2 未断，KT韩国 EP006 仅为「备用」（存活），段落严格隔离
        apg4 = self.client.post(
            "/api/fault",
            json={"cable_id": "APG_S4", "fault_time": "2026-11-15T10:00", "concurrent_confirmed": True},
        ).get_json()
        apg4_by_id = {c["circuit_id"]: c for c in apg4["iepl"]}
        self.assertEqual(apg4_by_id["SHI/CU-SEL/KT EP006"]["impact_status"], "备用")

    def test_r6_ambiguous_qingdao_route_pushes_direct_alert(self):
        # 当源表尚未整改、仍写为模糊「TPE青岛」时，不盲猜双断，但在分析结果页直推待人工核对告警
        _make_workbook(self.current_xlsx, qingdao_leg="TPE青岛")
        circuit_analyzer.invalidate_cache()

        ds = data_source.get_status()
        self.assertEqual(ds["route_quality"]["ambiguous_qingdao_count"], 2)

        self.client.post(
            "/api/external-fault",
            json={"cable_id": "TPE_S1N", "fault_time": "2026-10-30T19:24"},
        )
        res = self.client.post(
            "/api/fault",
            json={"cable_id": "NCP_S3", "fault_time": "2026-11-09T21:31", "concurrent_confirmed": True},
        ).get_json()
        alert_ids = {a["circuit_id"] for a in res["ambiguous_qingdao_alerts"]}
        self.assertEqual(alert_ids, {"SHI/CU-TOK/CU EP097", "SHI/CU-SEL/CU EP016"})

    def test_r4_snapshot_protection_across_table_replacement_and_lock_guards(self):
        # 1) 录入故障当下即锁定初始快照（无需勾选流程复选框）
        res = self.client.post("/api/fault", json={"cable_id": "NCP_S3", "fault_time": "2026-11-09T21:31"})
        ev_id = res.get_json()["event_id"]
        orig_count = len(res.get_json()["iepl"])

        # 2) 同海缆重复录入被 409 ACTIVE_FAULT_CONFLICT 拦截，绝不静默覆盖原快照
        dup = self.client.post("/api/fault", json={"cable_id": "NCP_S3", "fault_time": "2026-12-02T07:40"})
        self.assertEqual(dup.status_code, 409)
        self.assertEqual(dup.get_json()["code"], "ACTIVE_FAULT_CONFLICT")

        # 3) 换一份完全不同的新槽路表（新增一条 NCP S3 专线），重新打开原事件仍返回原锁定快照！
        _make_workbook(
            self.current_xlsx,
            qingdao_leg="TPE S1N",
            extra_circuits=[("SHI/CU-TOK/CU EP888", "换表新增客户", "上海", "日本", "10G", "IEPL", "Outbound", "NCP S3")],
        )
        circuit_analyzer.invalidate_cache()

        reloaded = self.client.get(f"/api/analysis?event_id={ev_id}").get_json()
        self.assertTrue(reloaded["snapshot_info"]["from_snapshot"])
        self.assertTrue(reloaded["snapshot_info"]["datasource_changed"])
        self.assertEqual(len(reloaded["iepl"]), orig_count)

        # 4) 显式点击「基于当前最新表重新核算」才更新快照，且旧快照归档入 snapshot_history
        recalc = self.client.post(
            f"/api/fault/{ev_id}/recalculate",
            json={"reason": "上传最新WPS表后重算"},
        ).get_json()
        self.assertEqual(len(recalc["iepl"]), orig_count + 1)
        self.assertEqual(recalc["event_meta"]["snapshot_history_count"], 1)

        # 5) 无确认参数直接 DELETE 被业务锁拒绝；带正确海缆名与原因软作废后可恢复
        del_blocked = self.client.delete(f"/api/fault/{ev_id}")
        self.assertEqual(del_blocked.status_code, 400)

        void_ok = self.client.post(
            f"/api/fault/{ev_id}/void",
            json={"confirm_cable": "NCP S3", "reason": "演练误录清理"},
        ).get_json()
        self.assertEqual(len(void_ok["events"]), 0)
        self.assertEqual(len(void_ok["deleted_events"]), 1)

        restored = self.client.post(f"/api/deleted-fault/{ev_id}/restore").get_json()
        self.assertEqual(len(restored["events"]), 1)
        self.assertEqual(len(restored["deleted_events"]), 0)

    def test_r5_causal_fault_time_ordering_and_three_leg_differential(self):
        # 故意先录较晚的 11-09 NCP S3，再补录较早的 09-22 TPE S4 和 10-30 TPE S1N，随后重算 NCP S3：
        # 1) 10-30 TPE S1N 排在 11-09 前 -> EP097/EP016 判为主备双断；
        # 2) 09-22 TPE S4 排在 11-09 前 -> 串联已死腿 TPE/CU-SEL/CU EP001 不重复出现，
        #    而独立第 3 腿新断的 SHI/CU-SNG/CU EP999 正确纳入！
        r_ncp = self.client.post("/api/fault", json={"cable_id": "NCP_S3", "fault_time": "2026-11-09T21:31"})
        ncp_id = r_ncp.get_json()["event_id"]

        self.client.post(
            "/api/fault",
            json={"cable_id": "TPE_S4", "fault_time": "2026-09-22T15:45", "concurrent_confirmed": True},
        )
        self.client.post(
            "/api/external-fault",
            json={"cable_id": "TPE_S1N", "fault_time": "2026-10-30T19:24"},
        )

        recalc = self.client.post(
            f"/api/fault/{ncp_id}/recalculate", json={"reason": "补录前序故障后核验因果顺序"}
        ).get_json()
        cids = {c["circuit_id"]: c["impact_status"] for c in recalc["iepl"]}
        self.assertEqual(set(recalc["broken_before"]), {"TPE_S4", "TPE_S1N"})
        self.assertEqual(cids.get("SHI/CU-TOK/CU EP097"), "主备双断")
        self.assertNotIn("TPE/CU-SEL/CU EP001", cids)
        self.assertEqual(cids.get("SHI/CU-SNG/CU EP999"), "备用")

    def test_r3_drill_endpoints_never_touch_fault_state_file(self):
        # 先校准生成正式 fault_state.json，记录其字节内容与 mtime
        cal = self.client.post("/api/admin/calibrate-202612", json={})
        self.assertEqual(cal.status_code, 200)
        self.assertEqual(len(cal.get_json()["active_concurrent"]), 5)

        with open(self.state_file, "rb") as f:
            before_bytes = f.read()
        before_mtime = os.path.getmtime(self.state_file)

        page = self.client.get("/drill")
        self.assertEqual(page.status_code, 200)

        drill_res = self.client.post(
            "/api/drill/analyze",
            json={
                "mode": "differential",
                "target_cable_id": "APG_S4",
                "fault_time": "2026-12-08T16:00",
                "prior_broken_ids": ["TPE_S2"],
            },
        )
        self.assertEqual(drill_res.status_code, 200)
        djson = drill_res.get_json()
        self.assertTrue(djson["is_drill"])
        self.assertIn("【模拟演练试算 · 严禁对外发送】", djson["reports"]["follow_wechat"])
        iepl_map = {c["circuit_id"]: c["impact_status"] for c in djson["iepl"]}
        self.assertEqual(iepl_map.get("SHI/CU-SEL/KT EP006"), "主备双断")

        dl_res = self.client.post(
            "/api/drill/download",
            json={
                "mode": "differential",
                "target_cable_id": "APG_S4",
                "fault_time": "2026-12-08T16:00",
                "prior_broken_ids": ["TPE_S2"],
            },
        )
        self.assertEqual(dl_res.status_code, 200)
        wb = openpyxl.load_workbook(BytesIO(dl_res.data), read_only=True)
        try:
            self.assertIn("模拟演练", wb.active["A1"].value)
        finally:
            wb.close()

        # 验证演练完整五阶段流程（保存首报申告数、下载专业主管文件、勾选渠道），全程不修改 fault_state.json
        wf_save = self.client.post(
            "/api/drill/workflow",
            json={
                "action": "save_fields",
                "mode": "differential",
                "target_cable_id": "APG_S3",
                "fault_time": "2026-12-08T16:00",
                "prior_broken_ids": ["TPE_S2"],
                "stage_id": "first_report",
                "fields": {"complaint_count": "0"},
                "workflow_state": None,
            },
        )
        self.assertEqual(wf_save.status_code, 200)
        wf_state = wf_save.get_json()["workflow_state"]

        sup_res = self.client.post(
            "/api/drill/supervisor-download",
            json={
                "mode": "differential",
                "target_cable_id": "APG_S3",
                "fault_time": "2026-12-08T16:00",
                "prior_broken_ids": ["TPE_S2"],
                "stage_id": "first_report",
                "workflow_state": wf_state,
            },
        )
        self.assertEqual(sup_res.status_code, 200)

        with open(self.state_file, "rb") as f:
            after_bytes = f.read()
        after_mtime = os.path.getmtime(self.state_file)
        self.assertEqual(before_bytes, after_bytes)
        self.assertEqual(before_mtime, after_mtime)

    def test_r7_datasource_freshness_levels(self):
        from datetime import datetime, timedelta

        for days_ago, expected in ((0, "fresh"), (10, "stale_warn"), (20, "stale_danger")):
            ts = (datetime.now() - timedelta(days=days_ago, hours=1)).isoformat(timespec="seconds")
            with open(self.meta_file, "w", encoding="utf-8") as f:
                json.dump({"original_name": "t.xlsx", "uploaded_at": ts}, f)
            fp = data_source.get_source_fingerprint()
            self.assertEqual(fp["freshness_level"], expected)

    def test_duty_machine_sync_script_cleans_stray_records_and_sets_five_cables(self):
        import sync_current_faults

        # 模拟值班机当前状态（含误写为 11-11 的 NCP_S3、TPE_S4 及一条多余未修复测试记录 APG_S4，缺 APCN2_S3 与青岛）
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "events": [
                        {"id": "ev-ncp", "cable_id": "NCP_S3", "fault_time": "2026-11-11T14:13", "created_at": "2026-12-02T07:40:02"},
                        {"id": "ev-tpe4", "cable_id": "TPE_S4", "fault_time": "2026-09-22T17:37", "created_at": "2026-12-05T19:04:35"},
                        {"id": "ev-stray", "cable_id": "APG_S4", "fault_time": "2026-11-27T13:42", "created_at": "2026-11-27T13:45:58"},
                    ]
                },
                f,
            )

        out = sync_current_faults.sync_duty_state()
        self.assertEqual(
            set(out["shanghai_active"]),
            {
                ("APCN2 S3", "2026-08-26T14:37"),
                ("TPE S4", "2026-09-22T15:45"),
                ("NCP S3", "2026-11-09T21:31"),
            },
        )
        self.assertEqual(
            set(out["external_active"]),
            {
                ("TPE S1N", "2026-10-30T19:24"),
                ("TPE S2", "2026-11-05T12:47"),
            },
        )
        st = self.client.get("/api/state").get_json()
        self.assertEqual(len(st["deleted_events"]), 1)
        self.assertEqual(st["deleted_events"][0]["cable_id"], "APG_S4")


if __name__ == "__main__":
    unittest.main()
