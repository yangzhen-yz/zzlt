# -*- coding: utf-8 -*-
"""loop_stall_watch.py - 事件循环停顿观测（2026-12-14，稳定性 P0 · 只观测，不改任何行为）

一句话：每 0.5s 醒一次，量「本该 0.5s 回来、实际晚了多久」，超过阈值就在日志里点名
**停顿多久 + 当时调度线程正在跑哪个定时 job**。

## 为什么需要它（12-14 实测，不是猜的）

`/api/health` 是**纯内存返回**（`app/api/routers/system.py`），配置注释也写明
「健康接口不查库，超 5 秒说明循环被占死」。但当天 HTTP 自愈探活**超时 4 次**：

| 时刻 | 阻塞时长 | 之后 |
|---|---|---|
| 10:25:24（盘中） | 5.975s | ~30s 后恢复 |
| 10:35:39（盘中） | 11.63s | ~30s 后恢复 |
| 16:06:20 | 9.197s | ~30s 后恢复 |
| 16:23:58 | 7.515s | ~30s 后恢复 |

**4/4 都紧跟在每分钟的「接口用量落库」之后 0~2 秒**（`core/scheduler.py` → `api_usage.flush()`
→ `save_api_usage_daily`）。相关性极强，但**因果没证实**：调度跑在 daemon 线程
（`app/main.py`），不该占死事件循环；中间件 `_reload_config` 只做一次 `getmtime`，也排除了。

风险在于自愈规则是**连续 3 次失败（≈90s）就写重启标志**，现在每次只到 1/3 ——
等于离「盘中误重启」只差一次抖动。所以这一步**只加观测、不动任何超时阈值**：
先让停顿自己把"当时在跑谁"写进日志，再决定怎么修。

## 口径与边界

- 观测的是**事件循环本身**：用 `await asyncio.sleep(TICK)` 的实际返回时间减去 TICK 得到漂移。
  循环被占死（CPU 密集、同步 IO、线程池饥饿）都会表现为漂移变大，与请求路径无关。
- 「当时在跑哪个定时 job」读 `core.scheduler.CURRENT_JOB`（调度线程在跑/派发 job 前写、跑完清空）；
  读不到就写「无」，**不编**。
- 只打日志：没有告警、没有重启标志、没有指标落库；开关关掉＝一个协程都不建。
- 协程挂在 lifespan 里，`stop()` 只给自测用；任务被取消时安静退出，不抛。
"""
import asyncio
import threading
import time
from datetime import datetime
from typing import Optional

_task: Optional[asyncio.Task] = None
_lock = threading.Lock()


def enabled() -> bool:
    from app.config import LOOP_STALL_WATCH_ENABLED
    return bool(LOOP_STALL_WATCH_ENABLED)


def current_job() -> str:
    """当前调度线程在跑的定时 job 名（取不到就是空串，不编）。"""
    try:
        from core import scheduler
        name = (scheduler.CURRENT_JOB or {}).get('name') or ''
        since = float((scheduler.CURRENT_JOB or {}).get('since') or 0.0)
    except Exception:
        return ''
    if not name:
        return ''
    if since > 0:
        return f'{name}（已跑 {time.perf_counter() - since:.1f}s）'
    return name


def stall_report(drift: float, threshold: float, job: str = '') -> Optional[str]:
    """纯函数：漂移不到阈值返回 None；到了就返回一行日志（自测直接打这里）。"""
    try:
        d = float(drift)
    except (TypeError, ValueError):
        return None
    if d < float(threshold):
        return None
    return (f'[循环停顿 {datetime.now():%H:%M:%S}] 事件循环停顿 {d:.1f}s'
            f'（阈值 {float(threshold):.1f}s）｜当时定时 job: {job or "无"}')


async def _watch() -> None:
    from app.config import LOOP_STALL_THRESHOLD_SEC, LOOP_STALL_TICK_SEC
    tick = max(0.05, float(LOOP_STALL_TICK_SEC))
    threshold = float(LOOP_STALL_THRESHOLD_SEC)
    while True:
        t0 = time.perf_counter()
        await asyncio.sleep(tick)
        drift = (time.perf_counter() - t0) - tick
        try:
            line = stall_report(drift, threshold, current_job())
            if line:
                print(line)
        except Exception as _e:      # 观测自己坏了也不能影响主循环
            print(f'[循环停顿] 记录失败: {type(_e).__name__}: {_e}')


def start() -> bool:
    """在 lifespan 里起观测协程。幂等：已经在跑就返回 False。"""
    global _task
    if not enabled():
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    with _lock:
        if _task is not None and not _task.done():
            return False
        _task = loop.create_task(_watch())
    print(f'[循环停顿] 事件循环停顿观测已启动（每 {LOOP_STALL_TICK_SEC_TXT()}s 一跳，'
          f'超过 {LOOP_STALL_THRESHOLD_TXT()}s 记一行；只观测，不改任何超时阈值）')
    return True


def LOOP_STALL_TICK_SEC_TXT() -> str:
    from app.config import LOOP_STALL_TICK_SEC
    return f'{float(LOOP_STALL_TICK_SEC):g}'


def LOOP_STALL_THRESHOLD_TXT() -> str:
    from app.config import LOOP_STALL_THRESHOLD_SEC
    return f'{float(LOOP_STALL_THRESHOLD_SEC):g}'


def stop() -> None:
    """自测用：取消观测协程。"""
    global _task
    with _lock:
        if _task is not None and not _task.done():
            _task.cancel()
        _task = None
