#!/usr/bin/env python3
"""长节目单生成器：生成 20000 条互不重叠、首尾留 1s 间隙的字幕。

用法: python3 tests/gen_long_program.py [条数] [输出路径]
默认: 20000 条 -> app/static/long_program.json
仅依赖标准库；输出紧凑 JSON，便于浏览器快速载入（约 1.5MB）。
"""
import json
import os
import sys

COUNT = int(sys.argv[1]) if len(sys.argv) > 1 else 20_000
OUT = sys.argv[2] if len(sys.argv) > 2 else os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "app", "static", "long_program.json")

SLOT = 6.0   # 每条占 6s 槽位
SPAN = 5.0   # 实际显示 5s，留 1s 间隙

subtitles = [
    {
        "start": i * SLOT,
        "end": i * SLOT + SPAN,
        "text": f"长节目单字幕第 {i + 1} 条 / 共 {COUNT} 条",
    }
    for i in range(COUNT)
]

os.makedirs(os.path.dirname(OUT), exist_ok=True)
with open(OUT, "w", encoding="utf-8") as f:
    json.dump({"count": COUNT, "subtitles": subtitles}, f, ensure_ascii=False,
              separators=(",", ":"))

size_kb = os.path.getsize(OUT) / 1024
print(f"wrote {COUNT} subtitles to {OUT} ({size_kb:.0f} KB, "
      f"末条结束 {subtitles[-1]['end']:.0f}s)")
