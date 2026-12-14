# -*- coding: utf-8 -*-
"""seal_confirm_shadow.py - 封板确认腿影子（2026-12-14，P0-1 · 只记录，不改任何动作）

一句话：**把"尾盘封板确认"当入场条件来量——每天收盘后把当天每条推荐按
「收盘封死 / 触板未封住（炸板）/ 未触板」三态拆开，各算两条腿，攒够样本再回答
"炸板票该不该从推荐里剔掉"。线上候选、评分、门槛、推送、出口文案一字不动。**

为什么建这条腿（数字都是 2026-12-14 本会话实测，主表 300 笔 / 2026-05-14~12-10，费用双边 0.152%）：
  · 尾盘买→次日开盘卖，**可成交**那 150 笔：−0.962% / 胜率 31.3% / 按日 t=−3.91；
    **收盘封死（买不到）**那 150 笔隔夜毛 +2.434% / 胜率 69.3%。正期望全在买不到的那一半。
  · 可成交集里再分层：**炸板（触板未封住）n=25 −2.015% / 胜率 16.0% / t=−3.21**，
    未触板 n=123 −0.749% / 胜率 35.0%。炸板是全表最差的一档。
  · 现有 `exit_seal_shadow`（台账第 15 条）量的是**出口**分叉（封住拿隔夜 / 没封住当天走），
    12-05 已裁决"判据过但不上线"，卡点是可买样本太少。本臂量的是**入口**侧：
    炸板票压根不该进推荐——两件事不同表、不同判据，不混算。

口径边界（如实写在这里，别等裁决时才发现）：
  · 入场价＝**推荐当时的价**（`daily_recommendations.change_percent`，用涨幅比值算收益，
    绕开前复权/原始价混算，函数直接复用 `exit_seal_shadow`）；不是尾盘收盘价。
    所以"当天收盘走"这条腿在这里**有意义**（exit_seal 的 ② 腿同口径）。
  · 三态用**日K**判：`touched`＝当日最高价 ≥ 涨停价；`seal_close`＝收盘价 ≥ 涨停价；
    `state`＝sealed / zhaban / none。涨停价按前收精确算 `round(前收×(1+板幅), 2)`。
    另存 `seal_last_batch`＝当天最后一个批次快照的涨幅是否达涨停（**当时看得到的东西**，
    多数是 14:45），线上真要执行就看 14:57 现场，这两个字段不等行的行逐条可查。
  · **封死组买不到**（尾盘钉在涨停价上排队），所以它只作描述（隔夜溢价有多肥），
    **不进任何判据**——把它算进期望就是 11-28 已经否掉过的"封板幻觉"。
  · 可成交性代理（`limit_pool_daily` 的 `first_seal` / `zhaban` / `seal_fund`）是**盘后**数据，
    只作描述分层，缺就留 NULL 不编；炸板票多数不在涨停池里，代理为空是正常。
  · 判据预注册在 `evaluate()`：主判据在**可成交集**（zhaban + none）内比
    「剔除炸板」与「现状」，≥20 个配对日（当天两类都有样本）且 按日配对差 ≥ +0.30pp
    且 按日 t ≥ 2，三条全过才提"把炸板票挡在推荐外"。门槛 0.30pp 沿用出口分叉那套
    （同属"同一批票换规则"的对照，不是两个独立臂）；**不降门槛**。
  · **裁决必须传 `forward_from`＝改造后首个交易日**：炸板这条规则是看着上面那 300 笔定的，
    样本内只说明"方向对"，前向才算数。
  · 读写严格分段：先只读把日K/快照全读进内存并关连接，再开写连接即写即提交
    （11-03"事务内等外部 IO 锁死全库"的教训不在这条新链路上重演）。

开关：`SEAL_CONFIRM_SHADOW_ENABLED`（默认 True，只写这张新表）；配置页 `seal_confirm_shadow_enabled` 可热改。
关掉时一个字段都不写，逐字节等于改造前。
"""
import sqlite3
from datetime import datetime
from typing import Dict, List, Optional

# 同一把尺子：涨停幅度、封住判定、两条腿的收益算法、费用、日K只读都复用出口分叉那套
from services.pick.exit_seal_shadow import (
    FEE_PCT, KLINE_FROM, limit_pct, is_sealed, close_ret_pct, next_open_ret_pct, _f,
)
from services.support.quiet import swallow as _quiet_swallow

# 判据预注册（裁决时不许事后改门槛）
MIN_DAYS = 20             # 「剔除炸板」与「现状」当天都有样本的配对交易日数
MIN_GAP_PP = 0.30         # 剔除炸板后净均值 − 现状净均值，≥ 此值才算闸门有效
MIN_T = 2.0               # 按日聚类配对差值 t（每天一个点，不是每笔一个点）


def enabled() -> bool:
    """独立开关：先热读覆盖表，读不到退回 config 默认。"""
    try:
        from services.support import app_settings
        v = app_settings.value('seal_confirm_shadow_enabled')
        if v is not None:
            return bool(v)
    except Exception:
        _quiet_swallow('services.pick.seal_confirm_shadow', '<module>')
    from app.config import SEAL_CONFIRM_SHADOW_ENABLED
    return bool(SEAL_CONFIRM_SHADOW_ENABLED)


# ── 纯计算段（无 IO，自测直接打这里）──────────────────────────────────────────
def limit_price(prev_close, code) -> Optional[float]:
    """涨停价＝round(前收 × (1+板幅/100), 2)；缺前收返回 None（不当 0）。"""
    pc = _f(prev_close)
    if pc is None or pc <= 0:
        return None
    return round(pc * (1 + limit_pct(code) / 100.0), 2)


def touched_limit(high, prev_close, code, eps: float = 0.005) -> Optional[int]:
    """当日最高价是否达涨停（存在过涨停价）。缺数据 None，**不当 0**。"""
    h = _f(high)
    up = limit_price(prev_close, code)
    if h is None or up is None:
        return None
    return 1 if h >= up - eps else 0


def sealed_at_close(close, prev_close, code, eps: float = 0.005) -> Optional[int]:
    """收盘是否仍钉在涨停价。缺数据 None，**不当 0**。"""
    c = _f(close)
    up = limit_price(prev_close, code)
    if c is None or up is None:
        return None
    return 1 if c >= up - eps else 0


def state_of(touched: Optional[int], sealed: Optional[int]) -> Optional[str]:
    """三态：sealed（收盘封死）/ zhaban（触板未封住）/ none（未触板）；任一缺值 → None。"""
    if touched is None or sealed is None:
        return None
    if sealed == 1:
        return 'sealed'
    return 'zhaban' if touched == 1 else 'none'


def gap_pct(next_open, close) -> Optional[float]:
    """隔夜缺口＝次日开盘/当日收盘−1（百分数）。只用于描述封死组，缺数据 None。"""
    no, c = _f(next_open), _f(close)
    if no is None or c is None or c <= 0:
        return None
    return (no / c - 1) * 100.0


_DDL = '''CREATE TABLE IF NOT EXISTS seal_confirm_shadow (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rec_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    name TEXT DEFAULT '',
    score REAL,
    push_price REAL,
    push_chg_pct REAL,
    buy_timing TEXT DEFAULT '',
    batch_ref TEXT DEFAULT '',
    seal_last_batch INTEGER,
    seal_batch_time TEXT DEFAULT '',
    touched INTEGER,
    seal_close INTEGER,
    state TEXT DEFAULT '',
    first_seal TEXT DEFAULT '',
    zhaban INTEGER,
    seal_fund REAL,
    close_ret_pct REAL,
    next_open_ret_pct REAL,
    next_open_date TEXT DEFAULT '',
    gap_pct REAL,
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(rec_date, symbol)
)'''


def _ensure_table() -> bool:
    try:
        from db.database import get_db_conn
        conn = get_db_conn(wait_for_lock=True)
        try:
            conn.execute(_DDL)
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as e:
        print(f'[封板确认影子] 建表失败: {type(e).__name__}: {e}')
        return False


# ── 只读段：一次把主库和日K库要的东西都读进内存，读完就关连接 ──────────────────
def _read_recs(conn, rec_date: str) -> List[Dict]:
    cols = ['rec_date', 'symbol', 'name', 'price', 'change_percent', 'buy_timing', 'batch_ref', 'score']
    return [dict(zip(cols, row)) for row in conn.execute(
        'SELECT rec_date, symbol, name, price, change_percent, buy_timing, batch_ref, score '
        'FROM daily_recommendations WHERE rec_date=? ORDER BY sort_order', (rec_date,)).fetchall()]


def _read_seal_batch(conn, rec_date: str) -> Dict[str, tuple]:
    """symbol → (batch, change_percent)：当天**最后一个批次**的那一眼（可执行判据的代理）。"""
    out: Dict[str, tuple] = {}
    try:
        rows = conn.execute('SELECT symbol, batch, change_percent FROM strategy_snapshot '
                            'WHERE snap_date=?', (rec_date,)).fetchall()
    except Exception:
        return out
    for sym, batch, chg in rows:
        k = str(sym)
        if k not in out or str(batch) > str(out[k][0]):
            out[k] = (batch, chg)
    return out


def _read_pool(conn, rec_date: str) -> Dict[str, Dict]:
    """涨停池代理：裸码 → {first_seal, zhaban, seal_fund}。表/行缺失都只是空 dict，不报错。"""
    out: Dict[str, Dict] = {}
    try:
        rows = conn.execute(
            'SELECT symbol, first_seal, zhaban, seal_fund FROM limit_pool_daily '
            "WHERE trade_date=? AND pool='zt'", (rec_date,)).fetchall()
    except Exception:
        return out
    for sym, fs, zb, sf in rows:
        out[str(sym)[-6:]] = {'first_seal': str(fs or ''), 'zhaban': _f(zb), 'seal_fund': _f(sf)}
    return out


def _read_pending(conn) -> List[tuple]:
    """需要自愈的行：隔夜腿或缺口还是 NULL 的（表没建时返回空，不报错）。"""
    try:
        return conn.execute(
            'SELECT rec_date, symbol, push_chg_pct, next_open_ret_pct, gap_pct '
            'FROM seal_confirm_shadow '
            'WHERE next_open_ret_pct IS NULL OR gap_pct IS NULL').fetchall()
    except Exception:
        return []


def _read_bars(codes: List[str]) -> Dict[str, List[tuple]]:
    """裸码 → 升序 [(date, open, high, low, close, prev_close)]。日K 库只读打开（mode=ro）。"""
    if not codes:
        return {}
    from app.config import KLINE_HISTORY_DB_PATH
    raw: Dict[str, List[tuple]] = {}
    conn = sqlite3.connect(f'file:{KLINE_HISTORY_DB_PATH}?mode=ro', uri=True, timeout=30)
    try:
        ph = ','.join('?' * len(codes))
        for code, date, o, h, l, c in conn.execute(
                f'SELECT symbol, date, open, high, low, close FROM stock_daily '
                f'WHERE symbol IN ({ph}) AND date>=? ORDER BY symbol, date',
                tuple(codes) + (KLINE_FROM,)).fetchall():
            raw.setdefault(str(code), []).append((date, o, h, l, c))
    except Exception as e:
        print(f'[封板确认影子] 日K读取失败: {type(e).__name__}: {e}')
    finally:
        conn.close()
    out: Dict[str, List[tuple]] = {}
    for code, seq in raw.items():
        prev = None
        for date, o, h, l, c in seq:
            out.setdefault(code, []).append((date, o, h, l, c, prev))
            prev = c
    return out


def _day_of(bars: Dict[str, List[tuple]], code: str, date: str):
    for row in bars.get(code, []):
        if row[0] == date:
            return row
    return None


def _chg_pct(day) -> Optional[float]:
    """当日收盘相对昨收的涨幅%（前复权价相除，同一天内比例不受复权因子影响）。"""
    if not day or not day[5]:
        return None
    return (day[4] / day[5] - 1) * 100.0


def build_rows(rec_date: str, recs: List[Dict], seal_batch: Dict[str, tuple],
               pool: Dict[str, Dict], bars: Dict[str, List[tuple]]) -> List[Dict]:
    """纯计算：把当天的推荐算成待落库的行（无 IO，自测直接打这里）。"""
    rows = []
    for x in recs:
        code = str(x['symbol'])[-6:]
        day = _day_of(bars, code, rec_date)
        prev_close = day[5] if day else None
        chg_close = _chg_pct(day)
        touched = touched_limit(day[2] if day else None, prev_close, code)
        sealed = sealed_at_close(day[4] if day else None, prev_close, code)
        sb = seal_batch.get(str(x['symbol']))
        px = _read_pool_proxy(pool, code)
        rows.append({
            'rec_date': rec_date,
            'symbol': str(x['symbol']),
            'name': x.get('name') or '',
            'score': _f(x.get('score')),
            'push_price': _f(x.get('price')),
            'push_chg_pct': _f(x.get('change_percent')),
            'buy_timing': str(x.get('buy_timing') or ''),
            'batch_ref': str(x.get('batch_ref') or ''),
            'seal_last_batch': is_sealed(_f(sb[1]) if sb else None, code),
            'seal_batch_time': str(sb[0]) if sb else '',
            'touched': touched,
            'seal_close': sealed,
            'state': state_of(touched, sealed) or '',
            'first_seal': px['first_seal'],
            'zhaban': px['zhaban'],
            'seal_fund': px['seal_fund'],
            'close_ret_pct': close_ret_pct(chg_close, _f(x.get('change_percent'))),
            'next_open_ret_pct': None,
            'next_open_date': '',
            'gap_pct': None,
            'note': '' if day else '当日K未同步（明天自愈回补）',
        })
    return rows


def _read_pool_proxy(pool: Dict[str, Dict], code: str) -> Dict:
    """涨停池代理取不到就是三个空值，**绝不填 0**（0 会被读成"零炸板/零封单"）。"""
    p = pool.get(str(code)[-6:]) or {}
    return {'first_seal': str(p.get('first_seal') or ''),
            'zhaban': p.get('zhaban'), 'seal_fund': p.get('seal_fund')}


def build_heals(pending: List[tuple], bars: Dict[str, List[tuple]]) -> List[Dict]:
    """纯计算：隔夜腿/缺口还缺的行能补的补上（K 线还没到就继续留 NULL）。

    pending 行形状 = (rec_date, symbol, push_chg_pct, have_next_open, have_gap)。
    """
    out = []
    for rec_date, symbol, push_chg, have_open, have_gap in pending:
        code = str(symbol)[-6:]
        seq = bars.get(code, [])
        idx = next((i for i, r in enumerate(seq) if r[0] == rec_date), None)
        if idx is None:
            continue
        day = seq[idx]
        heal = {'rec_date': rec_date, 'symbol': str(symbol),
                'next_open_ret_pct': None, 'next_open_date': '', 'gap_pct': None}
        if idx + 1 < len(seq) and day[4]:
            nxt = seq[idx + 1]
            g = gap_pct(nxt[1], day[4])
            if have_gap is None:
                heal['gap_pct'] = g
            if have_open is None and g is not None:
                nr = next_open_ret_pct(_chg_pct(day), push_chg, g)
                if nr is not None:
                    heal['next_open_ret_pct'] = nr
                    heal['next_open_date'] = nxt[0]
        if heal['next_open_ret_pct'] is not None or heal['gap_pct'] is not None:
            out.append(heal)
    return out


# ── 写入段：拿到算好的行再开写连接，即写即提交 ────────────────────────────────
def _write_rows(conn, rows: List[Dict], ts: str) -> int:
    n = 0
    for r in rows:
        try:
            conn.execute('''INSERT INTO seal_confirm_shadow (
                    rec_date, symbol, name, score, push_price, push_chg_pct, buy_timing, batch_ref,
                    seal_last_batch, seal_batch_time, touched, seal_close, state,
                    first_seal, zhaban, seal_fund, close_ret_pct, next_open_ret_pct,
                    next_open_date, gap_pct, note, created_at, updated_at)
                VALUES (:rec_date,:symbol,:name,:score,:push_price,:push_chg_pct,:buy_timing,:batch_ref,
                        :seal_last_batch,:seal_batch_time,:touched,:seal_close,:state,
                        :first_seal,:zhaban,:seal_fund,:close_ret_pct,NULL,
                        :next_open_date,NULL,:note,:ts,:ts)
                ON CONFLICT(rec_date, symbol) DO UPDATE SET
                    name=excluded.name, score=excluded.score, push_price=excluded.push_price,
                    push_chg_pct=excluded.push_chg_pct, buy_timing=excluded.buy_timing,
                    batch_ref=excluded.batch_ref, seal_last_batch=excluded.seal_last_batch,
                    seal_batch_time=excluded.seal_batch_time, touched=excluded.touched,
                    seal_close=excluded.seal_close, state=excluded.state,
                    first_seal=excluded.first_seal, zhaban=excluded.zhaban,
                    seal_fund=excluded.seal_fund, close_ret_pct=excluded.close_ret_pct,
                    note=excluded.note, updated_at=excluded.updated_at''',
                dict(r, ts=ts))   # 重跑覆盖当天行，但**不碰已回填的隔夜腿与缺口**
            n += 1
        except Exception as e:
            print(f'[封板确认影子] 写 {r["rec_date"]} {r["symbol"]} 失败: {type(e).__name__}: {e}')
    return n


def _write_heals(conn, heals: List[Dict], ts: str) -> int:
    """COALESCE 回填：这次算不出来绝不会把已有值抹成 NULL。"""
    n = 0
    for h in heals:
        try:
            conn.execute('''UPDATE seal_confirm_shadow
                    SET next_open_ret_pct=COALESCE(:next_open_ret_pct, next_open_ret_pct),
                        gap_pct=COALESCE(:gap_pct, gap_pct),
                        next_open_date=CASE WHEN :next_open_ret_pct IS NULL THEN next_open_date
                                             ELSE :next_open_date END,
                        updated_at=:ts
                WHERE rec_date=:rec_date AND symbol=:symbol''', dict(h, ts=ts))
            n += 1
        except Exception as e:
            print(f'[封板确认影子] 回补 {h["rec_date"]} {h["symbol"]} 失败: {type(e).__name__}')
    return n


def run_daily(rec_date: Optional[str] = None, now: Optional[datetime] = None) -> Dict:
    """落当天推荐的三态 + 回补历史行的隔夜腿/缺口。异常只打印不抛，不拖垮调度里的其他任务。"""
    if not enabled():
        return {'enabled': False, 'written': 0, 'backfilled': 0}
    now = now or datetime.now()
    ts = now.strftime('%Y-%m-%d %H:%M:%S')
    from db.database import get_db_conn
    try:
        if not _ensure_table():
            return {'enabled': True, 'written': 0, 'error': '建表失败'}
        # ① 只读
        conn = get_db_conn()
        try:
            if not rec_date:
                rec_date = (conn.execute('SELECT MAX(rec_date) FROM daily_recommendations')
                            .fetchone()[0] or '')
            if not rec_date:
                return {'enabled': True, 'written': 0, 'error': '没有推荐记录'}
            recs = _read_recs(conn, rec_date)
            seal_batch = _read_seal_batch(conn, rec_date)
            pool = _read_pool(conn, rec_date)
            pending = _read_pending(conn)
        finally:
            conn.close()
        codes = sorted({str(x['symbol'])[-6:] for x in recs}
                       | {str(p[1])[-6:] for p in pending})
        bars = _read_bars(codes)
        # ② 纯算
        rows = build_rows(rec_date, recs, seal_batch, pool, bars)
        heals = build_heals(pending, bars)
        # ③ 即写即提交
        conn = get_db_conn()
        try:
            written = _write_rows(conn, rows, ts)
            conn.commit()
            healed = _write_heals(conn, heals, ts)
            conn.commit()
        finally:
            conn.close()
        cnt = {}
        for r in rows:
            cnt[r['state'] or '未知'] = cnt.get(r['state'] or '未知', 0) + 1
        no_k = sum(1 for r in rows if r['note'])
        uniq = len({r['symbol'] for r in rows})
        print(f'[封板确认影子] {rec_date} 落库 {uniq} 只（写 {written} 行，幂等键 rec_date+symbol）、'
              f'三态 {cnt}、缺当日K {no_k}、回补 {healed} 行')
        return {'enabled': True, 'written': written, 'symbols': uniq, 'healed': healed,
                'rec_date': rec_date, 'states': cnt, 'no_kline': no_k}
    except Exception as e:
        print(f'[封板确认影子] 本轮失败: {type(e).__name__}: {e}')
        return {'enabled': True, 'written': 0, 'error': f'{type(e).__name__}: {e}'}


def _stats(vals: List[float]) -> Dict:
    if not vals:
        return {}
    n = len(vals)
    net = [v - FEE_PCT for v in vals]
    return {'n': n, 'net_mean_pct': round(sum(net) / n, 3),
            'win_pct': round(sum(1 for v in net if v > 0) / n * 100, 1),
            'bad5_pct': round(sum(1 for v in net if v <= -5) / n * 100, 1)}


def evaluate(min_days: int = MIN_DAYS, forward_from: Optional[str] = None) -> Dict:
    """裁决用只读汇总。配对日不足 ready=False——影子没到期就写"未裁决"。

    主判据在**可成交集**（zhaban + none）内比「剔除炸板」与「现状」：
    封死组买不到，不进任何判据，只作描述。forward_from 必须传改造后首个交易日。
    """
    from db.database import get_db_conn
    conn = get_db_conn()
    out: Dict = {'ready': False, 'pass': False, 'paired_days': 0, 'rows': 0,
                 'min_days': min_days, 'forward_from': forward_from,
                 'states': {}, 'sealed_gap': {}, 'proxies': {}, 'paired': {},
                 'rule': f'≥{min_days}个配对交易日（当天炸板与非炸板都有样本）且 '
                         f'剔除炸板后净均值−现状净均值≥{MIN_GAP_PP}pp 且 按日 t≥{MIN_T}；'
                         f'封死组买不到，只描述不进判据；胜率只展示',
                 'clockRule': '只数"当天可成交集里炸板与非炸板都有样本"的交易日；'
                              '裁决必须传 forward_from＝改造后首个交易日（样本内基线不进钟）'}
    try:
        rows = conn.execute(
            'SELECT rec_date, symbol, state, next_open_ret_pct, gap_pct, close_ret_pct, '
            'first_seal, zhaban, seal_fund FROM seal_confirm_shadow').fetchall()
        if forward_from:
            rows = [r for r in rows if str(r[0]) >= forward_from]
        out['rows'] = len(rows)

        # 三态各自的隔夜腿（净口径）与封死组的缺口（描述）
        for st in ('sealed', 'zhaban', 'none', ''):
            vals = [float(r[3]) for r in rows if (r[2] or '') == st and r[3] is not None]
            if vals:
                d = _stats(vals)
                d['days'] = len({str(r[0]) for r in rows if (r[2] or '') == st and r[3] is not None})
                out['states'][st or '未知'] = d
        gaps = [float(r[4]) for r in rows if (r[2] or '') == 'sealed' and r[4] is not None]
        if gaps:
            out['sealed_gap'] = {'n': len(gaps), 'mean_pct': round(sum(gaps) / len(gaps), 3),
                                 'win_pct': round(sum(1 for v in gaps if v > 0) / len(gaps) * 100, 1),
                                 'note': '封死组尾盘买不到，只描述"买不到的那段有多肥"'}
        # 可成交性代理分层（描述用，盘后数据、炸板票多为空）
        for label, pick in (('zbc0', lambda r: r[7] == 0), ('zbc_ge1', lambda r: (r[7] or 0) >= 1)):
            vals = [float(r[4]) for r in rows if (r[2] or '') == 'sealed' and r[4] is not None and pick(r)]
            if vals:
                out['proxies'][label] = {'n': len(vals),
                                         'gap_mean_pct': round(sum(vals) / len(vals), 3)}

        # 主判据：可成交集内，剔除炸板 vs 现状，按日配对
        keep_d: Dict[str, List[float]] = {}
        all_d: Dict[str, List[float]] = {}
        for d, _sym, st, nxt, _gap, _cr, _fs, _zb, _sf in rows:
            st = st or ''
            if st not in ('zhaban', 'none') or nxt is None:
                continue
            v = float(nxt) - FEE_PCT
            all_d.setdefault(str(d), []).append(v)
            if st == 'none':
                keep_d.setdefault(str(d), []).append(v)
        paired_days = sorted(set(keep_d) & set(all_d))
        diffs = [sum(keep_d[d]) / len(keep_d[d]) - sum(all_d[d]) / len(all_d[d]) for d in paired_days]
        from services.pick.auction_dip_shadow import cluster_stats
        cs = cluster_stats(diffs)
        out['paired'] = dict(cs, paired_days=len(paired_days), gap_mean_pp=cs['mean'])
        out['paired_days'] = len(paired_days)
        out['ready'] = len(paired_days) >= min_days
        gap_ok = cs['mean'] is not None and cs['mean'] >= MIN_GAP_PP
        t_ok = cs['t'] is not None and cs['t'] >= MIN_T
        out['pass'] = bool(out['ready'] and gap_ok and t_ok)
        out['checks'] = {'days_ok': out['ready'], 'gap_ok': gap_ok, 't_ok': t_ok}
        # 样本日口径与出口分叉同一条尺子（交易日 ∧ 当天有推荐批次）
        try:
            from services.support import sample_days
            _dates = [str(x[0])[:10] for x in
                      conn.execute('SELECT DISTINCT rec_date FROM seal_confirm_shadow').fetchall()]
            _sd = sample_days.filter_sample_days(_dates)
            out['sampleDays'] = _sd['counted']
            out['skipped'] = _sd['skipped']
            out['calendarSource'] = _sd['calendarSource']
        except Exception as _e:
            out['sampleDaysError'] = f'{type(_e).__name__}: {_e}'
    except Exception as e:
        out['error'] = f'{type(e).__name__}: {e}'
    finally:
        conn.close()
    return out


def main(argv=None) -> int:
    import argparse
    import sys
    ap = argparse.ArgumentParser(description='封板确认腿影子（只记录，不改动作）')
    ap.add_argument('--stage', choices=('daily', 'evaluate'), default='evaluate')
    ap.add_argument('--date', default=None, help='daily 指定 rec_date（默认取最新）')
    ap.add_argument('--forward-from', default=None, help='evaluate 只数该日及以后（裁决必传）')
    a = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    if a.stage == 'daily':
        print(run_daily(rec_date=a.date))
    else:
        print(evaluate(forward_from=a.forward_from))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
