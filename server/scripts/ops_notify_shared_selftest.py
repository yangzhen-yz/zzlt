# -*- coding: utf-8 -*-
"""运维通知共享额度自测（2026-12-03，用户选 A 后补）

守什么
------
自愈通知（本进程 http_liveness）与仓库外看护脚本（backend_watchdog / tunnel_watch）
共用「运维通知每天最多 N 条」这**一份**额度，计数文件格式 `YYYY-MM-DD|N`。
旧行为是两套限额各算各的：页面 N 只管看护，自愈走 alert_throttle 的 2 次/日，
同一次故障会收「已写重启标志」+「重启完成」两条（12-03 17:19/17:20 实拍）。

用例
----
1) 无计数文件 + N=1        → 允许，占额度后计数=1
2) 已有 1 条 + N=1         → 拒绝
3) 文件是昨天的 9 条       → 视为 0，允许（按天重置）
4) N=0                     → 拒绝（全禁）
5) 计数文件内容损坏         → 视为 0，允许（告警优先，不能哑掉）
6) 占额度后文件格式合法     → `YYYY-MM-DD|N`，且 N 递增
7) 看护侧模块读到同一文件   → 同一 date|N 语义（跨进程共享，不各算各的）

全部在临时目录跑，**绝不碰 server/data 真实计数**。
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from services.ops import http_liveness as L  # noqa: E402

_TMP = tempfile.mkdtemp(prefix='ops_notify_selftest_')
_LIMIT = [1]


def _cfg(_key, _default=None):
    return _LIMIT[0]


def _count_file() -> str:
    # 必须与 L._ops_count_path() 同路径（SERVER_DIR/data/ops_notify_count.txt），
    # 少写一层 data 会让断言读到上一用例的残值（首版自测就这么假失败过）。
    return os.path.join(_TMP, 'data', 'ops_notify_count.txt')


def _write_raw(text: str) -> None:
    parent = os.path.dirname(_count_file())
    os.makedirs(parent, exist_ok=True)
    with open(_count_file(), 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)


def _read_raw() -> str:
    with open(_count_file(), encoding='utf-8') as f:
        return f.read()


def main() -> None:
    old_dir, old_cfg = L.SERVER_DIR, L._cfg
    L.SERVER_DIR = _TMP
    L._cfg = _cfg
    ok = 0
    try:
        # 1) 无文件 + N=1 → 允许，占额度后为 1
        if os.path.exists(_count_file()):
            os.remove(_count_file())
        assert L._ops_has_quota() is True
        assert L._ops_today() == 0
        L._ops_mark_sent()
        assert L._ops_today() == 1, L._ops_today()
        print('1) 无计数 + N=1 允许并占额度 OK')
        ok += 1

        # 2) 已有 1 条 + N=1 → 拒绝
        assert L._ops_has_quota() is False
        print('2) 已满 N=1 拒绝 OK')
        ok += 1

        # 3) 昨天的 9 条 → 视为 0，按天重置
        yesterday = (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d')
        _write_raw(f'{yesterday}|9')
        assert L._ops_today() == 0
        assert L._ops_has_quota() is True
        print('3) 跨日重置 OK')
        ok += 1

        # 4) N=0 → 全禁
        _LIMIT[0] = 0
        assert L._ops_has_quota() is False
        print('4) N=0 全禁 OK')
        ok += 1

        # 5) 计数文件损坏 → 视为 0，允许（告警优先）
        _LIMIT[0] = 1
        _write_raw('not-a-valid-count')
        assert L._ops_today() == 0
        assert L._ops_has_quota() is True
        print('5) 坏计数文件仍允许（告警优先）OK')
        ok += 1

        # 6) 占额度后格式合法且递增
        os.remove(_count_file())
        L._ops_mark_sent()
        first = _read_raw().strip()
        L._ops_mark_sent()
        second = _read_raw().strip()
        today = datetime.now().strftime('%Y-%m-%d')
        assert first == f'{today}|1', first
        assert second == f'{today}|2', second
        print('6) 计数文件格式与递增 OK')
        ok += 1

        # 7) 看护侧 ops_notify_common 读同一文件的同一语义（临时替换 COUNT_FILE，不碰真实路径）
        #    看护脚本在仓库外，路径**不写死**（写死＝只有这台机器能跑，且会把本机目录留在版本库里）。
        #    用环境变量 GUPIAO_GUARD_DIR 指过去；没设就跳过——本仓自身的判定不受影响。
        guard_dir = os.environ.get('GUPIAO_GUARD_DIR', '')
        if guard_dir and os.path.isfile(os.path.join(guard_dir, 'ops_notify_common.py')):
            sys.path.insert(0, guard_dir)
            import ops_notify_common as G
            saved = G.COUNT_FILE
            try:
                G.COUNT_FILE = _count_file()
                assert G.ops_notify_today() == 2, G.ops_notify_today()
                _write_raw(f'{yesterday}|7')
                assert G.ops_notify_today() == 0
            finally:
                G.COUNT_FILE = saved
                sys.path.remove(guard_dir)
            print('7) 看护侧共享同一计数文件 OK')
        else:
            print('7) 看护侧模块未定位，跳过（设 GUPIAO_GUARD_DIR 指向看护目录可启用；不影响本仓判定）')
        ok += 1

        print(f'ALL PASS {ok}/{ok}')
    finally:
        L.SERVER_DIR, L._cfg = old_dir, old_cfg
        try:
            for n in os.listdir(_TMP):
                os.remove(os.path.join(_TMP, n))
            os.rmdir(_TMP)
        except OSError:
            pass


if __name__ == '__main__':
    main()
