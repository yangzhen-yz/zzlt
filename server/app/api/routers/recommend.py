"""Domain router: recommend."""

from fastapi import APIRouter
from ..routes_state import *

router = APIRouter()

@router.get("/api/daily_recommendations", tags=["推荐记录"])
async def get_daily_recommendations():
    """历史推荐记录 + 实时盈亏（SWR：过期返旧档+后台刷新，2026-10-23）

    实测背景（本机直连）：30s 同步缓存时三次采样 14.6/183.8/518.2ms——
    命中 15ms，miss 要同步等全量历史票行情重算 500ms+。本接口无轮询
    （TabRecommend 只 onMounted 一次），用户体感 = 每次打开都可能转圈半秒。
    保存/删除推荐后由写接口调 _invalidate_daily_recs_cache 清档。
    """
    now = time.time()
    cached = _DAILY_RECS_CACHE.get('payload')
    if cached is not None and _daily_recs_cache_valid():
        age = now - _DAILY_RECS_CACHE['ts']
        if age < _DAILY_RECS_FRESH_TTL:
            return cached                      # 新鲜期：直接返
        _kick_daily_recs_refresh()             # 过期：返旧档 + 后台刷新
        return cached
    # 冷启动 / 写接口清档 / 版本或自然日已变：同步重建（唯一不可避免的等待路径）。
    # 2026-11-05：旧档失效时**绝不返旧档**——它缺当天记录，会骗用户去手动生成。
    try:
        payload = await _build_daily_recs_payload()
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"获取推荐记录失败: {str(error)}")
    with _DAILY_RECS_REFRESH_LOCK:
        _stamp_daily_recs_cache(payload)
    return payload


@router.get("/api/recommend-review", tags=["推荐记录"])
async def get_recommend_review_api(days: int = 30):
    """智能推荐复盘汇总（2026-10-12）：全量+近N天 T+1/T+3/T+5 胜率与盈亏、最好最差案例

    缓存与线程（2026-11-03 第 3 步）：实测原来**每次请求都现算**（11-03 夜连取三次
    1.82 / 1.16 / 0.88 秒，第二次不降＝根本没有缓存），而 `get_review_summary` 是同步
    函数、原来直接调 —— 那 0.8~1.8 秒全程压在事件循环上，正是 recommend-sim 上面注释
    写的"一进这页全站卡"那个教训的第三次重演。现在三件事一起做：TTL 命中直接返回
    （实测 0.010~0.012 秒）、未命中丢 `asyncio.to_thread` 算、**只有 `_REC_REVIEW_CACHE_DAYS`
    里那两档（前端真正在用的 30/120）进缓存**——自由参数 `days` 全收的话，缓存会被一串
    一次性 days 挤空（11-04 实测），白名单之外一律按请求现算。命中/写入都会刷新 `used`，
    超上限时按"最久没被访问"淘汰（`_remember_rec_review`/`_touch_rec_review`，兜底防线），
    并把数据时刻
    （cachedAt/cachedAgeSec）回给前端。
    关掉 `RECOMMEND_REVIEW_CACHE_ENABLED` = 回到每次现算、缓存表不写（仍走线程、仍回传时刻）。
    """
    try:
        from services.pick.recommend_review import get_review_summary
        key = int(days)
        now = time.time()
        hit = _REC_REVIEW_CACHE.get(key) if _rec_review_cacheable(key) else None
        if hit and (now - hit['ts']) < _REC_REVIEW_TTL:
            _touch_rec_review(key)
            return {"success": True, "data": _review_with_meta(hit['data'], hit['ts'])}
        if hit and (now - hit['ts']) < _SWR_STALE_MAX:
            # 过期但未超服役上限：立即返旧值，重算放后台线程。
            # 白名单外不进缓存的老行为保持不变。
            def _compute():
                return get_review_summary(days)

            def _remember(data):
                _remember_rec_review(key, data, time.time())

            _swr.try_refresh(_REC_REVIEW_CACHE, key, _compute,
                             label='rec-review', gap=120, max_keys=_REC_REVIEW_MAX_KEYS,
                             on_done=_remember)
            _touch_rec_review(key)
            return {"success": True, "data": _review_with_meta(hit['data'], hit['ts'])}
        data = await asyncio.to_thread(get_review_summary, days)
        ts = time.time()
        if _rec_review_cacheable(key):
            _remember_rec_review(key, data, ts)
        return {"success": True, "data": _review_with_meta(data, ts)}
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"获取推荐复盘失败: {str(error)}")


@router.get("/api/recommend-sim", tags=["推荐记录"])
async def get_recommend_sim_api(months: int = 3, capital: float = 100000,
                                gap: float = 5.0, lots: bool = True, bench: bool = False,
                                regime: bool = False, strict: bool = True,
                                window: str = '', rule: str = 'first'):
    """历史推荐的钱曲线（2026-10-18，复盘 → 回测曲线子页用）。

    两条真实成交口径（尾盘买 × 次日开盘卖/尾盘卖）一次算完，实现只在 `services/pick/rec_sim.py` 一份 ——
    命令行 `scripts/rec_exit_sim.py` 调的是同一个函数，页面与日志不会出现两套数。

    同步的 SQLite 读取全部丢进 `to_thread`：这个接口一次要读 85 只票的完整日K，
    压在事件循环上就是"一进这页全站卡"（rps/趋势扫描那个教训）。

    缓存的只有"六种口径的模拟结果"（0.17s 一次，底层数据一天才变），
    `daily`（每日监控点）**每次都重读**：它是 16:20/16:25 定时任务往里追加的时间序列，
    跟着缓存走就会出"曲线命中缓存 → 监控点停在 30 分钟前"的假象
    （今天就是这样：点已经落库了，页面还是空的）。

    `window`（2026-12-04）：传 `'14:30-14:57'` 就切到区间买入口径（读 5 分钟线逐 bar
    判"买不买得到"），不传/空串走老的 14:45 单点口径。区间口径的 key 带 `_win` 后缀，
    与老曲线并存，页面能并排对比；它不进缓存白名单以外的东西（参数只有两个字符串）。
    """
    import time as _t
    from services.pick import rec_sim
    win = rec_sim.parse_window(window)
    key = (months, capital, gap, lots, bench, bool(regime), bool(strict),
           win, rule if win else '')

    def _compute():
        return rec_sim.simulate(months=months, capital=capital,
                                auction_max_gap=gap, whole_lots=lots,
                                with_benchmark=bench, regime=bool(regime),
                                strict_seal=bool(strict),
                                entry_window=win, entry_rule=rule)

    try:
        # 2026-11-23（后续计划 §1 第 12 条）：cold 分支原来在事件循环里同步跑
        # （冷参数命中实测 excess 7.4s、review 9.39s，期间连 /api/health 都排队）。
        # 换 async 版并把同步 compute 丢线程池；fresh/stale 两条路径语义不变。
        raw, state = await _swr.async_swr_get(
            _REC_SIM_CACHE, key, lambda: asyncio.to_thread(_compute),
            ttl=_REC_SIM_TTL, stale_max=_SWR_STALE_MAX,
            label='rec-sim', gap=120, max_keys=12,
            cacheable=rec_params_cacheable(months, capital, gap, lots, bench, regime, strict,
                                           win, rule if win else ''))
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"回测曲线计算失败: {str(error)}")
    data = dict(raw)                       # 浅拷贝：别把 daily 写回缓存里那份
    try:
        data['daily'] = await asyncio.to_thread(rec_sim.daily_history, 40)
    except Exception as e:
        data['daily'] = []
        data['dailyError'] = str(e)[:120]
    return {'success': True, 'data': data, 'cached': state != 'cold', 'stale': state == 'stale'}


@router.get("/api/recommend-sim-trades", tags=["推荐记录"])
async def get_recommend_sim_trades_api(months: int = 3, capital: float = 100000,
                                       gap: float = 5.0, lots: bool = True,
                                       mode: str = 'open', limit: int = 2000,
                                       regime: bool = False, strict: bool = False,
                                       window: str = '', rule: str = 'first',
                                       with_open: bool = True):
    """回测曲线的逐笔成交明细（2026-12-04，用户"只有曲线没有买卖记录，无法信服"）。

    与 `/api/recommend-sim` 共用 `services/pick/rec_sim.py` 的 `plan()/run()`，
    绝不另写一套撮合：曲线和明细必须是同一笔账。这里**不进 SWR 缓存**——
    它是按需展开的一次性查询（约 0.2s），缓存反而会让"曲线已更新、明细还是旧的"。

    `mode` 只收 `open`/`close`；`limit` 夹在 1~5000，超出截断并由 `truncated` 标记。
    `window` 与曲线接口同义（`'14:30-14:57'` 切区间口径），明细的 note 里会写清
    "区间首根 14:35 成交"这种成交时刻，方便逐笔核对到底买在哪一根。

    `with_open`（2026-12-22，用户「买入是买入，卖出时卖出，不必非得成对出现」）：
    默认开着。盘中把当日日K（用实时行情合成）与当日 5 分钟线（区间口径用）喂给同一个
    `plan()`，于是**当天买进去的票立刻出现在明细里**（卖出日/卖价留空、标「持仓中·卖出待定」），
    等次日K入库后同一笔自然补成完整的一行。头条数字（笔成交/期末/合计/已实现/胜率/回撤）
    仍只统计已平仓，**与曲线逐分相等**；持仓中的钱单独一行说明，不混进已实现。
    """
    from services.pick import rec_sim
    if mode not in ('open', 'close'):
        raise HTTPException(status_code=400, detail="mode 只能是 open 或 close")
    if not 1 <= months <= 60:
        raise HTTPException(status_code=400, detail="months 需在 1~60 之间")
    _limit = max(1, min(int(limit), 5000))
    win = rec_sim.parse_window(window)
    live_bars, live_mins = {}, {}
    if with_open:
        try:
            from services.pick import rec_sim_live
            live_bars, live_mins = await rec_sim_live.intraday_buy_inputs(
                need_minutes=bool(win))
        except Exception as error:      # 行情/分钟线取不到就退回旧行为，不让整页 500
            live_bars, live_mins = {}, {}
            print(f'[成交明细] 盘中买入输入获取失败，退回「无当日K线」口径: {type(error).__name__}: {error}')
    try:
        data = await asyncio.to_thread(
            rec_sim.trades_detail, months=months, capital=capital, mode=mode,
            auction_max_gap=gap, whole_lots=lots, limit=_limit, regime=bool(regime),
            strict_seal=bool(strict), entry_window=win, entry_rule=rule,
            include_open=bool(with_open), live_bars=live_bars, live_mins=live_mins)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"成交明细计算失败: {str(error)}")
    return {'success': True, 'data': data}


@router.get("/api/recommend-sim-live", tags=["推荐记录"])
async def get_recommend_sim_live_api(mode: str = 'open', strict: bool = False):
    """回测页「今日盘中（实时）」板（2026-12-21，用户「当天盘中看不到操作，可信度差点」）。

    只读预览，不改回测口径、不写表、不进 SWR 缓存：当日主表推荐 + 实时行情给出
    「现在推了谁、买不买得到」，上一推荐日的主表推荐 + 实时今开/现价给出「今天卖得怎样」，
    并回传当日 `recommendation_batches` 每批留痕（生成时间 + 票），证明不是收盘后才挑的。
    收盘后（16:20 监控点 / 18:15 日K同步）仍以 `/api/recommend-sim` 与
    `/api/recommend-sim-trades` 的正式数字为准。
    """
    from services.pick import rec_sim_live
    if mode not in ('open', 'close'):
        raise HTTPException(status_code=400, detail="mode 只能是 open 或 close")
    try:
        data = await rec_sim_live.live_board(mode=mode, strict_seal=bool(strict))
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"盘中实时板计算失败: {str(error)}")
    return {'success': True, 'data': data}


@router.get("/api/recommend-batches", tags=["推荐记录"])
async def recommend_batches_api(date: str = ''):
    """当日各批次推荐回看（2026-10-21，2026-11-16 改主数据源）。

    原来只读 strategy_snapshot 的 stage='recommended'——那是**扫描层**的推荐档快照。
    11-01 起每批推荐都另存一行到 recommendation_batches（只追加），那才是"当天到底
    生成过哪几批、每批具体是哪几只票"的权威来源（含空仓哨兵批次）。11-16 起主表还
    改成保留"当日评分最高的一批"而不是最后一批，所以这里额外回传：
      · `active` —— 该批是否就是主表当前展示的那批（按 daily_recommendations.batch_ref 认）；
      · `cash`   —— 该批是空仓哨兵（不是故障，是正式风控输出）。
    11-01 之前的日期没有批次表，退回快照回看，字段口径不变。"""
    from datetime import datetime as _dt
    d = date or _dt.now().strftime('%Y-%m-%d')
    if not re.match(r'^\d{4}-\d{2}-\d{2}$', d):
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")

    def _read():
        from db.database import get_db_conn
        conn = get_db_conn()
        # 批次现场（周期/情绪分）：两个数据源共用，按 'HH:MM' 对齐
        m = {}
        try:
            for x in conn.execute(
                    "SELECT batch, cycle, cycle_score, recommended, market_change "
                    "FROM strategy_snapshot_batch WHERE snap_date=? ORDER BY batch", (d,)).fetchall():
                m[x['batch']] = dict(x)
        except Exception:
            m = {}
        # 主表现用批次（最优保护后不一定是最后一批）
        active_ref = None
        try:
            _r = conn.execute(
                'SELECT batch_ref FROM daily_recommendations WHERE rec_date=? '
                'AND batch_ref IS NOT NULL ORDER BY sort_order LIMIT 1', (d,)).fetchone()
            active_ref = _r[0] if _r else None
        except Exception:
            active_ref = None
        # ① 首选：真实落库批次（11-01 起只追加，被最优保护跳过的那批也在这里）
        rb = []
        try:
            rb = conn.execute(
                'SELECT id, batch_time, source, payload_hash, stocks_json '
                'FROM recommendation_batches WHERE rec_date=? ORDER BY id', (d,)).fetchall()
        except Exception:
            rb = []
        if rb:
            # 落库批次里 buyTiming 是结构化对象（不进这一行），timing 徽章从快照按
            # (批次分钟, 代码) 补齐——补不到就留空，不编。
            snap = {}
            try:
                for x in conn.execute(
                        "SELECT batch, symbol, timing, mode, rank FROM strategy_snapshot "
                        "WHERE snap_date=? AND stage='recommended'", (d,)).fetchall():
                    snap[(x['batch'], x['symbol'])] = dict(x)
            except Exception:
                snap = {}
            out = []
            for r in rb:
                try:
                    stocks = json.loads(r['stocks_json'] or '[]')
                except Exception:
                    stocks = []
                bt = r['batch_time'] or ''
                rows = []
                for s in stocks:
                    bsp = s.get('buySellPoints') or {}
                    timing = bsp.get('buyTiming')
                    if not isinstance(timing, str):
                        timing = ''
                    _sn = snap.get((bt[:5], s.get('symbol', ''))) or {}
                    rows.append({'symbol': s.get('symbol', ''), 'name': s.get('name', ''),
                                 'rank': _sn.get('rank') or len(rows) + 1,
                                 'score': s.get('score'),
                                 'timing': timing or (_sn.get('timing') or ''),
                                 'mode': (s.get('mode') or '') or (_sn.get('mode') or ''),
                                 'price': s.get('price'), 'change_percent': s.get('changePercent'),
                                 'isCash': bool(s.get('isCash'))})
                out.append({'batch': bt[:5] or bt, 'batchTime': bt, 'batchId': r['id'],
                            'meta': m.get(bt[:5]) or {}, 'stocks': rows,
                            'source': r['source'] or '',
                            'payloadHash': r['payload_hash'] or '',
                            'active': active_ref is not None and r['id'] == active_ref,
                            'cash': bool(rows) and all(x['isCash'] for x in rows),
                            'from': 'db'})
            return out
        # ② 退路：11-01 之前只有快照
        rows = conn.execute(
            "SELECT batch, symbol, name, rank, score, timing, mode, price, change_percent "
            "FROM strategy_snapshot WHERE snap_date=? AND stage='recommended' ORDER BY batch, rank",
            (d,)).fetchall()
        groups = {}
        for r in rows:
            g = groups.setdefault(r['batch'], [])
            g.append({k: r[k] for k in ('symbol', 'name', 'rank', 'score',
                                        'timing', 'mode', 'price', 'change_percent')})
        return [{'batch': b, 'batchTime': b, 'batchId': None, 'meta': m.get(b) or {},
                 'stocks': groups.get(b, []), 'source': '', 'payloadHash': '',
                 'active': False, 'cash': False, 'from': 'snapshot'}
                for b in sorted(set(groups) | set(m))]
    try:
        batches = await asyncio.to_thread(_read)
        # 2026-11-23：写入侧只跟当日最后一批比指纹，非连续重放同内容会多留一行。
        # "当天到底推了几次"按 payload_hash 去重才不虚高；rawCount 保留原始行数供对账。
        hashes = [b.get('payloadHash') for b in batches if b.get('payloadHash')]
        unique_count = len(set(hashes)) if hashes else len(batches)
        return {'success': True,
                'data': {'date': d, 'batches': batches,
                         'rawCount': len(batches), 'uniqueCount': unique_count}}
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"读取当日批次失败: {str(error)}")


@router.get("/api/recommend-sim-batch", tags=["推荐记录"])
async def get_recommend_sim_batch_api(months: int = 3, capital: float = 100000, gap: float = 5.0):
    """上午档 vs 下午档拆批次回测（2026-10-21）：名单从 strategy_snapshot 还原
    （10-19 起才有），撮合/费用/封板判据与末批曲线同一引擎（rec_sim._curve_stats）。
    只读本地两个 SQLite、一次约 0.1s，丢线程池 + 30 分钟缓存，同 recommend-sim 的规矩。"""
    key = ('batch', months, capital, gap)
    from services.pick import rec_sim_batch

    def _compute():
        return rec_sim_batch.simulate_batch(months=months, capital=capital,
                                            auction_max_gap=gap)

    try:
        raw, state = await _swr.async_swr_get(
            _REC_SIM_CACHE, key, lambda: asyncio.to_thread(_compute),
            ttl=_REC_SIM_TTL, stale_max=_SWR_STALE_MAX,
            label='rec-sim-batch', gap=120, max_keys=12,
            cacheable=rec_params_cacheable(months, capital, gap))
        data = raw
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"拆档回测计算失败: {str(error)}")
    return {'success': True, 'data': data, 'cached': state != 'cold', 'stale': state == 'stale'}


@router.get("/api/recommend-excess", tags=["推荐记录"])
async def get_recommend_excess_api(months: int = 6,
                                   slippage_bps: int = 10):
    """次日开盘买入、持有 1/3/5/10 日的**可执行超额**（2026-10-22，P0 评估基座）。

    为什么不塞进 /api/recommend-sim：主曲线 0.2 秒，这里要多算一遍选股范围等权基准
    （6 个月矩阵法**冷算实测 7.4 秒**，2026-10-27 单进程复测；早期写的 3.8 秒是推荐条数还少
    时量的，已不作数），同一个响应会让曲线白屏等它。页面并行请求，
    曲线先出来、这张表后补；30 分钟缓存，底层一天才变一次。

    口径固定为"推荐日下一交易日开盘买、持 N 个交易日开盘卖"，次日一字涨停买不到就跳过；
    基准是范围内**全部票**同一买入日、同一持有期等权，逐条配对后再平均。
    默认 6 个月而不是 3 个月：3 个月里 10 日样本不足 60 条，月度切片全是噪声。
    """
    if type(slippage_bps) is not int or not 0 <= slippage_bps <= 50:
        raise HTTPException(status_code=422, detail='slippage_bps must be an integer from 0 to 50')
    key = (months, slippage_bps)
    from services.pick import rec_sim
    try:
        data, state = await _swr.async_swr_get(
            _EXCESS_CACHE, key,
            lambda: asyncio.to_thread(rec_sim.open_hold_excess,
                                      months=months, slippage_bps=slippage_bps),
            ttl=_REC_SIM_TTL, stale_max=_SWR_STALE_MAX,
            label='rec-excess', gap=120, max_keys=6,
            cacheable=(months == 6 and slippage_bps in (0, 10, 20)))
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"可执行超额计算失败: {str(error)}")
    return {'success': True, 'data': data, 'cached': state != 'cold', 'stale': state == 'stale'}


@router.get("/api/shadow-eval", tags=["推荐记录"])
async def get_shadow_eval_api(limit: int = 30):
    """影子对照的每日监控点（2026-10-18，实施计划"工具：影子对照脚本"）。

    这里**只读 16:25 落库的那些点**，不现算：现算一次要读整段日K、还会因为窗口随日期
    漂移而让"今天的数字"和"上周的数字"不可比。计算逻辑只在 `scripts/shadow_eval.py` 一份。
    没跑过（表还没建）时返回 available=False 并说清第一个点什么时候来，不给空数组让人猜。
    """
    def _read():
        from db.database import get_db_conn
        conn = get_db_conn()
        try:
            cur = conn.execute("SELECT eval_date, window_days, real_days, events, "
                               "kept_n, kept_win, kept_avg, excl_n, excl_win, excl_avg, "
                               "gap_avg, gap_win, verdict FROM recommend_shadow_eval "
                               "ORDER BY eval_date DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in cur]
        except Exception:
            return None                       # 表还没建 = 这个监控今天才上线
        finally:
            conn.close()
    rows = await asyncio.to_thread(_read)
    from app.config import SHADOW_EVAL_MIN_DAYS
    if rows is None:
        return {'success': True,
                'data': {'available': False, 'rows': [], 'minDays': SHADOW_EVAL_MIN_DAYS,
                         'note': '影子对照由定时任务在交易日 16:25 写入 recommend_shadow_eval；'
                                 f'判定要攒满 {SHADOW_EVAL_MIN_DAYS} 个有真放行名单的交易日'}}
    return {'success': True,
            'data': {'available': bool(rows), 'rows': rows, 'minDays': SHADOW_EVAL_MIN_DAYS}}


@router.post("/api/daily_recommendations", tags=["推荐记录"])
async def post_daily_recommendations(record: Dict):
    try:
        if not record or 'date' not in record or not isinstance(record.get('daily_recommendations'), list):
            raise HTTPException(status_code=400, detail="无效的推荐记录格式")
        
        record['timestamp'] = int(datetime.now().timestamp() * 1000)
        
        daily_recommendations = load_daily_recommendations()
        
        existing_index = -1
        for i, r in enumerate(daily_recommendations):
            if r.get('date') == record['date']:
                existing_index = i
                break
        
        if existing_index != -1:
            daily_recommendations[existing_index] = record
        else:
            daily_recommendations.insert(0, record)
        
        saved = save_daily_recommendations(daily_recommendations, source='api')
        
        if saved:
            _invalidate_daily_recs_cache()      # 写后清档，避免旧档多显示一轮
            return {"success": True, "message": "推荐记录保存成功"}
        else:
            raise HTTPException(status_code=500, detail="保存推荐记录失败: save_daily_recommendations 返回 False（详见服务端日志）")
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"保存推荐记录失败: {str(error)}")


@router.delete("/api/daily_recommendations/{date}", tags=["推荐记录"])
async def delete_recommendation(date: str):
    try:
        daily_recommendations = load_daily_recommendations()
        original_length = len(daily_recommendations)
        daily_recommendations = [r for r in daily_recommendations if r.get('date') != date]
        
        if len(daily_recommendations) == original_length:
            raise HTTPException(status_code=404, detail="未找到该日期的推荐记录")
        
        # 2026-10-12 修复：save_daily_recommendations 只替换列表内日期的行，
        # 被过滤掉的日期必须显式 DELETE，否则旧行残留（端点曾返回"删除成功"但记录仍在）。
        save_daily_recommendations(daily_recommendations)
        delete_daily_recommendations_by_date(date)
        _invalidate_daily_recs_cache()          # 写后清档
        
        return {"success": True, "message": "推荐记录删除成功"}
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"删除推荐记录失败: {str(error)}")


@router.post("/api/generate-recommendations", tags=["推荐记录"])
async def generate_recommendations_api():
    """手动触发生成智能推荐并返回结果"""
    try:
        result = await _recommend_svc.auto_generate_recommendations_task()
        if result and result.get('recommendations'):
            return {"success": True, "recommendations": result['recommendations']}
        # 如果任务没有返回数据，尝试从数据库读取今天的推荐
        daily = load_daily_recommendations()
        today = date.today().isoformat()
        for r in daily:
            if r.get('date') == today:
                return {"success": True, "recommendations": r.get('daily_recommendations', [])}
        return {"success": False, "error": "生成推荐失败，请稍后重试"}
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"生成推荐失败: {str(error)}")
