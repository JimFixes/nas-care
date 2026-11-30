#!/usr/bin/env python3
"""CI：i18n 完整性检查。

zh.json 与 en.json 的键必须完全一致，且 index.html 里用到的
data-i18n / data-i18n-ph / t('...') 键必须都在 zh.json 里。
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

zh = json.loads((ROOT / "i18n" / "zh.json").read_text(encoding="utf-8"))
en = json.loads((ROOT / "i18n" / "en.json").read_text(encoding="utf-8"))
if set(zh) != set(en):
    print("zh/en 键不一致：", sorted(set(zh) ^ set(en)))
    sys.exit(1)
html = (ROOT / "index.html").read_text(encoding="utf-8")
used = set(re.findall(r'data-i18n="([^"]+)"', html))
used |= set(re.findall(r'data-i18n-ph="([^"]+)"', html))
used |= set(re.findall(r"(?<![\w$])t\('([^']+)'", html))
missing = sorted(used - set(zh))
if missing:
    print("页面用到了但 zh.json 缺少的键：", missing)
    sys.exit(1)
print("i18n OK：%d 个键，页面引用 %d 个" % (len(zh), len(used)))
