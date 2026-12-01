# -*- coding: utf-8 -*-
"""行动台过期缓存 stale-while-revalidate 长期守卫（2026-12-01）。

锁住三件事：
1. 盘后缓存过期时首个请求**立即返回旧值**，不等冷构建；
2. 刷新后台单飞：刷新未结束时后续请求不重复派发；
3. 缓存仍新鲜时直接命中，完全不触发刷新。

零网络、零数据库写入：把 `build_action_desk` 的缓存塞成哨兵值，
并把后台刷新函数换成记录调用的桩。
"""
import asyncio
import os
import sys
import time

SERVER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SERVER)

import services.ops.action_desk as A  # noqa: E402

checks = []


def ck(desc, ok, detail=''):
    checks.append((bool(ok), desc, detail))


async def main():
    original_refresh = A._refresh_stale
    A._DESK_CACHE.clear()
    A._REFRESH_TASKS.clear()
    calls = []

    async def fake_refresh(cache_key, user_id, phase):
        calls.append((cache_key, user_id, phase))

    A._refresh_stale = fake_refresh
    try:
        stale = {'sentinel': 'stale'}
        fresh = {'sentinel': 'fresh'}
        key = '7:post'
        A._DESK_CACHE[key] = {'ts': time.time() - 1000,
                              'data': stale, 'refreshing': False}

        t0 = time.perf_counter()
        got = await A.build_action_desk(user_id=7, phase_override='post')
        elapsed = time.perf_counter() - t0
        ck('过期缓存立即返回旧值', got is stale, str(got))
        ck('首个请求不等冷构建(<0.3s)', elapsed < 0.3, f'{elapsed:.3f}s')
        ck('刷新标记已置位', A._DESK_CACHE[key]['refreshing'] is True)
        await asyncio.sleep(0)  # 让后台桩跑起来
        ck('后台刷新派发一次', len(calls) == 1, str(calls))
        ck('派发参数带 key/user/phase', calls[0] == (key, 7, 'post'), str(calls))

        got2 = await A.build_action_desk(user_id=7, phase_override='post')
        await asyncio.sleep(0)
        ck('刷新中后续请求仍拿旧值', got2 is stale)
        ck('单飞：不重复派发刷新', len(calls) == 1, str(calls))

        A._DESK_CACHE[key]['refreshing'] = False  # 模拟刷新结束
        await A.build_action_desk(user_id=7, phase_override='post')
        await asyncio.sleep(0)
        ck('标记清除后可再刷新', len(calls) == 2, str(calls))

        A._DESK_CACHE[key] = {'ts': time.time(), 'data': fresh, 'refreshing': False}
        got3 = await A.build_action_desk(user_id=7, phase_override='post')
        await asyncio.sleep(0)
        ck('新鲜缓存直接命中', got3 is fresh)
        ck('新鲜缓存不触发后台刷新', len(calls) == 2, str(calls))
    finally:
        A._refresh_stale = original_refresh
        A._DESK_CACHE.clear()
        A._REFRESH_TASKS.clear()


asyncio.run(main())
failed = [c for c in checks if not c[0]]
for ok, desc, detail in checks:
    print(f'{"PASS" if ok else "FAIL"}  {desc}{"  " + detail if (detail and not ok) else ""}')
print(f'\nPASS {len(checks) - len(failed)}/{len(checks)}')
sys.exit(1 if failed else 0)
