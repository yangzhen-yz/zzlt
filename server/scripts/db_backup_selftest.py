#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""db_backup_selftest.py - 备份模块单元自测（2026-11-05）

不碰真实库：用临时目录建一个小 sqlite，验证在线备份一致性、prune 过期/上限逻辑。
"""
import os
import sys
import tempfile
import sqlite3
import time
import shutil

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import db_backup as m

PASS = 0
FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f'  ✅ {name}')
    else:
        FAIL += 1
        print(f'  ❌ {name}')


def _make_db(path, n=20):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)')
    conn.executemany('INSERT INTO t(v) VALUES(?)', [(f'r{i}',) for i in range(n)])
    conn.commit()
    conn.close()


def test_backup_one():
    print('[1] backup_one 在线备份一致性')
    tmp = tempfile.mkdtemp()
    try:
        src = os.path.join(tmp, 'a.db')
        dst = os.path.join(tmp, 'sub', 'a.db')
        _make_db(src, 20)
        # 源保持打开（模拟服务在写），只读连接应能备份
        rw = sqlite3.connect(src)
        rw.execute("INSERT INTO t(v) VALUES('live')")
        rw.commit()
        sz = m.backup_one(src, dst)
        rw.close()
        check('目标文件存在且非空', os.path.exists(dst) and sz > 0)
        # 目标可读且行数一致（20 + 1 live）
        dc = sqlite3.connect(dst)
        cnt = dc.execute('SELECT COUNT(*) FROM t').fetchone()[0]
        dc.close()
        check('目标行数=21', cnt == 21)
        # 目标是独立一致库（无 -wal 依赖）
        dc2 = sqlite3.connect(dst)
        dc2.execute('SELECT * FROM t').fetchall()
        dc2.close()
        check('目标可独立打开查询', True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_prune():
    print('[2] prune 过期删除 + 硬上限')
    tmp = tempfile.mkdtemp()
    try:
        root = os.path.join(tmp, 'analysis_out')
        os.makedirs(root)
        # 三个备份目录：一个很旧、一个较新、一个最新
        old = os.path.join(root, 'db_backup_20000101_000000')
        mid = os.path.join(root, 'db_backup_20000102_000000')
        new = os.path.join(root, 'db_backup_20990101_000000')
        for d in (old, mid, new):
            os.makedirs(d)
        # 把 old/mid 改成 10 天前、new 改成现在
        t_old = time.time() - 10 * 86400
        os.utime(old, (t_old, t_old))
        os.utime(mid, (t_old, t_old))
        removed = m.prune(tmp, keep_days=7, dry_run=False)
        removed_dirs = [r[0] for r in removed]
        check('删除了2个过期备份', old.split(os.sep)[-1] in removed_dirs and mid.split(os.sep)[-1] in removed_dirs)
        check('保留了最新备份', os.path.isdir(new))
        check('新备份仍在列表', any(b['dir'] == 'db_backup_20990101_000000' for b in m._list_backups(tmp)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_discover_excludes_backup():
    print('[3] discover_dbs 排除备份目录（不备份备份）')
    tmp = tempfile.mkdtemp()
    try:
        # 伪造 server 树：真实库 + 一个备份目录里的库
        real = os.path.join(tmp, 'gupiao.db')
        data_db = os.path.join(tmp, 'data', 'history_kline.db')
        backup_db = os.path.join(tmp, 'analysis_out', 'db_backup_x', 'gupiao.db')
        _make_db(real, 5)
        _make_db(data_db, 5)
        _make_db(backup_db, 5)
        dbs = m.discover_dbs(tmp)
        check('发现真实主库', os.path.abspath(real) in dbs)
        check('发现 data 库', os.path.abspath(data_db) in dbs)
        check('排除备份目录内的库', os.path.abspath(backup_db) not in dbs)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_prune_ignores_mtime():
    """反证（2026-12-03 加）：过期判据必须是"目录名里的时间戳"，不能是目录 mtime。

    真 bug 现场：11-21~11-27 那 7 个备份目录的 mtime 被某次批量操作统一改成
    11-28 11:41:20，于是它们永远"只有 5.4 天"，7 天保留整条失效——12-03 堆了
    13 个目录 ≈8.7GB，D 盘 92%。这条测试专门守住这个方向。
    """
    print('[4] prune 判据不认 mtime（旧名字+新 mtime 必须删；新名字+旧 mtime 必须留）')
    tmp = tempfile.mkdtemp()
    try:
        root = os.path.join(tmp, 'analysis_out')
        os.makedirs(root)
        now = time.time()
        # A) 名字很旧、mtime 却是刚刚 —— 正是被 touch 重置的现场
        touched_old = os.path.join(root, 'db_backup_20200101_000000')
        # B) 名字很新、mtime 却被弄成很旧 —— 从别处拷回/还原的现场
        stale_new = os.path.join(root, 'db_backup_20990101_000000')
        # C) 名字不规范（解析不出时间）—— 只能退回 mtime
        weird_old = os.path.join(root, 'db_backup_not_a_date')
        for d in (touched_old, stale_new, weird_old):
            os.makedirs(d)
        os.utime(touched_old, (now, now))
        old_ts = now - 30 * 86400
        os.utime(stale_new, (old_ts, old_ts))
        os.utime(weird_old, (now - 30 * 86400, now - 30 * 86400))

        removed = m.prune(tmp, keep_days=7, dry_run=False)
        removed_dirs = [r[0] for r in removed]
        check('旧名字+新 mtime 仍被删（mtime 不能洗白它）',
              'db_backup_20200101_000000' in removed_dirs and not os.path.isdir(touched_old))
        check('新名字+旧 mtime 仍保留（mtime 不能反向带偏）',
              os.path.isdir(stale_new))
        check('名字不规范时退回 mtime 判（该删的还是删）',
              'db_backup_not_a_date' in removed_dirs and not os.path.isdir(weird_old))

        # 再验一次 _backup_epoch 的取值优先级：manifest.createdAt 优先于目录名
        b = {'dir': 'db_backup_20200101_000000', 'mtime': now, 'createdAt': '20990101_000000'}
        check('manifest.createdAt 优先于目录名',
              m._backup_epoch(b) > now)
        check('没有 manifest 时用目录名',
              abs(m._backup_epoch({'dir': 'db_backup_20200101_000000', 'mtime': now})
                  - time.mktime(time.strptime('20200101_000000', '%Y%m%d_%H%M%S'))) < 2)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    test_backup_one()
    test_prune()
    test_discover_excludes_backup()
    test_prune_ignores_mtime()
    print(f'\n结果：通过 {PASS}，失败 {FAIL}')
    sys.exit(1 if FAIL else 0)
