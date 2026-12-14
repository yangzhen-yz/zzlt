"""sim_order_cap_selftest.py - 模拟盘单笔上限口径的回归自测（2026-12-14）

守的不变量（用户「为啥会拒绝？不会是按照原始本金算的吧？肯定是按当前金额计算」）：
  1. 单笔上限基准 = **当前总资产**（现金＋持仓市值），不是初始本金、也不是当日开盘值。
  2. 生成建议与执行复核**共用** `_cap_qty()`，两边口径不会再漂。
  3. 实时价高于建议价时**缩量成交**，不整单拒（实盘就是"能买多少买多少"）；
     缩量只缩不放，缩到不足 1 手才拒。
  4. 单票占比的分母就是总资产本身（买入只是现金换持仓、总额不变），不再 +cost 放大分母。
  5. 当日亏损封顶仍用 day_start（那是当日基准，与单笔上限无关）。

现场数字取自用户截图（12-14 09:04 许继电气被拒）：
  total=762,094 / day_start=759,590 / 建议价 26.82 → 2800 股 / 执行价 27.31 → 76,468 > 75,959。

纯函数自测：不连库、不拉行情、不写任何表（db_hygiene 检查要过）。
"""
import os
import re
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.portfolio import trade_sim as T  # noqa: E402

PASS, FAIL = [], []
SRC = open(os.path.join(os.path.dirname(__file__), '..', 'services', 'portfolio', 'trade_sim.py'),
           encoding='utf-8').read()

# 截图现场
TOTAL = 762094.0
DAY_START = 759590.0
PROPOSED_PRICE = 26.82
LIVE = 27.31
PROPOSED_QTY = 2800


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)


# ---- 1. _cap_qty：按当前总资产 ×10%，整手向下取整 ----
ck(T._cap_qty(TOTAL, LIVE) == 2700,
   f'_cap_qty(762094, 27.31) = {T._cap_qty(TOTAL, LIVE)}（应为 2700 股）')
ck(T._cap_qty(TOTAL, PROPOSED_PRICE) == 2800,
   f'_cap_qty(762094, 26.82) = {T._cap_qty(TOTAL, PROPOSED_PRICE)}（应为 2800 股，与截图建议数量一致）')
ck(T._cap_qty(0, 10) == 0 and T._cap_qty(100000, 0) == 0, '总资产或价格为 0 时返回 0（不抛异常）')
ck(T._cap_qty(1000, 20) == 0, '上限不足 1 手时返回 0（不强行凑 1 手）')

# ---- 2. 复现旧口径的误拒，并证明新口径通过 ----
# 旧写法：_check_buy(..., qty=2800, total_capital=day_start) → 76,468 > 75,959 被整单拒
err_old = T._check_buy(1, 'sz000400', LIVE, PROPOSED_QTY, DAY_START, 1e9, [], DAY_START, 0.0)
ck(err_old is not None and '单笔金额超上限' in err_old,
   f'旧口径（基准=当日开盘值）确实会拒：{err_old}')
# 新写法：先缩量到 2700，再按当前总资产复核 → 通过
cap_qty = T._cap_qty(TOTAL, LIVE)
err_new = T._check_buy(1, 'sz000400', LIVE, cap_qty, TOTAL, 1e9, [], DAY_START, 0.0)
ck(err_new is None, f'新口径（缩量到 {cap_qty} 股 + 基准=当前总资产）通过：{err_new}')
# 同一笔若仍按 2800 股、只把基准换成当前总资产 → 仍超（说明"换基准"单独不够，必须配缩量）
err_mid = T._check_buy(1, 'sz000400', LIVE, PROPOSED_QTY, TOTAL, 1e9, [], DAY_START, 0.0)
ck(err_mid is not None,
   '只换基准不缩量仍会拒（76,468 > 76,209）——缩量是同一件事的另一半，不能只改口径')

# ---- 3. 缩量只缩不放 ----
ck(T._cap_qty(TOTAL, 20.0) > 1000, '上限允许的手数大于建议数量时，_cap_qty 本身不设上限（由调用方只缩不放）')
ck('if cap_qty < qty:' in SRC, '执行侧只在 cap_qty < qty 时缩量（不会放大建议数量）')
ck('cap_qty < LOT' in SRC, '缩量后不足 1 手时走拒单分支')

# ---- 4. 单票占比：分母不再 +cost ----
# 总资产 100,000、该票已有 15,000 市值，本次再买 5,500 → 合计 20,500 = 20.5% 应拒；
# 旧写法 20500/(100000+20500)=19.4% 会放过。（单笔 5,500 ≤ 10,000，先过单笔闸门）
held = [{'symbol': 'sz000401', 'shares': 1500, 'cost_price': 10.0}]
err_pos = T._check_buy(1, 'sz000401', 10.0, 550, 100000.0, 1e9, held, 100000.0, 0.0)
ck(err_pos is not None and '单票占比超' in err_pos,
   f'单票合计占 20.5% 被拒（旧分母会算成 19.4% 放过）：{err_pos}')
err_pos_ok = T._check_buy(1, 'sz000402', 10.0, 500, 100000.0, 1e9,
                          [{'symbol': 'sz000402', 'shares': 1500, 'cost_price': 10.0}],
                          100000.0, 0.0)
ck(err_pos_ok is None, f'单票恰好 20% 放行（边界不误伤）：{err_pos_ok}')

# ---- 5. 当日亏损封顶仍按 day_start ----
err_loss = T._check_buy(1, 'sz000403', 10.0, 100, 200000.0, 1e9, [], 100000.0, -3100.0)
ck(err_loss is not None and '当日亏损封顶' in err_loss,
   f'当日亏损 -3,100 < -3%×100,000 被拒（用 day_start 而非 total）：{err_loss}')
err_loss_ok = T._check_buy(1, 'sz000404', 10.0, 100, 200000.0, 1e9, [], 200000.0, -3100.0)
ck(err_loss_ok is None,
   '同样的亏损额在 day_start=200,000 时不触发（证明用的是 day_start，不是 total）')

# ---- 6. 资金不足优先级不变 ----
err_cash = T._check_buy(1, 'sz000405', 10.0, 1000, 200000.0, 500.0, [], 200000.0, 0.0)
ck(err_cash is not None and '资金不足' in err_cash, f'现金不足仍先报资金不足：{err_cash}')

# ---- 7. 源码接线守卫：生成与复核共用同一口径 ----
ck(SRC.count('int(total * MAX_ORDER_PCT / price / LOT)') == 1,
   '上限算式只出现在 _cap_qty 一处（生成侧不再各写一遍）')
ck(SRC.count('_cap_qty(total, price)') == 3,
   f'生成侧三处数量计算都改走 _cap_qty（实际 {SRC.count("_cap_qty(total, price)")} 处）')
ck(SRC.count('qty, total, cash_v') == 2,
   f'_check_buy 两处调用都传当前总资产（实际 {SRC.count("qty, total, cash_v")} 处）')
ck('qty, day_start, cash_v' not in SRC, '_check_buy 的调用点不再传 day_start 作单笔基准')
ck(re.search(r'def _fill_buy\(user_id: int, o: Dict, price: float, qty: Optional\[int\] = None\)', SRC)
   is not None, '_fill_buy 支持显式成交股数（缩量后 filled_qty ≠ proposed_qty）')

print(f'===== 结果：{len(PASS)} 通过 / {len(FAIL)} 失败 =====')
for b in FAIL:
    print('  [X]', b)
if FAIL:
    sys.exit(1)
print('全部通过')
