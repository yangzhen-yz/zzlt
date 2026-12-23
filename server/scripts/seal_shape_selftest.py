"""seal_shape_selftest.py - 守「形态标注与形态统计」这条线（2026-12-22）

这条自测守四件事：
  [1] `classify_shape` 四态判定正确（含创业板 20% 板幅、涨停价四舍五入到分、eps 容差）；
  [2] 一字买不到与收盘封死不混淆（一字优先判）；盘中封板在 15:00 前单独标；
  [3] `aggregate_by_shape` 纯函数：笔数/胜率/均值/按日聚类 t 与手算一致，
      持仓中（ret=None）的笔不计入分档；
  [4] `forward_stats` 样本不足时**明说未裁决**，不拿样本内的数冒充前向证据；
      且形态模块**只读**（不写任何业务表）。

只读两个 SQLite 库（影子表）与纯函数，不联网、不写任何业务表。
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.pick import rec_sim          # noqa: E402
from services.pick import rec_sim_live     # noqa: E402
from services.pick import seal_shape       # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'✓' if cond else '✗'}] {msg}")


print('[1] 四态判定（收盘封死 / 触板未封住 / 未触板 / 一字买不到）')
CS = rec_sim.classify_shape
EPS = rec_sim.REC_SIM_BOARD_EPS
ck(CS(11.00, 10.50, 11.00, 10.00, '600000') == rec_sim.SHAPE_SEALED,
   '收盘封死：最高=收盘=涨停价、盘中开过板')
ck(CS(11.00, 10.99, 11.00, 10.00, '600000') == rec_sim.SHAPE_SEALED,
   '收盘封死：最低只差半分（eps 内）仍算封死')
ck(CS(11.00, 10.50, 10.80, 10.00, '600000') == rec_sim.SHAPE_ZHABAN,
   '触板未封住：摸过涨停价但收盘没封住（炸板）')
ck(CS(10.80, 10.20, 10.50, 10.00, '600000') == rec_sim.SHAPE_NONE,
   '未触板：全天最高都没到涨停价')
ck(CS(11.00, 11.00, 11.00, 10.00, '600000') == rec_sim.SHAPE_YIZI,
   '一字买不到：最低价就贴着涨停价（优先于封死）')
ck(CS(24.00, 23.50, 24.00, 20.00, '300001') == rec_sim.SHAPE_SEALED,
   '创业板 20% 板幅：收盘封死')
ck(CS(24.00, 23.50, 23.60, 20.00, '300001') == rec_sim.SHAPE_ZHABAN,
   '创业板 20% 板幅：触板未封住')
ck(CS(0, 0, 0, 0, '600000') == rec_sim.SHAPE_NONE,
   '缺前收 → 判未触板（不编形态、不抛错）')


print('[2] 盘中标签与一字优先不混')
base = {'symbol': 'sh600000', 'name': '测试', 'price': 10.0, 'score': 70,
        'change_percent': 10.0, 'mode': 'open'}
quote = {'tradeDate': '2026-12-22', 'priceRaw': 11.0, 'prevCloseRaw': 10.0,
         'lowRaw': 10.5, 'highRaw': 11.0, 'changePercent': 10.0,
         'open': 10.2, 'price': 11.0}
r1 = rec_sim_live.classify_today_rec(base, quote, '14:30', '2026-12-22')
ck(r1.get('shape') == '盘中封板', '盘中（14:30）封在涨停价 → 标盘中封板而非收盘形态')
quote2 = dict(quote, priceRaw=10.8, highRaw=11.0)
r2 = rec_sim_live.classify_today_rec(base, quote2, '14:30', '2026-12-22')
ck(r2.get('shape') == '盘中触板', '盘中摸过涨停又掉下来 → 标盘中触板（收盘前还可能封回去）')
r3 = rec_sim_live.classify_today_rec(base, quote, '15:30', '2026-12-22')
ck(r3.get('shape') == rec_sim.SHAPE_SEALED, '15:00 之后才用收盘形态收盘封死')
quote3 = dict(quote, lowRaw=11.0, priceRaw=11.0, highRaw=11.0)
r4 = rec_sim_live.classify_today_rec(base, quote3, '15:30', '2026-12-22')
ck(r4.get('shape') == rec_sim.SHAPE_YIZI and r4.get('status') == 'yizi_skip',
   '一字：形态标一字买不到且状态仍是剔除')
r5 = rec_sim_live.classify_today_rec(base, None, '10:00', '2026-12-22')
ck(r5.get('shape') is None, '没行情 → 形态留空（不编形态）')


print('[3] 分档统计（纯函数）与手算一致')
rows = [
    {'shape': '收盘封死', 'ret': 3.0, 'buyDate': '2026-01-01'},
    {'shape': '收盘封死', 'ret': -1.0, 'buyDate': '2026-01-01'},
    {'shape': '收盘封死', 'ret': 2.0, 'buyDate': '2026-01-02'},
    {'shape': '未触板', 'ret': -2.0, 'buyDate': '2026-01-02'},
    {'shape': '未触板', 'ret': None, 'buyDate': '2026-01-03'},
]
agg = seal_shape.aggregate_by_shape(rows)
sealed = agg['shapes']['收盘封死']
ck(sealed['n'] == 3, '收盘封死 3 笔（持仓中的不计入）')
ck(sealed['winRate'] == 66.7, f"收盘封死胜率 66.7%（实算 {sealed['winRate']}）")
ck(abs(sealed['meanRet'] - 1.333) < 0.01, f"收盘封死均笔 +1.33%（实算 {sealed['meanRet']}）")
ck(sealed['days'] == 2, '按日聚类：2 个交易日')
ck(agg['shapes']['未触板']['n'] == 1, '未触板只算已平仓那 1 笔（持仓中不计）')
ck(agg['total']['n'] == 4, '全体 4 笔')
ck(abs(agg['total']['meanRet'] - 0.5) < 0.01, '全体均笔 (3-1+2-2)/4 = +0.5%')
ck(seal_shape.aggregate_by_shape([])['total']['n'] == 0, '空输入不炸')
ck(seal_shape.aggregate_by_shape([{'shape': '未触板', 'ret': None}])['total']['n'] == 0,
   '全持仓中 → 0 笔（不编数）')
# 按日聚类 t 用样本方差（n−1，与 cluster_stats 同尺子）：两天均值 1、3 → t=2.0
agg_t = seal_shape.aggregate_by_shape([
    {'shape': '未触板', 'ret': 1.0, 'buyDate': '2026-01-01'},
    {'shape': '未触板', 'ret': 3.0, 'buyDate': '2026-01-02'},
])
ck(agg_t['shapes']['未触板']['t'] == 2.0,
   f"按日聚类 t 用样本方差：{agg_t['shapes']['未触板']['t']}（应为 2.0，不是总体方差的 2.83）")


print('[4] 前向对照：配对日才算样本钟，不足明说未裁决')
pf = seal_shape.paired_forward([
    ('2026-01-01', 's1', 'sealed', 2.0 + 0.152), ('2026-01-01', 's2', 'zhaban', -1.0 + 0.152),
    ('2026-01-02', 's1', 'sealed', 3.0 + 0.152), ('2026-01-02', 's2', 'none', -2.0 + 0.152),
    ('2026-01-03', 's1', 'sealed', 1.0 + 0.152),                 # 只有封死 → 不算配对日
    ('2026-01-04', 's1', 'sealed', None), ('2026-01-04', 's2', 'none', -1.0 + 0.152),
])
ck(pf['pairedDays'] == 2, f"配对日只数封死与非封死都有已结算样本的天：{pf['pairedDays']}")
ck(pf['settledDays'] == 4, f"已结算日 4 天（01-04 只有非封死已结算也算已结算）：{pf['settledDays']}")
ck(abs((pf['gapMeanPp'] or 0) - 4.0) < 0.01,
   f"配对差值＝封死−非封死：均值 4.0（实算 {pf['gapMeanPp']}）")
ck(pf['gapT'] == 4.0, f"配对差值 t 用样本方差：4.0（实算 {pf['gapT']}）")
fwd = seal_shape.forward_stats()
ck('verdict' in fwd and fwd.get('verdict'), '前向对照给得出结论文本')
if not fwd.get('ready'):
    ck('未裁决' in fwd['verdict'], f"样本不足时 verdict 明说未裁决（当前 {fwd.get('pairedDays')}/{seal_shape.MIN_PAIRED_DAYS} 个配对日）")
else:
    ck(True, f"样本钟已到（{fwd.get('pairedDays')} 个配对日），按判据裁决")
ck(fwd.get('pairedDays') is not None and fwd['pairedDays'] <= fwd['days'],
   f"配对日不超过总交易日：{fwd.get('pairedDays')} <= {fwd.get('days')}（已结算 {fwd.get('settledDays')} 日）")
ck(fwd.get('rule'), '判据文本在（≥20 配对日 + 差值 ≥0.30pp + 按日 t≥2）')
ck('caveat' in fwd, '口径提醒在（影子腿 ≠ 回测页口径，不可相减）')
ck(seal_shape.MIN_PAIRED_DAYS == 20 and seal_shape.MIN_GAP_PP == 0.30,
   '判据门槛与 seal_confirm_shadow 预注册一致（20 日 / 0.30pp / t≥2）')


print('[5] 历史分层常量自洽 + 模块只读')
hist = seal_shape.history_table()
ck(hist.get('asOf') and hist.get('window') and hist.get('source'), '历史表带 asOf/窗口/来源（口径可核）')
ck('收盘封死' in hist['rows'] and '全体' in hist['rows'], '历史表含各形态与全体')
ck(hist['rows']['收盘封死']['winRate'] > 60 and hist['rows']['触板未封住']['winRate'] < 30,
   '形态间确有区分度（封死档胜率远高于炸板档）')
ck(abs(hist['rows']['收盘封死']['n'] + hist['rows']['触板未封住']['n']
        + hist['rows']['未触板']['n'] - hist['rows']['全体']['n']) == 0,
   '各形态笔数之和 == 全体笔数')
import inspect
src = inspect.getsource(seal_shape)
ck('INSERT' not in src and 'UPDATE' not in src and 'DELETE' not in src,
   '模块源码不含任何写库语句（只读）')


print('[6] 端到端：trades_detail 的每行带形态、顶层带三块统计')
det = rec_sim.trades_detail(months=1, capital=100000.0, mode='open')
rows2 = det.get('rows') or []
ck(bool(rows2), f"明细有数据（{len(rows2)} 笔）")
ck(all(('shape' in r) for r in rows2), '每行都带 shape 字段')
ck(any(r.get('shape') for r in rows2), '至少有一行判出了形态')
ck('shapeStats' in det and 'shapeHistory' in det and 'shapeForward' in det,
   '顶层带 shapeStats / shapeHistory / shapeForward')
agg2 = det.get('shapeStats') or {}
ck(bool(agg2.get('shapes')), '本窗口分档有内容')
ck(agg2.get('total', {}).get('n', 0) == len(rows2),
   '分档总笔数 == 明细行数（持仓中的不进分档，口径一致）')
ck((det.get('summary') or {}).get('trades') == len(rows2),
   '头条笔成交 == 明细行数（形态统计没动头条口径）')


print()
print(f'通过 {len(PASS)} / {len(PASS) + len(FAIL)}')
if FAIL:
    for f in FAIL:
        print('  ✗', f)
    sys.exit(1)
print('全部通过')
