import glob
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
nodes = set()
for f in glob.glob(f"{ROOT}/resource/pipeline/*.json"):
    nodes.update(json.load(open(f, encoding="utf-8")).keys())

CALL = re.compile(
    r'(?:run_recognition|run_action|run_task|post_task|post_recognition)\(\s*[\'"]([A-Za-z_][A-Za-z0-9_]*)[\'"]'
)
# 运行期通过 pipeline_override 就地注入的节点（如 capture_screen.py 的 __FullOCR /
# __FullScanEntry，字典里可能只有 action 而没写 recognition）
INLINE_DEF = re.compile(r'[\'"]([A-Za-z_][A-Za-z0-9_]*)[\'"]\s*:\s*\{')

bad = []
checked = 0
for path in glob.glob(f"{ROOT}/**/*.py", recursive=True):
    if "/.venv" in path or "site-packages" in path:
        continue
    text = open(path, encoding="utf-8", errors="replace").read()
    inline = set(INLINE_DEF.findall(text))
    for name in CALL.findall(text):
        checked += 1
        if name in nodes or name in inline:
            continue
        bad.append((os.path.relpath(path, ROOT), name))

print(f"Python 侧节点引用 {checked} 处；JSON 节点 {len(nodes)} 个")
if bad:
    print("⚠️ 引用了不存在的节点名（会静默失败）:")
    for f, n in bad:
        print(f"   {f}: {n}")
    sys.exit(1)
print("OK: Python 侧引用的节点名全部存在（或为运行期注入）")
