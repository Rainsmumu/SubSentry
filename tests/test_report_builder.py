import unittest

from report_builder import build_reports


class ReportBuilderTests(unittest.TestCase):
    def test_full_stage_templates_and_wechat_outbound_grouping(self):
        event = {
            "cable_id": "TPE_S4",
            "fault_time": "2026-08-30T14:37",
            "workflow": {
                "fields": {
                    "breakpoint_report": {"distance_km": "126.4", "complaint_count": "2"},
                    "repair_plan_report": {
                        "repair_start_date": "2026-09-02",
                        "expected_restore_date": "2026-09-04",
                        "complaint_count": "3",
                    },
                    "final_report": {
                        "actual_restore_time": "2026-09-03T22:18",
                        "fault_cause": "外力损伤",
                        "complaint_count": "3",
                    },
                },
            },
        }
        summary = {
            "ip_loss_gbps": 13,
            "ip_loss_sh_gbps": 13,
            "iepl_broken": 4,
            "iepl_broken_sh": 3,
            "iepl_broken_sh_outbound": 2,
        }
        circuits = [
            {
                "customer": "中华电信", "site_a": "上海", "site_b": "美国",
                "bandwidth": "10G", "cooperation": "Outbound",
            },
            {
                "customer": "中华电信", "site_a": "上海", "site_b": "美国",
                "bandwidth": "10G", "cooperation": "Outbound",
            },
            {
                "customer": "沃达丰项目", "site_a": "上海", "site_b": "日本",
                "bandwidth": "10G", "cooperation": "Inbound",
            },
            {
                "customer": "测试客户", "site_a": "北京", "site_b": "日本",
                "bandwidth": "1G", "cooperation": "Outbound",
            },
        ]

        reports = build_reports("TPE_S4", event["fault_time"], summary, circuits, event)

        phone = reports["stages"]["first_report"]["phone"]
        self.assertIn("集团监控：01066073715", phone)
        self.assertIn("三级经理邹斌：18601723639", phone)
        self.assertIn("传报内容", phone)
        first_email = reports["stages"]["first_report"]["email"]
        self.assertIn("标题：8月30日TPE海缆S4段（崇明-淡水）中断", first_email)
        self.assertIn("正文：\n经与崇明登陆站确认", first_email)
        wechat = reports["stages"]["impact_report"]["wechat"]
        self.assertIn("4条客户专线中断，其中上海落地Outbound电路2条，具体为：", wechat)
        self.assertIn("中华电信：上海-美国 2*10G", wechat)
        self.assertNotIn("沃达丰项目", wechat)
        self.assertNotIn("测试客户", wechat)
        self.assertNotIn("北京-日本", reports["follow_wechat"])
        self.assertIn("126.4公里", reports["stages"]["breakpoint_report"]["email"])
        self.assertIn("2026年9月2日", reports["stages"]["repair_plan_report"]["sms"])
        self.assertIn("2026年9月3日修复", reports["stages"]["final_report"]["email"])

        sms_reports = (
            reports["stages"]["first_report"]["sms"],
            reports["stages"]["breakpoint_report"]["sms"],
            reports["stages"]["repair_plan_report"]["sms"],
            reports["stages"]["final_report"]["sms"],
        )
        self.assertIn("8月30日14:37 TPE", sms_reports[0])
        for sms in sms_reports[1:]:
            self.assertIn("8月30日 TPE", sms)
        for sms in sms_reports:
            self.assertNotIn("8月30日，", sms)
        self.assertNotIn("8月30日14:37，", sms_reports[0])

    def test_zero_shanghai_outbound_ends_with_period_without_trailing_placeholder(self):
        from cable_config import CABLES

        summary = {
            "ip_loss_gbps": 20,
            "ip_loss_sh_gbps": 0,
            "iepl_broken": 2,
            "iepl_broken_sh": 1,
            "iepl_broken_sh_outbound": 0,
        }
        circuits = [
            {
                "customer": "上海Inbound客户", "site_a": "上海", "site_b": "日本",
                "bandwidth": "10G", "is_shanghai": True, "cooperation": "Inbound",
            },
            {
                "customer": "经转上海客户", "site_a": "北京", "site_b": "日本",
                "bandwidth": "10G", "is_shanghai": False, "cooperation": "Outbound",
            },
        ]
        for cable in CABLES:
            with self.subTest(cable=cable["id"]):
                reports = build_reports(cable["id"], "2026-09-11T10:00", summary, circuits)
                wechat = reports["stages"]["impact_report"]["wechat"]
                self.assertIn("IP损失20G带宽，其中上海落地0G", wechat)
                self.assertTrue(
                    wechat.endswith("2）2条客户专线中断，其中上海落地Outbound电路0条。")
                )
                self.assertNotIn("具体为", wechat)
                self.assertNotIn("上海Inbound客户", wechat)
                self.assertNotIn("经转上海客户", wechat)
                self.assertEqual(reports["follow_wechat"], wechat)

    def test_analysis_response_keeps_full_shanghai_summary_but_limits_wechat_to_outbound(self):
        from copy import deepcopy
        from io import BytesIO
        from unittest.mock import patch

        import openpyxl
        from circuit_analyzer import analyze
        from app import app, _build_analysis_response_from_result, _ensure_summary_outbound
        from excel_builder import build_excel

        def circuit(customer, site_a, type_="IEPL", route2="", cooperation="Outbound"):
            return {
                "customer": customer, "site_a": site_a, "site_b": "日本",
                "circuit_id": customer, "bandwidth": "10G", "type": type_,
                "cooperation": cooperation,
                "route1": "APG S3", "route2": route2, "route3": "", "route4": "",
            }

        circuits = [
            circuit("上海Outbound客户", "上海", cooperation="Outbound"),
            circuit("上海Outbound客户", "上海", cooperation="Outbound"),
            circuit("上海Inbound客户", "上海", cooperation="Inbound"),
            circuit("北京Outbound客户", "北京", cooperation="Outbound"),
            circuit("上海受保护客户", "上海", route2="TPE S1S", cooperation="Outbound"),
            circuit("上海IP", "上海", "IP", cooperation="未注明"),
            circuit("北京IP", "北京", "IP", cooperation="未注明"),
        ]
        with patch("circuit_analyzer.load_circuits", return_value=circuits):
            result = analyze(["APG_S3"])
        original = deepcopy(result)
        with app.app_context():
            response = _build_analysis_response_from_result(
                result, "APG_S3", "2026-09-11T10:00", [], ["APG_S3"]
            ).get_json()

        # 页面统计卡片与主管 Excel 使用的 iepl_broken_sh 保持全量上海落地（3条），微信仅列 Outbound（2条）
        self.assertEqual(response["summary"]["iepl_broken"], 4)
        self.assertEqual(response["summary"]["iepl_broken_sh"], 3)
        self.assertEqual(response["summary"]["iepl_broken_sh_outbound"], 2)

        wechat = response["reports"]["follow_wechat"]
        self.assertIn("4条客户专线中断，其中上海落地Outbound电路2条，具体为：", wechat)
        self.assertIn("IP损失20G带宽，其中上海落地10G", wechat)
        self.assertEqual(wechat.split("具体为：\n\n")[1], "- 上海Outbound客户：上海-日本 2*10G")
        self.assertEqual(len(response["iepl"]), 5)
        self.assertEqual(len(response["ip"]), 2)
        self.assertEqual(result, original)

        # 验证旧快照缺省 iepl_broken_sh_outbound 时的兼容补算
        legacy_summary = {"iepl_broken": 4, "iepl_broken_sh": 3}
        backfilled = _ensure_summary_outbound(legacy_summary, result["circuits"])
        self.assertEqual(backfilled["iepl_broken_sh_outbound"], 2)

        workbook = openpyxl.load_workbook(BytesIO(build_excel(
            "APG_S3", "2026-09-11T10:00", result["circuits"]
        )), read_only=True)
        try:
            exported_customers = [row[2] for row in workbook.active.iter_rows(
                min_row=4, values_only=True
            )]
            self.assertIn("上海Inbound客户", exported_customers)
            self.assertIn("北京Outbound客户", exported_customers)
            self.assertIn("上海受保护客户", exported_customers)
        finally:
            workbook.close()


if __name__ == "__main__":
    unittest.main()
