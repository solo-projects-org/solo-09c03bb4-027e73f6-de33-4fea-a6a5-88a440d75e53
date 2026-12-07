#!/usr/bin/env python3
"""行道树核对系统自测：核心规则 + Flask 端到端（含 SQLite、后台核查、
换报撤下、放行闸门、样例与报告导出）。

运行：``python3 tests/self_test.py``（需要 Flask；容器内由 requirements 提供）。
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

# 让测试使用独立临时数据目录，并在导入 app 之前设置
_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))
_TEST_DATA = tempfile.mkdtemp(prefix="census-selftest-")
os.environ["CENSUS_DATA_DIR"] = _TEST_DATA

from app import sample_data  # noqa: E402
from app.dbf_reader import parse_dbf  # noqa: E402
from app.reconcile import norm_text, reconcile  # noqa: E402
from app import create_app, services  # noqa: E402
from app.db import db_conn  # noqa: E402

CSV_BYTES = sample_data.build_csv_bytes()
ISSUES_DBF = sample_data.build_issues_dbf_bytes()
CLEAN_DBF = sample_data.build_clean_dbf_bytes()
ISSUES_CSV_NAME = sample_data.CSV_FILENAME
ISSUES_DBF_NAME = sample_data.ISSUES_DBF_FILENAME
CLEAN_DBF_NAME = sample_data.CLEAN_DBF_FILENAME


def wait_for_check(client, check_id: int, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        resp = client.get(f"/api/checks/{check_id}")
        if resp.status_code != 200:
            raise AssertionError(f"轮询核查状态失败：HTTP {resp.status_code}")
        data = resp.get_json()["check"]
        last = data
        if data["status"] != "running":
            return data
        time.sleep(0.1)
    raise AssertionError(f"核查 #{check_id} 超时未完成，最后状态：{last}")


class CoreRuleTests(unittest.TestCase):
    def test_norm_only_strips_ascii_trailing_spaces(self):
        self.assertEqual(norm_text("香樟   "), "香樟")
        self.assertEqual(norm_text("香樟 "), "香樟")
        # 制表符、全角空格、前导空格不在忽略范围
        self.assertEqual(norm_text("香樟\t "), "香樟\t")
        self.assertEqual(norm_text("　香樟　"), "　香樟　")
        self.assertEqual(norm_text(" 香樟"), " 香樟")
        self.assertEqual(norm_text(None), "")

    def test_dbf_parser_physical_rows_deleted_and_decode_error(self):
        table = parse_dbf(ISSUES_DBF)
        self.assertEqual([f.name for f in table.fields], sample_data.COLUMNS)
        self.assertEqual(len(table.records), 9)
        # 物理行 3 为标删
        self.assertTrue(table.records[2].deleted)
        self.assertEqual(table.records[2].physical_row, 3)
        # 物理行 7 解码失败，字段为备注
        bad = table.records[6]
        self.assertEqual(bad.physical_row, 7)
        self.assertTrue(bad.decode_errors)
        self.assertEqual(bad.decode_errors[0]["field"], "备注")
        self.assertIn("ff", bad.decode_errors[0]["hex"])
        # 行号连续
        self.assertEqual([r.physical_row for r in table.records], list(range(1, 10)))

    def test_issues_sample_full_category_counts(self):
        r = reconcile(CSV_BYTES, ISSUES_DBF, "树号")
        self.assertFalse(r["consistent"])
        s = r["stats"]
        self.assertEqual(s["csv_data_rows"], 8)
        self.assertEqual(s["dbf_records_total"], 9)
        self.assertEqual(s["dbf_active_rows"], 7)
        self.assertEqual(s["dbf_deleted_rows"], 1)
        self.assertEqual(s["missing_count"], 2)
        self.assertEqual(s["absent_missing_count"], 1)   # T003
        self.assertEqual(s["deleted_missing_count"], 1)  # T004
        self.assertEqual(s["extra_count"], 1)            # T009
        self.assertEqual(s["duplicate_key_count"], 1)   # T006
        self.assertEqual(s["duplicate_active_row_count"], 2)
        self.assertEqual(s["mismatch_group_count"], 3)
        self.assertEqual(s["field_diff_count"], 4)
        self.assertEqual(s["decode_error_count"], 1)

        missing_keys = {m["key"]: m["reason"] for m in r["missing"]}
        self.assertEqual(missing_keys, {"T003": "absent", "T004": "dbf_marked_deleted"})
        self.assertEqual(r["extra"][0]["key"], "T009")
        dup = r["duplicates"][0]
        self.assertEqual(dup["key"], "T006")
        self.assertEqual([row["physical_row"] for row in dup["rows"]], [5, 6])

        diffs = {(m["key"], m["dbf_physical_row"], d["column"]): d
                 for m in r["mismatches"] for d in m["fields"]}
        self.assertIn(("T002", 2, "树种"), diffs)
        self.assertEqual(diffs[("T002", 2, "树种")]["csv_raw"], "法桐")
        self.assertTrue(diffs[("T002", 2, "树种")]["dbf_raw"].startswith("樟树"))
        self.assertNotEqual(
            diffs[("T002", 2, "树种")]["csv_value"],
            diffs[("T002", 2, "树种")]["dbf_value"],
        )
        self.assertIn(("T005", 4, "胸径"), diffs)
        trunc = diffs[("T005", 4, "位置")]
        self.assertEqual(trunc["csv_raw"], "解放大道200号")
        self.assertTrue(trunc["dbf_raw"].startswith("解放大道"))
        self.assertEqual(trunc["dbf_value"], "解放大道")
        self.assertTrue(trunc["truncated"])
        self.assertFalse(diffs[("T002", 2, "树种")].get("truncated"))
        self.assertIn(("T006", 6, "位置"), diffs)

        # 仅末尾空格不同的 T001 / T008 不得出现在不符清单
        mismatch_keys = {m["key"] for m in r["mismatches"]}
        self.assertNotIn("T001", mismatch_keys)
        self.assertNotIn("T008", mismatch_keys)

        # 解码失败行号
        self.assertEqual(r["decode_errors"][0]["physical_row"], 7)

    def test_clean_sample_is_fully_consistent(self):
        r = reconcile(CSV_BYTES, CLEAN_DBF, "树号")
        self.assertTrue(r["consistent"], msg=json.dumps(r["stats"], ensure_ascii=False))
        self.assertEqual(r["stats"]["matched_keys"], 8)

    def test_csv_bom_and_trailing_spaces(self):
        # build_csv_bytes 带 UTF-8 BOM；直接核对不应因 BOM 把首列名读成 ﻿树号
        r = reconcile(CSV_BYTES, CLEAN_DBF, "树号")
        self.assertTrue(r["columns"]["columns_match"])
        self.assertEqual(r["columns"]["csv_headers"][0], "树号")

    def test_column_mismatch_is_blocking(self):
        # 在表头把「备注」扩成两列（用纯 UTF-8 字节匹配，避开 BOM）
        header_old = "备注".encode("utf-8")
        csv_extra = CSV_BYTES.replace(header_old, "备注,额外列".encode("utf-8"), 1)
        r = reconcile(csv_extra, CLEAN_DBF, "树号")
        self.assertFalse(r["columns"]["columns_match"])
        self.assertIn("额外列", r["columns"]["only_in_csv"])
        self.assertFalse(r["consistent"])


class WebFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.testing = True
        cls.client = cls.app.test_client()

    def upload(self, role: str, filename: str, data: bytes):
        return self.client.post(
            f"/api/uploads/{role}",
            data={"file": (io.BytesIO(data), filename)},
            content_type="multipart/form-data",
        )

    def test_01_health_and_home(self):
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["ok"])
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("行道树普查核对系统".encode(), resp.data)

    def test_02_upload_invalid_utf8_csv_rejected(self):
        resp = self.upload("csv", "bad.csv", b"\xff\xfe\x00\nnot-utf8")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("UTF-8", resp.get_json()["error"])

    def test_03_upload_issues_pair_and_check_blocks_release(self):
        r = self.upload("csv", ISSUES_CSV_NAME, CSV_BYTES)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertFalse(r.get_json()["unchanged"])
        r = self.upload("dbf", ISSUES_DBF_NAME, ISSUES_DBF)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))

        r = self.client.post("/api/checks", json={"key_column": "树号"})
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        cid = r.get_json()["check_id"]

        check = wait_for_check(self.client, cid)
        self.assertEqual(check["status"], "done")
        self.assertEqual(check["consistent"], 0)
        self.assertTrue(check["current"])
        self.assertEqual(check["result"]["stats"]["decode_error_count"], 1)

        # 不一致时下载被闸门拦截
        resp = self.client.get("/release/current-dbf")
        self.assertEqual(resp.status_code, 403)
        self.assertIn("下载尚未开放".encode(), resp.data)

        # 详情页与报告可访问
        self.assertEqual(self.client.get(f"/checks/{cid}").status_code, 200)
        report = self.client.get(f"/checks/{cid}/report.csv")
        self.assertEqual(report.status_code, 200)
        text = report.data.decode("utf-8-sig")
        self.assertIn("问题类别", text)
        self.assertIn("缺失-标删行", text)
        self.assertIn("DBF解码失败", text)
        self.assertIn("T006", text)

        # 非法键列
        r = self.client.post("/api/checks", json={"key_column": "不存在的列"})
        self.assertEqual(r.status_code, 400)

    def test_04_load_clean_samples_passes_and_release_downloads(self):
        # 一键载入一致样例（CSV 与已上传的问题样例 CSV 同字节 -> CSV 去重；
        # DBF 换成 clean -> 现行对变化，旧核查变 stale）
        r = self.client.post("/api/samples/load", json={"kind": "clean"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        state = r.get_json()["state"]
        self.assertEqual(state["current"]["dbf"]["original_filename"], CLEAN_DBF_NAME)

        # 旧核查不再对应现行表，但结果仍可读取
        old_id = self._old_check_id()
        old = self.client.get(f"/api/checks/{old_id}").get_json()["check"]
        self.assertFalse(old["current"])
        self.assertEqual(old["status"], "done")
        self.assertIsNotNone(old["result"])
        page = self.client.get(f"/checks/{old_id}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("已换报".encode(), page.data)

        # 对现行表发起新核查（自动识别键列）
        r = self.client.post("/api/checks", json={})
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        cid = r.get_json()["check_id"]
        check = wait_for_check(self.client, cid)
        self.assertEqual(check["consistent"], 1, msg=json.dumps(check.get("result"), ensure_ascii=False))
        self.assertTrue(check["current"])

        state = self.client.get("/api/state").get_json()["state"]
        self.assertTrue(state["release"]["eligible"])
        self.assertEqual(state["release"]["check_id"], cid)

        # 放行下载：字节必须与现行 DBF 完全一致
        resp = self.client.get("/release/current-dbf")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, CLEAN_DBF)
        cd = resp.headers.get("Content-Disposition", "")
        self.assertIn(CLEAN_DBF_NAME, cd)
        self.assertEqual(resp.headers["X-Released-Check-Id"], str(cid))

    def test_05_reupload_changes_table_and_revokes_release(self):
        # 现行是 clean 对。上传一份改过的 CSV（新增 T100），构成换报
        modified_csv = self._csv_with_extra_tree()
        r = self.upload("csv", "changed_original.csv", modified_csv)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertFalse(r.get_json()["unchanged"])

        state = self.client.get("/api/state").get_json()["state"]
        self.assertFalse(state["release"]["eligible"])
        resp = self.client.get("/release/current-dbf")
        self.assertEqual(resp.status_code, 403)

        r = self.client.post("/api/checks", json={"key_column": "树号"})
        cid = r.get_json()["check_id"]
        check = wait_for_check(self.client, cid)
        self.assertEqual(check["consistent"], 0)
        keys = {m["key"] for m in check["result"]["missing"]}
        self.assertIn("T100", keys)

        # 相同字节重复上传现行 DBF -> 幂等，不产生新版本
        before = self.client.get("/api/state").get_json()["state"]["current"]["dbf"]["id"]
        r = self.upload("dbf", CLEAN_DBF_NAME, CLEAN_DBF)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["unchanged"])
        after = self.client.get("/api/state").get_json()["state"]["current"]["dbf"]["id"]
        self.assertEqual(before, after)

    def test_06_sample_file_downloads(self):
        for name in (sample_data.CSV_FILENAME, ISSUES_DBF_NAME, CLEAN_DBF_NAME):
            with self.client.get(f"/samples/{name}") as resp:
                self.assertEqual(resp.status_code, 200, name)
                self.assertTrue(resp.data)
        with self.client.get("/samples/evil.txt") as resp:
            self.assertEqual(resp.status_code, 404)

    def test_07_check_without_both_tables_conflict(self):
        # 新客户端/新数据目录场景由别的测试类覆盖；这里仅验证接口存在性
        resp = self.client.get("/api/checks/999999")
        self.assertEqual(resp.status_code, 404)

    def test_08_startup_recovery_marks_stuck_running(self):
        state = self.client.get("/api/state").get_json()["state"]
        csv_id = state["current"]["csv"]["id"]
        dbf_id = state["current"]["dbf"]["id"]
        with db_conn() as conn:
            cur = conn.execute(
                "INSERT INTO checks(csv_version_id, dbf_version_id, key_column, status) "
                "VALUES (?, ?, '树号', 'running')",
                (csv_id, dbf_id),
            )
            stuck_id = cur.lastrowid
        recovered = services.recover_interrupted_checks()
        self.assertGreaterEqual(recovered, 1)
        row = self.client.get(f"/api/checks/{stuck_id}").get_json()["check"]
        self.assertEqual(row["status"], "failed")
        self.assertIn("重启", row["error"])
        # 再次恢复不应重复计数/报错
        self.assertEqual(services.recover_interrupted_checks(), 0)

    # ---- helpers ----
    def _old_check_id(self) -> int:
        state = self.client.get("/api/state").get_json()["state"]
        for c in state["checks"]:
            if c["dbf_filename"] == ISSUES_DBF_NAME:
                return c["id"]
        raise AssertionError("未找到差异样例核查记录")

    @staticmethod
    def _csv_with_extra_tree() -> bytes:
        import csv as csv_mod

        buf = io.StringIO()
        writer = csv_mod.writer(buf, lineterminator="\r\n")
        writer.writerow(sample_data.COLUMNS)
        for row in sample_data.CLEAN_ROWS:
            writer.writerow(row)
        writer.writerow(["T100", "雪松", "外环西路1号", "11.0", "换报新增"])
        return buf.getvalue().encode("utf-8-sig")


class FreshDataDirFlowTests(unittest.TestCase):
    """使用全新数据目录验证“先传一张表不能核查”与首页空态。"""

    def test_empty_state_and_upload_order(self):
        fresh = tempfile.mkdtemp(prefix="census-fresh-")
        old_env = os.environ.get("CENSUS_DATA_DIR")
        os.environ["CENSUS_DATA_DIR"] = fresh
        try:
            app = create_app()
            client = app.test_client()
            self.assertEqual(client.get("/").status_code, 200)
            r = client.post("/api/checks", json={})
            self.assertEqual(r.status_code, 409)
            # 只传 CSV 仍 409
            r = client.post(
                "/api/uploads/csv",
                data={"file": (io.BytesIO(CSV_BYTES), "a.csv")},
                content_type="multipart/form-data",
            )
            self.assertEqual(r.status_code, 200)
            r = client.post("/api/checks", json={"key_column": "树号"})
            self.assertEqual(r.status_code, 409)
        finally:
            if old_env is None:
                os.environ.pop("CENSUS_DATA_DIR", None)
            else:
                os.environ["CENSUS_DATA_DIR"] = old_env


if __name__ == "__main__":
    unittest.main(verbosity=2)
