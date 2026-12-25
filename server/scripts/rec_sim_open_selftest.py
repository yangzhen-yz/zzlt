"""rec_sim_open_selftest.py - 守「买入是买入，卖出时卖出，不必成对出现」（2026-12-22）

用户原话：「既然已经买入了？为啥不直接就显示买入？不必非得等到第二天卖出后然后第二天
晚上18:15~20:15才显示呀，买入是买入，卖出时卖出，不必非得成对出现，还有我后续打开尾盘
区间买入开关时也应该是只有买入了，直接就显示到下面才对」。

这条自测守三件事：
  [1] **买入即入账**：买入已经发生、卖出还没定（次日K未入库／当天还在盘中）的那笔，
      必须出现在明细里（openRows），卖出日/卖价留空、标「持仓中·卖出待定」；
      不能再像从前那样直接"剔除"掉假装没发生过。
  [2] **不许分叉**：加了持仓中之后，明细的头条数字（笔成交/期末/合计/已实现/胜率/回撤）
      必须与 simulate() 那条曲线**逐项相等**；已平仓的每一行必须逐字不变。
      "持仓中"只能发生在窗口最后一天 —— 中间某天占用现金会改掉后面几天的分仓股数，
      那是曲线与明细分叉（前车之鉴：页面一套数、日志另一套数）。
  [3] **盘中同一口径**：用实时行情合成的当日日K，判出的"买不买得到/买价多少"必须与
      rec_sim_live 的封板判定一致（一字剔除、炸板回封可买、严格口径剔除）；
      区间买入口径（尾盘区间买入开关）也要能在盘中逐根 5 分钟线判成交。
  [4] **中间那天买入的票也别整段消失**（2026-12-25，用户「这里感觉是不是少了一天，
      昨天买入的是啥？只有今天买入的」）：次日的日K还没入库时，它进「待卖出」组
      （只展示、不占资金、不进已实现、不算"没买进去"）；停牌/长期无数据的票仍按剔除处理。

只用合成数据 + 只读本地库，不联网、不写任何业务表。
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.pick import rec_sim  # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'✓' if cond else '✗'}] {msg}")


CODE = '600001'
SYM = 'sh600001'


def rec(day, price, name='测试股'):
    return {'rec_date': day, 'symbol': SYM, 'name': name, 'price': price, 'score': 60.0}


def bars(*rows):
    return {CODE: list(rows)}


print('[1] 买入已发生、卖出还没定 → 记「持仓中」，不再假装没发生')
# 12-01 有日K，12-02 的日K还没有（= 盘中/次日未入库）
b = bars(('2026-12-01', 10.00, 10.50, 9.80, 10.20))
o_open, s_open = rec_sim.plan([rec('2026-12-01', 10.30)], b, 'open',
                              allow_open=True)
ck(len(o_open) == 1 and o_open[0].get('exit_price') is None,
   f"allow_open=True → 产出 1 条持仓中订单（exit_price={o_open[0].get('exit_price') if o_open else 'n/a'}）")
ck(bool(o_open) and o_open[0].get('sell_date') == '',
   '持仓中的单没有卖出日（卖出日定不下来就不编一个）')
ck(len(s_open) == 0, 'allow_open=True 时不再剔除（这正是本次要改的行为）')
o_off, s_off = rec_sim.plan([rec('2026-12-01', 10.30)], b, 'open', allow_open=False)
ck(len(o_off) == 0 and any('次日无K线' in w for _r, w in s_off),
   f"老口径仍记「次日无K线」剔除：{[w for _r, w in s_off]}")

print('[2] 持仓中只能发生在窗口最后一天（中间那天占用现金会把曲线和明细弄分叉）')
# 场景：600001 的日K到 12-01 就断了（停牌/退市），600002 一路到 12-03。
# 600001 在 12-01 的那笔：它的「次日K」不存在，但它不是窗口最后一天 ——
# 若把它算成持仓中，它占用的现金会改掉 12-03 那天的分仓股数，明细就和曲线分叉了。
b_mix = {'600001': [('2026-12-01', 10.00, 10.50, 9.80, 10.20)],
         '600002': [('2026-12-01', 10.00, 10.50, 9.80, 10.20),
                    ('2026-12-02', 10.30, 10.60, 10.10, 10.40),
                    ('2026-12-03', 10.45, 10.70, 10.20, 10.55)]}
r_a = {'rec_date': '2026-12-01', 'symbol': 'sh600001', 'name': '停牌股',
       'price': 10.30, 'score': 60.0}
r_b = {'rec_date': '2026-12-03', 'symbol': 'sh600002', 'name': '正常股',
       'price': 10.50, 'score': 60.0}
o_mid, s_mid = rec_sim.plan([r_a, r_b], b_mix, 'open', allow_open=True)
ck(all(o.get('exit_price') is not None for o in o_mid if o.get('symbol') == 'sh600001'),
   '中间那天的缺次日K 仍然剔除（不许变成持仓中）')
ck(any('次日无K线' in w and r.get('symbol') == 'sh600001' for r, w in s_mid),
   f"中间那天仍记剔除：{[w for _r, w in s_mid]}")
tail_open = [o for o in o_mid if o.get('exit_price') is None]
ck(len(tail_open) == 1 and tail_open[0]['rec_date'] == '2026-12-03',
   f"最后一天那笔可以持仓中（rec_date={tail_open[0]['rec_date'] if tail_open else 'n/a'}）")

print('[3] 盘中合成的当日日K 与 rec_sim_live 同一口径（一字剔除 / 炸板回封可买 / 严格口径剔除）')
live_seal = {'600001': {'date': '2026-12-03', 'open': 10.50, 'high': 11.00, 'low': 11.00,
                        'close': 11.00, 'prevClose': 10.00}}
o_yizi, s_yizi = rec_sim.plan([rec('2026-12-03', 11.00)], bars(), 'open',
                               live_bars=live_seal, allow_open=True)
ck(len(o_yizi) == 0 and any('一字涨停' in w for _r, w in s_yizi),
   f"一字涨停（最低价贴着涨停价）→ 剔除：{[w for _r, w in s_yizi]}")

live_open = {'600001': {'date': '2026-12-03', 'open': 10.50, 'high': 11.00, 'low': 10.00,
                        'close': 11.00, 'prevClose': 10.00}}
o_bk, _s = rec_sim.plan([rec('2026-12-03', 10.50)], bars(), 'open',
                         live_bars=live_open, allow_open=True)
ck(len(o_bk) == 1 and abs(o_bk[0]['entry_price'] - 10.50) < 1e-9,
   f"炸板回封 → 买得到，买价＝记录价 {o_bk[0]['entry_price'] if o_bk else 'n/a'}")
ck(bool(o_bk) and '炸过板' in (o_bk[0].get('note') or ''),
   f"note 写明盘中炸过板：{o_bk[0].get('note') if o_bk else 'n/a'}")
o_strict, s_strict = rec_sim.plan([rec('2026-12-03', 11.00)], bars(), 'open',
                                   live_bars=live_open, strict_seal=True,
                                   allow_open=True)
ck(len(o_strict) == 0 and any('封死涨停' in w for _r, w in s_strict),
   f"严格口径（14:45 记录价＝涨停价）→ 剔除：{[w for _r, w in s_strict]}")

print('[4] 区间买入口径（尾盘区间买入开关）盘中也能逐根判成交')
mins = {('600001', '2026-12-03'): {
    '20261203143000': ('2026-12-03', '20261203143000', 10.50, 10.60, 10.20, 10.55, 1000, 20000),
    '20261203144000': ('2026-12-03', '20261203144000', 10.55, 10.70, 10.10, 10.60, 1000, 20000),
}}
o_win, s_win = rec_sim.plan([rec('2026-12-03', 10.50)], bars(), 'open',
                             live_bars=live_open, mins=mins,
                             entry_window=('14:30', '14:57'), allow_open=True)
ck(len(o_win) == 1, f"区间口径 → 有成交单（{len(o_win)} 条）")
ck(bool(o_win) and abs(o_win[0]['entry_price'] - 10.60) < 1e-9,
   f"区间首根成交价 10.60（窗口左开右闭，14:30 那根不算）：{o_win[0]['entry_price'] if o_win else 'n/a'}")
ck(bool(o_win) and '区间' in (o_win[0].get('note') or ''),
   f"note 写明区间成交时刻：{o_win[0].get('note') if o_win else 'n/a'}")
o_nomin, s_nomin = rec_sim.plan([rec('2026-12-03', 10.50)], bars(), 'open',
                                 live_bars=live_open, entry_window=('14:30', '14:57'),
                                 allow_open=True)
ck(bool(o_nomin) and abs(o_nomin[0]['entry_price'] - 10.50) < 1e-9,
   f"盘中拿不到分钟线 → 退回记录价 10.50：{o_nomin[0]['entry_price'] if o_nomin else 'n/a'}")

print('[5] run()：持仓中不进已实现，期末按已平仓口径与曲线一致')
orders = [{'rec_date': '2026-12-01', 'buy_date': '2026-12-01', 'sell_date': '2026-12-02',
           'entry_price': 10.30, 'exit_price': 10.50, 'r': rec('2026-12-01', 10.30),
           'symbol': SYM, 'name': '测试股', 'score': 60.0, 'note': ''},
          {'rec_date': '2026-12-02', 'buy_date': '2026-12-02', 'sell_date': '',
           'entry_price': 10.35, 'exit_price': None, 'r': rec('2026-12-02', 10.35),
           'symbol': 'sh600002', 'name': '持仓股', 'score': 60.0, 'note': '持仓中'}]
res = rec_sim.run(orders, 100000.0, keep_open=True)
closed_only = rec_sim.run(orders[:1], 100000.0)
ck(len(res['open_positions']) == 1 and res['open_positions'][0]['symbol'] == 'sh600002',
   '持仓中的那笔落在 open_positions')
ck(all(t['symbol'] != 'sh600002' for t in res['trades']),
   '持仓中的那笔不进 trades（已实现口径里没有它）')
ck(abs(res['end_closed_basis'] - closed_only['end']) < 0.01,
   f"已平仓口径期末 == 只有已平仓那笔的期末：{res['end_closed_basis']:.2f} vs {closed_only['end']:.2f}")
ck(abs(res['mdd'] - closed_only['mdd']) < 0.01,
   f"最大回撤不受持仓中影响：{res['mdd']}% vs {closed_only['mdd']}%")

print('[6] 端到端（只读本地库）：加了持仓中之后，头条数字与曲线仍逐项相等')
sim = rec_sim.simulate(months=3, capital=100000.0)
det = rec_sim.trades_detail(months=3, capital=100000.0, mode='open')
curve = next(c for c in sim['curves'] if c['key'] == 'tailclose_open')
ck(det['summary']['trades'] == curve['trades'],
   f"成交笔数一致：{det['summary']['trades']} == {curve['trades']}")
ck(abs(det['summary']['end'] - curve['end']) < 0.01,
   f"期末一致：{det['summary']['end']} vs {curve['end']}")
ck(abs(det['summary']['retPct'] - curve['retPct']) < 0.01,
   f"收益率一致：{det['summary']['retPct']}% vs {curve['retPct']}%")
ck(abs(det['summary']['mdd'] - curve['mdd']) < 0.01,
   f"最大回撤一致：{det['summary']['mdd']}% vs {curve['mdd']}%")
ck(abs(det['summary']['pnlTotal'] - sum(r['pnl'] for r in det['rows'])) < 0.02,
   '逐笔合计 == summary.pnlTotal（已实现口径自洽）')

det_off = rec_sim.trades_detail(months=3, capital=100000.0, mode='open', include_open=False)
ck(len(det_off['rows']) == len(det['rows']),
   f"关掉持仓中后已平仓笔数不变：{len(det_off['rows'])} vs {len(det['rows'])}")
same = all(abs(a['cost'] - b['cost']) < 0.01 and abs(a['proceeds'] - b['proceeds']) < 0.01
           and a['buyDate'] == b['buyDate'] and a['sellDate'] == b['sellDate']
           for a, b in zip(det_off['rows'], det['rows']))
ck(same, '已平仓的每一行逐字不变（成本/回款/日期都没被持仓中带偏）')

print('[7] 持仓中行的字段：买入齐、卖出空、盈亏空')
opens = det.get('openRows') or []
ck(isinstance(opens, list), f"openRows 是列表（{len(opens)} 条）")
ck(all(o.get('buyDate') and o.get('buyPrice') and o.get('shares') and o.get('cost')
       for o in opens), '每条持仓中都有买入日/买价/股数/成本')
ck(all(o.get('sellDate') == '' and o.get('sellPrice') is None
       and o.get('proceeds') is None and o.get('pnl') is None and o.get('ret') is None
       for o in opens), '卖出日/卖价/回款/盈亏/收益率一律留空（没发生的事不编数）')
ck(all(o.get('statusText') for o in opens), '每条都有状态文案')
ck(det['summary'].get('openCount') == len(opens),
   f"summary.openCount 与 openRows 长度一致：{det['summary'].get('openCount')}")

print('[8] 盘中形态标签不冒充收盘形态 + 零价单不崩溃（2026-12-23 修）')
ck(rec_sim.intraday_shape_label(rec_sim.SHAPE_SEALED, '10:00') == rec_sim.SHAPE_INTRADAY_SEALED,
   '15:00 前封死 → 盘中封板')
ck(rec_sim.intraday_shape_label(rec_sim.SHAPE_ZHABAN, '10:00') == rec_sim.SHAPE_INTRADAY_ZHABAN,
   '15:00 前炸板 → 盘中触板')
ck(rec_sim.intraday_shape_label(rec_sim.SHAPE_SEALED, '15:00') == rec_sim.SHAPE_SEALED,
   '15:00 后（已收盘）→ 收盘封死')
o_zero, s_zero = rec_sim.plan([rec('2026-12-01', 10.30)],
                              bars(('2026-12-01', 0, 0, 0, 0)), 'open', allow_open=True)
ck(len(o_zero) == 0 and any('价格数据为 0' in w for _r, w in s_zero),
   f"零价 K 线不产出持仓中单（否则 run 会除零）：{[w for _r, w in s_zero]}")
recs_db, bars_db = rec_sim.load('2026-12-01')
last_day = max((r['rec_date'] for r in recs_db), default='')
# 「最后一个推荐日」的当日日K通常还没入库（18:15~20:15 才同步）→ rec_sim.plan 用 live_bars
# 补一根合成K线，持仓中行正是靠这根才出得来。这里**离线合成**（不联网）：昨收取库里最后一根K，
# 涨停价按 limit_price_of 算；第 1 只造「T字封死」、第 2 只造「炸板」、第 3 只造「未触板」——
# 三种形态各一只，盘中/收盘两套标签才有样本可验。
# 2026-12-23 修：原实现只按「库里已有K线」取样，当日K没入库时 live_map 为空，
# 下面两条断言永远空转（实测 35/37 通过、2 失败，且失败与功能无关）。
live_map = {}
_seen = 0
for _r in recs_db:
    if _r['rec_date'] != last_day:
        continue
    _code = (_r.get('symbol') or '')[2:]
    _ser = bars_db.get(_code) or []
    if not _ser:
        continue
    _prev = float(_ser[-1][4] or 0)
    _lu = rec_sim.limit_price_of(_prev, _code) if _prev > 0 else 0.0
    if _lu <= 0:
        continue
    _kind = _seen % 3
    _seen += 1
    if _kind == 0:        # T字封死：最高=收盘=涨停价，最低没到涨停价（买得到，不是一字）
        _bar = {'open': _prev, 'high': _lu, 'low': _prev, 'close': _lu}
    elif _kind == 1:      # 炸板：摸过涨停价，收盘没封住
        _bar = {'open': _prev, 'high': _lu, 'low': _prev, 'close': round(_prev * 1.03, 2)}
    else:                 # 未触板：连涨停价都没摸到
        _bar = {'open': _prev, 'high': round(_prev * 1.02, 2),
                'low': _prev, 'close': round(_prev * 1.01, 2)}
    _bar['date'] = last_day
    _bar['prevClose'] = _prev
    live_map[_code] = _bar
det_i = rec_sim.trades_detail(months=1, capital=100000.0, mode='open',
                              live_bars=live_map, now_hm='10:00')
det_f = rec_sim.trades_detail(months=1, capital=100000.0, mode='open',
                              live_bars=live_map, now_hm='15:30')
map_i = {o['symbol']: o['shape'] for o in det_i.get('openRows') or []}
map_f = {o['symbol']: o['shape'] for o in det_f.get('openRows') or []}
ck(bool(map_f) and all(map_i.get(s) == rec_sim.intraday_shape_label(sh, '10:00')
                       for s, sh in map_f.items()),
   f"明细持仓中行 10:00 用盘中标签：{map_i}")
ck(any(sh in (rec_sim.SHAPE_SEALED, rec_sim.SHAPE_ZHABAN) for sh in map_f.values()),
   f"样本里确有封板/炸板行（能验证盘中改标）：{map_f}")

print('[9] 中间那天买入的票：次日日K未入库 → 单列「待卖出」一组（只展示，不占资金）')
# 合成场景（2026-12-25）：12-02 买入、次日的日K没入库；12-03 还有推荐（→ 12-02 不是最后一个推荐日）。
b_pend = {'600001': [('2026-12-01', 10.00, 10.50, 9.80, 10.20),
                      ('2026-12-02', 10.30, 10.60, 10.10, 10.40)],
          '600002': [('2026-12-01', 10.00, 10.50, 9.80, 10.20),
                     ('2026-12-02', 10.30, 10.60, 10.10, 10.40)]}
r_pend = {'rec_date': '2026-12-02', 'symbol': 'sh600001', 'name': '中间天买入',
          'price': 10.40, 'score': 60.0}
r_next = {'rec_date': '2026-12-03', 'symbol': 'sh600002', 'name': '最后一天买入',
          'price': 10.55, 'score': 60.0}
pend_out = []
o_p, s_p = rec_sim.plan([r_pend, r_next], b_pend, 'open', allow_open=True,
                                pending_out=pend_out)
ck(len(pend_out) == 1 and pend_out[0].get('symbol') == 'sh600001',
   f"中间天买入的票进 pending：{[p.get('symbol') for p in pend_out]}")
ck(len(o_p) == 0, 'pending 的票不进 orders（不占资金 → 不改后面几天的分仓）')
ck(not any(r.get('symbol') == 'sh600001' for r, _w in s_p),
   'pending 的票不再算「被剔除」（它买进去了，只是卖价定不下来）')
o_p2, s_p2 = rec_sim.plan([r_pend, r_next], b_pend, 'open', allow_open=True)
ck(len(o_p2) == 0 and any('次日无K线' in w and r.get('symbol') == 'sh600001'
                          for r, w in s_p2),
   '不传 pending_out 时行为与从前逐字相同（仍按「次日无K线」剔除）')

# 真库端到端（只读）：pending 必须在、字段合规、且**不动头条数字**
det_p = rec_sim.trades_detail(months=3, capital=100000.0, mode='open')
det_p_off = rec_sim.trades_detail(months=3, capital=100000.0, mode='open', include_open=False)
pend = det_p.get('pendingRows') or []
ck(det_p['summary'].get('pendingCount') == len(pend),
   f"summary.pendingCount 与 pendingRows 长度一致：{det_p['summary'].get('pendingCount')}")
ck(not (det_p_off.get('pendingRows') or []) and det_p_off['summary'].get('pendingCount') == 0,
   '关掉「持仓中」后 pending 组为空（与从前逐字一致）')
ck(det_p['summary'].get('trades') == det_p_off['summary'].get('trades')
   and det_p['summary'].get('end') == det_p_off['summary'].get('end')
   and det_p['summary'].get('pnlTotal') == det_p_off['summary'].get('pnlTotal')
   and det_p['summary'].get('winRate') == det_p_off['summary'].get('winRate'),
   f"pending 不动头条数字：{det_p['summary'].get('trades')} 笔 / 期末 {det_p['summary'].get('end')} / "
   f"已实现 {det_p['summary'].get('pnlTotal')} 与关掉时逐分相同")
if pend:
    ck(all(p.get('shares') is None and p.get('cost') is None and p.get('pnl') is None
           and p.get('ret') is None and p.get('sellPrice') is None for p in pend),
       'pending 的股数/成本/卖价/盈亏/收益率一律留空（没发生的事不编数）')
    ck(all(p.get('statusText') for p in pend), 'pending 每条都有状态文案')
    ck(all(p.get('shape') for p in pend), 'pending 每条都带当日形态')
    ck(not any((r.get('symbol'), r.get('buyDate')) in
               {(p.get('symbol'), p.get('buyDate')) for p in pend}
               for r in (det_p.get('rows') or [])),
       'pending 的票不在已平仓明细里（同一笔不重复出现）')
    ck(not any(s.get('symbol') in {p.get('symbol') for p in pend}
               for s in (det_p.get('skipped') or [])),
       'pending 的票不再出现在「被剔除」里')
    ck(not any(p.get('symbol') == 'sz301132' for p in pend),
       '停牌/长期无数据的票（满坤科技 10-15）不进「待卖出」')
    print(f'  [·] 真库样本 {len(pend)} 笔：' +
          '、'.join(f"{p.get('symbol')} {p.get('buyDate')} {p.get('shape')}" for p in pend))
else:
    print('  [·] 本机当前没有「次日日K未入库」的真样本（当日日K已入库）→ 真库端到端断言本轮不适用，'
          '逻辑由上面的合成用例守住')

print()
print('=' * 62)
print(f"结果：{len(PASS)} 通过 / {len(FAIL)} 失败")
if FAIL:
    for f in FAIL:
        print('  ✗', f)
    print('全部通过 ✓' if not FAIL else '有失败项 ✗')
else:
    print('全部通过 ✓')
sys.exit(0 if not FAIL else 1)
