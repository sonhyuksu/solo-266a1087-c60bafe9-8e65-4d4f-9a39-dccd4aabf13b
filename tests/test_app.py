#!/usr/bin/env python3
"""Flask 补档页端到端测试：上传 ZIP → 选版恢复 → 名录与恢复记录。"""
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import make_sample as sample
import app as app_module
from app import create_app


class AppTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.db_path = str(d / "app.db")
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test",
            "DATABASE": self.db_path,
            "UPLOAD_DIR": str(d / "uploads"),
        })
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    # ------------------------------------------------------------ 辅助
    def upload(self, data, name="backup.zip"):
        return self.client.post(
            "/upload", data={"file": (io.BytesIO(data), name)},
            content_type="multipart/form-data", follow_redirects=True)

    def restore(self, version):
        return self.client.post("/restore", data={"version": version},
                                follow_redirects=True)

    def uploads(self):
        return self.query("SELECT * FROM uploads ORDER BY id")

    @staticmethod
    def _corrupt_member(data, name, content):
        """把 STORED 条目的数据翻转一字节，制造 CRC 不符的坏文件。"""
        idx = data.find(content)
        assert idx > 0, name
        out = bytearray(data)
        out[idx] ^= 0xFF
        return bytes(out)

    def gazetteer(self):
        con = sqlite3.connect(self.db_path)
        rows = con.execute(
            "SELECT id, name, village FROM gazetteer ORDER BY id").fetchall()
        con.close()
        return [list(r) for r in rows]

    def query(self, sql, args=()):
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        rows = con.execute(sql, args).fetchall()
        con.close()
        return rows

    def meta(self, key):
        rows = self.query("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    # ------------------------------------------------------------ 用例
    def test_index_empty(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("尚未恢复".encode(), r.data)

    def test_upload_rejects_non_zip(self):
        r = self.upload(b"this is not a zip", "bad.zip")
        self.assertIn("不是有效的 ZIP".encode(), r.data)

    def test_upload_rejects_missing_manifest(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("full_v1.json", "[]")
        r = self.upload(buf.getvalue())
        self.assertIn("未找到清单".encode(), r.data)

    def test_good_chain_restore_v3(self):
        r = self.upload(sample.good_zip(), "good.zip")
        self.assertIn("已接收备份包".encode(), r.data)

        r = self.restore("v3")
        self.assertIn("已恢复到版本 v3".encode(), r.data)
        self.assertEqual(self.gazetteer(), sorted(sample.V3_ROWS))
        self.assertEqual(self.meta("current_version"), "v3")

        rec = self.query("SELECT * FROM recoveries")
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0]["status"], "success")
        files = self.query("SELECT * FROM recovery_files WHERE recovery_id = ?",
                           (rec[0]["id"],))
        self.assertEqual(len(files), 3)  # 1 整表 + 2 增量
        self.assertEqual([f["kind"] for f in files],
                         ["full", "increment", "increment"])
        self.assertEqual(files[1]["version_span"], "v1→v2")
        self.assertEqual(files[2]["version_span"], "v2→v3")

    def test_restore_v1_from_full_only(self):
        self.upload(sample.good_zip())
        r = self.restore("v1")
        self.assertIn("已恢复到版本 v1".encode(), r.data)
        self.assertEqual(self.gazetteer(), sorted(sample.V1_ROWS))

    def test_missing_package_blocks_v3_but_v2_ok(self):
        r = self.upload(sample.missing_zip(), "missing.zip")
        self.assertIn("包内缺失".encode(), r.data)

        r = self.restore("v3")
        self.assertIn("缺少增量文件".encode(), r.data)
        self.assertEqual(self.gazetteer(), [])  # 原名录不动
        rec = self.query("SELECT * FROM recoveries WHERE status = 'failed'")
        self.assertEqual(len(rec), 1)
        self.assertIn("缺少增量文件", rec[0]["reason"])

        # 完整的那一段链仍然可用
        r = self.restore("v2")
        self.assertIn("已恢复到版本 v2".encode(), r.data)
        self.assertEqual(self.gazetteer(), sorted(sample.V2_ROWS))

    def test_illegal_increment_rejected(self):
        self.upload(sample.badops_zip(), "badops.zip")
        r = self.restore("v2")
        self.assertIn("没有原记录".encode(), r.data)
        self.assertEqual(self.gazetteer(), [])

    def test_multichain_falls_back_to_valid_increment(self):
        self.upload(sample.multichain_zip(), "multi.zip")
        r = self.restore("v3")
        self.assertIn("已恢复到版本 v3".encode(), r.data)
        self.assertEqual(self.gazetteer(), sorted(sample.V3_ROWS))
        rec = self.query("SELECT * FROM recoveries WHERE status = 'success'")
        files = self.query("SELECT * FROM recovery_files WHERE recovery_id = ?",
                           (rec[0]["id"],))
        sources = " ".join(f["source"] for f in files)
        self.assertIn("inc_v1_v2.json", sources)
        self.assertNotIn("inc_v1_v2_bad.json", sources)

    def test_restore_from_later_full_file(self):
        self.upload(sample.fullv2_zip(), "fullv2.zip")
        r = self.restore("v3")
        self.assertIn("已恢复到版本 v3".encode(), r.data)
        self.assertEqual(self.gazetteer(), sorted(sample.V3_ROWS))
        rec = self.query("SELECT * FROM recoveries WHERE status = 'success'")
        files = self.query("SELECT * FROM recovery_files WHERE recovery_id = ?",
                           (rec[0]["id"],))
        self.assertEqual([f["kind"] for f in files], ["full", "increment"])
        self.assertEqual(files[0]["version_span"], "v2")

    def test_failed_restore_keeps_previous_gazetteer(self):
        self.upload(sample.good_zip(), "good.zip")
        self.restore("v2")
        self.assertEqual(self.gazetteer(), sorted(sample.V2_ROWS))

        # 再上传断链的包（v3→v4 增量缺失），恢复 v4 必失败；
        # 原名录与历史恢复记录都要原样保留
        self.upload(sample.brokenv4_zip(), "brokenv4.zip")
        r = self.restore("v4")
        self.assertIn("恢复 v4 失败".encode(), r.data)
        self.assertIn("缺少增量文件".encode(), r.data)
        self.assertEqual(self.gazetteer(), sorted(sample.V2_ROWS))
        self.assertEqual(self.meta("current_version"), "v2")
        statuses = [row["status"] for row in
                    self.query("SELECT * FROM recoveries ORDER BY id")]
        self.assertEqual(statuses, ["success", "failed"])

        # 页面同时展示名录与恢复记录
        r = self.client.get("/")
        self.assertIn("李家屯".encode(), r.data)
        self.assertIn("恢复记录".encode(), r.data)

    def test_search_by_id(self):
        self.upload(sample.good_zip())
        self.restore("v3")
        r = self.client.get("/?q=P0012")
        self.assertIn("孙家沟".encode(), r.data)
        self.assertIn("精确命中".encode(), r.data)
        r = self.client.get("/?q=P9999")
        self.assertIn("没有匹配记录".encode(), r.data)

    def test_restore_unknown_version_explains(self):
        self.upload(sample.good_zip())
        r = self.restore("v9")
        self.assertIn("恢复 v9 失败".encode(), r.data)
        self.assertEqual(self.gazetteer(), [])

    # ------------------------------------------------------ 原包按批次落盘
    def test_upload_keeps_original_zip_and_registers_only_metadata(self):
        payload = sample.good_zip()
        self.upload(payload, "good.zip")

        rows = self.uploads()
        self.assertEqual(len(rows), 1)
        up = rows[0]
        self.assertEqual(up["status"], "ready")
        archive = Path(up["archive_path"])
        self.assertTrue(archive.is_file())
        # 原包逐字节一致，且未把清单里的文件解压成散文件
        self.assertEqual(archive.read_bytes(), payload)
        self.assertEqual(up["archive_sha256"],
                         hashlib.sha256(payload).hexdigest())
        self.assertEqual(up["archive_size"], len(payload))
        self.assertFalse((Path(self.app.config["UPLOAD_DIR"]) /
                          str(up["id"])).exists())

        fulls = self.query("SELECT * FROM full_files")
        self.assertEqual(len(fulls), 1)
        self.assertEqual(fulls[0]["member_path"], "full_v1.json")
        self.assertTrue(fulls[0]["present"])
        self.assertIsNone(fulls[0]["stored_path"])
        incs = self.query("SELECT * FROM increments ORDER BY id")
        self.assertEqual([i["member_path"] for i in incs],
                         ["inc_v1_v2.json", "inc_v2_v3.json"])

    def test_batch_visible_only_after_archive_and_registration_complete(self):
        """staging（原包未落盘完成）的批次页面与恢复都看不到。"""
        self.upload(sample.good_zip(), "good.zip")
        up = self.uploads()[0]
        self.assertEqual(up["status"], "ready")

        # 模拟一次正在进行中的上传：原包尚未就绪
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT INTO uploads (filename, uploaded_at, status, archive_path)"
            " VALUES ('pending.zip', '2026-01-01 00:00:00', 'staging',"
            " '/nonexistent/pending.zip')")
        con.commit()
        con.close()

        r = self.client.get("/")
        self.assertNotIn(b"pending.zip", r.data)
        self.assertIn(b"good.zip", r.data)
        # 页面汇总的版本信息也不包含 staging 批次
        self.assertEqual(
            self.query("SELECT COUNT(*) c FROM full_files"
                       " WHERE upload_id = 2")[0]["c"], 0)
        # 只有 ready 批次参与恢复
        r = self.restore("v3")
        self.assertIn("已恢复到版本 v3".encode(), r.data)

    def test_missing_member_marked_in_batch_but_other_materials_registered(self):
        self.upload(sample.missing_zip(), "missing.zip")
        r = self.client.get("/")
        self.assertIn("包内缺失".encode(), r.data)

        incs = self.query(
            "SELECT * FROM increments ORDER BY from_version, to_version")
        self.assertEqual(len(incs), 2)
        self.assertEqual(incs[0]["present"], 1)
        self.assertEqual(incs[1]["present"], 0)
        self.assertEqual(incs[1]["issue"], "包内缺失")
        self.assertEqual(incs[1]["member_path"], "inc_v2_v3.json")

        # 其他材料照常可用于恢复
        r = self.restore("v2")
        self.assertIn("已恢复到版本 v2".encode(), r.data)

    def test_oversized_member_marked_unusable(self):
        """包内文件超过原有单文件上限：标明不可用，不参与恢复。"""
        import package

        manifest = json.dumps({
            "versions": [{"version": "v1", "sha256": sample.D1}],
            "full_files": [{"version": "v1", "file": "full_v1.json"}]})
        rows = json.dumps(sample.V1_ROWS, ensure_ascii=False, indent=4)
        self.assertGreater(len(rows), len(manifest))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", manifest)
            zf.writestr("full_v1.json", rows)

        old = package.MAX_MEMBER_BYTES
        # 上限介于清单与名录文件之间：清单可读，名录文件判为超限
        package.MAX_MEMBER_BYTES = len(manifest)
        try:
            r = self.upload(buf.getvalue(), "big.zip")
            self.assertIn("超过原有大小上限".encode(), r.data)
            row = self.query("SELECT * FROM full_files")[0]
            self.assertEqual(row["present"], 0)
            self.assertIn("超过原有大小上限", row["issue"])
            # 超限材料不可用，其他材料已登记：页面上仍能看到该批次
            self.assertIn(b"big.zip", self.client.get("/").data)
            r = self.restore("v1")
            self.assertIn("恢复 v1 失败".encode(), r.data)
            self.assertIn("超过原有大小上限".encode(), r.data)
        finally:
            package.MAX_MEMBER_BYTES = old

    def test_restore_reads_only_attempted_members(self):
        """恢复只解压实际尝试的文件：未被选中的包内坏文件不影响恢复。"""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("manifest.json", json.dumps({
                "versions": [{"version": "v1", "sha256": sample.D1},
                             {"version": "v2", "sha256": sample.D2},
                             {"version": "v3", "sha256": sample.D3}],
                "full_files": [{"version": "v1", "file": "full_v1.json"}],
                "increments": [
                    {"from": "v1", "to": "v2", "file": "inc_v1_v2.json"},
                    {"from": "v2", "to": "v3", "file": "inc_v2_v3.json"}]},
                ensure_ascii=False))
            zf.writestr("full_v1.json",
                        json.dumps(sample.V1_ROWS, ensure_ascii=False, indent=4))
            zf.writestr("inc_v1_v2.json",
                        json.dumps(sample.INC12, ensure_ascii=False))
            zf.writestr("inc_v2_v3.json",
                        json.dumps(sample.INC23, ensure_ascii=False))
        self.upload(buf.getvalue(), "good.zip")
        up = self.uploads()[0]
        # 破坏 v2→v3 增量的内容（CRC 不符）：恢复 v2 根本不会解压它
        path = Path(up["archive_path"])
        data = self._corrupt_member(
            path.read_bytes(), "inc_v2_v3.json", "P0012".encode())
        path.write_bytes(data)

        r = self.restore("v2")
        self.assertIn("已恢复到版本 v2".encode(), r.data)
        self.assertEqual(self.gazetteer(), sorted(sample.V2_ROWS))

        # 真正用到它时才解压并报出批次与包内路径
        r = self.restore("v3")
        text = r.data.decode()
        self.assertIn("恢复 v3 失败", text)
        self.assertIn(f"批次 #{up['id']} good.zip", text)
        self.assertIn("inc_v2_v3.json", text)
        self.assertEqual(self.gazetteer(), sorted(sample.V2_ROWS))

    def test_unreadable_member_reports_batch_and_path_then_other_chain(self):
        """原包/包内文件打不开：显示批次与包内路径，换链成功后也显示。"""
        # 坏批次先上传（全量文件内容 CRC 损坏），好批次能独立成链
        rows_text = json.dumps(sample.V1_ROWS, ensure_ascii=False, indent=4)
        broken_buf = io.BytesIO()
        with zipfile.ZipFile(broken_buf, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("manifest.json", json.dumps({
                "versions": [{"version": "v1", "sha256": sample.D1}],
                "full_files": [{"version": "v1", "file": "full_v1.json"}]}))
            zf.writestr("full_v1.json", rows_text)
        broken = self._corrupt_member(
            broken_buf.getvalue(), "full_v1.json", "P0001".encode())
        self.upload(broken, "broken.zip")
        broken_up = self.uploads()[0]

        self.upload(sample.good_zip(), "good.zip")

        r = self.restore("v1")
        text = r.data.decode()
        self.assertIn("已恢复到版本 v1", text)
        self.assertIn(f"批次 #{broken_up['id']} broken.zip", text)
        self.assertIn("full_v1.json", text)
        # 换链成功后提示也要出现在恢复记录里
        rec = self.query(
            "SELECT * FROM recoveries WHERE status = 'success' ORDER BY id DESC")[0]
        self.assertIn("broken.zip", rec["warnings"])
        self.assertIn("full_v1.json", rec["warnings"])

    def test_unopenable_archive_reported(self):
        self.upload(sample.good_zip(), "good.zip")
        up = self.uploads()[0]
        Path(up["archive_path"]).write_bytes(b"not a zip anymore")
        r = self.restore("v1")
        text = r.data.decode()
        self.assertIn("恢复 v1 失败", text)
        self.assertIn(f"批次 #{up['id']} good.zip", text)
        self.assertIn("full_v1.json", text)

    def test_no_chain_keeps_gazetteer_queryable(self):
        self.upload(sample.good_zip(), "good.zip")
        self.restore("v1")
        self.upload(sample.brokenv4_zip(), "brokenv4.zip")
        r = self.restore("v4")
        self.assertIn("恢复 v4 失败".encode(), r.data)
        # 找不到可用链时，当前名录照常可查
        r = self.client.get("/?q=P0001")
        self.assertIn("张家村".encode(), r.data)
        self.assertIn("精确命中".encode(), r.data)

    def test_legacy_scattered_files_share_restore_chain(self):
        """旧批次（散文件记录）与新 ZIP 里的文件接在同一条恢复链上。"""
        # 旧批次：全量 v1 以散文件存放，uploads 无 status 列语义（默认 ready）
        legacy_dir = Path(self.app.config["UPLOAD_DIR"]) / "legacy"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        full_path = legacy_dir / "full_v1.json"
        full_path.write_text(json.dumps(sample.V1_ROWS, ensure_ascii=False),
                             encoding="utf-8")
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT INTO uploads (filename, uploaded_at, note)"
            " VALUES ('legacy.zip', '2020-01-01 00:00:00', '旧批次')")
        uid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        con.execute(
            "INSERT INTO full_files (upload_id, version, arcname, stored_path,"
            " present) VALUES (?, 'v1', 'full_v1.json', ?, 1)",
            (uid, str(full_path)))
        con.execute(
            "INSERT INTO version_digests (version, sha256, upload_id)"
            " VALUES ('v1', ?, ?)", (sample.D1, uid))
        con.commit()
        con.close()

        # 新批次只带 v1→v2 增量（原包内）
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps({
                "versions": [{"version": "v2", "sha256": sample.D2}],
                "increments": [{"from": "v1", "to": "v2",
                                "file": "inc_v1_v2.json"}]}))
            zf.writestr("inc_v1_v2.json",
                        json.dumps(sample.INC12, ensure_ascii=False))
        self.upload(buf.getvalue(), "delta.zip")

        r = self.restore("v2")
        self.assertIn("已恢复到版本 v2".encode(), r.data)
        self.assertEqual(self.gazetteer(), sorted(sample.V2_ROWS))
        rec = self.query(
            "SELECT * FROM recoveries WHERE status = 'success' ORDER BY id DESC")[0]
        files = self.query(
            "SELECT * FROM recovery_files WHERE recovery_id = ? ORDER BY id",
            (rec["id"],))
        self.assertEqual(len(files), 2)  # 旧散文件全量 + 新原包增量
        self.assertIn("legacy.zip", files[0]["source"])
        self.assertIn("delta.zip", files[1]["source"])

    def test_other_uploads_and_restores_during_archive_write(self):
        """写原包期间其他上传与选版恢复仍能完成。"""
        self.upload(sample.good_zip(), "good.zip")

        gate = threading.Event()
        entered = threading.Event()
        original = app_module._register_archive

        def slow_register(db, upload_id, tmp_path, archive_path):
            entered.set()
            gate.wait(10)          # 模拟原包落盘/登记尚未完成
            return original(db, upload_id, tmp_path, archive_path)

        app_module._register_archive = slow_register
        try:
            worker = threading.Thread(
                target=self.upload, args=(sample.fullv2_zip(), "fullv2.zip"))
            worker.start()
            self.assertTrue(entered.wait(10))

            # 此时 staging 批次在原包写完前不可用；已有批次照常恢复
            r = self.restore("v3")
            self.assertIn("已恢复到版本 v3".encode(), r.data)
            self.assertEqual(self.gazetteer(), sorted(sample.V3_ROWS))

            gate.set()
            worker.join(20)
        finally:
            app_module._register_archive = original
            gate.set()

        names = [u["filename"] for u in self.uploads()]
        self.assertIn("fullv2.zip", names)
        # 新批次落盘完成后可参与恢复
        r = self.restore("v3")
        self.assertIn("已恢复到版本 v3".encode(), r.data)


if __name__ == "__main__":
    unittest.main()
