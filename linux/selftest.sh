#!/bin/bash
# 静态体检：语法 / JSON / 坐标换算 / 脚本可执行 / 依赖完整性
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1
VENV="${MAA_VENV:-$ROOT/.venv-linux}"
PY="$VENV/bin/python"
if [ ! -x "$PY" ]; then
  PY="$(command -v python3 || echo python3)"
  echo "⚠️ 未找到 $VENV，改用系统 python3（依赖检查可能失败）"
fi
fail=0

echo "=== 1) Python 语法 ==="
if $PY -m py_compile maa_runner.py cdp_controller.py agent/*.py linux/*.py; then
  echo "  OK"
else
  echo "  FAIL"; fail=1
fi

echo
echo "=== 2) Pipeline JSON 合法性 + 节点引用完整性 ==="
$PY - <<'PYEOF'
import glob, json, sys
nodes = {}
bad = []
for f in glob.glob("resource/pipeline/*.json"):
    try:
        d = json.load(open(f, encoding="utf-8"))
    except Exception as e:
        bad.append(f"{f}: JSON 解析失败 {e}")
        continue
    nodes.update(d)

refs = set()
for name, node in nodes.items():
    if not isinstance(node, dict):
        bad.append(f"{name}: 不是对象")
        continue
    for key in ("next", "any_of", "all_of"):
        for r in node.get(key) or []:
            refs.add(str(r).replace("[JumpBack]", ""))
# 检查引用是否都存在
missing = sorted(r for r in refs if r not in nodes)
print(f"  节点总数={len(nodes)} 引用={len(refs)}")
if missing:
    print("  ⚠️ 引用了不存在的节点:", missing)
    bad.extend(f"missing node {m}" for m in missing)
else:
    print("  OK: 所有 next/any_of/all_of 引用都能解析")
sys.exit(1 if bad else 0)
PYEOF
[ $? -ne 0 ] && fail=1

echo
echo "=== 2b) Python 侧节点引用校验（名字写错会静默失败）==="
$PY linux/audit_py_nodes.py
[ $? -ne 0 ] && fail=1

echo
echo "=== 3) 坐标换算回归测试（raw==css 必须 1:1，否则整体偏移）==="
$PY - <<'PYEOF'
import sys
sys.path.insert(0, ".")
from cdp_controller import CdpCloudController
c = CdpCloudController(port=9222)
cases = [
    ((1280, 720, 1280.0, 720.0), (640, 400), (640.0, 400.0), "常规 1:1"),
    ((1920, 1080, 1280.0, 720.0), (960, 540), (640.0, 360.0), "高分屏 1.5x"),
    ((0, 0, 0.0, 0.0), (100, 200), (100.0, 200.0), "未抓图时按 1:1"),
]
ok = True
for (rw, rh, cw, ch), (x, y), want, label in cases:
    c._raw_w, c._raw_h, c._css_w, c._css_h = rw, rh, cw, ch
    got = c._to_css(x, y)
    status = "OK " if got == want else "FAIL"
    if got != want:
        ok = False
    print(f"  {status} {label}: {got} (期望 {want})")
sys.exit(0 if ok else 1)
PYEOF
[ $? -ne 0 ] && fail=1

echo
echo "=== 4) shell 脚本语法 ==="
for f in linux/*.sh; do
  if bash -n "$f"; then echo "  OK   $f"; else echo "  FAIL $f"; fail=1; fi
done

echo
echo "=== 5) 依赖完整性（按 requirements-linux.txt）==="
$PY - <<'PYEOF'
import importlib, sys
mods = {"maafw": "maa", "opencv": "cv2", "numpy": "numpy", "PyYAML": "yaml",
        "ruamel.yaml": "ruamel.yaml", "rapidfuzz": "rapidfuzz",
        "websocket-client": "websocket", "cryptography": "cryptography"}
bad = []
for pkg, mod in mods.items():
    try:
        importlib.import_module(mod)
    except Exception as e:
        bad.append(f"{pkg} ({e})")
print("  " + ("OK 全部可导入" if not bad else "缺少: " + ", ".join(bad)))
sys.exit(1 if bad else 0)
PYEOF
[ $? -ne 0 ] && fail=1

echo
echo "=== 6) 密钥文件权限 ==="
ls -l config/local_secrets.yaml 2>/dev/null | awk '{print "  " $1, $NF}' || echo "  未配置"

echo
echo "===== 总体: $([ $fail -eq 0 ] && echo 全部通过 || echo 有失败项) ====="
