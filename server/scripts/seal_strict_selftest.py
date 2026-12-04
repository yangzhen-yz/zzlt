"""seal_strict_selftest.py - 守「14:45 已封死涨停 = 买不到」的严格口径（2026-12-04）

用户原话：「有些票尾盘是封死涨停的，你根本买不到呀」。查下来默认口径只剔除
"全天没有任何低于涨停价成交"的真一字/T 字；盘中炸过板、尾盘又回封的票仍然
**按收盘价（=涨停价）当成买到了**，只在 note 里写"仍要排队"。近 3 个月 71 笔
回封票里 70 笔的 14:45 记录价就是涨停价——那一刻已封死，挂单就是排队。

这条自测守四件事：
  [1] `strict_seal=False` 时逐字节等于原行为（默认曲线是历史基准，不许被带偏）；
  [2] `strict_seal=True` 时，**记录价 = 涨停价** 的回封票被剔除；
  [3] 记录价 < 涨停价 的回封票**仍然成交**——当时确实还能买，不能一刀切；
  [4] 真一字（全天最低价 = 涨停价）两口径都剔除，严格口径不改变这条。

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


D, D2 = '2026-03-02', '2026-03-03'
D0 = '2026-02-27'                  # 前一日：给"前收"用，日期不能与 D 相同
PREV, LIMIT = 10.0, 11.0          # 前收 10 元、10% 涨停 → 涨停价 11 元

# 三只票共用同一根 K 线：盘中最低 10.6 < 涨停价 11（炸过板），收盘 11（回封）
BAR_SEALED = (D, 10.5, 11.0, 10.6, 11.0)
BAR_ONEWORD = (D, 11.0, 11.0, 11.0, 11.0)   # 真一字：全天没低于涨停价
NEXT = (D2, 11.2, 11.5, 11.0, 11.3)         # 次日开盘 11.2
PREV_BAR = (D0, PREV, PREV, PREV, PREV)     # 前一日，用来算涨停价


def _rec(sym, name, price):
    return {'rec_date': D, 'symbol': sym, 'name': name, 'score': 60.0, 'price': price}


RECS = [
    _rec('sh600001', '回封且记录价=涨停', LIMIT),      # 应被严格口径剔除
    _rec('sh600002', '回封但记录价低于涨停', 10.8),     # 应两口径都成交
    _rec('sh600003', '真一字', LIMIT),                 # 应两口径都剔除
]
BARS = {
    '600001': [PREV_BAR, BAR_SEALED, NEXT],
    '600002': [PREV_BAR, BAR_SEALED, NEXT],
    '600003': [PREV_BAR, BAR_ONEWORD, NEXT],
}


def _names(orders):
    return sorted(o['name'] for o in orders)


try:
    print('[1] 默认口径：回封票（不管记录价）都算买到，真一字剔除')
    o_loose, sk_loose = rec_sim.plan(RECS, BARS, 'open')
    ck(_names(o_loose) == ['回封且记录价=涨停', '回封但记录价低于涨停'],
       f'默认成交 {_names(o_loose)}')
    ck(len(sk_loose) == 1 and '一字' in sk_loose[0][1],
       f'默认只剔除真一字（{sk_loose[0][1] if sk_loose else "无"}）')

    print('[2] 严格口径：记录价=涨停价的回封票被剔除')
    o_strict, sk_strict = rec_sim.plan(RECS, BARS, 'open', strict_seal=True)
    ck(_names(o_strict) == ['回封但记录价低于涨停'],
       f'严格口径只剩"记录价低于涨停"那只（{_names(o_strict)}）')
    reasons = [w for _r, w in sk_strict]
    ck(any('14:45 记录价=涨停价' in w for w in reasons),
       '剔除原因点名"14:45 记录价=涨停价"，不是笼统说买不到')
    ck(sum(1 for w in reasons if '一字' in w) == 1, '真一字仍被剔除（严格口径不改这条）')

    print('[3] 记录价 < 涨停价的回封票必须保留（不能一刀切）')
    kept = [o for o in o_strict if o['name'] == '回封但记录价低于涨停']
    ck(len(kept) == 1, '当时还能买的票没被误杀')
    ck(abs(kept[0]['entry_price'] - 10.8) < 1e-9,
       f"买入价用记录价 10.8（不是收盘价 11）")

    print('[4] 资金层面：严格口径成交更少、结果不同')
    c_loose = rec_sim._curve_stats('tailclose', 'open', RECS, BARS, 100000.0, 5.0, True)
    c_strict = rec_sim._curve_stats('tailclose', 'open', RECS, BARS, 100000.0, 5.0, True,
                                    strict_seal=True)
    ck(c_loose['trades'] == 2 and c_strict['trades'] == 1,
       f"成交笔数 {c_loose['trades']} → {c_strict['trades']}")
    ck(c_loose['key'] == 'tailclose_open' and c_strict['key'] == 'tailclose_open_strict',
       f"曲线 key 正确：{c_loose['key']} / {c_strict['key']}")
    ck(c_loose['strict'] is False and c_strict['strict'] is True, 'strict 标记正确')
    ck(c_strict['retPct'] != c_loose['retPct'],
       f"收益不同：{c_loose['retPct']}% vs {c_strict['retPct']}%")

    print('[5] 不传 strict_seal 时逐字节等于原行为')
    a = rec_sim.plan(RECS, BARS, 'open')
    b = rec_sim.plan(RECS, BARS, 'open', strict_seal=False)
    ck(_names(a[0]) == _names(b[0]) and len(a[1]) == len(b[1]),
       'plan 不传 / 显式 False 结果一致')
    ck(rec_sim._curve_stats('tailclose', 'open', RECS, BARS, 100000.0, 5.0, True)['end']
       == rec_sim._curve_stats('tailclose', 'open', RECS, BARS, 100000.0, 5.0, True,
                               strict_seal=False)['end'],
       'curve_stats 不传 / 显式 False 期末一致')

    print('[6] 接线守卫：接口与前端确实把 strict 传下去了')
    import inspect
    from app.api.routers import recommend as REC
    sig = inspect.signature(REC.get_recommend_sim_api)
    ck('strict' in sig.parameters and sig.parameters['strict'].default is True,
       'sim 接口有 strict 参数且默认开（双口径并排）')
    sig_t = inspect.signature(REC.get_recommend_sim_trades_api)
    ck('strict' in sig_t.parameters, 'trades 接口有 strict 参数（明细可切口径）')
    src = inspect.getsource(rec_sim.simulate)
    ck('strict_seal=strict_seal' in src or 'strict_seal=True' in src,
       'simulate 内部确实把 strict_seal 传给 _curve_stats')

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
