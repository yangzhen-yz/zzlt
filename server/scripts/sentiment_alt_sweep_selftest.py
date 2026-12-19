# -*- coding: utf-8 -*-
"""sentiment_alt 新浪分页完整性守卫（2026-12-19）。

守的不变量：`_sina_rank_page` 请求失败返回 `[]`，与「已经翻到底」长得一样。
旧实现遇到空页就 break，把截断的页数当成了全市场——12-18 日志里备源宽度
出现「涨1645/跌0」「涨0/跌0」这类假数据，涨跌停候选也可能少半截。

这里钉住四件事：
  1. 满页之后遇到空页 → `_sweep_ex` 判 complete=False（截断）；
  2. 短页结束 → complete=True（正常到底）；
  3. `market_breadth` 截断时不采用：无旧值给 riseCount=None，有旧值退回旧值并标 stale；
  4. `limit_counts_async` 返回体带 `complete`，`sentiment._alt_collect` 遇到不完整直接返回 None。

全部走 stub：零外部请求、不写任何库。
"""
import asyncio
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.data import fundflow as F      # noqa: E402
from services.data import sentiment_alt as A  # noqa: E402
from services.strategy import sentiment as S  # noqa: E402

PASS, FAIL = [], []


def ck(cond, msg, detail=''):
    (PASS if cond else FAIL).append(msg)
    print(f"  [{'OK' if cond else 'XX'}] {msg}" + (f" — {detail}" if detail else ''))


def _rows(n, start=0):
    return [{'symbol': f'sh60{i:04d}', 'name': f'测试股{i}', 'changeratio': 0.01}
            for i in range(start, start + n)]


def main():
    orig_page = F._sina_rank_page
    orig_cache = dict(A._breadth_cache)
    try:
        print('[1] _sweep_ex 完整性判定')
        F._sina_rank_page = lambda sort, asc, page: _rows(100, (page - 1) * 100) if page <= 3 else []
        rows, ok = A._sweep_ex('changeratio', 0, 60)
        ck(len(rows) == 300 and ok is False, '满页后遇到空页判为截断（complete=False）',
           f'rows={len(rows)} complete={ok}')

        F._sina_rank_page = lambda sort, asc, page: _rows(40) if page == 1 else []
        rows, ok = A._sweep_ex('changeratio', 0, 60)
        ck(len(rows) == 40 and ok is True, '短页结束判为正常到底（complete=True）',
           f'rows={len(rows)} complete={ok}')

        print('[2] market_breadth 截断不采用')
        F._sina_rank_page = lambda sort, asc, page: _rows(100, (page - 1) * 100) if page <= 3 else []
        A._breadth_cache.update(ts=0.0, value=None)
        bd = A.market_breadth(force=True)
        ck(bd.get('riseCount') is None and bd.get('error') == 'sweep_incomplete',
           '截断且无旧值 → riseCount=None（不再产出 涨1645/跌0）', str({k: bd.get(k) for k in ('riseCount', 'error')}))

        A._breadth_cache.update(ts=0.0, value={
            'source': A.SOURCE, 'excludeSt': True, 'riseCount': 1600, 'fallCount': 3200,
            'flatCount': 50, 'total': 4850})
        bd2 = A.market_breadth(force=True)
        ck(bd2.get('riseCount') == 1600 and bd2.get('fallCount') == 3200 and bd2.get('stale') is True,
           '截断但有旧值 → 退回旧值并标 stale',
           str({k: bd2.get(k) for k in ('riseCount', 'fallCount', 'stale')}))

        print('[3] limit_counts 带 complete 标记')
        orig_ex, orig_q = A._sweep_ex_async, A._prev_close_map

        async def _fake_q(syms):
            return {}

        for ok_flag in (False, True):
            async def fake_ex(sort, asc, pages, _ok=ok_flag):
                return _rows(100), _ok
            A._sweep_ex_async = fake_ex
            A._prev_close_map = _fake_q
            try:
                r = asyncio.run(A.limit_counts_async())
            finally:
                A._sweep_ex_async, A._prev_close_map = orig_ex, orig_q
            ck(r.get('complete') is ok_flag, f'limit_counts_async complete={ok_flag}', str(r.get('complete')))

        print('[4] 情绪备源遇到不完整结果直接放弃')
        orig_lc, orig_mb = A.limit_counts, A.market_breadth
        A.limit_counts = lambda: {'limitUp': 30, 'limitDown': 5, 'complete': False,
                                  'stExcluded': {'zt': 0, 'dt': 0}}
        A.market_breadth = lambda: {'riseCount': 1600, 'fallCount': 3200}
        try:
            out = S._alt_collect(datetime.now())
        finally:
            A.limit_counts, A.market_breadth = orig_lc, orig_mb
        ck(out is None, '_alt_collect 遇 complete=False 返回 None（交给旧快照兜底）', str(out))

        A.limit_counts = lambda: {'limitUp': 30, 'limitDown': 5, 'complete': True,
                                  'stExcluded': {'zt': 0, 'dt': 0}}
        A.market_breadth = lambda: {'riseCount': 1600, 'fallCount': 3200}
        try:
            out2 = S._alt_collect(datetime.now())
        finally:
            A.limit_counts, A.market_breadth = orig_lc, orig_mb
        ck(isinstance(out2, dict) and out2.get('source') == 'alt_source',
           'complete=True 时备源照常出结果', str((out2 or {}).get('source')))
    finally:
        F._sina_rank_page = orig_page
        A._breadth_cache.clear()
        A._breadth_cache.update(orig_cache)

    print(f"\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败")
    if FAIL:
        print('失败项：', FAIL)
        sys.exit(1)


if __name__ == '__main__':
    main()
