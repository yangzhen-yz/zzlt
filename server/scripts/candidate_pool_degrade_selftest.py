"""候选池"禁静默降级"回归自测（2026-12-25）。

起因
----
外部评审指出"依赖声明不完整会在干净环境静默降级"。落到本仓最实的那个例子是
候选池：`services/pick/candidate_pool.py` 里 `import pandas` 失败时，
原来只 print 一行「无 pandas，跳过海选（退回热搜池）」就 return [] ——
**推荐入口从"全市场海选"缩回"人气榜"，口径变了，但除了日志没人知道**。
这与 2026-10-15"因子权重学习崩 40 天"是同一类事故：看起来一切正常，
其实是能力悄悄少了大半。

这次改造把它变成可观测的：
  · `build_pool` 每跑一次都记下结局（正常 / 退化了 / 为什么退化）；
  · "正常 → 降级"的**翻转那一刻**推一次告警（限频通道每日上限 2 次，
    与写锁/自愈等真故障告警共用配额，不会刷屏）；
  · `load_pool` 另记一份"消费方实际拿到的池子有多旧"（过期/缺失也算降级，
    但**不推告警** —— 周末与节假日会白烧掉配额）；
  · `/api/candidate-pool/status` 可读。

守八件事：
  1. 记状态：'ok' 不算降级；'pandas_missing' / 'kline_stale' / 'exception' 等算降级；
  2. 降级必须带原因和可执行提示（`reasonText`）；
  3. **翻转才告警**：连续降级不重复推（每日配额是有限的）；
  4. 恢复正常后降级标记要清掉，下次再坏还能再告警；
  5. 真没有 pandas 时 `build_pool` 返回空池**并**把原因记成 'pandas_missing'；
  6. 日K不新时记成 'kline_stale'（不是笼统的"空池"）；
  7. `load_pool` 在临时库上分别复现"无池记录 / 池子过期 / 池子正常"三条；
  8. `load_pool` 的降级**不告警**（配额不能被周末烧光）。

跑法：server 目录下 python scripts/candidate_pool_degrade_selftest.py
（**只读 + 临时库**：不碰生产 gupiao.db，不写生产库）
"""
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.pick import candidate_pool as CP

PASS, FAIL = [], []


def ck(cond, msg, detail=''):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}" + (f' — {detail}' if detail else ''))


def _reset_state():
    """把两个状态字典复位，保证自测之间互不污染。"""
    with CP._LOCK:
        CP._RUN_STATE.update({
            'ts': 0.0, 'ok': False, 'degraded': False, 'reason': '', 'detail': '',
            'poolDate': '', 'poolSize': 0, 'fallback': '', 'degradedSince': 0.0,
            'alerted': False, 'runs': 0, 'degradeCount': 0, 'alertedAt': 0.0,
        })
        CP._LOAD_STATE.update({
            'ts': 0.0, 'ok': False, 'degraded': False, 'reason': '', 'detail': '',
            'poolDate': '', 'poolSize': 0, 'ageDays': None, 'fallback': '', 'runs': 0,
        })


class _AlertSpy:
    """截住告警：记下每次推送的文本与次数，不真的发企微。"""

    def __init__(self):
        self.calls = []

    def __call__(self, text, source=None, sender=None):
        self.calls.append({'text': text, 'source': source})
        return True

    def install(self):
        from services.ops import alert_throttle
        self._saved = alert_throttle.push_non_stock_alert
        alert_throttle.push_non_stock_alert = self
        return self

    def restore(self):
        from services.ops import alert_throttle
        alert_throttle.push_non_stock_alert = self._saved


class _BlockPandas:
    """让 `import pandas` 真的抛 ImportError（模拟干净环境没装 pandas）。"""

    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'pandas' or fullname.startswith('pandas.'):
            raise ImportError('blocked by candidate_pool_degrade_selftest')
        return None


def _without_pandas(fn):
    blocker = _BlockPandas()
    saved = {k: v for k, v in sys.modules.items()
             if k == 'pandas' or k.startswith('pandas.')}
    for k in list(saved):
        del sys.modules[k]
    sys.meta_path.insert(0, blocker)
    try:
        return fn()
    finally:
        sys.meta_path.remove(blocker)
        sys.modules.update(saved)


def main():
    print('候选池禁静默降级自测')
    spy = _AlertSpy().install()
    try:
        _reset_state()

        # ---- 1. 记状态：正常不算降级 ----
        CP._record_run('ok', False, '', pool_date='2026-12-24', pool_size=30)
        info = CP.last_run_info()
        ck(info['build']['ok'] is True, '① 正常跑完记为 ok',
           f"reason={info['build']['reason']}")
        ck(info['build']['degraded'] is False, '① 正常跑完不算降级')
        ck(info['degraded'] is False, '① 顶层 degraded=False')

        # ---- 2. 降级要带原因与可执行提示 ----
        CP._record_run('pandas_missing', True, 'ImportError: No module named pandas',
                       fallback='热搜池')
        info = CP.last_run_info()
        ck(info['degraded'] is True, '② 降级后顶层 degraded=True')
        ck(info['build']['reason'] == 'pandas_missing', '② 降级原因写进状态',
           info['build']['reason'])
        ck(bool(info['reasonText']) and 'pip install' in info['reasonText'],
           '② 降级带可执行提示', info['reasonText'][:60])
        ck(info['build']['degradedSince'] > 0, '② 降级起始时间已记')

        # ---- 3. 翻转才告警 ----
        n_after_first = len(spy.calls)
        ck(n_after_first == 1, '③ 第一次进降级推了 1 次告警', f'{n_after_first} 次')
        CP._record_run('kline_stale', True, '日K落后', fallback='热搜池')
        ck(len(spy.calls) == n_after_first, '③ 连续降级不重复告警',
           f'{len(spy.calls)} 次')
        ck(spy.calls[0]['source'] == 'candidate_pool_degrade',
           '③ 告警 source 独立', str(spy.calls[0]['source']))
        ck('热搜池' in spy.calls[0]['text'], '③ 告警文本点明退回哪个口径')

        # ---- 4. 恢复后清标记 ----
        CP._record_run('ok', False, '', pool_date='2026-12-24', pool_size=30)
        info = CP.last_run_info()
        ck(info['degraded'] is False, '④ 恢复正常后降级标记清掉')
        ck(info['build']['degradedSince'] == 0.0, '④ 恢复后降级起始时间归零')
        CP._record_run('pandas_missing', True, '又坏了', fallback='热搜池')
        ck(len(spy.calls) == n_after_first + 1, '④ 再次坏掉还能再告警一次',
           f'{len(spy.calls)} 次')

        # ---- 5. 真没有 pandas：build_pool 返回空池并记下真因 ----
        _reset_state()
        saved_enabled = CP.CANDIDATE_POOL_ENABLED
        CP.CANDIDATE_POOL_ENABLED = True
        try:
            pool = _without_pandas(lambda: CP.build_pool(persist=False))
        finally:
            CP.CANDIDATE_POOL_ENABLED = saved_enabled
        info = CP.last_run_info()
        ck(pool == [], '⑤ 无 pandas 时返回空池（不抛异常）')
        ck(info['build']['reason'] == 'pandas_missing', '⑤ 原因记成 pandas_missing',
           info['build']['reason'])
        ck(info['build']['fallback'] == '热搜池', '⑤ 降级口径写明退回热搜池',
           str(info['build']['fallback']))

        # ---- 6. 日K不新：记 kline_stale 而不是笼统"空池" ----
        _reset_state()
        saved_fresh = CP.pool_is_fresh
        CP.pool_is_fresh = lambda: {'ok': False, 'latest': '2026-12-10', 'expected': '2026-12-24',
                                    'coverage': 0.5, 'covered': 500, 'universe': 1000}
        try:
            pool = CP.build_pool(persist=False)
        finally:
            CP.pool_is_fresh = saved_fresh
        info = CP.last_run_info()
        ck(pool == [], '⑥ 日K不新时返回空池')
        ck(info['build']['reason'] == 'kline_stale', '⑥ 原因记成 kline_stale',
           info['build']['reason'])

        # ---- 7. load_pool：临时库上复现三条 ----
        from db import database as _db
        origin = _db.current_db_path()
        tmp_db = os.path.join(tempfile.mkdtemp(prefix='cp_degrade_'), 'tmp.db')
        try:
            _db.use_db_path(tmp_db)
            _reset_state()
            n_before_load = len(spy.calls)
            rows = CP.load_pool()
            info = CP.last_run_info()
            ck(rows == [], '⑦ 库里没池记录时返回空')
            ck(info['load']['reason'] == 'pool_missing', '⑦ 原因记成 pool_missing',
               info['load']['reason'])

            # 造一条 6 天前的池记录 → 过期
            old = (datetime.now() - timedelta(days=6)).strftime('%Y-%m-%d')
            conn = sqlite3.connect(tmp_db)
            conn.execute(CP._DDL)
            conn.execute('INSERT OR REPLACE INTO daily_candidate_pool '
                         '(pool_date,symbol,source,r20,rank_pct,created_at) VALUES (?,?,?,?,?,?)',
                         (old, 'sh600000', 'pool', 12.3, 99.0, old))
            conn.commit()
            conn.close()
            rows = CP.load_pool()
            info = CP.last_run_info()
            ck(rows == [], '⑦ 6 天前的池视为过期不用')
            ck(info['load']['reason'] == 'pool_expired', '⑦ 原因记成 pool_expired',
               info['load']['reason'])

            # 今天造一条 → 正常
            today = datetime.now().strftime('%Y-%m-%d')
            conn = sqlite3.connect(tmp_db)
            conn.execute('INSERT OR REPLACE INTO daily_candidate_pool '
                         '(pool_date,symbol,source,r20,rank_pct,created_at) VALUES (?,?,?,?,?,?)',
                         (today, 'sh600000', 'pool', 12.3, 99.0, today))
            conn.commit()
            conn.close()
            rows = CP.load_pool()
            info = CP.last_run_info()
            ck(len(rows) == 1, '⑦ 当天的池正常读出', f'{len(rows)} 条')
            ck(info['load']['ok'] is True and info['load']['degraded'] is False,
               '⑦ 正常读到池不算降级')
        finally:
            _db.use_db_path(origin)

        # ---- 8. load_pool 的降级不告警 ----
        ck(len(spy.calls) == n_before_load,
           '⑧ load_pool 的降级没有额外推告警（配额不能被周末烧光）',
           f'{len(spy.calls)} 次')

        # ---- 9. 接口读得到 ----
        info = CP.last_run_info()
        ck('build' in info and 'load' in info, '⑨ 状态里同时有 build / load 两份')
        ck('tsText' in info['build'], '⑨ 状态带可读时间')
    finally:
        spy.restore()

    print(f'\n通过 {len(PASS)} / {len(PASS) + len(FAIL)}')
    if FAIL:
        for m in FAIL:
            print(f'  [FAIL] {m}')
        sys.exit(1)


if __name__ == '__main__':
    main()
