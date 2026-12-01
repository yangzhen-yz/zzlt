# -*- coding: utf-8 -*-
"""指数本地表消费方切换守卫（2026-12-01）。

守三件事：
1. `index_daily.get_kline_tencent_format` 返回与 get_kline_data 同构的升序行；
2. 本地落后于 as_of 时返回空列表（调用方据此回退外部现拉），绝不拿旧 bar 冒充；
3. 趋势 MA20 与策略次日补验两处确实改读本地且在缺行时回退。

用临时库（dbmod.use_db_path），不碰生产库、不打网络。
"""
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import db.database as dbmod  # noqa: E402
from services.data import index_daily as ID  # noqa: E402
from services.strategy import strategy as S  # noqa: E402
from services.strategy import trend as T  # noqa: E402

checks = []


def ck(desc, ok, detail=''):
    checks.append((bool(ok), desc, detail))


orig_path = dbmod.current_db_path()
tmp = os.path.join(tempfile.mkdtemp(prefix='index_daily_selftest_'), 'test.db')
dbmod.use_db_path(tmp)
orig_get_kline = S.get_kline_data
try:
    ID.ensure_table()
    conn = sqlite3.connect(tmp)
    conn.executemany(
        'INSERT INTO index_daily (symbol,date,open,high,low,close,volume) '
        'VALUES (?,?,?,?,?,?,?)',
        [('sh000001', '2026-11-27', 100, 101, 99, 100.5, 1000),
         ('sh000001', '2026-11-28', 101, 102, 100, 101.5, 1100),
         ('sh000001', '2026-11-30', 102, 103, 101, 103.0, 1200)])
    conn.commit()
    conn.close()

    rows = ID.get_kline_tencent_format('sh000001', 700, as_of='2026-11-30')
    ck('本地行同构且升序', len(rows) == 3 and rows[0][0] == '2026-11-27'
       and rows[-1][0] == '2026-11-30', str(rows[:1]))
    ck('收盘在第3位', rows[-1][2] == 103.0, str(rows[-1]))
    ck('缺当日 bar → 返回空（触发回退）',
       ID.get_kline_tencent_format('sh000001', 700, as_of='2026-12-01') == [])
    ck('空表/无此指数 → 空列表',
       ID.get_kline_tencent_format('sz999999', 700, as_of='2026-11-30') == [])

    # 策略次日补验：本地够用时不许打外部；本地缺预测日时必须回退。
    S.get_kline_data = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError('本地已覆盖，不应回退外部'))
    r = __import__('asyncio').run(
        S._get_next_day_change_from_kline('sh000001', '2026-11-27'))
    ck('大盘次日补验命中本地', r is not None and abs(r - (101.5 / 100.5 - 1) * 100) < 0.01,
       str(r))

    called = []
    async def fake_external(sym):
        called.append(sym)
        return [['2026-12-01', 0, 100.0, 0, 0, 0],
                ['2026-12-02', 0, 101.0, 0, 0, 0]]
    S.get_kline_data = fake_external
    r2 = __import__('asyncio').run(
        S._get_next_day_change_from_kline('sh000001', '2026-12-01'))
    ck('本地缺预测日时回退外部', called == ['sh000001'] and r2 is not None,
       str((called, r2)))

    # 源码接线：两处确实走本地+回退，实时现价类四处仍不切。
    trend_py = open(os.path.join(ROOT, 'services', 'strategy', 'trend.py'),
                    encoding='utf-8').read()
    strategy_py = open(os.path.join(ROOT, 'services', 'strategy', 'strategy.py'),
                       encoding='utf-8').read()
    ck('趋势 MA20 读本地指数', 'get_kline_tencent_format(\'sh000001\', 700' in trend_py)
    ck('趋势缺本地时回退外部', "if not idx_kline:\n                idx_kline = await get_kline_data('sh000001')" in trend_py)
    ck('策略大盘补验读本地指数', "str(symbol).lower() == 'sh000001'" in strategy_py)
    ck('实时涨跌幅仍走现价源', "fetch_stock_data('sh000001')" in trend_py)
finally:
    S.get_kline_data = orig_get_kline
    dbmod.use_db_path(orig_path)

failed = [c for c in checks if not c[0]]
for ok, desc, detail in checks:
    print(f'{"PASS" if ok else "FAIL"}  {desc}{"  " + detail if (detail and not ok) else ""}')
print(f'\nPASS {len(checks) - len(failed)}/{len(checks)}')
sys.exit(1 if failed else 0)
