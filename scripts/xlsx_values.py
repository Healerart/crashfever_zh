"""只读取值：解析 xlsx 的最小实现（不依赖第三方库）。

xlsx 本质是 zip + XML。这里只取单元格的最终文本值，不关心样式、公式、合并单元格，
用于把表 B 的「角色映射」整表读进内存做数据加工。
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

NS = {
    "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}
_CELL_RE = re.compile(r"([A-Z]+)(\d+)")


def _col_index(letters: str) -> int:
    value = 0
    for char in letters:
        value = value * 26 + (ord(char) - 64)
    return value


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        raw = archive.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = ET.fromstring(raw)
    out: list[str] = []
    for si in root.findall("m:si", NS):
        out.append("".join(node.text or "" for node in si.iter(f"{{{NS['m']}}}t")))
    return out


def _sheet_paths(archive: zipfile.ZipFile) -> dict[str, str]:
    """工作表名 → 包内路径。"""
    workbook = ET.fromstring(archive.read("xl/workbook.xml"))
    rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    targets = {
        rel.get("Id"): rel.get("Target")
        for rel in rels.findall(
            "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"
        )
    }
    result: dict[str, str] = {}
    for sheet in workbook.find("m:sheets", NS).findall("m:sheet", NS):
        name = sheet.get("name") or ""
        rid = sheet.get(f"{{{NS['r']}}}id")
        target = targets.get(rid, "")
        if target and not target.startswith("/"):
            target = "xl/" + target.lstrip("./")
        result[name] = target.lstrip("/")
    return result


def read_sheet(path: str | Path, sheet_name: str) -> list[list[str]]:
    """返回该表的全部行（含表头），每行按列序补齐为空串。"""
    with zipfile.ZipFile(path) as archive:
        shared = _shared_strings(archive)
        targets = _sheet_paths(archive)
        if sheet_name not in targets:
            raise KeyError(f"工作表不存在：{sheet_name}；可选 {list(targets)}")
        root = ET.fromstring(archive.read(targets[sheet_name]))

    rows: list[list[str]] = []
    for row in root.iter(f"{{{NS['m']}}}row"):
        values: dict[int, str] = {}
        for cell in row.findall("m:c", NS):
            ref = cell.get("r") or ""
            match = _CELL_RE.match(ref)
            if not match:
                continue
            column = _col_index(match.group(1))
            kind = cell.get("t")
            if kind == "s":
                node = cell.find("m:v", NS)
                index = int(node.text) if node is not None and node.text else -1
                values[column] = shared[index] if 0 <= index < len(shared) else ""
            elif kind == "inlineStr":
                values[column] = "".join(
                    node.text or "" for node in cell.iter(f"{{{NS['m']}}}t")
                )
            else:
                node = cell.find("m:v", NS)
                values[column] = node.text if node is not None and node.text else ""
        if not values:
            rows.append([])
            continue
        width = max(values)
        rows.append([values.get(index, "") for index in range(1, width + 1)])
    return rows