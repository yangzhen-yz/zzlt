"""trade_sim.py - 模拟交易引擎（2026-10-12 新增）

定位：**纯模拟盘，绝不连接任何真实券商、绝不产生真金白银下单**。
目的：把系统已有的「信号」(智能推荐 / 收评明日买入计划 / 持仓诊断动作 / 筛选趋势选中)
     转化为可执行的「建议订单」，在隔离的模拟账户里撮合成交，验证策略闭环。
注：模拟账户最多持有 SIM_MAX_HOLD 只股票（用户规则）；智能推荐源按系统预期收益由高到低优先买入。

设计要点：
  - 每个 app 用户一个独立模拟账户 (sim_accounts)，与真实持仓/券商完全隔离。
  - 护栏用稳妥默认值（详见下方常量）：单票≤20% / 单笔≤10%总资金 /
    当日亏损≤3%封顶 / 价格偏离>5%拒单 / T+1（当日买入不可当日卖出）。
  - 所有动作留审计日志 (sim_orders)，status ∈ pending/filled/rejected。
  - 不下真单：execute_sim 只是在模拟账户里记账，不调用任何券商接口。
"""
import asyncio
import json
import sqlite3
from datetime import datetime, date
from typing import Dict, List, Optional, Union

from db.database import get_db_conn, load_daily_recommendations
from services.data.stock import fetch_with_retry, parse_tencent_batch_data
from services.portfolio.position import diagnose_position
from services.portfolio import sim_lots
from services.support.quiet import swallow as _quiet_swallow

# ========== 护栏常量（稳妥默认，可调） ==========
SIM_START_CASH = 1_000_000.0     # 模拟账户初始资金
MAX_POSITION_PCT = 0.20         # 单票 ≤20% 组合市值
MAX_ORDER_PCT = 0.10            # 单笔 ≤10% 当前总资产（不是初始本金，也不是当日开盘值）
DAILY_LOSS_CAP = 0.03           # 当日亏损 ≤3% 当日开盘总资产 → 暂停新买
PRICE_DEVIATION = 0.05          # 成交价相对建议价偏离 >5% → 拒单
LOT = 100                       # A股一手=100股
SIM_MAX_HOLD = 3                # 模拟账户最多持有股票只数（2026-10-13 用户规则：最多持有3支票）
RECOMMEND_BUY_TOLERANCE = 0.03 # 智能推荐买入容差：实时价≤买入参考价×(1+此值) 才触发（回踩到买点附近才买，不追高）


def _today() -> str:
    return date.today().isoformat()


# ---------- 基础读写 ----------
_ORDER_COLS_ENSURED = False


def _ensure_order_cols(conn) -> None:
    """sim_orders 补 cost_price / realized_pnl 两列（2026-12-22 审计日志盈亏金额）。

    生产库已在 schema.init_db 里迁移；这里兜底老库/内存副本，进程内只查一次 PRAGMA。
    """
    global _ORDER_COLS_ENSURED
    if _ORDER_COLS_ENSURED:
        return
    try:
        cols = {r[1] for r in conn.execute('PRAGMA table_info(sim_orders)').fetchall()}
        if cols:
            changed = False
            for name in ('cost_price', 'realized_pnl'):
                if name not in cols:
                    conn.execute(f'ALTER TABLE sim_orders ADD COLUMN {name} REAL')
                    changed = True
            if changed:
                conn.commit()
        _ORDER_COLS_ENSURED = True
    except Exception as e:
        print(f'[模拟盘] sim_orders 盈亏列检查失败（忽略）: {type(e).__name__}: {e}')


def _ensure_sim_account(user_id: int) -> None:
    """确保每个用户有模拟账户行；并做每日基准重置（日亏封顶用）"""
    conn = get_db_conn(wait_for_lock=True)
    _ensure_order_cols(conn)
    cur = conn.cursor()
    cur.execute('SELECT cash, day_start_value, day_start_date FROM sim_accounts WHERE user_id=?', (user_id,))
    row = cur.fetchone()
    today = _today()
    if not row:
        cur.execute('INSERT INTO sim_accounts (user_id, cash, day_start_value, day_start_date) VALUES (?,?,?,?)',
                    (user_id, SIM_START_CASH, SIM_START_CASH, today))
        conn.commit()
        conn.close()
        return
    cash, day_start_value, day_start_date = row
    # 跨日：把「当日基准」刷新为今天开盘时的账户总值（现金+持仓市值近似用现金+成本，
    # 这里用现金+持仓成本作为保守基准；精确市值在 get_sim_state 里用实时价算）
    if day_start_date != today:
        # 持仓市值用成本估算做日初基准（避免依赖行情）
        positions = cur.execute(
            'SELECT shares, cost_price FROM sim_positions WHERE user_id=?', (user_id,)).fetchall()
        cost_value = sum((p[0] or 0) * (p[1] or 0) for p in positions)
        new_start = cash + cost_value
        cur.execute('UPDATE sim_accounts SET day_start_value=?, day_start_date=? WHERE user_id=?',
                    (new_start, today, user_id))
        conn.commit()
    conn.close()


def _load_positions(user_id: int) -> List[Dict]:
    conn = get_db_conn()
    rows = conn.execute(
        'SELECT symbol, name, shares, cost_price, buy_date FROM sim_positions WHERE user_id=?',
        (user_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def backfill_order_pnl(conn, user_id: int) -> int:
    """给历史已成交卖单回填 cost_price / realized_pnl（加权平均成本，按成交时间重建）。

    2026-12-22 审计日志新增「盈亏金额」列：新卖单在 `_fill_sell` 直接落库；历史单与
    改版前旧进程成交的单子 realized_pnl 为 NULL，由这里按成交顺序重算（模拟盘不计费）。
    只更新 realized_pnl IS NULL 的卖单，可重复调用。返回更新条数。
    """
    rows = conn.execute(
        "SELECT id, symbol, side, filled_price, filled_qty, proposed_qty, realized_pnl "
        "FROM sim_orders WHERE user_id=? AND status='filled' "
        "ORDER BY COALESCE(filled_at, created_at), id", (user_id,)).fetchall()
    lots: Dict[str, List[dict]] = {}
    updates = []
    for oid, sym, side, fprice, fqty, pqty, existing_pnl in rows:
        try:
            qty = int(fqty or pqty or 0)
            px = float(fprice or 0)
        except (TypeError, ValueError):
            continue
        if qty <= 0 or px <= 0:
            continue
        if side == 'buy':
            lots.setdefault(sym, []).append({'qty': qty, 'cost': px})
        elif side == 'sell':
            consumed, left = sim_lots.consume_fifo(lots.get(sym, []), qty)
            lots[sym] = left
            if consumed:
                got = sum(t for _, t in consumed)
                cost = sum(l['cost'] * t for l, t in consumed) / got
                if cost > 0 and existing_pnl is None:
                    updates.append((round(cost, 4), round((px - cost) * qty, 2), oid))
    for cost, pnl, oid in updates:
        conn.execute('UPDATE sim_orders SET cost_price=?, realized_pnl=? '
                     'WHERE id=? AND realized_pnl IS NULL', (cost, pnl, oid))
    if updates:
        conn.commit()
    return len(updates)


def _load_orders(user_id: int, status: Optional[Union[str, tuple, list]] = None, limit: int = 200) -> List[Dict]:
    conn = get_db_conn()
    if isinstance(status, (tuple, list)):
        ph = ','.join('?' for _ in status)
        rows = conn.execute(
            f'SELECT * FROM sim_orders WHERE user_id=? AND status IN ({ph}) ORDER BY id DESC LIMIT ?',
            (user_id, *status, limit)).fetchall()
    elif status:
        rows = conn.execute(
            'SELECT * FROM sim_orders WHERE user_id=? AND status=? ORDER BY id DESC LIMIT ?',
            (user_id, status, limit)).fetchall()
    else:
        rows = conn.execute(
            'SELECT * FROM sim_orders WHERE user_id=? ORDER BY id DESC LIMIT ?',
            (user_id, limit)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ---------- 卖出建议的两处修复（2026-11-05，用户"修复一下"）----------
# 症状：模拟盘的卖出建议只有一个来源（generate_proposals 的 diagnosis 分支），它遍历全部
# 未平仓持仓、不限买入日，本该每天重新评估；但去重键是 (symbol, side, source)、取自最近
# 200 条 pending+filled 订单、**不带日期**，于是某只票只要历史上出过一次同来源卖单
# （哪怕那张单一直挂着没执行、或当时卖掉后来又买回来），以后同一来源对它的卖出建议就**永久不再产生**。
# 反过来旧单滑出 200 条窗口后又会重复出单——两头都不对。
# 另一头是僵尸单：pending 卖单没有任何跨天作废机制（查过，没有过期逻辑），
# 用户不执行就一直挂着，既占着去重键、建议价也早过期了。
SELL_EXPIRE_REASON = '建议卖单跨天未执行，自动作废（今天会按最新价重新评估）'


def _flag(name: str, default: bool) -> bool:
    """独立开关：先热读配置页覆盖表，读不到退回 app/config.py 默认值。

    2026-12-19：调用 app_settings.value 前先确认该 key 已登记进 SPEC——
    没登记的 key 会抛 KeyError('不允许修改的配置项') 再被这里吞掉，每次生成建议
    刷 3 条静默异常日志（sim_replace_on_diagnosis 等三项漏登记时实测 27 条）。
    """
    try:
        from services.support import app_settings
        if any(s.get('key') == name for s in app_settings.SPEC):
            v = app_settings.value(name)
            if v is not None:
                return bool(v)
    except Exception:
        _quiet_swallow('services.portfolio.trade_sim', '_flag')
    try:
        from app import config
        return bool(getattr(config, name.upper(), default))
    except Exception:
        return default


def recommend_buy_cfg() -> Dict:
    """智能推荐买入触发口径（2026-12-17，可热改、可回退）。

    live=True：触发锚＝推荐生成时的现价 r['price']，上限＝锚×(1+tol%)；
    live=False：逐字节回到原口径——锚＝低吸买价 buy×(1+RECOMMEND_BUY_TOLERANCE)。
    容错：现价缺失/非法时退回低吸买价口径，绝不把「竞价关注」这类文字当数值买。
    """
    live = _flag('sim_recommend_live_anchor', True)
    try:
        from services.support import app_settings
        tol_pct = float(app_settings.value('sim_recommend_live_tol_pct'))
    except Exception:
        tol_pct = None
    if tol_pct is None:
        try:
            from app import config as _cfg
            tol_pct = float(getattr(_cfg, 'SIM_RECOMMEND_LIVE_TOL_PCT', 5.0))
        except Exception:
            tol_pct = 5.0
    return {'live': live, 'tol': max(0.0, tol_pct) / 100.0}


def sell_dedupe_flags() -> Dict[str, bool]:
    """各开关管各的：关掉任意一条，那一条的行为逐字节回到改造前。

    2026-12-11 扩为五条：原两条卖出去重，加上换票三件套（腾位/买入当日去重/先卖后买）。
    """
    return {'by_day': _flag('sim_sell_dedupe_by_day', True),
            'expire': _flag('sim_sell_pending_expire', True),
            'replace': _flag('sim_replace_on_diagnosis', True),
            'buy_by_day': _flag('sim_buy_dedupe_by_day', True),
            'sell_first': _flag('sim_sell_before_buy', True)}


def _sell_keys_today(user_id: int, today: str) -> set:
    """**当天**的卖单去重键（pending + filled）。
    仍然含 filled：同一天内"生成→执行"自动跑完了不能再出一张重复卖单（这是原设计的初衷）。"""
    conn = get_db_conn()
    try:
        rows = conn.execute(
            "SELECT symbol, source FROM sim_orders WHERE user_id=? AND side='sell' "
            "AND status IN ('pending','filled') AND substr(created_at,1,10)=?",
            (user_id, today)).fetchall()
    finally:
        conn.close()
    return {(str(sym or '').lower(), 'sell', src) for sym, src in rows}


def expire_stale_pending_sells(user_id: int, today: Optional[str] = None) -> int:
    """把"隔夜仍未执行"的 pending 卖单置为 rejected，让当天能按最新价重新评估。

    为什么落到 rejected 而不是新增一个 expired 状态：①rejected 本来就不进去重键
    （原注释写得很清楚"rejected 不在去重范围内"），旧单让位正是我们要的效果；
    ②前端与统计只认 pending/filled/rejected 三态，加新状态页面会显示不出来。
    作废原因写进 reject_reason，用户在建议列表里看得见为什么这张单没了。"""
    today = today or _today()
    conn = get_db_conn(wait_for_lock=True)
    try:
        cur = conn.execute(
            "UPDATE sim_orders SET status='rejected', reject_reason=? WHERE user_id=? "
            "AND side='sell' AND status='pending' AND substr(created_at,1,10) < ?",
            (SELL_EXPIRE_REASON, user_id, today))
        n = cur.rowcount or 0
        conn.commit()
    finally:
        conn.close()
    return n


def _buy_keys_today(user_id: int, today: str) -> set:
    """**当天**的买入去重键（pending + filled），与 _sell_keys_today 对称。

    2026-12-11：买入侧从"全部历史"改为"当日"，否则一只票卖掉后 (sym,buy,src)
    永久留在键里，就算腾出名额也永远买不回来（换票死锁的第二道锁）。
    当日口径仍防"generate→execute 自动跑"反复建仓：执行完变 filled 但当天键还在。
    """
    conn = get_db_conn()
    try:
        rows = conn.execute(
            "SELECT symbol, source FROM sim_orders WHERE user_id=? AND side='buy' "
            "AND status IN ('pending','filled') AND substr(created_at,1,10)=?",
            (user_id, today)).fetchall()
    finally:
        conn.close()
    return {(str(sym or '').lower(), 'buy', src) for sym, src in rows}


def apply_sell_dedupe(seen: set, user_id: int, today: str, by_day: bool,
                      buy_by_day: bool = False) -> set:
    """把"全部历史 pending+filled"算出来的去重键，按开关调整成当日口径。

    单独成一个函数是为了能被自测直接打（generate_proposals 整体会拉实时行情，测不起）。
    两条独立：by_day 管卖出侧，buy_by_day 管买入侧；都关掉 = 逐字节回到改造前。
    """
    if not by_day and not buy_by_day:
        return seen
    out = seen
    if by_day:
        out = {k for k in out if k[1] != 'sell'} | _sell_keys_today(user_id, today)
    if buy_by_day:
        out = {k for k in out if k[1] != 'buy'} | _buy_keys_today(user_id, today)
    return out


async def _quotes(symbols: List[str]) -> Dict[str, Dict]:
    if not symbols:
        return {}
    try:
        raw = await fetch_with_retry(','.join(s.lower() for s in symbols))
        return {p['symbol'].lower(): p for p in parse_tencent_batch_data(raw)}
    except Exception as e:
        print(f'[模拟交易] 行情拉取失败: {e}')
        return {}


# ---------- 组合估值 ----------
async def _portfolio(user_id: int, positions: List[Dict]):
    """返回 (cash, 持仓市值, 总值, 当日基准, 当日盈亏) 并记录行情快照"""
    _ensure_sim_account(user_id)
    conn = get_db_conn()
    row = conn.execute('SELECT cash, day_start_value FROM sim_accounts WHERE user_id=?', (user_id,)).fetchone()
    conn.close()
    cash_v = row['cash'] if hasattr(row, 'keys') else row[0]
    day_start = row['day_start_value'] if hasattr(row, 'keys') else row[1]
    qmap = await _quotes([p['symbol'] for p in positions])
    mv = 0.0
    for p in positions:
        q = qmap.get(p['symbol'].lower())
        price = float(q.get('priceRaw') or q.get('price') or p['cost_price']) if q else p['cost_price']
        mv += price * p['shares']
    total = cash_v + mv
    return cash_v, mv, total, day_start, total - day_start


# ---------- 护栏 ----------
def _cap_qty(total: float, price: float) -> int:
    """单笔金额上限（当前总资产 ×10%）内能买的最大股数，向下取整到整手。

    生成建议与执行复核**共用这一个函数**——2026-12-14 的拒单就是两边口径不一致造成的：
    生成按当前总资产 762,094 算得 2800 股（26.82 元），执行时价涨到 27.31 元、复核却用
    当日开盘值 759,590 作基准，76,468 > 75,959 被整单拒。
    """
    if price <= 0 or total <= 0:
        return 0
    return int(total * MAX_ORDER_PCT / price / LOT) * LOT


def _check_buy(user_id: int, symbol: str, price: float, qty: int,
               total_capital: float, cash: float, positions: List[Dict],
               day_start: float, day_pnl: float) -> Optional[str]:
    """买入护栏。

    total_capital = **当前总资产（现金＋持仓市值）**，必须是本批次算好的常量。
    ⚠ 不要在撮合循环里逐笔重算：连续成交时持仓市值/现金会变，重算会让后面的单子
    基准变小而误拒（历史踩坑，故本函数只接收调用方传进来的定值）。
    day_start 只用于「当日亏损封顶」，那是当日基准，与单笔上限无关。
    """
    if price <= 0 or qty <= 0:
        return '价格或数量非法'
    cost = price * qty
    if cost > cash + 1e-6:
        return f'资金不足（需{cost:.0f} > 可用{cash:.0f}）'
    if cost > total_capital * MAX_ORDER_PCT:
        return f'单笔金额超上限（{cost:.0f} > 总资产{MAX_ORDER_PCT:.0%} = {total_capital*MAX_ORDER_PCT:.0f}）'
    # 单票占比（含本次买入）：total_capital 已是"买入前总资产"，买入只是现金换持仓、
    # 总额不变，所以分母就是它，不再 +cost（那会把分母放大、变相放宽）。
    existing = next((p for p in positions if p['symbol'].lower() == symbol.lower()), None)
    pos_after = (existing['shares'] * existing['cost_price'] if existing else 0) + cost
    if total_capital > 0 and pos_after / total_capital > MAX_POSITION_PCT:
        return f'单票占比超{MAX_POSITION_PCT:.0%}上限'
    if day_pnl < -DAILY_LOSS_CAP * day_start:
        return f'触及当日亏损封顶（{day_pnl:.0f} < -{DAILY_LOSS_CAP:.0%}×{day_start:.0f}），暂停新买'
    return None


def _sellable_map(user_id: int, today: str,
                   positions: Optional[List[Dict]] = None) -> Dict[str, int]:
    """当日可卖量（按批次）。conn 在这里开关一次，别在循环里反复开。"""
    conn = get_db_conn()
    try:
        return sim_lots.sellable_map(conn, user_id, today, positions)
    finally:
        conn.close()


def _check_sell(user_id: int, symbol: str, qty: int, price: float,
                positions: List[Dict], today: str,
                sellable: Optional[Dict[str, int]] = None) -> Optional[str]:
    if price <= 0 or qty <= 0:
        return '价格或数量非法'
    pos = next((p for p in positions if p['symbol'].lower() == symbol.lower()), None)
    if not pos:
        return '无对应模拟持仓'
    if pos['shares'] < qty:
        return f'持仓不足（持有{pos["shares"]} < 卖出{qty}）'
    if pos.get('buy_date') == today:
        return 'T+1：当日买入不可当日卖出'
    # 2026-12-25：加仓后整仓 buy_date 停在首批买入日，老判据会把"当日新买"的那批也放行
    #（12-25 实拍：太极股份当日 09:51 加仓 4000 股 @19.79，10:09 连同隔夜 4100 股一起
    #  被卖成 8100 股 @19.21，违反 T+1）。改按**批次**判当日可卖量。
    if sellable is None:
        sellable = _sellable_map(user_id, today, positions)
    sq = int(sellable.get(symbol.lower(), int(pos['shares'] or 0)))
    if qty > sq:
        return (f'T+1：当日可卖 {sq} 股（持仓 {pos["shares"]} 股中含当日买入 '
                f'{int(pos["shares"]) - sq} 股），卖出 {qty} 股超出')
    return None


# ---------- 生成建议订单 ----------
async def generate_proposals(user_id: int, sources: List[str], symbols: Optional[List[str]] = None) -> Dict:
    """从信号源生成 pending 建议订单。sources ∈ recommend / tomorrow_plan / diagnosis / screener
    其中 recommend（智能推荐）按系统预期收益由高到低优先，且账户最多持有 SIM_MAX_HOLD 只股票。"""
    _ensure_sim_account(user_id)
    today = _today()
    flags = sell_dedupe_flags()
    # 先把隔夜没执行的 pending 卖单作废，再算去重键——顺序反了它还会占着键挡今天的重新评估
    expired_sells = expire_stale_pending_sells(user_id, today) if flags['expire'] else 0
    print(f"[模拟盘] 生成建议开始：卖出去重={'当日' if flags['by_day'] else '全部历史(pending+filled)'}"
          f"、隔夜未执行卖单作废 {expired_sells} 张")
    if expired_sells:
        print(f'[模拟盘] 作废的卖单 reject_reason=「{SELL_EXPIRE_REASON}」，'
              f'这些票今天会按最新价重新评估')
    positions = _load_positions(user_id)
    cash_v, mv, total, day_start, day_pnl = await _portfolio(user_id, positions)
    qmap = await _quotes([p['symbol'] for p in positions] +
                         ([s for s in (symbols or [])]))
    created, rejected, skipped = [], [], 0
    # 2026-12-15：「生成 0 条」过去只回一个数字，用户看不出是"没信号"还是"有信号但按纪律不买"。
    # 这里只**收集解释文案**，不参与任何 generate→execute 的动作判断：
    # 能下单的照旧下单，不能下单的把「为什么」带给前端回显。
    skip_reasons: List[str] = []

    def _note(text: str) -> None:
        if text and text not in skip_reasons:
            skip_reasons.append(text)

    # 去重：加载已有 pending + filled 单，避免反复点「生成建议」刷出重复建议 / 重复成交。
    # 关键：自动跑逻辑是 generate→execute 一气呵成，execute 后单子变 filled，
    # 若只按 pending 去重，下一次循环 pending 已空 → 重新生成 → 再次成交（这就是之前刷重复单的根因）。
    # 改为对 (symbol, 方向, 来源) 的「已生成(pending)或已成交(filled)」单去重，
    # 同一信号源对同票同方向的建议只生成一次；rejected 不在去重范围内（价格偏离被拒的可重新生成）。
    _seen_keys = apply_sell_dedupe(
        {(o.get('symbol', '').lower(), o.get('side'), o.get('source'))
         for o in _load_orders(user_id, status=('pending', 'filled'))},
        user_id, today, flags['by_day'], flags['buy_by_day'])

    # 持仓只数上限（用户规则：最多持有 3 只）。加仓已有持仓不计入新增只数。
    held_symbols = set(p['symbol'].lower() for p in positions)
    queued_new = set()
    # 2026-12-11 换票：诊断先算，当天已生成卖出建议的持仓视为"腾出的名额"，
    # 不再占 SIM_MAX_HOLD。否则诊断只减半、只数不降，新票永远进不来（实测死锁近一个月）。
    # 注意这里统计的是"本轮已生成的卖单"，不含历史卖单，避免卖出被拒后名额虚高。
    exiting_symbols: set = set()

    def _cap_reached(sym):
        s = (sym or '').lower()
        if s in held_symbols or s in queued_new:
            return False  # 加仓到已有持仓不增加只数
        effective = (held_symbols | queued_new) - (exiting_symbols if flags['replace'] else set())
        return len(effective) >= SIM_MAX_HOLD

    def _mark_queued(sym):
        queued_new.add((sym or '').lower())

    def _add(side, sym, name, price, qty, source, reason):
        """返回是否真的生成了一张 pending 建议（腾位判定要用，别让被拒/去重的单虚占名额）。"""
        nonlocal created, rejected, skipped
        key = ((sym or '').lower(), side, source)
        # 同一 (symbol, 方向, 来源) 的待执行建议已存在 → 跳过，不重复生成
        # （修复：反复点「生成建议」会刷出一模一样的重复单）
        if key in _seen_keys:
            skipped += 1
            return False
        _seen_keys.add(key)
        # 买入受「最多持有 N 只」约束
        if side == 'buy' and _cap_reached(sym):
            rejected.append({'symbol': sym, 'side': side,
                             'reason': f'已达最大持仓上限（{SIM_MAX_HOLD}只）'})
            return False
        if side == 'buy':
            err = _check_buy(user_id, sym, price, qty, total, cash_v, positions, day_start, day_pnl)
        else:
            err = _check_sell(user_id, sym, qty, price, positions, _today())
            # T+1 是硬前置条件，不是"用户下单被拒"：不落 rejected 审计行，按跳过处理。
            # 诊断分支已提前过滤，这里再兜一层，保证任何路径都不会再刷出「已拒绝·T+1」。
            if err and err.startswith('T+1'):
                skipped += 1
                _note(f'模拟盘：{name}（{sym}）今日买入，T+1 不可当日卖出，已跳过')
                return False
        conn = get_db_conn(wait_for_lock=True)
        if err:
            conn.execute('''INSERT INTO sim_orders
                (user_id, symbol, name, side, proposed_price, proposed_qty, source, status, reject_reason)
                VALUES (?,?,?,?,?,?,?,?,?)''',
                (user_id, sym, name, side, price, qty, source, 'rejected', err))
            conn.commit(); conn.close()
            rejected.append({'symbol': sym, 'side': side, 'reason': err})
            return False
        else:
            conn.execute('''INSERT INTO sim_orders
                (user_id, symbol, name, side, proposed_price, proposed_qty, source, status, reason)
                VALUES (?,?,?,?,?,?,?,?,?)''',
                (user_id, sym, name, side, price, qty, source, 'pending', reason))
            conn.commit(); conn.close()
            created.append({'symbol': sym, 'name': name, 'side': side, 'price': price, 'qty': qty, 'source': source})
            if side == 'buy':
                _mark_queued(sym)
            return True

    # -1) 持仓诊断动作（2026-12-11 从原来的第 2 段提前到这里）
    # 必须先于买入源执行：诊断卖单腾出的名额要在本轮买入生成时就生效，
    # 否则会出现"卖出腾位、买入仍被上限拦"的时序死锁。
    if 'diagnosis' in sources and not positions:
        _note('持仓诊断：当前无模拟持仓，没有可生成的卖出动作')
    if 'diagnosis' in sources and positions:
        try:
            from services.pick.recommend_review import get_recent_loser_symbols
            losers = get_recent_loser_symbols()
        except Exception:
            losers = set()
        market_change = 0.0
        try:
            m = (await _quotes(['sh000001'])).get('sh000001')
            if m:
                market_change = float(m.get('changePercent') or 0)
        except Exception:
            _quiet_swallow('services.portfolio.trade_sim', 'generate_proposals')
        # 2026-12-25：当日可卖量按**批次**算一次给全轮用
        #（加仓当天新买的那批当天不可卖；老口径整仓一个买入日会把它放行）
        sellable_map = _sellable_map(user_id, today, positions)
        for p in positions:
            q = qmap.get(p['symbol'].lower())
            # 2026-11-03 修复：diagnose_position 是同步函数且冷缓存单只 ~1.8s，
            # 直接在 async 里调用会阻塞事件循环（与 get_sim_state 的 _position_advice 不一致）。
            # 丢线程池跑，避免持仓较多+勾选诊断时把整个服务请求一起卡死。
            sq = int(sellable_map.get(p['symbol'].lower(), int(p['shares'] or 0)))
            # 当日可卖量随持仓带进诊断（2026-12-25：T+1 按批次判）
            p['sellable_qty'] = sq
            d = await asyncio.to_thread(diagnose_position, p, q, market_change, losers)
            action = d.get('action')
            sell_price = round(d.get('price') or 0, 2)
            # 2026-12-22 修复：当日买入的持仓（T+1 锁定）绝不生成卖出建议。
            # 此前诊断照常算出 reduce/stop_loss/take_profit，_add 里才被 _check_sell 拦成
            # rejected 并落进审计日志，页面上出现「已拒绝 · T+1：当日买入不可当日卖出」
            # 这种本就不该存在的操作记录（12-22 13:07 浙江荣泰实拍）。
            if action in ('stop_loss', 'take_profit', 'reduce') and not d.get('sellable', True):
                _note(f"持仓诊断：{p['name']}（{p['symbol']}）今日（{p.get('buy_date') or '当日'}）"
                      f"买入，T+1 明日才可卖，本次不生成卖出建议")
                continue
            # 2026-12-25：可卖量按批次（当日买入的部分今天不可动）。
            # 可卖量为 0 → 当日买入的部分一股东都不能动，直接跳过（不生成卖单，
            # 更不能落 rejected 行——那正是 12-22 修掉的「已拒绝·T+1」噪音）。
            if action in ('stop_loss', 'take_profit', 'reduce') and sq <= 0:
                skipped += 1
                _note(f"持仓诊断：{p['name']}（{p['symbol']}）当日买入的部分今天不可卖"
                      f"（T+1），本次不生成卖出建议")
                continue
            # 换票模式下诊断卖出按【清仓】下量：减半卖出票还在，若同时买入新票就会
            # 突破"最多 3 只"用户规则。清仓才是真腾位，兑现"卖一只换一只"。
            # 关掉 replace 时逐字节回到原来的减半口径。
            if action in ('stop_loss', 'take_profit') or (flags['replace'] and action == 'reduce'):
                # 2026-12-25：卖出量取**可卖的那部分**（T+1：当日买入的当天不可动）
                sell_qty = min(int(p['shares'] or 0), sq)
                label = d.get('action_label') or ('减仓回避' if action == 'reduce' else '诊断卖出')
                detail = d.get('detail', '')
                _sfx = []
                if sell_qty < int(p['shares'] or 0):
                    _sfx.append(f'T+1：持仓 {p["shares"]} 股中当日买入 '
                                f'{int(p["shares"]) - sell_qty} 股当天不可卖，'
                                f'本次只卖可卖的 {sell_qty} 股')
                if flags['replace'] and action == 'reduce':
                    _sfx.append('换票模式按清仓执行以腾出名额')
                suffix = ('；' + '；'.join(_sfx)) if _sfx else ''
                made = _add('sell', p['symbol'], p['name'], sell_price, sell_qty,
                            'diagnosis', f"诊断动作：{label}（{detail}）{suffix}")
                # 只有真生成了 pending 卖单**且清仓了**才算腾位；被拒/去重跳过的、
                # 或只卖了一部分（受 T+1 限制、持仓还在）的都不能虚占名额
                if made and sell_qty >= int(p['shares'] or 0) \
                        and p['symbol'].lower() not in exiting_symbols:
                    exiting_symbols.add(p['symbol'].lower())
            elif action == 'reduce':
                half = int(min(int(p['shares'] or 0) / 2 / LOT) * LOT, sell_qty)
                half = int(half / LOT) * LOT
                if half > 0:
                    _add('sell', p['symbol'], p['name'], sell_price, half,
                         'diagnosis', f"诊断动作：减仓（{d.get('detail','')}）")

    # 0) 智能推荐（新增信号源，按系统预期收益由高到低优先；受最多持有 N 只约束）
    if 'recommend' in sources:
        buy_cfg = recommend_buy_cfg()   # 2026-12-17：现价锚口径（可热改/可回退），本源只读一次
        try:
            rec_groups = load_daily_recommendations()
        except Exception:
            rec_groups = []
        recs = rec_groups[0].get('daily_recommendations', []) if rec_groups else []
        if not recs:
            _note('智能推荐：最近没有推荐记录')
        # 取最近一天推荐，计算每只预期收益并排序（预期最高优先）
        scored = []
        auction_only = 0          # 「竞价关注」这类没有数值买价的票（今日封板，按纪律不追）
        for r in recs:
            bsp = r.get('buySellPoints') or {}
            raw_buy = (bsp.get('buy') or '') if isinstance(bsp, dict) else ''
            try:
                bp = float(raw_buy or 0)
                sp = float(bsp.get('sell') or 0)
            except (TypeError, ValueError):
                bp = sp = 0
            sym = (r.get('symbol') or '').lower()
            if bp > 0 and sp > 0 and sym:
                # 2026-12-17 现价锚口径：触发上限用推荐时现价×(1+容忍%)，而不是低吸买价×1.03。
                # 现价来自推荐记录 price（_row_to_recommendation 的 price 字段），缺失/非法则退回低吸口径。
                anchor = 0.0
                if buy_cfg['live']:
                    try:
                        anchor = float(str(r.get('price') or '').replace(',', '') or 0)
                    except (TypeError, ValueError):
                        anchor = 0.0
                use_live = buy_cfg['live'] and anchor > 0
                cap = anchor * (1 + buy_cfg['tol']) if use_live else bp * (1 + RECOMMEND_BUY_TOLERANCE)
                scored.append({'sym': sym, 'bp': bp, 'sp': sp, 'cap': cap, 'use_live': use_live,
                               'exp': (sp - bp) / bp, 'name': r.get('name', '')})
            elif sym and not bp:
                auction_only += 1
        if auction_only:
            _note(f'智能推荐：{auction_only} 只涨停/竞价票的买入价是「竞价关注」（今日封板按纪律不追，'
                  f'等次日 9:25 竞价再裁决），本源需要有数值买价才会生成建议')
        if recs and not scored and not auction_only:
            _note('智能推荐：推荐记录缺少可用买价/卖价，无法计算预期收益')
        no_quote = 0
        above_buy = 0          # 现价锚口径超价
        above_buy_legacy = 0   # 回退的低吸口径超价（文案要分开，别把回退说成追高）
        cap_full = 0           # 已满仓（SIM_MAX_HOLD）被挡掉的票（2026-12-19：补回显）
        if scored:
            # 补拉推荐票的实时行情（positions/symbols 之外的）
            rec_syms = [s['sym'] for s in scored if s['sym'] not in qmap]
            if rec_syms:
                qmap.update(await _quotes(rec_syms))
            scored.sort(key=lambda x: x['exp'], reverse=True)  # 预期最高优先
            for item in scored:
                if _cap_reached(item['sym']):
                    # 2026-12-19：这里原来直接 continue，满仓时点「生成建议」返回
                    # created=0 且 skip_reasons 为空（用户看不出是没信号还是满仓）。
                    # 只计数+解释，不改任何下单条件。
                    cap_full += 1
                    continue
                q = qmap.get(item['sym'])
                if not q:
                    no_quote += 1
                    continue
                price = float(q.get('priceRaw') or q.get('price') or 0)
                if price <= 0:
                    no_quote += 1
                    continue
                # 触发：实时价不高于触发上限。现价锚口径 = 推荐时现价×(1+容忍%)，有限追高；
                # 回退口径 = 低吸买价×1.03。两种都封了上限，涨停票因无数值买价早被跳过。
                if price > item['cap']:
                    if item['use_live']:
                        above_buy += 1
                    else:
                        above_buy_legacy += 1
                    continue
                qty = max(LOT, _cap_qty(total, price)) if price > 0 else 0
                if qty > 0:
                    cap_note = (f"现价锚{item['cap']:.2f}" if item['use_live']
                                else f"低吸买点{item['bp']:.2f}")
                    _add('buy', item['sym'], item['name'], round(price, 2), qty, 'recommend',
                         f"智能推荐：预期收益{item['exp']*100:.1f}%（买{item['bp']:.2f}→卖{item['sp']:.2f}；"
                         f"触发上限{cap_note}）")
        if no_quote:
            _note(f'智能推荐：{no_quote} 只未取到实时行情，无法判断是否回到买点')
        if cap_full:
            _note(f'智能推荐：{cap_full} 只已达最大持仓上限（{SIM_MAX_HOLD}只），'
                  f'需先卖出腾出名额才会生成买单')
        if above_buy:
            _note(f'智能推荐：{above_buy} 只现价高于「推荐时现价锚×(1+{buy_cfg["tol"]*100:g}%)」上限'
                  f'（有限追高，超出不再追；涨停票按纪律当日不追）')
        if above_buy_legacy:
            _note(f'智能推荐：{above_buy_legacy} 只现价高于买入参考价（不追高，等回踩到买点附近）')

    # 1) 收评明日买入计划
    if 'tomorrow_plan' in sources:
        conn = get_db_conn(wait_for_lock=True)
        row = conn.execute(
            'SELECT focus_json FROM daily_market_reviews ORDER BY review_date DESC LIMIT 1').fetchone()
        conn.close()
        focus = []
        if row:
            fj = row['focus_json'] if hasattr(row, 'keys') else row[0]
            if fj:
                try:
                    focus = json.loads(fj) if isinstance(fj, str) else fj
                except Exception:
                    focus = []
        plan_count = sum(1 for f in focus if f.get('tomorrowPlan'))
        if not plan_count:
            _note('明日计划：最新收评没有可执行的明日买入计划')
        plan_no_quote = 0
        plan_out_of_range = 0
        for f in focus:
            plan = f.get('tomorrowPlan')
            if not plan:
                continue
            sym = (f.get('code') or '').lower()
            q = qmap.get(sym)
            if not q:
                # 2026-12-15 实测根因：持仓为 0 且未填筛选代码时 qmap 是空的，
                # 本分支自己不拉行情 → 即使收盘价在买入区间内也全被跳过（0 created/0 rejected/0 skipped）。
                # 这里只解释，不替它拉行情——真要拉属于交易口径改动，另立 B 方案。
                plan_no_quote += 1
                continue
            price = float(q.get('priceRaw') or q.get('price') or 0)
            buy_low, buy_high = float(plan.get('buyLow') or 0), float(plan.get('buyHigh') or 0)
            # 仅当实时价落入买入区间才生成（=明日开盘条件达成）
            if not (buy_low <= price <= buy_high) and buy_high > 0:
                plan_out_of_range += 1
                continue
            qty = max(LOT, _cap_qty(total, price)) if price > 0 else 0
            _add('buy', sym, f.get('name', ''), round(price, 2), qty, 'tomorrow_plan',
                 f"收评明日计划：{plan.get('condition','')}")
        if plan_no_quote:
            _note(f'明日计划：{plan_no_quote} 只未取到行情（无持仓且未填筛选代码时本源不会自行拉行情，'
                  f'属已知边界；明日竞价口径改造见后续计划）')
        if plan_out_of_range:
            _note(f'明日计划：{plan_out_of_range} 只现价不在买入区间内')

    # 2) 持仓诊断已在买入源之前执行（见上方 -1 段），此处不再重复。
    # 3) 筛选/趋势选中
    if 'screener' in sources and not symbols:
        _note('筛选选中：勾选了该源但未填写股票代码（在上方输入框填代码后才会生成）')
    if 'screener' in sources and symbols:
        screener_no_quote = 0
        for sym in symbols:
            sym = sym.lower()
            q = qmap.get(sym)
            if not q:
                screener_no_quote += 1
                continue
            price = float(q.get('priceRaw') or q.get('price') or 0)
            if price <= 0:
                screener_no_quote += 1
                continue
            qty = max(LOT, _cap_qty(total, price))
            _add('buy', sym, q.get('name', sym), round(price, 2), qty, 'screener', '筛选/趋势选中生成')
        if screener_no_quote:
            _note(f'筛选选中：{screener_no_quote} 只未取到实时行情')

    return {'success': True, 'created': created, 'rejected': rejected,
            'created_count': len(created), 'rejected_count': len(rejected),
            'skipped_count': skipped, 'skip_reasons': skip_reasons,
            # 本次修复的可观测字段：前端不改也能在建议列表里看到作废原因，这里带上是为了日志/自测对账
            'expired_pending_sells': expired_sells,
            'sell_dedupe_by_day': bool(flags['by_day']),
            'sell_pending_expire_on': bool(flags['expire'])}


# ---------- 卖出成交推送（2026-12-22）----------
async def _notify_sell_filled(user_id: int, order: Dict, price: float,
                              cost_price: Optional[float] = None) -> None:
    """模拟卖单成交后推企微（标题「模拟账户卖出」）。推送失败不影响成交结果。"""
    try:
        from services.portfolio.sim_sell_push import push_sell_filled
        await asyncio.to_thread(push_sell_filled, user_id, order, price, cost_price)
    except Exception as e:
        print(f'[模拟盘] 卖出通知调用失败（不影响成交）: {type(e).__name__}: {e}')


# ---------- 手动卖出 ----------
async def manual_sell(user_id: int, symbol: str, qty: Optional[int] = None) -> Dict:
    """模拟盘手动卖出：按实时价立即成交（不产生真实委托）。

    与建议卖单的区别：不校验“建议价偏离”（用户就是主动按现价卖），
    但仍受 T+1 与持仓数量约束；qty 不传 = 卖出全部。
    落一条 source='manual' 的已成交订单，审计日志可追溯。
    """
    _ensure_sim_account(user_id)
    sym = (symbol or '').lower()
    positions = _load_positions(user_id)
    pos = next((p for p in positions if p['symbol'].lower() == sym), None)
    if not pos:
        return {'success': False, 'message': '无对应模拟持仓'}
    q = (await _quotes([pos['symbol']])).get(sym)
    price = float(q.get('priceRaw') or q.get('price') or 0) if q else 0
    if price <= 0:
        return {'success': False, 'message': '行情缺失，无法按现价卖出'}
    # 2026-12-25：qty 省略 = 卖出全部**可卖**（T+1：当日买入的部分今天不可动）
    _sq = _sellable_map(user_id, _today(), positions).get(sym, int(pos['shares'] or 0))
    if qty is None:
        qty = int(_sq)
    try:
        qty = int(qty)
    except (TypeError, ValueError):
        return {'success': False, 'message': '卖出数量非法'}
    if qty <= 0:
        return {'success': False, 'message': 'T+1：当日买入不可当日卖出（可卖 0 股）'}
    err = _check_sell(user_id, pos['symbol'], qty, price, positions, _today(), {sym: int(_sq)})
    if err:
        return {'success': False, 'message': err}
    conn = get_db_conn(wait_for_lock=True)
    cur = conn.execute('''INSERT INTO sim_orders
        (user_id, symbol, name, side, proposed_price, proposed_qty, source, status, reason)
        VALUES (?,?,?,?,?,?,?,?,?)''',
        (user_id, pos['symbol'], pos['name'], 'sell', round(price, 2), qty,
         'manual', 'pending', '手动卖出（按现价）'))
    order_id = cur.lastrowid
    conn.commit(); conn.close()
    try:
        sell_order = {'id': order_id, 'symbol': pos['symbol'],
                      'name': pos['name'], 'proposed_qty': qty,
                      'source': 'manual', 'reason': '手动卖出（按现价）'}
        _res = _fill_sell(user_id, sell_order, price)
    except Exception:
        # 成交写入失败：删掉刚落的 pending 单，避免审计里留下一条"虚假待执行"
        conn = get_db_conn(wait_for_lock=True)
        conn.execute('DELETE FROM sim_orders WHERE id=? AND user_id=?', (order_id, user_id))
        conn.commit(); conn.close()
        raise
    # 2026-12-25：推送里的成本用**实际卖掉的批次**结转成本（先进先出）
    _cost = (_res or {}).get('cost') or pos.get('cost_price')
    await _notify_sell_filled(user_id, sell_order, price, _cost)
    return {'success': True, 'symbol': pos['symbol'], 'name': pos['name'],
            'price': round(price, 2), 'qty': qty, 'amount': round(price * qty, 2)}


# ---------- 执行模拟成交 ----------
async def execute_sim(user_id: int) -> Dict:
    """把 pending 建议订单按实时价撮合成交（仅在模拟账户记账，绝不连券商）"""
    _ensure_sim_account(user_id)
    pending = _load_orders(user_id, status='pending')
    if not pending:
        # 早退分支也必须带 count 字段：否则前端"成交 undefined 条，拦截 undefined 条"
        # （2026-10-22 实锤：没待执行建议时点「执行模拟成交」就是这个文案）
        return {'success': True, 'filled': [], 'rejected': [],
                'filled_count': 0, 'rejected_count': 0, 'message': '无待执行建议'}
    positions = _load_positions(user_id)
    cash_v, mv, total, day_start, day_pnl = await _portfolio(user_id, positions)
    qmap = await _quotes([o['symbol'] for o in pending])
    filled, rejected = [], []

    # 2026-12-11 换票：先卖后买。否则同一批里"卖出腾位 + 买入顶替"的买单
    # 会在旧持仓还没卖掉时被 _check_buy 的资金/单票占比检查挡下，仍换不了票。
    # 关掉开关 = 逐字节回到按订单 id 撮合的原顺序。
    flags = sell_dedupe_flags()
    if flags['sell_first']:
        pending = sorted(pending, key=lambda o: (0 if o['side'] == 'sell' else 1, o['id']))

    for o in pending:
        sym = o['symbol'].lower()
        q = qmap.get(sym)
        live = float(q.get('priceRaw') or q.get('price') or 0) if q else 0
        # 偏离校验：实时价相对建议价偏离 >5% 拒单
        dev = abs(live - (o['proposed_price'] or 0)) / (o['proposed_price'] or 1)
        if live <= 0:
            _reject(o['id'], user_id, '行情缺失，无法成交')
            rejected.append({'symbol': sym, 'reason': '行情缺失'})
            continue
        if dev > PRICE_DEVIATION:
            _reject(o['id'], user_id, f'价格偏离{dev:.1%}超{PRICE_DEVIATION:.0%}拒单（建议{o["proposed_price"]}/实时{live:.2f}）')
            rejected.append({'symbol': sym, 'reason': f'偏离{dev:.1%}'})
            continue
        if o['side'] == 'buy':
            # 单笔上限按**当前总资产**（total，本批次常量）复核，不是当日开盘值。
            # 建议数量是生成时按当时价算到上限的，实时价一涨就会超限——实盘的做法是
            # "能买多少买多少"，不是整单拒掉（2026-12-14 用户实拍：26.82 生成 2800 股，
            # 执行价 27.31 → 76,468 超上限 76,209 被整单拒）。这里只缩不放。
            qty = int(o['proposed_qty'])
            cap_qty = _cap_qty(total, live)
            if cap_qty < qty:
                if cap_qty < LOT:
                    err0 = (f'单笔上限不足 1 手（上限 {total*MAX_ORDER_PCT:.0f} < '
                            f'{live:.2f}×{LOT}），无法成交')
                    _reject(o['id'], user_id, err0)
                    rejected.append({'symbol': sym, 'reason': err0}); continue
                print(f'[模拟交易] {sym} 实时价 {live:.2f} 高于建议价 {o["proposed_price"]:.2f}，'
                      f'单笔上限缩量 {qty}→{cap_qty} 股（总资产 {total:.0f}×{MAX_ORDER_PCT:.0%}）')
                qty = cap_qty
            err = _check_buy(user_id, sym, live, qty, total, cash_v, positions, day_start, day_pnl)
            # 换票护栏：卖单若被拒/ skipped，腾位没有真正发生，买单必须拦下，
            # 否则"卖 0 买 1"会让持仓超过 SIM_MAX_HOLD。只对新增票生效，加仓不算。
            if not err and flags['replace'] and not any(p['symbol'].lower() == sym for p in positions):
                if len(positions) >= SIM_MAX_HOLD:
                    err = f'腾位卖单未成交，持仓已满（{SIM_MAX_HOLD}只），新票不买'
            if err:
                _reject(o['id'], user_id, err)
                rejected.append({'symbol': sym, 'reason': err}); continue
            _fill_buy(user_id, o, live, qty)
            cash_v -= live * qty
            # 同步内存快照：同批后续买单的 _check_buy 要看到刚加的仓位与减少的现金。
            if flags['sell_first']:
                existing = next((p for p in positions if p['symbol'].lower() == sym), None)
                if existing:
                    old_s = existing['shares']
                    existing['shares'] = old_s + qty
                    existing['cost_price'] = (old_s * existing['cost_price'] + qty * live) / existing['shares']
                else:
                    positions.append({'symbol': sym, 'name': o['name'],
                                      'shares': qty, 'cost_price': live, 'buy_date': _today()})
            filled.append({'symbol': sym, 'name': o['name'], 'side': 'buy',
                           'price': live, 'qty': qty})
        else:
            err = _check_sell(user_id, sym, o['proposed_qty'], live, positions, _today())
            if err:
                _reject(o['id'], user_id, err)
                rejected.append({'symbol': sym, 'reason': err}); continue
            _pos_before = next((p for p in positions if p['symbol'].lower() == sym), None)
            _cost_before = _pos_before.get('cost_price') if _pos_before else None
            _res = _fill_sell(user_id, o, live)
            # 2026-12-25：成本按实际卖掉的批次结转（先进先出），推送文案用结转成本
            if _res and _res.get('cost'):
                _cost_before = _res['cost']
            cash_v += live * o['proposed_qty']
            # 卖单成交后更新内存快照：减仓减股数，清仓则移除，让同批买单看到腾出的名额。
            if flags['sell_first']:
                pos = next((p for p in positions if p['symbol'].lower() == sym), None)
                if pos:
                    pos['shares'] -= o['proposed_qty']
                    if pos['shares'] <= 0:
                        positions = [p for p in positions if p['symbol'].lower() != sym]
                    elif _res and _res.get('remaining_cost') is not None:
                        # 2026-12-25：剩余持仓成本按剩余批次重算
                        pos['cost_price'] = round(_res['remaining_cost'], 2)
            filled.append({'symbol': sym, 'name': o['name'], 'side': 'sell',
                           'price': live, 'qty': o['proposed_qty']})
            # 2026-12-22：卖出成交即推企微（标题「模拟账户卖出」，与选股/持仓快反区分）
            await _notify_sell_filled(user_id, o, live, _cost_before)

    return {'success': True, 'filled': filled, 'rejected': rejected,
            'filled_count': len(filled), 'rejected_count': len(rejected)}


def _reject(order_id: int, user_id: int, reason: str):
    conn = get_db_conn(wait_for_lock=True)
    conn.execute('UPDATE sim_orders SET status=?, reject_reason=? WHERE id=? AND user_id=?',
                 ('rejected', reason, order_id, user_id))
    conn.commit(); conn.close()


def _fill_buy(user_id: int, o: Dict, price: float, qty: Optional[int] = None):
    conn = get_db_conn(wait_for_lock=True)
    cur = conn.cursor()
    row = cur.execute('SELECT shares, cost_price, buy_date FROM sim_positions WHERE user_id=? AND symbol=?',
                      (user_id, o['symbol'])).fetchone()
    # qty 显式传入时按实际成交股数落库（价格漂移缩量后 proposed_qty ≠ filled_qty）
    qty = int(qty if qty is not None else o['proposed_qty'])
    if row:
        old_s, old_c, old_date = row['shares'], row['cost_price'], row['buy_date']
        new_s = old_s + qty
        new_c = (old_s * old_c + qty * price) / new_s
        cur.execute('UPDATE sim_positions SET shares=?, cost_price=?, updated_at=datetime(\'now\',\'+8 hours\') WHERE user_id=? AND symbol=?',
                    (new_s, round(new_c, 2), user_id, o['symbol']))
    else:
        cur.execute('''INSERT INTO sim_positions (user_id, symbol, name, shares, cost_price, buy_date)
                       VALUES (?,?,?,?,?,?)''',
                    (user_id, o['symbol'], o['name'], qty, round(price, 2), _today()))
    cur.execute('UPDATE sim_accounts SET cash=cash-?, updated_at=datetime(\'now\',\'+8 hours\') WHERE user_id=?',
                (price * qty, user_id))
    cur.execute('UPDATE sim_orders SET status=?, filled_price=?, filled_qty=?, filled_at=datetime(\'now\',\'+8 hours\') WHERE id=?',
                ('filled', price, qty, o['id']))
    conn.commit(); conn.close()


def _fill_sell(user_id: int, o: Dict, price: float) -> Dict:
    """卖出成交记账。返回结转结果（成本/已实现盈亏/剩余持仓），供推送文案与内存快照用。

    2026-12-25：成本改为**先进先出按批次结转**（每笔卖出用实际被卖掉批次的成本算盈亏，
    剩余持仓成本按剩余批次重算）。旧口径用整仓加权成本、且部分卖出后不重算剩余成本价，
    分批卖出时会把盈亏算错（12-25 太极股份就是两笔买入两笔卖出）。
    """
    conn = get_db_conn(wait_for_lock=True)
    cur = conn.cursor()
    qty = o['proposed_qty']
    row = cur.execute('SELECT shares, cost_price, buy_date FROM sim_positions WHERE user_id=? AND symbol=?',
                      (user_id, o['symbol'])).fetchone()
    # 这张卖单此刻还没落成流水，所以从流水还原出的批次 = 卖出前的持仓批次
    lots = sim_lots.load_lots(conn, user_id).get(o['symbol'].lower(), [])
    derived_before = sum(int(l['qty'] or 0) for l in lots)
    consistent = bool(row) and derived_before == int(row['shares'] or 0)
    cost = None
    realized = None
    remaining_state = None
    if consistent:
        consumed, remaining = sim_lots.consume_fifo(lots, qty)
        if consumed:
            got = sum(t for _, t in consumed)
            cost = round(sum(l['cost'] * t for l, t in consumed) / got, 4)
            realized = round(sum((price - l['cost']) * t for l, t in consumed), 2)
        remaining_state = sim_lots.position_from_lots(remaining)
    else:
        # 流水与持仓表对不上（老数据/人工改库）：退回旧口径并告警，不静默改行为
        print(f'[模拟盘批次] {o["symbol"]} 卖出时流水还原 {derived_before} 股 != '
              f'持仓表 {row["shares"] if row else 0} 股，本笔成本按整仓加权成本结转')
        if row:
            try:
                cost = float(row['cost_price']) if row['cost_price'] is not None else None
            except (TypeError, ValueError):
                cost = None
    if row:
        if consistent and remaining_state:
            cur.execute('UPDATE sim_positions SET shares=?, cost_price=?, buy_date=?, '
                        'updated_at=datetime(\'now\',\'+8 hours\') WHERE user_id=? AND symbol=?',
                        (remaining_state['shares'], round(remaining_state['cost'], 2),
                         remaining_state['buy_date'], user_id, o['symbol']))
        elif consistent:
            cur.execute('DELETE FROM sim_positions WHERE user_id=? AND symbol=?', (user_id, o['symbol']))
        else:
            new_s = row['shares'] - qty
            if new_s <= 0:
                cur.execute('DELETE FROM sim_positions WHERE user_id=? AND symbol=?', (user_id, o['symbol']))
            else:
                cur.execute('UPDATE sim_positions SET shares=?, updated_at=datetime(\'now\',\'+8 hours\') '
                            'WHERE user_id=? AND symbol=?', (new_s, user_id, o['symbol']))
    cur.execute('UPDATE sim_accounts SET cash=cash+?, updated_at=datetime(\'now\',\'+8 hours\') WHERE user_id=?',
                (price * qty, user_id))
    # 2026-12-22：落成本价与已实现盈亏（模拟盘不计费），供审计日志「盈亏金额」列与卖出推送核对
    if realized is None and cost is not None and cost > 0:
        realized = round((price - cost) * qty, 2)
    cur.execute('UPDATE sim_orders SET status=?, filled_price=?, filled_qty=?, cost_price=?, realized_pnl=?, '
                'filled_at=datetime(\'now\',\'+8 hours\') WHERE id=?',
                ('filled', price, qty, cost, realized, o['id']))
    conn.commit(); conn.close()
    return {'cost': cost, 'realized': realized,
            'remaining_shares': (remaining_state or {}).get('shares'),
            'remaining_cost': (remaining_state or {}).get('cost'),
            'remaining_buy_date': (remaining_state or {}).get('buy_date')}


# ---------- 查询 ----------
def _position_advice(pos: Dict, quote: Optional[Dict], market_change: float,
                     losers: set, sellable_qty: Optional[int] = None) -> Dict:
    """单只模拟持仓的诊断结论（同步函数，由 get_sim_state 放进线程跑）。

    diagnose_position 会读本地日K算趋势，冷缓存时单只 ~1.8s；直接在事件循环里跑
    会把整个服务的请求一起卡住，所以必须 to_thread。
    """
    try:
        if sellable_qty is not None:
            pos['sellable_qty'] = int(sellable_qty)
        d = diagnose_position(pos, quote, market_change, losers)
    except Exception as error:
        d = {'action': 'watch', 'action_label': '持有观察',
             'detail': f'诊断失败：{type(error).__name__}: {error}',
             'sellable': True, 'locked_reason': ''}
    return {
        'action': d.get('action'),
        'label': d.get('action_label'),
        'detail': d.get('detail') or '',
        'locked': not d.get('sellable', True),
        'lockedReason': d.get('locked_reason') or '',
    }


async def get_sim_state(user_id: int) -> Dict:
    _ensure_sim_account(user_id)
    # 历史成交卖单若还没盈亏（改版前成交 / 旧进程成交），按成交顺序补算一次
    try:
        _c = get_db_conn()
        _need = _c.execute(
            "SELECT 1 FROM sim_orders WHERE user_id=? AND side='sell' AND status='filled' "
            "AND realized_pnl IS NULL LIMIT 1", (user_id,)).fetchone()
        _c.close()
        if _need:
            _c = get_db_conn(wait_for_lock=True)
            backfill_order_pnl(_c, user_id)
            _c.close()
    except Exception as e:
        print(f'[模拟盘] 历史盈亏回填失败（忽略）: {type(e).__name__}: {e}')
    positions = _load_positions(user_id)
    cash_v, mv, total, day_start, day_pnl = await _portfolio(user_id, positions)
    qmap = await _quotes([p['symbol'] for p in positions])
    # 持仓建议（2026-10-23）：把 diagnose_position 的结论直接挂到持仓行，
    # 不点「从信号生成建议」也能看到“继续持有 / 减仓 / 止损 / 止盈”。
    # 卖单仍只在 generate_proposals 看到诊断动作触发时生成，避免每天刷一堆无用卖单。
    # 空仓不取指数/黑名单：否则每打开一次页面都白打一次行情、还刷一条黑名单日志。
    market_change = 0.0
    losers = set()
    if positions:
        try:
            m = (await _quotes(['sh000001'])).get('sh000001')
            if m:
                market_change = float(m.get('changePercent') or 0)
        except Exception:
            _quiet_swallow('services.portfolio.trade_sim', 'get_sim_state')
        try:
            from services.pick.recommend_review import get_recent_loser_symbols
            losers = get_recent_loser_symbols()
        except Exception:
            _quiet_swallow('services.portfolio.trade_sim', 'get_sim_state')
    # 2026-12-25：当日可卖量按批次算一次（前端按它限量，避免点出 T+1 违规单）
    sellable_map = _sellable_map(user_id, _today(), positions)
    # 诊断放线程：冷缓存单只 ~1.8s，不能卡住事件循环
    if positions:
        advice_list = await asyncio.to_thread(
            lambda: [_position_advice(p, qmap.get(p['symbol'].lower()), market_change, losers,
                                      sellable_map.get(p['symbol'].lower()))
                     for p in positions])
    else:
        advice_list = []
    pos_view = []
    cost_total = 0.0
    for idx, p in enumerate(positions):
        q = qmap.get(p['symbol'].lower())
        price = float(q.get('priceRaw') or q.get('price') or p['cost_price']) if q else p['cost_price']
        mv_p = price * p['shares']
        cost_p = p['cost_price'] * p['shares']
        cost_total += cost_p
        pos_view.append({
            'symbol': p['symbol'], 'name': p['name'], 'shares': p['shares'],
            # 2026-12-25：当日可卖股数（按批次）。前端「半仓/清仓」按它限量，
            # 否则会点出 T+1 违规单（当日买入的部分当天不能卖）。
            'sellableQty': int(sellable_map.get(p['symbol'].lower(), int(p['shares'] or 0))),
            'costPrice': p['cost_price'], 'price': round(price, 2),
            'marketValue': round(mv_p, 2), 'pnl': round(mv_p - cost_p, 2),
            'pnlPct': round((mv_p - cost_p) / cost_p * 100, 2) if cost_p else 0,
            'weight': round(mv_p / total * 100, 1) if total else 0,
            'advice': advice_list[idx] if idx < len(advice_list) else None,
        })
    return {
        'success': True,
        'account': {
            'cash': round(cash_v, 2), 'marketValue': round(mv, 2),
            'totalValue': round(total, 2),
            'dayPnl': round(day_pnl, 2),
            'dayPnlPct': round(day_pnl / day_start * 100, 2) if day_start else 0,
            'totalPnl': round(total - SIM_START_CASH, 2),
            'totalPnlPct': round((total - SIM_START_CASH) / SIM_START_CASH * 100, 2),
        },
        'positions': pos_view,
        'pending': [o for o in _load_orders(user_id, 'pending')],
        'audit': [o for o in _load_orders(user_id)[:50]],
    }


def reset_sim(user_id: int) -> Dict:
    conn = get_db_conn(wait_for_lock=True)
    conn.execute('DELETE FROM sim_positions WHERE user_id=?', (user_id,))
    conn.execute('DELETE FROM sim_orders WHERE user_id=?', (user_id,))
    conn.execute('UPDATE sim_accounts SET cash=?, day_start_value=?, day_start_date=? WHERE user_id=?',
                 (SIM_START_CASH, SIM_START_CASH, _today(), user_id))
    conn.commit(); conn.close()
    return {'success': True, 'message': '模拟账户已重置'}
