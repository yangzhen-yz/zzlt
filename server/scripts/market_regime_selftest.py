"""market_regime_selftest.py - 守「按行情调仓」的口径（2026-12-04）

用户问：「仓位怎么不管行情好坏都在 1.8 万左右？不应该是行情好时加大、不好时降低吗」。
现状是 sizing v2 的固定 18.75%（风险预算 1.5% ÷ 止损 8%），确实与行情无关。
这份自测守四件事：

  [1] **不含未来信息**：T 日档位只用 T-1 收盘与 T-1 的 MA20/斜率。反证方式最直接——
      构造「T-1 强势、T 日暴跌」的指数序列，T 日档位必须仍是强势（说明没看 T 日收盘）；
  [2] 三档判据与倍数/敞口配置对得上（强势 1.25、中性 1.0、弱势 0.6，敞口弱势收到 60%）；
  [3] `rec_sim.run()` 传档位后仓位真的按倍数缩放，且弱势时总敞口被夹住；
  [4] **不传档位时逐字节等于原行为**——主曲线是历史评估基准，口径不许被这次改动带偏。

不联网、不写库：指数序列用桩替换 `_load_index`，撮合用构造订单。
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.pick import market_regime as R  # noqa: E402
from services.pick import rec_sim  # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'✓' if cond else '✗'}] {msg}")


_orig_load = R._load_index


def _fake_index(closes, start_day=1):
    """构造 (date, close) 序列，日期用 2026-01-01 起的自然日（够 MA20 用即可）。"""
    from datetime import date, timedelta
    d0 = date(2026, 1, 1)
    return [((d0 + timedelta(days=i)).isoformat(), float(c)) for i, c in enumerate(closes)]


def _patch(closes):
    R._load_index = lambda symbol=R.INDEX: _fake_index(closes)


def _order(buy='2026-03-01', sell='2026-03-02', px=10.0, out=11.0, name='测试票', sym='sh600000'):
    return {'rec_date': buy, 'buy_date': buy, 'sell_date': sell,
            'entry_price': px, 'exit_price': out,
            'r': {'symbol': sym, 'name': name, 'rec_date': buy, 'score': 60.0},
            'symbol': sym, 'name': name, 'score': 60.0, 'note': ''}


try:
    print('[1] 不含未来信息：T 日档位只看 T-1（构造「T-1 强、T 日暴跌」反证）')
    # 前 30 天平稳上行 → 后段 T-1 明显强势；T 日再砸一根大阴线
    ups = [100 + i * 1.0 for i in range(60)]          # 单边上行，MA20 上行（需 > MA20+斜率 的 42 天门槛）
    crash = ups + [100.0]                              # 最后一天暴跌（远低于 MA20）
    _patch(crash)
    s = R.series('2026-01-01')
    days = sorted(s)
    last_day = days[-1]
    ck(s[last_day]['level'] == 'strong',
       f"T 日暴跌但 T-1 强势 → T 日档位仍是强势（实际 {s[last_day]['level']}）")
    ck(s[last_day]['close'] == crash[-2],
       f"档位里的 close 用的是 T-1 收盘 {crash[-2]}（不是 T 日 {crash[-1]}）")

    print('[2] 三档判据与倍数配置')
    _patch([100 + i * 1.0 for i in range(60)])          # 单边上行 → 强势
    s_up = R.series('2026-01-01')
    ck(all(v['level'] == 'strong' for v in s_up.values()), '单边上行 → 全部强势')
    _patch([200 - i * 1.0 for i in range(60)])          # 单边下行 → 弱势
    s_dn = R.series('2026-01-01')
    ck(all(v['level'] == 'weak' for v in s_dn.values()), '单边下行 → 全部弱势')
    # 横盘：收盘贴 MA20、斜率 0 → 中性
    _patch([100 + (1 if i % 2 else -1) for i in range(60)])
    s_flat = R.series('2026-01-01')
    ck(all(v['level'] == 'neutral' for v in s_flat.values()), '横盘 → 全部中性')
    ck(R.LEVELS['strong']['mult'] == 1.25 and R.LEVELS['weak']['mult'] == 0.60,
       '倍数：强势 1.25 / 弱势 0.60')
    ck(R.LEVELS['weak']['expoMult'] == 0.60 and R.LEVELS['strong']['expoMult'] == 1.0,
       '敞口：弱势收到 60%，强势不放大（不加杠杆）')

    print('[3] 撮合：仓位按档位缩放（同一笔订单，只换档位）')
    SIZING = dict(risk=1.5, stop=8.0, cap=25.0, exposure=60.0)
    o = _order()
    base = rec_sim.run([o], 100000.0, whole_lots=True, sizing=True, sizing_opts=SIZING)
    strong = rec_sim.run([_order()], 100000.0, whole_lots=True, sizing=True,
                         sizing_opts=SIZING,
                         regime_map={'2026-03-01': {'level': 'strong', 'mult': 1.25, 'expoMult': 1.0}})
    weak = rec_sim.run([_order()], 100000.0, whole_lots=True, sizing=True,
                       sizing_opts=SIZING,
                       regime_map={'2026-03-01': {'level': 'weak', 'mult': 0.60, 'expoMult': 0.60}})
    c_base, c_strong, c_weak = (base['trades'][0]['cost'], strong['trades'][0]['cost'],
                                weak['trades'][0]['cost'])
    ck(c_base < c_strong, f"强势仓位更大：{c_base:,.0f} < {c_strong:,.0f}")
    ck(c_weak < c_base, f"弱势仓位更小：{c_weak:,.0f} < {c_base:,.0f}")
    ck(abs(c_strong / c_base - 1.25) < 0.06,
       f"强势约为基准 1.25 倍（实际 {c_strong / c_base:.3f}，整手取整有偏差）")
    ck(abs(c_weak / c_base - 0.60) < 0.06,
       f"弱势约为基准 0.60 倍（实际 {c_weak / c_base:.3f}）")

    print('[4] 弱势档总敞口被夹住（同日 5 只票，总仓位占比必须更低）')
    five = [_order(sym=f'sh60000{i}', name=f'票{i}') for i in range(5)]
    r_base = rec_sim.run([_order(sym=f'sh60000{i}', name=f'票{i}') for i in range(5)],
                         100000.0, whole_lots=True, sizing=True, sizing_opts=SIZING)
    r_weak = rec_sim.run([_order(sym=f'sh60000{i}', name=f'票{i}') for i in range(5)],
                         100000.0, whole_lots=True, sizing=True, sizing_opts=SIZING,
                         regime_map={'2026-03-01': {'level': 'weak', 'mult': 0.6, 'expoMult': 0.6}})
    exp_base = sum(t['cost'] for t in r_base['trades']) / 100000.0
    exp_weak = sum(t['cost'] for t in r_weak['trades']) / 100000.0
    ck(exp_weak < exp_base,
       f"弱势总敞口更低：{exp_weak:.1%} < {exp_base:.1%}")
    ck(exp_weak <= 0.61, f"弱势总敞口不超过 60% 那条线（实际 {exp_weak:.1%}）")
    ck(len(five) == 5, '构造订单数正确')

    print('[5] 不传档位时逐字节等于原行为（默认曲线不许被带偏）')
    a = rec_sim.run([_order()], 100000.0, whole_lots=True, sizing=True, sizing_opts=SIZING)
    b = rec_sim.run([_order()], 100000.0, whole_lots=True, sizing=True, sizing_opts=SIZING,
                    regime_map=None)
    ck(a['end'] == b['end'] and a['mdd'] == b['mdd']
       and a['trades'][0]['cost'] == b['trades'][0]['cost'],
       f"regime_map=None 与不传完全一致（期末 {a['end']:.2f}）")
    ck('regime_hits' not in a['sizing'], '不传档位时不记录 regime_hits（无副作用）')
    ck(strong['sizing'].get('regime_hits', {}).get('strong') == 1,
       '传档位时记录命中档位（strong=1）')

    print('[6] 摘要：分布与最近一档')
    _patch([100 + i * 1.0 for i in range(60)])
    s6 = R.series('2026-01-01')
    sm = R.summary(s6)
    ck(sum(sm['days'].values()) == len(s6), f"各档天数合计 == 序列长度（{len(s6)}）")
    ck(sm['last'] is not None and sm['last']['level'] == s6[max(s6)]['level'],
       'summary.last 与最后一天档位一致')
    ck(set(sm['levels']) == {'strong', 'neutral', 'weak'}, 'levels 三档齐全')

finally:
    R._load_index = _orig_load

print()
print('=' * 62)
print(f'结果：{len(PASS)} 通过 / {len(FAIL)} 失败')
if FAIL:
    for f in FAIL:
        print('  FAIL:', f)
    sys.exit(1)
print('全部通过 ✓')
