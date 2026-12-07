"""业务服务层：报送入库、核查任务、现行交接判定与放行资格。

“现行交接”定义为每个角色（csv/dbf）最新一条 ``table_versions``。
任何一侧上传内容与现行版本不同都会产生新版本，旧核查仍保留在
``checks`` 中供复核，但其引用的版本对不再等于现行版本对，因此
``current=False`` 且不能用于放行下载。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import traceback
from typing import Any

from . import sample_data
from .db import add_audit, db_conn, get_db
from .reconcile import ReconcileError, detect_key_column, read_csv_bytes, reconcile
from .dbf_reader import DbfParseError, parse_dbf

ROLE_CSV = "csv"
ROLE_DBF = "dbf"

_check_executor_lock = threading.Lock()
_running_checks: set[int] = set()


class IngestError(ValueError):
    """上传文件无法按声明类型解析。"""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def inspect_upload(role: str, data: bytes) -> dict[str, Any]:
    """解析上传内容并返回元数据；失败抛 :class:`IngestError`。"""
    if role == ROLE_CSV:
        try:
            table = read_csv_bytes(data)
        except Exception as exc:  # CsvDecodeError 等
            raise IngestError(str(exc)) from exc
        return {
            "encoding": "utf-8-sig（UTF-8，兼容 BOM）",
            "header_json": json.dumps(table.header_raw, ensure_ascii=False),
            "record_count": len(table.records),
            "decode_error_count": 0,
        }
    if role == ROLE_DBF:
        try:
            table = parse_dbf(data)
        except DbfParseError as exc:
            raise IngestError(f"DBF 文件无法解析：{exc}") from exc
        error_rows = sum(1 for r in table.records if r.decode_errors)
        return {
            "encoding": "gb18030",
            "header_json": json.dumps(table.field_names, ensure_ascii=False),
            "record_count": len(table.records),
            "decode_error_count": error_rows,
        }
    raise IngestError(f"未知表角色：{role}")


def ingest_upload(
    *,
    role: str,
    original_filename: str,
    data: bytes,
    source: str = "upload",
) -> tuple[Any, bool]:
    """保存一份报送表（原始字节入 SQLite BLOB）。

    若与该角色现行版本 SHA-256 完全相同，则视为重复报送，不产生新版本、
    不撤下交接。返回 ``(version_row, unchanged)``。
    """
    meta = inspect_upload(role, data)
    digest = sha256_hex(data)
    filename = original_filename or (
        "original_utf8.csv" if role == ROLE_CSV else "return_gb18030.dbf"
    )

    with db_conn() as conn:
        current = conn.execute(
            "SELECT * FROM table_versions WHERE role=? ORDER BY id DESC LIMIT 1",
            (role,),
        ).fetchone()
        if current is not None and current["sha256"] == digest:
            add_audit(
                conn,
                "upload_unchanged",
                f"{role} {filename} sha256={digest[:12]} 与现行版本 #{current['id']} 相同",
            )
            return current, True

        cur = conn.execute(
            """
            INSERT INTO table_versions
                (role, source, original_filename, sha256, size_bytes, content,
                 encoding, header_json, record_count, decode_error_count, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                role,
                source,
                filename,
                digest,
                len(data),
                sqlite_blob(data),
                meta["encoding"],
                meta["header_json"],
                meta["record_count"],
                meta["decode_error_count"],
                None,
            ),
        )
        vid = cur.lastrowid
        add_audit(
            conn,
            "upload_version",
            f"#{vid} {role} source={source} file={filename} "
            f"sha256={digest[:12]} size={len(data)} rows={meta['record_count']} "
            f"decode_errors={meta['decode_error_count']}",
        )
        row = conn.execute(
            "SELECT * FROM table_versions WHERE id=?", (vid,)
        ).fetchone()
    return row, False


def sqlite_blob(data: bytes):
    import sqlite3

    return sqlite3.Binary(data)


def load_sample(kind: str) -> dict[str, Any]:
    """一键载入内置样例（两份表一起换报）。"""
    csv_name, csv_bytes, dbf_name, dbf_bytes = sample_data.build_sample_pair(kind)
    csv_row, _ = ingest_upload(
        role=ROLE_CSV, original_filename=csv_name, data=csv_bytes, source=f"sample:{kind}"
    )
    dbf_row, _ = ingest_upload(
        role=ROLE_DBF, original_filename=dbf_name, data=dbf_bytes, source=f"sample:{kind}"
    )
    return {"csv_version_id": csv_row["id"], "dbf_version_id": dbf_row["id"]}


def current_version(conn, role: str):
    return conn.execute(
        "SELECT * FROM table_versions WHERE role=? ORDER BY id DESC LIMIT 1",
        (role,),
    ).fetchone()


def version_headers(version_row) -> list[str]:
    try:
        return json.loads(version_row["header_json"] or "[]")
    except json.JSONDecodeError:
        return []


def serialize_version(row, *, include_content: bool = False) -> dict[str, Any] | None:
    if row is None:
        return None
    headers = version_headers(row)
    norm_headers = [h.rstrip(" ") for h in headers]
    out = {
        "id": row["id"],
        "role": row["role"],
        "source": row["source"],
        "original_filename": row["original_filename"],
        "sha256": row["sha256"],
        "sha256_short": row["sha256"][:12],
        "size_bytes": row["size_bytes"],
        "encoding": row["encoding"],
        "headers": headers,
        "headers_norm": norm_headers,
        "record_count": row["record_count"],
        "decode_error_count": row["decode_error_count"],
        "created_at": row["created_at"],
    }
    if include_content:
        out["content"] = bytes(row["content"])
    return out


def create_check(csv_version_id: int, dbf_version_id: int, key_column: str) -> int:
    """创建核查记录并在后台线程执行；立即返回 check id。"""
    with db_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO checks (csv_version_id, dbf_version_id, key_column, status)
            VALUES (?, ?, ?, 'running')
            """,
            (csv_version_id, dbf_version_id, key_column),
        )
        check_id = cur.lastrowid
        add_audit(
            conn,
            "check_started",
            f"check#{check_id} csv=#{csv_version_id} dbf=#{dbf_version_id} key={key_column}",
        )

    thread = threading.Thread(
        target=_run_check_guard, args=(check_id,), name=f"check-{check_id}", daemon=True
    )
    with _check_executor_lock:
        _running_checks.add(check_id)
    thread.start()
    return check_id


def _run_check_guard(check_id: int) -> None:
    try:
        execute_check(check_id)
    except Exception:  # 后台线程兜底，错误已落库
        pass
    finally:
        with _check_executor_lock:
            _running_checks.discard(check_id)


def execute_check(check_id: int) -> dict[str, Any]:
    """同步执行一次核查并把结论写回 SQLite（也供测试直接调用）。"""
    started = time.monotonic()
    with db_conn() as conn:
        check = conn.execute("SELECT * FROM checks WHERE id=?", (check_id,)).fetchone()
        if check is None:
            raise ReconcileError(f"核查记录 #{check_id} 不存在")
        csv_v = conn.execute(
            "SELECT * FROM table_versions WHERE id=?", (check["csv_version_id"],)
        ).fetchone()
        dbf_v = conn.execute(
            "SELECT * FROM table_versions WHERE id=?", (check["dbf_version_id"],)
        ).fetchone()
        if csv_v is None or dbf_v is None:
            raise ReconcileError("核查引用的报送版本已不存在")
        csv_bytes = bytes(csv_v["content"])
        dbf_bytes = bytes(dbf_v["content"])
        key_column = check["key_column"]

    try:
        result = reconcile(csv_bytes, dbf_bytes, key_column)
        error = None
        status = "done"
        consistent = 1 if result["consistent"] else 0
    except Exception as exc:  # 结构/配置类失败也要落库，供页面复核
        result = None
        status = "failed"
        consistent = None
        error = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"

    duration_ms = int((time.monotonic() - started) * 1000)
    with db_conn() as conn:
        conn.execute(
            """
            UPDATE checks
               SET status=?, consistent=?, result_json=?, error=?,
                   finished_at=datetime('now','localtime'), duration_ms=?
             WHERE id=?
            """,
            (
                status,
                consistent,
                json.dumps(result, ensure_ascii=False) if result is not None else None,
                error,
                duration_ms,
                check_id,
            ),
        )
        add_audit(
            conn,
            "check_finished" if status == "done" else "check_failed",
            f"check#{check_id} status={status} consistent={consistent} "
            f"duration={duration_ms}ms"
            + (f" error={error[:200]}" if error else ""),
        )
    return get_check(check_id)


def get_check(conn, check_id: int):
    return conn.execute("SELECT * FROM checks WHERE id=?", (check_id,)).fetchone()


def check_is_current(conn, check_row) -> bool:
    csv_cur = current_version(conn, ROLE_CSV)
    dbf_cur = current_version(conn, ROLE_DBF)
    return (
        csv_cur is not None
        and dbf_cur is not None
        and check_row["csv_version_id"] == csv_cur["id"]
        and check_row["dbf_version_id"] == dbf_cur["id"]
    )


def serialize_check(conn, row, *, with_result: bool = True) -> dict[str, Any]:
    csv_v = conn.execute(
        "SELECT id, original_filename, sha256, created_at FROM table_versions WHERE id=?",
        (row["csv_version_id"],),
    ).fetchone()
    dbf_v = conn.execute(
        "SELECT id, original_filename, sha256, created_at FROM table_versions WHERE id=?",
        (row["dbf_version_id"],),
    ).fetchone()
    current = check_is_current(conn, row)
    out: dict[str, Any] = {
        "id": row["id"],
        "csv_version_id": row["csv_version_id"],
        "dbf_version_id": row["dbf_version_id"],
        "key_column": row["key_column"],
        "status": row["status"],
        "consistent": row["consistent"],
        "error": row["error"],
        "created_at": row["created_at"],
        "finished_at": row["finished_at"],
        "duration_ms": row["duration_ms"],
        "current": current,
        "csv_filename": csv_v["original_filename"] if csv_v else f"#{row['csv_version_id']}",
        "dbf_filename": dbf_v["original_filename"] if dbf_v else f"#{row['dbf_version_id']}",
        "csv_sha_short": csv_v["sha256"][:12] if csv_v else "",
        "dbf_sha_short": dbf_v["sha256"][:12] if dbf_v else "",
    }
    if with_result and row["result_json"]:
        out["result"] = json.loads(row["result_json"])
    return out


def list_checks(conn, limit: int = 30) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT c.*,
               cv.original_filename AS csv_filename, cv.sha256 AS csv_sha,
               dv.original_filename AS dbf_filename, dv.sha256 AS dbf_sha
          FROM checks c
          JOIN table_versions cv ON cv.id = c.csv_version_id
          JOIN table_versions dv ON dv.id = c.dbf_version_id
         ORDER BY c.id DESC
         LIMIT ?
        """,
        (limit,),
    ).fetchall()
    csv_cur = current_version(conn, ROLE_CSV)
    dbf_cur = current_version(conn, ROLE_DBF)
    csv_cur_id = csv_cur["id"] if csv_cur else None
    dbf_cur_id = dbf_cur["id"] if dbf_cur else None
    result = []
    for r in rows:
        result.append(
            {
                "id": r["id"],
                "key_column": r["key_column"],
                "status": r["status"],
                "consistent": r["consistent"],
                "created_at": r["created_at"],
                "finished_at": r["finished_at"],
                "duration_ms": r["duration_ms"],
                "csv_version_id": r["csv_version_id"],
                "dbf_version_id": r["dbf_version_id"],
                "csv_filename": r["csv_filename"],
                "dbf_filename": r["dbf_filename"],
                "csv_sha_short": r["csv_sha"][:12],
                "dbf_sha_short": r["dbf_sha"][:12],
                "current": (
                    r["csv_version_id"] == csv_cur_id
                    and r["dbf_version_id"] == dbf_cur_id
                ),
            }
        )
    return result


def release_candidate(conn):
    """返回可放行的核查：现行版本对 + 已完成 + 全部一致；取最新一条。"""
    csv_cur = current_version(conn, ROLE_CSV)
    dbf_cur = current_version(conn, ROLE_DBF)
    if csv_cur is None or dbf_cur is None:
        return None
    return conn.execute(
        """
        SELECT * FROM checks
         WHERE csv_version_id=? AND dbf_version_id=?
           AND status='done' AND consistent=1
         ORDER BY id DESC LIMIT 1
        """,
        (csv_cur["id"], dbf_cur["id"]),
    ).fetchone()


def evaluate_release(conn) -> dict[str, Any]:
    csv_cur = current_version(conn, ROLE_CSV)
    dbf_cur = current_version(conn, ROLE_DBF)
    base: dict[str, Any] = {
        "eligible": False,
        "check_id": None,
        "dbf_version_id": dbf_cur["id"] if dbf_cur else None,
        "reason": "",
    }
    if csv_cur is None or dbf_cur is None:
        missing = []
        if csv_cur is None:
            missing.append("原始 UTF-8 CSV")
        if dbf_cur is None:
            missing.append("GIS 回传 GB18030 DBF")
        base["reason"] = "尚未上传：" + "、".join(missing)
        return base

    candidate = release_candidate(conn)
    if candidate is not None:
        base.update(
            eligible=True,
            check_id=candidate["id"],
            reason=f"核查 #{candidate['id']} 与两份现行表完全一致，已开放当前回传表下载",
        )
        return base

    latest_for_pair = conn.execute(
        """
        SELECT * FROM checks
         WHERE csv_version_id=? AND dbf_version_id=?
         ORDER BY id DESC LIMIT 1
        """,
        (csv_cur["id"], dbf_cur["id"]),
    ).fetchone()
    if latest_for_pair is None:
        # 是否存在针对旧版本的一致核查（用于提示换报）
        old_ok = conn.execute(
            "SELECT id FROM checks WHERE status='done' AND consistent=1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if old_ok is not None:
            base["reason"] = (
                f"检测到旧交接的一致核查 #{old_ok['id']}，但任一表现行版本已换报；"
                "旧结论仅保留复核，请对现行两份表重新核查"
            )
        else:
            base["reason"] = "两份现行表已齐，请发起核查；全部一致后才会开放下载"
        return base

    if latest_for_pair["status"] == "running":
        base["reason"] = f"现行表核查 #{latest_for_pair['id']} 正在进行，请稍候"
        return base
    if latest_for_pair["status"] == "failed":
        base["reason"] = f"现行表核查 #{latest_for_pair['id']} 执行失败，请查看详情后重新核查"
        return base

    result = json.loads(latest_for_pair["result_json"] or "{}")
    stats = result.get("stats", {})
    problems = []
    if not result.get("columns", {}).get("columns_match", True):
        problems.append("列名不一致")
    if stats.get("decode_error_count", 0):
        problems.append(f"DBF 解码失败 {stats['decode_error_count']} 行")
    if stats.get("missing_count", 0):
        problems.append(f"缺失 {stats['missing_count']} 棵")
    if stats.get("extra_count", 0):
        problems.append(f"多出 {stats['extra_count']} 棵")
    if stats.get("field_diff_count", 0):
        problems.append(f"字段不符 {stats['field_diff_count']} 处")
    if stats.get("duplicate_key_count", 0):
        problems.append(f"重复树号 {stats['duplicate_key_count']} 组")
    if stats.get("empty_key_row_count", 0):
        problems.append(f"空树号 {stats['empty_key_row_count']} 行")
    base["reason"] = (
        f"现行核查 #{latest_for_pair['id']} 未全部一致：" + "、".join(problems)
        if problems
        else f"现行核查 #{latest_for_pair['id']} 结论异常，请重新核查"
    )
    base["latest_check_id"] = latest_for_pair["id"]
    return base


def recover_interrupted_checks() -> int:
    """进程启动时调用：上一进程遗留的 ``running`` 核查其后台线程已随进程
    消失，将其标记为 ``failed`` 并保留记录，提示重新发起。"""
    with db_conn() as conn:
        cur = conn.execute(
            """
            UPDATE checks
               SET status='failed',
                   error='服务进程重启，该核查的后台执行已中断；结论记录保留供复核，请重新发起核查。',
                   finished_at=datetime('now','localtime')
             WHERE status='running'
            """
        )
        count = cur.rowcount or 0
        if count:
            add_audit(conn, "check_recovered", f"启动恢复：{count} 条中断的 running 核查标记为 failed")
        return count


def state_payload(conn) -> dict[str, Any]:
    csv_cur = current_version(conn, ROLE_CSV)
    dbf_cur = current_version(conn, ROLE_DBF)
    checks = list_checks(conn, limit=30)
    events = conn.execute(
        "SELECT id, kind, detail, created_at FROM audit_events ORDER BY id DESC LIMIT 12"
    ).fetchall()
    return {
        "current": {
            "csv": serialize_version(csv_cur),
            "dbf": serialize_version(dbf_cur),
        },
        "checks": checks,
        "release": evaluate_release(conn),
        "events": [dict(e) for e in events],
        "sample_files": [
            sample_data.CSV_FILENAME,
            sample_data.ISSUES_DBF_FILENAME,
            sample_data.CLEAN_DBF_FILENAME,
        ],
        "key_candidates": detect_key_column(
            [h.rstrip(" ") for h in version_headers(csv_cur)] if csv_cur else []
        ),
    }
