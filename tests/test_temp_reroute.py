import os
import tempfile
import unittest
from unittest.mock import patch

import openpyxl

import circuit_analyzer
import data_source
from app import app, _analyze_event_independent_impact
from excel_builder import build_excel
from io import BytesIO


def _build_test_workbook(path: str, include_channel_col: bool = True) -> None:
    """构造含「金桥机房电路」「关闭电路」「临时路由倒接」的最小测试槽路表。"""
    wb = openpyxl.Workbook()
    ws_main = wb.active
    ws_main.title = "金桥机房电路"

    # 构造 91 列表头（覆盖 status=90）
    header1 = [""] * 91
    header1[1] = "Site A"
    header1[10] = "Site B"
    header1[12] = "客户信息"
    header1[22] = "电路代号"
    header1[26] = "第一路由"
    header1[27] = "第二路由"
    header1[28] = "第三路由"
    header1[29] = "第四路由"
    header1[34] = "电路带宽"
    header1[38] = "电路性质"
    header1[39] = "合作方式"
    header1[90] = "电路状态"
    ws_main.append(header1)
    ws_main.append([""] * 91)

    def add_main_row(
        cid, cust, site_a, site_b, bw, ctype, coop, r1, r2="", r3="", status="开通"
    ):
        row = [""] * 91
        row[1] = site_a
        row[10] = site_b
        row[12] = cust
        row[22] = cid
        row[26] = r1
        row[27] = r2
        row[28] = r3
        row[34] = bw
        row[38] = ctype
        row[39] = coop
        row[90] = status
        ws_main.append(row)

    # 1. 单腿 IP 电路：原 NCP S3，临时导通至 APG S4（倒接表带 R 后缀）
    add_main_row(
        "BEI/CU-LAX/CU OTU4-007", "联通国际IP", "上海", "美国",
        "100G", "IP", "未注明", "NCP S3",
    )
    # 2. 双腿专线：原 NCP S3 + TPE青岛，主用腿临时导通至 APG S3
    add_main_row(
        "已临时导通 SHI/CU-TOK/CU EP097\n本地电路编号 00T372794",
        "钻石客户A", "上海", "日本", "100G", "IEPL", "Outbound", "NCP S3", "TPE青岛",
    )
    # 3 & 4. 同一通道下的两条双腿专线（各自有不同的第二保护路由！）
    add_main_row(
        "DLN/CU-TOK/CU EP003", "通道客户1", "辽宁", "日本",
        "45M", "IEPL", "Inbound", "TPE S1S", "NCP S3",
    )
    add_main_row(
        "BEI/CU-TOK/CU EP007", "通道客户2", "北京", "日本",
        "45M", "IEPL", "Outbound", "TPE S1S", "APCN2 S4A",
    )
    # 5. 双腿双断合并为 1 条临时路由的专线
    add_main_row(
        "SHI/CU-SNG/CU EP088", "双断合并客户", "上海", "新加坡",
        "10G", "IEPL", "Outbound", "APG S4", "APCN2 S3",
    )
    # 6. 主表已永久割接（主表是 TPE S2 + APG S4，倒接表残留旧 APCN2 S4A -> 不应误覆盖）
    add_main_row(
        "SZU/CU-SEL/KT EP002", "割接客户", "江苏", "韩国",
        "2M", "IEPL", "Inbound", "TPE S2", "APG S4",
    )
    # 7. 导通后写了模糊上海海缆名（TPE崇明 -> 不应盲目覆盖，需产生核验告警）
    add_main_row(
        "SHI/CU-SJO/CU GE10W003", "模糊测试IP", "上海", "美国",
        "10G", "IP", "未注明", "APG S4",
    )

    # 关闭电路表
    ws_closed = wb.create_sheet("关闭电路")
    ws_closed.append(header1)
    ws_closed.append([""] * 91)
    closed_row = [""] * 91
    closed_row[22] = "SHI/CU-TOK/CU EP061"
    ws_closed.append(closed_row)

    # 临时路由倒接表
    ws_temp = wb.create_sheet("临时路由倒接")
    if include_channel_col:
        ws_temp.append([
            "客户名称", "通道名称", "电路名称", "速率",
            "原路由", None, "导通后路由", None,
            "倒接时间", "倒接操作人", "倒接审核人", "备注（操作部门等）", "倒回时间",
        ])
        ws_temp.append([
            None, None, None, None,
            "海缆通道", "详细路由", "海缆通道", "详细路由",
            None, None, None, None, None,
        ])

        def t_row(cust, ch, cname, bw, orig_c, orig_d, new_c, new_d, back="", note=""):
            ws_temp.append([
                cust, ch, cname, bw, orig_c, orig_d, new_c, new_d,
                "2026-11-10", "集团", "上海", note, back,
            ])
    else:
        ws_temp.append([
            "客户名称", "电路名称", "速率",
            "原路由", None, "导通后路由", None,
            "倒接时间", "倒接操作人", "倒接审核人", "备注（操作部门等）", "倒回时间",
        ])
        ws_temp.append([
            None, None, None,
            "海缆通道", "详细路由", "海缆通道", "详细路由",
            None, None, None, None, None,
        ])

        def t_row(cust, ch, cname, bw, orig_c, orig_d, new_c, new_d, back="", note=""):
            combined = f"{ch}\n{cname}".strip() if ch else cname
            ws_temp.append([
                cust, combined, bw, orig_c, orig_d, new_c, new_d,
                "2026-11-10", "集团", "上海", note, back,
            ])

    # 有效 1：OTU4-007R（去 R 后缀匹配）NCP S3 -> APG S4
    t_row("", "", "BEI/CU-LAX/CU OTU4-007R", "100G", "NCP S3", "", "APG S4", "")
    # 有效 2：EP097 双腿只换第一腿 NCP S3 -> APG S3，保留 TPE青岛
    t_row("钻石客户A", "SHI/CU-TOK3/CU GE100L005R", "SHI/CU-TOK/CU EP097", "100G", "NCP S3", "", "APG S3", "")
    # 有效 3：整通道 VC4S014 一行带两条不同保护腿的电路 TPE S1S -> 青岛出口
    t_row(
        "", "SHI/CU-TOK/CU VC4S014",
        "DLN/CU-TOK/CU EP003R\nBEI/CU-TOK/CU EP007RR",
        "155M", "TPE S1S", "", "青岛出口", "",
    )
    # 有效 4：双断合并 APG S4 + APCN2 S3 -> 穗港陆缆
    t_row("双断合并客户", "", "SHI/CU-SNG/CU EP088R", "10G", "APG S4\nAPCN2 S3", "", "穗港陆缆", "")
    # 已倒回记录（倒回时间非空 -> 自动忽略）
    t_row("", "", "BEI/CU-LAX/CU OTU4-007R", "100G", "NCP S3", "", "TPE S1S", "", back="2026-11-20")
    # 边界 ①：外局借道上海海缆（不在主表，导通后为 APG S4）
    t_row("", "", "BEI/CU-SEL5/CU GE10W003R", "10G", "TPE S2", "不经过上海", "APG S4", "", note="青岛故障借道")
    # 告警 1：主表已割接，原路由不一致
    t_row("割接客户", "", "SZU/CU-SEL/KT EP002 R", "2M", "APCN2 S4A", "", "APG S3", "")
    # 告警 2：导通后上海出口未写具体段落
    t_row("模糊测试IP", "", "SHI/CU-SJO/CU GE10W003R", "10G", "APG S4", "", "TPE崇明", "")
    # 告警 3：已关闭电路
    t_row("", "", "SHI/CU-TOK/CU EP061", "1G", "APG S4", "", "NCP S1.1", "")

    wb.save(path)
    wb.close()


class TempRerouteTests(unittest.TestCase):
    def tearDown(self):
        circuit_analyzer.invalidate_cache()

    def test_scheme_a_leg_replacement_and_both_header_layouts(self):
        for include_channel_col in (True, False):
            with self.subTest(include_channel_col=include_channel_col):
                with tempfile.TemporaryDirectory() as tmp:
                    xlsx_path = os.path.join(tmp, "table.xlsx")
                    _build_test_workbook(xlsx_path, include_channel_col=include_channel_col)
                    circuit_analyzer.invalidate_cache()

                    with patch("circuit_analyzer._get_excel_path", return_value=xlsx_path):
                        status = data_source.get_status()
                        self.assertTrue(status["temp_reroute"]["sheet_present"])
                        self.assertEqual(status["temp_reroute"]["applied_circuit_count"], 5)
                        self.assertEqual(status["temp_reroute"]["external_transit_count"], 1)
                        self.assertEqual(status["temp_reroute"]["warning_count"], 3)

                        # 1) NCP S3 故障：OTU4-007 与 EP097 均已从 NCP S3 导走，不应误报为 NCP S3 中断；
                        #    而 EP003 的第二路由仍是原样保留的 NCP S3（第一路由已换为青岛出口），应判为备用受影响！
                        ncp_s3 = circuit_analyzer.analyze(["NCP_S3"])
                        ncp_ids = {c["circuit_id"]: c["impact_status"] for c in ncp_s3["circuits"]}
                        self.assertNotIn("BEI/CU-LAX/CU OTU4-007", ncp_ids)
                        self.assertNotIn("SHI/CU-TOK/CU EP097", ncp_ids)
                        self.assertEqual(ncp_ids.get("DLN/CU-TOK/CU EP003"), "备用")

                        # 检查 NCP S3 的折叠参考卡片包含已导走的 OTU4-007 和 EP097
                        state = {
                            "events": [{
                                "id": "ev-ncp",
                                "cable_id": "NCP_S3",
                                "fault_time": "2026-11-27T10:00",
                                "created_at": "2026-11-27T10:00:00",
                            }]
                        }
                        impact_ncp = _analyze_event_independent_impact(state, state["events"][0])
                        diverted_ids = {
                            d["circuit_id"]
                            for d in impact_ncp["temp_reroute_notes"]["diverted_away"]
                        }
                        self.assertEqual(
                            diverted_ids,
                            {"BEI/CU-LAX/CU OTU4-007", "SHI/CU-TOK/CU EP097"},
                        )

                        # 2) APG S3 故障：EP097 因临时导通在 APG S3（备腿仍保留 TPE青岛），命中为「主用」，
                        #    且导出 Excel 显示「APG S3（原：NCP S3）」
                        apg_s3 = circuit_analyzer.analyze(["APG_S3"])
                        ep097 = next(
                            c for c in apg_s3["circuits"]
                            if c["circuit_id"] == "SHI/CU-TOK/CU EP097"
                        )
                        self.assertEqual(ep097["impact_status"], "主用")
                        self.assertTrue(ep097["is_temp_rerouted"])
                        self.assertEqual(ep097["route1_display"], "APG S3（原：NCP S3）")
                        self.assertEqual(ep097["route2_display"], "TPE青岛")

                        wb_out = openpyxl.load_workbook(
                            BytesIO(build_excel("APG_S3", "2026-11-27T10:00", apg_s3["circuits"])),
                            read_only=True,
                        )
                        try:
                            ws_out = wb_out.active
                            self.assertEqual(ws_out.cell(4, 11).value, "APG S3（原：NCP S3）")
                            self.assertEqual(ws_out.cell(4, 12).value, "TPE青岛")
                        finally:
                            wb_out.close()

                        # 3) APG S4 故障：OTU4-007 临时路由再次中断（100G IP 计入损失），
                        #    GE10W003 因模糊写法未覆盖仍保留原 APG S4（10G IP），
                        #    EP088 已双断合并导通至穗港陆缆不计入中断，
                        #    且外局借道 GE10W003R 出现在 external_transits 折叠卡片但不计入 IP 带宽损失！
                        state_apg4 = {
                            "events": [{
                                "id": "ev-apg4",
                                "cable_id": "APG_S4",
                                "fault_time": "2026-11-27T11:00",
                                "created_at": "2026-11-27T11:00:00",
                            }]
                        }
                        impact_apg4 = _analyze_event_independent_impact(
                            state_apg4, state_apg4["events"][0]
                        )
                        self.assertEqual(impact_apg4["summary"]["ip_loss_gbps"], 110.0)
                        self.assertEqual(impact_apg4["summary"]["iepl_broken"], 0)
                        ext_names = [
                            x["circuit_name"]
                            for x in impact_apg4["temp_reroute_notes"]["external_transits"]
                        ]
                        self.assertEqual(ext_names, ["BEI/CU-SEL5/CU GE10W003R"])

                        # 4) APCN2 S4A 故障：整通道导通的 EP007 保留了其独有的第二路由 APCN2 S4A（备用），
                        #    而割接客户 EP002 的陈旧倒接记录未误覆盖
                        apcn2_s4a = circuit_analyzer.analyze(["APCN2_S4A"])
                        s4a_ids = {c["circuit_id"]: c["impact_status"] for c in apcn2_s4a["circuits"]}
                        self.assertEqual(s4a_ids.get("BEI/CU-TOK/CU EP007"), "备用")
                        self.assertNotIn("SZU/CU-SEL/KT EP002", s4a_ids)

    def test_bidirectional_date_window_and_1208_header_layout(self):
        """验证 R8 生效时间/倒回时间双向过滤，以及 12-08「业务电路名称 + 通道列填IP编号」新表头兼容。"""
        from datetime import date

        with tempfile.TemporaryDirectory() as tmp:
            xlsx_path = os.path.join(tmp, "table_1208_layout.xlsx")
            wb = openpyxl.Workbook()
            ws_main = wb.active
            ws_main.title = "金桥机房电路"
            h = [""] * 91
            h[1], h[10], h[12], h[22] = "Site A", "Site B", "客户信息", "电路代号"
            h[26], h[27], h[34], h[38], h[39], h[90] = "第一路由", "第二路由", "电路带宽", "电路性质", "合作方式", "电路状态"
            ws_main.append(h)
            ws_main.append([""] * 91)

            def add_c(cid, cust, r1, r2="", ctype="IEPL"):
                r = [""] * 91
                r[1], r[10], r[12], r[22] = "上海", "日本", cust, cid
                r[26], r[27], r[34], r[38], r[39], r[90] = r1, r2, "100G", ctype, "Outbound", "开通"
                ws_main.append(r)

            add_c("SHI/CU-TOK/CU EP097", "阿里云", "NCP S3", "TPE S1N")
            add_c("BEI/CU-LAX/CU OTU4-007", "国际IP", "NCP S3", "", ctype="IP")
            add_c("SHI/CU-SFO/CU OTU4-002", "通道列IP", "AAG香港", "", ctype="IP")

            ws_temp = wb.create_sheet("临时路由倒接")
            # 12-08 新表头：通道名称 | 业务电路名称 | 客户名称 | 速率 | 原路由 | | 导通后路由 | | 倒接时间 | 操作 | 审核 | 备注 | 倒回时间
            ws_temp.append([
                "通道名称", "业务电路名称", "客户名称", "速率",
                "原路由", None, "导通后路由", None,
                "倒接时间", "倒接操作人", "倒接审核人", "备注", "倒回时间",
            ])
            ws_temp.append([None, None, None, None, "海缆通道", "详细路由", "海缆通道", "详细路由"])
            # 1) 11-10 才导通，无倒回
            ws_temp.append(["", "SHI/CU-TOK/CU EP097", "阿里云", "100G", "NCP S3", "", "APG S3", "", "2026-11-10", "", "", "", ""])
            # 2) 11-05 导通，11-20 倒回（在 11-15 生效，在 11-25 已失效）
            ws_temp.append(["", "BEI/CU-LAX/CU OTU4-007R", "国际IP", "100G", "NCP S3", "", "APG S4", "", "2026-11-05", "", "", "", "2026-11-20"])
            # 3) 12-04 将 IP 电路号填在「通道名称」列，业务电路名称为空
            ws_temp.append(["SHI/CU-SFO/CU OTU4-002R", "", "通道列IP", "100G", "AAG香港", "", "TPE S1S", "", "2026-12-04", "", "", "", ""])
            wb.save(xlsx_path)
            wb.close()

            circuit_analyzer.invalidate_cache()
            with patch("circuit_analyzer._get_excel_path", return_value=xlsx_path):
                # A. 11-09 故障：11-10 的 EP097 事后导通不套用（仍走 NCP S3）；OTU4-007 在有效期内（已导至 APG S4）
                res_1109 = circuit_analyzer.analyze(["NCP_S3"], as_of_date=date(2026, 11, 9))
                ids_1109 = {c["circuit_id"]: c["impact_status"] for c in res_1109["circuits"]}
                self.assertIn("SHI/CU-TOK/CU EP097", ids_1109)
                self.assertNotIn("BEI/CU-LAX/CU OTU4-007", ids_1109)

                # B. 11-15 故障：EP097 已导走；OTU4-007 尚未倒回（11-20 才倒回），故在 APG S4 上命中！
                res_1115 = circuit_analyzer.analyze(["APG_S4"], as_of_date=date(2026, 11, 15))
                ids_1115 = {c["circuit_id"] for c in res_1115["circuits"]}
                self.assertIn("BEI/CU-LAX/CU OTU4-007", ids_1115)

                # C. 11-25 故障：OTU4-007 已于 11-20 倒回原路由 NCP S3，APG S4 不再受影响
                res_1125 = circuit_analyzer.analyze(["APG_S4"], as_of_date=date(2026, 11, 25))
                ids_1125 = {c["circuit_id"] for c in res_1125["circuits"]}
                self.assertNotIn("BEI/CU-LAX/CU OTU4-007", ids_1125)

                # D. 12-08 最新状态：通道列 IP OTU4-002R 成功识别替换至 TPE S1S
                res_1208 = circuit_analyzer.analyze(["TPE_S1S"], as_of_date=date(2026, 12, 8))
                ids_1208 = {c["circuit_id"] for c in res_1208["circuits"]}
                self.assertIn("SHI/CU-SFO/CU OTU4-002", ids_1208)

    def test_1210_merged_circuit_and_customer_header_layout(self):
        """验证 12-10 表头（通道名称 | 业务电路及客户名称）及电路号填在通道列、第二列填集团IP或电路+客户多行的兼容。"""
        with tempfile.TemporaryDirectory() as tmp:
            xlsx_path = os.path.join(tmp, "table_1210_layout.xlsx")
            wb = openpyxl.Workbook()
            ws_main = wb.active
            ws_main.title = "金桥机房电路"
            h = [""] * 91
            h[1], h[10], h[12], h[22] = "Site A", "Site B", "客户信息", "电路代号"
            h[26], h[27], h[34], h[38], h[39], h[90] = "第一路由", "第二路由", "电路带宽", "电路性质", "合作方式", "电路状态"
            ws_main.append(h)
            ws_main.append([""] * 91)

            def add_c(cid, cust, r1, r2="", ctype="IEPL"):
                r = [""] * 91
                r[1], r[10], r[12], r[22] = "上海", "日本", cust, cid
                r[26], r[27], r[34], r[38], r[39], r[90] = r1, r2, "100G", ctype, "Outbound", "开通"
                ws_main.append(r)

            add_c("BEI/CU-LAX/CU OTU4-007", "国际IP", "NCP S3", "", ctype="IP")
            add_c("SHI/CU-TOK/CU EP097", "阿里云", "NCP S3", "TPE S1N")
            add_c("SHI/CU-TPE/CU EP009", "深圳希沫", "TPE S4", "")

            ws_temp = wb.create_sheet("临时路由倒接")
            ws_temp.append([
                "通道名称", "业务电路及客户名称", "速率",
                "原路由", None, "导通后路由", None,
                "倒接时间", "倒接操作人", "倒接审核人", "备注", "倒回时间",
            ])
            ws_temp.append([None, None, None, "海缆通道", "详细路由", "海缆通道", "详细路由"])
            # 1) 通道列填 IP 电路号，业务电路及客户名称列填“集团IP”
            ws_temp.append(["BEI/CU-LAX/CU OTU4-007R", "集团IP", "100G", "NCP S3", "", "APG S4", "", "2026-11-10", "", "", "", ""])
            # 2) 业务电路及客户名称列同时写电路号与换行客户名
            ws_temp.append(["SHI/CU-TOK3/CU GE100L005R", "\nSHI/CU-TOK/CU EP097\n阿里云计算有限公司", "100G", "NCP S3", "", "APG S3", "", "2026-11-10", "", "", "", ""])
            ws_temp.append(["SHI/CU-TPE/CU GE1L007", "SHI/CU-TPE/CU EP009\n深圳希沫商贸有限公司", "1G", "TPE S4", "", "C2C", "", "2026-12-09", "", "", "", ""])
            wb.save(xlsx_path)
            wb.close()

            circuit_analyzer.invalidate_cache()
            with patch("circuit_analyzer._get_excel_path", return_value=xlsx_path):
                st = data_source.get_status()
                self.assertEqual(st["temp_reroute"]["applied_circuit_count"], 3)
                self.assertEqual(st["temp_reroute"]["warning_count"], 0)
                tpe4 = circuit_analyzer.analyze(["TPE_S4"])
                self.assertEqual(len(tpe4["circuits"]), 0)  # EP009 已成功临时导走


if __name__ == "__main__":
    unittest.main()
