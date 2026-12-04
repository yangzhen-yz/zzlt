"""minute_backfill.py - 批量回补 5 分钟线（2026-12-04）

为什么要有它：`minute_5m` 停在 2026-10-15，且原本只服务「15:05 采活跃票 ≤100 只」，
不是全市场。于是「14:30 时封没封板、当时什么价」这类问题在近 3 个月完全无法回答，
回测只能退化成"按 14:45 单点价、封死也算买到"的乐观假设。

`fetch_day()` 是**逐只逐日**拉的（一次分析上万请求，正是 baostock 判黑的触发方式）。
这里改成**按日期范围一次拉完**：实测单票 25 个交易日（1200 根）一次调用 2.8s，
80 只票约 4 分钟，比逐日拉快两个数量级。

用法：
  python scripts/minute_backfill.py --months 6                 # 近 6 个月的推荐票（默认）
  python scripts/minute_backfill.py --symbols sh600519,sz000001
  python scripts/minute_backfill.py --start 2026-09-01 --end 2026-12-04
  python scripts/minute_backfill.py --months 6 --dry-run       # 只算要拉多少，不落库

票池默认取 `daily_recommendations` 去重——回测只关心推过的票，不必拉全市场。
**不套 `market_cap.passes` 过滤**：那是选股用的门槛，补历史数据时按它筛会留下空洞。
"""
import argparse
import os
import socket
import sys
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.data import minute_history as MH  # noqa: E402
from services.data.kline_history import _to_baostock_code, ban_cooldown_remaining, note_ban  # noqa: E402

FIELDS = 'date,time,open,high,low,close,volume,amount'


def rec_symbols(months: int) -> list:
    """近 N 个月推荐过的票（去重）。"""
    import sqlite3
    from db.database import current_db_path
    since = (datetime.now() - timedelta(days=months * 31)).strftime('%Y-%m-%d')
    p = str(current_db_path()).replace('\\', '/')
    conn = sqlite3.connect('file:' + p + '?mode=ro', uri=True, timeout=10)
    try:
        rows = conn.execute(
            'SELECT DISTINCT symbol FROM daily_recommendations WHERE rec_date >= ?',
            (since,)).fetchall()
    finally:
        conn.close()
    return sorted({(r[0] or '').lower() for r in rows if r[0]})


def fetch_range(symbol: str, start: str, end: str):
    """一次拉 [start, end] 的全部 5 分钟线并落库，返回 (行数, 覆盖天数)。"""
    import baostock as bs
    code = symbol.lower()
    bs_code = _to_baostock_code(code[-6:])
    rs = bs.query_history_k_data_plus(
        bs_code, FIELDS, start_date=start, end_date=end, frequency='5', adjustflag='2')
    if rs.error_code != '0':
        raise RuntimeError(rs.error_msg)
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    payload, days = [], set()
    while rs.next():
        r = rs.get_row_data()
        if len(r) < 8:
            continue
        try:
            payload.append((code, r[0], r[1], float(r[2]), float(r[3]), float(r[4]),
                            float(r[5]), float(r[6]), float(r[7]), now))
            days.add(r[0])
        except ValueError:
            continue
    if payload:
        with MH._conn() as c:
            c.executemany('INSERT OR REPLACE INTO minute_5m VALUES (?,?,?,?,?,?,?,?,?,?)', payload)
            c.commit()
    return len(payload), len(days)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--months', type=int, default=6, help='取近 N 个月推荐票（默认 6）')
    ap.add_argument('--symbols', type=str, default='', help='逗号分隔的代码，给了就不用推荐票')
    ap.add_argument('--start', type=str, default='', help='起始日 YYYY-MM-DD')
    ap.add_argument('--end', type=str, default='', help='结束日 YYYY-MM-DD（默认今天）')
    ap.add_argument('--sleep', type=float, default=0.35, help='每只票之间停顿秒数（默认 0.35）')
    ap.add_argument('--dry-run', action='store_true', help='只列出票与区间，不拉取')
    args = ap.parse_args()

    end = args.end or datetime.now().strftime('%Y-%m-%d')
    start = args.start or (datetime.now() - timedelta(days=args.months * 31)).strftime('%Y-%m-%d')
    syms = ([s.strip().lower() for s in args.symbols.split(',') if s.strip()]
            if args.symbols else rec_symbols(args.months))
    if not syms:
        print('没有可补的票（推荐记录为空？）')
        return 1

    print(f'[分钟回补] 区间 {start} ~ {end}，{len(syms)} 只票')
    if args.dry_run:
        print('  dry-run，票池：', ','.join(syms[:20]) + (' ...' if len(syms) > 20 else ''))
        return 0

    socket.setdefaulttimeout(60)
    left = ban_cooldown_remaining()
    if left > 0:
        print(f'[分钟回补] baostock 冷却中（还剩 {int(left)} 分钟），本次不拉')
        return 2
    if not MH._login():
        print('[分钟回补] 登录失败')
        return 2

    ok = fail = total_rows = 0
    t0 = time.time()
    try:
        for i, sym in enumerate(syms, 1):
            left = ban_cooldown_remaining()
            if left > 0:
                print(f'[分钟回补] 触发冷却（还剩 {int(left)} 分钟），提前收工')
                break
            try:
                n, d = fetch_range(sym, start, end)
                if n:
                    ok += 1
                    total_rows += n
                    print(f'  [{i}/{len(syms)}] {sym}: {n} 根 / {d} 天')
                else:
                    print(f'  [{i}/{len(syms)}] {sym}: 无数据（停牌/未上市/代码错）')
            except Exception as e:
                fail += 1
                msg = str(e)
                print(f'  [{i}/{len(syms)}] {sym}: 失败 {msg[:80]}')
                if '10001011' in msg or '黑名单' in msg:
                    note_ban(f'分钟回补被拒绝: {msg}')
                    print('[分钟回补] 被判定限流，立即收工')
                    break
                if fail >= 15:
                    note_ban('分钟回补连续失败 15 次，判定限流', minutes=60)
                    print('[分钟回补] 连续失败过多，收工并冷却 60 分钟')
                    break
            time.sleep(args.sleep)
    finally:
        MH.logout()

    print(f'[分钟回补] 完成：成功 {ok} 只 / 失败 {fail} 只 / 落库 {total_rows} 根，'
          f'耗时 {(time.time() - t0) / 60:.1f} 分钟')
    print('[分钟回补] 库内统计：', MH.stats())
    return 0


if __name__ == '__main__':
    sys.exit(main())
