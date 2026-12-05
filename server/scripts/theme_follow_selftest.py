"""题材链 top1 跟随自测（2026-12-05）。

钉住三条性质：
  1. 只用当天链 —— T-1 链一律拒绝（theme_lag_probe.py 证明滞后一天会反转成负）；
  2. 开关关 / 链缺失 → 一个字段都不写，逐字节等于改造前；
  3. 封涨停的票不加分（归因口径本来就剔掉了，实盘也买不到）。

运行：server/ 下 `../.venv/Scripts/python.exe scripts/theme_follow_selftest.py`
"""
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from services.pick import theme_follow as tf  # noqa: E402

PASS = 0
FAIL = 0
TODAY = datetime.now().date().isoformat()
YESTERDAY = '2026-12-04'


def ck(name, cond, extra=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f'  OK   {name}')
    else:
        FAIL += 1
        print(f'  FAIL {name} {extra}')


def fake_chains(day, members, rank=1, other_rank_members=None):
    """构造 hot_chains.current() 的返回结构。"""
    out = {
        'cls_fake': {'rank': rank, 'day': day, 'name': '测试链',
                     'members': [[s, n] for s, n in members]},
    }
    if other_rank_members:
        out['cls_other'] = {'rank': 2, 'day': day, 'name': '次链',
                            'members': [[s, n] for s, n in other_rank_members]}
    return out


def install(chains):
    """把假链挂到 hot_chains.current 上。"""
    from services.ops import hot_chains
    hot_chains.current = lambda: chains


def stock(sym, total=70.0, chg=3.0):
    return {'symbol': sym, 'changePercent': chg,
            'score': {'total': total}}


def main():
    print('=== 题材链 top1 跟随自测 ===')
    old_enabled = tf.THEME_FOLLOW_ENABLED
    old_bonus = tf.THEME_FOLLOW_BONUS
    try:
        # --- 1. 开关关闭：零副作用 ---
        tf.THEME_FOLLOW_ENABLED = False
        install(fake_chains(TODAY, [('sh600000', '浦发银行')]))
        ss = [stock('sh600000')]
        r = tf.attach(ss)
        ck('开关关：不写任何字段', r['hits'] == 0 and 'themeFollow' not in ss[0]
           and 'theme_follow_bonus' not in ss[0]['score'])
        ck('开关关：分数不变', ss[0]['score']['total'] == 70.0)
        ck('开关关：rank1 也返回空', tf.rank1() == ({}, ''))

        # --- 2. 开关打开：当天链命中 ---
        tf.THEME_FOLLOW_ENABLED = True
        tf.THEME_FOLLOW_BONUS = 5.0
        install(fake_chains(TODAY, [('sh600000', '浦发银行'),
                                    ('sz000001', '平安银行')],
                            other_rank_members=[('sh601398', '工商银行')]))
        ss = [stock('sh600000'), stock('sz000001'), stock('sh601398'),
              stock('sh600519', chg=2.0)]
        r = tf.attach(ss)
        ck('当天 rank1 命中 2 只', r['hits'] == 2, str(r))
        ck('命中票加分', ss[0]['score']['total'] == 75.0
           and ss[1]['score']['total'] == 75.0)
        ck('rank2 成分不加分', ss[2]['score']['total'] == 70.0)
        ck('非成分不加分', ss[3]['score']['total'] == 70.0)
        ck('命中票带标签', ss[0]['themeFollow']['chain'] == '测试链'
           and ss[0]['themeFollow']['day'] == TODAY
           and ss[0]['themeFollow']['rank'] == 1)
        ck('score 里留加分痕迹', ss[0]['score']['theme_follow_bonus'] == 5.0)
        ck('统计写明链日', r['day'] == TODAY and r['chain'] == '测试链')

        # --- 3. 封涨停跳过 ---
        install(fake_chains(TODAY, [('sh600000', '浦发银行')]))
        ss = [stock('sh600000', chg=10.0)]
        r = tf.attach(ss)
        ck('封涨停不加分', r['hits'] == 0 and ss[0]['score']['total'] == 70.0, str(r))
        ck('封涨停计入剔除数', r['skipped_sealed'] == 1, str(r))
        # 主板 10% 边缘：9.7% 视为封板（_limit_pct - 0.3）
        ss = [stock('sh600000', chg=9.7)]
        ck('9.7% 也算封板', tf.attach(ss)['hits'] == 0)

        # --- 4. 关键防线：T-1 链一律拒绝 ---
        install(fake_chains(YESTERDAY, [('sh600000', '浦发银行')]))
        codes, day = tf.rank1()
        ck('T-1 链 rank1 返回空', codes == {}, 'day=%s' % day)
        ck('T-1 链仍报告链日', day == YESTERDAY)
        ss = [stock('sh600000')]
        r = tf.attach(ss)
        ck('T-1 链不加分（负期望口径被挡）',
           r['hits'] == 0 and ss[0]['score']['total'] == 70.0, str(r))

        # --- 5. 链缺失 / 空链 ---
        install({})
        ss = [stock('sh600000')]
        r = tf.attach(ss)
        ck('空链零副作用', r['hits'] == 0 and 'themeFollow' not in ss[0])
        install(fake_chains(TODAY, [], rank=2))
        ss = [stock('sh600000')]
        ck('只有 rank2 时零副作用', tf.attach(ss)['hits'] == 0
           and 'themeFollow' not in ss[0])

        # --- 6. 裸码 / 前缀兼容 ---
        install(fake_chains(TODAY, [('600000', '浦发银行')]))
        ss = [stock('sh600000')]
        ck('链里裸码也能命中带前缀票', tf.attach(ss)['hits'] == 1)
        install(fake_chains(TODAY, [('sh600000', '浦发银行')]))
        ss = [stock('600000')]
        ck('链里带前缀也能命中裸码票', tf.attach(ss)['hits'] == 1)

        # --- 7. 接线守卫（AST，不执行主链路） ---
        import ast
        rp = os.path.join(ROOT, 'services', 'pick', 'recommend.py')
        tree = ast.parse(open(rp, encoding='utf-8').read())
        has_attach = any(isinstance(n, ast.ImportFrom) and n.module == 'services.pick.theme_follow'
                         and any(a.name == 'attach' for a in n.names)
                         for n in ast.walk(tree))
        ck('recommend.py 已接 attach', has_attach)
        cfg = open(os.path.join(ROOT, 'app', 'cfg_recommend.py'), encoding='utf-8').read()
        ck('cfg 导出 THEME_FOLLOW_ENABLED', "'THEME_FOLLOW_ENABLED'" in cfg)
        ck('cfg 导出 THEME_FOLLOW_BONUS', "'THEME_FOLLOW_BONUS'" in cfg)

        # --- 8. 可见路径：命中链名必须进推荐理由（否则用户看不到） ---
        from services.pick.recommend import gen_recommend_reason_server
        base = {'volumeRatio': 1.0, 'turnoverRate': 2.0}
        plain = gen_recommend_reason_server(dict(base), {'total': 70, 'label': '强势'})
        hit = gen_recommend_reason_server(
            dict(base, themeFollow={'rank': 1, 'chain': '量子科技链', 'bonus': 5.0}),
            {'total': 75, 'label': '强势'})
        ck('理由里有题材链名', '量子科技链' in hit, hit[:120])
        ck('理由标明 rank1 与加分', '题材链第一' in hit and '+5' in hit, hit[:120])
        ck('未命中不出现题材链字样', '题材链' not in plain, plain[:120])
        ck('命中后不重复兜底理由', '综合评分' not in hit, hit[:120])

        # --- 9. 信息源：只在有真实数据时挂出处，不编造 ---
        hot = gen_recommend_reason_server(
            dict(base, valuation={'pe_pct': 92, 'pb_pct': 88}), {'total': 70, 'label': '强势'})
        ck('估值过热挂分位数与出处', '92' in hot and '估值分位表' in hot, hot[:160])
        cold = gen_recommend_reason_server(
            dict(base, valuation={'pe_pct': 30, 'pb_pct': 40}), {'total': 70, 'label': '强势'})
        ck('估值不过热不误报', '估值分位表' not in cold, cold[:160])
        ann = gen_recommend_reason_server(
            dict(base, placement_info={'title': '某科技:股票交易异常波动公告'}),
            {'total': 70, 'label': '强势'})
        ck('有公告挂标题与出处', '异常波动公告' in ann and '公告库' in ann, ann[:160])
        ck('无数据不编造外部依据',
           all(k not in plain for k in ('证券时报', '公司公告', '公告库', '估值分位表')))
    finally:
        tf.THEME_FOLLOW_ENABLED = old_enabled
        tf.THEME_FOLLOW_BONUS = old_bonus

    print(f'\n结果：{PASS} 通过 / {FAIL} 失败')
    return 1 if FAIL else 0


if __name__ == '__main__':
    raise SystemExit(main())
