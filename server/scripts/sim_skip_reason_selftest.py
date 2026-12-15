"""模拟盘「生成 0 条」原因回显自测（2026-12-15）。

A 方案守边界：
  · 后端只**新增解释字段** skip_reasons，不碰 created/rejected/skipped 与任何下单条件；
  · 前端源码消费该字段并常驻展示，toast 只补一句摘要；
  · 只读复现用内存库副本 + 假行情，绝不写真实 sim_accounts / sim_orders。

跑法：server 目录下 ../.venv/Scripts/python.exe scripts/sim_skip_reason_selftest.py
"""
import asyncio
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.portfolio import trade_sim as T

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PASS, FAIL = [], []


def ck(cond, msg, detail=''):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}" + (f" — {detail}" if detail else ''))


def _mem_db():
    # 生产库只读打开（仓库钩子 R3：自测不得对真库持有可写连接）
    from pathlib import Path
    src_uri = Path(ROOT, 'server', 'gupiao.db').as_uri() + '?mode=ro'
    real = sqlite3.connect(src_uri, uri=True)
    real.row_factory = sqlite3.Row
    mem = sqlite3.connect(':memory:')
    mem.row_factory = sqlite3.Row
    real.backup(mem)
    real.close()

    class Proxy:
        def __init__(self, conn):
            self._c = conn

        def __getattr__(self, name):
            return getattr(self._c, name)

        def close(self):
            pass  # 各调用点会 close，这里保持内存连接不失效

    return mem, Proxy(mem)


def _quote(px):
    return {'priceRaw': px, 'price': px, 'name': '', 'changePercent': 0}


async def _case(name, sources, symbols, quotes, recs=None):
    """在内存副本上跑一次 generate，返回 (result, conn) 供断言；conn 用完要关。"""
    mem, proxy = _mem_db()
    real_quotes, real_conn, real_recs = T._quotes, T.get_db_conn, T.load_daily_recommendations
    T.get_db_conn = lambda *a, **k: proxy

    async def fake_quotes(syms):
        return {s.lower(): _quote(quotes[s.lower()]) for s in syms if s.lower() in quotes}

    T._quotes = fake_quotes
    if recs is not None:
        T.load_daily_recommendations = lambda: recs
    try:
        result = await T.generate_proposals(2, sources, symbols)
        return result, mem
    finally:
        T._quotes, T.get_db_conn, T.load_daily_recommendations = real_quotes, real_conn, real_recs


async def main():
    print('=== A 方案：跳过原因回显 ===')

    # [1] 线上实况复现：四源全选、持仓 0、无代码、行情全空 → 0/0/0，但每条跳过都有解释
    r, mem = await _case('real', ['recommend', 'tomorrow_plan', 'diagnosis', 'screener'], [], {})
    print('  result:', r['created_count'], r['rejected_count'], r['skipped_count'])
    reasons = r['skip_reasons']
    for x in reasons:
        print('    -', x)
    ck(isinstance(reasons, list) and len(reasons) >= 4, '返回新的 skip_reasons 列表且覆盖四条主路径',
       f'{len(reasons)} 条')
    ck(any('竞价关注' in x for x in reasons), '竞价票说明「竞价关注 / 当日不追」',
       next((x for x in reasons if '竞价关注' in x), ''))
    ck(any('明日计划' in x and '未取到行情' in x for x in reasons),
       '明日计划说明持仓 0 且未填代码时不会自行拉行情')
    ck(any('持仓诊断' in x and '无模拟持仓' in x for x in reasons), '诊断说明当前无持仓')
    ck(any('筛选选中' in x and '未填写股票代码' in x for x in reasons), '筛选源说明未填代码')
    ck(r['created_count'] == 0 and r['rejected_count'] == 0 and r['skipped_count'] == 0,
       '原因收集不改变原有 0/0/0 计数（只解释、不动作）')
    mem.close()

    # [2] 今日可用的绕过路径：在「筛选源代码」填计划票代码 → qmap 有行情 → 明日计划照旧生成。
    #     这同时证明 A 方案没把下单条件改掉（B 方案才让本源自己拉行情）。
    quotes = {'sh600171': 25.54, 'sh603203': 41.42}
    r2, mem2 = await _case('with_quotes', ['tomorrow_plan'], ['sh600171', 'sh603203'], quotes)
    ck(r2['created_count'] >= 1, 'qmap 有行情时明日计划仍按原口径生成 pending 单',
       f"created={r2['created_count']}")
    missing = [x for x in r2['skip_reasons'] if '明日计划' in x and '未取到行情' in x]
    ck(not missing or all('1 只未取到行情' in x for x in missing),
       '两只已取到行情的计划票不再报缺失，只剩未填代码的第 3 只', str(missing))
    ck(all(x['source'] == 'tomorrow_plan' for x in r2['created']), '新单来源仍为 tomorrow_plan')
    mem2.close()

    # [3] 数值买价 + 现价高于容差 → 报「不追高」，且不生成
    recs = [{'date': '2026-12-15', 'daily_recommendations': [
        {'symbol': 'sh600000', 'name': '测试票',
         'buySellPoints': {'buy': '10.00', 'sell': '11.00', 'buyTiming': None}}]}]
    r3, mem3 = await _case('above_buy', ['recommend'], [], {'sh600000': 10.50}, recs=recs)
    ck(r3['created_count'] == 0, '现价高于买入参考价时不生成（原口径不变）')
    ck(any('现价高于买入参考价' in x for x in r3['skip_reasons']), '报出「不追高」原因')
    mem3.close()

    # [4] 筛选源填了代码但没行情 → 报「未取到实时行情」
    r4, mem4 = await _case('screener_no_quote', ['screener'], ['sh600000'], {})
    ck(any('筛选选中' in x and '未取到实时行情' in x for x in r4['skip_reasons']),
       '筛选源填代码但行情不可用时有解释')
    mem4.close()

    # [5] 去重跳过与 skip_reasons 是两回事，旧字段不动
    ck('skipped_count' in r and 'rejected_count' in r and 'created_count' in r,
       '原有计数三字段全部保留（前端旧逻辑不破）')

    # [6] 前端与路由接线（静态守卫）
    vue = open(os.path.join(ROOT, 'client-vue', 'src', 'components', 'tabs', 'TabSimTrade.vue'),
               encoding='utf-8').read()
    ck('d.skip_reasons' in vue and 'genHints' in vue, '前端消费 skip_reasons 并在操作区常驻展示')
    ck('未成单原因见下方提示' in vue, 'toast 补一句摘要（不替代常驻区）')
    router = open(os.path.join(ROOT, 'server', 'app', 'api', 'routers', 'sim.py'),
                  encoding='utf-8').read()
    ck('return await _wait_for(' in router, '路由原样返回 generate 字典，新字段无需另接')

    print(f'\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败')
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
