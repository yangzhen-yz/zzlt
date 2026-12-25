# -*- coding: utf-8 -*-
"""recommend_attribution_report.py - 推荐票盈亏归因复盘（只读，不改任何口径）

用途：用户「回看推荐的票，总结为什么有的赚有的亏，能否改进，并持续复盘」。
每次跑都把全量推荐按 `rec_sim` 引擎（尾盘买 → 次日开盘卖，默认口径；另给
次日收盘卖 / 严格封板口径对照）重算一遍，输出：

  1. 总览：笔数 / 胜率 / 均值 / 按日聚类 t / 总盈亏
  2. 按当日形态（收盘封死 / 触板未封住 / 未触板）分档 + 盈亏贡献
  3. 亏损归因：亏损笔里次日开盘涨跌分档（低开多少、占多少）
  4. 按「推荐时是否已涨停（≥9.5%）」分档（推荐当时就看得到的分组）
  5. 按推荐批次（09:45 / 13:30 / 14:45）、评分档、月份
  6. 市场环境：封死组按买入日/次日大盘涨跌分档 + 与次日大盘相关系数
  7. 次日开盘卖 vs 次日收盘卖（逐笔配对）
  8. 严格封板口径（14:45 记录价=涨停价算买不到）对照

口径与 `docs/推荐复盘-盈亏归因-2026-12-24.md` 一致；只读，不写任何表。
"""
import collections
import json
import math
import os
import sqlite3
import statistics as st
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from services.pick import rec_sim  # noqa: E402

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'gupiao.db')
SINCE = '2026-05-01'


def _conn():
    c = sqlite3.connect(f'file:{DB}?mode=ro', uri=True)
    c.row_factory = sqlite3.Row
    return c


def _stats(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    n = len(vals)
    win = sum(1 for v in vals if v > 0)
    mean = sum(vals) / n
    sd = st.pstdev(vals) if n > 1 else 0
    t = mean / (sd / math.sqrt(n)) if sd > 0 else 0
    return {'n': n, 'win': round(win / n * 100, 1), 'avg': round(mean, 2),
            'med': round(st.median(vals), 2), 't': round(t, 2), 'sum': round(sum(vals), 1)}


def _cluster_t(rows):
    """按卖出日聚类 t（同一天多笔先取均值，再对日均值做单样本 t）"""
    byday = collections.defaultdict(list)
    for r in rows:
        if r.get('ret') is not None:
            byday[r['sellDate']].append(r['ret'])
    dm = [sum(v) / len(v) for v in byday.values() if v]
    n = len(dm)
    if n < 2:
        return None, n
    m = sum(dm) / n
    sd = st.stdev(dm)
    return (round(m / (sd / math.sqrt(n)), 2) if sd > 0 else 0.0), n


def _fmt(title, rows, key='ret', extra=''):
    s = _stats([r.get(key) for r in rows])
    if not s:
        return
    ct, days = _cluster_t(rows)
    print(f"{title:<30} n={s['n']:<4} 胜率={s['win']:>5.1f}% 均值={s['avg']:>+6.2f}% "
          f"中位={s['med']:>+6.2f}% 每笔t={s['t']:>+5.2f} 按日t={ct if ct is not None else '-':>5} "
          f"({days}日){extra}")


def main():
    conn = _conn()
    rec_meta = {}
    for r in conn.execute("""SELECT d.rec_date,d.symbol,d.change_percent,d.score,b.batch_time
                             FROM daily_recommendations d
                             LEFT JOIN recommendation_batches b ON b.id=CAST(d.batch_ref AS INTEGER)"""):
        bt = r['batch_time'] or ''
        cls = ('09:45' if bt.startswith('09') else '10:00' if bt.startswith('10')
               else '13:30' if bt.startswith('13') else '14:05' if bt.startswith('14:05')
               else '14:45' if bt.startswith('14:45') else 'other')
        rec_meta[(r['rec_date'], r['symbol'])] = {
            'chg': float(r['change_percent'] or 0), 'score': float(r['score'] or 0), 'batch': cls}
    idx = {r['date']: float(r['close']) for r in
           conn.execute("SELECT date, close FROM index_daily WHERE symbol='sh000001' ORDER BY date")}
    conn.close()
    idx_dates = sorted(idx)

    def idx_chg(d):
        if d not in idx:
            return None
        i = idx_dates.index(d)
        return (idx[d] / idx[idx_dates[i - 1]] - 1) * 100 if i > 0 else None

    recs, bars = rec_sim.load(SINCE)
    open_d = rec_sim.trades_detail(since=SINCE, capital=100000.0, mode='open', include_open=False)
    close_d = rec_sim.trades_detail(since=SINCE, capital=100000.0, mode='close', include_open=False)
    strict_d = rec_sim.trades_detail(since=SINCE, capital=100000.0, mode='open',
                                     include_open=False, strict_seal=True)

    rows = open_d['rows']
    for r in rows:
        m = rec_meta.get((r['recDate'], r['symbol']), {})
        r['recChg'] = m.get('chg', 0.0)
        r['batch'] = m.get('batch', '')
        r['scoreMeta'] = m.get('score', 0.0)
        series = bars.get((r['symbol'] or '')[2:]) or []
        sd = next((b for b in series if b[0] == r['sellDate']), None)
        r['sellOpenPct'] = (sd[1] / r['buyPrice'] - 1) * 100 if sd else None
        r['sellClosePct'] = (sd[4] / r['buyPrice'] - 1) * 100 if sd else None
        r['idxBuyChg'] = idx_chg(r['buyDate'])
        r['idxSellChg'] = idx_chg(r['sellDate'])

    s = open_d['summary']
    print('=' * 100)
    print(f"推荐盈亏归因复盘（{open_d['window']['since']} ~ {open_d['window']['until']}，"
          f"{open_d['window']['recDays']} 个推荐日 / {open_d['window']['recCount']} 条推荐）")
    print('口径：尾盘买（14:45 记录价）→ 次日开盘卖，双边费 0.152%，一字板剔除、一字跌停顺延；'
          '默认口径（不叠加严格封板）')
    print('=' * 100)
    print(f"\n[1] 总览：成交 {s['trades']} 笔，胜率 {s['winRate']}%，每笔均值 {s['avgEqual']}%，"
          f"期末 {s['end']}（{s['retPct']:+.2f}%），最大回撤 {s['mdd']}%")
    byday = collections.defaultdict(list)
    for r in rows:
        byday[r['buyDate']].append(r['ret'])
    dm = [sum(v) / len(v) for v in byday.values()]
    print(f"    按日等权：{len(dm)} 个买入日，日均 {sum(dm) / len(dm):+.2f}%，"
          f"正日 {sum(1 for v in dm if v > 0)} / 负日 {sum(1 for v in dm if v < 0)}")

    print('\n[2] 按当日形态分档（收盘封死 / 触板未封住 / 未触板）')
    for sh in ('收盘封死', '触板未封住', '未触板'):
        sub = [r for r in rows if r['shape'] == sh]
        pnl = sum(r['pnl'] for r in sub)
        _fmt('  ' + sh, sub, extra=f" 盈亏={pnl:+.0f}元(占本金 {pnl / 100000 * 100:+.1f}pp)")

    losers = [r for r in rows if r['ret'] < 0]
    winners = [r for r in rows if r['ret'] >= 0]
    print(f"\n[3] 亏损归因：亏损 {len(losers)} 笔（均 {sum(r['ret'] for r in losers) / len(losers):+.2f}%）"
          f"，盈利 {len(winners)} 笔（均 {sum(r['ret'] for r in winners) / len(winners):+.2f}%）")
    print('    亏损笔按次日开盘（相对买入价）分档：')
    for lab, cond in [('低开<-3%', lambda x: x < -3), ('低开-3~-1%', lambda x: -3 <= x < -1),
                      ('低开-1~0%', lambda x: -1 <= x < 0), ('平/高开≥0', lambda x: x >= 0)]:
        sub = [r for r in losers if r['sellOpenPct'] is not None and cond(r['sellOpenPct'])]
        if sub:
            print(f"      {lab:<10} n={len(sub):<3} 占亏损 {len(sub) / len(losers) * 100:>5.1f}%  "
                  f"平均 ret={sum(r['ret'] for r in sub) / len(sub):+.2f}%  "
                  f"平均开盘={sum(r['sellOpenPct'] for r in sub) / len(sub):+.2f}%")
    print('    亏损笔形态分布：', dict(collections.Counter(r['shape'] for r in losers)))
    print('    盈利笔形态分布：', dict(collections.Counter(r['shape'] for r in winners)))

    print('\n[4] 按「推荐时是否已涨停（change_percent ≥ 9.5%）」分档（推荐当时即可判断）')
    for lab, f in [('已涨停≥9.5%', lambda r: r['recChg'] >= 9.5), ('未涨停<9.5%', lambda r: r['recChg'] < 9.5)]:
        sub = [r for r in rows if f(r)]
        pnl = sum(r['pnl'] for r in sub)
        _fmt('  ' + lab, sub, extra=f" 盈亏={pnl:+.0f}元(占本金 {pnl / 100000 * 100:+.1f}pp)")

    print('\n[5] 按推荐批次 / 评分档 / 月份')
    for b in ('09:45', '13:30', '14:45', 'other'):
        sub = [r for r in rows if r['batch'] == b]
        if sub:
            _fmt(f'  批次 {b}', sub)
    for lo, hi in [(0, 65), (65, 70), (70, 75), (75, 80), (80, 200)]:
        sub = [r for r in rows if lo <= r['scoreMeta'] < hi]
        if sub:
            _fmt(f'  评分 {lo}-{hi}', sub)
    for m in sorted({r['recDate'][:7] for r in rows}):
        sub = [r for r in rows if r['recDate'][:7] == m]
        sealed = [r for r in sub if r['shape'] == '收盘封死']
        _fmt(f'  {m} 封死占比{len(sealed) / len(sub) * 100:.0f}%', sub)

    print('\n[6] 市场环境：封死组按大盘（上证）涨跌分档')
    sealed = [r for r in rows if r['shape'] == '收盘封死']
    for lab, f in [('买入日大盘涨>0.5%', lambda c: c > 0.5), ('买入日-0.5~0.5%', lambda c: -0.5 <= c <= 0.5),
                   ('买入日跌<-0.5%', lambda c: c < -0.5)]:
        sub = [r for r in sealed if r['idxBuyChg'] is not None and f(r['idxBuyChg'])]
        if sub:
            _fmt('  封死|' + lab, sub)
    for lab, f in [('次日大盘涨>0.5%', lambda c: c > 0.5), ('次日-0.5~0.5%', lambda c: -0.5 <= c <= 0.5),
                   ('次日跌<-0.5%', lambda c: c < -0.5)]:
        sub = [r for r in sealed if r['idxSellChg'] is not None and f(r['idxSellChg'])]
        if sub:
            _fmt('  封死|' + lab, sub)
    xs = [r['idxSellChg'] for r in sealed if r['idxSellChg'] is not None]
    ys = [r['ret'] for r in sealed if r['idxSellChg'] is not None]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / len(xs)
    corr = cov / (st.pstdev(xs) * st.pstdev(ys)) if st.pstdev(xs) and st.pstdev(ys) else 0
    print(f'    封死组 ret 与次日上证涨跌 相关系数 = {corr:+.2f}（n={len(xs)}）')

    cmap = {(r['symbol'], r['recDate'], r['buyDate']): r for r in close_d['rows']}
    diff = [cmap[(r['symbol'], r['recDate'], r['buyDate'])]['ret'] - r['ret']
            for r in rows if (r['symbol'], r['recDate'], r['buyDate']) in cmap]
    print(f"\n[7] 次日开盘卖 vs 次日收盘卖（逐笔配对 n={len(diff)}）："
          f"收盘卖 − 开盘卖 平均 {sum(diff) / len(diff):+.2f}%（负=开盘卖更好）")

    ss = strict_d['summary']
    print(f"\n[8] 严格封板口径对照（14:45 记录价=涨停价 → 算买不到）")
    print(f"    默认：{s['trades']} 笔 / {s['retPct']:+.2f}% / 胜率 {s['winRate']}% / 每笔 {s['avgEqual']}%")
    print(f"    严格：{ss['trades']} 笔 / {ss['retPct']:+.2f}% / 胜率 {ss['winRate']}% / 每笔 {ss['avgEqual']}%"
          f" / 剔除 {ss['skipped']} 笔")
    by = collections.defaultdict(list)
    for r in strict_d['rows']:
        by[r['shape']].append(r['ret'])
    for k, v in by.items():
        print(f"      严格口径 {k:<8} n={len(v):<3} 胜率={sum(1 for x in v if x > 0) / len(v) * 100:.0f}% "
              f"均值={sum(v) / len(v):+.2f}%")
    print('\n说明：默认口径把「14:45 已钉在涨停价」的票也当成按记录价买到了；严格口径把它们剔掉后才是'
          '\n      真正可成交的那部分。两者分别是上界与下界，真实值在中间，取决于尾盘排板成交率。')


if __name__ == '__main__':
    main()
