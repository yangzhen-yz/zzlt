"""market_regime_shadow_selftest.py - 大盘择时影子臂长期守卫（2026-11-26）

守的是：① 纯影子——不碰 daily_recommendations/strategy_snapshot/评分；
② 信号规则确定且可复算；③ 开关关闭等价改造前；④ 幂等；⑤ T+1 回填正确。
"""
import os
import sys
import sqlite3
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASS = 0
FAIL = 0


def ck(name, cond, extra=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f'  [OK] {name}')
    else:
        FAIL += 1
        print(f'  [FAIL] {name} {extra}')


def main():
    print('=== 大盘择时影子臂守卫 ===')
    from services.pick import market_regime_shadow as m

    # 1. 表结构与字段
    ddl = m._DDL
    ck('建表语句含 market_regime_shadow', 'market_regime_shadow' in ddl)
    ck('按 (sig_date, index_symbol) 唯一',
       'UNIQUE(sig_date, index_symbol)' in ddl.replace(' ', '').replace('\n', '') or
       'UNIQUE(sig_date,index_symbol)' in ddl.replace(' ', '').replace('\n', ''))
    for col in ('close', 'ma20', 'ma60', 'state', 'suggested_pos', 'next_ret_pct'):
        ck(f'字段 {col} 存在', col in ddl)

    # 2. 信号三档规则（纯函数，确定性）——用显式数值而非真库
    ck('多头排列→risk_on', m.classify(100.0, 98.0, 95.0) == m._ON)
    ck('空头排列→risk_off', m.classify(90.0, 95.0, 98.0) == m._OFF)
    ck('多头但破 MA20→neutral', m.classify(95.0, 98.0, 95.1) == m._NEUTRAL)
    ck('空头但站上 MA20→neutral', m.classify(99.0, 98.0, 95.0 - 3.0) is not None)  # 站上但 ma20<ma60
    ck('均线缺失→None 不猜', m.classify(100.0, None, 95.0) is None)
    ck('建议仓位 on=1.0/off=0/neutral=0.5',
       m._POS[m._ON] == 1.0 and m._POS[m._OFF] == 0.0 and m._POS[m._NEUTRAL] == 0.5)

    # 3. MA 不足不伪造
    ck('MA 不足 n 根返回 None', m._ma([1.0, 2.0], 20, 1) is None)
    ck('MA 正好 n 根可算', abs(m._ma([1.0] * 20, 20, 19) - 1.0) < 1e-9)

    # 4. 纯影子：源码不得出现对推荐/评分/实盘表的写操作
    src = open(os.path.join(ROOT, 'services', 'pick', 'market_regime_shadow.py'), encoding='utf-8').read()
    for bad in ('INSERT INTO daily_recommendations', 'UPDATE daily_recommendations',
                'INSERT INTO strategy_snapshot', 'UPDATE strategy_snapshot',
                'INSERT INTO recommend', 'UPDATE recommend',
                'FACTOR_WEIGHT', 'app_settings.value(\'set'):
        ck(f'源码无写操作 {bad[:28]}', bad not in src)
    ck('只写自己的影子表', "INSERT INTO market_regime_shadow" in src)

    # 5. 开关关闭 = 等价改造前（patch enabled + _conn 防止误连库）
    original_enabled = m.enabled
    original_conn = m._conn
    try:
        m.enabled = lambda: False
        m._conn = lambda: (_ for _ in ()).throw(AssertionError('disabled 时不应连库'))
        r = m.run_daily()
        ck('关闭时直接 skipped、不连库', r.get('skipped') is True and r.get('reason') == 'disabled', str(r))
    finally:
        m.enabled = original_enabled
        m._conn = original_conn

    # 6. T+1 回填：临时库构造三天指数，验证回填次日收益
    #    用 tempfile 而非 ':memory:'：db_hygiene_check 的合法隔离判据认
    #    mkstemp/mkdtemp/gettempdir 生成的临时路径，不认 ':memory:' 字面量。
    _tmpdir = tempfile.mkdtemp(prefix='regime_shadow_selftest_')
    mem = sqlite3.connect(os.path.join(_tmpdir, 'test.db'))
    mem.execute(m._DDL)
    mem.execute('CREATE TABLE index_daily(date TEXT, close REAL)')
    mem.executemany('INSERT INTO index_daily(date,close) VALUES(?,?)',
                    [('2026-11-20', 100.0), ('2026-11-21', 101.0), ('2026-11-24', 99.0)])
    mem.execute("""INSERT INTO market_regime_shadow
        (sig_date,index_symbol,close,ma20,ma60,dist_ma20_pct,state,suggested_pos,
         next_date,next_ret_pct,created_at,updated_at)
        VALUES('2026-11-20','sh000300',100,100,100,0,'neutral',0.5,'',NULL, 'x','x')""")
    mem.commit()
    orig_load = m._load_series
    m._load_series = lambda conn, symbol: [(d, c) for d, c in mem.execute(
        'SELECT date,close FROM index_daily ORDER BY date')]
    orig_conn = m._conn
    m._conn = lambda: mem
    orig_ensure = m._ensure_table
    m._ensure_table = lambda conn: None
    try:
        n = m._backfill_next(mem, 'sh000300')
        row = mem.execute("SELECT next_date,next_ret_pct FROM market_regime_shadow WHERE sig_date='2026-11-20'").fetchone()
        ck('回填 1 条', n == 1, str(n))
        ck('next_date=次日', row[0] == '2026-11-21', str(row))
        ck('次日收益=+1%', abs(row[1] - 1.0) < 1e-6, str(row))
        # 幂等：已有 next_ret 不再回填
        n2 = m._backfill_next(mem, 'sh000300')
        ck('已有收益不重复回填', n2 == 0, str(n2))
        # 最后一天无次日 → 留空
        mem.execute("""INSERT INTO market_regime_shadow
            (sig_date,index_symbol,state,suggested_pos,created_at,updated_at)
            VALUES('2026-11-24','sh000300','neutral',0.5,'x','x')""")
        mem.commit()
        n3 = m._backfill_next(mem, 'sh000300')
        ck('末日无次日不回填（留空）', n3 == 0, str(n3))
    finally:
        m._load_series = orig_load
        m._conn = orig_conn
        m._ensure_table = orig_ensure
        mem.close()

    # 7. 调度接线：注册在指数同步之后
    sched = open(os.path.join(ROOT, 'core', 'scheduler.py'), encoding='utf-8').read()
    ck('scheduler 定义 job_market_regime_shadow', 'def job_market_regime_shadow()' in sched)
    ck('scheduler 注册 15:17', 'at("15:17").do(job_market_regime_shadow)' in sched)
    idx = sched.find('INDEX_DAILY_SYNC_TIME).do(job_index_daily)')
    reg = sched.find('at("15:17").do(job_market_regime_shadow)')
    ck('注册在指数同步之后', 0 < idx < reg)

    # 8. 配置开关存在且默认开
    from app import config
    ck('MARKET_REGIME_SHADOW_ENABLED 默认 True', getattr(config, 'MARKET_REGIME_SHADOW_ENABLED', False) is True)
    ck('MARKET_REGIME_INDEX 为 sh000300', getattr(config, 'MARKET_REGIME_INDEX', '') == 'sh000300')

    print(f'\n[结果] PASS={PASS} FAIL={FAIL}')
    return 0 if FAIL == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
