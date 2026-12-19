"""模拟盘「生成 0 条」原因回显自测（2026-12-15）。

A 方案守边界：
  · 后端只**新增解释字段** skip_reasons，不碰 created/rejected/skipped 与任何下单条件；
  · 前端源码消费该字段并常驻展示，toast 只补一句摘要；
  · 只读复现用内存库副本 + 假行情，绝不写真实 sim_accounts / sim_orders。

跑法：server 目录下 ../.venv/Scripts/python.exe scripts/sim_skip_reason_selftest.py
"""
import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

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
    # 2026-12-19：夹具归一化。生产库会随交易日变化（12-18 成交后持仓 3 只、有历史单），
    # 而本文件的断言是「空仓、无历史单」口径——不清掉就会在真实成交后假红（实测 4 项失败）。
    # 只动内存副本，生产库是只读打开。
    mem.execute('DELETE FROM sim_positions WHERE user_id=2')
    mem.execute('DELETE FROM sim_orders WHERE user_id=2')
    mem.execute('UPDATE sim_accounts SET cash=1000000, day_start_value=1000000, day_start_date=? '
                'WHERE user_id=2', (T._today(),))
    mem.commit()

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


async def _case(name, sources, symbols, quotes, recs=None, prep=None):
    """在内存副本上跑一次 generate，返回 (result, conn) 供断言；conn 用完要关。

    prep(conn)：可选，在生成前往内存副本里塞夹具数据（如满仓持仓）。
    """
    mem, proxy = _mem_db()
    if prep is not None:
        prep(mem)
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
    #     2026-12-19：推荐记录改用固定夹具（竞价票），不再依赖生产库当天推荐是不是涨停票。
    auction_recs = [{'date': '2026-12-15', 'daily_recommendations': [
        {'symbol': 'sh600877', 'name': '电科芯片', 'price': '10.00',
         'buySellPoints': {'buy': '竞价关注', 'sell': '竞价关注',
                           'buyTiming': {'type': 'auction'}}}]}]
    r, mem = await _case('real', ['recommend', 'tomorrow_plan', 'diagnosis', 'screener'], [], {},
                         recs=auction_recs)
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
    #     2026-12-17：focus 每天换票，代码动态从库里取，别再写死导致随交易日假红。
    import sqlite3 as _sq
    _c = _sq.connect(Path(ROOT, 'server', 'gupiao.db').as_uri() + '?mode=ro', uri=True)
    _fj = _c.execute('SELECT focus_json FROM daily_market_reviews ORDER BY review_date DESC LIMIT 1').fetchone()
    _c.close()
    _focus = json.loads(_fj[0]) if _fj and _fj[0] else []
    plan_items = [f for f in _focus if f.get('code') and f.get('tomorrowPlan')][:2]
    plan_syms = [f['code'].lower() for f in plan_items]
    quotes = {}
    for f in plan_items:
        plan = f.get('tomorrowPlan') or {}
        lo, hi = float(plan.get('buyLow') or 0), float(plan.get('buyHigh') or 0)
        quotes[f['code'].lower()] = (lo + hi) / 2 if hi > 0 else 10.0   # 落在买入区间内才生成
    r2, mem2 = await _case('with_quotes', ['tomorrow_plan'], plan_syms, quotes)
    ck(r2['created_count'] >= 1, 'qmap 有行情时明日计划仍按原口径生成 pending 单',
       f"created={r2['created_count']} syms={plan_syms}")
    missing = [x for x in r2['skip_reasons'] if '明日计划' in x and '未取到行情' in x]
    ck(not missing or all(f'{len(_focus)-len(plan_syms)} 只未取到行情' in x for x in missing),
       f'已取到行情的 {len(plan_syms)} 只不再报缺失，只剩其余计划票', str(missing))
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

    # [7] 2026-12-17 现价锚口径：模塑科技场景，推荐时现价 18.39、低吸买价 17.93、卖价 19.49。
    #     默认容忍 5% → 触发上限 19.31；+7%(19.09) 应买，+10%(19.62) 不买。
    live_rec = [{'date': '2026-12-17', 'daily_recommendations': [
        {'symbol': 'sz000700', 'name': '模塑科技', 'price': '18.39',
         'buySellPoints': {'buy': '17.93', 'sell': '19.49', 'buyTiming': None}}]}]
    cfg_now = T.recommend_buy_cfg()
    ck(cfg_now['live'] is True and abs(cfg_now['tol'] - 0.05) < 1e-9,
       '现价锚默认开、容忍 5%', str(cfg_now))
    r7, mem7 = await _case('live_anchor_buy', ['recommend'], [], {'sz000700': 19.09}, recs=live_rec)
    ck(r7['created_count'] == 1, '现价锚口径：+7% 回落（19.09≤19.31）生成买单',
       f"created={r7['created_count']}")
    ck(r7['created'][0]['source'] == 'recommend' and abs(r7['created'][0]['price'] - 19.09) < 1e-6,
       '成交建议价取实时价（19.09），不是低吸买价')
    mem7.close()
    r8, mem8 = await _case('live_anchor_skip', ['recommend'], [], {'sz000700': 19.62}, recs=live_rec)
    ck(r8['created_count'] == 0, '现价锚口径：封板 +10%（19.62>19.31）不买（有限追高有上限）',
       f"created={r8['created_count']}")
    ck(any('现价锚' in x for x in r8['skip_reasons']), '超价原因写明「现价锚」新口径',
       next((x for x in r8['skip_reasons'] if '现价锚' in x), ''))
    mem8.close()

    # [9] 一键回退：关掉开关后逐字节回到原低吸口径（+7% 不买）
    old_live = T._flag
    T._flag = lambda name, default: False if name == 'sim_recommend_live_anchor' else old_live(name, default)
    try:
        ck(T.recommend_buy_cfg()['live'] is False, '开关关掉后 live=False')
        r9, mem9 = await _case('legacy_anchor', ['recommend'], [], {'sz000700': 19.09}, recs=live_rec)
        ck(r9['created_count'] == 0, '回退口径：+7%（19.09>17.93×1.03）不买，改造前行为不变',
           f"created={r9['created_count']}")
        ck(any('买入参考价' in x for x in r9['skip_reasons']), '回退时原因仍用旧文案（不冒充追高口径）')
        mem9.close()
    finally:
        T._flag = old_live

    # [11] 2026-12-19：满仓（SIM_MAX_HOLD=3）时 recommend 分支也要给出原因。
    #      原来 `_cap_reached` 直接 continue，满仓点生成返回 created=0 且 skip_reasons 为空。
    def _prep_full(conn):
        for i, sym in enumerate(('sh600001', 'sh600002', 'sh600003')):
            conn.execute(
                "INSERT INTO sim_positions (user_id, symbol, name, shares, cost_price, "
                "buy_date, created_at, updated_at) VALUES (2, ?, ?, 100, 10.0, "
                "'2026-12-01', '2026-12-01 10:00:00', '2026-12-01 10:00:00')",
                (sym, f'满仓票{i}'))
        conn.commit()

    r11, mem11 = await _case('cap_full', ['recommend'], [], {'sz000700': 18.76},
                             recs=live_rec, prep=_prep_full)
    ck(r11['created_count'] == 0, '满仓时不再生成新买单', f"created={r11['created_count']}")
    ck(any('最大持仓上限' in x for x in r11['skip_reasons']),
       '满仓时给出「已达最大持仓上限」原因', str(r11['skip_reasons']))
    mem11.close()

    # [10] 现价缺失/非法时退回低吸口径，绝不把文字当数值
    bad_rec = [{'date': '2026-12-17', 'daily_recommendations': [
        {'symbol': 'sz000700', 'name': '模塑科技', 'price': '竞价关注',
         'buySellPoints': {'buy': '17.93', 'sell': '19.49', 'buyTiming': None}}]}]
    r10, mem10 = await _case('bad_anchor', ['recommend'], [], {'sz000700': 19.09}, recs=bad_rec)
    ck(r10['created_count'] == 0, '现价字段非法时退回低吸口径，不误买',
       f"created={r10['created_count']}")
    mem10.close()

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
