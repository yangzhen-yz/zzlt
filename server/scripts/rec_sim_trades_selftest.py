"""rec_sim_trades_selftest.py - 守「回测曲线的每一分钱都能对到具体买卖」（2026-12-04）

用户原话：「目前回撤曲线是正的，能列出买了哪些股票吗？不然你这只有曲线没有买卖
股票记录，无法信服呀」。曲线本身一直是对的，问题是它只给结论不给凭证。

这条自测守的不是"明细长得好看"，而是**明细和曲线必须是同一笔账**：
  [1] `trades_detail` 与 `simulate` 同参数下 成交笔数/期末余额/收益率/回撤 必须逐项相等；
  [2] 每笔 `cost`/`proceeds`/`ret` 能由 股数×价格±费用 复算出来（费率万 5 最低 5 元、
      印花税万 5、过户费万 0.1），差一分都算分叉；
  [3] `byDay` 的盈亏合计 == 逐笔 `pnl` 合计 == 期末−期初（同一批已实现盈亏，三种数法）；
  [4] 卖出日不早于买入日；整股口径下股数必须是 100 的整数倍；
  [5] 被剔除的票逐条有原因（"为什么少了某只票"要能回答）；
  [6] `limit` 截断标记、非法 `mode` 抛错；
  [7] 两条口径（开盘卖/尾盘卖）的成交票集合相同、结果不同——证明切换不是换了批票。

只读两个 SQLite 库（与页面同一份 `load()`），不联网、不写任何业务表。
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.pick import rec_sim  # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'✓' if cond else '✗'}] {msg}")


MONTHS = 3
CAP = 100000.0

print('[1] 明细与曲线同参数逐项一致（同一引擎，不是两套算法）')
sim_open = rec_sim.simulate(months=MONTHS, capital=CAP)
det_open = rec_sim.trades_detail(months=MONTHS, capital=CAP, mode='open')
curve_open = next(c for c in sim_open['curves'] if c['key'] == 'tailclose_open')
ck(det_open['summary']['trades'] == curve_open['trades'],
   f"成交笔数一致：明细 {det_open['summary']['trades']} == 曲线 {curve_open['trades']}")
ck(abs(det_open['summary']['end'] - curve_open['end']) < 0.01,
   f"期末余额一致：{det_open['summary']['end']} vs {curve_open['end']}")
ck(abs(det_open['summary']['retPct'] - curve_open['retPct']) < 0.01,
   f"收益率一致：{det_open['summary']['retPct']}% vs {curve_open['retPct']}%")
ck(abs(det_open['summary']['mdd'] - curve_open['mdd']) < 0.01,
   f"最大回撤一致：{det_open['summary']['mdd']}% vs {curve_open['mdd']}%")
ck(det_open['window']['since'] == sim_open['window']['since']
   and det_open['window']['until'] == sim_open['window']['until'],
   f"窗口一致：{det_open['window']['since']} → {det_open['window']['until']}")

print('[2] 每笔成本/回款/收益率能按公开费率复算（对不上就是分叉）')
rows = det_open['rows']
bad_cost, bad_proc, bad_ret = [], [], []
for r in rows:
    gross_buy = r['shares'] * r['buyPrice']
    want_cost = gross_buy + max(rec_sim.FEE_MIN, gross_buy * rec_sim.FEE_RATE) \
        + gross_buy * rec_sim.TRANSFER
    gross_sell = r['shares'] * r['sellPrice']
    want_proc = gross_sell - max(rec_sim.FEE_MIN, gross_sell * rec_sim.FEE_RATE) \
        - gross_sell * rec_sim.STAMP - gross_sell * rec_sim.TRANSFER
    # 明细里的价格是全精度前复权价，成本/回款各自舍到分，复算容差给到 2 分
    if abs(want_cost - r['cost']) > 0.02:
        bad_cost.append((r['symbol'], want_cost, r['cost']))
    if abs(want_proc - r['proceeds']) > 0.02:
        bad_proc.append((r['symbol'], want_proc, r['proceeds']))
    want_ret = (r['proceeds'] / r['cost'] - 1) * 100
    if abs(want_ret - r['ret']) > 0.01:
        bad_ret.append((r['symbol'], want_ret, r['ret']))
ck(not bad_cost, f"成本可复算（{len(rows)} 笔全对）" if not bad_cost else f"成本对不上：{bad_cost[:3]}")
ck(not bad_proc, f"回款可复算（含印花税万 5，{len(rows)} 笔全对）"
   if not bad_proc else f"回款对不上：{bad_proc[:3]}")
ck(not bad_ret, f"单笔收益率可复算（{len(rows)} 笔全对）" if not bad_ret else f"收益率对不上：{bad_ret[:3]}")

print('[3] 已实现盈亏三种数法必须相等（逐笔 / 按日 / 期末−期初）')
pnl_rows = sum(r['pnl'] for r in rows)
pnl_day = sum(d['pnl'] for d in det_open['byDay'])
pnl_end = det_open['summary']['end'] - det_open['capital']
ck(abs(pnl_rows - det_open['summary']['pnlTotal']) < 0.02,
   f"逐笔合计 == summary.pnlTotal：{pnl_rows:.2f} vs {det_open['summary']['pnlTotal']}")
ck(abs(pnl_day - pnl_rows) < 0.02,
   f"按日合计 == 逐笔合计：{pnl_day:.2f} vs {pnl_rows:.2f}")
ck(abs(pnl_end - pnl_rows) < 0.02,
   f"期末−期初 == 逐笔合计：{pnl_end:.2f} vs {pnl_rows:.2f}")
ck(sum(d['trades'] for d in det_open['byDay']) == len(rows),
   f"按日笔数合计 == 总笔数（{len(rows)}）")

print('[4] 日期与股数约束（不能出现"先卖后买"或碎股）')
ck(all(r['sellDate'] >= r['buyDate'] for r in rows), '每笔卖出日 ≥ 买入日')
ck(all(r['shares'] % 100 == 0 and r['shares'] > 0 for r in rows),
   f"整股口径下股数都是 100 的整数倍（样例 {rows[0]['shares']} 股）")
ck(all(r['buyDate'] >= det_open['window']['since'] for r in rows),
   '所有买入日都在窗口内')
ck(all(r['buyPrice'] > 0 and r['sellPrice'] > 0 for r in rows), '买卖价都为正（无停牌零价混入）')

print('[5] 被剔除的票逐条有原因（"为什么少了某只票"要能回答）')
sk = det_open['skipped']
ck(len(sk) == det_open['summary']['skipped'], f"剔除条数自洽：{len(sk)}")
ck(all(s.get('reason') for s in sk), '每条剔除都有原因文本')
ck(all(s.get('symbol') or s.get('name') for s in sk), '每条剔除都能定位到具体票')
ck(any('一字' in (s.get('reason') or '') for s in sk),
   '至少有一条"一字涨停买不到"的剔除（封板票不许被当成买到了）')
print('     剔除原因分布：', {})
_reasons = {}
for s in sk:
    k = s['reason'].split('，')[0].split('(')[0][:22]
    _reasons[k] = _reasons.get(k, 0) + 1
print('    ', _reasons)

print('[6] 边界：limit 截断与非法 mode')
lim = rec_sim.trades_detail(months=MONTHS, capital=CAP, mode='open', limit=5)
ck(len(lim['rows']) == 5 and lim['truncated'] is True,
   f"limit=5 截断生效（{len(lim['rows'])} 行，truncated={lim['truncated']}）")
ck(lim['totalRows'] == len(rows), f"totalRows 仍是全量 {lim['totalRows']}")
try:
    rec_sim.trades_detail(months=MONTHS, capital=CAP, mode='paiban')
    ck(False, 'mode=paiban 应该被拒（离线反事实口径不进页面）')
except ValueError as e:
    ck('open' in str(e) or 'close' in str(e), f'mode=paiban 被拒：{e}')

print('[7] 两条卖法：同一批票、不同结果（切换口径不是换了批票）')
det_close = rec_sim.trades_detail(months=MONTHS, capital=CAP, mode='close')
set_open = {(r['buyDate'], r['symbol']) for r in rows}
set_close = {(r['buyDate'], r['symbol']) for r in det_close['rows']}
ck(set_open == set_close, f'成交票集合相同（{len(set_open)} 笔，卖法只改卖出价）')
ck(abs(det_close['summary']['retPct'] - det_open['summary']['retPct']) > 1e-9,
   f"两条卖法结果不同：开盘卖 {det_open['summary']['retPct']}% vs 尾盘卖 {det_close['summary']['retPct']}%")
_diff = [(a['symbol'], a['sellPrice'], b['sellPrice'])
         for a, b in zip(sorted(rows, key=lambda x: (x['buyDate'], x['symbol'])),
                         sorted(det_close['rows'], key=lambda x: (x['buyDate'], x['symbol'])))
         if a['sellPrice'] != b['sellPrice']]
ck(_diff, f"至少一笔卖出价不同（样例 {_diff[0] if _diff else '无'}）")

print()
print('=' * 62)
print(f'结果：{len(PASS)} 通过 / {len(FAIL)} 失败')
if FAIL:
    for f in FAIL:
        print('  FAIL:', f)
    sys.exit(1)
print('全部通过 ✓')
