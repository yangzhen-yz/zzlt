# -*- coding: utf-8 -*-
"""leader_reseal_forward.py - 龙头「分歧转一致」通道前向台账（2026-12-19）

为什么要有它
------------
`leader_reseal_log` 只记「触发那一刻」，不回答「推完以后赚不赚钱」；而主回测曲线
（`rec_sim.py`）吃的是 `daily_recommendations`（14:45 推荐、尾盘买），这条通道是盘中
09:31~14:57 触发、按封板/突破价买入，口径不同不能混算。所以单独建一张前向表：收盘后把
每条触发（含 `pushed=0` 的 quota / cooldown / pushed_other 行）按「触发价买入 → 下一交易日
开盘/收盘/最高/最低」回填，攒两周后直接看胜率/期望，再决定要不要调参或并入主曲线。

口径（费用与 rec_sim 同一把尺子）
--------------------------------
  · 入场价 = `leader_reseal_log.price`（推送文案里那一刻的价格：reseal 为涨停价、breakout 为
    触发价）；这是"看到推送时"的参考价，不假设排板成交。
  · 出场 = 下一交易日（`history_kline.db.stock_daily` 第一根 `date > push_date` 的日K）的
    开盘/收盘/最高/最低；`ret_*_pct` 均为相对入场价的**毛收益**（%），
    净收益 = 毛收益 − `FEE_PCT`（0.152%，佣金万5×2 + 印花万5 + 过户万0.1）。
  · T+1 一字跌停（次日最高价 ≤ 跌停价+0.005）记 `t1_yizi_down=1`——那天开盘卖不掉，
    `ret_open_pct` 只作参考，汇总里单列。
  · 只回填有 T+1 日K 的行；最后一天的行保持 `pending`，下次收盘后自动补。幂等：重复跑不翻倍。
  · 只读 `history_kline.db` + 写 `leader_reseal_forward`；不改推送/评分/门槛/日志表。
"""
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

from app.config import (KLINE_HISTORY_DB_PATH, LEADER_RESEAL_FORWARD_ENABLED,
                        LEADER_RESEAL_FORWARD_TIME)
from db.database import get_db_conn
from services.support.quiet import swallow as _quiet_swallow

FEE_PCT = 0.152          # 往返费用近似（与 exit_seal_shadow / rec_sim 同口径）
EPS = 0.005              # 价格比较容差（与 leader_reseal 同口径）

_DDL = '''CREATE TABLE IF NOT EXISTS leader_reseal_forward (
    push_date      TEXT NOT NULL,
    symbol         TEXT NOT NULL,
    name           TEXT,
    trigger_type   TEXT,
    seal_kind      TEXT,
    pushed         INTEGER,
    reason         TEXT,
    entry_price    REAL,
    leader_height  INTEGER,
    next_date      TEXT,
    next_open      REAL,
    next_high      REAL,
    next_low       REAL,
    next_close     REAL,
    ret_open_pct   REAL,
    ret_close_pct  REAL,
    ret_high_pct   REAL,
    ret_low_pct    REAL,
    t1_yizi_down   INTEGER,
    status         TEXT NOT NULL DEFAULT 'pending',
    updated_at     TEXT,
    PRIMARY KEY (push_date, symbol)
)'''


def enabled() -> bool:
    """开关（模块级常量，便于自测直接改）。"""
    return bool(LEADER_RESEAL_FORWARD_ENABLED)


def _ensure_table(conn) -> None:
    # 顺带把 leader_reseal_log 的老库补列（seal_kind）跑一遍，避免表还没被盘中扫描碰过时 SELECT 缺列
    try:
        from services.pick.leader_reseal import _ensure_table as _lr_ensure
        _lr_ensure(conn)
    except Exception:
        _quiet_swallow('services.pick.leader_reseal_forward', '_ensure_table')
    conn.execute(_DDL)


def _q(conn, sql: str, params=()) -> List[Dict]:
    cur = conn.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _limit_down(prev_close: float) -> float:
    """主板跌停价：昨收 ×0.9 四舍五入到分（与 limit_up_price 同一式）。"""
    return round(float(prev_close) * 0.9 + 1e-9, 2)


def _next_bar(symbol: str, push_date: str) -> Optional[Dict]:
    """读 history_kline.db（只读）：push_date 之后第一根日K + push_date 当日收盘（算跌停价用）。"""
    try:
        uri = Path(KLINE_HISTORY_DB_PATH).resolve().as_uri() + '?mode=ro'
        conn = sqlite3.connect(uri, uri=True, timeout=15)
    except (sqlite3.Error, ValueError, OSError):
        return None
    try:
        code = (symbol or '')[-6:]
        bar = conn.execute(
            'SELECT date, open, high, low, close FROM stock_daily '
            'WHERE symbol=? AND date>? ORDER BY date LIMIT 1', (code, push_date)).fetchone()
        if not bar:
            return None
        prev = conn.execute(
            'SELECT close FROM stock_daily WHERE symbol=? AND date<=? ORDER BY date DESC LIMIT 1',
            (code, push_date)).fetchone()
        return {'date': bar[0], 'open': float(bar[1] or 0), 'high': float(bar[2] or 0),
                'low': float(bar[3] or 0), 'close': float(bar[4] or 0),
                'prev_close': float(prev[0] or 0) if prev else 0.0}
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _calc_returns(entry: float, bar: Dict) -> Dict:
    """入场价 → 次日 OHLC 的毛收益（%）与 T+1 一字跌停标记。纯函数。"""
    out: Dict = {'next_date': bar['date'], 'next_open': bar['open'], 'next_high': bar['high'],
                 'next_low': bar['low'], 'next_close': bar['close'],
                 'ret_open_pct': None, 'ret_close_pct': None, 'ret_high_pct': None,
                 'ret_low_pct': None, 't1_yizi_down': 0}
    if entry <= 0:
        return out
    out['ret_open_pct'] = round((bar['open'] / entry - 1) * 100, 3)
    out['ret_close_pct'] = round((bar['close'] / entry - 1) * 100, 3)
    out['ret_high_pct'] = round((bar['high'] / entry - 1) * 100, 3)
    out['ret_low_pct'] = round((bar['low'] / entry - 1) * 100, 3)
    pc = float(bar.get('prev_close') or 0)
    if pc > 0 and bar['high'] > 0 and bar['high'] <= _limit_down(pc) + EPS:
        out['t1_yizi_down'] = 1
    return out


def backfill(day: Optional[str] = None, now: Optional[datetime] = None) -> Dict:
    """回填所有 pending 触发的 T+1 收益；幂等。返回计数给日志/自测看。"""
    if not enabled():
        return {'ok': False, 'reason': 'disabled'}
    now = now or datetime.now()
    day = day or now.strftime('%Y-%m-%d')
    conn = get_db_conn()
    try:
        _ensure_table(conn)
        logs = _q(conn, 'SELECT push_date, symbol, name, trigger_type, seal_kind, pushed, reason, '
                        'price, leader_height FROM leader_reseal_log ORDER BY push_date, symbol')
        done = {(r['push_date'], r['symbol']): r['status']
                for r in _q(conn, 'SELECT push_date, symbol, status FROM leader_reseal_forward')}
        filled = pending = skipped = 0
        now_s = now.strftime('%Y-%m-%d %H:%M:%S')
        for lg in logs:
            key = (lg['push_date'], lg['symbol'])
            if done.get(key) == 'done':
                skipped += 1
                continue
            entry = float(lg.get('price') or 0)
            bar = _next_bar(lg['symbol'], lg['push_date'])
            if not bar or entry <= 0:
                conn.execute(
                    'INSERT OR IGNORE INTO leader_reseal_forward'
                    '(push_date,symbol,name,trigger_type,seal_kind,pushed,reason,entry_price,'
                    ' leader_height,status,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    (lg['push_date'], lg['symbol'], lg.get('name'), lg.get('trigger_type'),
                     lg.get('seal_kind') or '', lg.get('pushed'), lg.get('reason'), entry,
                     lg.get('leader_height'), 'pending', now_s))
                pending += 1
                continue
            ret = _calc_returns(entry, bar)
            conn.execute(
                'INSERT OR REPLACE INTO leader_reseal_forward'
                '(push_date,symbol,name,trigger_type,seal_kind,pushed,reason,entry_price,'
                ' leader_height,next_date,next_open,next_high,next_low,next_close,'
                ' ret_open_pct,ret_close_pct,ret_high_pct,ret_low_pct,t1_yizi_down,status,updated_at)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (lg['push_date'], lg['symbol'], lg.get('name'), lg.get('trigger_type'),
                 lg.get('seal_kind') or '', lg.get('pushed'), lg.get('reason'), entry,
                 lg.get('leader_height'), ret['next_date'], ret['next_open'], ret['next_high'],
                 ret['next_low'], ret['next_close'], ret['ret_open_pct'], ret['ret_close_pct'],
                 ret['ret_high_pct'], ret['ret_low_pct'], ret['t1_yizi_down'], 'done', now_s))
            filled += 1
        conn.commit()
    finally:
        conn.close()
    return {'ok': True, 'day': day, 'scanned': len(logs), 'filled': filled,
            'pending': pending, 'skipped': skipped}


def _agg(rows: List[Dict]) -> Dict:
    n = len(rows)
    if not n:
        return {'n': 0}

    def _avg(key: str) -> Optional[float]:
        vals = [float(r[key]) for r in rows if r.get(key) is not None]
        return round(sum(vals) / len(vals), 3) if vals else None

    opens = [float(r['ret_open_pct']) for r in rows if r.get('ret_open_pct') is not None]
    avg_open = _avg('ret_open_pct')
    avg_close = _avg('ret_close_pct')
    return {
        'n': n,
        'win_open_pct': round(sum(1 for v in opens if v > 0) / len(opens) * 100, 1) if opens else None,
        'avg_open_gross': avg_open,
        'avg_open_net': round(avg_open - FEE_PCT, 3) if avg_open is not None else None,
        'avg_close_gross': avg_close,
        'avg_close_net': round(avg_close - FEE_PCT, 3) if avg_close is not None else None,
        'avg_high': _avg('ret_high_pct'),
        'avg_low': _avg('ret_low_pct'),
        't1_yizi_down': sum(int(r.get('t1_yizi_down') or 0) for r in rows),
    }


def summary(days: int = 30, as_of: Optional[str] = None) -> Dict:
    """近 N 个自然日内已回填触发的胜率/期望汇总（毛/净、按触发类型/封板形态/是否推送分组）。"""
    as_of = as_of or datetime.now().strftime('%Y-%m-%d')
    try:
        since = (datetime.strptime(as_of, '%Y-%m-%d') - timedelta(days=int(days))).strftime('%Y-%m-%d')
    except ValueError:
        since = as_of
    conn = get_db_conn()
    try:
        _ensure_table(conn)
        rows = _q(conn, "SELECT * FROM leader_reseal_forward WHERE status='done' AND push_date>=? "
                        "ORDER BY push_date, symbol", (since,))
        pend = _q(conn, "SELECT COUNT(1) AS n FROM leader_reseal_forward WHERE status='pending'")[0]['n']
    finally:
        conn.close()
    out: Dict = {'since': since, 'as_of': as_of, 'pending': int(pend or 0), 'all': _agg(rows)}
    out['by_trigger'] = {
        k: _agg([r for r in rows if (r.get('trigger_type') or '') == k])
        for k in sorted({(r.get('trigger_type') or '') for r in rows})}
    out['by_seal_kind'] = {
        (k or '—'): _agg([r for r in rows if (r.get('seal_kind') or '') == k])
        for k in sorted({(r.get('seal_kind') or '') for r in rows})}
    out['by_pushed'] = {}
    for key, want in (('pushed', 1), ('blocked', 0)):
        sub = [r for r in rows if (1 if int(r.get('pushed') or 0) == 1 else 0) == want]
        if sub:
            out['by_pushed'][key] = _agg(sub)
    return out


def run_daily(day: Optional[str] = None, now: Optional[datetime] = None) -> Dict:
    """调度入口：回填 + 返回计数（summary 由脚本/接口另调）。"""
    return backfill(day=day, now=now)


if __name__ == '__main__':
    import json
    if '--backfill' in sys.argv:
        print(json.dumps(run_daily(), ensure_ascii=False))
    else:
        print(json.dumps(summary(), ensure_ascii=False, indent=2))
