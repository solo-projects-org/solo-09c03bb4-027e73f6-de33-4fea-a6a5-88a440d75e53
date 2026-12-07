"""HTTP 路由：页面、上传/样例、核查、结论详情、放行下载与报告导出。"""

from __future__ import annotations

import csv as csv_mod
import io
import json
import re
from pathlib import Path

from flask import (
    Blueprint,
    Response,
    abort,
    jsonify,
    render_template,
    request,
    send_file,
)

from . import services
from .db import add_audit, get_db
from .reconcile import flatten_report

bp = Blueprint("main", __name__)

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "samples"

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def safe_download_name(filename: str, fallback: str) -> str:
    """去掉控制字符与路径分隔符，防止响应头注入/路径语义问题。"""
    name = _CONTROL_CHARS.sub("_", filename or "")
    name = name.replace("/", "_").replace("\\", "_").strip()
    return name or fallback


@bp.get("/healthz")
def healthz():
    return jsonify(ok=True, service="census-reconcile")


@bp.get("/")
def index():
    db = get_db()
    state = services.state_payload(db)
    return render_template("index.html", state=state)


# ---------------- 样例文件下载 / 一键载入 ----------------

@bp.get("/samples/<path:filename>")
def sample_download(filename: str):
    allowed = {
        "sample_original_utf8.csv",
        "sample_return_with_issues_gb18030.dbf",
        "sample_return_clean_gb18030.dbf",
    }
    if filename not in allowed:
        abort(404)
    path = SAMPLE_DIR / filename
    if not path.exists():
        abort(404, "样例文件尚未生成，请先运行 python -m app.sample_data")
    return send_file(path, as_attachment=True, download_name=filename)


@bp.post("/api/samples/load")
def load_sample():
    payload = request.get_json(silent=True) or {}
    kind = payload.get("kind", "issues")
    if kind not in ("issues", "clean"):
        return jsonify(error="kind 必须是 issues 或 clean"), 400
    try:
        services.load_sample(kind)
    except Exception as exc:  # 样例是内置可信数据，仍兜底
        return jsonify(error=f"载入样例失败：{exc}"), 500
    db = get_db()
    return jsonify(ok=True, state=services.state_payload(db))


# ---------------- 报送上传 ----------------

@bp.post("/api/uploads/<role>")
def upload(role: str):
    if role not in (services.ROLE_CSV, services.ROLE_DBF):
        abort(404)
    upload_file = request.files.get("file")
    if upload_file is None or not upload_file.filename:
        return jsonify(error="未收到上传文件（表单字段名应为 file）"), 400
    data = upload_file.read()
    if not data:
        return jsonify(error="上传文件为空"), 400
    try:
        row, unchanged = services.ingest_upload(
            role=role,
            original_filename=upload_file.filename,
            data=data,
            source="upload",
        )
    except services.IngestError as exc:
        return jsonify(error=str(exc)), 400
    db = get_db()
    return (
        jsonify(
            ok=True,
            unchanged=unchanged,
            version=services.serialize_version(row),
            state=services.state_payload(db),
        ),
        200,
    )


@bp.get("/api/state")
def api_state():
    return jsonify(state=services.state_payload(get_db()))


# ---------------- 核查 ----------------

@bp.post("/api/checks")
def create_check():
    db = get_db()
    csv_cur = services.current_version(db, services.ROLE_CSV)
    dbf_cur = services.current_version(db, services.ROLE_DBF)
    if csv_cur is None or dbf_cur is None:
        return jsonify(error="请先分别上传原始 UTF-8 CSV 与 GIS 回传 GB18030 DBF"), 409

    payload = request.get_json(silent=True) or {}
    key_column = (payload.get("key_column") or "").strip()
    csv_headers = [h.rstrip(" ") for h in services.version_headers(csv_cur)]
    dbf_headers = [h.rstrip(" ") for h in services.version_headers(dbf_cur)]
    if not key_column:
        from .reconcile import detect_key_column

        key_column = detect_key_column(csv_headers) or ""
    if not key_column:
        return jsonify(error="无法确定唯一树号列，请在页面下拉框中选择"), 400
    if key_column not in csv_headers:
        return jsonify(error=f"CSV 表头中没有列「{key_column}」"), 400
    if key_column not in dbf_headers:
        return jsonify(error=f"DBF 表头中没有同名列「{key_column}」"), 400

    check_id = services.create_check(csv_cur["id"], dbf_cur["id"], key_column)
    return jsonify(ok=True, check_id=check_id), 201


@bp.get("/api/checks/<int:check_id>")
def api_check_detail(check_id: int):
    db = get_db()
    row = services.get_check(db, check_id)
    if row is None:
        abort(404)
    return jsonify(check=services.serialize_check(db, row))


@bp.get("/checks/<int:check_id>")
def check_detail_page(check_id: int):
    db = get_db()
    row = services.get_check(db, check_id)
    if row is None:
        abort(404)
    check = services.serialize_check(db, row)
    result = check.get("result")
    eligible_now = bool(
        check["status"] == "done"
        and check["consistent"] == 1
        and check["current"]
    )
    release = services.evaluate_release(db)
    return render_template(
        "check_detail.html",
        check=check,
        result=result,
        eligible_now=eligible_now,
        release=release,
    )


@bp.get("/checks/<int:check_id>/report.csv")
def check_report(check_id: int):
    db = get_db()
    row = services.get_check(db, check_id)
    if row is None or not row["result_json"]:
        abort(404, "核查结论尚不可用")
    result = json.loads(row["result_json"])
    lines = flatten_report(result)
    buf = io.StringIO()
    writer = csv_mod.writer(buf, lineterminator="\r\n")
    writer.writerows(lines)
    # BOM 让 Excel 直接以 UTF-8 打开
    payload = "﻿" + buf.getvalue()
    filename = f"tree_census_check_{check_id}_report.csv"
    return Response(
        payload,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------- 放行下载当前回传表 ----------------

@bp.get("/release/current-dbf")
def release_current_dbf():
    db = get_db()
    candidate = services.release_candidate(db)
    if candidate is None:
        state = services.state_payload(db)
        return render_template("release_blocked.html", state=state), 403

    dbf_v = db.execute(
        "SELECT * FROM table_versions WHERE id=?", (candidate["dbf_version_id"],)
    ).fetchone()
    if dbf_v is None:
        abort(404)
    data = bytes(dbf_v["content"])
    download_name = safe_download_name(
        dbf_v["original_filename"], f"return_{dbf_v['id']}.dbf"
    )
    add_audit(
        db,
        "release_download",
        f"check#{candidate['id']} 放行下载 dbf version#{dbf_v['id']} "
        f"file={download_name} sha256={dbf_v['sha256'][:12]}",
    )
    db.commit()
    response = send_file(
        io.BytesIO(data),
        mimetype="application/x-dbf",
        as_attachment=True,
        download_name=download_name,
    )
    response.headers["X-Released-Check-Id"] = str(candidate["id"])
    response.headers["X-Released-Sha256"] = dbf_v["sha256"]
    return response


# ---------------- 错误页 ----------------

@bp.app_errorhandler(413)
def too_large(_err):
    return jsonify(error="上传文件超过 256MB 限制"), 413
