"""entry_window_selftest.py - 守「尾盘按区间买，不取单点」的口径（2026-12-04）

用户原话：「你这个买入的方案也需要优化下，肯定不能直接取具体某个时刻，而是应该
按区间随机买」。

背景：老口径用 14:45 推荐快照的记录价成交，等于假设"一定能在 14:45 按那个价买到"。
但 14:45 时很多票已经封死涨停，那个价根本排不到。区间口径改用 `minute_5m` 的
5 分钟 bar，逐根判"这一档有没有低于涨停价的成交"，有才成交、成交价取该 bar 收盘价。

这条自测守五件事：
  [1] `entry_window=None` 时逐字节等于老口径（主曲线是历史基准，不许被带偏）；
  [2] 区间内全程封死 → 剔除，且原因写清楚（不能拿记录价硬凑）；
  [3] 区间内某根打开 → 成交价 = 那根 bar 的收盘价，且取**第一根可买**的，不是第一根；
  [4] **不含未来信息**：把区间之外的 bar（含收盘 15:00）改到离谱，结果必须一字不变；
  [5] 无分钟数据 → 退回记录价并在 note 里标注，不是静默当成买到了。

全部用构造数据，不读生产库、不联网。
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.pick import rec_sim  # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'✓' if cond else '✗'}] {msg}")


D0, D, D2 = '2026-02-27', '2026-03-02', '2026-03-03'
PREV, LIMIT = 10.0, 11.0
PREV_BAR = (D0, PREV, PREV, PREV, PREV)
# 当日 K 线：盘中炸过板（最低 10.6），收盘回封 11.0 —— 老口径会按记录价 11.0 成交
BAR_SEALED = (D, 10.5, 11.0, 10.6, 11.0)
NEXT = (D2, 11.2, 11.5, 11.0, 11.3)
WIN = ('14:30', '14:57')


def _tm(hhmm):
    """把 '14:35' 拼成 minute_5m 的 time 格式：YYYYMMDD(8) + HHMMSS(6) + '000'(3)。"""
    return D.replace('-', '') + hhmm.replace(':', '') + '00' + '000'


def _bar(hhmm, o, h, l, c, vol=1000.0, amt=100000.0):
    return (_tm(hhmm), (D, _tm(hhmm), o, h, l, c, vol, amt))


def _rec(sym, name, price):
    return {'rec_date': D, 'symbol': sym, 'name': name, 'score': 60.0, 'price': price}


RECS = [_rec('sh600001', '区间内有可买', LIMIT)]
BARS = {'600001': [PREV_BAR, BAR_SEALED, NEXT]}

# 区间内的 bar：14:35 还封着（low=11），14:40 打开（low=10.9），14:45 也打开
MIN_SEALED_THEN_OPEN = {
    ('600001', D): dict([
        _bar('14:35', 11.0, 11.0, 11.0, 11.0),      # 封死，排不到
        _bar('14:40', 11.0, 11.0, 10.9, 10.95),     # 打开，可买 → first 应取这根
        _bar('14:45', 10.95, 11.0, 10.8, 10.85),    # 也打开
    ])
}
MIN_ALL_SEALED = {
    ('600001', D): dict([
        _bar('14:35', 11.0, 11.0, 11.0, 11.0),
        _bar('14:40', 11.0, 11.0, 11.0, 11.0),
        _bar('14:45', 11.0, 11.0, 11.0, 11.0),
    ])
}


def _one(orders, key='entry_price'):
    return orders[0][key] if orders else None


try:
    print('[1] 不传 entry_window：与老口径逐字节一致')
    o_old, sk_old = rec_sim.plan(RECS, BARS, 'open')
    o_none, sk_none = rec_sim.plan(RECS, BARS, 'open', mins=None, entry_window=None)
    ck(len(o_old) == 1 and o_old[0]['entry_price'] == LIMIT,
       f'老口径按记录价 {LIMIT} 成交（{_one(o_old)}）')
    ck(o_none == o_old and sk_none == sk_old, '显式传 None 与不传完全等价')
    ck(not (sk_none and '区间' in sk_none[0][1]), '老口径不会出现"区间"剔除理由')

    print('[2] 区间内全程封死 → 剔除，不拿记录价硬凑')
    o_seal, sk_seal = rec_sim.plan(RECS, BARS, 'open', mins=MIN_ALL_SEALED, entry_window=WIN)
    ck(len(o_seal) == 0, f'一笔都没成交（{len(o_seal)} 笔）')
    ck(len(sk_seal) == 1 and '全程封死涨停' in sk_seal[0][1],
       f'剔除原因写清楚：{sk_seal[0][1] if sk_seal else "无"}')
    ck('14:30' in sk_seal[0][1] and '14:57' in sk_seal[0][1],
       '剔除原因带上了区间端点，能一眼看出判的是哪个窗口')

    print('[3] 区间内某根打开 → 成交价取第一根可买 bar 的收盘价')
    o_open, sk_open = rec_sim.plan(RECS, BARS, 'open', mins=MIN_SEALED_THEN_OPEN, entry_window=WIN)
    ck(len(o_open) == 1, f'成交 1 笔（{len(o_open)} 笔）')
    ck(_one(o_open) == 10.95,
       f'成交价 = 14:40 那根的收盘价 10.95（实际 {_one(o_open)}），不是 14:45 的 10.85')
    ck('14:40' in (o_open[0]['note'] if o_open else ''),
       f'note 标了成交时刻：{o_open[0]["note"] if o_open else "无"}')

    print('[4] 不含未来信息：改区间之外的 bar，结果必须一字不变')
    polluted = {('600001', D): dict(MIN_SEALED_THEN_OPEN[('600001', D)])}
    polluted[('600001', D)][_tm('15:00')] = (D, _tm('15:00'), 50.0, 99.0, 50.0, 99.0, 1e9, 1e12)
    polluted[('600001', D)][_tm('14:00')] = (D, _tm('14:00'), 1.0, 1.0, 1.0, 1.0, 1e9, 1e12)
    o_pol, sk_pol = rec_sim.plan(RECS, BARS, 'open', mins=polluted, entry_window=WIN)
    ck(_one(o_pol) == _one(o_open),
       f'收盘 15:00 与 14:00 的 bar 改成天价/地价后，成交价仍是 {_one(o_pol)}')
    ck([o['note'] for o in o_pol] == [o['note'] for o in o_open], 'note 也不受区间外 bar 影响')

    print('[5] 无分钟数据 → 退回记录价并标注，不是静默成交')
    o_none_min, sk_none_min = rec_sim.plan(RECS, BARS, 'open', mins={}, entry_window=WIN)
    ck(len(o_none_min) == 1 and _one(o_none_min) == LIMIT,
       f'退回记录价 {LIMIT}（实际 {_one(o_none_min)}）')
    ck('无分钟数据' in (o_none_min[0]['note'] if o_none_min else ''),
       f'note 明确标注降级：{o_none_min[0]["note"] if o_none_min else "无"}')

    print('[6] 四种成交规则各取各的价')
    cases = {'first': 10.95, 'last': 10.85, 'avg': (10.95 + 10.85) / 2}
    for rule, want in cases.items():
        o_r, _ = rec_sim.plan(RECS, BARS, 'open', mins=MIN_SEALED_THEN_OPEN,
                              entry_window=WIN, entry_rule=rule)
        ck(o_r and abs(o_r[0]['entry_price'] - want) < 1e-9,
           f'{rule} → {want:.4f}（实际 {_one(o_r)}）')
    o_v, _ = rec_sim.plan(RECS, BARS, 'open', mins=MIN_SEALED_THEN_OPEN,
                          entry_window=WIN, entry_rule='vwap')
    ck(o_v and abs(o_v[0]['entry_price'] - 100000.0 / 1000.0) < 1e-9,
       f'vwap → 成交额/成交量 = 100.0（实际 {_one(o_v)}）')

    print('[7] random 必须可复现：同输入同输出')
    r1, _ = rec_sim.plan(RECS, BARS, 'open', mins=MIN_SEALED_THEN_OPEN,
                         entry_window=WIN, entry_rule='random')
    r2, _ = rec_sim.plan(RECS, BARS, 'open', mins=MIN_SEALED_THEN_OPEN,
                         entry_window=WIN, entry_rule='random')
    ck(r1 and _one(r1) == _one(r2), f'两次跑同一价 {_one(r1)} = {_one(r2)}')
    ck(_one(r1) in (10.95, 10.85), '随机只落在可买的两根上，不会选中封死那根')

    print('[8] 区间口径下 strict_seal 自动让位（真实 bar 已判过）')
    o_both, sk_both = rec_sim.plan(RECS, BARS, 'open', mins=MIN_SEALED_THEN_OPEN,
                                   entry_window=WIN, strict_seal=True)
    ck(len(o_both) == 1 and _one(o_both) == 10.95,
       f'14:45 记录价=涨停 但 14:40 打开过 → 仍成交（{_one(o_both)}）')

    print('[9] 接线守卫：simulate/trades_detail 把区间参数传下去了')
    import inspect
    src = inspect.getsource(rec_sim.simulate)
    ck('entry_window=entry_window' in src, 'simulate 把 entry_window 传给 _curve_stats')
    ck('load_minute(' in src, 'simulate 在区间口径下才读分钟库')
    src_t = inspect.getsource(rec_sim.trades_detail)
    ck('entry_window=entry_window' in src_t, 'trades_detail 把 entry_window 传给 plan')
    from app.api.routers import recommend as REC
    sig = inspect.signature(REC.get_recommend_sim_api)
    ck('window' in sig.parameters or 'entry_window' in sig.parameters,
       'sim 接口暴露了区间参数')
    sig_t = inspect.signature(REC.get_recommend_sim_trades_api)
    ck('window' in sig_t.parameters or 'entry_window' in sig_t.parameters,
       'trades 接口暴露了区间参数')

finally:
    pass

print()
print('=' * 62)
print(f'结果：{len(PASS)} 通过 / {len(FAIL)} 失败')
if FAIL:
    for f in FAIL:
        print('  FAIL:', f)
    sys.exit(1)
print('全部通过 ✓')
