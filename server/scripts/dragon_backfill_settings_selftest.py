"""dragon_backfill_settings_selftest.py - 守"龙头影子回填的口径与开关真在配置页运维区"（2026-12-04）

为什么要长期留着这份自测：12-03 把 `dragon_shadow_forward_backfill.py` 接进调度时，
四项参数（总开关 / 时刻 / 是否只交易日 / 失败是否推企微）只写在 `app/cfg_recommend.py`
的常量里。用户在配置页「运维 → 口径与开关」找不到它们，等于"接了调度但没接运维入口"；
而 `scheduler` 里直接 `from app.config import ...` 拿的是启动时的常量，配置页改了也不生效。

这份自测钉三层：
  1. 四项都注册进 `app_settings.SPEC` 的「运维与自愈」分组，类型/live 标记正确
     （尤其时刻是 `live=False`，注册在启动时读一次，不能骗用户说即时生效）；
  2. `app_settings.value()` 覆盖优先、缺省回落 cfg；`scheduler._dragon_backfill_setting()`
     读得到覆盖值，且配置模块出异常时回落默认值（不能让一条配置读取失败拖垮整条调度链）；
  3. `run_scheduler(register_only=True)` 真按配置注册/不注册、按配置时刻注册；
     job 执行时现读 `enabled` / `weekdays_only` / `notify_on_fail`，行为与配置一致。

12-04 写这份自测时当场抓到一个真 bug：退出监听线程原本写的是
`lambda: (_p.wait(), _on_exit(_p.returncode))`，`_p` 只是 `_on_exit` 的形参名，
不在 job 的局部作用域 —— 线程一跑就 NameError，`_on_exit` 从来没执行过，
"记录退出码日志"和"失败推企微"整段是死代码。第 [4] 组用桩把这条路径真跑了一遍，
现在改成 `lambda _p=p: ...` 默认参数绑定。以后谁把它改回去，这里会红。
不联网、不写业务库、不真发企微；子进程与告警都换成桩。
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import schedule                                  # noqa: E402
import subprocess                                # noqa: E402
import threading                                 # noqa: E402
from core import scheduler as SCH                # noqa: E402
from services.support import app_settings as AS  # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'✓' if cond else '✗'}] {msg}")


# ─────────────────────────────────────────────────────────────────────
print('[1] 四项口径/开关都注册到配置页「运维 → 口径与开关」的「运维与自愈」分组')
EXPECT = {
    'dragon_shadow_backfill_enabled': ('DRAGON_SHADOW_BACKFILL_ENABLED', 'bool', True),
    'dragon_shadow_backfill_time': ('DRAGON_SHADOW_BACKFILL_TIME', 'enum', False),
    'dragon_shadow_backfill_weekdays_only': ('DRAGON_SHADOW_BACKFILL_WEEKDAYS_ONLY', 'bool', True),
    'dragon_shadow_backfill_notify_on_fail': ('DRAGON_SHADOW_BACKFILL_NOTIFY_ON_FAIL', 'bool', True),
}
for key, (cfg_name, kind, live) in EXPECT.items():
    try:
        s = AS.spec(key)
    except KeyError:
        ck(False, f'{key} 必须在 SPEC 里注册（配置页才能看到）')
        continue
    ck(s.get('group') == '运维与自愈',
       f'{key} 分组 = 运维与自愈（实得 {s.get("group")}）')
    ck(s.get('cfg') == cfg_name,
       f'{key} 指向 cfg 默认值 {cfg_name}（实得 {s.get("cfg")}）')
    ck(s.get('kind') == kind,
       f'{key} 类型 = {kind}（实得 {s.get("kind")}）')
    ck(s.get('live') is live,
       f'{key} live={live}（实得 {s.get("live")}）'
       + ('；时刻是启动注册一次，改完必须重启' if not live else '；job 执行时现读'))
ck(AS.default_value('dragon_shadow_backfill_time') == '20:50',
   f"时刻默认值仍是 20:50（实得 {AS.default_value('dragon_shadow_backfill_time')}）")
ck(AS.value('dragon_shadow_backfill_enabled') is True, '总开关默认开')
ck(AS.value('dragon_shadow_backfill_weekdays_only') is False, '只在交易日跑默认关（漏跑能周末自补）')
ck(AS.value('dragon_shadow_backfill_notify_on_fail') is False, '失败推企微默认关（不占 2 次告警额度）')
_time_opts = [o['value'] for o in AS.spec('dragon_shadow_backfill_time').get('options', [])]
ck('20:50' in _time_opts and len(_time_opts) >= 4,
   f'时刻下拉含默认 20:50 且有多个可选（实得 {_time_opts}）')

# ─────────────────────────────────────────────────────────────────────
print('\n[2] 配置页覆盖优先；调度侧读得到覆盖值，配置模块坏了也能回落')
_orig_load = AS._load_overrides
_orig_value = AS.value
try:
    AS._load_overrides = lambda: {
        'dragon_shadow_backfill_enabled': '0',
        'dragon_shadow_backfill_time': '21:10',
    }
    ck(AS.value('dragon_shadow_backfill_enabled') is False,
       '覆盖表写 0 → value() 读回 False（bool 不是字符串 "0"）')
    ck(AS.value('dragon_shadow_backfill_time') == '21:10',
       '覆盖表写 21:10 → value() 读回 21:10（enum 走字符串）')
    ck(AS.value('dragon_shadow_backfill_weekdays_only') is False,
       '没有覆盖行 → 回落 cfg 默认值，不受别的覆盖影响')
finally:
    AS._load_overrides = _orig_load

try:
    AS.value = lambda key: {'dragon_shadow_backfill_enabled': False}.get(key, True)
    ck(SCH._dragon_backfill_setting('dragon_shadow_backfill_enabled', True) is False,
       '_dragon_backfill_setting() 读的是配置页覆盖值，不是 cfg 常量')

    def _boom(key):
        raise RuntimeError('配置表还没建好')

    AS.value = _boom
    ck(SCH._dragon_backfill_setting('dragon_shadow_backfill_time', '20:50') == '20:50',
       '配置读取抛异常 → 回落默认值（一条配置故障不能让调度链起不来）')
finally:
    AS.value = _orig_value


# ─────────────────────────────────────────────────────────────────────
def _register_with(vals):
    """用固定配置值重建调度表，返回注册出来的回填 job。"""
    schedule.clear()
    orig = SCH._dragon_backfill_setting
    SCH._dragon_backfill_setting = lambda k, d: vals.get(k, d)
    try:
        SCH.run_scheduler(register_only=True)
    finally:
        SCH._dragon_backfill_setting = orig
    found = []
    for j in schedule.get_jobs():
        f = getattr(j, 'job_func', None)
        n = (getattr(f, '__name__', '')
             or getattr(getattr(f, 'func', None), '__name__', ''))
        if n == 'job_dragon_shadow_backfill':
            found.append(j)
    return found


print('\n[3] 调度注册现读配置：关掉不注册，时刻按配置走（改时刻仍需重启）')
jobs = _register_with({'dragon_shadow_backfill_enabled': False})
ck(len(jobs) == 0, f'总开关关 → 不注册回填 job（实得 {len(jobs)} 个）')
jobs = _register_with({'dragon_shadow_backfill_enabled': True,
                       'dragon_shadow_backfill_time': '21:10'})
ck(len(jobs) == 1, f'总开关开 → 注册恰好 1 个回填 job（实得 {len(jobs)} 个）')
if jobs:
    _at = getattr(jobs[0], 'at_time', None)
    ck(str(_at) in ('21:10:00', '21:10'),
       f'注册时刻按配置页的 21:10（实得 {_at}）')

# ─────────────────────────────────────────────────────────────────────
print('\n[4] job 执行时现读三条口径：总开关 / 只交易日 / 失败告警')
from services.ops import alert_throttle as AT  # noqa: E402

state = {'popen': [], 'alert': [], 'rc': 0, 'trading': True}


class _FakePopen:
    def __init__(self, args, **kw):
        state['popen'].append(args)
        self.pid = 99999
        self.returncode = state['rc']

    def wait(self):
        return self.returncode


class _FakeThread:
    """构造时立刻跑 target，把 `_on_exit(rc)` 同步执行出来，便于断言告警。"""

    def __init__(self, target=None, **kw):
        if target:
            target()

    def start(self):
        pass


_orig_popen = subprocess.Popen
_orig_thread = threading.Thread
_orig_trading = SCH._today_is_trading
_orig_setting = SCH._dragon_backfill_setting
_orig_alert = AT.push_non_stock_alert
_job = SCH._JOB_REGISTRY.get('job_dragon_shadow_backfill')


def _run_job(settings):
    state['popen'].clear()
    state['alert'].clear()
    SCH._dragon_backfill_setting = lambda k, d: settings.get(k, d)
    SCH._today_is_trading = lambda: state['trading']
    try:
        _job()
    finally:
        SCH._dragon_backfill_setting = _orig_setting
        SCH._today_is_trading = _orig_trading


try:
    subprocess.Popen = _FakePopen
    threading.Thread = _FakeThread
    AT.push_non_stock_alert = lambda msg, **kw: state['alert'].append((msg, kw))
    ck(_job is not None, '从 _JOB_REGISTRY 取到回填 job 闭包')

    _run_job({'dragon_shadow_backfill_enabled': False})
    ck(len(state['popen']) == 0,
       f'配置页关掉总开关 → job 不拉子进程（实得 {len(state["popen"])} 次）')

    state['trading'] = False
    _run_job({'dragon_shadow_backfill_enabled': True,
              'dragon_shadow_backfill_weekdays_only': True})
    ck(len(state['popen']) == 0,
       f'只交易日跑 + 今天非交易日 → 跳过（实得 {len(state["popen"])} 次）')
    state['trading'] = True

    state['rc'] = 0
    _run_job({'dragon_shadow_backfill_enabled': True})
    ck(len(state['popen']) == 1,
       f'开关开 + 交易日 → 拉起 1 次子进程（实得 {len(state["popen"])} 次）')
    ck(len(state['alert']) == 0, '子进程退出码 0 → 不告警')

    state['rc'] = 7
    _run_job({'dragon_shadow_backfill_enabled': True,
              'dragon_shadow_backfill_notify_on_fail': False})
    ck(len(state['alert']) == 0,
       f'退出码非 0 + 告警开关关 → 只写日志不推企微（实得 {len(state["alert"])} 条）')

    state['rc'] = 7
    _run_job({'dragon_shadow_backfill_enabled': True,
              'dragon_shadow_backfill_notify_on_fail': True})
    ck(len(state['alert']) == 1,
       f'退出码非 0 + 告警开关开 → 推 1 条企微（实得 {len(state["alert"])} 条）')
    if state['alert']:
        _msg, _kw = state['alert'][0]
        ck(_kw.get('source') == 'dragon_shadow_backfill',
           f'告警带 source=dragon_shadow_backfill（实得 {_kw.get("source")}）')
        ck('7' in _msg, '告警文案里带退出码 7，排查不用翻日志')

    # ── [5] 同一坑在 job_db_backup 里复发过一次（2026-12-07 实拍：
    #        03:30 备份线程 NameError: name '_p' is not defined）。
    #        这里用同一套桩把备份的退出监听路径也真跑一遍，防止再漏。
    print('[5] job_db_backup 的退出监听线程同样不能引用未绑定的 _p')
    _bk = SCH._JOB_REGISTRY.get('job_db_backup')
    ck(_bk is not None, '从 _JOB_REGISTRY 取到备份 job 闭包')
    if _bk is not None:
        state['popen'].clear()
        state['alert'].clear()
        state['rc'] = 0
        _bk()
        ck(len(state['popen']) == 1,
           f'备份 job 拉起 1 次子进程（实得 {len(state["popen"])} 次）')
        ck(len(state['alert']) == 0, '备份退出码 0 → 不告警')

        state['popen'].clear()
        state['alert'].clear()
        state['rc'] = 5
        _bk()
        ck(len(state['alert']) == 1,
           f'备份退出码非 0 → 推 1 条企微（实得 {len(state["alert"])} 条，'
           f'0 条说明 _on_exit 又没执行，即 _p 未绑定）')
        if state['alert']:
            _msg, _kw = state['alert'][0]
            ck(_kw.get('source') == 'db_backup_exit',
               f'备份告警带 source=db_backup_exit（实得 {_kw.get("source")}）')
finally:
    subprocess.Popen = _orig_popen
    threading.Thread = _orig_thread
    AT.push_non_stock_alert = _orig_alert
    SCH._dragon_backfill_setting = _orig_setting
    SCH._today_is_trading = _orig_trading
    schedule.clear()

print()
print(f'===== 结果：{len(PASS)} 通过 / {len(FAIL)} 失败 =====')
if FAIL:
    for f in FAIL:
        print(f'  ✗ {f}')
    sys.exit(1)
print('全部通过 ✓')
