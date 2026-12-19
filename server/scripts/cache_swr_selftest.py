# -*- coding: utf-8 -*-
"""cache_swr_selftest.py - 波动率/复盘胜率缓存 SWR 守卫（2026-12-15）

背景：这两份 600s 缓存的过期重算都在调用线程里同步查 SQLite（实测 0.64s / 0.8~4.0s），
被扫描响应逐票调用时直接把事件循环堵住。修法：过期但已有旧值 → 先返旧值 + 后台
单飞刷新；只有从未加载过（或窗口变化）才同步读一次。

守的不变量：
  ① 过期有旧值时立即返回旧值，不阻塞调用方；
  ② 后台刷新单飞（并发调用只起一次）；
  ③ 刷新成功后缓存替换为新值；
  ④ 刷新失败/空结果保留旧值（不许把已有实测数抹掉）；
  ⑤ 缓存新鲜时不触发任何刷新；
  ⑥ 窗口变化（波动率）同步重载，不拿错窗口的旧值。
"""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.data import kline_history as K                # noqa: E402
from services.pick import recommend as R                    # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}")


def _wait_until(pred, timeout=3.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


print('[1] 波动率全市场缓存：过期先返旧值 + 后台单飞刷新')
_old_cache = dict(K._VOL_MAP_CACHE)
_old_load = K._load_vol_map
_old_flag = dict(K._VOL_REFRESHING)
gate = threading.Event()
calls = {'n': 0}
OLD = {'600223': [1.0, 2.0]}
NEW = {'600223': [1.0, 2.0, 3.0]}


def _fake_load(n):
    calls['n'] += 1
    gate.wait(3.0)
    return NEW


try:
    from app.config import BUY_RANGE_VOL_BARS
    n = int(BUY_RANGE_VOL_BARS) + 1
    K._load_vol_map = _fake_load
    K._VOL_MAP_CACHE.update({'ts': 0.0, 'bars': n, 'map': OLD})
    K._VOL_REFRESHING['on'] = False
    t0 = time.perf_counter()
    got = K.get_vol_close_map()
    dt = time.perf_counter() - t0
    ck(got == OLD and dt < 0.2, f'过期调用立即返回旧值（{dt:.3f}s）')
    ck(calls['n'] == 1, f'后台刷新启动一次（calls={calls["n"]}）')
    got2 = K.get_vol_close_map()
    ck(got2 == OLD and calls['n'] == 1, '刷新中再次调用仍返回旧值且不重复起线程（单飞）')
    gate.set()
    ck(_wait_until(lambda: K._VOL_MAP_CACHE['map'] == NEW), '刷新完成后缓存替换为新值')
    ck(K._VOL_REFRESHING['on'] is False, '刷新结束后单飞标记复位')
    ck(K.get_vol_close_map() == NEW, '新鲜缓存直接命中新值')

    print('[2] 波动率：窗口变化必须同步重载，不拿错窗口旧值')
    calls['n'] = 0
    gate.set()
    K._VOL_MAP_CACHE.update({'ts': time.time(), 'bars': 999, 'map': OLD})
    K._VOL_REFRESHING['on'] = False
    got3 = K.get_vol_close_map()
    ck(got3 == NEW and calls['n'] == 1, f'窗口不一致走同步加载（calls={calls["n"]}）')
finally:
    gate.set()
    K._load_vol_map = _old_load
    K._VOL_MAP_CACHE.clear(); K._VOL_MAP_CACHE.update(_old_cache)
    K._VOL_REFRESHING.clear(); K._VOL_REFRESHING.update(_old_flag)

print('[3] 复盘胜率缓存：过期先返旧值 + 后台单飞刷新 + 失败保留旧值')
_old_rc = dict(R._RATES_CACHE)
_old_rf = dict(R._RATES_REFRESHING)
_old_fetch = R._fetch_exec_rates
gate2 = threading.Event()
calls2 = {'n': 0}
OLD_R = {'dixiWin': 50.0, 'chaseWin': 40.0}
NEW_R = {'dixiWin': 66.2, 'chaseWin': 45.5}


def _fake_fetch():
    calls2['n'] += 1
    gate2.wait(3.0)
    return NEW_R


try:
    R._fetch_exec_rates = _fake_fetch
    R._RATES_CACHE.update({'ts': 0.0, 'rates': dict(OLD_R)})
    R._RATES_REFRESHING['on'] = False
    t0 = time.perf_counter()
    got = R.exec_rates()
    dt = time.perf_counter() - t0
    ck(got == OLD_R and dt < 0.2, f'过期调用立即返回旧值（{dt:.3f}s）')
    ck(calls2['n'] == 1, f'后台刷新启动一次（calls={calls2["n"]}）')
    ck(R.exec_rates() == OLD_R and calls2['n'] == 1, '刷新中再次调用不重复起线程')
    gate2.set()
    ck(_wait_until(lambda: R._RATES_CACHE['rates'] == NEW_R), '刷新完成后缓存替换为新值')
    ck(R._RATES_REFRESHING['on'] is False, '单飞标记复位')

    print('[4] 胜率刷新失败/空结果：保留旧值，不抹成空')
    gate2.clear()
    calls2['n'] = 0
    R._fetch_exec_rates = lambda: {}
    R._RATES_CACHE.update({'ts': 0.0, 'rates': dict(NEW_R)})
    R._RATES_REFRESHING['on'] = False
    got = R.exec_rates()
    ck(got == NEW_R, '先返回旧值')
    ck(_wait_until(lambda: R._RATES_REFRESHING['on'] is False), '后台刷新结束')
    ck(R._RATES_CACHE['rates'] == NEW_R, '空结果不覆盖旧值')

    print('[5] 缓存新鲜时不触发刷新')
    calls2['n'] = 0
    gate2.set()
    R._RATES_CACHE.update({'ts': time.time() + 9999, 'rates': dict(NEW_R)})
    ck(R.exec_rates() == NEW_R and calls2['n'] == 0, '新鲜缓存零刷新')
finally:
    gate2.set()
    R._fetch_exec_rates = _old_fetch
    R._RATES_CACHE.clear(); R._RATES_CACHE.update(_old_rc)
    R._RATES_REFRESHING.clear(); R._RATES_REFRESHING.update(_old_rf)

print(f'\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败')
if FAIL:
    for m in FAIL:
        print(f'  [XX] {m}')
    sys.exit(1)
print('全部通过')
