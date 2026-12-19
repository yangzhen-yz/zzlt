# -*- coding: utf-8 -*-
"""push_ensure_table_selftest.py - 推送去重表建表幂等守卫（2026-12-15）

守的不变量：
  ① 首次调用建表并补齐 score/channel 两列，全程不产生 [静默异常] 噪声；
  ② 同一进程第二次调用直接跳过（_ENSURE_DONE），不再每分钟重复 ALTER；
  ③ 老表（缺列）仍能正确 ALTER 补列；
  ④ 列已存在时不再执行 ALTER（PRAGMA table_info 判定）；
  ⑤ 源码保留 PRAGMA 判定与进程内一次标记，防止回退成每轮无条件 ALTER。
"""
import contextlib
import io
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.support import push as P                       # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg, extra=''):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}" + (f'  {extra}' if extra else ''))


fd, tmp_db = tempfile.mkstemp(suffix='.db')
os.close(fd)
_real_get = P.get_db_conn


def _fake_conn(wait_for_lock=False):
    return sqlite3.connect(tmp_db, check_same_thread=False)


P.get_db_conn = _fake_conn
try:
    print('[1] 全新库：建表 + 补列，无静默异常噪声')
    P._ENSURE_DONE['ok'] = False
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        P._ensure_table()
    out = buf.getvalue()
    cols = {r[1] for r in sqlite3.connect(tmp_db).execute('PRAGMA table_info(push_sent_log)').fetchall()}
    ck({'push_date', 'symbol', 'pushed_at', 'score', 'channel'} <= cols, f'五列齐全，实得 {sorted(cols)}')
    ck('[静默异常]' not in out and out.strip() == '', f'无 duplicate column 噪声，实得 {out!r}')
    ck(P._ENSURE_DONE['ok'] is True, '成功后打上进程内标记')

    print('[2] 第二次调用：直接跳过，不再碰库')
    P._ENSURE_DONE['ok'] = True
    calls = {'n': 0}

    def _counting_conn(wait_for_lock=False):
        calls['n'] += 1
        return _fake_conn(wait_for_lock)

    P.get_db_conn = _counting_conn
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        P._ensure_table()
    ck(calls['n'] == 0, '已建过表后零连接/零 ALTER', f'连接次数={calls["n"]}')
    ck(buf.getvalue().strip() == '', '第二次调用零输出')
    P.get_db_conn = _fake_conn

    print('[3] 老表缺列：仍能补列')
    fd2, tmp_db2 = tempfile.mkstemp(suffix='.db')
    os.close(fd2)
    c = sqlite3.connect(tmp_db2)
    c.execute('CREATE TABLE push_sent_log (push_date TEXT NOT NULL, symbol TEXT NOT NULL, pushed_at TEXT NOT NULL, PRIMARY KEY (push_date, symbol))')
    c.commit(); c.close()

    def _fake_conn2(wait_for_lock=False):
        return sqlite3.connect(tmp_db2, check_same_thread=False)

    P.get_db_conn = _fake_conn2
    P._ENSURE_DONE['ok'] = False
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        P._ensure_table()
    cols2 = {r[1] for r in sqlite3.connect(tmp_db2).execute('PRAGMA table_info(push_sent_log)').fetchall()}
    ck('score' in cols2 and 'channel' in cols2, f'老表补出 score/channel，实得 {sorted(cols2)}')
    ck('[静默异常]' not in buf.getvalue(), '补列过程无异常噪声')
    P.get_db_conn = _real_get
    try:
        os.remove(tmp_db2)
    except OSError:
        pass
finally:
    P.get_db_conn = _real_get
    P._ENSURE_DONE['ok'] = False
    try:
        os.remove(tmp_db)
    except OSError:
        pass

print('[4] 源码守卫：PRAGMA 判存在 + 进程内一次标记')
_src = open(os.path.join(os.path.dirname(__file__), '..', 'services', 'support', 'push.py'), encoding='utf-8').read()
ck("PRAGMA table_info(push_sent_log)" in _src, '先查列是否存在')
ck("if _ENSURE_DONE['ok']:" in _src and "if col in existing:" in _src, '已建表/列已存在都不执行 ALTER')
ck("_ENSURE_DONE['ok'] = True" in _src, '成功后置位')

print(f'\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败')
if FAIL:
    for m in FAIL:
        print(f'  [XX] {m}')
    sys.exit(1)
print('全部通过')
