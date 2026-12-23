"""模拟盘卖出推送 + T+1 误拒修复自测（2026-12-22）。

守两件事：
  1. 持仓诊断对「今日买入（T+1 锁定）」的持仓不再生成卖单，更不落 rejected 审计行；
  2. 卖出成交后推企微，文案标题明确写「模拟账户卖出｜…」，含卖价/数量/成本/盈亏/依据。

跑法：server 目录下 python scripts/sim_sell_push_selftest.py
"""
import asyncio
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.portfolio import trade_sim as T
from services.portfolio import sim_sell_push as SP

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PASS, FAIL = [], []


def ck(cond, msg, detail=''):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}" + (f' — {detail}' if detail else ''))


def _mem_db():
    src_uri = Path(ROOT, 'server', 'gupiao.db').as_uri() + '?mode=ro'
    real = sqlite3.connect(src_uri, uri=True)
    real.row_factory = sqlite3.Row
    mem = sqlite3.connect(':memory:')
    mem.row_factory = sqlite3.Row
    real.backup(mem)
    real.close()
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
            pass

    return mem, Proxy(mem)


async def _gen_today_buy(fake_diag):
    """在内存库塞一只今日买入的持仓，跑 diagnosis 生成，返回 (result, mem)。"""
    mem, proxy = _mem_db()
    today = T._today()
    mem.execute(
        "INSERT INTO sim_positions (user_id, symbol, name, shares, cost_price, buy_date, "
        "created_at, updated_at) VALUES (2, 'sh603119', '浙江荣泰', 1100, 72.06, ?, ?, ?)",
        (today, today + ' 11:36:07', today + ' 11:36:07'))
    mem.commit()
    real_q, real_conn, real_diag = T._quotes, T.get_db_conn, T.diagnose_position
    T.get_db_conn = lambda *a, **k: proxy
    T.diagnose_position = fake_diag

    async def fake_quotes(syms):
        out = {}
        for s in syms:
            sl = s.lower()
            out[sl] = {'priceRaw': 71.88, 'price': 71.88, 'changePercent': 0, 'name': '浙江荣泰'}
        return out

    T._quotes = fake_quotes
    try:
        r = await T.generate_proposals(2, ['diagnosis'], [])
        return r, mem
    finally:
        T._quotes, T.get_db_conn, T.diagnose_position = real_q, real_conn, real_diag


async def main():
    print('=== 1. 诊断 reason 解析与文案 ===')
    label, detail, suffix = SP.parse_diagnosis_reason(
        '诊断动作：止盈落袋（浮盈25.9%已达目标14.34，且高风险，建议兑现）；换票模式按清仓执行以腾出名额')
    ck(label == '止盈落袋', '解析止盈标签', label)
    ck('浮盈25.9%已达目标14.34' in detail and '且高风险' in detail, '解析止盈依据', detail)
    ck(suffix == '换票模式按清仓执行以腾出名额', '解析后缀说明', suffix)

    label2, detail2, suffix2 = SP.parse_diagnosis_reason(
        '诊断动作：逆势减仓（防补跌）（大盘下跌+个股红盘+3.5%<5%：板块方向未接入（暂按大盘弱近似），次日补跌概率大（exit_rules 实盘接管））；换票模式按清仓执行以腾出名额')
    ck(label2 == '逆势减仓', '含嵌套括号时标签仍正确', label2)
    ck('exit_rules 实盘接管' in detail2 and suffix2.startswith('换票模式'), '嵌套括号 detail 不截断', detail2)

    order = {'symbol': 'sz002368', 'name': '太极股份', 'proposed_qty': 5600,
             'source': 'diagnosis',
             'reason': '诊断动作：止盈落袋（浮盈25.9%已达目标14.34，且高风险，建议兑现）；换票模式按清仓执行以腾出名额'}
    msg = SP.format_sell_message(order, 17.03, 13.53, '2026-12-22 13:07:36')
    print('  --- 文案 ---')
    for ln in msg.splitlines():
        print('   ', ln)
    ck(msg.startswith('📕 模拟账户卖出｜止盈落袋'), '标题明确写「模拟账户卖出｜止盈落袋」')
    ck('太极股份（002368）' in msg, '含名称与 6 位代码')
    ck('17.03 × 5600 股' in msg and '95,368' in msg, '含卖出价、数量与成交额')
    ck('成本 13.53' in msg and '+25.87%' in msg and '+19,600' in msg, '含成本、盈亏比例与金额')
    ck('依据：浮盈25.9%已达目标14.34，且高风险，建议兑现' in msg, '含止盈依据')
    ck('纯模拟盘记账' in msg, '注明纯模拟')

    mmsg = SP.format_sell_message(
        {'symbol': 'sh603119', 'name': '浙江荣泰', 'proposed_qty': 1100,
         'source': 'manual', 'reason': '手动卖出（按现价）'}, 71.88, 72.06, '2026-12-22 13:10:00')
    ck(mmsg.startswith('📕 模拟账户卖出｜手动卖出'), '手动卖出也有区分标题', mmsg.splitlines()[0])

    print('\n=== 2. 推送走本人通道 ===')
    calls = []

    def fake_send(uid, content, personal=True):
        calls.append((uid, content, personal))
        return {'ok': True, 'via': 'webhook', 'errors': []}

    import services.support.push_channel as PC
    orig_send = PC.send_to_user
    PC.send_to_user = fake_send
    try:
        ok = SP.push_sell_filled(2, order, 17.03, 13.53)
    finally:
        PC.send_to_user = orig_send
    ck(ok is True and len(calls) == 1, '推送调用 send_to_user 一次')
    ck(calls and calls[0][0] == 2 and calls[0][2] is True, '按 user_id 个人通道发送（personal=True）')
    ck(calls and '模拟账户卖出' in calls[0][1], '推送内容含「模拟账户卖出」')

    print('\n=== 3. T+1 锁定持仓不生成卖单（诊断分支提前过滤）===')
    def diag_locked(pos, quote, mc, losers):
        return {'action': 'reduce', 'action_label': '减仓回避', 'detail': '今日炸板',
                'price': 71.88, 'sellable': False, 'locked_reason': 'T+1'}

    r, mem = await _gen_today_buy(diag_locked)
    ck(r['created_count'] == 0, '不生成 pending 卖单', f"created={r['created_count']}")
    ck(r['rejected_count'] == 0, '不生成 rejected 记录', f"rejected={r['rejected_count']}")
    n = mem.execute("SELECT COUNT(*) FROM sim_orders WHERE user_id=2 AND symbol='sh603119'").fetchone()[0]
    ck(n == 0, 'sim_orders 表零新增（审计日志不出现 T+1 已拒绝）', f'rows={n}')
    ck(any('T+1' in x for x in r['skip_reasons']), 'skip_reasons 说明 T+1 跳过',
       next((x for x in r['skip_reasons'] if 'T+1' in x), ''))
    mem.close()

    print('\n=== 4. _add 兜底：即使诊断误标 sellable=True 也不落 rejected ===')
    def diag_claimed_sellable(pos, quote, mc, losers):
        return {'action': 'take_profit', 'action_label': '止盈落袋', 'detail': '测试',
                'price': 71.88, 'sellable': True, 'locked_reason': ''}

    r2, mem2 = await _gen_today_buy(diag_claimed_sellable)
    ck(r2['created_count'] == 0 and r2['rejected_count'] == 0,
       '_add 把 T+1 当跳过而非拒单', f"created={r2['created_count']} rejected={r2['rejected_count']}")
    n2 = mem2.execute("SELECT COUNT(*) FROM sim_orders WHERE user_id=2 AND symbol='sh603119'").fetchone()[0]
    ck(n2 == 0, '兜底路径同样不写 sim_orders', f'rows={n2}')
    ck(r2['skipped_count'] == 1 and any('T+1' in x for x in r2['skip_reasons']),
       '计数记 skipped 且有原因说明', f"skipped={r2['skipped_count']}")
    mem2.close()

    print('\n=== 5. 接线守卫 ===')
    src = open(os.path.join(ROOT, 'server', 'services', 'portfolio', 'trade_sim.py'),
               encoding='utf-8').read()
    ck(src.count('await _notify_sell_filled(') == 2, 'manual_sell 与 execute_sim 两处成交后均调用推送')
    ck("not d.get('sellable', True)" in src, '诊断分支检查 sellable')
    ck("err.startswith('T+1')" in src, '_add 对 T+1 做跳过兜底')

    print(f'\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败')
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
