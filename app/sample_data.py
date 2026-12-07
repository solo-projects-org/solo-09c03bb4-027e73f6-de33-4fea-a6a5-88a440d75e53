"""内置样例数据与 DBF 字节构造器。

运行 ``python -m app.sample_data --out samples`` 可重新生成网页下载用的
三个样例文件；网页上的“一键载入样例”直接调用 :func:`build_sample_pair`
取得完全相同的字节，避免下载文件与演示数据不一致。

样例设计（CSV 为 8 棵树 T001–T008 的原始普查表）：

* ``sample_return_clean_gb18030.dbf``：8 条活跃记录，忽略定长填充/末尾
  空格后与 CSV 完全一致 —— 用于演示“全部一致 → 放行下载”；
* ``sample_return_with_issues_gb18030.dbf``：9 条记录，集中演示
  字段不符(T002/T005/T006第二条)、整树缺失(T003)、标删按缺失(T004，
  物理行 3)、多出(T009)、活跃重复树号(T006，物理行 5/6)、
  GB18030 无法解码行(T007，物理行 7)、末尾 ASCII 空格被忽略(T001/T008)。
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import io
import struct
from pathlib import Path

COLUMNS = ["树号", "树种", "位置", "胸径", "备注"]

#: 逻辑真值（CSV 中会在个别字段尾部追加 ASCII 空格）
CLEAN_ROWS: list[list[str]] = [
    ["T001", "香樟", "人民路12号", "22.5", "长势良好"],
    ["T002", "法桐", "建设路88号", "18.0", "春季修剪"],
    ["T003", "银杏", "学府路1号", "15.2", "挂牌G-003"],
    ["T004", "香樟", "滨河路5号", "26.8", "病虫害观察"],
    ["T005", "栾树", "解放大道200号", "19.6", ""],
    ["T006", "女贞", "园林路17号", "12.4", "新补植"],
    ["T007", "国槐", "文峰街9号", "21.1", ""],
    ["T008", "水杉", "湖滨北路3号", "30.0", "编号待核"],
]

#: DBF 字符字段定长宽度（字节；GB18030 下常用汉字 2 字节）
FIELD_WIDTHS = {
    "树号": 14,
    "树种": 12,
    "位置": 40,
    "胸径": 12,
    "备注": 40,
}

CSV_FILENAME = "sample_original_utf8.csv"
ISSUES_DBF_FILENAME = "sample_return_with_issues_gb18030.dbf"
CLEAN_DBF_FILENAME = "sample_return_clean_gb18030.dbf"


def build_csv_bytes() -> bytes:
    """原始 UTF-8 CSV（带 BOM；个别字段尾部带 ASCII 空格）。"""
    rows = [list(r) for r in CLEAN_ROWS]
    rows[0][1] = "香樟 "          # T001 树种尾部 1 个 ASCII 空格
    rows[7][4] = "编号待核  "     # T008 备注尾部 2 个 ASCII 空格
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def _encode_field(col: str, value: str) -> bytes:
    return str(value).encode("gb18030", errors="strict")


def build_dbf_bytes(
    rows: list[dict],
    columns: list[str] | None = None,
    widths: dict[str, int] | None = None,
    *,
    fixed_date: tuple[int, int, int] = (2026, 12, 7),
) -> bytes:
    """构造 GB18030 文本 DBF（dBase III 风格，版本字节 0x03）。

    每个 ``row`` 为 ``{"_deleted": bool, "values": {列: 文本},
    "_raw": {列: 原始字节}}``；``_raw`` 用于故意写入无法按 GB18030
    解码的字节。
    """
    columns = columns or COLUMNS
    widths = widths or FIELD_WIDTHS
    for col in columns:
        if widths[col] < 1:
            raise ValueError(f"字段 {col} 宽度非法")

    header_len = 32 + 32 * len(columns) + 1  # 末尾 0x0D
    record_len = 1 + sum(widths[c] for c in columns)
    year, month, day = fixed_date

    out = bytearray()
    out.append(0x03)  # dBase III
    out.extend(bytes([year - 1900, month, day]))
    out.extend(struct.pack("<I", len(rows)))
    out.extend(struct.pack("<H", header_len))
    out.extend(struct.pack("<H", record_len))
    out.extend(b"\x00" * 20)  # 保留字节

    for col in columns:
        name_bytes = col.encode("gb18030", errors="strict")
        if len(name_bytes) > 10:
            raise ValueError(f"DBF 字段名 {col} 的 GB18030 字节超过 10")
        desc = bytearray(32)
        desc[0:len(name_bytes)] = name_bytes
        # 其余 name 区域保持 0x00
        desc[11] = ord("C")
        # 12..15 数据地址留 0
        desc[16] = widths[col] & 0xFF
        desc[17] = 0  # 小数位
        # 18..31 保留为 0
        out.extend(desc)

    out.append(0x0D)

    for row in rows:
        out.extend(b"*" if row.get("_deleted") else b" ")
        values = row.get("values", {})
        raw_overrides = row.get("_raw", {})
        for col in columns:
            if col in raw_overrides:
                chunk = bytes(raw_overrides[col])
            else:
                chunk = _encode_field(col, values.get(col, ""))
            if len(chunk) > widths[col]:
                raise ValueError(
                    f"字段 {col} 的内容 {len(chunk)} 字节超过定宽 {widths[col]}：{chunk!r}"
                )
            out.extend(chunk)
            out.extend(b" " * (widths[col] - len(chunk)))

    return bytes(out)


def _clean_dbf_rows() -> list[dict]:
    rows = []
    for r in CLEAN_ROWS:
        rows.append({"_deleted": False, "values": dict(zip(COLUMNS, r))})
    return rows


def _issues_dbf_rows() -> list[dict]:
    """按物理行顺序构造含各类问题的回传表。"""
    by_key = {r[0]: dict(zip(COLUMNS, r)) for r in CLEAN_ROWS}
    rows: list[dict] = []

    # 物理行 1：T001 与 CSV 逻辑一致（CSV 树种带尾空格，DBF 靠定长填充）
    rows.append({"_deleted": False, "values": dict(by_key["T001"])})

    # 物理行 2：T002 树种被改成「樟树」 -> 字段不符
    t002 = dict(by_key["T002"])
    t002["树种"] = "樟树"
    rows.append({"_deleted": False, "values": t002})

    # 物理行 3：T004 标删行 -> 按缺失处理
    rows.append({"_deleted": True, "values": dict(by_key["T004"])})

    # 物理行 4：T005 胸径被改、位置被截短 -> 两处字段不符（截短演示）
    t005 = dict(by_key["T005"])
    t005["胸径"] = "20.5"
    t005["位置"] = "解放大道"  # CSV 原值「解放大道200号」在回传中被截短
    rows.append({"_deleted": False, "values": t005})

    # 物理行 5：T006 第一条活跃记录，与 CSV 一致
    rows.append({"_deleted": False, "values": dict(by_key["T006"])})

    # 物理行 6：T006 第二条活跃记录（重复树号），位置也被改 -> 重复 + 字段不符
    t006_dup = dict(by_key["T006"])
    t006_dup["位置"] = "园林路18号"
    rows.append({"_deleted": False, "values": t006_dup})

    # 物理行 7：T007 备注字段写入非法 GB18030 字节 -> 解码失败报物理行号
    t007 = dict(by_key["T007"])
    rows.append(
        {
            "_deleted": False,
            "values": t007,
            "_raw": {"备注": b"\xff\xfe\x00bad"},
        }
    )

    # 物理行 8：T008 逻辑一致（CSV 备注带两个尾空格，应被忽略）
    rows.append({"_deleted": False, "values": dict(by_key["T008"])})

    # 物理行 9：T009 回传表多出的树
    rows.append(
        {
            "_deleted": False,
            "values": {
                "树号": "T009",
                "树种": "杨柳",
                "位置": "滨江路99号",
                "胸径": "16.8",
                "备注": "GIS新增，未入原始普查",
            },
        }
    )
    return rows


def build_clean_dbf_bytes() -> bytes:
    return build_dbf_bytes(_clean_dbf_rows())


def build_issues_dbf_bytes() -> bytes:
    return build_dbf_bytes(_issues_dbf_rows())


def build_sample_pair(kind: str) -> tuple[str, bytes, str, bytes]:
    """返回 ``(csv 文件名, csv 字节, dbf 文件名, dbf 字节)``。

    kind 为 ``"issues"``（含全部差异演示）或 ``"clean"``（完全一致）。
    """
    csv_bytes = build_csv_bytes()
    if kind == "clean":
        return CSV_FILENAME, csv_bytes, CLEAN_DBF_FILENAME, build_clean_dbf_bytes()
    if kind == "issues":
        return CSV_FILENAME, csv_bytes, ISSUES_DBF_FILENAME, build_issues_dbf_bytes()
    raise ValueError(f"未知样例类型：{kind!r}（应为 issues 或 clean）")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成行道树核对样例 CSV/DBF")
    parser.add_argument(
        "--out",
        default=str(Path(__file__).resolve().parent.parent / "samples"),
        help="输出目录（默认仓库 samples/）",
    )
    args = parser.parse_args(argv)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    files = {
        CSV_FILENAME: build_csv_bytes(),
        ISSUES_DBF_FILENAME: build_issues_dbf_bytes(),
        CLEAN_DBF_FILENAME: build_clean_dbf_bytes(),
    }
    for name, payload in files.items():
        path = out_dir / name
        path.write_bytes(payload)
        print(f"wrote {path} ({len(payload)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
