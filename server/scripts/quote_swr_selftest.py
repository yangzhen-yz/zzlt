# -*- coding: utf-8 -*-
"""单票静态缓存 stale-while-revalidate 长期守卫（2026-12-01）。

锁住：
1. 未过期→原值/False；过期但在 grace 内→旧值/True；超 grace→None/False；
2. force=1 仍绕过缓存（手动刷新语义不变）；旧 get() 严格语义不变；
3. 路由遇到 stale 回 `stale-hit` 头并触发后台单飞刷新。

零网络、零数据库写入。
"""
import os
import sys
import time
from pathlib import Path

SERVER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SERVER)

from services.support import quote_static_cache as Q  # noqa: E402

checks = []


def ck(desc, ok, detail=''):
    checks.append((bool(ok), desc, detail))


saved = dict(Q._ENTRIES)
orig_enabled, orig_window = Q.enabled, Q.is_static_window
Q.enabled = lambda: True
Q.is_static_window = lambda now=None: True
try:
    sym = 'sh999999'
    fresh = {'success': True, 'data': {'tag': 'fresh'}}
    stale = {'success': True, 'data': {'tag': 'stale'}}

    Q._ENTRIES.clear()
    Q._ENTRIES[sym] = {'ts': time.time(), 'valid_until': time.time() + 100,
                       'degraded': False, 'payload': fresh}
    got, is_stale = Q.get_with_stale(sym)
    ck('未过期→新值/Fasle', got is fresh and is_stale is False, str(is_stale))

    Q._ENTRIES[sym] = {'ts': time.time(), 'valid_until': time.time() - 10,
                       'degraded': True, 'payload': stale}
    got, is_stale = Q.get_with_stale(sym)
    ck('过期但在 grace 内→旧值/True', got is stale and is_stale is True, str(is_stale))
    ck('过期宽限内条目未被删', sym in Q._ENTRIES)
    ck('旧 get() 仍严格未命中', Q.get(sym) is None)

    Q._ENTRIES[sym] = {'ts': time.time(),
                       'valid_until': time.time() - Q.STALE_GRACE_SEC - 10,
                       'degraded': True, 'payload': stale}
    got, is_stale = Q.get_with_stale(sym)
    ck('超 grace→None/False', got is None and is_stale is False, str(got))
    ck('超 grace 条目被清', sym not in Q._ENTRIES)

    Q._ENTRIES[sym] = {'ts': time.time(), 'valid_until': time.time() + 100,
                       'degraded': False, 'payload': fresh}
    got, is_stale = Q.get_with_stale(sym, force=True)
    ck('force=1 绕过缓存', got is None and is_stale is False, str(got))

    stock_py = (Path(SERVER) / 'app' / 'api' / 'routers' / 'stock.py').read_text(encoding='utf-8')
    ck('路由走 get_with_stale', '_qsc.get_with_stale(sym, force=force)' in stock_py)
    ck('stale 响应头可排障', "'stale-hit' if _stale_hit else 'static-hit'" in stock_py)
    ck('stale 触发后台单飞刷新', '_schedule_quote_refresh(sym)' in stock_py)
    ck('后台刷新用 force=1 不递归', "/full?force=1" in stock_py)
finally:
    Q.enabled, Q.is_static_window = orig_enabled, orig_window
    Q._ENTRIES.clear()
    Q._ENTRIES.update(saved)

failed = [c for c in checks if not c[0]]
for ok, desc, detail in checks:
    print(f'{"PASS" if ok else "FAIL"}  {desc}{"  " + detail if (detail and not ok) else ""}')
print(f'\nPASS {len(checks) - len(failed)}/{len(checks)}')
sys.exit(1 if failed else 0)
