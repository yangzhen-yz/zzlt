# -*- coding: utf-8 -*-
"""quiet.py - 被吞异常的限流记录器（2026-12-14）

一句话：在 `except` 块里调 `swallow('模块', '函数')`，把刚被吞掉的异常**限流**记一行，
让"静默失败"变成"看得见的失败"，同时绝不让日志刷屏、绝不改变任何行为。

## 为什么需要

本仓规范明写"禁止 bare `except` 静默吞异常，必须 `except Exception as _e` + print"，
但 12-14 扫出 **227 处 `except ...: pass`**（88 个文件）+ 3 处 bare `except:`。
最危险的是 `core/heavy_runner.py`(7) 与 `hot.py`(6)——重活隔离与缓存这两处出问题时不留痕迹，
只表现为"数据没更新"。

## 为什么不能直接 print

1. 大量站点在**逐票/逐项循环**里，直接 print 会把日志刷爆（日志已 21 万行）；
2. 多数是 `except <具体异常>: pass`，**必须保留原异常类型**，换成 `Exception` 会多捕不该捕的；
3. 3 处 bare `except:` 改成 `except Exception` 会让 `KeyboardInterrupt`/`SystemExit` 不再被吞——
   那是**行为变更**，不是加日志。

所以本模块的做法是：**只把 `pass` 换成 `swallow(...)` 调用，`except` 那一行一个字都不改**
（异常类型、是否 bare、是否 `as` 全部原样），异常对象用 `sys.exc_info()` 现取，
调用点不引入任何变量名（不会和已有 `_e` 撞名）。行为逐字节不变，只是多了一行限流日志。

## 限流口径

同一 `模块:函数` 每 60s 最多记 3 条，超出的只累加计数；窗口滚动时先补一条
"本窗口另有 N 条同类已折叠"，再开新窗口。记录器自己坏了一律静默（绝不因记日志抛异常）。
"""
import sys
import threading
import time
from typing import Dict, List

_WINDOW_SEC = 60.0
_MAX_PER_WINDOW = 3

_lock = threading.Lock()
_state: Dict[str, List[float]] = {}   # key -> [窗口起点, 已记条数, 已折叠条数]


def _emit(key: str, err, folded: int = 0) -> None:
    try:
        if folded:
            print(f'[静默异常] {key} 本窗口另有 {folded} 条同类已折叠')
            return
        if err is None:
            print(f'[静默异常] {key} 捕获到异常（对象不可取）')
            return
        msg = str(err)
        if len(msg) > 200:
            msg = msg[:200] + '…'
        print(f'[静默异常] {key} {type(err).__name__}: {msg}')
    except Exception:
        pass


def swallow(module: str, op: str = '') -> None:
    """在 `except` 块里调用：限流记录刚被吞掉的异常。**不改行为、绝不抛。**"""
    try:
        err = sys.exc_info()[1]
        key = f'{module}:{op}' if op else str(module)
        now = time.time()
        folded = 0
        with _lock:
            st = _state.get(key)
            if st is None or now - st[0] >= _WINDOW_SEC:
                if st is not None and st[2] > 0:
                    folded = int(st[2])
                st = [now, 0, 0]
                _state[key] = st
            if folded:
                st[1] = 0
                st[2] = 0
                st[0] = now
            if st[1] >= _MAX_PER_WINDOW:
                st[2] += 1
                return
            st[1] += 1
        if folded:
            _emit(key, None, folded)
        _emit(key, err)
    except Exception:
        pass


def reset() -> None:
    """自测用：清空限流状态。"""
    with _lock:
        _state.clear()
