# -*- coding: utf-8 -*-
"""rev20 影子 key 对齐守卫（2026-11-24）

事故：rev20_shadow.rev20_shrink_labs() 输出 key 用库内纯6位（000001），
但调用方 _labs 与 strategy_snapshot 的行 key 是带前缀小写（sz000001），
导致影子自 11-03 起名义开启、三列全空（rps 影子同机制却有 4222 行）。
本守卫验证输出 key 必须与输入 symbol 逐字一致。
"""
import asyncio
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from services.pick import rev20_shadow as r

checks = []


def ck(name, ok):
    checks.append((name, bool(ok)))


res = [{'symbol': 'sz000001'}, {'symbol': 'sz000811'},
       {'symbol': 'sh600000'}, {'symbol': 'sz002242'}]
out = asyncio.run(r.rev20_shrink_labs(res))
expect = {s['symbol'] for s in res}
ck('影子输出 key 与输入 symbol 逐字一致（带前缀小写）', set(out) == expect)
ck('每票三字段齐全', all(
    {'rev20', 'vol_shrink', 'rev20_shadow'} <= set(v) for v in out.values()))
ck('rev20_shadow 含 pass/denom', all(
    {'pass', 'denom', 'rev20Pct', 'shrinkPct'} <= set(v['rev20_shadow'])
    for v in out.values()))

# 源码守卫：输出必须用 by_code 反查回输入 key，不能出现 out[sym]（sym 是纯6位）
src = open(os.path.join(ROOT, 'services', 'pick', 'rev20_shadow.py'),
           encoding='utf-8').read()
ck('源码含 by_code 反查映射', 'by_code' in src and 's[-6:]' in src)
ck('源码不再用纯6位直接作输出 key', 'out[sym] =' not in src)

bad = [n for n, ok in checks if not ok]
for n, ok in checks:
    print(('  ✓ ' if ok else '  ✗ ') + n)
print(f'\n结果：{len(checks) - len(bad)} 通过 / {len(bad)} 失败')
sys.exit(1 if bad else 0)
