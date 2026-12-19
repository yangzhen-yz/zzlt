# -*- coding: utf-8 -*-
"""loop_stall_watch.py - 事件循环停顿观测（2026-12-14 加，12-15 增强 · 只观测，不改任何行为）

一句话：每 0.5s 醒一次，量「本该 0.5s 回来、实际晚了多久」，超过阈值就在日志里点名
**停顿多久 + 当时调度线程正在跑哪个定时 job + 当时在途的 HTTP 请求**；同时另起一个
0.25s 心跳的守护线程，一旦发现事件循环线程超过阈值没心跳，就采样它的 Python 调用栈
（`sys._current_frames()`）打一行 `[循环停顿诊断]`，直接指出堵在哪一行。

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

## 12-15 观测结果与增强

12-15 盘中当天出现 24 次 >1s 停顿、最长 11.1s，其中 2 次把自愈探活打成 timeout
（09:25:19 5.0s、10:26:28 6.8s，均 1/3）。旧日志只能写「当时定时 job: 无」，定不了因。
12-15 实测定位到事件循环里的同步重计算：`hot-stocks-scan` 响应组装逐票调
`calc_buy_sell_points()` → `exec_rates()`（600s 缓存，冷 0.64s）与
`get_vol_close_map()`（全市场日K 600s 缓存，冷 4.0s / 热 0.8s），这两处已改为
to_thread + SWR。本模块同步增强观测，便于验证与捕捉残余停顿：
  · `note_request_start/end` 由 HTTP 中间件登记在途请求（跳过 /api/health 自身），
    停顿日志附「在途请求: /api/...（已 3.2s）」；
  · 守护线程采样事件循环线程的调用栈，打一行 `[循环停顿诊断] 循环线程栈: ...`，
    同一次停顿只打一次（恢复心跳后复位）。

## 口径与边界

- 观测的是**事件循环本身**：用 `await asyncio.sleep(TICK)` 的实际返回时间减去 TICK 得到漂移。
  循环被占死（CPU 密集、同步 IO、线程池饥饿）都会表现为漂移变大，与请求路径无关。
- 「当时在跑哪个定时 job」读 `core.scheduler.CURRENT_JOB`（调度线程在跑/派发 job 前写、跑完清空）；
  读不到就写「无」，**不编**。
- 只打日志：没有告警、没有重启标志、没有指标落库；开关关掉＝一个协程/线程都不建。
- 协程挂在 lifespan 里，`stop()` 只给自测用；任务被取消时安静退出，不抛。
"""
import asyncio
import os
import sys
import threading
import time
from datetime import datetime
from typing import Dict, Optional

from services.support.quiet import swallow as _quiet_swallow

_task: Optional[asyncio.Task] = None
_lock = threading.Lock()

# 在途 HTTP 请求登记：{token: (path, started_perf)}；只在内存，不落库
_INFLIGHT: Dict[int, tuple] = {}
_INFLIGHT_LOCK = threading.Lock()

# 心跳与栈采样（守护线程读，事件循环线程写）
_LAST_BEAT: Dict[str, float] = {'ts': 0.0}
_STACK_LOGGED: Dict[str, bool] = {'on': False}
_STOP_PROBE = threading.Event()
_PROBE_THREAD: Dict[str, Optional[threading.Thread]] = {'t': None}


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


def note_request_start(token: int, path: str) -> None:
    """登记一个在途请求（中间件调用）。/api/health 不登记——它只是探活，不是嫌疑对象。"""
    try:
        p = str(path or '')
        if not p or p == '/api/health':
            return
        with _INFLIGHT_LOCK:
            _INFLIGHT[int(token)] = (p, time.perf_counter())
    except Exception:
        _quiet_swallow('services.ops.loop_stall_watch', 'note_request_start')


def note_request_end(token: int) -> None:
    """请求结束/异常时注销；重复调用安全。"""
    try:
        with _INFLIGHT_LOCK:
            _INFLIGHT.pop(int(token), None)
    except Exception:
        _quiet_swallow('services.ops.loop_stall_watch', 'note_request_end')


def inflight_snapshot(limit: int = 4) -> str:
    """在途请求摘要，按已耗时降序：'/api/x（已 3.2s）, /api/y（已 1.1s）'；没有就空串。"""
    try:
        now = time.perf_counter()
        with _INFLIGHT_LOCK:
            items = [(p, now - t0) for p, t0 in _INFLIGHT.values()]
        if not items:
            return ''
        items.sort(key=lambda x: x[1], reverse=True)
        return ', '.join(f'{p}（已 {dt:.1f}s）' for p, dt in items[:max(1, int(limit))])
    except Exception:
        return ''


def format_stack(frame, limit: int = 8) -> str:
    """把阻塞线程当前栈帧格式化成 '文件:行 函数 ← 调用者...'（内层在前，限 limit 层）。"""
    try:
        parts = []
        f = frame
        while f is not None and len(parts) < max(1, int(limit)):
            code = f.f_code
            parts.append(f'{os.path.basename(code.co_filename)}:{f.f_lineno} {code.co_name}')
            f = f.f_back
        return ' ← '.join(parts)
    except Exception:
        return ''


def stall_report(drift: float, threshold: float, job: str = '', inflight: str = '') -> Optional[str]:
    """纯函数：漂移不到阈值返回 None；到了就返回一行日志（自测直接打这里）。"""
    try:
        d = float(drift)
    except (TypeError, ValueError):
        return None
    if d < float(threshold):
        return None
    line = (f'[循环停顿 {datetime.now():%H:%M:%S}] 事件循环停顿 {d:.1f}s'
            f'（阈值 {float(threshold):.1f}s）｜当时定时 job: {job or "无"}')
    if inflight:
        line += f'｜在途请求: {inflight}'
    return line


def _stack_probe(loop_ident: int, threshold: float) -> None:
    """守护线程：事件循环线程超过阈值没心跳时采样它的调用栈（同一次停顿只打一行）。"""
    while not _STOP_PROBE.wait(0.25):
        try:
            last = _LAST_BEAT['ts']
            if last <= 0 or time.perf_counter() - last <= threshold:
                continue
            if _STACK_LOGGED['on']:
                continue
            _STACK_LOGGED['on'] = True
            frame = sys._current_frames().get(loop_ident)
            stack = format_stack(frame) if frame is not None else ''
            inflight = inflight_snapshot()
            print(f'[循环停顿诊断 {datetime.now():%H:%M:%S}] 循环线程栈: {stack or "取不到"}'
                  f'｜在途请求: {inflight or "无"}', flush=True)
        except Exception:
            _quiet_swallow('services.ops.loop_stall_watch', '_stack_probe')


async def _watch() -> None:
    from app.config import LOOP_STALL_THRESHOLD_SEC, LOOP_STALL_TICK_SEC
    tick = max(0.05, float(LOOP_STALL_TICK_SEC))
    threshold = float(LOOP_STALL_THRESHOLD_SEC)
    while True:
        t0 = time.perf_counter()
        await asyncio.sleep(tick)
        drift = (time.perf_counter() - t0) - tick
        _LAST_BEAT['ts'] = time.perf_counter()
        if drift < threshold:
            _STACK_LOGGED['on'] = False
        try:
            if drift >= threshold:
                line = stall_report(drift, threshold, current_job(), inflight_snapshot())
                if line:
                    print(line, flush=True)
        except Exception as _e:      # 观测自己坏了也不能影响主循环
            print(f'[循环停顿] 记录失败: {type(_e).__name__}: {_e}')


def start() -> bool:
    """在 lifespan 里起观测协程与栈采样守护线程。幂等：已经在跑就返回 False。"""
    global _task
    if not enabled():
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    from app.config import LOOP_STALL_THRESHOLD_SEC, LOOP_STALL_TICK_SEC
    with _lock:
        if _task is not None and not _task.done():
            return False
        _task = loop.create_task(_watch())
        _STOP_PROBE.clear()
        _LAST_BEAT['ts'] = time.perf_counter()
        _STACK_LOGGED['on'] = False
        # 心跳间隔 = sleep(tick) + drift；只有 drift >= threshold（即间隔 >= tick+threshold）
        # 才算一次停顿，栈采样阈值与停顿日志对齐，避免 1.0~1.5s 的轻微抖动只打诊断不打停顿。
        _PROBE_THREAD['t'] = threading.Thread(
            target=_stack_probe,
            args=(threading.get_ident(), float(LOOP_STALL_THRESHOLD_SEC) + float(LOOP_STALL_TICK_SEC)),
            daemon=True, name='loop-stall-stack-probe')
        _PROBE_THREAD['t'].start()
    print(f'[循环停顿] 事件循环停顿观测已启动（每 {LOOP_STALL_TICK_SEC_TXT()}s 一跳，'
          f'超过 {LOOP_STALL_THRESHOLD_TXT()}s 记一行 + 采样循环线程栈；只观测，不改任何超时阈值）')
    return True


def LOOP_STALL_TICK_SEC_TXT() -> str:
    from app.config import LOOP_STALL_TICK_SEC
    return f'{float(LOOP_STALL_TICK_SEC):g}'


def LOOP_STALL_THRESHOLD_TXT() -> str:
    from app.config import LOOP_STALL_THRESHOLD_SEC
    return f'{float(LOOP_STALL_THRESHOLD_SEC):g}'


def stop() -> None:
    """自测用：取消观测协程并停掉栈采样线程。"""
    global _task
    with _lock:
        if _task is not None and not _task.done():
            _task.cancel()
        _task = None
        _STOP_PROBE.set()
        _PROBE_THREAD['t'] = None
        _LAST_BEAT['ts'] = 0.0
        _STACK_LOGGED['on'] = False
