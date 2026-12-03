# -*- coding: utf-8 -*-
"""dragon_seat.py - 龙虎榜席位明细（2026-12-03，纯复盘信息卡）

系统里 `dragon_tiger_daily` 只有**个股汇总**（谁上榜、净额多少），而截图里
"呼家楼 +2.29 亿 / 章盟主 −7946 万"是**营业部席位明细**。本模块补这一层：

  东财 RPT_BILLBOARD_DAILYDETAILSBUY / ...SELL（买卖两侧）
    → 去重归一 → dragon_seat_daily 按日落库
    → 「东财人气榜 TOP N × 当日席位净买卖」聚合成前端卡片

边界（重要，别改歪）：
- **纯展示**：不进评分、不进推荐、不推送。席位跟买没有稳定正期望，
  游资席位常常次日自己砸盘；证据见 docs/工程知识库.md §4.1。
- 盘后数据，只回答"今天谁买了"，不回答"明天谁会涨"。
- 营业部→绰号是民间称呼，只做识别；原文始终保留在卡片副标题。

数据坑：买卖两侧 report 有 160+ 行重复（同 TRADE_ID + 同席位 + 同 NET）。
按 (trade_date, row_key) 做主键去重，row_key 由原始行关键字段算 md5；
同一席位在不同上榜原因下出现多行则保留，聚合时按席位名求和。
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import requests

from app.config import (DRAGON_SEAT_ENABLED, DRAGON_SEAT_FALLBACK_ENABLED,
                        DRAGON_SEAT_MAX_PAGES, DRAGON_SEAT_REFRESH_GAP_SEC,
                        DRAGON_SEAT_SEATS_PER_STOCK, DRAGON_SEAT_TOP_N)
from db.database import get_db_conn

_API = 'https://datacenter-web.eastmoney.com/api/data/v1/get'
# 东财备用域名（2026-12-03）：datacenter.eastmoney.com/securities 与主域名字段一致，
# 应对单域名被封；仍属东财家族，所以共用 _SCOPE 熔断，不额外敲已封的 IP。
_API_ALT = 'https://datacenter.eastmoney.com/securities/api/data/v1/get'
_HEADERS = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://data.eastmoney.com/'}
_REPORTS = (('BUY', 'RPT_BILLBOARD_DAILYDETAILSBUY'),
            ('SELL', 'RPT_BILLBOARD_DAILYDETAILSSELL'))
_TIMEOUT = (3, 10)
_SCOPE = 'datacenter'          # 与 smartmoney 共用东财 datacenter 熔断闸门
_PAGE_SIZE = 500

# 同花顺全市场龙虎榜（真正异构源）：一次 GET 拿到当日全部上榜票的买卖前 5 席位，
# 不依赖东财任何域名。实测 2026-12-03 返回 ~907KB、76 只票、日期随当天。
_THS_URL = 'https://data.10jqka.com.cn/market/longhu/'
_THS_HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36',
                'Referer': 'https://data.10jqka.com.cn/'}
_THS_TIMEOUT = (3, 15)         # 大页面给足读时间，连接仍 3s 快速放弃

# 自举 DDL：表还没建时读接口也不该 500（正式建表在 db/dal/schema.py）。
# 逐句 execute，不用 executescript（后者会隐式提交，可能打断外部事务）。
_DDL = (
    '''CREATE TABLE IF NOT EXISTS dragon_seat_daily (
        trade_date TEXT NOT NULL, row_key TEXT NOT NULL,
        symbol TEXT NOT NULL, code TEXT NOT NULL, name TEXT,
        seat_code TEXT, seat_name TEXT NOT NULL,
        buy_amt REAL, sell_amt REAL, net_amt REAL, rise_prob_3d REAL,
        explanation TEXT, trade_id TEXT,
        source TEXT DEFAULT 'eastmoney', created_at TEXT,
        PRIMARY KEY (trade_date, row_key))''',
    '''CREATE INDEX IF NOT EXISTS idx_dragon_seat_daily
       ON dragon_seat_daily (trade_date, symbol)''',
    '''CREATE TABLE IF NOT EXISTS dragon_seat_alias (
        keyword TEXT PRIMARY KEY, alias TEXT NOT NULL,
        priority INTEGER DEFAULT 1, note TEXT DEFAULT '', updated_at TEXT)''',
    # 整包按日存档（同收评 daily_market_reviews）：回看哪天读哪天，
    # 排名/跳号/涨跌幅冻在落库那一刻，不再随"当前热搜榜"漂移。
    '''CREATE TABLE IF NOT EXISTS dragon_seat_board_snapshot (
        board_date TEXT PRIMARY KEY, board_json TEXT NOT NULL,
        as_of TEXT, created_at TEXT)''',
)
import json as _json

# 游资绰号映射：只放能在营业部原文里直接核对的关键词（民间称呼，非官方）。
# priority 大的先匹配；没命中就走 short_seat_name() 生成短名，原文仍在副标题。
_ALIAS_SEED = (
    ('机构专用', '机构', 9, '龙虎榜机构专用席位'),
    ('沪股通专用', '北向', 9, '沪股通专用席位'),
    ('深股通专用', '北向', 9, '深股通专用席位'),
    ('江苏路', '章盟主', 8, '国泰海通上海江苏路，民间称章盟主'),
    ('上塘路', '上塘路', 8, '财通杭州上塘路，民间称上塘路'),
    ('呼家楼', '呼家楼', 8, '民间称，以营业部原文为准'),
    ('拉萨', '拉萨天团', 7, '东财拉萨席位，民间统称'),
    ('山南', '拉萨天团', 7, '东财山南席位，民间统称'),
    ('昌都', '拉萨天团', 7, '东财昌都席位，民间统称'),
    ('桑田路', '国盛宁波', 6, '国盛宁波桑田路，常见活跃席位'),
    ('二纬路', '二纬路', 6, '华泰天津二纬路，常见活跃席位'),
    ('中山东路', '中山东路', 6, '国泰海通上海中山东路，常见活跃席位'),
    ('知春路', '知春路', 5, '国泰海通北京知春路，常见活跃席位'),
    ('知春里', '知春里', 5, '国泰海通北京知春里，常见活跃席位'),
)

# 营业部名 → 短名：只做展示压缩，不改写库内原文。
# 券商简称取通行叫法，避免"中国国际金融股份有限公司上海分公司"这类长串。
_BROKER_SHORT = {
    '东方财富': '东财', '中国国际金融': '中金', '国泰海通': '国泰海通',
    '国泰君安': '国泰君安', '摩根大通': '摩根', '高盛(中国)': '高盛',
    '瑞银': '瑞银', '中信建投': '中信建投', '国盛': '国盛', '华鑫': '华鑫',
    '开源': '开源', '第一创业': '一创', '申万宏源': '申万', '国投': '国投',
    '金融街': '金融街', '麦高': '麦高',
}
_ROAD_RE = re.compile(r'([\u4e00-\u9fa5]{2,10}(?:路|大道|街))')
_CITY_RE = re.compile(r'([\u4e00-\u9fa5]{2,6})(?:省|市)')
_DIST_RE = re.compile(r'[\u4e00-\u9fa5]{2,6}(?:区|县)')

_last_refresh: Dict = {'ts': 0.0, 'day': ''}


def _ensure_ddl(conn: sqlite3.Connection) -> None:
    for stmt in _DDL:
        conn.execute(stmt)


def _num(v) -> Optional[float]:
    try:
        return float(v) if v not in (None, '') else None
    except (TypeError, ValueError):
        return None


def _symbol(code: str) -> str:
    """与主项目其他模块一致：只认沪深 A 股，北交所等不参与。"""
    if len(code) != 6 or not code.isdigit():
        return ''
    if code.startswith('6'):
        return 'sh' + code
    if code.startswith(('0', '3')):
        return 'sz' + code
    return ''


def normalize_rows(raw: List[Dict], day: str = '') -> List[Dict]:
    """东财原始行 → 落库行；买卖两侧重复行只留一份。纯函数，便于自测。"""
    out: List[Dict] = []
    seen = set()
    for r in raw or []:
        td = str(r.get('TRADE_DATE') or '')[:10]
        if day and td != day:
            continue
        code = str(r.get('SECURITY_CODE') or '').strip()
        sym = _symbol(code)
        if not sym:
            continue
        seat = str(r.get('OPERATEDEPT_NAME') or '').strip()
        if not seat:
            continue
        buy, sell, net = (_num(r.get('BUY')), _num(r.get('SELL')), _num(r.get('NET')))
        if buy is None and sell is None and net is None:
            continue
        seat_code = str(r.get('OPERATEDEPT_CODE') or '')
        trade_id = str(r.get('TRADE_ID') or '')
        reason = str(r.get('EXPLANATION') or '').strip()
        key_src = '|'.join(str(x) for x in
                           (td, code, trade_id, seat_code, seat, buy, sell, net, reason))
        key = hashlib.md5(key_src.encode('utf-8')).hexdigest()
        if key in seen:
            continue
        seen.add(key)
        out.append({
            'trade_date': td, 'row_key': key, 'symbol': sym, 'code': code,
            'name': str(r.get('SECURITY_NAME_ABBR') or ''),
            'seat_code': seat_code, 'seat_name': seat,
            'buy_amt': buy, 'sell_amt': sell, 'net_amt': net,
            'rise_prob_3d': _num(r.get('RISE_PROBABILITY_3DAY')),
            'explanation': reason, 'trade_id': trade_id,
        })
    return out


def save_seat_rows(day: str, rows: List[Dict], conn: Optional[sqlite3.Connection] = None,
                   source: str = 'eastmoney') -> int:
    """按日整包替换（先删后插，同一个事务）；失败抛异常交给调用方降级。

    只在本模块被调用；`conn` 可注入是为了自测用内存库，不碰生产数据。
    `source` 标记数据来源（eastmoney / ths），便于排障时确认走了哪条链路。
    """
    own = conn is None
    if own:
        conn = get_db_conn(wait_for_lock=True)
    try:
        _ensure_ddl(conn)
        conn.execute('DELETE FROM dragon_seat_daily WHERE trade_date=?', (day,))
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        data = [(
            r['trade_date'], r['row_key'], r['symbol'], r['code'], r['name'],
            r.get('seat_code') or '', r['seat_name'],
            r.get('buy_amt'), r.get('sell_amt'), r.get('net_amt'),
            r.get('rise_prob_3d'), r.get('explanation') or '', r.get('trade_id') or '',
            source, now,
        ) for r in rows]
        if data:
            conn.executemany(
                '''INSERT INTO dragon_seat_daily
                   (trade_date,row_key,symbol,code,name,seat_code,seat_name,
                    buy_amt,sell_amt,net_amt,rise_prob_3d,explanation,trade_id,source,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', data)
        conn.commit()
        return len(data)
    finally:
        if own:
            conn.close()


def _seed_alias(conn: sqlite3.Connection) -> None:
    _ensure_ddl(conn)
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn.executemany(
        'INSERT OR IGNORE INTO dragon_seat_alias (keyword,alias,priority,note,updated_at) '
        'VALUES (?,?,?,?,?)',
        [(k, a, p, n, now) for k, a, p, n in _ALIAS_SEED])
    conn.commit()


def _alias_rules(conn: sqlite3.Connection) -> List[Tuple[str, str, int]]:
    try:
        rows = conn.execute(
            'SELECT keyword,alias,priority FROM dragon_seat_alias '
            'ORDER BY priority DESC, keyword').fetchall()
    except sqlite3.Error:
        rows = []
    rules = [(r['keyword'], r['alias'], r['priority']) for r in rows]
    return rules or [(k, a, p) for k, a, p, _ in _ALIAS_SEED]


def short_seat_name(name: str) -> str:
    """营业部全名 → 展示短名（如「国信证券股份有限公司浙江互联网分公司」→「国信浙江互联网」）。

    只用于卡片标签；库内原文与前端副标题都不变。匹配不到券商时退回原文前 14 字。
    """
    s = str(name or '').strip()
    # 同花顺兜底的席位名超 20 字会截断带「...」，别把省略号带进标签。
    s = re.sub(r'(?:\.{2,}|…)$', '', s).strip()
    if not s:
        return s
    broker, broker_raw = '', ''
    for k, v in _BROKER_SHORT.items():
        if s.startswith(k):
            broker, broker_raw = v, k
            if s[len(k):].startswith('证券'):
                broker_raw += '证券'
            break
    if not broker_raw:
        m = re.match(r'^(.{2,10}?)证券', s)
        if m:
            broker_raw = m.group(0)
            broker = m.group(1)[:4]
    t = s[len(broker_raw):] if broker_raw else s
    t = re.sub(r'[（(]中国[）)]', '', t)
    t = re.sub(r'(?:股份有限公司|有限责任公司|有限公司)', '', t)
    t = re.sub(r'(证券营业部|证券分公司|分公司|总部)$', '', t)
    t = _DIST_RE.sub('', t)
    road = _ROAD_RE.search(t)
    if road:
        loc = road.group(1)
    else:
        city = _CITY_RE.search(t)
        loc = city.group(1) if city else t[:6]
    out = (broker + loc).strip()
    return out[:14] if out else s[:14]


def seat_alias(name: str, rules: List[Tuple[str, str, int]]) -> str:
    for key, alias, _ in rules:
        if key and key in name:
            return alias
    return short_seat_name(name)


def _fetch_page(day: str, report: str, page: int, api: str = _API):
    from services.data import eastmoney_guard
    params = {
        'reportName': report, 'columns': 'ALL',
        'filter': f"(TRADE_DATE='{day}')",
        'pageNumber': page, 'pageSize': _PAGE_SIZE,
        'sortColumns': 'NET', 'sortTypes': -1,
        'source': 'WEB', 'client': 'WEB',
    }
    try:
        resp = requests.get(api, params=params, headers=_HEADERS, timeout=_TIMEOUT)
        resp.raise_for_status()
        return resp.json(), None
    except Exception as e:
        eastmoney_guard.fail(_SCOPE, e)
        return None, e


def _fetch_eastmoney(day: str, max_pages: int) -> Tuple[List[Dict], Optional[str]]:
    """东财主域名 → 备用域名，任一成功即返回；两域名都失败返回 None。"""
    rows: List[Dict] = []
    last_err: Optional[str] = None
    for api in (_API, _API_ALT):
        rows = []
        try:
            for _side, report in _REPORTS:
                for page in range(1, max_pages + 1):
                    data, err = _fetch_page(day, report, page, api)
                    if err is not None:
                        raise err
                    if not (data or {}).get('success', False):
                        raise RuntimeError('api_success_false')
                    res = data.get('result') or {}
                    part = res.get('data') or []
                    rows.extend(part)
                    if len(part) < _PAGE_SIZE or page >= int(res.get('pages') or 1):
                        break
            from services.data import eastmoney_guard
            eastmoney_guard.ok(_SCOPE, clear_domain=False)
            return rows, None
        except Exception as e:
            last_err = f'error:{type(e).__name__}: {e}'
            continue
    return [], last_err


def _strip_tags(html: str) -> str:
    import html as _html
    return _html.unescape(re.sub(r'<[^>]+>', ' ', html or '')).strip()


def parse_ths_html(page: str, day: str = '') -> List[Dict]:
    """同花顺全市场龙虎榜 HTML → 东财形态的原始行（供 normalize_rows 复用）。

    结构（实测 2026-12-03）：`<input class="m_text_date startday" value="2026-12-03">`
    给日期；每个 `<div class="stockcont" stockcode="000158" ...>` 是一票，块内两张表
    「买入金额最大的前5名营业部」「卖出金额最大的前5名营业部」，列＝席位名/买入额万/
    卖出额万/净额万。单位万元 → ×10000 转元，与东财口径对齐。

    同花顺席位名会截断（超过约 20 字带 `...`），所以 row_key 里它参与但原文不完整；
    绰号匹配用包含式关键词，截断不影响「拉萨/机构专用/深股通」这类识别。
    """
    if not page:
        return []
    m = re.search(r'class="m_text_date\s+startday"[^>]*value="([\d-]{10})"', page)
    if not m:
        return []
    td = m.group(1)[:10]
    if day and td != day:
        return []            # 同花顺不认日期参数，拿错日的数据宁可不要
    out: List[Dict] = []
    for block in page.split('<div class="stockcont"')[1:]:
        mc = re.match(r'\s*stockcode="(\d{6})"', block)
        if not mc:
            continue
        code = mc.group(1)
        mp = re.search(r'<p>([^<]*\(?\d{0,6}\)?[^<]*?)明细：([^<]*)</p>', block)
        reason = mp.group(2).strip() if mp else ''
        name_m = re.search(r'<p>([^<(（]+)[（(]\d{6}[）)]', block)
        name = name_m.group(1).strip() if name_m else ''
        for tbl in re.findall(r'<table[^>]*>.*?</table>', block, re.S):
            head = _strip_tags(tbl[:600])
            if '买入' in head and '营业部' in head:
                side = 'BUY'
            elif '卖出' in head and '营业部' in head:
                side = 'SELL'
            else:
                continue
            for row in re.findall(r'<tr[^>]*>(.*?)</tr>', tbl, re.S):
                cells = [_strip_tags(c) for c in
                         re.findall(r'<t[dh][^>]*>(.*?)</t[dh]>', row, re.S)]
                if len(cells) < 4:
                    continue
                seat = cells[0].strip()
                if not seat or '营业部' in seat:   # 表头行
                    continue
                nums = [_num(c.replace(',', '').replace('万', '').strip()) for c in cells[1:4]]
                if any(v is None for v in nums):
                    continue
                # 两榜列顺序都是「买入额/卖出额/净额」，不做交换（实测确认）
                buy, sell, net = [v * 10000 for v in nums]
                out.append({
                    'TRADE_DATE': td + ' 00:00:00', 'SECURITY_CODE': code,
                    'SECURITY_NAME_ABBR': name, 'OPERATEDEPT_NAME': seat,
                    'OPERATEDEPT_CODE': '', 'TRADE_ID': '', 'EXPLANATION': reason,
                    'BUY': buy, 'SELL': sell, 'NET': net,
                    'RISE_PROBABILITY_3DAY': None,
                })
    return out


def _fetch_ths(day: str) -> Tuple[List[Dict], Optional[str]]:
    """同花顺异构兜底：一次请求拿全市场席位。任何异常都不抛出，返回错误描述。"""
    try:
        resp = requests.get(_THS_URL, headers=_THS_HEADERS, timeout=_THS_TIMEOUT)
        resp.raise_for_status()
        resp.encoding = 'gbk'
        rows = parse_ths_html(resp.text, day)
        if not rows:
            return [], 'error:ths_empty_or_date_mismatch'
        return rows, None
    except Exception as e:
        return [], f'error:{type(e).__name__}: {e}'


def fetch_day(day: str, max_pages: int = None) -> Tuple[List[Dict], str]:
    """拉某日买卖两侧席位原始行。返回 (rows, status)。

    三层降级：东财主域名 → 东财备用域名 → 同花顺全市场页。
    status ∈ {'ok','ok:ths','blocked','error:...'}。任一源拿到数据就用哪个源，
    全失败才空手返回，调用方保留库内旧数据、不用空结果覆盖。
    """
    from services.data import eastmoney_guard
    max_pages = max_pages or DRAGON_SEAT_MAX_PAGES
    em_ok = not eastmoney_guard.skip(_SCOPE)
    last_err = 'blocked'
    if em_ok:
        rows, err = _fetch_eastmoney(day, max_pages)
        if err is None and rows:
            return rows, 'ok'
        last_err = err or 'error:eastmoney_empty'
    if DRAGON_SEAT_FALLBACK_ENABLED:
        rows, err = _fetch_ths(day)
        if err is None and rows:
            return rows, 'ok:ths'
        last_err = err or last_err
    return [], last_err


def refresh_day(day: str = '', force: bool = False) -> Dict:
    """盘后落库；非 force 时当天已有数据直接跳过（幂等）。"""
    if not DRAGON_SEAT_ENABLED:
        return {'date': day, 'status': 'disabled', 'saved': 0}
    if not day:
        from services.data.smartmoney import _latest_settled_trade_date
        day = _latest_settled_trade_date()
    now = time.time()
    # 手动 force 也留 60s 底闸，防止按钮被连点把东财打进风控（clist 封禁的旧教训）。
    gap = 60 if force else DRAGON_SEAT_REFRESH_GAP_SEC
    if day == _last_refresh['day'] and now - _last_refresh['ts'] < gap:
        return {'date': day, 'status': 'throttled', 'saved': 0}
    _last_refresh.update({'ts': now, 'day': day})

    conn = None
    try:
        conn = get_db_conn(wait_for_lock=True)
        _ensure_ddl(conn)
        if not force:
            n = conn.execute(
                'SELECT count(*) FROM dragon_seat_daily WHERE trade_date=?', (day,)).fetchone()[0]
            if n:
                return {'date': day, 'status': 'already', 'saved': 0, 'existing': n}
        raw, status = fetch_day(day)
        if not raw:
            return {'date': day, 'status': status, 'saved': 0}
        rows = normalize_rows(raw, day)
        if not rows:
            return {'date': day, 'status': 'empty_after_normalize', 'saved': 0}
        source = 'ths' if status == 'ok:ths' else 'eastmoney'
        saved = save_seat_rows(day, rows, conn=conn, source=source)
        _seed_alias(conn)
        # 整包按日存档（同收评）：落库成功后立刻冻结当天榜单。
        # 回看哪天读哪天，排名/跳号/涨跌幅都不再随"当前热搜榜"漂移。
        snap_status = 'skipped'
        try:
            board = _build_board(day, conn=conn)
            snap_status = 'ok' if save_board_snapshot(day, board, conn=conn) else 'failed'
        except Exception as snap_err:
            # 存档是增强层，失败不影响席位落库本身；但要出声，别静默。
            snap_status = f'error:{type(snap_err).__name__}'
            print(f'[席位存档] {day} 存档失败（席位已落库）: {snap_err}')
        return {'date': day, 'status': 'ok', 'source': source, 'fetched': len(raw),
                'deduped': len(raw) - len(rows), 'saved': saved, 'snapshot': snap_status}
    except Exception as e:
        return {'date': day, 'status': f'error:{type(e).__name__}: {e}', 'saved': 0}
    finally:
        if conn is not None:
            conn.close()


def _seat_map(rows) -> Dict[str, Dict]:
    """按 symbol → 席位名聚合净额（同一席位不同上榜原因合并）。"""
    out: Dict[str, Dict] = {}
    for r in rows:
        sym = r['symbol']
        d = out.setdefault(sym, {'name': r['name'] or '', 'seats': {}})
        if r['name']:
            d['name'] = r['name']
        s = d['seats'].setdefault(
            r['seat_name'], {'net': 0.0, 'buy': 0.0, 'sell': 0.0, 'prob': 0.0})
        s['net'] += r['net_amt'] or 0.0
        s['buy'] += r['buy_amt'] or 0.0
        s['sell'] += r['sell_amt'] or 0.0
        s['prob'] = max(s['prob'], r['rise_prob_3d'] or 0.0)
    return out


def _build_board(day: str, conn: sqlite3.Connection) -> Dict:
    """构建某日整包榜单（不做 top 截断）：全量交叉 + 当日快照 + 当日涨跌幅。

    口径全部锚在 `day` 上，禁止读 `hot_search_ranking` 这张当前快照表——
    历史回看必须拿当天的热搜快照与当天的涨跌幅，否则排名/涨幅会漂移。
    """
    _ensure_ddl(conn)
    seats = conn.execute(
        'SELECT symbol,name,seat_name,buy_amt,sell_amt,net_amt,rise_prob_3d '
        'FROM dragon_seat_daily WHERE trade_date=?', (day,)).fetchall()
    smap = _seat_map(seats)
    rules = _alias_rules(conn)
    # 当日热搜快照（不含涨跌幅），当日龙虎榜自身的 change_rate 才是那天的涨幅。
    hot = conn.execute(
        'SELECT symbol,name,hot_rank FROM hot_search_daily_snapshot '
        'WHERE snapshot_date=? ORDER BY hot_rank ASC, id ASC', (day,)).fetchall()
    if not hot and day == datetime.now().strftime('%Y-%m-%d'):
        # 当天 19:30 落库时热搜快照可能还没落；仅"当天"退回当前榜，
        # 历史日绝不退回（否则就是被修掉的跨日错配）。
        hot = conn.execute(
            'SELECT symbol,name,hot_rank FROM hot_search_ranking '
            'ORDER BY hot_rank ASC, id ASC').fetchall()
    chg = {}
    for r in conn.execute(
            'SELECT symbol,change_rate FROM dragon_tiger_daily WHERE trade_date=?', (day,)):
        v = _num(r['change_rate'])
        if v is not None:
            chg.setdefault(r['symbol'], v)

    def _card(sym, rank, hname, entry):
        # 同一绰号（如拉萨天团有多个营业部）合并成一个标签；原文保留在副标题。
        merged: Dict[str, Dict] = {}
        for name, v in entry['seats'].items():
            alias = seat_alias(name, rules)
            m = merged.setdefault(alias, {
                'alias': alias, 'names': [], 'net': 0.0,
                'buy': 0.0, 'sell': 0.0, 'prob': 0.0})
            m['names'].append(name)
            m['net'] += v['net']
            m['buy'] += v['buy']
            m['sell'] += v['sell']
            m['prob'] = max(m['prob'], v['prob'])
        pairs = sorted(merged.values(), key=lambda m: -abs(m['net']))
        # 每票最多 6 个（2026-12-03 用户定：截图口径是 7，折中取 6）；原始 6~20 行都在库里，只做展示截断。
        top = [m for m in pairs if abs(m['net']) > 1e-6][:DRAGON_SEAT_SEATS_PER_STOCK]
        return {
            'rank': int(rank or 0), 'symbol': sym,
            'name': hname or entry['name'],
            'changePercent': chg.get(sym, 0.0),
            'onBoard': True,
            'netTotal': round(sum(v['net'] for v in entry['seats'].values()), 2),
            'seats': [{
                'alias': m['alias'], 'seat': ' / '.join(m['names'][:2]),
                'net': round(m['net'], 2), 'buy': round(m['buy'], 2),
                'sell': round(m['sell'], 2), 'prob3d': round(m['prob'], 1),
            } for m in top],
        }

    # 当日热搜快照里没上龙虎榜的票直接跳过、往后顺延 → 排名跳号（1/2/3/5…）。
    stocks: List[Dict] = []
    seen = set()
    for h in hot:
        sym = str(h['symbol'] or '')
        if sym in seen:
            continue
        seen.add(sym)
        entry = smap.get(sym)
        if not entry or not entry['seats']:
            continue
        stocks.append(_card(sym, h['hot_rank'], h['name'], entry))

    # 热搜快照扫完仍不够：按净额绝对值补位，rank=0 前端显示「—」。
    for sym, entry in sorted(
            smap.items(),
            key=lambda kv: -abs(sum(v['net'] for v in kv[1]['seats'].values()))):
        if sym in seen:
            continue
        seen.add(sym)
        stocks.append(_card(sym, 0, entry['name'], entry))

    src_rows = conn.execute(
        'SELECT DISTINCT source FROM dragon_seat_daily WHERE trade_date=?', (day,)).fetchall()
    sources = sorted({str(r['source'] or '') for r in src_rows} - {''})
    return {
        'date': day, 'asOf': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'seatRows': len(seats), 'boardStocks': len(smap), 'stocks': stocks,
        'source': '+'.join(sources) if sources else '',
        'note': '盘后数据，仅复盘资金动向；席位净买入不是买入信号',
    }


def save_board_snapshot(day: str, board: Dict, conn: sqlite3.Connection) -> bool:
    """整包冻结某日榜单（同收评 daily_market_reviews 的整包 JSON）。"""
    try:
        _ensure_ddl(conn)
        conn.execute(
            'INSERT OR REPLACE INTO dragon_seat_board_snapshot '
            '(board_date,board_json,as_of,created_at) VALUES (?,?,?,?)',
            (day, _json.dumps(board, ensure_ascii=False),
             board.get('asOf', ''), datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
        conn.commit()
        return True
    except Exception as e:
        print(f'[席位存档] {day} 写入失败: {type(e).__name__}: {e}')
        return False


def load_board_snapshot(day: str, conn: sqlite3.Connection) -> Optional[Dict]:
    """读某日冻结榜单；坏 JSON 视为未命中，交由调用方重建。"""
    try:
        row = conn.execute(
            'SELECT board_json FROM dragon_seat_board_snapshot WHERE board_date=?',
            (day,)).fetchone()
        if not row:
            return None
        return _json.loads(row['board_json'])
    except (ValueError, TypeError, sqlite3.Error):
        return None


def available_board_days(conn: sqlite3.Connection, limit: int = 60) -> List[str]:
    """前端日期下拉：有存档的日子优先，其次是有席位数据的日子。"""
    rows = conn.execute(
        'SELECT board_date AS d FROM dragon_seat_board_snapshot '
        'UNION SELECT trade_date AS d FROM dragon_seat_daily '
        'ORDER BY d DESC LIMIT ?', (limit,)).fetchall()
    return [str(r['d']) for r in rows if r['d']]


def load_board(day: str = '', top_n: int = None, conn: Optional[sqlite3.Connection] = None) -> Dict:
    """读某日榜单：优先读冻结存档，未命中才实时构建；`top_n` 只做切片。

    从今往后每天盘后落库即存档，回看历史不再依赖"当前热搜榜"。
    """
    own = conn is None
    if own:
        conn = get_db_conn(fast_fail=True)
    try:
        _ensure_ddl(conn)
        day = day or (conn.execute(
            'SELECT max(board_date) FROM dragon_seat_board_snapshot').fetchone()[0]
            or conn.execute(
                'SELECT max(trade_date) FROM dragon_seat_daily').fetchone()[0] or '')
        if not day:
            return {'date': '', 'asOf': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                    'seatRows': 0, 'stocks': [], 'days': [],
                    'note': '尚无席位数据，先跑一次盘后刷新'}

        board = load_board_snapshot(day, conn)
        from_snapshot = board is not None
        if board is None:
            # 历史日期在存档功能上线前没有整包：用当日快照+当日涨幅现算一份，口径同样锚在当天。
            has_seat = conn.execute(
                'SELECT 1 FROM dragon_seat_daily WHERE trade_date=? LIMIT 1', (day,)).fetchone()
            if not has_seat:
                return {'date': day, 'asOf': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                        'seatRows': 0, 'stocks': [],
                        'days': available_board_days(conn),
                        'note': f'{day} 无席位数据'}
            board = _build_board(day, conn)

        n = int(top_n or DRAGON_SEAT_TOP_N)
        out = dict(board)
        out['stocks'] = list(board.get('stocks') or [])[:n]
        out['fromSnapshot'] = from_snapshot
        out['days'] = available_board_days(conn)
        return out
    finally:
        if own:
            conn.close()
