"""旧地名名录补档页：上传备份 ZIP、按目标版恢复、查询名录与恢复记录。"""
import hashlib
import os
import uuid
import zipfile
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath

from flask import (Flask, flash, redirect, render_template, request, url_for)
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename

import db as db_module
import package
from package import (PackageError, archive_loader, find_manifest_name,
                     open_archive, parse_manifest, read_member)
from restore import (FullFile, Increment, MaterialError, Restorer,
                     RestoreFailure)

MAX_ROWS_ON_PAGE = 500
UPLOAD_CHUNK = 1024 * 1024


def create_app(test_config=None):
    app = Flask(__name__)
    data_dir = Path(__file__).resolve().parent / "data"
    max_upload = int(os.environ.get("GAZETTEER_MAX_UPLOAD_BYTES",
                                    str(512 * 1024 * 1024)))
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-secret-key"),
        DATABASE=os.environ.get("GAZETTEER_DATABASE", str(data_dir / "app.db")),
        UPLOAD_DIR=os.environ.get("GAZETTEER_UPLOAD_DIR",
                                  str(data_dir / "uploads")),
        MAX_UPLOAD_BYTES=max_upload,
        MAX_CONTENT_LENGTH=max_upload,
    )
    if test_config:
        app.config.update(test_config)
    Path(app.config["UPLOAD_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)

    db_module.init_app(app)
    with app.app_context():
        db_module.init_db()
        _cleanup_stale_staging(db_module.get_db())

    @app.template_filter("filesize")
    def filesize(value):
        if value is None:
            return "—"
        size = float(value)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024 or unit == "GB":
                return (f"{size:.0f} {unit}" if unit == "B"
                        else f"{size:.1f} {unit}")
            size /= 1024
        return f"{value} B"

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(exc):
        flash("上传的备份 ZIP 超过上限（{}）".format(
            _human_size(app.config["MAX_UPLOAD_BYTES"])), "error")
        return redirect(url_for("index"))

    # ------------------------------------------------------------ 页面
    @app.get("/")
    def index():
        db = db_module.get_db()
        q = request.args.get("q", "").strip()

        current_version = _meta_get(db, "current_version")
        total = db.execute("SELECT COUNT(*) AS c FROM gazetteer").fetchone()["c"]

        search_note = None
        if q:
            rows = db.execute(
                "SELECT * FROM gazetteer WHERE id = ?", (q,)).fetchall()
            if rows:
                search_note = f"编号 {q} 精确命中 {len(rows)} 行"
            else:
                rows = db.execute(
                    "SELECT * FROM gazetteer WHERE id LIKE ? ORDER BY id LIMIT 50",
                    (q + "%",)).fetchall()
                search_note = (f"编号 {q} 无精确匹配，"
                               f"前缀匹配 {len(rows)} 行" if rows
                               else f"编号 {q} 没有匹配记录")
        else:
            rows = db.execute(
                "SELECT * FROM gazetteer ORDER BY id LIMIT ?",
                (MAX_ROWS_ON_PAGE,)).fetchall()

        return render_template(
            "index.html",
            q=q, rows=rows, total=total, search_note=search_note,
            current_version=current_version,
            max_rows=MAX_ROWS_ON_PAGE,
            versions=_collect_versions(db),
            uploads=_collect_uploads(db),
            recoveries=_collect_recoveries(db),
        )

    # ------------------------------------------------------------ 上传备份 ZIP
    @app.post("/upload")
    def upload():
        f = request.files.get("file")
        if not f or not f.filename:
            flash("请选择要上传的备份 ZIP", "error")
            return redirect(url_for("index"))

        filename = secure_filename(f.filename) or "backup.zip"
        dest_root = Path(app.config["UPLOAD_DIR"])
        token = uuid.uuid4().hex
        tmp_path = dest_root / f".incoming-{token}.zip"
        archive_path = dest_root / f"{token}.zip"

        # 1) 分段写入原包（不整包读入内存），同时计摘要与大小
        digest = hashlib.sha256()
        size = 0
        limit = app.config["MAX_UPLOAD_BYTES"]
        try:
            with open(tmp_path, "wb") as out:
                while True:
                    chunk = f.stream.read(UPLOAD_CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > limit:
                        raise _UploadTooLarge
                    digest.update(chunk)
                    out.write(chunk)
        except _UploadTooLarge:
            tmp_path.unlink(missing_ok=True)
            flash(f"上传的备份 ZIP 超过上限（{_human_size(limit)}）", "error")
            return redirect(url_for("index"))
        except OSError as exc:
            tmp_path.unlink(missing_ok=True)
            flash(f"写入上传文件失败：{exc}", "error")
            return redirect(url_for("index"))

        if size == 0:
            tmp_path.unlink(missing_ok=True)
            flash("上传的文件是空的", "error")
            return redirect(url_for("index"))

        # 批次先以 staging 登记：此时页面与恢复都看不到它。
        # 只做一次简短 INSERT 并立即提交；原包已分段落盘，登记阶段也不再
        # 持有长事务，其他上传与选版恢复可以照常进行。
        db = db_module.get_db()
        cur = db.execute(
            "INSERT INTO uploads (filename, uploaded_at, status, archive_path)"
            " VALUES (?, ?, 'staging', ?)",
            (filename, _now(), str(tmp_path)))
        upload_id = cur.lastrowid
        db.commit()

        try:
            issue_count, note = _register_archive(
                db, upload_id, tmp_path, archive_path)
        except _BadPackage as exc:
            # 原包打不开或清单不可解析：整批作废，不留半份登记
            db.rollback()
            db.execute("DELETE FROM uploads WHERE id = ?", (upload_id,))
            db.commit()
            tmp_path.unlink(missing_ok=True)
            flash(str(exc), "error")
            return redirect(url_for("index"))
        except Exception:
            # 登记中途出错：回滚未提交的登记，整批作废，避免半份批次
            db.rollback()
            db.execute("DELETE FROM uploads WHERE id = ?", (upload_id,))
            db.commit()
            tmp_path.unlink(missing_ok=True)
            raise
        # 登记写入立即提交（批次仍是 staging），尽快释放写锁，
        # 免得阻塞同时进行的其他上传与恢复
        db.commit()

        # 原包已完整落盘；改到正式文件名后整批转为 ready
        try:
            os.replace(tmp_path, archive_path)
        except OSError as exc:
            db.execute("DELETE FROM uploads WHERE id = ?", (upload_id,))
            db.commit()
            tmp_path.unlink(missing_ok=True)
            flash(f"保存原包失败：{exc}", "error")
            return redirect(url_for("index"))

        db.execute(
            "UPDATE uploads SET status = 'ready', archive_path = ?,"
            " archive_sha256 = ?, archive_size = ?, note = ? WHERE id = ?",
            (str(archive_path), digest.hexdigest(), size, note, upload_id))
        db.commit()

        flash(f"已接收备份包 {filename}（{_human_size(size)}）：{note}",
              "warning" if issue_count else "success")
        return redirect(url_for("index"))

    # ------------------------------------------------------------ 恢复目标版
    @app.post("/restore")
    def restore():
        target = (request.form.get("version") or "").strip()
        if not target:
            flash("未选择目标版本", "error")
            return redirect(url_for("index"))
        db = db_module.get_db()
        restorer = _build_restorer(db)
        try:
            state, steps = restorer.restore(target)
        except RestoreFailure as exc:
            # 找不到可用链：说明原因，原名录不动，恢复记录留痕
            reason = "；".join(exc.reasons)
            db.execute(
                "INSERT INTO recoveries (target_version, status, reason,"
                " warnings, created_at) VALUES (?, 'failed', ?, ?, ?)",
                (target, reason, "；".join(restorer.warnings), _now()))
            db.commit()
            for r in exc.reasons:
                flash(f"恢复 {target} 失败：{r}", "error")
            return redirect(url_for("index"))

        # 成功：同时更新名录与本次使用的备份文件记录（同一事务）
        rows = sorted(state.values(), key=lambda r: r[0])
        warnings = "；".join(restorer.warnings)
        cur = db.execute(
            "INSERT INTO recoveries (target_version, status, reason,"
            " warnings, created_at) VALUES (?, 'success', '', ?, ?)",
            (target, warnings, _now()))
        recovery_id = cur.lastrowid
        for kind, label, span in steps:
            db.execute(
                "INSERT INTO recovery_files (recovery_id, kind, version_span, source)"
                " VALUES (?, ?, ?, ?)",
                (recovery_id, kind, span, label))
        db.execute("DELETE FROM gazetteer")
        db.executemany(
            "INSERT INTO gazetteer (id, name, village) VALUES (?, ?, ?)", rows)
        db.execute(
            "INSERT INTO meta (key, value) VALUES ('current_version', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (target,))
        db.commit()
        # 换链成功也要把坏包/坏文件的批次与包内路径显示出来
        for w in restorer.warnings:
            flash(f"恢复 {target} 时跳过不可用材料：{w}", "warning")
        flash(f"已恢复到版本 {target}：名录 {len(rows)} 行，"
              f"使用备份文件 {len(steps)} 个（见恢复记录 #{recovery_id}）", "success")
        return redirect(url_for("index"))

    return app


class _UploadTooLarge(Exception):
    pass


class _BadPackage(Exception):
    pass


def _register_archive(db, upload_id, tmp_path, archive_path):
    """只读清单与包内目录登记材料，不解压任何名录文件。

    返回 (不可用材料数, 说明)。清单不可解析或原包打不开时抛 _BadPackage，
    调用方作废整批。材料登记在正式原包路径上（落盘后同一文件即生效）；
    登记期间批次仍为 staging，完成落盘并转为 ready 后才对外可用。
    """
    final = str(archive_path)
    try:
        with open_archive(str(tmp_path)) as zf:
            manifest_name = find_manifest_name(zf)
            manifest = parse_manifest(
                read_member(zf, manifest_name).decode("utf-8"))
            usable, oversized = set(), set()
            for i in zf.infolist():
                if i.is_dir():
                    continue
                (usable if i.file_size <= package.MAX_MEMBER_BYTES
                 else oversized).add(i.filename)
    except zipfile.BadZipFile:
        raise _BadPackage("上传的文件不是有效的 ZIP 压缩包")
    except package.ArchiveError:
        raise _BadPackage("上传的文件不是有效的 ZIP 压缩包")
    except (PackageError, UnicodeDecodeError, KeyError, OSError,
            zipfile.LargeZipFile, EOFError, RuntimeError) as exc:
        raise _BadPackage(f"清单解析失败：{exc}")

    # 清单引用的文件一律相对清单所在目录
    base_dir = PurePosixPath(manifest_name).parent
    base = "" if str(base_dir) == "." else str(base_dir)
    issues = []

    def register(table, columns, values, arcname):
        member_path = None
        try:
            member_path = package.join_member(base, arcname)
        except PackageError as exc:
            issue = f"包内路径非法（{exc}）"
        else:
            if member_path in usable:
                issue = ""
            elif member_path in oversized:
                issue = f"超过原有大小上限 {package.MAX_MEMBER_BYTES} 字节"
            else:
                issue = "包内缺失"
        if issue:
            issues.append(f"{arcname}（{issue}）")
        db.execute(
            f"INSERT INTO {table} ({columns}, archive_path, member_path,"
            f" issue, present) VALUES ({', '.join('?' * len(values))}, ?, ?, ?, ?)",
            (*values, final, member_path, issue, 0 if issue else 1))

    for version, arcname in manifest.fulls:
        register("full_files", "upload_id, version, arcname",
                 (upload_id, version, arcname), arcname)
    for frm, to, arcname in manifest.increments:
        register("increments", "upload_id, from_version, to_version, arcname",
                 (upload_id, frm, to, arcname), arcname)
    for version, sha in manifest.versions:
        db.execute(
            "INSERT OR IGNORE INTO version_digests (version, sha256, upload_id)"
            " VALUES (?, ?, ?)",
            (version, sha, upload_id))

    note = (f"清单含 {len(manifest.versions)} 条正式版摘要、"
            f"{len(manifest.fulls)} 个全量文件、"
            f"{len(manifest.increments)} 个增量文件")
    if issues:
        note += "；不可用材料：" + "、".join(issues)
    return len(issues), note


# ---------------------------------------------------------------- 辅助

STALE_STAGING_HOURS = 24


def _cleanup_stale_staging(db):
    """清掉中断上传留下的 staging 批次（例如进程在写原包时退出）。

    只处理超过 STALE_STAGING_HOURS 的条目，避免误删其他 worker 正在进行的上传。
    """
    cutoff = (datetime.now() - timedelta(hours=STALE_STAGING_HOURS)
              ).strftime("%Y-%m-%d %H:%M:%S")
    rows = db.execute(
        "SELECT id, archive_path FROM uploads"
        " WHERE status = 'staging' AND uploaded_at < ?", (cutoff,)).fetchall()
    for row in rows:
        if row["archive_path"]:
            path = Path(row["archive_path"])
            if path.name.startswith(".incoming-"):
                path.unlink(missing_ok=True)
        db.execute("DELETE FROM uploads WHERE id = ?", (row["id"],))
    if rows:
        db.commit()


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _human_size(value):
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{value} B"


def _meta_get(db, key):
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _source_label(upload_id, filename, arcname):
    """恢复记录/提示用来源：批次号 + 文件名 + 包内路径。"""
    return f"批次 #{upload_id} {filename} :: {arcname}"


def _build_restorer(db):
    """只登记元数据；每个材料按需加载，恢复时才解压实际尝试的文件。

    新批次用原包内的 member_path + archive_path，旧批次沿用散文件 stored_path。
    只有 status='ready'（原包完整落盘并登记完成）的批次参与恢复。
    """
    digests = {}
    for r in db.execute(
            "SELECT d.version, d.sha256 FROM version_digests d"
            " JOIN uploads u ON u.id = d.upload_id WHERE u.status = 'ready'"):
        digests.setdefault(r["version"], set()).add(r["sha256"])

    def loader_for(row, batch_label, member_path):
        if row["archive_path"] and member_path:
            # 出错信息里带批次与包内路径：read_archive_member 会补成
            # “批次 #N 文件名 :: 包内路径”
            return archive_loader(row["archive_path"], member_path, batch_label)

        stored = row["stored_path"]
        if not stored:
            return None

        def load_legacy():
            # 旧批次的散文件同样按需读取；读不了按材料错误处理
            try:
                return Path(stored).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise MaterialError(
                    f"批次 #{row['upload_id']} {row['filename']} :: "
                    f"散文件 {stored} 无法读取（{exc}）") from exc
        return load_legacy

    fulls = []
    for r in db.execute(
            "SELECT f.version, f.arcname, f.stored_path, f.present,"
            " f.archive_path, f.member_path, f.issue, u.filename, u.id upload_id"
            " FROM full_files f JOIN uploads u ON u.id = f.upload_id"
            " WHERE u.status = 'ready' ORDER BY f.id"):
        label = _source_label(r["upload_id"], r["filename"], r["arcname"])
        batch_label = f"批次 #{r['upload_id']} {r['filename']}"
        fulls.append(FullFile(version=r["version"], label=label,
                              present=bool(r["present"]),
                              loader=loader_for(r, batch_label,
                                                r["member_path"]),
                              issue=r["issue"] or ""))
    increments = []
    for r in db.execute(
            "SELECT i.from_version, i.to_version, i.arcname, i.stored_path,"
            " i.present, i.archive_path, i.member_path, i.issue, u.filename,"
            " u.id upload_id"
            " FROM increments i JOIN uploads u ON u.id = i.upload_id"
            " WHERE u.status = 'ready' ORDER BY i.id"):
        label = _source_label(r["upload_id"], r["filename"], r["arcname"])
        batch_label = f"批次 #{r['upload_id']} {r['filename']}"
        increments.append(Increment(from_version=r["from_version"],
                                    to_version=r["to_version"],
                                    label=label,
                                    present=bool(r["present"]),
                                    loader=loader_for(r, batch_label,
                                                      r["member_path"]),
                                    issue=r["issue"] or ""))
    return Restorer(digests, fulls, increments)


def _collect_versions(db):
    """汇总所有已就绪批次里的版本：摘要、全量/增量文件齐备情况。"""
    versions = {}

    def slot(ver):
        return versions.setdefault(ver, {
            "version": ver, "digests": set(),
            "fulls": 0, "fulls_present": 0, "inc_in": 0, "inc_out": 0})

    ready = "JOIN uploads u ON u.id = t.upload_id WHERE u.status = 'ready'"
    for r in db.execute(
            "SELECT d.version, d.sha256 FROM version_digests d"
            f" JOIN uploads u ON u.id = d.upload_id WHERE u.status = 'ready'"):
        slot(r["version"])["digests"].add(r["sha256"])
    for r in db.execute(
            "SELECT t.version, COUNT(*) c, SUM(t.present) p FROM full_files t"
            f" {ready} GROUP BY t.version"):
        s = slot(r["version"])
        s["fulls"], s["fulls_present"] = r["c"], r["p"] or 0
    for r in db.execute(
            "SELECT t.to_version v, COUNT(*) c FROM increments t"
            f" {ready} GROUP BY t.to_version"):
        slot(r["v"])["inc_in"] = r["c"]
    for r in db.execute(
            "SELECT t.from_version v, COUNT(*) c FROM increments t"
            f" {ready} GROUP BY t.from_version"):
        slot(r["v"])["inc_out"] = r["c"]
    return sorted(versions.values(), key=lambda v: v["version"])


def _collect_uploads(db):
    """已就绪的批次；staging（原包尚未落盘完成）不展示、不可恢复。"""
    uploads = []
    for u in db.execute(
            "SELECT * FROM uploads WHERE status = 'ready'"
            " ORDER BY id DESC").fetchall():
        item = {"row": u, "digests": [], "fulls": [], "incs": []}
        item["digests"] = db.execute(
            "SELECT version, sha256 FROM version_digests WHERE upload_id = ?"
            " ORDER BY version", (u["id"],)).fetchall()
        item["fulls"] = db.execute(
            "SELECT version, arcname, present, issue, member_path"
            " FROM full_files WHERE upload_id = ? ORDER BY version",
            (u["id"],)).fetchall()
        item["incs"] = db.execute(
            "SELECT from_version, to_version, arcname, present, issue,"
            " member_path FROM increments WHERE upload_id = ?"
            " ORDER BY from_version, to_version", (u["id"],)).fetchall()
        uploads.append(item)
    return uploads


def _collect_recoveries(db):
    recs = db.execute(
        "SELECT * FROM recoveries ORDER BY id DESC LIMIT 50").fetchall()
    if not recs:
        return []
    marks = ",".join("?" * len(recs))
    files = db.execute(
        f"SELECT * FROM recovery_files WHERE recovery_id IN ({marks})"
        " ORDER BY id", [r["id"] for r in recs]).fetchall()
    by_id = {}
    for f in files:
        by_id.setdefault(f["recovery_id"], []).append(f)
    return [{"row": r, "files": by_id.get(r["id"], [])} for r in recs]


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=True)
