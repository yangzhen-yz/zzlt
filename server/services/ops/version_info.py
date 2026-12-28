# -*- coding: utf-8 -*-
r"""version_info.py - 进程 / 代码 / 数据库版本快照（2026-12-25）

为什么要有它
------------
"线上跑的是哪一版"这件事在本仓反复说不清过，而且出过事故：

  · 2026-11-05：模拟盘卖出去重修复 21:41 提交、21:47 已由看护加载上线，
    21:54~21:58 另一路会话把工作树切回 main 做 routes 拆分 —— 磁盘上的
    `trade_sim.py` 直接换版，**线上跑的内存与磁盘从此不是同一套代码**，
    而 git 里查不出来（提交在分支上，工作树被换掉了）；
  · 12-25 排 T+1 违规成交：第一步就得先确认"线上那个进程是什么时候起的、
    比那次提交早还是晚"，靠人工比对日志里的时间戳。

把它变成**进程自己报**：`/api/health` 直接给出 commit / 分支 / dirty /
启动时间 / PID / 数据库路径与 user_version。查一次接口就知道线上是哪一版，
不用再推理 —— 这正好是外部评审提的"后端健康检查中展示版本号/提交号/数据库版本"，
本仓的痛点比它描述的更具体，所以落成这个形状。

边界（如实）
------------
  · **git 拿不到就报 null，接口照常 200**：看护每 30s 探活一次，探活失败会被
    判成"进程死了"从而触发重启 —— 版本信息绝不能因为缺 git 而拖垮探活；
  · **只在进程启动时算一次**，绝不每请求调 git（一次 `git rev-parse` 在 Windows 上
    几百毫秒，30s 一次乘以几十个客户端就是纯浪费）；
  · **dirty=True 意味着"磁盘上的代码与 HEAD 不一致"** —— 11-05 那次事故正是这个
    形态，所以这个字段不是装饰品；
  · 进程启动时刻取本模块被首次导入的时刻。它由 `app/api/routers/system.py` 在
    应用导入期引入，与 uvicorn worker 实际启动同一时刻（差几十毫秒），
    **不是** OS 级的进程创建时间（Windows 上取它要 ctypes 调 Win32，不值当）。

git 从哪来
----------
看护是 SYSTEM 计划任务拉起的，继承的是**机器级 PATH**（本机实测 PATH 里已含
git 的 cmd 目录，即便 Git 不在默认安装位置），所以 `shutil.which('git')` 就能找到；
找不到就老实报 null。**不写死本机绝对路径** —— 换机、换账号会失效，
而路径进代码进提交是本仓明令禁止的。
"""
from __future__ import annotations

import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime
from typing import Dict, Optional, Tuple

# 本文件在 server/services/ops/ 下 → server 根要往上三层，仓库根再上一层
SERVER_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REPO_ROOT = os.path.dirname(SERVER_DIR)

_PID = os.getpid()
_MODULE_LOADED_AT = time.time()

_lock = threading.Lock()
_collected = False
_collecting = False

# 进程级快照：模块导入时起一份，之后只读
_STATE: Dict[str, object] = {
    'ready': False,
    'pid': _PID,
    'startedAt': datetime.fromtimestamp(_MODULE_LOADED_AT).strftime('%Y-%m-%d %H:%M:%S'),
    'python': platform.python_version(),
    'pythonExecutable': sys.executable,
    'platform': f'{platform.system()} {platform.release()}',
    'git': None,
    'db': None,
    'klineDb': None,
    'collectError': '',
}


def _git_exe() -> Optional[str]:
    """找 git（不写死本机绝对路径）。找不到返回 None —— 调用方据此报 null。"""
    for name in ('git', 'git.exe', 'git.cmd'):
        try:
            found = shutil.which(name)
        except Exception:
            found = None
        if found:
            return found
    return None


def _git(*args: str, timeout: float = 5.0) -> Optional[str]:
    """跑一条 git 命令；失败一律返回 None（**绝不抛**，探活不能被它带崩）。"""
    exe = _git_exe()
    if not exe:
        return None
    try:
        # '-c safe.directory=*'：git >= 2.35.2 对「仓库属主 != 当前用户」的目录直接
        # 拒绝（fatal: detected dubious ownership）。后端是 SYSTEM 计划任务拉起的、仓库属主是
        # 管理员，而 safe.directory=* 那条配在**管理员用户**的全局配置里，SYSTEM 读的是
        # systemprofile 下自己的全局配置、读不到 -> 一律拒绝（12-25 实测：会话里同一条命令
        # 成功、服务里失败，差别只有身份）。这个 -c 只作用于本次子进程调用，**不写任何全局
        # 配置**，而这三条命令（rev-parse / status / show）全是只读。
        r = subprocess.run([exe, '-c', 'safe.directory=*', '-C', REPO_ROOT, *args],
                           capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    out = (r.stdout or '').strip()
    return out or None


def _collect_git() -> Dict[str, object]:
    """取代码版本。git 不可用时 available=False，其余字段为 null。"""
    if not _git_exe():
        return {'available': False, 'commit': None, 'commitShort': None, 'branch': None,
                'dirty': None, 'dirtyFiles': None, 'commitTime': None,
                'reason': 'git 不在 PATH 上（看护进程继承机器级 PATH，可能没有 git）'}
    commit = _git('rev-parse', 'HEAD')
    branch = _git('rev-parse', '--abbrev-ref', 'HEAD')
    dirty_raw = _git('status', '--porcelain')
    commit_time = _git('show', '-s', '--format=%cI', 'HEAD')
    dirty = None if dirty_raw is None else bool(dirty_raw.strip())
    return {
        'available': bool(commit),
        'commit': commit,
        'commitShort': (commit or '')[:8] or None,
        'branch': branch,
        'dirty': dirty,
        'dirtyFiles': (len(dirty_raw.splitlines()) if dirty_raw is not None else None),
        'commitTime': commit_time,
        'reason': '' if commit else 'git 仓库不可读（不是仓库 / 权限不足 / HEAD 不存在）',
    }


def _db_info(path: Optional[str]) -> Optional[Dict[str, object]]:
    """一个 SQLite 库的路径 / 体积 / 修改时间 / `PRAGMA user_version`（= schema 版本）。

    只读打开（mode=ro），拿不到就报 error 字段，**不抛**。
    user_version 之前全仓没人写过（grep 0 命中），这里只是**读出来报上去**，
    不去改它 —— 改 schema 版本号是另一次有独立判据的改动。
    """
    if not path:
        return {'path': None, 'exists': False, 'error': '未取到库路径'}
    abspath = os.path.abspath(path)
    out: Dict[str, object] = {'path': abspath, 'exists': os.path.exists(abspath),
                              'sizeBytes': None, 'mtime': None, 'userVersion': None}
    try:
        st = os.stat(abspath)
        out['sizeBytes'] = int(st.st_size)
        out['mtime'] = datetime.fromtimestamp(st.st_mtime).strftime('%Y-%m-%d %H:%M:%S')
    except Exception as e:
        out['error'] = f'{type(e).__name__}: {e}'
        return out
    # URI 里必须用正斜杠（Windows 的反斜杠会被当成转义）
    uri = 'file:' + abspath.replace('\\', '/') + '?mode=ro'
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            out['userVersion'] = int(conn.execute('PRAGMA user_version').fetchone()[0])
        finally:
            conn.close()
    except Exception as e:
        out['error'] = f'{type(e).__name__}: {e}'
    return out


def _collect() -> Dict[str, object]:
    """真正去把版本信息采一遍（同步，只在启动时跑一次）。"""
    data: Dict[str, object] = {'git': _collect_git()}
    try:
        from db.dal_state import SQLITE_DB_PATH
        data['db'] = _db_info(SQLITE_DB_PATH)
    except Exception as e:
        data['db'] = {'path': None, 'exists': False, 'error': f'{type(e).__name__}: {e}'}
    try:
        from app.config import KLINE_HISTORY_DB_PATH
        data['klineDb'] = _db_info(KLINE_HISTORY_DB_PATH)
    except Exception as e:
        data['klineDb'] = {'path': None, 'exists': False, 'error': f'{type(e).__name__}: {e}'}
    return data


def _collect_worker() -> None:
    global _collected
    try:
        data = _collect()
        err = ''
    except Exception as e:
        data = {}
        err = f'{type(e).__name__}: {e}'
    with _lock:
        _STATE.update(data)
        _STATE['collectError'] = err
        _STATE['ready'] = True
        _collected = True


def _start_background_collect() -> None:
    """后台线程采集一次。

    为什么放后台：`/api/health` 是看护每 30s 打一次的探活接口，
    `git rev-parse` + `git status --porcelain` 在 Windows 上是几百毫秒量级，
    放到请求路径里等于每次探活都白付一次。放后台则探活永远是纯内存。
    """
    global _collecting
    with _lock:
        if _collected or _collecting:
            return
        _collecting = True
    th = threading.Thread(target=_collect_worker, name='version-info-collect', daemon=True)
    th.start()


def refresh() -> Dict[str, object]:
    """同步重采一次并返回快照（运维/自测用；线上不需要主动调）。"""
    global _collected
    try:
        data = _collect()
        err = ''
    except Exception as e:
        data = {}
        err = f'{type(e).__name__}: {e}'
    with _lock:
        _STATE.update(data)
        _STATE['collectError'] = err
        _STATE['ready'] = True
        _collected = True
    return get()


def get() -> Dict[str, object]:
    """版本快照（进程内只算一次）。**纯内存**，不做任何 IO。"""
    with _lock:
        snap = dict(_STATE)
    snap['uptimeSec'] = int(time.time() - _MODULE_LOADED_AT)
    return snap


# 模块导入即启动后台采集：应用导入期就把这件事做掉，探活第一次来就已经是 ready。
_start_background_collect()
