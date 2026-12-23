"""ui_prefs.py - 用户级 UI 查看偏好（2026-12-23）

起因：回测页「按行情调仓 / 区间买入」开关原来只存浏览器 localStorage
（`gupiao.bt.regime`）。localStorage 按 origin 隔离，换访问地址（localhost /
127.0.0.1 / 隧道域名）、清缓存、换浏览器都会丢，于是用户"打开后每次重启又关了"。
本模块把这类**纯查看偏好**按账号存到服务端 `ui_prefs` 表，跟账号走、跨重启保留；
前端仍保留 localStorage 作即时渲染与离线兜底，但从服务端读回为准。

边界（与 app_settings 的区别）：
  · app_settings 是**全局选股/下单口径**，写权限收在最早注册账号，改了影响所有账号；
  · ui_prefs 是**每个账号自己的页面开关**，谁登录谁能改自己的，绝不影响别人、不改口径。
只允许白名单里的 key，且值统一存字符串 '1'/'0'（布尔开关），不存任意文本。
"""
from __future__ import annotations

from datetime import datetime
from typing import Dict

from db.database import get_db_conn

# 允许的键白名单：只放纯查看偏好，绝不能放影响选股/下单/推送的口径开关
ALLOWED_KEYS = ('regime', 'window')


def _ensure_table(conn):
    conn.execute('''
        CREATE TABLE IF NOT EXISTS ui_prefs (
            user_id INTEGER NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            updated_at DATETIME DEFAULT (datetime('now', '+8 hours')),
            PRIMARY KEY (user_id, key),
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE)''')


def get_all(user_id: int) -> Dict[str, str]:
    """取某账号的全部 UI 偏好（缺表/出错静默返回空 dict，不挡页面）。"""
    try:
        conn = get_db_conn()
        try:
            _ensure_table(conn)
            rows = conn.execute(
                'SELECT key, value FROM ui_prefs WHERE user_id=?', (int(user_id),)
            ).fetchall()
            return {r['key']: str(r['value']) for r in rows}
        finally:
            conn.close()
    except Exception as e:
        print(f'[ui_prefs] 读取失败: {type(e).__name__}: {e}')
        return {}


def set_value(user_id: int, key: str, value) -> bool:
    """写某账号的一项 UI 偏好；非白名单 key 拒绝。布尔按 '1'/'0' 规范化。"""
    if key not in ALLOWED_KEYS:
        return False
    if isinstance(value, bool):
        v = '1' if value else '0'
    else:
        v = '1' if str(value).strip().lower() in ('1', 'true', 'on', 'yes') else '0'
    try:
        conn = get_db_conn(wait_for_lock=True)
        try:
            _ensure_table(conn)
            conn.execute(
                'INSERT OR REPLACE INTO ui_prefs (user_id, key, value, updated_at) '
                'VALUES (?,?,?,?)',
                (int(user_id), key, v, datetime.now().strftime('%Y-%m-%d %H:%M:%S')),
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception as e:
        print(f'[ui_prefs] 写入失败: {type(e).__name__}: {e}')
        return False
