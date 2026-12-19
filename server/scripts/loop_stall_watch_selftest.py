"""loop_stall_watch_selftest.py - 事件循环停顿观测守卫（2026-12-14，稳定性 P0）

守的不变量：
  ① 观测**只打日志**：不改任何 HTTP_LIVENESS_* 阈值、不写重启标志、不落库；
  ② 停顿日志必须点名"当时调度线程在跑哪个定时 job"，取不到就写「无」，**不编**；
  ③ 开关关掉＝一个协程都不建；
  ④ 调度线程必须在跑 job 前标记、跑完（含抛异常）后清空，否则第 ② 条是空的；
  ⑤ 观测协程挂在 lifespan 里（必须在事件循环内），不能放进调度线程。

背景：/api/health 是纯内存返回，12-14 却探活超时 4 次（6~12s），4/4 紧跟「接口用量落库」；
自愈规则是连续 3 次失败（≈90s）就写重启标志，现在每次只到 1/3。**这一步只加观测、定因，
不动超时**——所以本自测同时断言"没碰那些阈值"。

全程不碰真库、不起真实协程，纯函数与源码守卫。
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import app.config as cfg                                   # noqa: E402
from services.ops import loop_stall_watch as w            # noqa: E402
from core import scheduler                                # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}")


# ========== [1] 配置默认值 ==========
print('[1] 配置默认值（改这三项要重启后端）')
ck(getattr(cfg, 'LOOP_STALL_WATCH_ENABLED', None) is True, 'LOOP_STALL_WATCH_ENABLED 默认开')
ck(getattr(cfg, 'LOOP_STALL_TICK_SEC', None) == 0.5, 'LOOP_STALL_TICK_SEC = 0.5')
ck(getattr(cfg, 'LOOP_STALL_THRESHOLD_SEC', None) == 1.0, 'LOOP_STALL_THRESHOLD_SEC = 1.0')
ck(w.enabled() is True, 'enabled() 读得到默认开')

# ========== [2] 纯函数：不到阈值不记、到了点名、非法输入不炸 ==========
print('[2] stall_report 纯函数')
ck(w.stall_report(0.2, 1.0, 'job_x') is None, '漂移 0.2s < 阈值 → 不记（避免正常抖动刷屏）')
ck(w.stall_report(0.99, 1.0, 'job_x') is None, '漂移 0.99s < 阈值 → 不记')
line = w.stall_report(9.2, 1.0, 'job_api_usage')
ck(line is not None and '停顿 9.2s' in line and 'job_api_usage' in line and '阈值 1.0s' in line,
   f'漂移 9.2s → 记一行并点名 job，实得 {line}')
line2 = w.stall_report(9.2, 1.0)
ck(line2 is not None and '当时定时 job: 无' in line2, f'取不到 job → 写「无」，不编，实得 {line2}')
ck(w.stall_report('x', 1.0) is None and w.stall_report(None, 1.0) is None,
   '非法输入 → None（观测自己坏了不影响主循环）')

# ========== [3] 能读到调度线程当前 job ==========
print('[3] current_job 读调度线程标记')
ck(w.current_job() == '', '初始为空')
scheduler._mark_current_job('job_api_usage')
got = w.current_job()
ck(got.startswith('job_api_usage'), f'标记后能读到，实得 {got}')
scheduler._mark_current_job('')
ck(w.current_job() == '', '清空后回到空')
scheduler._mark_current_job(None)
ck(w.current_job() == '', '传 None 也安全（不抛）')

# ========== [4] 调度线程标记与清空都在 ==========
print('[4] 调度主循环的标记/清空守卫')
_src = open(os.path.join(os.path.dirname(__file__), '..', 'core', 'scheduler.py'),
            encoding='utf-8').read()
ck("CURRENT_JOB = {'name': '', 'since': 0.0}" in _src, '模块级 CURRENT_JOB 在')
ck('_mark_current_job(name)' in _src, '跑 job 前标记')
ck('finally:\n            _mark_current_job(\'\')' in _src,
   '跑完/抛异常都清空（finally，坏 job 也不会把名字留到下一个）')

# ========== [5] 只观测、不改阈值、不写重启标志 ==========
print('[5] 只观测：没碰任何自愈阈值')
_w = open(os.path.join(os.path.dirname(__file__), '..', 'services', 'ops', 'loop_stall_watch.py'),
          encoding='utf-8').read()
ck('HTTP_LIVENESS' not in _w, '观测模块全文不含 HTTP_LIVENESS（不改探活阈值）')
ck('backend_restart_requested' not in _w, '观测模块不写重启标志')
ck('get_db_conn' not in _w and 'sqlite3' not in _w, '观测模块不落库（纯日志）')
_m = open(os.path.join(os.path.dirname(__file__), '..', 'app', 'main.py'), encoding='utf-8').read()
ck('_lsw.start()' in _m, 'lifespan 里启动观测（必须在事件循环内，不能放调度线程）')

# ========== [6] 开关关掉 = 改造前 ==========
print('[6] 开关关掉 → 不起协程')
_cfg = cfg.LOOP_STALL_WATCH_ENABLED
cfg.LOOP_STALL_WATCH_ENABLED = False
try:
    ck(w.enabled() is False, 'enabled() 变 False')
    ck(w.start() is False, 'start() 直接返回 False（一个协程都不建）')
finally:
    cfg.LOOP_STALL_WATCH_ENABLED = _cfg
ck(w.enabled() is True, '开关恢复')

# ========== [7] 12-15 增强：在途请求 + 循环线程栈采样 ==========
print('[7] 在途请求登记与循环线程栈采样（12-15 增强）')
w.note_request_start(101, '/api/hot-stocks-scan')
_snap = w.inflight_snapshot()
ck('/api/hot-stocks-scan' in _snap and '已' in _snap, f'登记后快照带路径与耗时，实得 {_snap!r}')
w.note_request_start(102, '/api/health')
ck(w.inflight_snapshot() == _snap, '/api/health 自身不登记（探活不是嫌疑对象）')
w.note_request_end(102)
w.note_request_end(101)
ck(w.inflight_snapshot() == '', '注销后快照为空')
w.note_request_end(101)
ck(True, '重复注销安全（不抛）')
_line7 = w.stall_report(3.0, 1.0, '无', '/api/x（已 3.0s）')
ck(_line7 is not None and '在途请求: /api/x（已 3.0s）' in _line7, '停顿日志可附在途请求')
def _probe_stack():
    return w.format_stack(sys._getframe(), 4)


_st = _probe_stack()
ck('loop_stall_watch_selftest.py' in _st and '←' in _st and '_probe_stack' in _st,
   f'栈格式化带文件名/函数/调用链：{_st[:96]}')
ck('sys._current_frames' in _w and '_stack_probe' in _w, '守护线程采样事件循环线程栈')
ck('note_request_start' in _m and 'note_request_end' in _m, 'main.py 中间件登记/注销在途请求')

print(f'\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败')
if FAIL:
    for m in FAIL:
        print(f'  [XX] {m}')
    sys.exit(1)
print('全部通过')
