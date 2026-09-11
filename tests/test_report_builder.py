import unittest

from report_builder import build_reports


class ReportBuilderTests(unittest.TestCase):
    def test_full_stage_templates_and_wechat_grouping(self):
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
            "iepl_broken": 3,
            "iepl_broken_sh": 2,
        }
        circuits = [
            {"customer": "中华电信", "site_a": "上海", "site_b": "美国", "bandwidth": "10G"},
            {"customer": "中华电信", "site_a": "上海", "site_b": "美国", "bandwidth": "10G"},
            {"customer": "测试客户", "site_a": "北京", "site_b": "日本", "bandwidth": "1G"},
        ]

        reports = build_reports("TPE_S4", event["fault_time"], summary, circuits, event)

        phone = reports["stages"]["first_report"]["phone"]
        self.assertIn("集团监控：01066073715", phone)
        self.assertIn("三级经理邹斌：18601723639", phone)
        self.assertIn("传报内容", phone)
        first_email = reports["stages"]["first_report"]["email"]
        self.assertIn("标题：8月30日TPE海缆S4段（崇明-淡水）中断", first_email)
        self.assertIn("正文：\n经与崇明登陆站确认", first_email)
        self.assertIn("中华电信：上海-美国 2*10G", reports["stages"]["impact_report"]["wechat"])
        self.assertIn("3条客户专线", reports["stages"]["impact_report"]["wechat"])
        self.assertIn("其中上海落地2条", reports["stages"]["impact_report"]["wechat"])
        self.assertNotIn("测试客户", reports["stages"]["impact_report"]["wechat"])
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

    def test_non_shanghai_only_has_no_wechat_details_for_any_cable(self):
        from cable_config import CABLES

        summary = {
            "ip_loss_gbps": 20, "ip_loss_sh_gbps": 0,
            "iepl_broken": 1, "iepl_broken_sh": 0,
        }
        circuits = [{
            "customer": "经转上海客户", "site_a": "北京", "site_b": "日本",
            "bandwidth": "10G", "is_shanghai": False,
        }]
        for cable in CABLES:
            with self.subTest(cable=cable["id"]):
                reports = build_reports(cable["id"], "2026-09-11T10:00", summary, circuits)
                wechat = reports["stages"]["impact_report"]["wechat"]
                self.assertIn("IP损失20G带宽，其中上海落地0G", wechat)
                self.assertIn("1条客户专线中断，其中上海落地0条", wechat)
                self.assertTrue(wechat.endswith("具体为：\n\n无"))
                self.assertNotIn("经转上海客户", wechat)
                self.assertEqual(reports["follow_wechat"], wechat)

    def test_analysis_response_keeps_all_circuits_but_limits_wechat_details(self):
        from copy import deepcopy
        from io import BytesIO
        from unittest.mock import patch

        import openpyxl
        from circuit_analyzer import analyze
        from app import app, _build_analysis_response_from_result
        from excel_builder import build_excel

        def circuit(customer, site_a, type_="IEPL", route2=""):
            return {
                "customer": customer, "site_a": site_a, "site_b": "日本",
                "circuit_id": customer, "bandwidth": "10G", "type": type_,
                "route1": "APG S3", "route2": route2, "route3": "", "route4": "",
            }

        circuits = [
            circuit("上海中断客户", "上海"),
            circuit("上海中断客户", "上海"),
            circuit("北京中断客户", "北京"),
            circuit("上海受保护客户", "上海", route2="TPE S1S"),
            circuit("上海IP", "上海", "IP"),
            circuit("北京IP", "北京", "IP"),
        ]
        with patch("circuit_analyzer.load_circuits", return_value=circuits):
            result = analyze(["APG_S3"])
        original = deepcopy(result)
        with app.app_context():
            response = _build_analysis_response_from_result(
                result, "APG_S3", "2026-09-11T10:00", [], ["APG_S3"]
            ).get_json()
        wechat = response["reports"]["follow_wechat"]
        self.assertIn("3条客户专线中断，其中上海落地2条", wechat)
        self.assertIn("IP损失20G带宽，其中上海落地10G", wechat)
        self.assertEqual(wechat.split("具体为：\n\n")[1], "- 上海中断客户：上海-日本 2*10G")
        self.assertEqual(len(response["iepl"]), 4)
        self.assertEqual(len(response["ip"]), 2)
        self.assertEqual(result, original)
        workbook = openpyxl.load_workbook(BytesIO(build_excel(
            "APG_S3", "2026-09-11T10:00", result["circuits"]
        )), read_only=True)
        try:
            exported_customers = [row[2] for row in workbook.active.iter_rows(
                min_row=4, values_only=True
            )]
            self.assertIn("北京中断客户", exported_customers)
            self.assertIn("上海受保护客户", exported_customers)
        finally:
            workbook.close()


if __name__ == "__main__":
    unittest.main()
