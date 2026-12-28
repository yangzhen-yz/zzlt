"""模拟盘分批（FIFO）T+1 自测（2026-12-25）。

起因（用户 12-25 17:02 实拍）：太极股份 sz002368 当天 09:51 加仓 4000 股 @19.79，
10:09 连同隔夜 4100 股一起卖出 8100 股 @19.21 —— **当天买入当天卖出，违反 T+1**。

守五件事：
  1. 批次还原：已成交流水按先进先出还原出的批次 == sim_positions（真库只读全量对账）；
  2. 当日可卖量：加仓当天，可卖量只算**隔夜批次**，当日新买的那批当天不可动；
  3. T+1 闸门：_check_sell 对"含当日批次"的卖出量一律拒（错误串以 'T+1' 开头）；
  4. FIFO 结转：卖出按实际批次成本算已实现盈亏，剩余持仓成本按剩余批次重算；
  5. 对账不上时退回旧口径（不改既有行为），且打印告警。

跑法：server 目录下 python scripts/sim_t1_lots_selftest.py
"""
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.portfolio import sim_lots
from services.portfolio import trade_sim as T

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PASS, FAIL = [], []


def ck(cond, msg, detail=''):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}" + (f' — {detail}' if detail else ''))


def _mem_db():
    """真库快照 → 内存副本（清掉 user 2 的模拟盘数据），并把 trade_sim 的连接指向它。"""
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


def main():
    print('=== 1. 纯函数：先进先出扣批次 ===')
    lots = [{'buy_date': '2026-12-24', 'buy_time': '2026-12-24 14:11:39',
             'qty': 4100, 'cost': 19.28},
            {'buy_date': '2026-12-25', 'buy_time': '2026-12-25 09:51:01',
             'qty': 4000, 'cost': 19.79}]
    consumed, left = sim_lots.consume_fifo([dict(l) for l in lots], 4100)
    ck(len(consumed) == 1 and consumed[0][1] == 4100, '扣 4100 只碰第一批')
    ck(consumed[0][0]['cost'] == 19.28, '第一批成本 19.28')
    ck(len(left) == 1 and left[0]['qty'] == 4000 and left[0]['buy_date'] == '2026-12-25',
       '第二批 4000 只原封不动')
    st = sim_lots.position_from_lots(left)
    ck(st['shares'] == 4000 and abs(st['cost'] - 19.79) < 1e-9 and st['buy_date'] == '2026-12-25',
       '剩余批次 → 4000 股 / 成本 19.79 / 买入日 12-25', str(st))
    consumed2, left2 = sim_lots.consume_fifo([dict(l) for l in lots], 8100)
    ck(len(consumed2) == 2 and left2 == [], '扣 8100 只清空两批')
    ck(abs(sum((19.21 - l['cost']) * t for l, t in consumed2) - (-2607.0)) < 1e-6,
       '8100 股按批次结转的真实盈亏 -2607（加权成本口径是 -2592）')

    print('=== 2. 真库只读对账：流水还原批次 == sim_positions ===')
    db = Path(ROOT, 'server', 'gupiao.db')
    con = sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    bad = []
    for uid in (2, 3):
        lots_map = sim_lots.load_lots(con, uid)
        pos = con.execute('SELECT symbol, shares FROM sim_positions WHERE user_id=?', (uid,)).fetchall()
        for p in pos:
            derived = sum(int(l['qty']) for l in lots_map.get(p['symbol'].lower(), []))
            if derived != int(p['shares']):
                bad.append((uid, p['symbol'], derived, p['shares']))
    ck(not bad, '全部持仓「流水还原批次」与 sim_positions 一致（0 差异）', str(bad))
    con.close()

    print('=== 3. 12-25 实拍场景复现（内存库副本）===')
    mem, proxy = _mem_db()
    real_get = T.get_db_conn
    T.get_db_conn = lambda *a, **k: proxy
    try:
        today = '2026-12-25'
        mem.execute("INSERT INTO sim_orders (user_id,symbol,name,side,proposed_price,proposed_qty,"
                    "filled_price,filled_qty,source,status,reason,created_at,filled_at) "
                    "VALUES (2,'sz002368','太极股份','buy',19.28,4100,19.28,4100,'recommend','filled',"
                    "'智能推荐','2026-12-24 14:11:39','2026-12-24 14:11:39')")
        mem.execute("INSERT INTO sim_orders (user_id,symbol,name,side,proposed_price,proposed_qty,"
                    "filled_price,filled_qty,source,status,reason,created_at,filled_at) "
                    "VALUES (2,'sz002368','太极股份','buy',19.79,4000,19.79,4000,'recommend','filled',"
                    "'智能推荐','2026-12-25 09:51:01','2026-12-25 09:51:01')")
        mem.execute("INSERT INTO sim_positions (user_id,symbol,name,shares,cost_price,buy_date) "
                    "VALUES (2,'sz002368','太极股份',8100,19.53,'2026-12-24')")
        mem.commit()

        sm = T._sellable_map(2, today, [{'symbol': 'sz002368', 'shares': 8100, 'buy_date': '2026-12-24'}])
        ck(sm.get('sz002368') == 4100,
           '加仓当天可卖量 = 4100（只有 12-24 那批；12-25 买的 4000 不可动）', str(sm))

        positions = [{'symbol': 'sz002368', 'name': '太极股份', 'shares': 8100,
                      'cost_price': 19.53, 'buy_date': '2026-12-24'}]
        err = T._check_sell(2, 'sz002368', 8100, 19.21, positions, today, sm)
        ck(bool(err) and err.startswith('T+1'), '卖出 8100 股被 T+1 拦下', str(err))
        err2 = T._check_sell(2, 'sz002368', 4100, 19.21, positions, today, sm)
        ck(err2 is None, '卖出 4100 股（隔夜批次）放行', str(err2))

        print('--- 4. FIFO 结转 + 剩余持仓成本重算 ---')
        # 真实流程：先落一张 pending 卖单行，_fill_sell 再把它置为 filled
        mem.execute("INSERT INTO sim_orders (user_id,symbol,name,side,proposed_price,proposed_qty,"
                    "source,status,reason,created_at) "
                    "VALUES (2,'sz002368','太极股份','sell',19.21,4100,'diagnosis','pending',"
                    "'测试','2026-12-25 10:09:45')")
        mem.commit()
        _oid = mem.execute("SELECT last_insert_rowid() AS i").fetchone()['i']
        o = {'id': _oid, 'symbol': 'sz002368', 'name': '太极股份', 'proposed_qty': 4100,
             'reason': '测试'}
        res = T._fill_sell(2, o, 19.21)
        ck(res.get('cost') is not None and abs(res['cost'] - 19.28) < 1e-6,
           '本笔结转成本 = 19.28（卖的是 12-24 那批，不是加权 19.53）', str(res.get('cost')))
        ck(res.get('realized') is not None and abs(res['realized'] - (-287.0)) < 1e-6,
           '已实现盈亏 = (19.21-19.28)×4100 = -287', str(res.get('realized')))
        row = mem.execute("SELECT shares,cost_price,buy_date FROM sim_positions "
                          "WHERE user_id=2 AND symbol='sz002368'").fetchone()
        ck(row is not None and int(row['shares']) == 4000, '剩余持仓 4000 股',
           str(tuple(row)) if row else None)
        ck(row is not None and abs(float(row['cost_price']) - 19.79) < 1e-6,
           '剩余成本价重算为 19.79（旧口径会一直停在 19.53）',
           str(tuple(row)) if row else None)
        ck(row is not None and str(row['buy_date']) == '2026-12-25',
           '剩余持仓买入日 = 12-25', str(tuple(row)) if row else None)
        sm2 = T._sellable_map(2, today, [{'symbol': 'sz002368', 'shares': 4000,
                                          'buy_date': '2026-12-25'}])
        ck(sm2.get('sz002368') == 0, '剩余 4000 股当日可卖量 = 0（T+1）', str(sm2))
        err3 = T._check_sell(2, 'sz002368', 4000, 19.21,
                             [{'symbol': 'sz002368', 'shares': 4000, 'cost_price': 19.79,
                               'buy_date': '2026-12-25'}], today, sm2)
        ck(bool(err3) and err3.startswith('T+1'), '再卖 4000 股被 T+1 拦下', str(err3))
        ordrow = mem.execute("SELECT filled_qty,cost_price,realized_pnl FROM sim_orders "
                               "WHERE id=?", (_oid,)).fetchone()
        ck(ordrow is not None and abs(float(ordrow['realized_pnl']) - (-287.0)) < 1e-6,
           '审计行落库盈亏 -287', str(tuple(ordrow) if ordrow else None))

        print('--- 5. 对账不上时退回旧口径 ---')
        mem.execute("DELETE FROM sim_orders WHERE user_id=2")
        mem.execute("INSERT INTO sim_positions (user_id,symbol,name,shares,cost_price,buy_date) "
                    "VALUES (2,'sh600000','测试股',1000,10.0,'2026-12-20')")
        mem.commit()
        sm3 = T._sellable_map(2, today, [{'symbol': 'sh600000', 'shares': 1000,
                                           'buy_date': '2026-12-20'}])
        ck(sm3.get('sh600000') == 1000, '流水缺失时退回旧口径（仍可卖，不静默锁死）', str(sm3))
    finally:
        T.get_db_conn = real_get

    print()
    print(f'通过 {len(PASS)} / 失败 {len(FAIL)}')
    if FAIL:
        for f in FAIL:
            print('  FAIL:', f)
        sys.exit(1)


if __name__ == '__main__':
    main()
