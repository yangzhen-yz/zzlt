"""模拟盘审计日志「盈亏金额」自测（2026-12-22）。

守四件事：
  1. _fill_sell 成交时把成本价与已实现盈亏写进 sim_orders（新卖单）；
  2. backfill_order_pnl 能按成交顺序用加权平均成本回填历史卖单，且可重复调用不重复算；
  3. sim_orders 表有 cost_price / realized_pnl 两列；
  4. 前端审计日志有「盈亏金额」列并消费 realized_pnl。

跑法：server 目录下 python scripts/sim_audit_pnl_selftest.py
"""
import asyncio
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.portfolio import trade_sim as T

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PASS, FAIL = [], []


def ck(cond, msg, detail=''):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}" + (f' — {detail}' if detail else ''))


def _mem_db():
    src_uri = Path(ROOT, 'server', 'gupiao.db').as_uri() + '?mode=ro'
    real = sqlite3.connect(src_uri, uri=True)
    mem = sqlite3.connect(':memory:')
    mem.row_factory = sqlite3.Row
    real.backup(mem)
    real.close()
    mem.execute('DELETE FROM sim_positions WHERE user_id=2')
    mem.execute('DELETE FROM sim_orders WHERE user_id=2')
    mem.execute('UPDATE sim_accounts SET cash=1000000 WHERE user_id=2')
    mem.commit()

    class Proxy:
        def __init__(self, conn):
            self._c = conn

        def __getattr__(self, name):
            return getattr(self._c, name)

        def close(self):
            pass

    return mem, Proxy(mem)


async def main():
    print('=== 1. 表结构与新卖单落库 ===')
    mem, proxy = _mem_db()
    cols = {r[1] for r in mem.execute('PRAGMA table_info(sim_orders)').fetchall()}
    ck({'cost_price', 'realized_pnl'} <= cols, 'sim_orders 含 cost_price / realized_pnl 两列')

    mem.execute(
        "INSERT INTO sim_positions (user_id, symbol, name, shares, cost_price, buy_date) "
        "VALUES (2, 'sz002368', '太极股份', 5600, 13.53, '2026-12-18')")
    cur = mem.execute(
        "INSERT INTO sim_orders (user_id, symbol, name, side, proposed_price, proposed_qty, "
        "source, status, reason) VALUES (2, 'sz002368', '太极股份', 'sell', 17.03, 5600, "
        "'diagnosis', 'pending', '诊断动作：止盈落袋（测试）')")
    oid = cur.lastrowid
    mem.commit()
    real_conn = T.get_db_conn
    T.get_db_conn = lambda *a, **k: proxy
    try:
        T._fill_sell(2, {'id': oid, 'symbol': 'sz002368', 'name': '太极股份',
                         'proposed_qty': 5600}, 17.03)
    finally:
        T.get_db_conn = real_conn
    row = mem.execute('SELECT status, cost_price, realized_pnl FROM sim_orders WHERE id=?', (oid,)).fetchone()
    ck(row[0] == 'filled', '卖单状态变 filled')
    ck(abs(row[1] - 13.53) < 1e-9, '落库成本价 13.53', str(row[1]))
    ck(abs(row[2] - 19600.0) < 1e-6, '落库盈亏金额 +19,600', str(row[2]))
    ck(mem.execute("SELECT COUNT(*) FROM sim_positions WHERE user_id=2").fetchone()[0] == 0,
       '清仓后持仓已移除')

    print('\n=== 2. 历史回填（加权平均成本 + 部分卖出 + 幂等）===')
    mem.execute('DELETE FROM sim_orders WHERE user_id=2')
    # 买 4000@18.76 + 买 4200@17.77 → 均价 18.252927；卖 8200@18.98 → 盈亏 5962
    fixtures = [
        ('buy', 18.76, 4000, '2026-12-18 10:18:09', None),
        ('buy', 17.77, 4200, '2026-12-21 09:05:28', None),
        ('sell', 18.98, 8200, '2026-12-22 11:36:07', None),
        # 再买 100@10、卖 50@11（部分卖出）→ 成本 10，盈亏 50
        ('buy', 10.0, 100, '2026-12-20 10:00:00', None),
        ('sell', 11.0, 50, '2026-12-21 10:00:00', None),
        # 再来一个已带 realized_pnl 的卖单，回填不得覆盖
        ('sell', 12.0, 50, '2026-12-22 10:00:00', 99.0),
    ]
    for side, px, qty, ts, pnl in fixtures:
        mem.execute(
            "INSERT INTO sim_orders (user_id, symbol, name, side, proposed_price, proposed_qty, "
            "filled_price, filled_qty, source, status, created_at, filled_at, realized_pnl) "
            "VALUES (2, ?, '测试', ?, ?, ?, ?, ?, 'diagnosis', 'filled', ?, ?, ?)",
            ('sz000700' if side == 'buy' and px > 15 or side == 'sell' and px > 15 else 'sz000001',
             side, px, qty, px, qty, ts, ts, pnl))
    mem.commit()
    n = T.backfill_order_pnl(mem, 2)
    ck(n == 2, '回填 2 条 NULL 卖单（已带值的 1 条不计）', f'n={n}')
    r1 = mem.execute("SELECT cost_price, realized_pnl FROM sim_orders WHERE symbol='sz000700' AND side='sell'").fetchone()
    ck(abs(r1[0] - 18.2529) < 1e-4 and abs(r1[1] - 5962.0) < 1e-6,
       '加权均价回填：模塑科技 +5,962', f'{r1}')
    r2 = mem.execute("SELECT cost_price, realized_pnl FROM sim_orders WHERE symbol='sz000001' AND side='sell' AND realized_pnl != 99 ORDER BY id").fetchone()
    ck(abs(r2[0] - 10.0) < 1e-9 and abs(r2[1] - 50.0) < 1e-6, '部分卖出按持仓成本算：+50', f'{r2}')
    kept = mem.execute("SELECT realized_pnl FROM sim_orders WHERE symbol='sz000001' AND realized_pnl = 99").fetchone()
    ck(kept is not None, '已存在的 realized_pnl 不被覆盖')
    n2 = T.backfill_order_pnl(mem, 2)
    ck(n2 == 0, '重复调用不再更新（幂等）', f'n2={n2}')
    mem.close()

    print('\n=== 3. 前端与接线守卫 ===')
    vue = open(os.path.join(ROOT, 'client-vue', 'src', 'components', 'tabs', 'TabSimTrade.vue'),
               encoding='utf-8').read()
    ck('<th>盈亏金额</th>' in vue, '审计日志表头新增「盈亏金额」列')
    ck('o.realized_pnl != null' in vue and 'fmtNum(o.realized_pnl)' in vue,
       '单元格消费 realized_pnl 并格式化')
    src = open(os.path.join(ROOT, 'server', 'services', 'portfolio', 'trade_sim.py'),
               encoding='utf-8').read()
    ck("realized_pnl=?" in src and 'backfill_order_pnl' in src, '后端成交落库 + 历史回填接线')
    sch = open(os.path.join(ROOT, 'server', 'db', 'dal', 'schema.py'), encoding='utf-8').read()
    ck('realized_pnl REAL' in sch and '_migrate_sim_order_cols' in sch, 'schema DDL 与迁移函数到位')

    print(f'\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败')
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
