# -*- coding: utf-8 -*-
"""流动性降级可观测性长期守卫（2026-11-30）。

锁住：
1. liq_degrade_status() 有 active/since/reason/fallback 四字段，初始应为非降级；
2. _mark_liq_degrade 置位、_clear_liq_degrade 清位；
3. selectable_symbols 在流动性抛异常且有 stale 缓存时，回退到 stale（不放行全市场）；
4. 告警在"正常→降级"翻转时只推一次（限频模拟），重复标记不再推。

不打真实网络、不写真实库；告警 sender 用注入的假函数。
"""
import sys
import os

SERVER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SERVER)

from services.data import universe as U  # noqa: E402
from services.ops import alert_throttle as AT  # noqa: E402

checks = []


def ck(desc, ok, detail=''):
    checks.append((bool(ok), desc, detail))


# 全程 patch 告警推送，避免自测触发真实企微消息（每日限频仅 2 次，误推会挤掉真告警）
alert_calls = []
_orig_push = AT.push_non_stock_alert
AT.push_non_stock_alert = lambda text, source: alert_calls.append(source) or True


# 1. 初始状态字段
U._clear_liq_degrade()
st = U.liq_degrade_status()
ck('状态四字段齐全', set(st) >= {'active', 'since', 'reason', 'fallback'}, str(st))
ck('初始非降级', st['active'] is False, str(st))

# 2. 标记/清除
U._mark_liq_degrade('test-error', 'stale缓存')
ck('标记后置位', U.liq_degrade_status()['active'] is True)
ck('标记记录 fallback', U.liq_degrade_status()['fallback'] == 'stale缓存')
U._clear_liq_degrade()
ck('清除后复位', U.liq_degrade_status()['active'] is False)

# 3. stale 回退：注入会抛异常的 filter_codes + 已有 stale 缓存
#    注意 selectable_symbols() 无入参，票池来自 eligible_symbols()，patch 它注入。
import services.data.liquidity as L  # noqa: E402
orig_filter = L.filter_codes
orig_eligible = U.eligible_symbols
orig_cache = dict(U._SELECTABLE_CACHE)
try:
    U._clear_liq_degrade()
    U.eligible_symbols = lambda: ['600000', '000001', '000002']
    U._SELECTABLE_CACHE.update(ts=1e9, value=['600000', '000001'])  # 假装上次成功结果
    L.filter_codes = lambda _scope: (_ for _ in ()).throw(RuntimeError('模拟流动性故障'))
    U._SELECTABLE_TTL = 0  # 强制不走 fresh 命中
    got = U.selectable_symbols()
    ck('异常时回退 stale 缓存', got == ['600000', '000001'], str(got))
    ck('stale 回退不影响"放进未过滤票"', '000002' not in got, str(got))
    ck('回退时标记降级', U.liq_degrade_status()['active'] is True)
    ck('fallback 记为 stale缓存', U.liq_degrade_status()['fallback'] == 'stale缓存')
finally:
    L.filter_codes = orig_filter
    U.eligible_symbols = orig_eligible
    U._SELECTABLE_CACHE.clear(); U._SELECTABLE_CACHE.update(orig_cache)
    U._SELECTABLE_TTL = 600.0
    U._clear_liq_degrade()

# 4. 无 stale 时回退全市场（旧行为保底）
try:
    U.eligible_symbols = lambda: ['600000', '000002']
    U._SELECTABLE_CACHE.update(ts=0.0, value=[])
    L.filter_codes = lambda _scope: (_ for _ in ()).throw(RuntimeError('模拟故障'))
    got = U.selectable_symbols()
    ck('无 stale 时回退不含流动性(保底可用)', isinstance(got, list), str(got))
    ck('fallback 记为无缓存', U.liq_degrade_status()['fallback'] == '不含流动性(无缓存)')
finally:
    L.filter_codes = orig_filter
    U.eligible_symbols = orig_eligible
    U._SELECTABLE_CACHE.clear(); U._SELECTABLE_CACHE.update(orig_cache)
    U._clear_liq_degrade()

# 5. 告警翻转只推一次：用开头统一 patch 的 fake，先清空计数。
alert_calls.clear()
U._clear_liq_degrade()
U._mark_liq_degrade('e1', 'stale缓存')
U._mark_liq_degrade('e2', 'stale缓存')  # 已降级，不应再推
ck('降级仅在翻转时推一次告警', len(alert_calls) == 1, str(alert_calls))
U._clear_liq_degrade()
U._mark_liq_degrade('e3', 'stale缓存')  # 恢复后再降级，应再推
ck('恢复后再降级可再推', len(alert_calls) == 2, str(alert_calls))
AT.push_non_stock_alert = _orig_push
U._clear_liq_degrade()

failed = [c for c in checks if not c[0]]
for ok, desc, detail in checks:
    print(f'{"PASS" if ok else "FAIL"}  {desc}{"  " + detail if (detail and not ok) else ""}')
print(f'\nPASS {len(checks) - len(failed)}/{len(checks)}')
sys.exit(1 if failed else 0)
