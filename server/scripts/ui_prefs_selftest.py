"""ui_prefs_selftest.py - 守「按账号持久化 UI 查看偏好」的口径（2026-12-23）

起因：回测页「按行情调仓/区间买入」开关原来只存浏览器 localStorage，换地址/清缓存/
换浏览器就丢（用户「打开后每次重启又关了」）。改为按账号存服务端 ui_prefs 表。
本自测用内存库副本验证：建表、读写、布尔规范化、按用户隔离、白名单、FK 级联、降级。
"""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from services.support import ui_prefs as U

PASS = 0
FAIL = 0


def check(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f'  FAIL: {msg}')


def make_conn():
    """内存库建 users + ui_prefs（同生产 DDL），打桩 get_db_conn。"""
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)')
    conn.execute("INSERT INTO users (id, username) VALUES (1, 'alice'), (2, 'bob')")
    conn.commit()  # PRAGMA foreign_keys 在事务内无效，须先提交
    conn.execute('PRAGMA foreign_keys=ON')
    U._ensure_table(conn)
    conn.commit()
    return conn


# [1] 白名单：只允许纯查看偏好键
print('[1] 白名单')
check(U.ALLOWED_KEYS == ('regime', 'window'), f'ALLOWED_KEYS={U.ALLOWED_KEYS}')
check('regime' in U.ALLOWED_KEYS and 'window' in U.ALLOWED_KEYS, '两个查看开关在白名单')
check('sim_recommend_live_anchor' not in U.ALLOWED_KEYS, '口径开关不在白名单')

# [2] 用真服务函数跑内存库：读写/规范化/按用户隔离/FK 级联
print('[2] 真服务函数（内存库桩）')
conn = make_conn()
class _KeepOpen:
    """服务函数 finally 会 conn.close()，内存库要复用同一连接，故 close 置空。"""
    def __init__(self, real):
        self._real = real
    def __getattr__(self, name):
        return getattr(self._real, name)
    def close(self):
        pass
_orig = U.get_db_conn
U.get_db_conn = lambda wait_for_lock=False: _KeepOpen(conn)
try:
    # 空表
    check(U.get_all(1) == {}, '初始为空')

    # 写布尔 True / '1' / False / '0'
    check(U.set_value(1, 'regime', True) is True, '写 True 成功')
    check(U.get_all(1) == {'regime': '1'}, f"写 True 后读回 {U.get_all(1)}")
    check(U.set_value(1, 'regime', False) is True, '写 False 成功')
    check(U.get_all(1)['regime'] == '0', '写 False 后为 0')
    check(U.set_value(1, 'regime', 'on') is True, "写 'on' 成功")
    check(U.get_all(1)['regime'] == '1', "'on' 规范化为 1")
    check(U.set_value(1, 'window', 'yes') is True, "写 'yes' 成功")
    check(U.get_all(1) == {'regime': '1', 'window': '1'}, '两项都在')

    # 覆盖（INSERT OR REPLACE，不产生重复行）
    check(U.set_value(1, 'regime', '0') is True, '覆盖写成功')
    check(U.get_all(1)['regime'] == '0', '覆盖后值更新')
    check(len(conn.execute('SELECT * FROM ui_prefs WHERE user_id=1').fetchall()) == 2, '无重复行')

    # 按账号隔离
    check(U.get_all(2) == {}, 'bob 看不到 alice 的偏好')
    check(U.set_value(2, 'regime', '1') is True, 'bob 写自己的')
    check(U.get_all(1)['regime'] == '0' and U.get_all(2)['regime'] == '1', '两账号互不干扰')

    # 非白名单 key 拒绝
    check(U.set_value(1, 'evil_key', '1') is False, '非白名单 key 被拒')
    check(U.set_value(1, 'sim_recommend_live_anchor', '1') is False, '口径开关无法经此接口改')
    check('evil_key' not in U.get_all(1), '拒绝后未入库')

    # FK 级联：删用户 → 偏好跟着删
    conn.execute('DELETE FROM users WHERE id=1')
    conn.commit()
    check(U.get_all(1) == {}, '删用户后偏好级联删除')
    check(U.get_all(2) == {'regime': '1'}, '另一用户不受影响')
finally:
    U.get_db_conn = _orig
    conn.close()

# [3] 降级：get_db_conn 抛异常时静默返回空/False，不崩
print('[3] 异常降级')
U.get_db_conn = lambda wait_for_lock=False: (_ for _ in ()).throw(RuntimeError('db down'))
try:
    check(U.get_all(1) == {}, '读失败返回空 dict')
    check(U.set_value(1, 'regime', '1') is False, '写失败返回 False')
finally:
    U.get_db_conn = _orig

print(f'\nui_prefs_selftest: {PASS}/{PASS + FAIL}')
sys.exit(0 if FAIL == 0 else 1)
