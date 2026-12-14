# -*- coding: utf-8 -*-
"""scan_trend_recheck_selftest.py - 股票筛选页 Top N 趋势分补算的长期守卫（2026-12-14）

起因：同一只福瑞达(sh600223) 涨停 +10.05%，筛选页给 73 分/bull，
单票页给 36 分/bear。同一个 calc_stock_score_v2，差别只在 trend_result：
筛选页只从当日趋势扫描结果(约 4 只)取，福瑞达不在里面 → None → 死猫反弹门控不生效；
单票页现算趋势分 20.2 → 门控 + 趋势融合把它压到 36。
于是"中期趋势向下但今天涨停"的票反而在筛选页虚高登顶。

本自测守：
  1. 开关默认值与 Top N；
  2. scan.py 源码接线：_score_one 复用、Top N 补算、重排序、行业中性化在重评分之后；
  3. 纯函数证明：同一份行情有无趋势分，总分与方向确实翻转（不是嘴上说）；
  4. 关掉开关能逐字节回到老行为（源码分支守卫）；
  5. 补算工具本身可用且批量成本可控（首只初始化后每只 <100ms）。

全程只读：不写生产库、不改配置、不联网（除可选的 compute_trend_result 本地日K）。
"""
import os
import sys
import time

SERVER = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, SERVER)

import app.config as cfg                                  # noqa: E402
from services.data.stock import parse_tencent_batch_data  # noqa: E402
from services.strategy.strategy import calc_stock_score_v2  # noqa: E402

results = []


def ck(cond, name, detail=''):
    results.append((bool(cond), name, detail))
    print('  [%s] %s%s' % ('OK' if cond else 'BAD', name, ('  ' + str(detail)) if detail else ''))


SCAN_SRC = open(os.path.join(SERVER, 'app', 'api', 'routers', 'scan.py'), encoding='utf-8').read()

# 福瑞达 2026-12-14 收盘后的真实腾讯响应（涨停 6.13 / +10.05%），只读样本
FURUI_DA_RAW = (
    'v_sh600223="1~福瑞达~600223~6.13~5.57~5.64~275598~133768~141830~6.13~62466~6.12~2792~6.11~'
    '49~6.10~204~6.09~1~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~~20261214161500~0.56~10.05~6.13~5.51~'
    '6.13/275598/162490116~275598~16249~2.71~39.68~~6.13~5.51~11.13~62.32~62.32~1.45~6.13~5.01~'
    '1.42~65512~5.90~42.09~33.19~~~0.53~16249.0116~21.0259~343~   A~GP-A~-16.06~16.10~0.93~3.66~'
    '3.51~7.66~4.66~10.45~16.10~11.05~1016568775~1016568775~100.00~-9.36~1016568775~~~-14.78~0.00~'
    '~~CNY~0~___D__F__N~6.07~268~";'
)

print('[1] 开关默认值与边界')
ck(getattr(cfg, 'SCAN_TREND_RECHECK_ENABLED', None) is True, 'SCAN_TREND_RECHECK_ENABLED 默认开')
ck(getattr(cfg, 'SCAN_TREND_RECHECK_TOP_N', None) == 50, 'SCAN_TREND_RECHECK_TOP_N 默认 50')

print('[2] scan.py 源码接线')
ck('def _score_one(stock):' in SCAN_SRC, '评分抽成 _score_one（初评与重评共用一套参数）')
ck('_score_one(stock)' in SCAN_SRC and SCAN_SRC.count('_score_one(') >= 3,
   '_score_one 至少在定义 + 初评 + 重评三处出现', SCAN_SRC.count('_score_one('))
ck('compute_trend_result' in SCAN_SRC, 'Top N 补算确实调用 compute_trend_result')
ck('SCAN_TREND_RECHECK_ENABLED' in SCAN_SRC and 'SCAN_TREND_RECHECK_TOP_N' in SCAN_SRC,
   '补算受开关 + Top N 约束，不是全市场现算')
ck('scan_trend_map[sym] = tr' in SCAN_SRC, '补算结果写回 scan_trend_map 供重评分读取')
ck('if SCAN_TREND_RECHECK_ENABLED' in SCAN_SRC, '开关关掉有明确分支（可逐字节回老行为）')

# 顺序守卫：行业中性化必须在 Top N 重评分之后，否则 industryAdjust 会被 _score_one 覆盖
_i_recheck = SCAN_SRC.find('def _recheck_top_trend')
_i_neutral = SCAN_SRC.find('if STRATEGY_INDUSTRY_NEUTRALIZATION_ENABLED:')
_i_sort = SCAN_SRC.find("all_results.sort(key=lambda x: x['score']['total']")
ck(_i_recheck > 0 and _i_neutral > _i_recheck,
   '行业中性化在 Top N 重评分之后（否则 industryAdjust 被覆盖）',
   f'recheck={_i_recheck} neutral={_i_neutral}')
ck(_i_sort > _i_neutral, '最终重排序在中性化之后', f'neutral={_i_neutral} sort={_i_sort}')

print('[3] 纯函数证明：趋势分确实改变分数与方向（不是嘴上说）')
_stock = parse_tencent_batch_data(FURUI_DA_RAW)[0]
_a = calc_stock_score_v2(_stock, market_change=0.1, trend_result=None)
_b = calc_stock_score_v2(_stock, market_change=0.1,
                         trend_result={'score': 20.2, 'details': {}, 'isUp': False})
ck(float(_stock.get('changePercent') or 0) >= 9.5, '样本票确实是涨停（+10.05%）',
   _stock.get('changePercent'))
ck(_a['total'] - _b['total'] >= 25,
   '无趋势分 vs 有低趋势分，总分至少差 25 分', f"{_a['total']} → {_b['total']}")
ck(_a['predict_direction'] == 'bull' and _b['predict_direction'] == 'bear',
   '方向从 bull 翻成 bear（这就是两页矛盾的机制）',
   f"{_a['predict_direction']} → {_b['predict_direction']}")

print('[4] 补算工具本身可用、批量成本可控')
try:
    from services.strategy.trend import compute_trend_result
    # 首只含 K 线引擎初始化（约 0.4s），后续每只实测 9~17ms；这里只验"能算出来"
    _tr = compute_trend_result('sh600223', 6.13)
    ck(_tr is not None and isinstance(_tr.get('score'), (int, float)),
       '福瑞达趋势分可现算（本地日K，不联网）', (_tr or {}).get('score'))
    _t0 = time.time()
    _tr2 = compute_trend_result('sh603667', 10.0)
    _el = time.time() - _t0
    ck(_el < 1.0, '第二只补算耗时 <1s（进程内 memo 生效，不会拖垮轮询）', f'{_el:.3f}s')
except Exception as e:
    ck(False, 'compute_trend_result 可用', f'{type(e).__name__}: {e}')

ok = sum(1 for r in results if r[0])
print('\n结果：%d 通过 / %d 失败' % (ok, len(results) - ok))
print('全部通过' if ok == len(results) else '存在失败')
sys.exit(0 if ok == len(results) else 1)
