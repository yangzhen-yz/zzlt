# -*- coding: utf-8 -*-
"""sim_lots.py - 模拟盘分批（FIFO）批次与 T+1 可卖量（2026-12-25）

起因（用户 12-25 17:02 实拍截图「今天加仓的没法卖掉呀，怎么显示的全部卖出了」）：
太极股份 sz002368 当天 09:51 加仓 4000 股 @19.79，10:09 却被连同前一日的 4100 股
一起卖出 8100 股 @19.21 —— **当天买入当天卖出，违反 T+1**。

根因：`trade_sim._fill_buy` 的加仓分支只 UPDATE shares/cost_price，**不更新 buy_date**，
整仓 buy_date 停在首批买入日；T+1 闸门（`_check_sell` 查 buy_date == today、
`diagnose_position` 的 sellable）按整仓一个日期判 → 当日新买的批次被当成隔夜仓放行。

修法：**按批次记 T+1**。
  · 批次真相源 = `sim_orders` 已成交流水（买=开批次，卖=按先进先出扣批次）。
    12-25 全量对账：17 只票「流水还原批次」与 `sim_positions` 全部一致（0 差异），
    所以审计流水可以当唯一真相源，不必另建批次表、也不必迁移存量。
  · 当日可卖量 = 买入日 < today 的批次存量之和（买入日 == today 的批次当天不可动）。
  · 卖出按先进先出结转成本：每笔卖出用**实际被卖掉批次**的成本算已实现盈亏，
    剩余持仓的成本价按剩余批次重算（加权平均）——旧口径「卖出后不重算成本价」是失真来源。

口径边界：只改「哪一批能卖」与「盈亏按哪批成本结转」；
不碰资金口径、护栏口径（单票/单笔上限/当日亏损封顶）、去重与换票逻辑、推送文案。
对账不上时（流水与持仓表不一致）退回旧口径并打印告警，不静默改行为。
"""
from typing import Dict, List, Optional, Tuple


def _filled_rows(conn, user_id: int):
    """已成交流水（买+卖），按成交时间升序 —— FIFO 的时间基准。"""
    return conn.execute(
        "SELECT id, symbol, side, filled_price, filled_qty, filled_at, created_at "
        "FROM sim_orders WHERE user_id=? AND status='filled' "
        "ORDER BY COALESCE(filled_at, created_at), id", (user_id,)).fetchall()


def load_lots(conn, user_id: int) -> Dict[str, List[dict]]:
    """从已成交流水按先进先出还原每个 symbol 的**剩余批次**。

    批次 = {'buy_date', 'buy_time', 'qty', 'cost'}，按买入时间升序。
    """
    lots: Dict[str, List[dict]] = {}
    for r in _filled_rows(conn, user_id):
        sym = str(r['symbol'] or '').lower()
        qty = int(r['filled_qty'] or 0)
        if qty <= 0:
            continue
        price = float(r['filled_price'] or 0)
        if r['side'] == 'buy':
            t = str(r['filled_at'] or r['created_at'] or '')
            lots.setdefault(sym, []).append(
                {'buy_date': t[:10], 'buy_time': t, 'qty': qty, 'cost': price})
        elif r['side'] == 'sell':
            remain = qty
            for lot in lots.get(sym, []):
                if remain <= 0:
                    break
                if lot['qty'] <= 0:
                    continue
                take = min(lot['qty'], remain)
                lot['qty'] -= take
                remain -= take
    for sym in list(lots.keys()):
        lots[sym] = [l for l in lots[sym] if l['qty'] > 0]
    return lots


def consume_fifo(lots: List[dict], qty: int) -> Tuple[List[Tuple[dict, int]], List[dict]]:
    """按先进先出扣 qty 股：返回 (被扣批次明细 [(批次, 股数)], 剩余批次)。"""
    remain = int(qty or 0)
    consumed: List[Tuple[dict, int]] = []
    left: List[dict] = []
    for lot in lots:
        if remain <= 0:
            left.append(dict(lot))
            continue
        take = min(int(lot['qty'] or 0), remain)
        if take > 0:
            consumed.append((lot, take))
            remain -= take
            rest = dict(lot)
            rest['qty'] = int(lot['qty'] or 0) - take
            if rest['qty'] > 0:
                left.append(rest)
        else:
            left.append(dict(lot))
    return consumed, left


def position_from_lots(lots: List[dict]) -> Dict:
    """剩余批次的股数 / 加权成本 / 最早买入日。"""
    shares = sum(int(l['qty'] or 0) for l in lots)
    cost = (sum(l['qty'] * l['cost'] for l in lots) / shares) if shares else 0.0
    buy_date = min((l['buy_date'] for l in lots), default='')
    return {'shares': shares, 'cost': round(cost, 4), 'buy_date': buy_date}


def sellable_map(conn, user_id: int, today: str,
                 positions: Optional[List[dict]] = None) -> Dict[str, int]:
    """当日可卖量：买入日 < today 的批次存量之和。

    对账基准取**库里的 `sim_positions`**，不取调用方传进来的 positions 快照 ——
    execute_sim 里同批成交后内存快照可能还没更新，拿它对账会误判"对不上"、
    白白退回旧口径（T+1 保护失效）。对不上（老数据/人工改库）时**退回旧口径**
    并打印告警 —— 不因为审计流水不完整就悄悄改变可卖行为。
    """
    lots = load_lots(conn, user_id)
    out: Dict[str, int] = {}
    for sym, ls in lots.items():
        out[sym] = sum(int(l['qty'] or 0) for l in ls if l['buy_date'] < today)
    for row in conn.execute('SELECT symbol, shares, buy_date FROM sim_positions '
                             'WHERE user_id=?', (user_id,)).fetchall():
        sym = str(row['symbol'] or '').lower()
        shares = int(row['shares'] or 0)
        bd = str(row['buy_date'] or '')[:10]
        derived = sum(int(l['qty'] or 0) for l in lots.get(sym, []))
        if derived != shares:
            print(f'[模拟盘批次] {sym} 流水还原 {derived} 股 != 持仓表 {shares} 股，'
                  f'当日可卖量退回旧口径（buy_date={bd}）')
            out[sym] = 0 if bd == today else shares
        else:
            out.setdefault(sym, 0)
    return out
