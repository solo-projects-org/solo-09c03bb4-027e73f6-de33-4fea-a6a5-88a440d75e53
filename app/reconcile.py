"""两表核对引擎（纯函数，不依赖 Flask / SQLite）。

核对规则（对应任务要求）：

* 原始表为 UTF-8 CSV（兼容带 BOM），回传表为 GB18030 DBF，列名相同、
  字段均按文本处理；
* 以唯一树号为键；键与所有字段值在比较前仅去掉**末尾 ASCII 空格**
  （U+0020，不含制表符/全角空格/前导空格）；
* DBF 首字节为 ``*`` 的标删行按“回传缺失”处理，并保留证据；
* DBF 活跃行中重复的树号单独成组报告；
* 逐树列出 缺失 / 多出 / 字段不符（两边原值）；
* 无法按 GB18030 解码的 DBF 记录报物理行号，且不参与比对；
* 只有上述问题全部为零（且列结构一致、键列有效）时 ``consistent=True``。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from typing import Any

from .dbf_reader import DbfParseError, parse_dbf

#: 自动识别唯一树号列时的候选列名（按优先级）
KEY_CANDIDATES = [
    "树号",
    "唯一树号",
    "树木编号",
    "编号",
    "tree_id",
    "treeid",
    "TreeID",
    "TREE_ID",
    "id",
    "ID",
]


class ReconcileError(ValueError):
    """输入表结构层面无法核对（如找不到键列、CSV 非 UTF-8）。"""


class CsvDecodeError(ReconcileError):
    pass


def norm_text(value: Any) -> str:
    """归一化文本：None -> ''，并仅去除末尾 ASCII 空格。"""
    if value is None:
        return ""
    return str(value).rstrip(" ")


def detect_key_column(headers: list[str]) -> str | None:
    """从表头中猜测唯一树号列；先精确（归一化后）匹配中文候选，再做
    大小写不敏感的英文匹配，最后回退第一列。"""
    norm_headers = [norm_text(h) for h in headers]
    for cand in KEY_CANDIDATES:
        for h in norm_headers:
            if h == cand:
                # 返回调用方使用的归一化表头名（本项目表头已统一去尾空格）
                return h
    lowered = {h.lower(): h for h in norm_headers}
    for cand in ("tree_id", "treeid", "id"):
        if cand in lowered:
            return lowered[cand]
    return norm_headers[0] if norm_headers else None


@dataclass
class CsvTable:
    header_raw: list[str]
    header: list[str]  # 已去末尾 ASCII 空格的规范列名
    records: list[dict[str, Any]]
    ragged: list[dict[str, Any]] = field(default_factory=list)


def read_csv_bytes(data: bytes) -> CsvTable:
    if not isinstance(data, (bytes, bytearray)):
        raise CsvDecodeError("CSV 内容不是字节数据")
    try:
        # utf-8-sig 可同时兼容带/不带 BOM 的 UTF-8
        text = bytes(data).decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise CsvDecodeError(
            f"原始 CSV 不是合法 UTF-8（第 {exc.start} 字节附近解码失败：{exc.reason}）。"
            "请确认上传的是原始 UTF-8 CSV，而不是 GB18030 编码文件。"
        ) from exc

    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header_raw = next(reader)
    except StopIteration as exc:
        raise CsvDecodeError("CSV 为空，缺少表头行") from exc

    header = [norm_text(h) for h in header_raw]
    if not any(header):
        raise CsvDecodeError("CSV 表头全部为空，无法识别列名")

    records: list[dict[str, Any]] = []
    ragged: list[dict[str, Any]] = []
    for row in reader:
        line_no = reader.line_num
        if not row or all(norm_text(c) == "" for c in row):
            # 跳过完全空行（不计入数据）
            continue
        if len(row) != len(header):
            ragged.append(
                {
                    "physical_row": line_no,
                    "expected_columns": len(header),
                    "actual_columns": len(row),
                }
            )
        padded = (list(row) + [""] * len(header))[: len(header)]
        values = {header[i]: padded[i] for i in range(len(header))}
        records.append({"physical_row": line_no, "values": values})

    return CsvTable(header_raw=header_raw, header=header, records=records, ragged=ragged)


def _row_brief(row: dict[str, Any]) -> dict[str, Any]:
    return {"physical_row": row["physical_row"], "values": dict(row["values"])}


def reconcile(
    csv_bytes: bytes,
    dbf_bytes: bytes,
    key_column: str | None = None,
) -> dict[str, Any]:
    """执行核对，返回可直接 JSON 序列化的结论字典。"""
    csv_table = read_csv_bytes(csv_bytes)
    try:
        dbf_table = parse_dbf(dbf_bytes)
    except DbfParseError as exc:
        raise ReconcileError(f"DBF 结构解析失败：{exc}") from exc

    csv_headers = csv_table.header
    dbf_headers = [norm_text(f.name) for f in dbf_table.fields]

    # ---- 键列确定与校验 -------------------------------------------------
    key = norm_text(key_column) if key_column else detect_key_column(csv_headers)
    if not key:
        raise ReconcileError("CSV 没有表头，无法确定唯一树号列")
    if key not in csv_headers:
        raise ReconcileError(f"CSV 中不存在树号列「{key}」，请重新选择唯一树号列")
    if key not in dbf_headers:
        raise ReconcileError(
            f"DBF 中不存在与 CSV 相同的树号列「{key}」（DBF 列：{', '.join(dbf_headers)}）"
        )

    # ---- 列结构比对 ------------------------------------------------------
    csv_set = set(csv_headers)
    dbf_set = set(dbf_headers)
    only_csv = [h for h in csv_headers if h not in dbf_set]
    only_dbf = [h for h in dbf_headers if h not in csv_set]
    columns_match = not only_csv and not only_dbf
    compare_columns = [h for h in csv_headers if h in dbf_set and h != key]

    # ---- CSV 按树号索引 --------------------------------------------------
    csv_index: dict[str, list[dict[str, Any]]] = {}
    csv_key_order: list[str] = []
    empty_key_rows: list[int] = []
    for rec in csv_table.records:
        k = norm_text(rec["values"].get(key, ""))
        if k == "":
            empty_key_rows.append(rec["physical_row"])
        if k not in csv_index:
            csv_index[k] = []
            csv_key_order.append(k)
        csv_index[k].append(rec)

    csv_duplicates = [
        {
            "key": k,
            "physical_rows": [r["physical_row"] for r in rows],
        }
        for k, rows in csv_index.items()
        if k != "" and len(rows) > 1
    ]

    # ---- DBF 按树号索引（解码失败行单独记录，不进入比对索引） -------------
    active_index: dict[str, list[dict[str, Any]]] = {}
    deleted_index: dict[str, list[dict[str, Any]]] = {}
    decode_errors: list[dict[str, Any]] = []
    decode_error_keys: set[str] = set()
    deleted_total = 0
    active_total = 0

    field_name_by_norm = {norm_text(f.name): f.name for f in dbf_table.fields}

    for rec in dbf_table.records:
        # 统一用归一化列名作为值字典键
        values = {norm_text(col): val for col, val in rec.values.items()}
        error_norm_fields = {
            norm_text(e["field"]) for e in rec.decode_errors if e["field"]
        }
        if rec.decode_errors:
            # 若树号列本身可解码，则把树号带入解码错误条目，便于按树追溯；
            # 同时该树不再重复计入“缺失”。
            err_key = ""
            if key not in error_norm_fields:
                err_key = norm_text(values.get(key, ""))
                if err_key:
                    decode_error_keys.add(err_key)
            decode_errors.append(
                {
                    "physical_row": rec.physical_row,
                    "offset": rec.offset,
                    "deleted": rec.deleted,
                    "key": err_key or None,
                    "errors": [
                        {
                            "field": e["field"],
                            "field_norm": norm_text(e["field"]),
                            "hex": e["hex"],
                            "error": e["error"],
                        }
                        for e in rec.decode_errors
                    ],
                }
            )
            continue

        entry = {"physical_row": rec.physical_row, "values": values}
        if rec.deleted:
            deleted_total += 1
            k = norm_text(values.get(key, ""))
            deleted_index.setdefault(k, []).append(entry)
        else:
            active_total += 1
            k = norm_text(values.get(key, ""))
            active_index.setdefault(k, []).append(entry)

    # ---- 1) 缺失（CSV 有、回传活跃行无；标删行按缺失） -------------------
    missing: list[dict[str, Any]] = []
    for k in csv_key_order:
        if k == "":
            continue
        if k in decode_error_keys:
            continue  # 该行已在解码错误中报出
        active_rows = active_index.get(k, [])
        deleted_rows = deleted_index.get(k, [])
        if active_rows:
            continue
        if deleted_rows:
            missing.append(
                {
                    "key": k,
                    "reason": "dbf_marked_deleted",
                    "reason_text": "回传表中该行已标删（*），按缺失处理",
                    "csv_rows": [_row_brief(r) for r in csv_index[k]],
                    "dbf_deleted_rows": [_row_brief(r) for r in deleted_rows],
                }
            )
        else:
            missing.append(
                {
                    "key": k,
                    "reason": "absent",
                    "reason_text": "回传 DBF 中没有该树号（含标删行）",
                    "csv_rows": [_row_brief(r) for r in csv_index[k]],
                    "dbf_deleted_rows": [],
                }
            )

    # ---- 2) 多出（回传活跃行有、CSV 无） --------------------------------
    extra: list[dict[str, Any]] = []
    for k, rows in active_index.items():
        if k in csv_index or k in decode_error_keys or k == "":
            continue
        for row in rows:
            extra.append(
                {
                    "key": k,
                    "dbf_row": _row_brief(row),
                }
            )

    # ---- 3) 活跃行重复树号（单独报出） ----------------------------------
    duplicates: list[dict[str, Any]] = []
    for k, rows in active_index.items():
        if k and len(rows) > 1:
            duplicates.append(
                {
                    "key": k,
                    "row_count": len(rows),
                    "rows": [_row_brief(r) for r in rows],
                }
            )
    duplicates.sort(key=lambda d: d["key"])

    # ---- 4) 字段不符（逐树 × 每条活跃 DBF 行） ---------------------------
    mismatches: list[dict[str, Any]] = []
    for k in csv_key_order:
        if k == "" or k not in active_index:
            continue
        csv_primary = csv_index[k][0]  # CSV 自身重复时以首行为准并另发警告
        for dbf_row in active_index[k]:
            diffs: list[dict[str, str]] = []
            for col in compare_columns:
                csv_raw = csv_primary["values"].get(col, "")
                dbf_raw = dbf_row["values"].get(col, "")
                csv_value = norm_text(csv_raw)
                dbf_value = norm_text(dbf_raw)
                if csv_value != dbf_value:
                    # 回传值是原始值的严格前缀（且更短）时，疑似导出/定宽截短
                    truncated = (
                        bool(dbf_value)
                        and len(dbf_value) < len(csv_value)
                        and csv_value.startswith(dbf_value)
                    )
                    diffs.append(
                        {
                            "column": col,
                            "csv_raw": csv_raw,
                            "dbf_raw": dbf_raw,
                            "csv_value": csv_value,
                            "dbf_value": dbf_value,
                            "truncated": truncated,
                        }
                    )
            if diffs:
                mismatches.append(
                    {
                        "key": k,
                        "csv_physical_row": csv_primary["physical_row"],
                        "dbf_physical_row": dbf_row["physical_row"],
                        "fields": diffs,
                    }
                )

    # ---- 汇总与放行判定 --------------------------------------------------
    field_diff_count = sum(len(m["fields"]) for m in mismatches)
    blocking_problems = (
        (not columns_match)
        or bool(decode_errors)
        or bool(missing)
        or bool(extra)
        or bool(mismatches)
        or bool(duplicates)
        or bool(empty_key_rows)
    )
    consistent = not blocking_problems

    return {
        "key_column": key,
        "columns": {
            "csv_headers_raw": csv_table.header_raw,
            "csv_headers": csv_headers,
            "dbf_headers": dbf_headers,
            "columns_match": columns_match,
            "only_in_csv": only_csv,
            "only_in_dbf": only_dbf,
            "compare_columns": compare_columns,
        },
        "stats": {
            "csv_data_rows": len(csv_table.records),
            "csv_ragged_rows": len(csv_table.ragged),
            "dbf_records_total": len(dbf_table.records),
            "dbf_header_record_count": dbf_table.num_records_header,
            "dbf_active_rows": active_total,
            "dbf_deleted_rows": deleted_total,
            "dbf_decode_error_rows": len(decode_errors),
            "matched_keys": sum(
                1
                for k in csv_key_order
                if k in active_index and k not in decode_error_keys and k != ""
            ),
            "missing_count": len(missing),
            "deleted_missing_count": sum(
                1 for m in missing if m["reason"] == "dbf_marked_deleted"
            ),
            "absent_missing_count": sum(
                1 for m in missing if m["reason"] == "absent"
            ),
            "extra_count": len(extra),
            "mismatch_group_count": len(mismatches),
            "field_diff_count": field_diff_count,
            "duplicate_key_count": len(duplicates),
            "duplicate_active_row_count": sum(d["row_count"] for d in duplicates),
            "decode_error_count": len(decode_errors),
            "csv_duplicate_key_count": len(csv_duplicates),
            "empty_key_row_count": len(empty_key_rows),
        },
        "ragged_rows": csv_table.ragged,
        "empty_key_rows": empty_key_rows,
        "csv_duplicates": csv_duplicates,
        "missing": missing,
        "extra": extra,
        "duplicates": duplicates,
        "mismatches": mismatches,
        "decode_errors": decode_errors,
        "consistent": consistent,
    }


def flatten_report(result: dict[str, Any]) -> list[list[str]]:
    """把核对结论展开为 CSV 报告行（含表头），供导出复核。"""
    header = [
        "问题类别",
        "树号",
        "CSV物理行",
        "DBF物理行",
        "字段",
        "CSV原值",
        "DBF原值",
        "说明",
    ]
    lines: list[list[str]] = [header]

    for item in result.get("missing", []):
        csv_rows = item.get("csv_rows", [])
        csv_line = ";".join(str(r["physical_row"]) for r in csv_rows)
        dbf_lines = ";".join(
            str(r["physical_row"]) for r in item.get("dbf_deleted_rows", [])
        )
        if item["reason"] == "dbf_marked_deleted":
            category = "缺失-标删行"
            note = "DBF 标删行按缺失处理"
            dbf_raw = " / ".join(
                f"[物理行{r['physical_row']} 已标删] "
                + "|".join(f"{k}={v}" for k, v in r["values"].items())
                for r in item.get("dbf_deleted_rows", [])
            )
        else:
            category = "缺失-回传表无此树"
            note = "CSV 有、DBF 无"
            dbf_raw = ""
        csv_raw = " / ".join(
            "|".join(f"{k}={v}" for k, v in r["values"].items())
            for r in csv_rows
        )
        lines.append([category, item["key"], csv_line, dbf_lines, "", csv_raw, dbf_raw, note])

    for item in result.get("extra", []):
        row = item["dbf_row"]
        dbf_raw = "|".join(f"{k}={v}" for k, v in row["values"].items())
        lines.append(
            [
                "多出-回传表新增",
                item["key"],
                "",
                str(row["physical_row"]),
                "",
                "",
                dbf_raw,
                "DBF 活跃行树号在 CSV 中不存在",
            ]
        )

    for group in result.get("duplicates", []):
        rows_desc = " / ".join(
            f"[物理行{r['physical_row']}] "
            + "|".join(f"{k}={v}" for k, v in r["values"].items())
            for r in group["rows"]
        )
        lines.append(
            [
                "重复树号-活跃行",
                group["key"],
                "",
                ";".join(str(r["physical_row"]) for r in group["rows"]),
                "",
                "",
                rows_desc,
                f"DBF 活跃行中该树号出现 {group['row_count']} 次，需单独核实",
            ]
        )

    for group in result.get("mismatches", []):
        for diff in group["fields"]:
            note = "忽略末尾 ASCII 空格后仍不一致"
            if diff.get("truncated"):
                note = "回传值为 CSV 原值的前缀，疑似属性被截短"
            lines.append(
                [
                    "字段不符" + ("-疑似截短" if diff.get("truncated") else ""),
                    group["key"],
                    str(group["csv_physical_row"]),
                    str(group["dbf_physical_row"]),
                    diff["column"],
                    diff["csv_raw"],
                    diff["dbf_raw"],
                    note,
                ]
            )

    for err in result.get("decode_errors", []):
        for e in err["errors"]:
            lines.append(
                [
                    "DBF解码失败",
                    err.get("key") or "",
                    "",
                    str(err["physical_row"]),
                    e.get("field") or "(记录)",
                    "",
                    e["hex"],
                    e["error"],
                ]
            )

    if not result.get("columns", {}).get("columns_match", True):
        lines.append(
            [
                "列结构不一致",
                "",
                "",
                "",
                "",
                "仅CSV有列: " + ",".join(result["columns"].get("only_in_csv", [])),
                "仅DBF有列: " + ",".join(result["columns"].get("only_in_dbf", [])),
                "两表列名集合不一致",
            ]
        )

    for dup in result.get("csv_duplicates", []):
        lines.append(
            [
                "提示-CSV重复树号",
                dup["key"],
                ";".join(str(x) for x in dup["physical_rows"]),
                "",
                "",
                "",
                "",
                "原始 CSV 中该树号也出现多次，请复核原始表",
            ]
        )

    return lines
