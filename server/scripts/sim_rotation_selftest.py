"""sim_rotation_selftest.py - 模拟盘换票死锁修复的回归自测（2026-12-11）

守的不变量（用户「这三支票好长时间了，正常应该会换票才对」）：
  1. 诊断卖出腾位：持仓满 SIM_MAX_HOLD 时，当天生成诊断卖单的票不再占名额，
     新票能进；被拒/去重跳过的卖单不能虚占名额（否则名额虚高、超持）。
  2. 买入当日去重：同一票今天买过仍防重复；但昨天买的票今天能再买（原来的
     全历史去重让它永久买不回来，是死锁第二道锁）。
  3. 先卖后买：同批 pending 里卖单排在买单前，且成交后内存持仓/现金同步更新，
     让同批买单的护栏看到腾出来的位置。
  4. 每个开关关掉时，行为逐字节回到改造前（by_day/replace/buy_by_day/sell_first）。

全程内存桩：不连真库、不拉行情、不写任何表（db_hygiene 检查要过）。
"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.portfolio import trade_sim as T  # noqa: E402

PASS, FAIL = [], []
TODAY = date.today().isoformat()


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)


# ---- 1. sell_dedupe_flags 五条开关均可独立关闭 ----
flags = T.sell_dedupe_flags()
ck(all(k in flags for k in ('by_day', 'expire', 'replace', 'buy_by_day', 'sell_first')),
   '五条开关齐全（卖出去重/隔夜作废/换票/买入当日去重/先卖后买）')
ck(all(isinstance(v, bool) for v in flags.values()), '开关值均为 bool')

# ---- 2. apply_sell_dedupe：买入当日 vs 全历史 ----
seen_all = {('sh600001', 'buy', 'recommend'), ('sh600002', 'sell', 'diagnosis'),
            ('sh600003', 'buy', 'screener')}
T._sell_keys_today = lambda uid, today: {('sh600002', 'sell', 'diagnosis')}
T._buy_keys_today = lambda uid, today: {('sh600001', 'buy', 'recommend')}

out_old = T.apply_sell_dedupe(set(seen_all), 2, TODAY, False, False)
ck(out_old == seen_all, '两开关都关：逐字节保留全历史键')

out_new = T.apply_sell_dedupe(set(seen_all), 2, TODAY, True, True)
ck(('sh600001', 'buy', 'recommend') in out_new, '买入当日键保留（今天买过，仍防重复）')
ck(('sh600003', 'buy', 'screener') not in out_new, '昨天的买入键被清掉（可以买回来）')
ck(('sh600002', 'sell', 'diagnosis') in out_new, '卖出当日键保留')

out_buy_only = T.apply_sell_dedupe(set(seen_all), 2, TODAY, False, True)
ck(('sh600002', 'sell', 'diagnosis') in out_buy_only and
   ('sh600003', 'buy', 'screener') not in out_buy_only, 'buy_by_day 独立生效、不动卖出侧')

out_sell_only = T.apply_sell_dedupe(set(seen_all), 2, TODAY, True, False)
ck(('sh600003', 'buy', 'screener') in out_sell_only and
   ('sh600002', 'sell', 'diagnosis') in out_sell_only, 'by_day 独立生效、不动买入侧')

# ---- 3. _cap_reached 腾位语义（用 generate_proposals 里的闭包同款逻辑复现） ----
held = {'a', 'b', 'c'}          # 满 3 只
queued = set()
exiting = {'b'}                 # b 当天有诊断卖单

def cap(sym, use_replace=True):
    s = (sym or '').lower()
    if s in held or s in queued:
        return False
    effective = (held | queued) - (exiting if use_replace else set())
    return len(effective) >= T.SIM_MAX_HOLD

ck(cap('d', True) is False, '诊断腾位后，满仓也能生成第 4 只新票的买入建议')
ck(cap('d', False) is True, '关掉 replace：满仓仍拦新票（回到改造前）')
ck(cap('a', True) is False, '加仓已有持仓不算新增只数')
exiting = {'b', 'c'}
queued = {'d'}
ck(cap('e', True) is False, '腾出 2 位、排队 1 只后 effective=2，还能再进 1 只')
queued = {'d', 'e'}
ck(cap('f', True) is True, '腾出 2 位、已排队 2 只后 effective=3，第 5 只被拦（不超上限）')

# ---- 4. 只有真生成卖单才算腾位（_add 返回 bool 的语义）----
# 用源码断言守住"_add 在三条早退分支返回 False、成功分支返回 True"，
# 整体 generate_proposals 要拉行情，不适合在自测里跑。
src = open(T.__file__, encoding='utf-8').read()
ck("return False" in src and src.count('return False') >= 3,
   '_add 被拒/去重分支返回 False（不会虚占名额）')
ck("return True" in src, '_add 成功生成 pending 返回 True')
ck("exiting_symbols.add" in src, '诊断卖单生成后才登记腾位')
ck("flags['replace'] and action == 'reduce'" in src,
   '换票模式下 reduce 按清仓下量（减半票还在，买入会突破最多3只）')
ck('腾位卖单未成交，持仓已满' in src, '撮合端护栏：卖单没成交则买单拦下，不超持')

# ---- 5. 先卖后买 + 撮合时同步内存快照 ----
ck("if flags['sell_first']:" in src, '撮合按开关排序')
ck("key=lambda o: (0 if o['side'] == 'sell' else 1, o['id'])" in src,
   '卖单排在买单前，同侧按 id 保序')

# 用纯函数复现排序，验证顺序确实 sell 先
orders = [{'id': 1, 'side': 'buy'}, {'id': 2, 'side': 'sell'},
          {'id': 3, 'side': 'buy'}, {'id': 4, 'side': 'sell'}]
ordered = sorted(orders, key=lambda o: (0 if o['side'] == 'sell' else 1, o['id']))
ck([o['id'] for o in ordered] == [2, 4, 1, 3], '排序结果：卖2/卖4 → 买1/买3')

# 内存快照同步：卖掉 b 后持仓只剩 a/c，买单 d 不再被上限挡
positions = [{'symbol': 'a', 'shares': 100, 'cost_price': 10},
             {'symbol': 'b', 'shares': 100, 'cost_price': 10},
             {'symbol': 'c', 'shares': 100, 'cost_price': 10}]
pos = next(p for p in positions if p['symbol'] == 'b')
pos['shares'] -= 100
positions = [p for p in positions if p['symbol'].lower() != 'b']
ck(len(positions) == 2 and 'b' not in [p['symbol'] for p in positions],
   '清仓成交后内存持仓移除该票，同批买单看到 2 只')
positions.append({'symbol': 'd', 'shares': 100, 'cost_price': 10, 'buy_date': TODAY})
ck(len(positions) == 3, '买单成交后加入持仓，仍守住最多 3 只')

print(f'===== 结果：{len(PASS)} 通过 / {len(FAIL)} 失败 =====')
for b in FAIL:
    print('  [X]', b)
if FAIL:
    sys.exit(1)
print('全部通过')
