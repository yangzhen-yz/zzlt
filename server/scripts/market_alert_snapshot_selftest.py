"""market_alert_snapshot_selftest.py - 守大盘风险「盘中每次写快照，盘后不动」（2026-12-04）

用户口径（原话）：「盘中实时更新，盘后显示收盘前的不就行了」。落到实现：
  - 盘中 5 个时点（09:35/10:00/10:30/13:05/14:00）每次都把真实评分/时刻写进
    `market_alert.json`，所以 14:00 的回落值会盖掉 10:30 的高分；
  - 盘后/周末不跑、一个字都不写（`_in_market_hours` 闸），文件自然停在收盘前那次；
  - 诊断结果带 `alert` 字段（该次是否达阈值），前端弹窗只看它 —— 低风险照写照显示、
    但不弹「风险 25」这种没意义的窗。
历史教训：12-04 曾经只在达阈值时写（低风险不写不清），10:30 的 72 挂到 17:18；
后来改成每次都写、却少了一道盘后闸，手工验证时把盘中快照冲成 0。这份自测两头都守。
不联网、不碰业务库：扫描函数与数据文件路径都换成桩/临时文件。
"""
import ast
import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.strategy import market as M  # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'✓' if cond else '✗'}] {msg}")


_orig_file = M._ALERT_FILE
_orig_predict = M.predict_market_risk
_orig_hours = M._in_market_hours
_fd, _tmp = tempfile.mkstemp(suffix='.json')
os.close(_fd)
M._ALERT_FILE = _tmp


def _run(score, status, prediction=None):
    async def _fake():
        return {'riskScore': score, 'predictStatus': status,
                'prediction': prediction or {}, 'signals': {}, 'details': {}}
    M.predict_market_risk = _fake
    M._in_market_hours = lambda: True          # 强制按盘中跑
    asyncio.run(M.run_scheduled_market_alert())
    with open(_tmp, encoding='utf-8') as fh:
        return json.load(fh)


try:
    print('[1] `_in_market_hours` 与盘中判据同口径（周末/午休/盘后都不算）')
    for dt, want in [
        (datetime(2026, 12, 4, 9, 29), False),   # 开盘前
        (datetime(2026, 12, 4, 9, 30), True),    # 与生产内嵌判据同口径：9 点整点起算
        (datetime(2026, 12, 4, 9, 35), True),    # 第一次扫描
        (datetime(2026, 12, 4, 10, 30), True),   # 截图那次
        (datetime(2026, 12, 4, 12, 0), False),   # 午休
        (datetime(2026, 12, 4, 14, 0), True),    # 最后一次扫描
        (datetime(2026, 12, 4, 15, 1), False),   # 收盘后
        (datetime(2026, 12, 5, 10, 0), False),   # 周六
        (datetime(2026, 12, 6, 10, 0), False),   # 周日
    ]:
        got = M._in_market_hours(dt)
        ck(got is want, f'{dt:%m-%d %H:%M} 盘中={want}（实得 {got}）')

    print('\n[2] 盘中每次扫描都写真实快照')
    a = _run(72, 'severe_danger', {'title': '紧急', 'action': '清仓'})
    ck(a.get('riskScore') == 72, f'高风险写真实值 72（实得 {a.get("riskScore")}）')
    ck(a.get('alert') is True, 'alert=on（达阈值，可弹窗）')
    ck(a.get('prediction', {}).get('title') == '紧急', '达阈值时 prediction 带行动文案')
    ck(bool(a.get('savedAt')) and bool(a.get('date')), '带扫描时刻，页面可显示「14:00 的快照」')

    print('\n[3] 低风险也写，盖掉旧高分（这正是用户要的「显示最后一次」）')
    b = _run(25, 'safe', {'title': '旧文案'})
    ck(b.get('riskScore') == 25,
       f'旧 72 被 14:00 的低分 25 覆盖（实得 {b.get("riskScore")}）')
    ck(b.get('alert') is False, 'alert=off（不弹窗，但页面照显示 25）')
    ck(b.get('prediction') == {},
       f'低风险不留旧行动文案（实得 {b.get("prediction")}）——防低分配旧「立即清仓」')
    ck(b.get('savedAt') != a.get('savedAt'), 'savedAt 更新到最后一次扫描时刻')

    print('\n[4] 盘后/周末一个字都不写，保留收盘前最后一次')
    before = open(_tmp, encoding='utf-8').read()
    calls = {'n': 0}

    def _marked(*a_, **kw):
        calls['n'] += 1

    M.save_market_alert = _marked
    M.predict_market_risk = _orig_predict          # 真实函数，盘后会返回 0
    M._in_market_hours = lambda: False
    asyncio.run(M.run_scheduled_market_alert())
    ck(calls['n'] == 0, f'盘后不调用 save（实得 {calls["n"]} 次）')
    ck(open(_tmp, encoding='utf-8').read() == before,
       '盘后调用后文件逐字不变（收盘前那份 25 完好）')

    print('\n[5] 阈值边界：分与状态必须同时满足')
    M.save_market_alert = _orig_file and M.save_market_alert  # 占位，下面 _run 会用真 save
    M.save_market_alert = lambda d: None
    # 用 _run 的桩路径复核字段，再单独验 alert 判定
    for score, status, want in [(40, 'safe', False), (39, 'danger', False), (40, 'danger', True)]:
        async def _fake(score=score, status=status):
            return {'riskScore': score, 'predictStatus': status, 'prediction': {}, 'signals': {}, 'details': {}}
        M.predict_market_risk = _fake
        M._in_market_hours = lambda: True
        captured = {}
        M.save_market_alert = lambda d: captured.update(d)
        asyncio.run(M.run_scheduled_market_alert())
        ck(captured.get('alert') is want,
           f'评分 {score}/状态 {status} → alert={want}（实得 {captured.get("alert")}）')

    print('\n[6] 接线守卫：后端 save 不受 if 门控、前端弹窗只看 alert')
    src = open(os.path.join(os.path.dirname(__file__), '..', 'services', 'strategy', 'market.py'),
               encoding='utf-8').read()
    tree = ast.parse(src)
    fn = next((n for n in tree.body
               if isinstance(n, ast.AsyncFunctionDef) and n.name == 'run_scheduled_market_alert'), None)
    ck(fn is not None, '找到 run_scheduled_market_alert')
    paths = []

    def _walk(node, path):
        for child in ast.iter_child_nodes(node):
            here = path + (type(child).__name__,)
            if (isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
                    and child.func.id == 'save_market_alert'):
                paths.append(here)
            _walk(child, here)

    if fn:
        _walk(fn, ())
    ck(any('If' not in p for p in paths),
       f'save 不在 if 分支里（实得 {paths}）——否则低风险又不写，旧分继续挂着')
    ck("'alert': is_alert" in src, '写出的快照带 alert 字段')
    ck("if not _in_market_hours()" in src, '有盘后闸，盘后一个字都不写')

    app_src = open(os.path.join(os.path.dirname(__file__), '..', '..', 'client-vue', 'src', 'App.vue'),
                   encoding='utf-8').read()
    ck('const shouldAlert = alert.alert === undefined' in app_src,
       '前端以 alert 判弹窗，并兼容旧文件')
    ck('if (!shouldAlert) return' in app_src, 'alert=off 时不弹窗')
finally:
    M._ALERT_FILE = _orig_file
    M.predict_market_risk = _orig_predict
    M._in_market_hours = _orig_hours
    try:
        os.unlink(_tmp)
    except OSError:
        pass

print()
print(f'===== 结果：{len(PASS)} 通过 / {len(FAIL)} 失败 =====')
if FAIL:
    for f in FAIL:
        print(f'  ✗ {f}')
    sys.exit(1)
print('全部通过 ✓')
