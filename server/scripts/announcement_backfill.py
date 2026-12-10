"""题材链成分股公告标题回补（2026-12-05）。

背景：`placement_announcement` 表原本只抓「当日推荐票」的增发类公告，
只覆盖 115 只票，导致题材真实性验证时风险提示公告只命中 1 笔。
东财公告接口实际能拉全市场、所有类型的公告标题（0.8s/页），
本脚本把题材链涉及的所有票（1328 只）的公告标题补进同一张表，
供 `analysis_out/theme_authenticity_probe.py` 验证「异常波动/风险提示」能否当分层证据。

复用 `placement.py` 的抓取/落库/熔断，不新写一套：
  - `_fetch_batch_announcements` 会拿窗口内**全部**公告标题
  - `_save_announcements` 落库（OR REPLACE）
  - `eastmoney_guard` 熔断判黑保护

用法：server/ 下 `../.venv/Scripts/python.exe scripts/announcement_backfill.py [--days 60]`
仅回补历史、不参与任何生产决策；失败只打日志，不改选股/推荐/评分。
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from typing import List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.config import SQLITE_DB_PATH  # noqa: E402
from services.data import eastmoney_guard, placement  # noqa: E402


def theme_codes() -> List[str]:
    conn = sqlite3.connect(SQLITE_DB_PATH)
    codes = set()
    try:
        for (m,) in conn.execute('SELECT members_json FROM theme_chain_daily'):
            try:
                for item in json.loads(m or '[]'):
                    s = (item[0] if isinstance(item, (list, tuple)) else str(item)).lower()
                    if s[:2] in ('sh', 'sz', 'bj'):
                        s = s[2:]
                    if len(s) == 6 and s.isdigit():
                        codes.add(s)
            except (ValueError, TypeError):
                continue
    finally:
        conn.close()
    return sorted(codes)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=int, default=60, help='回看窗口天数（默认60）')
    ap.add_argument('--limit', type=int, default=0, help='最多抓多少只（0=全量，调试用）')
    args = ap.parse_args()

    codes = theme_codes()
    if args.limit:
        codes = codes[:args.limit]
    print(f'[公告回补] 题材链去重 {len(codes)} 只，窗口 {args.days} 天')

    from datetime import datetime, timedelta
    cutoff = datetime.now() - timedelta(days=args.days)
    batch_size = placement._BATCH_SIZE
    ok = fail = 0
    t0 = time.time()
    for i in range(0, len(codes), batch_size):
        batch = codes[i:i + batch_size]
        if eastmoney_guard.skip('ann'):
            print(f'[公告回补] 熔断中，停止（已完成 {ok} 批），下轮可续跑')
            break
        try:
            rows = placement._fetch_batch_announcements(batch, cutoff)
            if rows:
                placement._save_announcements(rows)
            ok += 1
        except Exception as e:
            fail += 1
            print(f'[公告回补] 批 {i // batch_size + 1} 失败: {type(e).__name__}: {e}')
        if (i // batch_size + 1) % 10 == 0:
            print(f'[公告回补] 进度 {i + len(batch)}/{len(codes)}，'
                  f'耗时 {int(time.time() - t0)}s，成功 {ok} / 失败 {fail}')
        time.sleep(0.3)      # 轻微冷却，避免连续打接口

    conn = sqlite3.connect(SQLITE_DB_PATH)
    total = conn.execute('SELECT COUNT(*) FROM placement_announcement').fetchone()[0]
    syms = conn.execute('SELECT COUNT(DISTINCT stock_code) FROM placement_announcement').fetchone()[0]
    warn = conn.execute("SELECT COUNT(*) FROM placement_announcement "
                        "WHERE title LIKE '%异常波动%' OR title LIKE '%风险提示%'").fetchone()[0]
    conn.close()
    print(f'[公告回补] 完成：{ok} 批成功 / {fail} 批失败，耗时 {int(time.time() - t0)}s')
    print(f'[公告回补] 表内：{total} 条公告 / {syms} 只票 / 风险提示类 {warn} 条')


if __name__ == '__main__':
    main()
