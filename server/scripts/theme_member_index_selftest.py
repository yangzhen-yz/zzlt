"""theme_member_index_selftest.py - theme_member_daily 索引守卫（2026-12-14，响应速度 P0）

守的不变量：**hot_chains 的两条查询不许再全表扫描**。

背景（12-14 实测）：这张表是主库最大表（16.7 万行，每天按「主题×成分股」增长），
原有索引前导列都是 `theme`，而 `services/ops/hot_chains.py` 有两条查询只按 date / symbol
过滤，实测走 `SCAN theme_member_daily`（126.0 ms / 45.5 ms）。补两条索引后
（`(date,symbol)` + `(symbol,date)`）三条查询全部变成 SEARCH：0.3 ms / 0.1 ms / 0.2 ms。
**只加 `(date,symbol)` 不够**——实测它会让第二条查询从 45.5 ms 退化到 88.0 ms
（规划器拿它当覆盖扫描），所以两条必须同时在。

为什么值得长期守：这张表每天在长，索引一旦被谁重建时漏掉，页面会悄悄从亚毫秒退回百毫秒，
而日志里什么都不会有——这跟"因子权重停摆 40 天"是同一类静默事故。

真库**只读**打开（mode=ro），不改一个字节。
"""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app.config import SQLITE_DB_PATH                      # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}")


# ========== [1] schema.py 里两条索引都在（重启后能复现） ==========
print('[1] schema.py 建表语句里两条索引都在')
_schema = open(os.path.join(os.path.dirname(__file__), '..', 'db', 'dal', 'schema.py'),
               encoding='utf-8').read()
ck('idx_theme_member_date_sym' in _schema and 'ON theme_member_daily (date, symbol)' in _schema,
   'schema.py 含 idx_theme_member_date_sym (date, symbol)')
ck('idx_theme_member_sym_date' in _schema and 'ON theme_member_daily (symbol, date)' in _schema,
   'schema.py 含 idx_theme_member_sym_date (symbol, date)')
ck('idx_theme_member_daily' in _schema, '原有 (theme, date) 索引没被误删')

# ========== [2] 真库里索引真的在 ==========
print('[2] 真库索引清单')
con = sqlite3.connect(f'file:{SQLITE_DB_PATH}?mode=ro', uri=True)
try:
    names = {r[1] for r in con.execute('PRAGMA index_list(theme_member_daily)')}
    ck('idx_theme_member_date_sym' in names and 'idx_theme_member_sym_date' in names,
       f'两条索引都在真库里，实得 {sorted(names)}')
    n = con.execute('SELECT COUNT(*) FROM theme_member_daily').fetchone()[0]
    print(f'       （表当前 {n} 行）')

    # ========== [3] 三条查询计划必须是 SEARCH，不许 SCAN ==========
    print('[3] 查询计划守卫：必须 SEARCH，不许 SCAN')
    syms = ['sh600000', 'sz000001', 'sh600519', 'sz300750',
            'sh601318', 'sz002594', 'sh600036', 'sz000858']
    pref = [s[-6:] for s in syms]
    ph = ','.join('?' * len(pref))
    cases = [
        ('hot_chains 按 date + symbol IN',
         f'SELECT symbol, MAX(amount) FROM theme_member_daily WHERE date=? AND symbol IN ({ph}) '
         f'GROUP BY symbol', ['2026-12-11'] + pref),
        ('hot_chains 按 symbol IN 取 MAX(date)',
         f'SELECT symbol, MAX(date), COUNT(1) FROM theme_member_daily WHERE symbol IN ({ph}) '
         f'GROUP BY symbol', pref),
        ('market 按 theme + date>=（原有路径）',
         'SELECT * FROM theme_member_daily WHERE theme=? AND date>=? ORDER BY symbol, date',
         ['人工智能', '2026-12-01']),
    ]
    for label, q, args in cases:
        plan = con.execute('EXPLAIN QUERY PLAN ' + q, args).fetchall()[0][3]
        ck('SEARCH' in plan and 'SCAN' not in plan, f'{label} → {plan[:80]}')

    # ========== [4] 库完好 ==========
    print('[4] 真库完整性')
    ck(con.execute('PRAGMA integrity_check').fetchone()[0] == 'ok', 'integrity_check = ok')
finally:
    con.close()

print(f'\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败')
if FAIL:
    for m in FAIL:
        print(f'  [XX] {m}')
    sys.exit(1)
print('全部通过')
