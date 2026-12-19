# -*- coding: utf-8 -*-
"""scan_buy_points_offload_selftest.py - 扫描响应组装挪出事件循环守卫（2026-12-15）

背景：12-15 盘中 24 次事件循环停顿（最长 11.1s），2 次把自愈探活打成 timeout。
定位到 scan.py 响应组装在 async handler 里逐票同步调 calc_buy_sell_points()，
它会触发 exec_rates()（复盘表 600s 缓存，冷 0.64s）与 get_vol_close_map()
（全市场日K 600s 缓存，冷 4.0s / 热 0.8s）。修法：整段挪进 asyncio.to_thread，
入口预热两份缓存；两份缓存自身改 SWR。

守的不变量：
  ① 响应组装整体通过 asyncio.to_thread(_build_scan_response) 执行；
  ② _build_scan_response 内先预热 exec_rates / get_vol_close_map；
  ③ 行为等价：同一输入在子线程里算出的 buySellPoints 与直接调用完全一致；
  ④ 源码不再把 response 列表推导直接放在 async handler 主体里。
"""
import asyncio
import os
import sys
import threading
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.pick import recommend as R                    # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}")


scan_path = os.path.join(os.path.dirname(__file__), '..', 'app', 'api', 'routers', 'scan.py')
_src = open(scan_path, encoding='utf-8').read()

print('[1] 源码接线：响应组装进 to_thread + 入口预热两份缓存')
ck('def _build_scan_response():' in _src, '抽出 _build_scan_response()')
ck('response = await asyncio.to_thread(_build_scan_response)' in _src,
   '响应组装通过 asyncio.to_thread 执行')
_seg = _src.split('def _build_scan_response():', 1)[1].split('response = await asyncio.to_thread', 1)[0]
ck('_recommend_svc.exec_rates()' in _seg, '入口预热 exec_rates()')
ck('get_vol_close_map()' in _seg, '入口预热 get_vol_close_map()')
ck("'buySellPoints': _recommend_svc.calc_buy_sell_points(" in _seg,
   'buySellPoints 在 _build_scan_response 内部计算')
before = _src.split('def _build_scan_response():', 1)[0]
ck("'buySellPoints': _recommend_svc.calc_buy_sell_points(" not in before,
   'handler 主体不再直接逐票算买卖点')

print('[2] 行为等价：子线程内调用与直接调用结果一致')
R._RATES_CACHE.update({'ts': time.time() + 9999, 'rates': {'dixiWin': 50.0, 'chaseWin': 40.0}})
sample = {'symbol': 'sh600223', 'name': '福瑞达', 'priceRaw': 11.13, 'price': 11.13,
          'changePercent': 9.98, 'amplitude': 5.0, 'volumeRatio': 1.87}
kw = dict(score_result={'total': 70, 'label': 'B', 'base_scores': {'position': 80}})
direct = R.calc_buy_sell_points(sample, **kw)
box = {}


def _in_thread():
    box['v'] = R.calc_buy_sell_points(sample, **kw)


t = threading.Thread(target=_in_thread)
t.start(); t.join(5)
ck(not t.is_alive() and box.get('v') == direct, '子线程结果与直接调用逐键相等')

print('[3] 不堵事件循环：子线程里做重活时主循环 tick 照常')
_tick = {'n': 0, 'max_gap': 0.0}


async def _main():
    stop = asyncio.Event()

    async def _ticker():
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.02)
            now = time.perf_counter()
            _tick['max_gap'] = max(_tick['max_gap'], now - last)
            _tick['n'] += 1
            last = now

    def _slow():
        time.sleep(0.3)
        return 1

    tk = asyncio.create_task(_ticker())
    await asyncio.to_thread(_slow)
    stop.set()
    await tk


asyncio.run(_main())
ck(_tick['n'] >= 5 and _tick['max_gap'] < 0.15,
   f'to_thread 睡 0.3s 期间主循环 tick 正常（{_tick["n"]} 次，最大间隔 {_tick["max_gap"]:.3f}s）')

print(f'\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败')
if FAIL:
    for m in FAIL:
        print(f'  [XX] {m}')
    sys.exit(1)
print('全部通过')
