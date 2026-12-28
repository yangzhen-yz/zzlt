"""版本快照（/api/health 用的那套）回归自测（2026-12-25）。

背景
----
外部评审提的"后端健康检查中展示版本号/提交号/数据库版本"在本仓有具体来由：
11-05 发生过"线上跑的内存与磁盘不是同一套代码"，12-25 排 T+1 违规时第一步
就是人工比对"线上进程什么时候起的、比提交早还是晚"。

守六件事：
  1. `get()` 给出 pid / 启动时刻 / python 版本，且 pid 就是当前进程；
  2. `refresh()` 采到 git 信息（git 可用时 commit 是 40 位十六进制；
     不可用时 available=False 且 commit=None —— **两种情况都得是"如实报"**，
     不能编一个假 commit 出来）；
  3. 数据库信息：路径、大小、mtime、`PRAGMA user_version`；
  4. **绝不每请求调 git**：把 `_git` 换成会抛异常的替身，`get()` 仍必须正常返回
     （这条是最容易在将来被"顺手改回去"的）；
  5. git/库都拿不到时**接口仍能给出 200 形状的数据**（探活不能被版本信息拖垮）；
  6. `/api/health` 的源码里确实挂了版本快照（静态守卫，防"模块写了但没接线"）。

跑法：server 目录下 python scripts/version_info_selftest.py
（**只读**：不写任何库）
"""
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.ops import version_info as VI

PASS, FAIL = [], []


def ck(cond, msg, detail=''):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}" + (f' — {detail}' if detail else ''))


def main():
    print('版本快照自测')
    snap = VI.get()
    ck(snap.get('pid') == os.getpid(), '① pid 就是当前进程', str(snap.get('pid')))
    ck(bool(snap.get('startedAt')), '① 有启动时刻', str(snap.get('startedAt')))
    ck(bool(snap.get('python')), '① 有 python 版本', str(snap.get('python')))
    ck(isinstance(snap.get('uptimeSec'), int) and snap['uptimeSec'] >= 0,
       '① 有 uptime', str(snap.get('uptimeSec')))

    snap = VI.refresh()
    git = snap.get('git') or {}
    ck(isinstance(git, dict) and 'available' in git, '② refresh 采到 git 段')
    if git.get('available'):
        commit = git.get('commit') or ''
        ck(bool(re.fullmatch(r'[0-9a-f]{40}', commit)),
           '② git 可用时 commit 是 40 位十六进制', commit[:12])
        ck(bool(git.get('branch')), '② 有分支名', str(git.get('branch')))
        ck(isinstance(git.get('dirty'), bool), '② dirty 是布尔', str(git.get('dirty')))
    else:
        ck(git.get('commit') is None, '② git 不可用时 commit 如实为 null（不编造）')
        ck(bool(git.get('reason')), '② git 不可用时给出原因', str(git.get('reason'))[:60])

    db = snap.get('db') or {}
    ck(bool(db.get('path')), '② 有主库路径', str(db.get('path')))
    ck(db.get('exists') is True, '② 主库确实存在')
    ck(isinstance(db.get('sizeBytes'), int) and db['sizeBytes'] > 0,
       '② 有主库体积', str(db.get('sizeBytes')))
    ck(db.get('userVersion') is None or isinstance(db.get('userVersion'), int),
       '② user_version 是整数或 null', str(db.get('userVersion')))
    kl = snap.get('klineDb') or {}
    ck(bool(kl.get('path')), '② 有日K库路径', str(kl.get('path')))

    # ④ 绝不每请求调 git：把 _git 换成会抛的替身，get() 仍必须正常返回
    saved = VI._git
    def _boom(*a, **kw):
        raise AssertionError('get() 不许调 git')
    VI._git = _boom
    try:
        t0 = time.time()
        s2 = VI.get()
        dt = time.time() - t0
        ck(s2.get('pid') == os.getpid(), '④ get() 不调 git 也能正常返回')
        ck(dt < 0.05, '④ get() 是纯内存（<50ms）', f'{dt*1000:.1f}ms')
    finally:
        VI._git = saved

    # ⑤ 采集整体失败也不能让接口形状塌掉
    saved_c = VI._collect
    VI._collect = lambda: (_ for _ in ()).throw(RuntimeError('boom'))
    try:
        s3 = VI.refresh()
        ck('pid' in s3 and 'startedAt' in s3, '⑤ 采集失败仍返回完整骨架')
        ck(s3.get('collectError') != '', '⑤ 采集失败被如实记下', str(s3.get('collectError'))[:40])
    finally:
        VI._collect = saved_c
        VI.refresh()

    # ⑥ /api/health 确实挂了版本快照（静态守卫）
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    src_path = os.path.join(root, 'server', 'app', 'api', 'routers', 'system.py')
    with open(src_path, 'r', encoding='utf-8') as f:
        src = f.read()
    ck('version_info' in src, '⑥ system.py 引了 version_info')
    ck(re.search(r'"version"\s*:', src) is not None,
       '⑥ /api/health 的返回体里有 version 字段')
    ck('/api/candidate-pool/status' in src, '⑥ 候选池状态接口已挂上')

    print(f'\n通过 {len(PASS)} / {len(PASS) + len(FAIL)}')
    if FAIL:
        for m in FAIL:
            print(f'  [FAIL] {m}')
        sys.exit(1)


if __name__ == '__main__':
    main()
