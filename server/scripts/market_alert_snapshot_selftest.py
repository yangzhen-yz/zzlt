"""market_alert_snapshot_selftest.py - 守「大盘风险数据快照」与「预警推送」分离（2026-12-04）

起因：用户 17:18 截图问「为什么这里还是上午 10:30 的快照」。查证：今天 5 次扫描
（09:35/10:00/10:30/13:05/14:00）全跑了，13:05/14:00 子进程 rc=0、评分回落到阈值下；
但 `run_scheduled_market_alert()` 旧写法只在 `risk>=40 and status!='safe'` 时写文件，
否则只 print「暂无预警」——既不更新也不清除，10:30 的 72 一直挂到晚上。行动台虽然
把它降级成「非此刻、不作行动依据」，数字本身仍在误导。

修法：文件现在代表**最近一次扫描的真实盘面**（每次都写 `riskScore`/`savedAt`），
另写 `alert` 布尔表示这次是否达阈值；前端推送只看 `alert`，不再拿 `riskScore>=40`
反推。这份自测钉四层：
  1. 高风险写 alert=on、prediction 在；
  2. 低风险**覆盖**旧快照、alert=off、prediction 清空（不再挂旧高分/旧行动文案）；
  3. 阈值边界（达分但 safe、未达分但 danger 都不算预警）；
  4. 接线守卫：后端 `save_market_alert()` 不在 if 分支里（AST）、前端以 `alert` 判推送。
不联网、不碰业务库：扫描函数与数据文件路径都换成桩/临时文件。
"""
import ast
import asyncio
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.strategy import market as M  # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'✓' if cond else '✗'}] {msg}")


_orig_file = M._ALERT_FILE
_orig_predict = M.predict_market_risk
_fd, _tmp = tempfile.mkstemp(suffix='.json')
os.close(_fd)
M._ALERT_FILE = _tmp


def _run(score, status, prediction=None):
    async def _fake():
        return {'riskScore': score, 'predictStatus': status,
                'prediction': prediction or {}, 'signals': {}, 'details': {}}
    M.predict_market_risk = _fake
    asyncio.run(M.run_scheduled_market_alert())
    with open(_tmp, encoding='utf-8') as fh:
        return json.load(fh)


try:
    print('[1] 高风险扫描：真实快照 + alert=on + prediction 保留')
    a = _run(72, 'danger', {'title': '紧急', 'action': '清仓'})
    ck(a.get('riskScore') == 72, f'riskScore 落真实值 72（实得 {a.get("riskScore")}）')
    ck(a.get('alert') is True, 'alert=on（达阈值，前端可弹）')
    ck(a.get('prediction', {}).get('title') == '紧急', '高风险时 prediction 带行动文案')
    ck(bool(a.get('savedAt')) and bool(a.get('date')), '带 savedAt/date，页面能显示扫描时刻')

    print('\n[2] 低风险扫描：覆盖旧高分快照，alert=off（本次修复的核心反证）')
    b = _run(25, 'safe', {'title': '旧文案', 'action': '旧动作'})
    ck(b.get('riskScore') == 25,
       f'旧 72 被真实低分 25 覆盖（实得 {b.get("riskScore")}）——旧写法这里会停在 72')
    ck(b.get('alert') is False, 'alert=off（不弹预警）')
    ck(b.get('prediction') == {},
       f'低风险不留旧行动文案（实得 {b.get("prediction")}）——防止低分配旧命令')
    ck(b.get('savedAt') != a.get('savedAt'), 'savedAt 更新到最近一次扫描，不再停在上午')

    print('\n[3] 阈值边界：分与状态必须同时满足')
    c = _run(40, 'safe', {'title': 'x'})
    ck(c.get('alert') is False, '评分达 40 但 predictStatus=safe → 不算预警')
    d = _run(39, 'danger', {'title': 'x'})
    ck(d.get('alert') is False, '评分 39 未达阈值 → 不算预警')
    ck(d.get('riskScore') == 39, '未达阈值也照样写真实评分（数据快照不与推送绑死）')

    print('\n[4] 后端接线：save 每次扫描都执行，不受 if 门控')
    src = open(os.path.join(os.path.dirname(__file__), '..', 'services', 'strategy', 'market.py'),
               encoding='utf-8').read()
    tree = ast.parse(src)
    fn = next((n for n in tree.body
               if isinstance(n, ast.AsyncFunctionDef) and n.name == 'run_scheduled_market_alert'), None)
    ck(fn is not None, '找到 run_scheduled_market_alert 函数体')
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
    ck(bool(paths), '函数体里真的调用了 save_market_alert')
    ck(any('If' not in p for p in paths),
       f'至少一处 save 不在 if 分支里（实得路径 {paths}）——旧写法只在 if 里 save，会挂旧快照')
    ck("'alert': is_alert" in src, '写出的快照带 alert 字段')

    print('\n[5] 前端接线：推送只看 alert，不再拿 riskScore 反推')
    app_src = open(os.path.join(os.path.dirname(__file__), '..', '..', 'client-vue', 'src', 'App.vue'),
                   encoding='utf-8').read()
    ck('const shouldAlert = alert.alert === undefined' in app_src,
       '前端以 alert 字段为判据，并对无该字段的旧文件兼容')
    ck('if (!shouldAlert) return' in app_src, 'alert=off 时直接不推送')
    ck('if (alert.riskScore >= 40) {' not in app_src,
       '不再有「riskScore>=40 就推」的旧分支——那会把低分快照误当预警')
finally:
    M._ALERT_FILE = _orig_file
    M.predict_market_risk = _orig_predict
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
