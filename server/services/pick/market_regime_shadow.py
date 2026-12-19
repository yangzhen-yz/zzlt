"""market_regime_shadow.py - 大盘择时影子臂（2026-11-26，**只记录、不改推荐/评分/实盘**）

补的是哪一块
------------
选股 alpha≈0 已证（factor_lab 追涨因子全负、rec_sim_daily 单笔≈0），卖出端已到位，
数据支持最强的剩余杠杆是"大盘弱势时空仓/减仓"——行业轮动回测里收益主要来自均线过滤
躲熊市（回撤 42%→29%），按月超额 -8.87%~+5.41% 的剧烈波动也指向系统性风险才是拖累。

但系统里"择时"是散的：trend gate（个股趋势门槛）、追高区 zone gate、anti_drop 大盘腿
都只是个股侧过滤，**没有一条"今天该满仓还是空仓"的市场级信号臂**。这个模块就是那条臂，
先挂影子攒对照数据，攒够 20 个交易日（holdout 11-27 结束后从 11-28 起算）再裁决是否生效。

信号口径（先验规则，本轮不寻优，逐条能报数）
--------------------------------------------
基准 = 沪深300（sh000300，index_daily 本地表，716 行，2023-12~今）。
每交易日算 MA20 / MA60，用"收盘价与均线、长短均线关系"给出三档：

  risk_on   收盘>MA20 且 MA20>MA60          → 建议仓位 1.0（趋势向上）
  risk_off  收盘<MA20 且 MA20<MA60          → 建议仓位 0.0（趋势向下，空仓）
  neutral   其余（多头但破 MA20 / 空头但站上 MA20 等） → 建议仓位 0.5

同时记录 close/ma20/ma60 与"距 MA20 百分比"，让裁决时能复核信号、也能换规则重算。

次日收益回填 = 验证预测力的关键
------------------------------
信号是 T 日盘后算的，T+1 收益当时未知。所以每次 run 先把"上一条信号对应的 T+1 实际
指数收益"用已落库的指数日线回填（next_ret_pct），再写今天的新信号。这样每天既有新信号，
也在持续验证旧信号——攒够样本就能回答"risk_off 那些天，次日是不是真的更差"。

纪律
----
- `market_regime_shadow_enabled=False`（或覆盖表=0）时 `run_daily()` 直接返回、不建表不写库，
  等价于改造前。
- 只读 index_daily，不碰 daily_recommendations / strategy_snapshot / 任何评分与推送。
- 这是影子，不是已验证策略。doc 里必须保持"影子/未裁决"状态，不得写成已上线。
"""
import os
import sqlite3
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from services.support.quiet import swallow as _quiet_swallow

_DEFAULT_INDEX = 'sh000300'
_ON, _OFF, _NEUTRAL = 'risk_on', 'risk_off', 'neutral'
_POS = {_ON: 1.0, _NEUTRAL: 0.5, _OFF: 0.0}

_DDL = '''CREATE TABLE IF NOT EXISTS market_regime_shadow (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sig_date TEXT NOT NULL,
    index_symbol TEXT NOT NULL,
    close REAL,
    ma20 REAL,
    ma60 REAL,
    dist_ma20_pct REAL,
    state TEXT NOT NULL,
    suggested_pos REAL NOT NULL,
    next_date TEXT DEFAULT '',
    next_ret_pct REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(sig_date, index_symbol)
)'''


def _cfg(name: str, default):
    try:
        from app import config
        return getattr(config, name, default)
    except Exception:
        return default


def enabled() -> bool:
    """热读覆盖表，读不到退 config 默认（True=只记录）。"""
    try:
        from services.support import app_settings
        v = app_settings.value('market_regime_shadow_enabled')
        if v is not None:
            return bool(v)
    except Exception:
        _quiet_swallow('services.pick.market_regime_shadow', '<module>')
    return bool(_cfg('MARKET_REGIME_SHADOW_ENABLED', True))


def index_symbol() -> str:
    return str(_cfg('MARKET_REGIME_INDEX', _DEFAULT_INDEX))


def _conn():
    from db.database import get_db_conn
    return get_db_conn(wait_for_lock=True)


def _ensure_table(conn) -> None:
    conn.execute(_DDL)


def _load_series(conn, symbol: str) -> List[Tuple[str, float]]:
    """指数收盘序列，日期升序。index_daily 表是 15:15 由 job_index_daily 落的。"""
    rows = conn.execute(
        'SELECT date, close FROM index_daily WHERE symbol=? AND close IS NOT NULL ORDER BY date',
        (symbol,)).fetchall()
    return [(str(r[0]), float(r[1])) for r in rows]


def _ma(vals: List[float], n: int, end: int) -> Optional[float]:
    """[0,end] 闭区间最后 n 根的均值；不足 n 根返回 None，不伪造。"""
    if end + 1 < n:
        return None
    return sum(vals[end - n + 1:end + 1]) / float(n)


def classify(close: float, ma20: Optional[float], ma60: Optional[float]) -> Optional[str]:
    """先验三档规则；均线缺失（上市不足）返回 None，不猜。"""
    if ma20 is None or ma60 is None or close is None:
        return None
    if close > ma20 and ma20 > ma60:
        return _ON
    if close < ma20 and ma20 < ma60:
        return _OFF
    return _NEUTRAL


def compute_signal(symbol: Optional[str] = None) -> Optional[Dict]:
    """用本地指数日线算最新一条信号（纯函数式，不写库）。"""
    sym = symbol or index_symbol()
    conn = None
    try:
        conn = _conn()
        series = _load_series(conn, sym)
        if len(series) < 60:
            return None
        dates = [d for d, _ in series]
        closes = [c for _, c in series]
        i = len(closes) - 1
        close, ma20, ma60 = closes[i], _ma(closes, 20, i), _ma(closes, 60, i)
        state = classify(close, ma20, ma60)
        if state is None:
            return None
        return {
            'sig_date': dates[i], 'index_symbol': sym, 'close': close,
            'ma20': ma20, 'ma60': ma60,
            'dist_ma20_pct': round((close / ma20 - 1) * 100.0, 4) if ma20 else None,
            'state': state, 'suggested_pos': _POS[state],
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                _quiet_swallow('services.pick.market_regime_shadow', '<module>')


def _backfill_next(conn, symbol: str) -> int:
    """把 next_ret_pct 为空的信号，用已落库的指数日线回填下一天实际收益。返回回填条数。"""
    pending = conn.execute(
        '''SELECT id, sig_date FROM market_regime_shadow
           WHERE index_symbol=? AND next_ret_pct IS NULL ORDER BY sig_date''',
        (symbol,)).fetchall()
    if not pending:
        return 0
    series = _load_series(conn, symbol)
    idx = {d: (i, c) for i, (d, c) in enumerate(series)}
    filled = 0
    for rid, sig_date in pending:
        hit = idx.get(str(sig_date))
        if not hit:
            continue
        i, c0 = hit
        if i + 1 >= len(series):
            continue  # 次日还没收盘，留空下次回填
        next_date, c1 = series[i + 1]
        if not c0:
            continue
        conn.execute(
            '''UPDATE market_regime_shadow SET next_date=?, next_ret_pct=?, updated_at=?
               WHERE id=?''',
            (next_date, round((c1 / c0 - 1) * 100.0, 4), datetime.now().isoformat(timespec='seconds'), rid))
        filled += 1
    return filled


def run_daily(sig_date: Optional[str] = None) -> Dict:
    """每日影子入口：先回填旧信号的次日收益，再算并落今日信号。幂等。"""
    if not enabled():
        return {'ok': False, 'skipped': True, 'reason': 'disabled'}
    conn = None
    try:
        conn = _conn()
        _ensure_table(conn)
        sym = index_symbol()
        filled = _backfill_next(conn, sym)

        sig = compute_signal(sym)
        if sig is None:
            return {'ok': False, 'reason': 'insufficient_index_history', 'backfilled': filled}
        day = str(sig_date or sig['sig_date'])
        now = datetime.now().isoformat(timespec='seconds')
        conn.execute(
            '''INSERT INTO market_regime_shadow
               (sig_date, index_symbol, close, ma20, ma60, dist_ma20_pct, state,
                suggested_pos, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(sig_date, index_symbol) DO UPDATE SET
                 close=excluded.close, ma20=excluded.ma20, ma60=excluded.ma60,
                 dist_ma20_pct=excluded.dist_ma20_pct, state=excluded.state,
                 suggested_pos=excluded.suggested_pos, updated_at=excluded.updated_at''',
            (day, sym, sig['close'], sig['ma20'], sig['ma60'], sig['dist_ma20_pct'],
             sig['state'], sig['suggested_pos'], now, now))
        conn.commit()
        return {'ok': True, 'date': day, 'index': sym, 'state': sig['state'],
                'suggested_pos': sig['suggested_pos'], 'backfilled': filled}
    except Exception as e:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                _quiet_swallow('services.pick.market_regime_shadow', '<module>')
        return {'ok': False, 'error': str(e)}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                _quiet_swallow('services.pick.market_regime_shadow', '<module>')


def stats() -> Dict:
    """影子对照现状（给裁决用）：各状态样本数与已回填的次日收益均值。"""
    conn = None
    try:
        conn = _conn()
        _ensure_table(conn)
        rows = conn.execute(
            '''SELECT state, count(*) n, count(next_ret_pct) filled,
                      avg(next_ret_pct) avg_next
               FROM market_regime_shadow GROUP BY state''').fetchall()
        out = {}
        for state, n, filled, avg in rows:
            out[state] = {'n': n, 'filled': filled,
                          'avg_next_pct': round(avg, 4) if avg is not None else None}
        return out
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                _quiet_swallow('services.pick.market_regime_shadow', '<module>')
