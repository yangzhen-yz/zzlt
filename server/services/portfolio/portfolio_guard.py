"""portfolio_guard.py - 组合层三件套（P1-③，2026-12-27）

背景
----
选股侧 alpha≈0 已经证过，**卖法比选股更值得做**；但卖出侧目前只做"单票"，
组合层完全没有约束：总敞口可以顶到 100%（12-15 实测单笔最大占净值 99.5%）、
同一题材可以买一串、回撤起来没有任何刹车。

本模块提供三个**只读闸门**（只看、只报，不动任何仓位）：
  ① 总敞口硬上限：组合市值 / 总资产 ≤ 上限（默认 80%）
  ② 同题材合并上限：同一题材的合计市值 / 总资产 ≤ 上限（默认 30%）
  ③ 组合回撤刹车：从净值高点回撤 ≥ 触发线（默认 8%）时，建议把敞口压到目标（默认 50%）

**它不做的事**：不下单、不减仓、不改推送。输出是 violations + actions，
接不接、怎么接由用户拍板（影子纪律：先记录后裁决）。
所有计算函数都是纯函数（入参→出参），方便长期回归自测。
"""
from __future__ import annotations

from typing import Dict, List, Optional

from services.support.quiet import swallow as _quiet_swallow

# 默认阈值（module 级常量，便于自测与文档对账）
TOTAL_EXPOSURE_CAP = 0.80      # 总敞口上限（占总资产）
THEME_EXPOSURE_CAP = 0.30      # 同题材合计上限（占总资产）
DRAWDOWN_TRIGGER = 0.08        # 组合回撤触发线
DRAWDOWN_TARGET = 0.50         # 触发后建议压到的敞口
MIN_POSITIONS_FOR_CHECK = 1


def _f(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def total_exposure(positions: List[Dict], total_assets: float) -> Dict:
    """总敞口 = Σ(市值) / 总资产。返回 {exposure, marketValue, totalAssets}。"""
    mv = 0.0
    for p in positions or []:
        mv += _f(p.get('marketValue')) if p.get('marketValue') is not None else (
            _f(p.get('price')) * _f(p.get('shares')))
    ta = _f(total_assets)
    ratio = (mv / ta) if ta > 0 else None
    return {'marketValue': round(mv, 2), 'totalAssets': round(ta, 2),
            'exposure': None if ratio is None else round(ratio, 4)}


def theme_exposure(positions: List[Dict], total_assets: float,
                   theme_of: Optional[Dict] = None) -> Dict:
    """同题材合并敞口。theme_of: {symbol: 题材名}；取不到题材的不参与合并。"""
    theme_of = theme_of or {}
    ta = _f(total_assets)
    per: Dict[str, float] = {}
    for p in positions or []:
        sym = str(p.get('symbol') or '').lower()
        th = theme_of.get(sym)
        if not th:
            continue
        mv = _f(p.get('marketValue')) if p.get('marketValue') is not None else (
            _f(p.get('price')) * _f(p.get('shares')))
        per[th] = per.get(th, 0.0) + mv
    items = []
    for th, mv in sorted(per.items(), key=lambda kv: -kv[1]):
        ratio = (mv / ta) if ta > 0 else None
        items.append({'theme': th, 'marketValue': round(mv, 2),
                      'ratio': None if ratio is None else round(ratio, 4)})
    return {'items': items,
            'top': (items[0] if items else None)}


def drawdown_from_peak(equity_points: List[float]) -> Dict:
    """从净值序列算当前回撤。返回 {peak, current, drawdown}。"""
    vals = [_f(v) for v in (equity_points or [])]
    if not vals:
        return {'peak': None, 'current': None, 'drawdown': None}
    peak = max(vals)
    cur = vals[-1]
    dd = ((cur - peak) / peak) if peak > 0 else 0.0
    return {'peak': round(peak, 2), 'current': round(cur, 2), 'drawdown': round(dd, 4)}


def plan_portfolio_guard(positions: List[Dict], total_assets: float,
                         equity_points: Optional[List[float]] = None,
                         theme_of: Optional[Dict] = None,
                         total_cap: float = TOTAL_EXPOSURE_CAP,
                         theme_cap: float = THEME_EXPOSURE_CAP,
                         dd_trigger: float = DRAWDOWN_TRIGGER,
                         dd_target: float = DRAWDOWN_TARGET) -> Dict:
    """三个闸门一起算，输出 violations + actions（只建议，不执行）。"""
    violations: List[Dict] = []
    actions: List[Dict] = []
    exp = total_exposure(positions, total_assets)
    if exp['exposure'] is not None and exp['exposure'] > total_cap:
        over = exp['marketValue'] - total_cap * _f(total_assets)
        violations.append({'type': 'total_exposure', 'value': exp['exposure'],
                            'cap': total_cap, 'excessValue': round(over, 2),
                            'note': '总敞口超硬上限'})
        actions.append({'type': 'reduce_total_exposure',
                        'targetValue': round(total_cap * _f(total_assets), 2),
                        'reduceValue': round(over, 2),
                        'note': '建议把总敞口压回上限内'})
    th = theme_exposure(positions, total_assets, theme_of)
    for it in th['items']:
        if it['ratio'] is not None and it['ratio'] > theme_cap:
            over = it['marketValue'] - theme_cap * _f(total_assets)
            violations.append({'type': 'theme_exposure', 'theme': it['theme'],
                                'value': it['ratio'], 'cap': theme_cap,
                                'excessValue': round(over, 2),
                                'note': '同题材合并超上限'})
            actions.append({'type': 'reduce_theme', 'theme': it['theme'],
                            'targetValue': round(theme_cap * _f(total_assets), 2),
                            'reduceValue': round(over, 2),
                            'note': '建议先减该题材里市值最大的票'})
    dd = drawdown_from_peak(equity_points or [])
    if dd['drawdown'] is not None and dd['drawdown'] <= -abs(dd_trigger):
        target_value = dd_target * _f(total_assets)
        reduce_value = max(0.0, exp['marketValue'] - target_value)
        violations.append({'type': 'drawdown_brake', 'value': dd['drawdown'],
                            'trigger': dd_trigger, 'targetExposure': dd_target,
                            'note': '组合回撤触发刹车'})
        actions.append({'type': 'brake_exposure', 'targetValue': round(target_value, 2),
                        'reduceValue': round(reduce_value, 2),
                        'note': '建议把敞口压到目标的 %d%%' % int(dd_target * 100)})
    return {
        'exposure': exp,
        'themes': th,
        'drawdown': dd,
        'caps': {'total': total_cap, 'theme': theme_cap,
                 'drawdownTrigger': dd_trigger, 'drawdownTarget': dd_target},
        'violations': violations,
        'actions': actions,
        'ok': not violations,
        'note': '只读闸门：只报违规与建议，不下单、不减仓、不改推送',
    }


# ===== 数据面（只读 + 每日快照留痕）=====
SNAPSHOT_TABLE = 'portfolio_guard_daily'


def ensure_snapshot_table(conn) -> None:
    """组合净值日快照表（幂等）。有了序列，回撤刹车才有分母。"""
    conn.execute("""CREATE TABLE IF NOT EXISTS %s (
        snap_date TEXT NOT NULL,
        user_id INTEGER,
        source TEXT,
        cash REAL,
        market_value REAL,
        total_assets REAL,
        created_at TEXT,
        PRIMARY KEY (snap_date, user_id, source))""" % SNAPSHOT_TABLE)


def record_snapshot(conn, user_id, source: str, cash: float,
                    market_value: float, total_assets: float) -> None:
    """写今天的组合净值快照（每天一行，覆盖当天重跑）。只写这张表。

    复查修正（2026-12-27）：SQLite 的 PRIMARY KEY 里 **NULL 不等于 NULL**，
    `(snap_date, user_id=NULL, source)` 不会冲突，`INSERT OR REPLACE` 每次都插新行 →
    实测同一天 3 行（user_id 全 NULL），`load_equity_series` 读到同一天多行、回撤分母失真。
    改为先按 (日期, 来源, 账号含 NULL) 删当天行再插，保证每天每账号每来源只一行。
    """
    ensure_snapshot_table(conn)
    import datetime as _dt
    now = _dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    snap = _dt.date.today().isoformat()
    if user_id is None:
        conn.execute("DELETE FROM %s WHERE snap_date=? AND source=? AND user_id IS NULL"
                     % SNAPSHOT_TABLE, (snap, source))
    else:
        conn.execute("DELETE FROM %s WHERE snap_date=? AND source=? AND user_id=?"
                     % SNAPSHOT_TABLE, (snap, source, user_id))
    conn.execute("""INSERT INTO %s
                    (snap_date, user_id, source, cash, market_value, total_assets, created_at)
                    VALUES (?,?,?,?,?,?,?)""" % SNAPSHOT_TABLE,
                (snap, user_id, source,
                 float(cash), float(market_value), float(total_assets), now))
    conn.commit()


def load_equity_series(conn, user_id=None, source: str = 'sim',
                       days: int = 90) -> List[float]:
    """组合净值序列（按日 total_assets 升序），供回撤刹车用。

    按日去重（同一天多行时取 created_at 最新的一行），避免历史脏数据把回撤分母带偏。
    """
    try:
        if user_id is None:
            cur = conn.execute("""SELECT snap_date, total_assets FROM %s
                                   WHERE source = ? ORDER BY snap_date DESC, created_at DESC LIMIT ?"""
                                % SNAPSHOT_TABLE, (source, int(days) * 3))
        else:
            cur = conn.execute("""SELECT snap_date, total_assets FROM %s
                                   WHERE source = ? AND user_id = ?
                                   ORDER BY snap_date DESC, created_at DESC LIMIT ?"""
                                % SNAPSHOT_TABLE, (source, user_id, int(days) * 3))
        per_day: Dict[str, float] = {}
        for r in cur.fetchall():
            d = r[0]
            if d is None or r[1] is None:
                continue
            if d not in per_day:          # 已按日期倒序 + created_at 倒序，第一条即最新
                per_day[d] = float(r[1])
            if len(per_day) >= int(days):
                break
        return list(reversed([per_day[d] for d in sorted(per_day.keys())]))
    except Exception:
        _quiet_swallow('services.portfolio.portfolio_guard', 'load_equity_series')
        return []


def _latest_closes(symbols: List[str]) -> Dict[str, float]:
    """从本地日K库取每只票的最新收盘价（不联网）。取不到就不给价。"""
    out: Dict[str, float] = {}
    if not symbols:
        return out
    try:
        from app.config import KLINE_HISTORY_ENABLED, KLINE_HISTORY_DB_PATH
        if not KLINE_HISTORY_ENABLED:
            return out
        import sqlite3 as _sq
        from pathlib import Path as _Path
        # 复查修正：Windows 反斜杠在 file: URI 里是转义符，统一走 Path.as_uri()（正斜杠）
        _uri = _Path(KLINE_HISTORY_DB_PATH).resolve().as_uri() + '?mode=ro'
        conn = _sq.connect(_uri, uri=True)
        cur = conn.cursor()
        for s in symbols:
            code = str(s)[-6:]
            row = cur.execute("""SELECT close FROM stock_daily
                                 WHERE symbol = ? ORDER BY date DESC LIMIT 1""", (code,)).fetchone()
            if row and row[0] is not None:
                out[str(s).lower()] = float(row[0])
        conn.close()
    except Exception:
        _quiet_swallow('services.portfolio.portfolio_guard', '_latest_closes')
    return out


def load_guard_snapshot(source: str = 'sim', user_id=None) -> Dict:
    """读持仓 + 现金 + 本地收盘价 -> 组合闸门体检（只读）。

    source='sim' 读模拟盘（sim_positions + sim_accounts.cash）；
    source='real' 读实盘（user_positions；本地没有现金表 -> 总资产不可算，
    敞口类闸门会标不可评，但回撤刹车仍可用）。

    复查修正（2026-12-27）：原来 `WHERE ? IS NULL OR user_id = ?` 在 user_id=None 时
    会把**所有账号的持仓合并**，而现金却 `LIMIT 1` 只取第一个账户 → 敞口分母/分子不同源。
    现在 user_id=None 时先定一个账号（模拟盘取第一个 sim_accounts 的 user_id），
    持仓与现金都按同一账号过滤。
    """
    from db.database import get_db_conn
    conn = get_db_conn()
    try:
        if source == 'real':
            if user_id is None:
                rows = conn.execute(
                    "SELECT symbol, name, shares, cost_price FROM user_positions WHERE user_id IS NULL"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT symbol, name, shares, cost_price FROM user_positions WHERE user_id = ?",
                    (user_id,)).fetchall()
            cash = None
        else:
            if user_id is None:
                crow0 = conn.execute(
                    "SELECT user_id, cash FROM sim_accounts ORDER BY user_id LIMIT 1").fetchone()
                if crow0 is not None:
                    user_id = crow0[0]
                    cash = float(crow0[1]) if crow0[1] is not None else None
                else:
                    cash = None
            else:
                crow = conn.execute("SELECT cash FROM sim_accounts WHERE user_id = ? LIMIT 1",
                                    (user_id,)).fetchone()
                cash = float(crow[0]) if crow and crow[0] is not None else None
            if user_id is None:
                rows = []
            else:
                rows = conn.execute(
                    "SELECT symbol, name, shares, cost_price FROM sim_positions WHERE user_id = ?",
                    (user_id,)).fetchall()
        symbols = [str(r[0]) for r in rows]
        closes = _latest_closes(symbols)
        positions = []
        mv_total = 0.0
        price_src = 'local_daily_close'
        for sym, name, shares, cost in rows:
            key = str(sym).lower()
            px = closes.get(key)
            src = 'local_daily_close'
            if px is None:
                px = float(cost or 0)
                src = 'cost_price_fallback'
                price_src = 'cost_price_fallback'
            mv = float(shares or 0) * px
            mv_total += mv
            positions.append({'symbol': key, 'name': name, 'shares': float(shares or 0),
                              'price': px, 'priceSource': src, 'marketValue': round(mv, 2)})
        total_assets = (float(cash or 0) + mv_total) if cash is not None else None
        try:
            ensure_snapshot_table(conn)
        except Exception:
            _quiet_swallow('services.portfolio.portfolio_guard', 'ensure_snapshot_table')
        series = load_equity_series(conn, user_id, source)
        theme_of = {}
        try:
            from db.dal.hot import load_stock_concept_tags
            concepts = load_stock_concept_tags() or {}
            for sym, tags in concepts.items():
                if tags:
                    theme_of[str(sym).lower()] = str(tags[0])
        except Exception:
            _quiet_swallow('services.portfolio.portfolio_guard', 'load_stock_concept_table')
        plan = plan_portfolio_guard(positions, total_assets or 0.0, series, theme_of)
        plan['source'] = source
        plan['cash'] = cash
        plan['priceSource'] = price_src
        plan['positions'] = positions
        plan['equitySeriesDays'] = len(series)
        base = '只读闸门：只报违规与建议，不下单、不减仓、不改推送'
        if total_assets is None:
            plan['note'] = '实盘没有现金表，总资产不可算 -> 总敞口/同题材闸门本轮不可评（回撤刹车仍可用）'
        elif len(series) < 2:
            plan['note'] = base + '；净值快照不足 2 天，回撤刹车本轮不可评（每天记一行快照，攒够才有分母）'
        if cash is not None and total_assets is not None:
            try:
                record_snapshot(conn, user_id, source, cash, mv_total, total_assets)
            except Exception:
                _quiet_swallow('services.portfolio.portfolio_guard', 'record_snapshot')
        return plan
    finally:
        try:
            conn.close()
        except Exception:
            _quiet_swallow('services.portfolio.portfolio_guard', 'close_conn')
