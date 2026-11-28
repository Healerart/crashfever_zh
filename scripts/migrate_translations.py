"""一次性迁移：把旧的平铺译文文档拆成「源文件相对路径 + _zh」结构。

旧规则：多个源文件合成一个文档，产物平铺在 ``output/translations/<目录名>.json``。
新规则：一个源文件一个文档，**工作稿在 data/runtime/translations**，
整篇确认后才导出到 ``output/translations/<相对路径>_zh.json``。

迁移靠任务 JSON 里的 ``units[].source_doc`` 建立 unit → 源文件映射；
找不到映射时整篇落到以文档名命名的单文件，保证不丢数据。

用法::

    python scripts/migrate_translations.py [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cf_translate.paths import tasks_dir, translations_dir  # noqa: E402
from cf_translate.store import _safe_doc_name, _translation_path  # noqa: E402


def _load_tasks(base: Path) -> dict[str, dict]:
    indexed: dict[str, dict] = {}
    for path in tasks_dir(base).glob("*.json"):
        try:
            task = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(task, dict) and task.get("task_id"):
            indexed[str(task["task_id"])] = task
    return indexed


def _unit_to_source(task: dict | None) -> dict[str, str]:
    if not task:
        return {}
    mapping: dict[str, str] = {}
    for unit in task.get("units") or []:
        unit_id = str(unit.get("unit_id") or "")
        doc = str(unit.get("source_doc") or "")
        if unit_id and doc:
            mapping[unit_id] = doc
    return mapping


def migrate(base: Path, dry_run: bool = False) -> list[tuple[str, int]]:
    """返回 [(源文档键, 拆出的单元数)]。"""
    tasks = _load_tasks(base)
    out_dir = translations_dir(base)
    report: list[tuple[str, int]] = []
    if not out_dir.is_dir():
        return report

    for path in sorted(out_dir.glob("*.json")):
        if path.name == "manifest.json" or path.stem.endswith("_zh"):
            continue
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(document, dict) or document.get("units") is None:
            continue

        doc_name = str(document.get("doc_name") or path.stem)
        mapping = _unit_to_source(tasks.get(str(document.get("task_id") or "")))

        buckets: dict[str, list[dict]] = {}
        for unit in document.get("units") or []:
            source = mapping.get(str(unit.get("unit_id") or ""))
            key = str(Path(source).with_suffix("").as_posix()) if source else doc_name
            buckets.setdefault(key, []).append(unit)

        for key, units in buckets.items():
            payload = dict(document)
            payload["doc_name"] = key
            payload["units"] = units
            payload["group_count"] = len(document.get("groups") or [])
            payload["unit_count"] = len(units)
            if len(buckets) == 1:
                payload["source_file"] = document.get("source_file", "")
            else:
                payload["source_file"] = f"{key}.json"
            target = _translation_path(_safe_doc_name(key), base)
            report.append((key, len(units)))
            if dry_run:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

        if not dry_run:
            path.unlink()
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="迁移译文产物到分目录结构")
    parser.add_argument("--root", default=str(ROOT), help="项目根目录")
    parser.add_argument("--dry-run", action="store_true", help="只打印不写盘")
    args = parser.parse_args()

    base = Path(args.root).resolve()
    rows = migrate(base, dry_run=args.dry_run)
    if not rows:
        print("没有需要迁移的译文文档。")
        return
    for key, count in rows:
        print(f"{'[dry-run] ' if args.dry_run else ''}{key} → {count} 句")
    print(f"共 {len(rows)} 个文档。")


if __name__ == "__main__":
    main()
