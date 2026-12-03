# -*- coding: utf-8 -*-
"""龙虎榜席位明细信息卡自测（2026-12-03）。全程内存/临时库，真库一个字节不动。

守的不变量：
  1. 买卖两侧重复行按 row_key 去重，同一席位不同上榜原因仍保留；
  2. 落库按日整包替换，重跑幂等；
  3. 人气榜 TOP × 席位聚合按席位名汇总，绰号优先、原文不丢；
  4. 人气榜无数据时按席位净额绝对值兜底，不是空页面；
  5. 停调/禁用/节流时返回明确 status，不用空结果覆盖已有数据。
"""
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.data import dragon_seat as ds

_TMP = os.path.join(tempfile.gettempdir(), f'dragon_seat_{os.getpid()}.db')


def _raw(code, seat, net, buy, sell, trade_id='T1', reason='涨停', dept='D1'):
    return {
        'TRADE_DATE': '2026-12-03 00:00:00', 'SECURITY_CODE': code,
        'SECURITY_NAME_ABBR': '测试' + code, 'OPERATEDEPT_NAME': seat,
        'OPERATEDEPT_CODE': dept, 'TRADE_ID': trade_id,
        'EXPLANATION': reason, 'BUY': buy, 'SELL': sell, 'NET': net,
        'RISE_PROBABILITY_3DAY': 55.5,
    }


def _conn(*args, **kwargs):
    c = sqlite3.connect(_TMP)
    c.row_factory = sqlite3.Row
    return c


def _make_db():
    if os.path.exists(_TMP):
        os.remove(_TMP)
    c = _conn()
    for stmt in ds._DDL:
        c.execute(stmt)
    c.execute('''CREATE TABLE hot_search_ranking (
        id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, code TEXT, name TEXT,
        market TEXT, price REAL, change_percent REAL, change_val REAL,
        hot_rank INTEGER, batch_time TEXT, sort_order INTEGER)''')
    c.execute('''CREATE TABLE hot_search_daily_snapshot (
        id INTEGER PRIMARY KEY AUTOINCREMENT, snapshot_date TEXT, symbol TEXT,
        name TEXT, hot_rank INTEGER, UNIQUE(snapshot_date, symbol))''')
    c.execute('''CREATE TABLE dragon_tiger_daily (
        trade_date TEXT, symbol TEXT, name TEXT, reason TEXT,
        net_amt REAL, buy_amt REAL, sell_amt REAL, change_rate REAL,
        close_price REAL, float_mcap REAL, source TEXT, created_at TEXT,
        PRIMARY KEY (trade_date, symbol, reason))''')
    c.executemany('INSERT INTO hot_search_ranking (code,symbol,name,hot_rank,change_percent) '
                  'VALUES (?,?,?,?,?)', [
                      ('000034', 'sz000034', '常山北明', 1, 9.99),
                      ('600410', 'sh600410', '华胜天成', 2, -4.51),
                      ('000999', 'sz000999', '无龙虎榜', 3, 1.2),
                  ])
    # 榜单构建只认"当日快照"+"当日龙虎榜涨幅"，当前榜只作同日未落快照时的兜底。
    c.executemany('INSERT INTO hot_search_daily_snapshot '
                  '(snapshot_date,symbol,name,hot_rank) VALUES (?,?,?,?)', [
                      ('2026-12-03', 'sz000034', '常山北明', 1),
                      ('2026-12-03', 'sh600410', '华胜天成', 2),
                      ('2026-12-03', 'sz000999', '无龙虎榜', 3),
                  ])
    c.executemany('INSERT INTO dragon_tiger_daily '
                  '(trade_date,symbol,name,reason,change_rate) VALUES (?,?,?,?,?)', [
                      ('2026-12-03', 'sz000034', '常山北明', '涨停', 9.99),
                      ('2026-12-03', 'sh600410', '华胜天成', '异动', -4.51),
                  ])
    c.commit()
    c.close()


def main():
    _make_db()
    # 硬隔离：把生产连接工厂换成临时库，哪怕下面哪处漏传 conn 也绝不会碰真库。
    ds.get_db_conn = _conn
    ok = 0

    # 1) 去重 + 前缀归一：同席位同 NET 重复一次只留一行；不同上榜原因两行都留。
    raw = [
        _raw('000034', '中信证券北京呼家楼证券营业部', 2.29e8, 3e8, 0.71e8),
        _raw('000034', '中信证券北京呼家楼证券营业部', 2.29e8, 3e8, 0.71e8),   # 买卖两侧重复
        _raw('000034', '国泰海通上海江苏路证券营业部', -0.79e8, 0.1e8, 0.89e8, dept='D2'),
        _raw('000034', '国泰海通上海江苏路证券营业部', -0.79e8, 0.1e8, 0.89e8,
             trade_id='T2', reason='连续三日', dept='D2'),                    # 不同榜单保留
        _raw('600410', '机构专用', 1.0e8, 1.0e8, 0, dept='D3'),
        _raw('920001', '机构专用', 1.0e8, 1.0e8, 0, dept='D4'),                # 北交所跳过
        _raw('000034', '中信证券北京呼家楼证券营业部', 1e8, 1e8, 0,
             trade_id='T3', dept='D1'),                                        # 日期不符跳过
    ]
    raw[-1]['TRADE_DATE'] = '2026-12-02 00:00:00'
    rows = ds.normalize_rows(raw, '2026-12-03')
    assert len(rows) == 4, [r['seat_name'] for r in rows]
    assert all(r['symbol'] in ('sz000034', 'sh600410') for r in rows)
    print('1) 去重与 symbol 归一 OK')
    ok += 1

    # 2) 按日落库：写两次仍 4 行；换一批只替换当天。
    ds.save_seat_rows('2026-12-03', rows)
    ds.save_seat_rows('2026-12-03', rows)
    c = _conn()
    assert c.execute('SELECT count(*) FROM dragon_seat_daily').fetchone()[0] == 4
    ds.save_seat_rows('2026-12-03', rows[:1])
    assert c.execute('SELECT count(*) FROM dragon_seat_daily').fetchone()[0] == 1
    ds.save_seat_rows('2026-12-03', rows)
    c.close()
    print('2) 按日整包替换幂等 OK')
    ok += 1

    # 3) 席位聚合：绰号优先、同绰号合并、原文保留；未上榜人气票跳过顺延。
    c = _conn()
    ds._seed_alias(c)
    board = ds.load_board('2026-12-03', conn=c)
    assert board['seatRows'] == 4 and len(board['stocks']) == 2, board
    assert all(s['symbol'] != 'sz000999' for s in board['stocks']), board['stocks']
    top = board['stocks'][0]
    assert top['symbol'] == 'sz000034' and top['onBoard'], top
    alias = {s['alias'] for s in top['seats']}
    assert '呼家楼' in alias and '章盟主' in alias, alias
    assert all(s['seat'] for s in top['seats']), top['seats']
    assert len(top['seats']) == 2, top['seats']   # 两条江苏路合并成一个章盟主
    assert abs(top['netTotal'] - 0.71e8) < 1e-4, top['netTotal']   # 呼家楼 +2.29e8，两条江苏路各 −0.79e8
    c.close()
    print('3) 席位聚合与绰号映射 OK')
    ok += 1

    # 4) 热搜快照为空 → 按席位净额兜底，仍有内容。
    c = _conn()
    c.execute('DELETE FROM hot_search_daily_snapshot')
    c.execute('DELETE FROM hot_search_ranking')   # 同日兜底也清掉，纯测净额兜底
    c.commit()
    fallback = ds.load_board('2026-12-03', conn=c)
    assert len(fallback['stocks']) == 2 and all(s['onBoard'] for s in fallback['stocks'])
    c.close()
    print('4) 人气榜空表兜底 OK')
    ok += 1

    # 5) 禁用/空抓取不覆盖已有数据。
    _make_db()
    old = ds.fetch_day
    old_enabled = ds.DRAGON_SEAT_ENABLED
    try:
        ds.fetch_day = lambda day, max_pages=None: ([], 'blocked')
        out = ds.refresh_day('2026-12-03', force=True)
        assert out['status'] == 'blocked' and out['saved'] == 0, out
        ds.DRAGON_SEAT_ENABLED = False
        out = ds.refresh_day('2026-12-03', force=True)
        assert out['status'] == 'disabled', out
        ds.DRAGON_SEAT_ENABLED = old_enabled
        # 已有数据 + 非 force → already
        ds.save_seat_rows('2026-12-03', rows)
        ds._last_refresh.update({'ts': 0, 'day': ''})
        out = ds.refresh_day('2026-12-03')
        assert out['status'] == 'already', out
    finally:
        ds.fetch_day = old
        ds.DRAGON_SEAT_ENABLED = old_enabled
    c = _conn()
    assert c.execute('SELECT count(*) FROM dragon_seat_daily').fetchone()[0] == 4
    c.close()
    print('5) 停调/禁用/幂等跳过 OK')
    ok += 1

    # 6) 同花顺 HTML 解析：买卖前5、万元→元、日期不符拒绝。
    ths_html = '''
      <input class="m_text_date startday" type="text" value="2026-12-03">
      <div class="stockcont" stockcode="000034" rid="000034_3" style="display:none;">
        <p>常山北明(000034)明细：日涨幅偏离值达7%的证券</p>
        <table><tr><th>买入金额最大的前5名营业部</th><th>买入额/万</th><th>卖出额/万</th><th>净额/万</th></tr>
        <tr><td>机构专用</td><td>10000.00</td><td>2000.00</td><td>8000.00</td></tr></table>
        <table><tr><th>卖出金额最大的前5名营业部</th><th>买入额/万</th><th>卖出额/万</th><th>净额/万</th></tr>
        <tr><td>深股通专用</td><td>500.00</td><td>3000.00</td><td>-2500.00</td></tr></table>
      </div>'''
    ths_rows = ds.parse_ths_html(ths_html, '2026-12-03')
    assert len(ths_rows) == 2, ths_rows
    inst = [r for r in ths_rows if r['OPERATEDEPT_NAME'] == '机构专用'][0]
    assert abs(inst['NET'] - 8000 * 1e4) < 1e-3, inst   # 8000万 → 8e7 元
    assert abs(inst['BUY'] - 1e8) < 1e-3 and abs(inst['SELL'] - 2e7) < 1e-3, inst
    assert inst['SECURITY_CODE'] == '000034' and '偏离值' in inst['EXPLANATION'], inst
    assert ds.parse_ths_html(ths_html, '2026-12-02') == [], '日期不符必须拒绝'
    print('6) 同花顺解析/单位/日期校验 OK')
    ok += 1

    # 7) 同花顺行能进统一 normalize_rows 并落库带来源标记。
    nrows = ds.normalize_rows(ths_rows, '2026-12-03')
    assert len(nrows) == 2 and all(r['symbol'] == 'sz000034' for r in nrows), nrows
    ds.save_seat_rows('2026-12-03', nrows, source='ths')
    c = _conn()
    srcs = {r[0] for r in c.execute('SELECT DISTINCT source FROM dragon_seat_daily')}
    assert srcs == {'ths'}, srcs
    board = ds.load_board('2026-12-03', conn=c)
    assert board['source'] == 'ths', board['source']
    c.close()
    print('7) 同花顺行归一/落库来源标记 OK')
    ok += 1

    # 8) 东财全失败 → 自动切同花顺（核心：封 IP 不再空手返回）。
    old_em, old_ths, old_fb = ds._fetch_eastmoney, ds._fetch_ths, ds.DRAGON_SEAT_FALLBACK_ENABLED
    try:
        ds._fetch_eastmoney = lambda day, mp: ([], 'error:RemoteDisconnected')
        ds._fetch_ths = lambda day: (ths_rows, None)
        ds.DRAGON_SEAT_FALLBACK_ENABLED = True
        rows, status = ds.fetch_day('2026-12-03')
        assert status == 'ok:ths' and len(rows) == 2, (status, len(rows))
        # 关掉兜底 → 恢复空手返回（可回退）
        ds.DRAGON_SEAT_FALLBACK_ENABLED = False
        rows, status = ds.fetch_day('2026-12-03')
        assert status == 'error:RemoteDisconnected' and not rows, status
    finally:
        ds._fetch_eastmoney, ds._fetch_ths = old_em, old_ths
        ds.DRAGON_SEAT_FALLBACK_ENABLED = old_fb
    print('8) 东财失败自动切换/可回退 OK')
    ok += 1

    # 9) 东财熔断闸门跳过时仍走同花顺（真封 IP 场景）。
    # fetch_day 里是 `from services.data import eastmoney_guard`，取的是包属性，
    # 所以 mock 必须换包属性而不是 sys.modules。
    import services.data as _sd
    class _Guard:
        @staticmethod
        def skip(scope): return True
    old_guard = _sd.eastmoney_guard
    old_em2, old_ths2 = ds._fetch_eastmoney, ds._fetch_ths
    called = {'em': False}
    try:
        _sd.eastmoney_guard = _Guard
        ds._fetch_eastmoney = lambda day, mp: (called.__setitem__('em', True), ([], 'ok'))[1]
        ds._fetch_ths = lambda day: (ths_rows, None)
        rows, status = ds.fetch_day('2026-12-03')
        assert not called['em'] and status == 'ok:ths', (called, status)
    finally:
        ds._fetch_eastmoney, ds._fetch_ths = old_em2, old_ths2
        _sd.eastmoney_guard = old_guard
    print('9) 熔断中仍走同花顺 OK')
    ok += 1

    # 10) 营业部短名：无民间绰号时显示券商+地点，不残留长串公司名。
    cases = {
        '国信证券股份有限公司浙江互联网分公司': '国信浙江互联网',
        '华鑫证券有限责任公司上海金山证券营业部': '华鑫上海金山',
        '中国国际金融股份有限公司上海分公司': '中金上海',
        '国泰海通证券股份有限公司总部': '国泰海通',
    }
    for raw_name, want in cases.items():
        got = ds.short_seat_name(raw_name)
        assert got == want, (raw_name, got, want)
        assert '股份有限公司' not in got and '有限责任公司' not in got
    print('10) 营业部短名生成 OK')
    ok += 1

    # 11) 人气榜跳号顺延：rank1 未上榜、rank2/3 上榜 → 只出 2/3，且不占位。
    # 注意 rows 在第 8 项被 fetch_day 的返回值覆盖过，这里用最原始的 raw 重建。
    ds.save_seat_rows('2026-12-03', ds.normalize_rows(raw[:5], '2026-12-03'))
    c = _conn()
    c.execute('DELETE FROM hot_search_daily_snapshot')
    c.executemany(
        'INSERT INTO hot_search_daily_snapshot '
        '(snapshot_date,symbol,name,hot_rank) VALUES (?,?,?,?)', [
            ('2026-12-03', 'sz000999', '未上榜', 1),
            ('2026-12-03', 'sz000034', '常山北明', 2),
            ('2026-12-03', 'sh600410', '华胜天成', 3),
        ])
    c.commit()
    board = ds.load_board('2026-12-03', top_n=2, conn=c)
    assert [s['rank'] for s in board['stocks']] == [2, 3], board['stocks']
    assert all(s['onBoard'] for s in board['stocks'])
    c.close()
    print('11) 未上榜跳过顺延 OK')
    ok += 1

    # 12) 零净额席位不占前五标签。
    zraw = [
        _raw('000034', '机构专用', 1e8, 1e8, 0),
        _raw('000034', '中信证券北京呼家楼证券营业部', 0, 1e8, 1e8, trade_id='T9'),
    ]
    ds.save_seat_rows('2026-12-03', ds.normalize_rows(zraw, '2026-12-03'))
    c = _conn()
    board = ds.load_board('2026-12-03', top_n=1, conn=c)
    assert len(board['stocks'][0]['seats']) == 1, board['stocks'][0]['seats']
    assert abs(board['stocks'][0]['seats'][0]['net'] - 1e8) < 1e-4
    c.close()
    print('12) 零净额过滤 OK')
    ok += 1

    # 13) 整包存档：落库成功后冻结，读回命中且带 asOf/fromSnapshot。
    ds.save_seat_rows('2026-12-03', ds.normalize_rows(raw[:5], '2026-12-03'))
    c = _conn()
    built = ds._build_board('2026-12-03', c)
    assert ds.save_board_snapshot('2026-12-03', built, c)
    hit = ds.load_board_snapshot('2026-12-03', c)
    assert hit is not None and hit['asOf'] == built['asOf'], hit
    got = ds.load_board('2026-12-03', conn=c)
    assert got['fromSnapshot'] is True, got
    assert got['date'] == '2026-12-03' and len(got['stocks']) == len(built['stocks'])
    assert '2026-12-03' in got['days']
    c.close()
    print('13) 整包存档写入/命中 OK')
    ok += 1

    # 14) 跨日错配反证：篡改"当前热搜榜"和快照表，存档读回必须纹丝不动。
    c = _conn()
    frozen = ds.load_board_snapshot('2026-12-03', c)
    before = [(s['symbol'], s['rank'], s['changePercent']) for s in frozen['stocks']]
    c.execute('UPDATE hot_search_ranking SET hot_rank=999, change_percent=0')
    c.execute('UPDATE hot_search_daily_snapshot SET hot_rank=999 WHERE snapshot_date=?',
              ('2026-12-03',))
    c.execute('UPDATE dragon_tiger_daily SET change_rate=0 WHERE trade_date=?',
              ('2026-12-03',))
    c.commit()
    got = ds.load_board('2026-12-03', conn=c)
    after = [(s['symbol'], s['rank'], s['changePercent']) for s in got['stocks']]
    assert got['fromSnapshot'] is True and after == before, (before, after)
    c.close()
    print('14) 存档锁死排名/涨幅（跨日错配反证）OK')
    ok += 1

    # 15) 坏存档 JSON → 视为未命中，回退实时构建，不 500。
    c = _conn()
    c.execute('UPDATE dragon_seat_board_snapshot SET board_json=? WHERE board_date=?',
              ('{broken', '2026-12-03'))
    c.commit()
    assert ds.load_board_snapshot('2026-12-03', c) is None
    got = ds.load_board('2026-12-03', conn=c)
    assert got['fromSnapshot'] is False and len(got['stocks']) > 0, got
    c.close()
    print('15) 坏存档回退重建 OK')
    ok += 1

    # 16) top 切片：存档存全量，?top=2 只截前两张卡，不重建、不丢数据。
    # 先重建干净的库（case 14 篡改过热搜涨幅/排名，case 15 写坏过存档）。
    _make_db()
    c = _conn()
    c.executemany('INSERT INTO hot_search_daily_snapshot '
                  '(snapshot_date,symbol,name,hot_rank) VALUES (?,?,?,?)', [
                      ('2026-12-03', 'sz000777', '第三只', 4),
                  ])
    c.commit()
    c.close()
    more = ds.normalize_rows(raw[:5] + [_raw('000777', '机构专用', 3e7, 3e7, 0)], '2026-12-03')
    ds.save_seat_rows('2026-12-03', more)
    c = _conn()
    ds.save_board_snapshot('2026-12-03', ds._build_board('2026-12-03', c), c)
    full = ds.load_board('2026-12-03', conn=c)
    cut = ds.load_board('2026-12-03', top_n=2, conn=c)
    assert len(full['stocks']) > 2 and len(cut['stocks']) == 2, (len(full['stocks']), len(cut['stocks']))
    assert cut['stocks'][0]['symbol'] == full['stocks'][0]['symbol']
    c.close()
    print('16) 存档全量 + top 切片 OK')
    ok += 1

    # 17) 每票最多 6 个席位：8 个不同席位 → 只留净额绝对值前 6，第 7/8 名被截断。
    _make_db()
    many = [_raw('000034', f'测试营业部{i}号', (9 - i) * 1e8, (9 - i) * 1e8, 0,
                 trade_id=f'T{i}', dept=f'D{i}') for i in range(1, 9)]
    ds.save_seat_rows('2026-12-03', ds.normalize_rows(many, '2026-12-03'))
    c = _conn()
    board = ds.load_board('2026-12-03', conn=c)
    seats = board['stocks'][0]['seats']
    assert len(seats) == 6, [x['alias'] for x in seats]
    # 8/7/6/5/4/3 亿在前六，净额 2/1 亿的两席被截掉
    assert min(abs(x['net']) for x in seats) >= 2.99e8, [x['net'] for x in seats]
    c.close()
    print('17) 每票最多 6 个席位 OK')
    ok += 1

    print(f'ALL PASS {ok}/{ok}')
    if os.path.exists(_TMP):
        os.remove(_TMP)


if __name__ == '__main__':
    main()
