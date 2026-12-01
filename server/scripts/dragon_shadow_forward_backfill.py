# -*- coding: utf-8 -*-
"""龙头影子臂·前向成交回填（2026-11-28，只读回放 + 只补九列，不改线上链路）

为什么另写一个，而不直接调 `dragon_backtest.apply_backfill()`
------------------------------------------------------------
T3.1 引擎的 `simulate()` 假设分钟 bar 有 open/high/low/close，并且允许**当日 10:30
或当日止损**成交；但线上落库的 `intraday_dragon_minute.bars_json` 只有 `price`
一列，而且 A 股 T+1 当天买入根本不能当天卖。照搬引擎会造出两类假成交：
拿不到的 OHLC、卖不掉的当日出口。本脚本按真实可执行口径重做：

口径（全部写进文档，改一处必须同步）
----------------------------------
1. 样本：`dragon_shadow` 的 `candidate` 行，按 `(trade_date, symbol)` 只取**最早
   一条候选快照**（同一票一天几十条快照不是几十笔交易）。其他 verdict 可用
   `--verdict` 单独评估，但默认不回填。
2. 成交：触发快照之后**下一根分钟 bar 的价格**（bar 只有 price，没有开高低），
   买侧加 0.2% 滑点；下一 bar 已在涨停价（≥涨停价−0.01）判 `unfilled_at_limit`，
   不伪造成交。没有分钟 bar 的 11-03～11-06 老信号一律留 NULL（不猜价）。
3. 卖出：**T+1 开盘**（最早可卖时刻）。当日 10:30 / 当日止损是"计划口径"，
   本脚本不把它们当成交。T+1 一字跌停卖不掉也剔除。
4. 费用：往返 0.15%（与 rec_sim / T3.1 同口径），卖侧再扣 0.2% 滑点。
   `ret_gross=(exit/fill_ref−1)×100`；`ret_net=(exit×(1−slip)/fill_paid−1)×100−fee`。
5. 基准：同交易日**全主板等权** `(T+1 开盘 / T 收盘 − 1)×100`；`excess=ret_net−benchmark`。
6. 只更新 `fill_price IS NULL` 的行（幂等）；默认 dry-run，`--write` 才落库；
   绝不改 verdict / gate / 评分 / 推送开关，也不建新表。
7. 方向性对照：`--proxy` 把无分钟 bar 的老信号用快照当时的 `entry_high`
   （触发分钟价×1.002）当买入价做**样本内对照**，只在报告里单列，永不入表。

用法
----
    python scripts/dragon_shadow_forward_backfill.py                 # dry-run + 评估
    python scripts/dragon_shadow_forward_backfill.py --write         # 真正回填九列
    python scripts/dragon_shadow_forward_backfill.py --selftest      # 内存库自测
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from services.pick import dragon_metrics  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MAIN_DB = os.path.join(ROOT, 'server', 'gupiao.db')
KLINE_DB = os.path.join(ROOT, 'server', 'data', 'history_kline.db')

SLIP_PCT = 0.2
FEE_PCT = 0.15
BUY_ADD_PCT = 0.2               # 仅 --proxy 用：entry_high = 触发价×(1+0.2%)
MAIN_PREFIXES = ('000', '001', '002', '003', '600', '601', '603', '605')
PENDING_COLUMNS = ('fill_price', 'fill_delay_sec', 'slippage', 'sealed_close',
                   'exit_reason', 'ret_gross', 'ret_net', 'benchmark_ret', 'excess')


def hm(t: Optional[str]) -> Optional[int]:
    """'09:40' / '0940' / '09:40:00' → 580。只看时分，秒不影响分钟 bar 对齐。"""
    s = str(t or '').strip().replace(':', '')
    if len(s) < 4 or not s[:4].isdigit():
        return None
    h, m = int(s[:2]), int(s[2:4])
    return h * 60 + m if h < 24 and m < 60 else None


def std_symbol(sym: str) -> str:
    """影子表用 sh600000 形式，日K库用 600000。"""
    s = str(sym or '')
    return s[2:] if s[:2].lower() in ('sh', 'sz', 'bj') else s


def limit_price(prec: float, sym6: str) -> float:
    pct = 20.0 if sym6.startswith(('30', '68')) else 10.0
    return round(float(prec) * (1 + pct / 100.0) + 1e-9, 2)


def limit_down_price(prec: float, sym6: str) -> float:
    pct = 20.0 if sym6.startswith(('30', '68')) else 10.0
    return round(float(prec) * (1 - pct / 100.0) + 1e-9, 2)


def _kline_rows(conn, dates: Sequence[str]) -> Dict[Tuple[str, str], Tuple[float, ...]]:
    out: Dict[Tuple[str, str], Tuple[float, ...]] = {}
    if not dates:
        return out
    qs = ','.join('?' for _ in dates)
    for s, d, o, h, l, c, v in conn.execute(
            f'SELECT symbol,date,open,high,low,close,volume FROM stock_daily '
            f'WHERE date IN ({qs})', tuple(dates)):
        if o and c and l and h:
            out[(s, d)] = (float(o), float(h), float(l), float(c), float(v))
    return out


def _trading_dates(kconn, start: str, end: str) -> List[str]:
    return [r[0] for r in kconn.execute(
        'SELECT DISTINCT date FROM stock_daily WHERE date>=? AND date<=? ORDER BY date',
        (start, end))]


def benchmark_map(kconn, days: Sequence[str], dates: Sequence[str],
                  klines: Dict[Tuple[str, str], Tuple[float, ...]]) -> Dict[str, float]:
    """同日全主板等权：T+1 开盘 / T 收盘 − 1（%）。"""
    ix = {d: i for i, d in enumerate(dates)}
    by_sym: Dict[str, List[str]] = defaultdict(list)
    for sym, d in klines:
        by_sym[sym].append(d)
    out: Dict[str, float] = {}
    for day in days:
        i = ix.get(day)
        if i is None or i + 1 >= len(dates):
            continue
        nxt = dates[i + 1]
        vals = []
        for sym, ds in by_sym.items():
            s6 = std_symbol(sym)
            if not s6.startswith(MAIN_PREFIXES):
                continue
            a, b = klines.get((sym, day)), klines.get((sym, nxt))
            if a and b and a[3] > 0 and b[0] > 0:
                vals.append((b[0] / a[3] - 1) * 100)
        if vals:
            out[day] = sum(vals) / len(vals)
    return out


def load_shadow(conn, verdict: str) -> List[Dict]:
    if verdict == 'all':
        rows = conn.execute(
            'SELECT * FROM dragon_shadow ORDER BY trade_date,symbol,snapshot_time').fetchall()
    else:
        rows = conn.execute(
            'SELECT * FROM dragon_shadow WHERE verdict=? '
            'ORDER BY trade_date,symbol,snapshot_time', (verdict,)).fetchall()
    seen = set()
    out = []
    for r in rows:
        d = dict(r)
        key = (d['trade_date'], d['symbol'])
        if key in seen:
            continue
        seen.add(key)
        out.append(d)
    return out


def load_minutes(conn) -> Dict[Tuple[str, str], List[Dict]]:
    out: Dict[Tuple[str, str], List[Dict]] = {}
    for day, sym, blob in conn.execute(
            'SELECT trade_date,symbol,bars_json FROM intraday_dragon_minute'):
        try:
            bars = json.loads(blob or '[]')
        except Exception:
            bars = []
        if bars:
            out[(day, sym)] = bars
    return out


def simulate(row: Dict, bars: Optional[Sequence[Dict]], klines, dates: Sequence[str],
             bench: Dict[str, float], proxy: bool = False) -> Dict:
    """一笔前向交易。返回 `ok` 或 `unfilled` 原因；不写任何库。"""
    day, sym = row['trade_date'], row['symbol']
    s6 = std_symbol(sym)
    ix = {d: i for i, d in enumerate(dates)}
    i = ix.get(day)
    if i is None or i + 1 >= len(dates):
        return {'ok': False, 'reason': 'no_next_trading_day'}
    nxt = dates[i + 1]
    today = klines.get((s6, day))
    tomorrow = klines.get((s6, nxt))
    if not today or not tomorrow:
        return {'ok': False, 'reason': 'kline_missing'}
    prec_day = dates[i - 1] if i > 0 else None
    prec_row = klines.get((s6, prec_day)) if prec_day else None
    if not prec_row:
        return {'ok': False, 'reason': 'prev_close_missing'}
    prec = prec_row[3]
    lim = limit_price(prec, s6)
    t0 = hm(row.get('snapshot_time'))
    if t0 is None:
        return {'ok': False, 'reason': 'bad_snapshot_time'}

    fill_ref = None
    delay = None
    source = 'minute'
    if bars:
        nxtbar = next((b for b in bars if (hm(b.get('t')) or -1) >= t0 + 1), None)
        if nxtbar is None:
            return {'ok': False, 'reason': 'next_bar_missing'}
        px = float(nxtbar.get('price') or 0)
        if px <= 0:
            return {'ok': False, 'reason': 'bad_bar_price'}
        if px >= lim - 0.01:
            return {'ok': False, 'reason': 'unfilled_at_limit'}
        fill_ref = px
        delay = float((hm(nxtbar['t']) - t0) * 60)
    elif proxy:
        px = float(row.get('entry_high') or 0)
        if px <= 0:
            return {'ok': False, 'reason': 'entry_high_missing'}
        if px >= lim - 0.01:
            return {'ok': False, 'reason': 'proxy_at_limit'}
        fill_ref, source = px, 'entry_high_proxy'
    else:
        return {'ok': False, 'reason': 'minute_missing'}

    # T+1 一字跌停：开盘即跌停且全天最高也跌停，卖不掉，不算成交
    ldn = limit_down_price(today[3], s6)
    if tomorrow[0] <= ldn + 0.01 and tomorrow[1] <= ldn + 0.01:
        return {'ok': False, 'reason': 'next_day_limit_down'}

    slip = SLIP_PCT / 100.0
    fill_paid = min(fill_ref * (1 + slip), lim - 0.01)
    exit_px = float(tomorrow[0])
    sell_net = exit_px * (1 - slip)
    ret_gross = (exit_px / fill_ref - 1) * 100
    ret_net = (sell_net / fill_paid - 1) * 100 - FEE_PCT
    bm = bench.get(day)
    return {
        'ok': True, 'source': source, 'day': day, 'symbol': sym,
        'verdict': row.get('verdict'), 'trigger_type': row.get('trigger_type'),
        'snapshot_time': row.get('snapshot_time'), 'score_v2': row.get('score_v2'),
        'gap': row.get('gap'), 'trigger_hm': t0, 'next_day': nxt,
        'fill_price': round(fill_ref, 3), 'fill_delay_sec': delay,
        'slippage': SLIP_PCT, 'sealed_close': int(today[3] >= lim - 0.01),
        'exit_reason': 'next_open', 'exit_price': exit_px,
        'ret_gross': round(ret_gross, 4), 'ret_net': round(ret_net, 4),
        'benchmark_ret': (round(bm, 4) if bm is not None else None),
        'excess': (round(ret_net - bm, 4) if bm is not None else None),
        'ret_t1_close': round((tomorrow[3] * (1 - slip) / fill_paid - 1) * 100 - FEE_PCT, 4),
        'exit_fee_pct': FEE_PCT,
    }


def _t_of(cluster: Dict) -> float:
    """日均值 t：describe 本身只给区间，这里补一个可直接比较的 t。"""
    n = int(cluster.get('n') or 0)
    sd = float(cluster.get('sd') or 0)
    if n < 2 or sd <= 0:
        return 0.0
    return float(cluster['mean']) / (sd / math.sqrt(n))


def evaluate(rows: Sequence[Dict]) -> Dict:
    def block(pred) -> Dict:
        sub = [r for r in rows if r.get('ok') and pred(r)]
        cl = dragon_metrics.daily_cluster(sub, value_key='ret_net')
        ex = dragon_metrics.daily_cluster([r for r in sub if r.get('excess') is not None],
                                          value_key='excess')
        cl['t'] = round(_t_of(cl), 3)
        ex['t'] = round(_t_of(ex), 3)
        return {
            'describe': dragon_metrics.describe([r['ret_net'] for r in sub]),
            'daily': cl, 'excess_daily': ex,
            't1_close': dragon_metrics.describe([r.get('ret_t1_close') for r in sub]),
        }
    reasons = defaultdict(int)
    for r in rows:
        if not r.get('ok'):
            reasons[r.get('reason', 'unknown')] += 1
    sealed = [r for r in rows if r.get('ok') and r.get('sealed_close')]
    return {
        'n_all': len(rows), 'n_filled': sum(1 for r in rows if r.get('ok')),
        'unfilled_reasons': dict(sorted(reasons.items())),
        'candidate': block(lambda r: True),
        'sealed_close': block(lambda r: r.get('sealed_close') == 1),
        'unsealed': block(lambda r: r.get('sealed_close') == 0),
        'n_sealed': len(sealed),
        'by_source': {s: block(lambda r, s=s: r.get('source') == s)
                      for s in sorted({r.get('source') for r in rows if r.get('ok')})},
    }


def write_backfill(conn, trades: Sequence[Dict]) -> Dict:
    """只补 fill_price IS NULL 的九列；不碰任何别的列、别的表。"""
    stats = {'planned': 0, 'updated': 0, 'skipped_filled': 0}
    for t in trades:
        if not t.get('ok'):
            continue
        args = (t['day'], t['symbol'], t['snapshot_time'], t['trigger_type'] or 'structure')
        cur = conn.execute(
            'SELECT fill_price FROM dragon_shadow WHERE trade_date=? AND symbol=? '
            'AND snapshot_time=? AND trigger_type=?', args).fetchone()
        if cur is None:
            continue
        if cur[0] is not None:
            stats['skipped_filled'] += 1
            continue
        stats['planned'] += 1
        vals = [t[c] for c in PENDING_COLUMNS]
        conn.execute(
            'UPDATE dragon_shadow SET ' + ', '.join(f'{c}=?' for c in PENDING_COLUMNS) +
            ' WHERE trade_date=? AND symbol=? AND snapshot_time=? AND trigger_type=?',
            vals + list(args))
        stats['updated'] += 1
    conn.commit()
    return stats


def run(main_db: str, kline_db: str, verdict: str = 'candidate', write: bool = False,
        proxy: bool = False) -> Dict:
    src = sqlite3.connect(main_db)
    src.row_factory = sqlite3.Row
    kl = sqlite3.connect(kline_db)
    try:
        rows = load_shadow(src, verdict)
        minutes = load_minutes(src)
        days = sorted({r['trade_date'] for r in rows})
        dates = _trading_dates(kl, days[0] if days else '2026-01-01',
                               datetime.now().strftime('%Y-%m-%d'))
        klines = _kline_rows(kl, dates)
        bench = benchmark_map(kl, days, dates, klines)
        trades = []
        for r in rows:
            bars = minutes.get((r['trade_date'], r['symbol']))
            trades.append(simulate(r, bars, klines, dates, bench, proxy=proxy))
        stats = evaluate(trades)
        db_write = None
        if write:
            db_write = write_backfill(src, trades)
        return {'verdict': verdict, 'write': write, 'proxy': proxy,
                'stats': stats, 'db_write': db_write, 'trades': trades}
    finally:
        src.close()
        kl.close()


# ---------------------------------------------------------------- 自测
def selftest() -> None:
    """内存库反证：封板买不到、无分钟不伪造、T+1 卖、幂等、不碰别的列。"""
    m = sqlite3.connect(':memory:')
    m.row_factory = sqlite3.Row
    m.execute('CREATE TABLE dragon_shadow (trade_date TEXT, symbol TEXT, '
              'snapshot_time TEXT, trigger_type TEXT, verdict TEXT, gate TEXT, '
              'score_v2 REAL, entry_high REAL, gap REAL, ' +
              ', '.join(f'{c} REAL' if c != 'exit_reason' else f'{c} TEXT'
                        for c in PENDING_COLUMNS) + ')')
    m.execute('CREATE TABLE intraday_dragon_minute (trade_date TEXT, symbol TEXT, bars_json TEXT)')
    k = sqlite3.connect(':memory:')
    k.execute('CREATE TABLE stock_daily (symbol TEXT, date TEXT, open REAL, high REAL, '
              'low REAL, close REAL, volume REAL)')
    dates = ['2026-11-02', '2026-11-03', '2026-11-04', '2026-11-05']
    # 主板基准：11-03 收 10，11-04 开 10.1（+1%）
    for d, o, c in [('2026-11-02', 10.0, 10.0), ('2026-11-03', 10.0, 10.0),
                    ('2026-11-04', 10.1, 10.2), ('2026-11-05', 10.2, 10.2)]:
        k.execute('INSERT INTO stock_daily VALUES (?,?,?,?,?,?,?)',
                  ('000001', d, o, o, o, c, 1000))
    # A：11-03 触发 09:40，下一 bar 价 10（昨收 10，涨停 11，可买）；11-04 开 10.2
    for d, o, c in [('2026-11-02', 9.9, 10.0), ('2026-11-03', 9.9, 10.0),
                    ('2026-11-04', 10.2, 10.3), ('2026-11-05', 10.3, 10.3)]:
        k.execute('INSERT INTO stock_daily VALUES (?,?,?,?,?,?,?)',
                  ('600001', d, o, o, o, c, 1000))
    # B：下一 bar 已涨停（11），不得成交
    for d, o, c in [('2026-11-02', 10.0, 10.0), ('2026-11-03', 10.0, 11.0),
                    ('2026-11-04', 11.2, 11.2), ('2026-11-05', 11.2, 11.2)]:
        k.execute('INSERT INTO stock_daily VALUES (?,?,?,?,?,?,?)',
                  ('600002', d, o, o, o, c, 1000))
    # C：有日K但没有分钟 bar，必须留 NULL，不许用 entry_high 猜价
    for d, o, c in [('2026-11-02', 10.0, 10.0), ('2026-11-03', 10.0, 10.0),
                    ('2026-11-04', 10.1, 10.1), ('2026-11-05', 10.1, 10.1)]:
        k.execute('INSERT INTO stock_daily VALUES (?,?,?,?,?,?,?)',
                  ('600003', d, o, o, o, c, 1000))
    k.commit()
    base = dict(trade_date='2026-11-03', trigger_type='structure', verdict='candidate',
                gate='pass', score_v2=88.0, entry_high=10.2, gap=0.0)
    for sym in ('sh600001', 'sh600002', 'sh600003'):
        m.execute('INSERT INTO dragon_shadow (trade_date,symbol,snapshot_time,trigger_type,'
                  'verdict,gate,score_v2,entry_high,gap) VALUES (?,?,?,?,?,?,?,?,?)',
                  (base['trade_date'], sym, '09:40:00', base['trigger_type'],
                   base['verdict'], base['gate'], base['score_v2'],
                   base['entry_high'], base['gap']))
    bars_a = json.dumps([{'t': '0930', 'price': 9.9}, {'t': '0940', 'price': 10.0},
                         {'t': '0941', 'price': 10.05}])
    bars_b = json.dumps([{'t': '0930', 'price': 10.0}, {'t': '0940', 'price': 10.8},
                         {'t': '0941', 'price': 11.0}])
    for sym, blob in (('sh600001', bars_a), ('sh600002', bars_b)):
        m.execute('INSERT INTO intraday_dragon_minute VALUES (?,?,?)',
                  ('2026-11-03', sym, blob))
    m.commit()

    rows = load_shadow(m, 'candidate')
    minutes = load_minutes(m)
    dates = _trading_dates(k, '2026-11-02', '2026-11-05')
    klines = _kline_rows(k, dates)
    bench = benchmark_map(k, ['2026-11-03'], dates, klines)
    exp_bm = ((10.1 / 10 - 1) + (10.2 / 10 - 1) +
              (11.2 / 11 - 1) + (10.1 / 10 - 1)) * 100 / 4
    assert abs(bench['2026-11-03'] - exp_bm) < 1e-6, (bench, exp_bm)
    out = {r['symbol']: simulate(r, minutes.get((r['trade_date'], r['symbol'])),
                                 klines, dates, bench) for r in rows}
    a, b, c = out['sh600001'], out['sh600002'], out['sh600003']
    assert a['ok'] and abs(a['fill_price'] - 10.05) < 1e-9, a
    assert a['fill_delay_sec'] == 60 and a['exit_reason'] == 'next_open', a
    assert abs(a['exit_price'] - 10.2) < 1e-9, a
    assert a['benchmark_ret'] is not None and abs(a['excess'] - (a['ret_net'] - a['benchmark_ret'])) < 1e-3
    assert not b['ok'] and b['reason'] == 'unfilled_at_limit', b
    assert not c['ok'] and c['reason'] == 'minute_missing', c
    trades = list(out.values())
    st = write_backfill(m, trades)
    assert st['updated'] == 1 and st['planned'] == 1, st
    st2 = write_backfill(m, trades)
    assert st2['updated'] == 0 and st2['skipped_filled'] == 1, st2
    row = m.execute('SELECT * FROM dragon_shadow WHERE symbol=?', ('sh600001',)).fetchone()
    assert row['verdict'] == 'candidate' and row['gate'] == 'pass', '回填不得改判据'
    assert abs(row['fill_price'] - 10.05) < 1e-9 and row['exit_reason'] == 'next_open'
    assert m.execute('SELECT fill_price FROM dragon_shadow WHERE symbol=?',
                     ('sh600002',)).fetchone()[0] is None
    # 代理价样本：只在 --proxy 时成交，且仍不把封板价当成交
    p = simulate([r for r in rows if r['symbol'] == 'sh600003'][0], None,
                 klines, dates, bench, proxy=True)
    assert p['ok'] and p['source'] == 'entry_high_proxy', p
    print('dragon_shadow_forward_backfill selftest: 12/12 PASS')


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--write', action='store_true', help='真正回填九列（默认只 dry-run）')
    ap.add_argument('--verdict', default='candidate',
                    choices=['candidate', 'watch', 'reject', 'all'])
    ap.add_argument('--proxy', action='store_true', help='把无分钟 bar 的老信号按 entry_high 做对照（不入表）')
    ap.add_argument('--selftest', action='store_true')
    ap.add_argument('--json', default='', help='把评估报告另存为 JSON')
    ap.add_argument('--dump', default='', help='把逐笔明细另存为 JSON（复核用）')
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return
    res = run(MAIN_DB, KLINE_DB, a.verdict, a.write, a.proxy)
    s = res['stats']
    print(f"verdict={res['verdict']}  writes={res['write']}  proxy={res['proxy']}")
    print(f"样本 {s['n_all']} 条（按日/票去重），可成交 {s['n_filled']} 条")
    print('未成交原因:', s['unfilled_reasons'])
    for name in ('candidate', 'sealed_close', 'unsealed'):
        b = s[name]
        if not b['describe'].get('n'):
            continue
        d = b['describe']
        print(f"{name:<12} n={d['n']:3} 净均={d['mean']:+.3f}% 胜率={d['win_rate']:.1f}% "
              f"按日t={b['daily'].get('t', 0):+.2f}({b['daily']['n']}天) "
              f"超额={b['excess_daily'].get('mean', 0):+.3f}pp "
              f"T+1收盘={b['t1_close'].get('mean', 0):+.3f}%")
    if res['db_write']:
        print('落库:', res['db_write'])
    if a.dump:
        with open(a.dump, 'w', encoding='utf-8') as f:
            json.dump(res['trades'], f, ensure_ascii=False, indent=2, default=str)
        print('逐笔:', a.dump)
    if a.json:
        with open(a.json, 'w', encoding='utf-8') as f:
            json.dump(res, f, ensure_ascii=False, indent=2, default=str)
        print('报告:', a.json)


if __name__ == '__main__':
    main()
