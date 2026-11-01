"""Export module - exports translation data to JSON, CSV, and generates replacement guide."""

import json
import os
import csv
from datetime import datetime
from models import ScanResult, TextEntry


def export_json(result: ScanResult, output_path: str) -> str:
    """Export scan results to a JSON translation file."""
    data = {
        "map_name": result.map_name,
        "map_path": result.map_path,
        "export_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "total_entries": result.total_count,
        "translated_entries": result.translated_count,
        "entries": [_entry_to_dict(e) for e in result.entries],
    }
    with open(output_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return output_path


def export_csv(result: ScanResult, output_path: str) -> str:
    """Export scan results to a CSV file for Excel editing."""
    fieldnames = ['uid', 'source_file', 'block_x', 'block_y', 'block_z',
                  'text_type', 'original_text', 'translation', 'field_path']
    with open(output_path, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for entry in result.entries:
            writer.writerow({
                'uid': entry.uid,
                'source_file': entry.source_file,
                'block_x': entry.block_x,
                'block_y': entry.block_y,
                'block_z': entry.block_z,
                'text_type': entry.text_type,
                'original_text': entry.original_text,
                'translation': entry.translation,
                'field_path': entry.field_path,
            })
    return output_path


def import_json(path: str) -> list[dict]:
    """Import translation JSON file."""
    with open(path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    return data.get('entries', [])


def import_csv(path: str) -> list[dict]:
    """Import translation CSV file."""
    entries = []
    with open(path, 'r', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f)
        for row in reader:
            entries.append(row)
    return entries


def apply_translations_from_dict(entries: list[dict], result: ScanResult):
    """Apply translations from imported data to the ScanResult entries."""
    # UUIDs can identify an entity rather than an individual text field, and
    # field paths repeat in different chunks. Only use unambiguous matches.
    ambiguous = object()
    indexes = [{} for _ in range(5)]

    def add(index, key, item):
        if key is None:
            return
        index[key] = item if key not in index else ambiguous

    def position(values, count):
        try:
            if not isinstance(values, (list, tuple)) or len(values) != count:
                return None
            return tuple(int(value) for value in values)
        except (TypeError, ValueError):
            return None

    for item in entries:
        src, path = item.get('source_file'), item.get('field_path')
        original = item.get('original_text', '')
        chunk = position(item.get('chunk'), 2)
        block = position(item.get('block_pos'), 3)
        if block is None:
            block = position([item.get('block_x'), item.get('block_y'), item.get('block_z')], 3)
        add(indexes[0], (src, chunk, path, original) if src and chunk is not None and path else None, item)
        add(indexes[1], (src, block, path, original) if src and block is not None and path else None, item)
        add(indexes[2], (item['uid'], original) if item.get('uid') else None, item)
        add(indexes[3], (src, path, original) if src and path else None, item)
        add(indexes[4], original if original else None, item)

    matched = 0
    for entry in result.entries:
        original = entry.original_text
        keys = [
            (entry.source_file, (entry.chunk_x, entry.chunk_z), entry.field_path, original),
            (entry.source_file, (entry.block_x, entry.block_y, entry.block_z), entry.field_path, original),
            (entry.uid, original),
            (entry.source_file, entry.field_path, original),
            original,
        ]
        for index, key in zip(indexes, keys):
            item = index.get(key)
            if item is not None and item is not ambiguous:
                trans = item.get('translation', '')
                if trans:
                    entry.translation = trans
                    matched += 1
                break
    return matched


def _entry_to_dict(e: TextEntry) -> dict:
    data = {
        "uid": e.uid,
        "source_file": e.source_file,
        "chunk": [e.chunk_x, e.chunk_z],
        "block_pos": [e.block_x, e.block_y, e.block_z],
        "field_path": e.field_path,
        "text_type": e.text_type,
        "original_component": e.original_component,
        "original_text": e.original_text,
        "translation": e.translation,
    }
    if e.related_field_paths:
        data["field_paths"] = e.related_field_paths
        data["original_components"] = e.related_components
    return data


def generate_replacement_guide(result: ScanResult, output_path: str) -> str:
    """Generate a user-friendly HTML replacement guide."""
    translated = [e for e in result.entries if e.is_translated]
    untranslated = [e for e in result.entries if not e.is_translated]

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>地图翻译替换指南 - {result.map_name}</title>
<style>
body {{ font-family: 'Microsoft YaHei', sans-serif; max-width: 960px; margin: 20px auto; padding: 0 20px; }}
h1 {{ color: #333; }}
.stats {{ background: #f0f7ff; padding: 15px; border-radius: 8px; margin: 15px 0; }}
.stats span {{ font-weight: bold; color: #0066cc; }}
table {{ width: 100%; border-collapse: collapse; margin: 15px 0; }}
th, td {{ padding: 8px 12px; text-align: left; border-bottom: 1px solid #ddd; }}
th {{ background: #0066cc; color: white; }}
tr:hover {{ background: #f5f5f5; }}
.warning {{ background: #fff3cd; border: 1px solid #ffc107; padding: 10px 15px; border-radius: 8px; margin: 15px 0; }}
.code {{ background: #f4f4f4; padding: 10px 15px; border-radius: 5px; font-family: monospace; overflow-x: auto; }}
</style></head>
<body>
<h1>📋 Minecraft 地图翻译替换指南</h1>
<p>地图: <strong>{result.map_name}</strong></p>
<div class="stats">
  总计 <span>{result.total_count}</span> 条文本 |
  已翻译 <span>{result.translated_count}</span> 条 |
  未翻译 <span>{len(untranslated)}</span> 条
</div>

<h2>替换说明</h2>
<div class="warning">
  <strong>⚠ 重要提醒</strong><br>
  修改前请务必备份地图文件夹！复制整个地图文件夹到安全位置。
</div>
<ol>
  <li>找到地图存档目录（通常在 <code>.minecraft/saves/</code> 下）</li>
  <li>使用本工具生成的 <code>translation_output.json</code> 配合 <code>apply_translation.py</code> 自动替换</li>
  <li>或在游戏中手动修改对应的告示牌/NPC</li>
</ol>

<h2>需修改的文件列表</h2>
<table><tr><th>文件</th><th>需翻译条数</th></tr>
"""
    # Group by file
    file_counts = {}
    for e in translated:
        file_counts[e.source_file] = file_counts.get(e.source_file, 0) + 1
    for fname, count in sorted(file_counts.items()):
        html += f"<tr><td>{fname}</td><td>{count}</td></tr>\n"
    html += "</table>\n"

    if translated:
        html += "<h2>翻译内容详情</h2>\n<table>\n"
        html += "<tr><th>文件</th><th>坐标</th><th>类型</th><th>原文</th><th>译文</th></tr>\n"
        for e in sorted(translated, key=lambda x: (x.source_file, x.block_x, x.block_y, x.block_z)):
            html += f"<tr><td>{e.source_file}</td><td>[{e.block_x},{e.block_y},{e.block_z}]</td>"
            html += f"<td>{e.text_type}</td><td>{e.original_text}</td><td>{e.translation}</td></tr>\n"
        html += "</table>\n"

    html += "<p style='color:#999;margin-top:40px;'>由 Minecraft 地图翻译工具自动生成</p>\n"
    html += "</body></html>"

    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(html)
    return output_path
