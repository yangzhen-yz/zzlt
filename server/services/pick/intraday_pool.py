"""intraday_pool.py - 当日强势补充池（2026-12-13，用户「池子必须结合当天」）

为什么要有它
------------
盘前海选池（`candidate_pool`）用的是 **T-1 收盘日K**，09:00 落库、`pool_date` 写的是
前一交易日。2026-12-10 实拍：当天全市场 59 涨停 / 1 跌停（普涨），但推送池只有 17 只
（12-09 收盘的海选只出 15 只 + 自选 2 只），当天最强的若羽臣 +6.11%、地铁设计 +6.37%
**根本不在池里**；池内两只（平高电气 +1.6%、罗莱生活 +0.8%）全天在"弱势区"被闸门拦，
372 轮推送 0 条。12-11 换成 12-10 的 29 只池子，那两只才进池并被推。
根因不是方向判断，是**入口滞后一天 + 池子太薄**。

本模块只做一件事：盘中用**实时行情**从选票范围（主板 + 非ST + 市值/流动性达标）里
筛出"当日强势且还买得到"的票，落 `intraday_pool_daily`，供推送链与推荐主链并入。
它不评分、不改权重、不替代海选池，也不保证一定推送——推送仍要过评分/量比/涨幅段闸门。

口径
----
  · 涨幅 2.0% ≤ chg < 9.5%：低开弱势（0~2%）是复盘实测负期望段，接近涨停（≥9.5%）
    买不到，都排除；
  · 量比 ≥ 1.5：当日有资金关注，不是缩量阴跌；
  · 排序按量比降序、涨幅降序，取前 N（默认 20）；
  · 行情覆盖不足 60% 时**保留上一次结果**，不用半截数据覆盖（与日K同步同一套保守原则）。

调用方
------
  · `services/support/push.py::_load_pool_symbols()` 每轮并入（盘中每 60 秒）；
  · `services/pick/recommend.py` 生成推荐前并入（13:30/14:05/14:45 批次能吃到当天数据）；
  · `core/scheduler.py` 按 `INTRADAY_POOL_TIMES` 定时刷新（09:40/10:10/10:40/11:10/
    13:25/14:00/14:40），错开推荐批次，先刷新再生成。
"""
import asyncio
import time
from datetime import datetime, time as dtime
from typing import Dict, List, Optional

from app.config import (INTRADAY_POOL_ENABLED, INTRADAY_POOL_MAX_GAIN,
                        INTRADAY_POOL_MAX_SCAN, INTRADAY_POOL_MIN_GAIN,
                        INTRADAY_POOL_MIN_VOL_RATIO, INTRADAY_POOL_THROTTLE_MIN,
                        INTRADAY_POOL_TIMES, INTRADAY_POOL_TOP_N)
from db.database import get_db_conn
from services.data.trading_calendar import is_trading_day

_DDL = '''CREATE TABLE IF NOT EXISTS intraday_pool_daily (
    pool_date    TEXT NOT NULL,
    symbol       TEXT NOT NULL,
    name         TEXT,
    change_pct   REAL,
    volume_ratio REAL,
    price        REAL,
    source       TEXT NOT NULL,
    created_at   TEXT,
    PRIMARY KEY (pool_date, symbol)
)'''

# 最近一次刷新的状态（进程内存，只给日志/自测看，不参与业务判断）
_LAST = {'ts': 0.0, 'day': '', 'scanned': 0, 'picked': 0}
# load_today 的 60 秒缓存：推送链每 60 秒调一次，没必要每轮都查库
_LOAD_CACHE = {'ts': 0.0, 'day': '', 'rows': []}


def _today(now: Optional[datetime] = None) -> str:
    return (now or datetime.now()).strftime('%Y-%m-%d')


def _prefixed(code: str) -> str:
    """裸代码转带前缀；已是 sh/sz 前缀的原样返回，非法返回空串。"""
    c = (code or '').strip().lower()
    if c.startswith(('sh', 'sz')) and len(c) == 8:
        return c
    if len(c) == 6 and c.isdigit():
        return ('sh' if c[0] == '6' else 'sz') + c
    return ''


def _pick_rows(quotes: List[Dict], top_n: Optional[int] = None) -> List[Dict]:
    """从实时行情里筛当日强势票。纯函数，自测直接喂假数据。"""
    top_n = int(top_n or INTRADAY_POOL_TOP_N)
    rows: List[Dict] = []
    seen = set()
    for q in (quotes or []):
        sym = _prefixed(q.get('symbol') or q.get('code') or '')
        if not sym or sym in seen:
            continue
        try:
            chg = float(q.get('changePercent') or 0)
            vr = float(q.get('volumeRatio') or 0)
            price = float(q.get('price') or q.get('currentPrice') or 0)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        if not (INTRADAY_POOL_MIN_GAIN <= chg < INTRADAY_POOL_MAX_GAIN):
            continue
        if vr < INTRADAY_POOL_MIN_VOL_RATIO:
            continue
        seen.add(sym)
        rows.append({
            'symbol': sym,
            'name': q.get('name') or '',
            'change_pct': round(chg, 2),
            'volume_ratio': round(vr, 2),
            'price': round(price, 3),
            'source': 'intraday',
        })
    rows.sort(key=lambda r: (r['volume_ratio'], r['change_pct']), reverse=True)
    return rows[:top_n]


async def _fetch_quotes(symbols: List[str]) -> List[Dict]:
    """腾讯批量行情（100 只/批并发）；单批失败只丢该批，不影响其它批。"""
    from services.data.stock import fetch_with_retry, parse_tencent_batch_data

    async def _one(batch: List[str]):
        try:
            raw = await fetch_with_retry(','.join(batch))
            return parse_tencent_batch_data(raw)
        except Exception as e:
            print(f'[当日强势池] 批次失败（{len(batch)} 只）: {type(e).__name__}: {e}')
            return []

    tasks = [_one(symbols[i:i + 100]) for i in range(0, len(symbols), 100)]
    out: List[Dict] = []
    for r in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(r, Exception):
            continue
        out.extend(r)
    return out


def _write_rows(day: str, rows: List[Dict]) -> None:
    conn = get_db_conn()
    try:
        conn.execute(_DDL)
        conn.execute('DELETE FROM intraday_pool_daily WHERE pool_date=?', (day,))
        if rows:
            conn.executemany(
                'INSERT OR REPLACE INTO intraday_pool_daily'
                '(pool_date,symbol,name,change_pct,volume_ratio,price,source,created_at)'
                ' VALUES(?,?,?,?,?,?,?,?)',
                [(day, r['symbol'], r['name'], r['change_pct'], r['volume_ratio'],
                  r['price'], r['source'], datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
                 for r in rows])
        conn.commit()
    finally:
        conn.close()


def _read_rows(day: str) -> List[Dict]:
    conn = get_db_conn()
    try:
        conn.execute(_DDL)
        cur = conn.execute(
            'SELECT symbol,name,change_pct,volume_ratio,price FROM intraday_pool_daily'
            ' WHERE pool_date=? ORDER BY volume_ratio DESC, change_pct DESC', (day,))
        return [{'symbol': r[0], 'name': r[1], 'change_pct': r[2],
                 'volume_ratio': r[3], 'price': r[4]} for r in cur.fetchall()]
    except Exception as e:
        print(f'[当日强势池] 读取失败（本轮不并入）: {type(e).__name__}: {e}')
        return []
    finally:
        conn.close()


async def refresh(force: bool = False, now: Optional[datetime] = None) -> Dict:
    """刷新当日强势池。返回 dict 只给日志/自测看，调用方不需要处理异常。"""
    now = now or datetime.now()
    if not INTRADAY_POOL_ENABLED and not force:
        return {'ok': False, 'reason': 'disabled'}
    day = _today(now)
    if not force:
        if not is_trading_day(day):
            return {'ok': False, 'reason': 'non_trading_day'}
        if not (dtime(9, 30) <= now.time() <= dtime(15, 0)):
            return {'ok': False, 'reason': 'outside_window'}
        if _LAST['ts'] and time.time() - _LAST['ts'] < INTRADAY_POOL_THROTTLE_MIN * 60:
            return {'ok': False, 'reason': 'throttled'}

    from services.data import universe
    try:
        raw = universe.selectable_symbols()
    except Exception as e:
        print(f'[当日强势池] 选票范围读取失败: {type(e).__name__}: {e}')
        return {'ok': False, 'reason': 'universe_error'}
    symbols = [s for s in (_prefixed(x) for x in raw) if s][:int(INTRADAY_POOL_MAX_SCAN)]
    if not symbols:
        return {'ok': False, 'reason': 'empty_universe'}

    quotes = await _fetch_quotes(symbols)
    # 半截数据不许覆盖：覆盖不足 60% 时保留上一次结果，等下一轮
    if len(quotes) < max(1, int(len(symbols) * 0.6)):
        print(f'[当日强势池 {now:%H:%M:%S}] 行情覆盖不足（{len(quotes)}/{len(symbols)}），'
              f'保留上一次结果')
        return {'ok': False, 'reason': 'low_coverage',
                'fetched': len(quotes), 'total': len(symbols)}

    rows = _pick_rows(quotes)
    _write_rows(day, rows)
    _LAST.update({'ts': time.time(), 'day': day,
                  'scanned': len(symbols), 'picked': len(rows)})
    _LOAD_CACHE.update({'ts': 0.0, 'day': '', 'rows': []})
    sample = '、'.join(f"{r['name']}({r['change_pct']:+.1f}%/量比{r['volume_ratio']:.1f})"
                       for r in rows[:5])
    print(f'[当日强势池 {now:%H:%M:%S}] 扫描 {len(symbols)} 只 → 命中 {len(rows)} 只并落库'
          f'（涨幅 {INTRADAY_POOL_MIN_GAIN}~{INTRADAY_POOL_MAX_GAIN}%、'
          f'量比≥{INTRADAY_POOL_MIN_VOL_RATIO}）'
          + (f'；{sample}' if sample else ''))
    return {'ok': True, 'day': day, 'scanned': len(symbols),
            'picked': len(rows), 'symbols': [r['symbol'] for r in rows]}


def load_today(limit: Optional[int] = None) -> List[str]:
    """今日强势池代码（带前缀），按量比降序；60 秒缓存。无数据返回 []。"""
    day = _today()
    if _LOAD_CACHE['day'] == day and time.time() - _LOAD_CACHE['ts'] < 60:
        rows = _LOAD_CACHE['rows']
    else:
        rows = _read_rows(day)
        _LOAD_CACHE.update({'ts': time.time(), 'day': day, 'rows': rows})
    n = int(limit or INTRADAY_POOL_TOP_N)
    return [r['symbol'] for r in rows[:n]]


def status() -> Dict:
    """给日志/接口用的轻量状态。"""
    rows = _read_rows(_today())
    return {'day': _today(), 'count': len(rows),
            'last_refresh_ts': _LAST['ts'], 'last_scanned': _LAST['scanned'],
            'last_picked': _LAST['picked'],
            'times': list(INTRADAY_POOL_TIMES),
            'enabled': bool(INTRADAY_POOL_ENABLED)}
