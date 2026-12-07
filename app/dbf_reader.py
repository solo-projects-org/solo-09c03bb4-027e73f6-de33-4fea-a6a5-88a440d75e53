"""GB18030 DBF 只读解析器（仅使用标准库）。

本项目的 GIS 回传表约定为 dBase 风格 DBF、所有字段均为文本（字符型 C）。
解析器按 DBF 二进制结构逐记录、逐字段切分，并对每个字段单独做
``gb18030`` 严格解码：

* 记录首字节为 ``*`` (0x2A) 表示标删行；
* 解码失败的记录保留物理行号（数据记录从 1 开始计数）与出错字段、字节
  十六进制，供页面直接报出；
* 固定宽度字段右侧的 0x20 填充空格原样保留在 ``values`` 中，由核对层按
  “忽略末尾 ASCII 空格”规则归一化，页面同时展示原值。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any

ENCODING = "gb18030"


class DbfParseError(ValueError):
    """DBF 结构无法解析。"""


@dataclass
class DbfField:
    name: str
    type_code: str
    length: int
    decimal: int
    descriptor_offset: int


@dataclass
class DbfRecord:
    #: 数据记录物理序号，从 1 开始（即第 1 条数据行）
    physical_row: int
    #: 该记录在整个 DBF 文件中的起始字节偏移
    offset: int
    deleted: bool
    #: 字段名 -> 解码后的原始文本（含定长填充空格）
    values: dict[str, str]
    #: 字段级解码错误：[{"field", "hex", "error"}]
    decode_errors: list[dict[str, str]] = field(default_factory=list)


@dataclass
class DbfTable:
    version: int
    num_records_header: int
    header_length: int
    record_length: int
    fields: list[DbfField]
    records: list[DbfRecord]

    @property
    def field_names(self) -> list[str]:
        return [f.name for f in self.fields]


def _decode_name(raw: bytes) -> str:
    try:
        return raw.decode(ENCODING, errors="strict")
    except UnicodeDecodeError:
        return raw.decode(ENCODING, errors="replace")


def parse_dbf(data: bytes, encoding: str = ENCODING) -> DbfTable:
    """解析 DBF 字节串。结构损坏时抛 :class:`DbfParseError`；单条记录的
    GB18030 解码失败不抛异常，而是记录在 ``DbfRecord.decode_errors`` 中。"""
    if not isinstance(data, (bytes, bytearray)):
        raise DbfParseError("DBF 内容不是字节数据")
    if len(data) < 32:
        raise DbfParseError("文件不足 32 字节，缺少 DBF 文件头")

    version = data[0]
    num_records = struct.unpack_from("<I", data, 4)[0]
    header_length = struct.unpack_from("<H", data, 8)[0]
    record_length = struct.unpack_from("<H", data, 10)[0]

    if header_length < 33:
        raise DbfParseError(f"DBF 头长度异常：{header_length}")
    if record_length < 1:
        raise DbfParseError(f"DBF 记录长度异常：{record_length}")
    if header_length > len(data):
        raise DbfParseError(
            f"DBF 头声明长度 {header_length} 超过文件大小 {len(data)}，文件可能已损坏或传输不完整"
        )

    # 字段描述符从偏移 32 开始，每个 32 字节，遇到 0x0D 头结束符停止。
    fields: list[DbfField] = []
    pos = 32
    while pos + 32 <= len(data):
        if data[pos] == 0x0D:
            break
        desc = data[pos:pos + 32]
        name_bytes = desc[0:11].split(b"\x00", 1)[0]
        name = _decode_name(name_bytes)
        type_code = chr(desc[11]) if 0 < desc[11] < 128 else "?"
        length = desc[16]
        decimal = desc[17]
        if not name:
            name = f"FIELD_{len(fields) + 1}"
        fields.append(
            DbfField(
                name=name,
                type_code=type_code,
                length=length,
                decimal=decimal,
                descriptor_offset=pos,
            )
        )
        pos += 32

    if not fields:
        raise DbfParseError("DBF 中没有解析到任何字段描述符")

    records: list[DbfRecord] = []
    for i in range(num_records):
        physical_row = i + 1
        rec_start = header_length + i * record_length
        rec = bytes(data[rec_start:rec_start + record_length])
        rec_len_available = len(rec)

        row_errors: list[dict[str, str]] = []
        if rec_len_available < record_length:
            row_errors.append(
                {
                    "field": "",
                    "hex": rec.hex(),
                    "error": (
                        f"记录物理行 {physical_row} 截断：声明 {record_length} 字节，"
                        f"文件中仅读到 {rec_len_available} 字节"
                    ),
                }
            )

        deleted = bool(rec) and rec[0:1] == b"*"
        values: dict[str, str] = {}
        cursor = 1  # 首字节为删除标记
        for f in fields:
            chunk = rec[cursor:cursor + f.length] if cursor < rec_len_available else b""
            cursor += f.length
            try:
                values[f.name] = chunk.decode(encoding, errors="strict")
            except UnicodeDecodeError as exc:
                if exc.start < len(chunk):
                    detail = (
                        f"GB18030 严格解码失败：{exc.reason}（出错起始字节 "
                        f"0x{chunk[exc.start]:02X}，字段「{f.name}」）"
                    )
                else:
                    detail = f"GB18030 严格解码失败：{exc.reason}（字段「{f.name}」）"
                row_errors.append(
                    {
                        "field": f.name,
                        "hex": chunk.hex(),
                        "error": detail,
                    }
                )
                # 保留替换文本仅用于兜底，核对层不会采用含解码错误的记录。
                values[f.name] = chunk.decode(encoding, errors="replace")

        records.append(
            DbfRecord(
                physical_row=physical_row,
                offset=rec_start,
                deleted=deleted,
                values=values,
                decode_errors=row_errors,
            )
        )

    return DbfTable(
        version=version,
        num_records_header=num_records,
        header_length=header_length,
        record_length=record_length,
        fields=fields,
        records=records,
    )


def decode_error_rows(table: DbfTable) -> list[dict[str, Any]]:
    """汇总存在解码/结构错误的物理行。"""
    out: list[dict[str, Any]] = []
    for rec in table.records:
        if rec.decode_errors:
            out.append(
                {
                    "physical_row": rec.physical_row,
                    "offset": rec.offset,
                    "deleted": rec.deleted,
                    "errors": rec.decode_errors,
                }
            )
    return out
