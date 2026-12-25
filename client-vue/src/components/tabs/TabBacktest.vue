<template>
  <div class="bt">
    <div class="bt-topbar">
      <div>
        <h2 class="bt-title">回测曲线</h2>
        <p class="bt-sub">把历史推荐按买卖口径重放一遍：{{ meta }}</p>
      </div>
      <div class="bt-range">
        <button v-for="m in [3, 6, 12]" :key="m" class="bt-seg" :class="{ on: months === m }" @click="setMonths(m)">
          近{{ m }}个月
        </button>
      </div>
    </div>

    <div v-if="loading" class="bt-loading">正在按真实成交口径重放历史推荐…（首次约 1 秒，之后半小时走缓存）</div>
    <div v-else-if="error" class="bt-error">{{ error }}</div>

    <template v-else>
      <div class="bt-kpis">
        <div class="bt-kpi">
          <span class="bt-kpi-k">真实成交口径（一字封死买不到就剔除）· 次日开盘卖</span>
          <span class="bt-kpi-v" :class="signCls(head.retPct)">{{ fmt(head.end) }}</span>
          <span class="bt-kpi-x" :class="signCls(head.retPct)"
            >{{ pct(head.retPct) }} ｜ vs 背景 {{ vsBenchTxt(head) }}</span
          >
        </div>
        <div class="bt-kpi">
          <span class="bt-kpi-k">最深回撤（本金 {{ fmt(capital) }} 起）</span>
          <span class="bt-kpi-v loss">−{{ (head.mdd || 0).toFixed(1) }}%</span>
          <span class="bt-kpi-x">从你自己的前高往下量，见下方回撤图</span>
        </div>
        <div class="bt-kpi">
          <span class="bt-kpi-k">同期等权背景（{{ bench ? bench.count : '—' }} 只）</span>
          <span v-if="bench" class="bt-kpi-v" :class="signCls(bench.avgPct)">{{ pct(bench.avgPct) }}</span>
          <button v-else class="bt-mini" :disabled="benchLoading" @click="loadBench">
            {{ benchLoading ? '算背景…' : '算一下' }}
          </button>
          <span v-if="bench" class="bt-kpi-x">事后口径，只用来判行情冷热，不算严格基准</span>
        </div>
      </div>

      <section class="bt-card">
        <header class="bt-card-h">
          <h3>资金曲线</h3>
          <div class="bt-legend">
            <button
              v-for="c in curves"
              :key="c.key"
              class="bt-leg"
              :class="{ on: shown.has(c.key) }"
              @click="toggle(c.key)"
            >
              <i class="bt-swatch" :style="{ borderColor: hueOf(c), borderStyle: lineStyle(c) }"></i>{{ short(c) }}
            </button>
          </div>
        </header>
        <!-- 口径提醒（2026-12-04）：用户「有些票尾盘是封死涨停的，你根本买不到」。
             实线是乐观口径（含"按涨停价买回封票"的假设），虚线是严格口径，差距全写出来。 -->
        <div v-if="sealGap" class="bt-alert">
          <b>口径提醒</b>：实线是乐观口径（{{ sealGap.looseTrades }} 笔），其中
          <b>{{ sealGap.dropped }} 笔</b>是「14:45 记录价已等于涨停价、却按涨停价买入」的假设——
          那一刻已经封死，挂单就是排队，实际大概率买不到。虚线是严格口径（这
          {{ sealGap.dropped }} 笔视为买不到，只剩 {{ sealGap.strictTrades }} 笔）。
          两者差 <b>{{ sealGap.diff }}pp</b>：<b>近 3 个月真实下界是
          {{ sealGap.strictRet }}%</b>，乐观口径是 {{ sealGap.looseRet }}%。
        </div>
        <!-- 行情档位开关（2026-12-04）：用户问"仓位怎么不看行情"。默认关＝历史评估基准不变，
             打开后才按指数 MA20 三档缩放仓位，曲线与逐笔明细一起重算。 -->
        <div class="bt-regime-row">
          <button class="bt-regime" :class="{ on: regime }" @click="toggleRegime()">
            按行情调仓：{{ regime ? '开' : '关' }}
          </button>
          <!-- 区间买入（2026-12-04）：用户「不能取具体某一时刻，应该按区间随机买」。
               打开后改读 5 分钟线，逐根判"这一档到底买不买得到"，不再是 14:45 单点假设。 -->
          <button class="bt-regime" :class="{ on: useWindow }" @click="toggleWindow()">
            尾盘区间买入：{{ useWindow ? '开' : '关' }}
          </button>
          <span class="bt-regime-tip">
            强势 ×1.25、中性 ×1.0、弱势 ×0.6（总敞口同时收到 60%）；档位用<b>前一交易日</b>收盘与
            MA20 判定，不含未来信息。默认关，开关只影响这张表与曲线，不改线上参数。
          </span>
        </div>
        <div v-if="useWindow" class="bt-note">
          买入口径已切到<b>区间成交</b>：下单时刻 14:30，取 14:30–14:57 内的 5 分钟线，
          逐根判「这根 bar 里有没有低于涨停价的成交」——有才买得到，成交价取第一根可买 bar 的收盘价；
          整个区间都封死的票直接剔除。这取代了 14:45 单点价的乐观假设。
        </div>
        <!-- 区间口径的结论（2026-12-04）：这是本轮最重要的一个数——把"买不到"扣掉之后，
             能买的那部分本身就是亏的。不摆出来，用户会以为曲线是正的就能照着做。 -->
        <div v-if="windowGap" class="bt-alert">
          <b>区间口径对照</b>：老口径 {{ windowGap.oldTrades }} 笔、收益
          {{ windowGap.oldRet }}%；改成区间真实成交后只剩 <b>{{ windowGap.winTrades }} 笔</b>、
          收益 <b>{{ windowGap.winRet }}%</b>。被剔掉的 <b>{{ windowGap.dropped }} 笔</b>
          是「14:30–14:57 全程封死涨停、根本排不到」的票——而它们正是老口径全部正收益的来源。
          两者差 <b>{{ windowGap.diff }}pp</b>。结论：<b>买点怎么选都救不回来，问题在选股。</b>
        </div>
        <div v-if="regime && regimeInfo" class="bt-note">
          档位分布：强势 {{ regimeInfo.days.strong }} 天 / 中性 {{ regimeInfo.days.neutral }} 天 /
          弱势 {{ regimeInfo.days.weak }} 天；最近一档
          <b>{{ regimeInfo.last ? regimeInfo.last.label : '—' }}</b>
          <template v-if="regimeInfo.last">
            （上证 {{ regimeInfo.last.close }} vs MA20 {{ regimeInfo.last.ma20 }}，斜率
            {{ regimeInfo.last.slope > 0 ? '+' : '' }}{{ regimeInfo.last.slope }}）
          </template>
        </div>
        <div v-if="batchNote" class="bt-note">{{ batchNote }}</div>

        <svg
          class="bt-chart"
          :viewBox="`0 0 ${W} ${H}`"
          preserveAspectRatio="none"
          @click="onTap"
          @touchstart.passive="onTap"
        >
          <line v-for="g in yGrids" :key="'g' + g.v" :x1="PAD_L" :x2="W - PAD_R" :y1="g.y" :y2="g.y" class="bt-grid" />
          <line :x1="PAD_L" :x2="W - PAD_R" :y1="yOf(capital)" :y2="yOf(capital)" class="bt-zero" />
          <text v-for="g in yGrids" :key="'t' + g.v" :x="PAD_L - 6" :y="g.y + 3" class="bt-ax">{{ g.label }}</text>
          <text v-for="t in xTicks" :key="'x' + t.i" :x="t.x" :y="H - 6" class="bt-ax bt-ax-x">{{ t.label }}</text>

          <polyline
            v-for="c in visible"
            :key="c.key"
            :points="path(c)"
            class="bt-line"
            :stroke="hueOf(c)"
            :stroke-width="c.default ? 2.4 : 1.5"
            :stroke-dasharray="dashOf(c)"
            :opacity="c.default ? 1 : 0.8"
          />
          <g v-if="readIdx !== null">
            <line :x1="xOf(readIdx)" :x2="xOf(readIdx)" :y1="PAD_T" :y2="H - PAD_B" class="bt-cursor" />
            <circle
              v-for="c in visible"
              :key="'p' + c.key"
              :cx="xOf(readIdx)"
              :cy="yOf(navAt(c, readIdx))"
              r="3"
              :fill="hueOf(c)"
            />
          </g>
        </svg>

        <div class="bt-read">
          <template v-if="readRow">
            <span class="bt-read-d">{{ readRow.date }}</span>
            <span v-for="c in visible" :key="'r' + c.key" class="bt-read-i">
              <i class="bt-swatch" :style="{ borderColor: hueOf(c), borderStyle: lineStyle(c) }"></i>{{ short(c) }}
              <b :class="signCls(navAt(c, readIdx) - capital)">{{ fmt(navAt(c, readIdx)) }}</b>
            </span>
            <button class="bt-mini" @click="readIdx = null">清除</button>
          </template>
          <span v-else class="bt-read-hint"
            >在图上点一下可以看任意一天的余额。只保留<b>真实能买进卖出</b>的两条线：
            青＝次日开盘卖、橙＝次日尾盘卖；一字封死买不到就剔除，次日一字跌停卖不掉就顺延。
            虚线/点线是上午档/下午档拆批次对照，不参与主曲线结论。</span
          >
        </div>

        <header class="bt-card-h bt-dd-h">
          <h3>回撤（水下曲线）</h3>
          <em class="bt-dd-tip">0 ＝ 在你自己之前的最高点；越往下＝离前高越远。创新高就回到 0，横轴与上图同一天轴。</em>
        </header>
        <svg
          class="bt-chart bt-chart-3"
          :viewBox="`0 0 ${W} ${H3}`"
          preserveAspectRatio="none"
          @click="onTap"
          @touchstart.passive="onTap"
        >
          <line
            v-for="g in yGrids3"
            :key="'dg' + g.v"
            :x1="PAD_L"
            :x2="W - PAD_R"
            :y1="g.y"
            :y2="g.y"
            class="bt-grid"
          />
          <text v-for="g in yGrids3" :key="'dt' + g.v" :x="PAD_L - 6" :y="g.y + 3" class="bt-ax">{{ g.label }}</text>
          <text v-for="t in xTicks" :key="'dx' + t.i" :x="t.x" :y="H3 - 6" class="bt-ax bt-ax-x">{{ t.label }}</text>
          <line :x1="PAD_L" :x2="W - PAD_R" :y1="yOf3(0)" :y2="yOf3(0)" class="bt-zero" />
          <polyline
            v-for="c in visible"
            :key="'dl' + c.key"
            :points="path3(c)"
            class="bt-line"
            :stroke="hueOf(c)"
            :stroke-width="2"
            :stroke-dasharray="dashOf(c)"
          />
          <g v-if="readIdx !== null">
            <line :x1="xOf(readIdx)" :x2="xOf(readIdx)" :y1="PAD_T" :y2="H3 - PAD_B" class="bt-cursor" />
            <circle
              v-for="c in visible"
              :key="'dp' + c.key"
              :cx="xOf(readIdx)"
              :cy="yOf3((ddMap[c.key] || [])[readIdx] === undefined ? 0 : ddMap[c.key][readIdx])"
              r="3"
              :fill="hueOf(c)"
            />
          </g>
        </svg>
        <div class="bt-read">
          <template v-if="readRow">
            <span class="bt-read-d">{{ readRow.date }} 距前高</span>
            <span v-for="c in visible" :key="'dr' + c.key" class="bt-read-i">
              <i class="bt-swatch" :style="{ borderColor: hueOf(c), borderStyle: lineStyle(c) }"></i>{{ short(c) }}
              <b class="loss">{{ ((ddMap[c.key] || [])[readIdx] ?? 0).toFixed(1) }}%</b>
            </span>
          </template>
          <span v-else class="bt-read-hint">
            每条线最深的一格：
            <span v-for="c in visible" :key="'dw' + c.key">
              <i class="bt-swatch" :style="{ borderColor: hueOf(c), borderStyle: lineStyle(c) }"></i>{{ short(c) }}
              <b class="loss">−{{ Math.abs(ddWorst(c)).toFixed(1) }}%</b>
              {{ c.key === 'tailclose_open' ? '（≈ 表里 mdd，口径同一份 nav）' : '' }}
            </span>
            —— 回撤深度比"期末是正还是负"更能说明这套买法拿不拿得住。
          </span>
        </div>

        <div class="bt-daily">
          <div class="bt-daily-h">
            <span>每日监控点</span>
            <em>{{
              daily.length
                ? `已攒 ${daily.length} 天（16:20 落一次，窗口固定回看 3 个月）`
                : '还没跑过：定时任务 16:20 落第一个点（周末不跑）'
            }}</em>
          </div>
          <table v-if="daily.length" class="bt-daily-t">
            <thead>
              <tr>
                <th>日期</th>
                <th>真实成交·开盘卖</th>
                <th>真实成交·尾盘卖</th>
                <th>卖法差</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="d in daily.slice(-7).reverse()" :key="d.date">
                <td>{{ d.date.slice(5) }}</td>
                <td :class="signCls(d.tailcloseOpen)">{{ d.tailcloseOpen === null ? '—' : pct(d.tailcloseOpen) }}</td>
                <td :class="signCls(d.tailcloseClose)">{{ d.tailcloseClose === null ? '—' : pct(d.tailcloseClose) }}</td>
                <td v-if="d.tailcloseOpen !== null && d.tailcloseClose !== null"
                  :class="signCls(d.tailcloseOpen - d.tailcloseClose)">
                  {{ pct(d.tailcloseOpen - d.tailcloseClose) }}
                </td>
                <td v-else>—</td>
              </tr>
            </tbody>
          </table>
          <p v-else class="bt-fine">
            为什么要每天存一个点而不是每次现算：现算用的是"今天为止的全部推荐"，窗口天天在动，
            前两天的数字放在一起根本不可比。所有"放宽过滤 / 多推 / 改模式"的提案，
            验收标准都写成这一列（真实成交口径不恶化），没有这条序列就没有判据。
          </p>
        </div>
      </section>

      <!-- 今日盘中（实时，2026-12-21）：用户「当天盘中看不到操作，别人还以为是收盘后按具体
           情况才买的，可信度差点」。只做只读实时预览（当日主表推荐 + 实时行情 + 今日批次留痕），
           不改回测口径；收盘后 16:20 监控点 / 18:15 日K同步仍以正式数字为准。 -->
      <section class="bt-card">
        <header class="bt-card-h">
          <h3>今日盘中（实时）</h3>
          <div class="bt-live-h">
            <span v-if="live" class="bt-live-ts">
              {{ live.serverTime.slice(11) }} · {{ live.phaseLabel }}
              <template v-if="live.isTradingDay">· 日K最新 {{ (live.lastKlineDate || '—').slice(5) }}</template>
            </span>
            <button class="bt-mini" @click="loadLive()">刷新</button>
          </div>
        </header>
        <div v-if="liveLoading && !live" class="bt-note">正在拉实时行情…</div>
        <div v-else-if="liveError" class="bt-error">{{ liveError }}</div>
        <template v-else-if="live">
          <div v-if="!live.isTradingDay" class="bt-note">{{ live.notes[0] || '今日休市' }}</div>
          <template v-else>
            <div class="bt-live-block">
              <div class="bt-live-t">
                今日推荐
                <em v-if="live.todayRecsTime">
                  主表生成于 {{ live.todayRecsTime }}（批次 {{ live.todayRecsBatch }}）·
                  {{ live.isFinal ? '14:45 末批已定' : '14:45 末批才定' }}
                </em>
              </div>
              <div v-if="live.todayRecs.length" class="bt-td-scroll">
                <table class="bt-table bt-td-t">
                  <thead>
                    <tr>
                      <th class="bt-name">代码</th>
                      <th class="bt-name">名称</th>
                      <th>推荐价</th>
                      <th>现价</th>
                      <th>现涨幅</th>
                      <th class="bt-name">盘中状态</th>
                      <th class="bt-name" title="当日形态：收盘封死 / 触板未封住 / 未触板 / 一字买不到。鼠标悬停看这档形态的历史胜率与均值">当日形态</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="r in live.todayRecs" :key="r.symbol">
                      <td class="bt-name bt-code">{{ r.symbol }}</td>
                      <td class="bt-name">{{ r.name }}</td>
                      <td>{{ r.price ? r.price.toFixed(2) : '—' }}</td>
                      <td>{{ r.live ? r.live.price.toFixed(2) : '—' }}</td>
                      <td :class="signCls(r.live ? r.live.changePct : null)">
                        {{ r.live ? pct(r.live.changePct) : '—' }}
                      </td>
                      <td class="bt-name bt-live-st">{{ r.statusText }}</td>
                      <td class="bt-name bt-shape" :title="shapeTip(r.shape)">{{ r.shape || '—' }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <p v-else class="bt-fine">今天还没出推荐（首批 09:45 生成；若为空仓则当日无票）。</p>
            </div>

            <div v-if="live.dueSells.length" class="bt-live-block">
              <div class="bt-live-t">
                昨日推荐 · 今日卖出
                <em>
                  推荐日 {{ (live.prevRecDate || '').slice(5) }}，{{ live.mode === 'close' ? '尾盘卖按现价预估' : '开盘卖按今开' }}；
                  毛收益未扣费，收盘后以逐笔明细为准
                </em>
              </div>
              <div class="bt-td-scroll">
                <table class="bt-table bt-td-t">
                  <thead>
                    <tr>
                      <th class="bt-name">代码</th>
                      <th class="bt-name">名称</th>
                      <th>买入价</th>
                      <th>今开</th>
                      <th>现价</th>
                      <th>今开卖</th>
                      <th>现价卖</th>
                      <th class="bt-name">盘中状态</th>
                      <th class="bt-name" title="这一笔**买入日**的当日形态（鼠标悬停看该形态历史胜率与均值）">买入日形态</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="r in live.dueSells" :key="r.symbol">
                      <td class="bt-name bt-code">{{ r.symbol }}</td>
                      <td class="bt-name">{{ r.name }}</td>
                      <td>{{ r.buyPrice == null ? '—' : r.buyPrice.toFixed(2) }}</td>
                      <td>{{ r.open == null ? '—' : r.open.toFixed(2) }}</td>
                      <td>{{ r.price == null ? '—' : r.price.toFixed(2) }}</td>
                      <td :class="signCls(r.retOpenPct)">{{ r.retOpenPct == null ? '—' : pct(r.retOpenPct) }}</td>
                      <td :class="signCls(r.retNowPct)">{{ r.retNowPct == null ? '—' : pct(r.retNowPct) }}</td>
                      <td class="bt-name bt-live-st">{{ r.statusText }}</td>
                      <td class="bt-name bt-shape" :title="shapeTip(r.shape)">{{ r.shape || '—' }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>

            <div v-if="live.batches.length" class="bt-live-batches">
              <span class="bt-live-bt">今日批次留痕</span>
              <span v-for="(b, i) in live.batches" :key="i" class="bt-live-b">
                <b>{{ b.time }}</b>
                <template v-if="b.stocks.length">
                  {{ b.stocks.map(s => s.name + (s.score != null ? '(' + s.score + ')' : '')).join('、') }}
                </template>
                <template v-else>空仓</template>
              </span>
            </div>

            <p class="bt-fine">
              为什么盘中就能看到：推荐在 09:45 / 10:00 / 13:30 / 14:05 / 14:45 分批生成并即时落库
              （上面「生成于」就是主表那一批的落库时间，主表保留当日评分最高的一批）；买入价＝当日记录价、
              次日开盘卖。这里用实时行情算的是**盘中预览**：一字涨停（全天最低价贴涨停价）会按规则剔除，
              盘中开过板回封的按默认口径可买；收盘后 16:20 监控点、18:15 日K同步会把正式数字并进上面的曲线和逐笔明细。
            </p>
          </template>
        </template>
      </section>

      <!-- 逐笔成交明细（2026-12-04）：用户原话"只有曲线没有买卖记录，无法信服"。
           所以它默认就加载、默认展开，不用点任何按钮；口径跟主卡那条线完全同一套引擎
           （rec_sim.plan/run），切"次日尾盘卖"能看到同一批票换卖法的真实差别。 -->
      <section class="bt-card">
        <header class="bt-card-h">
          <h3>逐笔成交明细</h3>
          <div class="bt-td-tabs">
            <button
              v-for="m in TD_MODES"
              :key="m.k"
              class="bt-leg"
              :class="{ on: tdMode === m.k }"
              @click="switchTd(m.k)"
            >
              {{ m.label }}
            </button>
            <button
              class="bt-leg"
              :class="{ on: tdStrict }"
              title="严格口径：14:45 记录价已等于涨停价的票视为买不到"
              @click="switchTdStrict()"
            >
              {{ tdStrict ? '严格封板' : '乐观口径' }}
            </button>
            <button class="bt-mini bt-td-refresh" title="重新算一遍明细（盘中持仓中那几行会跟着变）" @click="loadTrades(tdMode)">
              刷新
            </button>
          </div>
        </header>

        <div v-if="tdLoading" class="bt-note">正在按曲线同一套撮合规则摊开逐笔成交…</div>
        <div v-else-if="tdError" class="bt-error">{{ tdError }}</div>
        <template v-else-if="td">
          <div class="bt-td-sum">
            <span><b>{{ td.summary.trades }}</b> 笔成交</span>
            <span>期末 <b :class="signCls(td.summary.end - td.capital)">{{ fmt(td.summary.end) }}</b></span>
            <span>合计 <b :class="signCls(td.summary.retPct)">{{ pct(td.summary.retPct) }}</b></span>
            <span>已实现 <b :class="signCls(td.summary.pnlTotal)">{{ signed(td.summary.pnlTotal) }}</b></span>
            <span>胜率 <b>{{ td.summary.winRate == null ? '—' : td.summary.winRate + '%' }}</b></span>
            <span>均笔 <b :class="signCls(td.summary.avgEqual)">{{ pct(td.summary.avgEqual) }}</b></span>
            <span>最大回撤 <b class="loss">−{{ td.summary.mdd }}%</b></span>
            <span>剔除 <b>{{ td.summary.skipped }}</b> 笔</span>
            <span v-if="td.summary.openCount" class="bt-td-open">
              持仓中 <b>{{ td.summary.openCount }}</b> 笔 · 成本 <b>{{ fmt(td.summary.openCost) }}</b>
              <i>（买入已发生，卖出待定，不计入已实现）</i>
            </span>
            <!-- 2026-12-25：中间那天买入的票（买得进去，但次日的日K还没入库 → 卖出价定不下来）
                 单独一组摆在持仓中下面；它们不占本回测资金、不进已实现，今晚日K入库后自动补成完整一笔。 -->
            <span v-if="td.summary.pendingCount" class="bt-td-open">
              待卖出 <b>{{ td.summary.pendingCount }}</b> 笔
              <i>（次日日K未入库 → 连卖出价都定不下来；<b>不占本回测资金、不计入已实现</b>，
                  今晚日K入库后自动补成完整一笔）</i>
            </span>
          </div>

          <!-- 桌面端让表格铺满卡片宽度（原来 display:block 的 table 只按内容收缩，
               1080 卡片右半边全空）；滚动交给外层 div，手机上表格仍有最小宽度、可横向滑。 -->
          <div class="bt-td-scroll">
            <table class="bt-table bt-td-t">
              <thead>
                <tr>
                  <th class="bt-name">买入日</th>
                  <th class="bt-name">卖出日</th>
                  <th class="bt-name">代码</th>
                  <th class="bt-name">名称</th>
                  <th v-if="regime" class="bt-name">档位</th>
                  <th>买价</th>
                  <th>卖价</th>
                  <th>股数</th>
                  <th>成本</th>
                  <th>回款</th>
                  <th>盈亏</th>
                  <th>收益率</th>
                  <th class="bt-name" title="这一笔买入日的当日形态（鼠标悬停看该形态历史胜率与均值）">形态</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="r in tdRows" :key="r.buyDate + r.symbol" :class="{ 'bt-td-openrow': r.open, 'bt-td-pendrow': r.pending }">
                  <td class="bt-name">{{ (r.buyDate || '').slice(5) }}</td>
                  <td class="bt-name" :title="r.statusText || ''">{{ r.pending ? '待入库' : (r.open ? '待卖' : (r.sellDate || '').slice(5)) }}</td>
                  <td class="bt-name bt-code">{{ r.symbol }}</td>
                  <td class="bt-name">{{ r.name }}</td>
                  <td v-if="regime" class="bt-name">{{ r.regime || '—' }}</td>
                  <td>{{ r.buyPrice.toFixed(2) }}</td>
                  <td>{{ r.sellPrice == null ? '—' : r.sellPrice.toFixed(2) }}</td>
                  <td>{{ r.shares == null ? '—' : r.shares }}</td>
                  <td>{{ r.cost == null ? '—' : fmt(r.cost) }}</td>
                  <td>{{ r.proceeds == null ? '—' : fmt(r.proceeds) }}</td>
                  <td :class="signCls(r.pnl)">{{ r.pnl == null ? '—' : signed(r.pnl) }}</td>
                  <td :class="signCls(r.ret)">{{ r.ret == null ? '—' : pct(r.ret) }}</td>
                  <td class="bt-name bt-shape" :title="shapeTip(r.shape)">{{ r.shape || '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <!-- 2026-12-07 用户反馈「只能一直点再显示50笔，无法回到上一步」：
               展开后给「上一步」按 50 笔回退；已全部展开时给「收起」回到首屏 15 笔。 -->
          <div v-if="tdTotalRows > 15" class="bt-td-more">
            <button v-if="tdLimit > 15" class="bt-mini bt-td-back" @click="tdLimitBack">
              ← 上一步（少 50 笔）
            </button>
            <button v-if="tdTotalRows > tdRows.length" class="bt-mini" @click="tdLimit += 50">
              再显示 50 笔（已显示 {{ tdRows.length }} / {{ tdTotalRows }}）
            </button>
            <button v-else-if="tdLimit > 15" class="bt-mini bt-td-back" @click="tdLimit = 15">
              收起（回到 15 笔）↑
            </button>
          </div>
          <p class="bt-fine">
            最近的在最上面。买入价＝当日真实推荐价（落在 [最低,最高] 之外说明期间除过权，退回复权收盘）；
            成本含佣金万 5（单笔最低 5 元）与过户费万 0.1，回款已扣印花税万 5；当日有几只就均分当时可用现金、
            100 股一手，所以高价票会少买——这就是曲线本身的口径，不是另算一套。
            价格为前复权价、按两位显示，成本/回款/盈亏是精确值；逐笔盈亏合计与「期末−期初」逐分对齐。
          </p>
          <p class="bt-fine">
            <b>「持仓中·卖出待定」的行</b>（2026-12-22）：买入已经发生、卖出还没定的那几笔 ——
            当天还在盘中（当日日K要等 18:15~20:15 才入库，这里用实时行情合成）或次日K还没入库。
            卖出日/卖价/回款/盈亏一律留空（没发生的事不编数），<b>不计入</b>「笔成交/期末/已实现/胜率」
            这些头条数字（那些仍只统计已平仓，与曲线逐分相等）；等次日K入库，同一笔自动变成完整的一行。
            打开「尾盘区间买入」时同样按区间口径逐根 5 分钟线判成交。
          </p>

          <!-- 当日形态分层（2026-12-22）：形态是实测上唯一有区分度的维度
               （评分 ≥70 档 t=0.01 已否证）。这里把"本窗口的真实分布"与
               "历史实测分层"一起摆出来，只描述事实，不改任何判据。 -->
          <div class="bt-shape-block">
            <div class="bt-live-t">
              当日形态分层
              <em>形态＝买入日当天的封板状态；悬停表格里的「形态」列看每档的历史胜率与均值</em>
            </div>
            <div v-if="shapeStatsRows.length" class="bt-td-scroll">
              <table class="bt-table bt-td-t">
                <thead>
                  <tr>
                    <th class="bt-name">形态</th>
                    <th>本窗口笔数</th>
                    <th>本窗口胜率</th>
                    <th>本窗口均笔</th>
                    <th>历史笔数</th>
                    <th>历史胜率</th>
                    <th>历史均笔</th>
                    <th>历史 t</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="s in shapeStatsRows" :key="s.shape">
                    <td class="bt-name">{{ s.shape }}</td>
                    <td>{{ s.now.n }}</td>
                    <td :class="signCls(s.now.meanRet)">{{ s.now.winRate == null ? '—' : s.now.winRate + '%' }}</td>
                    <td :class="signCls(s.now.meanRet)">{{ s.now.meanRet == null ? '—' : pct(s.now.meanRet) }}</td>
                    <td>{{ s.hist.n }}</td>
                    <td :class="signCls(s.hist.meanRet)">{{ s.hist.winRate == null ? '—' : s.hist.winRate + '%' }}</td>
                    <td :class="signCls(s.hist.meanRet)">{{ s.hist.meanRet == null ? '—' : pct(s.hist.meanRet) }}</td>
                    <td>{{ s.hist.t == null ? '—' : s.hist.t }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="bt-fine">本窗口还没有可分档的已平仓成交（持仓中的笔不计入分档）。</p>
            <p class="bt-fine">
              <b>历史数字的口径</b>：{{ shapeHistory.window }}，{{ shapeHistory.source }}；
              实测日 {{ shapeHistory.asOf }}。
              {{ shapeHistory.note }}
            </p>
            <p class="bt-fine">
              <b>前向对照</b>：{{ shapeForward.verdict }}
              <i>（{{ shapeForward.rule }}；影子腿口径＝推荐价→次日开盘，与上面「买价→卖价」不是同一口径，不可相减）</i>
              <template v-if="shapeForward.days">
                <br />已攒 {{ shapeForward.days }} 个交易日 /
                <template v-for="(v, k) in shapeForward.states" :key="k">
                  {{ k }} n={{ v.rows }} 胜率 {{ v.winRate == null ? '—' : v.winRate + '%' }}
                  均值 {{ v.meanRet == null ? '—' : pct(v.meanRet) }}；
                </template>
              </template>
            </p>
          </div>

          <details class="bt-td-skip">
            <summary>被剔除的 {{ td.skipped.length }} 笔：没买进去的票，逐条列原因</summary>
            <table class="bt-table">
              <thead>
                <tr>
                  <th class="bt-name">推荐日</th>
                  <th class="bt-name">代码</th>
                  <th class="bt-name">名称</th>
                  <th class="bt-name">原因</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(s, i) in td.skipped" :key="i">
                  <td class="bt-name">{{ (s.recDate || '').slice(5) }}</td>
                  <td class="bt-name bt-code">{{ s.symbol }}</td>
                  <td class="bt-name">{{ s.name }}</td>
                  <td class="bt-name">{{ s.reason }}</td>
                </tr>
              </tbody>
            </table>
          </details>
        </template>
      </section>

      <section class="bt-card">
        <header class="bt-card-h">
          <h3>推荐的真实胜率</h3>
          <span class="bt-note">{{ verdict }}</span>
        </header>
        <div v-if="!trend.length" class="bt-error">胜率走势暂无数据（复盘任务每天 16:10 跑，周末不更新）。</div>
        <template v-else>
          <svg class="bt-chart bt-chart-2" :viewBox="`0 0 ${W} ${H2}`" preserveAspectRatio="none">
            <line
              v-for="g in yGrids2"
              :key="'w' + g.v"
              :x1="PAD_L"
              :x2="W - PAD_R"
              :y1="g.y"
              :y2="g.y"
              class="bt-grid"
            />
            <text v-for="g in yGrids2" :key="'wt' + g.v" :x="PAD_L - 6" :y="g.y + 3" class="bt-ax">{{ g.label }}</text>
            <line :x1="PAD_L" :x2="W - PAD_R" :y1="yOf2(50)" :y2="yOf2(50)" class="bt-zero" />
            <polyline
              v-if="lineLow.length > 1"
              :points="lineLow"
              class="bt-line"
              stroke="var(--accent-info)"
              stroke-width="1.2"
              opacity=".65"
            />
            <polyline
              v-if="lineChase.length > 1"
              :points="lineChase"
              class="bt-line"
              stroke="var(--accent-secondary)"
              stroke-width="1.2"
              opacity=".65"
            />
            <polyline
              v-if="rollLow.length > 1"
              :points="rollLow"
              class="bt-line"
              stroke="var(--accent-info)"
              stroke-width="2.4"
            />
            <polyline
              v-if="rollChase.length > 1"
              :points="rollChase"
              class="bt-line"
              stroke="var(--accent-secondary)"
              stroke-width="2.4"
            />
            <text :x="W - PAD_R" :y="PAD_T + 12" class="bt-ax bt-ax-r">浅线＝逐日，粗线＝近5个交易日滚动</text>
          </svg>
          <div class="bt-legend bt-legend-2">
            <span class="bt-leg on"
              ><i class="bt-swatch" style="border-color: var(--accent-info)"></i>低吸参考价成交
              {{ aggTotal('t1') }}</span
            >
            <span class="bt-leg on"
              ><i class="bt-swatch" style="border-color: var(--accent-secondary)"></i>现价追入成交
              {{ aggTotal('exec_t1') }}</span
            >
          </div>
        </template>
        <div v-if="modeRows.length" class="bt-modes">
          <div class="bt-daily-h">
            <span>模式胜率榜</span>
            <em
              >标签从 10-19 的批次开始才有，此前记录都归"其他"<template v-if="reviewGenAt">
                · 汇总生成于 {{ reviewGenAt }}</template
              ></em
            >
          </div>
          <table class="bt-daily-t">
            <thead>
              <tr>
                <th>模式</th>
                <th>条数</th>
                <th>天数</th>
                <th>名次</th>
                <th>T+1 胜率</th>
                <th>T+1 均值</th>
                <th>T+3 胜率</th>
                <th>吃大面</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="m in modeRows" :key="m.mode">
                <td>{{ m.mode }}</td>
                <td>{{ m.n }}</td>
                <td>{{ m.days != null ? m.days + ' 天' : '—' }}</td>
                <td :class="signCls(m.rankDelta || 0)" :title="rankTip">{{ rankText(m) }}</td>
                <td :class="signCls((m.t1 || {}).win_rate - 50)">{{ fmtRate(m.t1) }}</td>
                <td :class="signCls((m.t1 || {}).avg)">{{ fmtAvg(m.t1) }}</td>
                <td>{{ fmtRate(m.t3) }}</td>
                <td>{{ m.noodle_count != null ? m.noodle_count + ' 条' : '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="bt-fine">{{ trendCaveat }}</p>
      </section>

      <section v-if="sh.rows.length || sh.note" class="bt-card">
        <details class="bt-det">
          <summary>影子规则对照（第1批「周期门槛线上化」的上线判据）· {{ shVerdict }}</summary>
          <p class="bt-fine">
            每天的推荐任务都会用"周期门槛 + 角色否决 + 不追高"这三条规则<b>另选一遍但不下单</b>，
            这里比的是<b>被它挡掉的票</b>和<b>它放行的票</b>第二天谁涨得好。 挡掉的确实更差 → 值得搬到线上；反过来更好 →
            这套规则在削收益，不能上。 判定要攒满 {{ sh.minDays || 10 }} 个<b>有真放行名单</b>的交易日（名单是 10-18
            才开始整份存的）， 不够就只报数不给结论。
          </p>
          <table class="bt-daily-t">
            <thead>
              <tr>
                <th>运行日</th>
                <th>真名单天数</th>
                <th>放行 T+1</th>
                <th>被挡 T+1</th>
                <th>均值差</th>
                <th>判定</th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="!sh.rows.length">
                <td colspan="6" class="bt-name">{{ sh.note || '还没有监控点' }}</td>
              </tr>
              <tr v-for="r in sh.rows" :key="r.eval_date">
                <td>{{ r.eval_date.slice(5) }}</td>
                <td>{{ r.real_days != null ? r.real_days + ' 天' : '—' }}</td>
                <td>{{ shCell(r.kept_n, r.kept_win, r.kept_avg) }}</td>
                <td>{{ shCell(r.excl_n, r.excl_win, r.excl_avg) }}</td>
                <td :class="signCls(r.gap_avg)">{{ r.gap_avg == null ? '—' : pct(r.gap_avg) }}</td>
                <td class="bt-name">{{ r.verdict }}</td>
              </tr>
            </tbody>
          </table>
          <p class="bt-fine">
            口径：当日复权收盘 → 次日复权收盘（两组同成本基准才可比）。 实现在
            <code>server/scripts/shadow_eval.py</code>，命令行跑
            <code>python scripts/shadow_eval.py</code> 得到同一批数。
          </p>
        </details>
      </section>

      <section class="bt-card">
        <details class="bt-det">
          <summary>两条真实成交口径的数字与"为什么这些数不能当承诺"</summary>
          <table class="bt-table">
            <thead>
              <tr>
                <th>口径</th>
                <th>期末</th>
                <th>收益</th>
                <th>vs 背景</th>
                <th>最深回撤</th>
                <th>成交/跳过</th>
                <th>胜率</th>
                <th>单笔均(加权)</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="c in curves" :key="'tb' + c.key" :class="{ dim: !shown.has(c.key) }">
                <td class="bt-name">
                  <i class="bt-swatch" :style="{ borderColor: hueOf(c), borderStyle: lineStyle(c) }"></i>{{ c.label }}
                </td>
                <td>{{ fmt(c.end) }}</td>
                <td :class="signCls(c.retPct)">{{ pct(c.retPct) }}</td>
                <td :class="signCls(vsBench(c))">{{ vsBenchTxt(c) }}</td>
                <td class="loss">−{{ c.mdd.toFixed(1) }}%</td>
                <td>{{ c.trades }} / {{ c.skipped }}</td>
                <td>{{ c.winRate }}%</td>
                <td :class="signCls(c.avgWeighted)">{{ pct(c.avgWeighted) }}</td>
              </tr>
            </tbody>
          </table>
          <div class="bt-why">
            <p><b>只算现实里做得到的成交，三条判据如下：</b></p>
            <ul>
              <li>
                一字封死涨停（全天最低价都没低于涨停价）的票<b>买不到</b>，直接剔除并计数：
                {{ metaRec }} 条里有 {{ sealedCount }} 条一字封死。盘中炸过板、出现过真实可买价的才算买进，
                买入价取当日真实存在过的推荐记录价或复权收盘价。已删除"封板也当买到""排板全成交"两条假设口径。
              </li>
              <li>次日一字跌停<b>卖不掉</b>，曲线里顺延到下一根K线才成交（一鸣食品 09-01 那种连吃两个一字）。</li>
              <li>
                日K是前复权、推荐价是当时实盘价，期间除过权就会<b>两个尺度对不上</b>，
                这类行的买入价退回当日复权收盘并单独计数。
              </li>
            </ul>
            <p class="bt-fine">
              分仓＝当日可用现金按推荐只数均分、100 股一手（高价票因此自动少买，这是真实约束）；
              费用＝买卖佣金万五（单边最低5元）+ 印花税万五（卖）+ 过户万0.1。
              曲线只统计<b>系统真的推过的票</b>，当天没推的看不见； 样本 {{ metaDays }} 个推荐日 /
              {{ metaRec }} 条，几十笔的量级上 ±5 个点都在噪声里， 别把任何一个期末数字当成预期。
            </p>
            <p class="bt-fine">
              数据时间 {{ generatedAt }}；同一套实现在 <code>server/services/pick/rec_sim.py</code>，命令行跑
              <code>python scripts/rec_exit_sim.py</code> 得到的是同一批数。
            </p>
          </div>
        </details>

        <details class="bt-det" :open="!!excess">
          <summary>
            次日开盘买入、拿 1/3/5/10 天：扣费后到底跑赢没有
            <em v-if="excess && excess.byDay['5']" :class="signCls(excess.byDay['5'].excess)">
              5 日超额 {{ pct(excess.byDay['5'].excess) }}
            </em>
            <em v-else-if="excessError" class="bt-ex-err">{{ excessError }}</em>
            <em v-else>正在算（冷启动约 8 秒）…</em>
          </summary>
          <template v-if="excess && excess.byDay['1']">
            <div class="bt-fine">
              {{ excess.feeModel || '双边费用按模拟器费率' }}；
              2026-11-24 起本页<b>不设滑点假设</b>（0 bp/边，买价不浮、卖价不压）；
              推荐与基准同口径配对，结论不依赖滑点档位（0/10/20 bp 的超额几乎相同）。
            </div>
            <table class="bt-table bt-ex-table">
              <thead>
                <tr>
                  <th>持有</th>
                  <th>配对 / 可算样本</th>
                  <th>扣费后均值</th>
                  <th>同期等权基准</th>
                  <th>超额</th>
                  <th>胜率</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="n in ['1', '3', '5', '10']" :key="'ex' + n">
                  <template v-if="excess.byDay[n]">
                    <td>{{ n }} 日</td>
                    <td>{{ excess.byDay[n].pairedN ?? '—' }} / {{ excess.byDay[n].totalN ?? '—' }}</td>
                    <td :class="signCls(excess.byDay[n].avg)">{{ pct(excess.byDay[n].avg) }}</td>
                    <td :class="signCls(excess.byDay[n].benchAvg)">{{ pct(excess.byDay[n].benchAvg) }}</td>
                    <td :class="signCls(excess.byDay[n].excess)">{{ pct(excess.byDay[n].excess) }}</td>
                    <td>{{ excess.byDay[n].winRate == null ? '—' : excess.byDay[n].winRate + '%' }}</td>
                  </template>
                </tr>
              </tbody>
            </table>
            <div class="bt-why">
              <p>
                这条回答的是"<b>这些票拿几天到底行不行</b>"，买价统一用<b>推荐日下一交易日开盘</b>， 不是推荐时的参考价
                —— 后者混着推荐当天已经涨过的那段，算出来会好看得不真实。
                基准是选股范围内<b>全部票</b>在同一买入日、同一持有期等权，逐条配对后平均，
                所以超额不是"策略均值减指数涨幅"这种假 alpha。推荐与基准应用同一套手续费，不设滑点假设。
              </p>
              <p class="bt-fine">
                窗口 {{ excess.since }} ~ {{ excess.until }} / {{ excess.recCount }} 条推荐 （固定 6
                个月，与上方曲线窗口无关）；买入价＝推荐日下一交易日真实开盘价，次日一字涨停（全天无可买价）跳过
                {{ excess.skipped['次日一字涨停买不到'] || 0 }} 条， 其余 K 线不足的样本单独计数、不进分母。
              </p>
              <p v-if="monthly5" class="bt-fine">逐月 5 日超额：{{ monthly5 }}</p>
              <p class="bt-fine">
                负超额的意思很直接：这批推荐次日开盘追进去、拿住，扣完费还不如同日买范围内一篮子。
                它和上面两条曲线不矛盾 —— 上面回答"次日就卖"，这里回答"拿几天"。
              </p>
              <p class="bt-fine">
                历史基准股票范围按当前选股范围回看，存在幸存者偏差；成交价取真实开盘/收盘，不是逐笔成交回报。
                前向样本仍需单独验证后才能判断策略是否有稳定超额。
              </p>
            </div>
          </template>
        </details>

        <details class="bt-det" :open="false">
          <summary>
            因子体检（每周六 08:30，本地库离线跑）
            <em v-if="labView" :class="signCls(labView.recExcess)"> 5 日超额 {{ pct(labView.recExcess) }} </em>
            <em v-else-if="labError" class="bt-ex-err">{{ labError }}</em>
            <em v-else>暂无体检结果</em>
          </summary>
          <template v-if="labView">
            <table class="bt-table bt-ex-table">
              <thead>
                <tr>
                  <th>因子</th>
                  <th>5 日 IC</th>
                  <th>t 值</th>
                  <th>Q5-Q1</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="f in labRows" :key="'lab' + f.k">
                  <td>{{ f.label }}</td>
                  <td :class="signCls(f.ic)">{{ f.ic > 0 ? '+' : '' }}{{ f.ic.toFixed(3) }}</td>
                  <td>{{ f.t > 0 ? '+' : '' }}{{ f.t.toFixed(2) }}</td>
                  <td :class="signCls(f.q)">{{ f.q > 0 ? '+' : '' }}{{ f.q.toFixed(2) }}%</td>
                </tr>
              </tbody>
            </table>
            <div class="bt-why">
              <p>
                横截面 Spearman IC，|t|&gt;2 才算有点信号。这份样本里
                <b>20 日反转最稳，缩量与最大单日涨幅取负也过 |t|&gt;3；</b>
                <b>负 IC 端最强的是涨停数与流动性</b>
                —— RPS 本质就是 60 日动量，所以只落影子、不直接加权。因子好不代表改评分就能赚钱， 还要过"同范围超额 +
                回撤不恶化"那道门槛。
              </p>
              <p class="bt-fine">
                窗口 {{ (labView.window || [])[0] }} ~ {{ (labView.window || [])[1] }} / {{ labView.rebalances }} 个截面
                / {{ labView.universe }} 只范围；推荐 {{ labView.recN }} 条，5 日扣费均值 {{ pct(labView.recMean) }}、
                超额 {{ pct(labView.recExcess) }}。只读本地日K、不联网，结果落 <code>eval_lab_runs</code>。
              </p>
            </div>
          </template>
        </details>
      </section>
    </template>
  </div>
</template>

<script setup>
  import { ref, computed, onMounted, onUnmounted } from 'vue'
  import { apiFetch } from '../../utils/helpers'
  import { domainOf, xAt, yAt, polyline, gridValues, rollingAvg, weightedRate } from '../../utils/chart'

  // 回测口径开关持久化（2026-12-05，用户「开关不应该是开启后永久生效吗？为什么每次刷新都是默认关」）。
  // 只存这一个页面/这一个浏览器，不改全局默认——首次访问仍是关（历史基准口径）。
  // 隐私模式 / 禁用存储时 try/catch 降级成"本次会话内有效"，不让页面崩。
  // 2026-12-23：用户反馈"打开后每次重启又关了"——localStorage 按 origin 隔离，
  // 换访问地址/清缓存/换浏览器就丢。改为按账号存服务端（/api/ui-prefs），
  // localStorage 保留作即时渲染与离线兜底，服务端有值时以服务端为准。
  const KEY_PREFIX = 'gupiao.bt.'
  function readPref(key) {
    try {
      return localStorage.getItem(KEY_PREFIX + key) === '1'
    } catch (e) {
      return false
    }
  }
  function writePref(key, on) {
    try {
      localStorage.setItem(KEY_PREFIX + key, on ? '1' : '0')
    } catch (e) {
      // 存储不可用时静默降级：开关本次会话内仍生效，只是刷新后回到默认
    }
  }
  function saveServerPref(key, on) {
    apiFetch('/api/ui-prefs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key, value: on ? '1' : '0' }),
      timeout: 4000,
    }).catch(() => { /* 写失败静默：localStorage 仍生效，下次切换再同步 */ })
  }
  async function loadServerPrefs() {
    try {
      const d = await apiFetch('/api/ui-prefs', { timeout: 3000 })
      const remote = (d && d.data) || {}
      for (const [key, refObj] of [['regime', regime], ['window', useWindow]]) {
        if (Object.prototype.hasOwnProperty.call(remote, key)) {
          const on = remote[key] === '1'
          refObj.value = on
          writePref(key, on)
        } else if (readPref(key)) {
          // 老用户本地已开、服务端尚无记录：把本地选择迁上去，避免升级后丢失
          saveServerPref(key, true)
        }
      }
    } catch (e) {
      /* 服务端偏好读不到：继续用 localStorage 初值 */
    }
  }

  const capital = 100000
  const months = ref(3)
  const loading = ref(true)
  const error = ref('')
  const data = ref(null)
  const trend = ref([])
  const modeBoard = ref({})
  const reviewGenAt = ref('') // /api/recommend-review 的 generated_at：模式榜数据是什么时候算的
  const sh = ref({ rows: [], note: '', minDays: 10 })
  const readIdx = ref(null)
  const excess = ref(null) // 次日开盘持有 N 日的可执行超额（独立接口，后到）
  const excessError = ref('')
  const slippageBps = ref(0) // 不设滑点假设；0/10/20bp 超额本就几乎相同
  const lab = ref(null) // 最近一次因子体检（每周六离线跑）
  const labError = ref('')
  const benchLoading = ref(false) // 同期等权背景单独要 2~3 秒，先出曲线再后台补它

  // 行情档位开关（2026-12-04）：默认关 —— 主曲线是历史评估基准，口径一改，
  // 之前看到的 6.77% 就不可比了。打开后曲线与逐笔明细一起按档位重算。
  // 2026-12-05：用户的"开"要跨刷新保留，初值从 localStorage 读。
  const regime = ref(readPref('regime'))
  const regimeInfo = computed(() => (data.value && data.value.regimeInfo) || null)

  // 双口径差距（2026-12-04）：乐观口径里有多少笔是"按涨停价买回封票"，
  // 以及严格口径下真实收益是多少。数字全部来自后端同一份 curves，不在前端自己算账。
  const strictCurve = computed(
    () => curves.value.find(c => c.key === 'tailclose_open_strict') || null
  )
  const sealGap = computed(() => {
    const loose = curves.value.find(c => c.key === 'tailclose_open')
    const strict = strictCurve.value
    if (!loose || !strict) return null
    const dropped = (loose.trades || 0) - (strict.trades || 0)
    if (dropped <= 0) return null
    return {
      dropped,
      looseTrades: loose.trades,
      strictTrades: strict.trades,
      looseRet: pct(loose.retPct),
      strictRet: pct(strict.retPct),
      diff: Math.abs((loose.retPct || 0) - (strict.retPct || 0)).toFixed(2),
    }
  })
  function toggleRegime() {
    regime.value = !regime.value
    writePref('regime', regime.value)
    saveServerPref('regime', regime.value)
    loadSim(!!bench.value, true)
    loadTrades(tdMode.value)
  }

  // 区间买入（2026-12-04）：用户「不能直接取具体某个时刻，而是应该按区间随机买」。
  // 打开后后端多算两条 `_win` 曲线（并排、不替换老口径），买不买得到由 5 分钟 bar
  // 逐根判定，不再靠 14:45 记录价猜。默认关 —— 老口径是历史基准；
  // 2026-12-05 起用户的"开"跨刷新保留（同上 localStorage）。
  const useWindow = ref(readPref('window'))
  const winCurve = computed(
    () => curves.value.find(c => c.key === 'tailclose_open_win') || null
  )
  // 区间口径 vs 老口径的差距：核心结论就是"能买的票本身是亏的"，
  // 这个数字必须直接摆出来，不能只藏在曲线里让人自己比对。
  const windowGap = computed(() => {
    if (!useWindow.value) return null
    const old = curves.value.find(c => c.key === 'tailclose_open')
    const win = winCurve.value
    if (!old || !win) return null
    return {
      oldTrades: old.trades,
      winTrades: win.trades,
      dropped: (old.trades || 0) - (win.trades || 0),
      oldRet: pct(old.retPct),
      winRet: pct(win.retPct),
      diff: Math.abs((old.retPct || 0) - (win.retPct || 0)).toFixed(2),
    }
  })
  function toggleWindow() {
    useWindow.value = !useWindow.value
    writePref('window', useWindow.value)
    saveServerPref('window', useWindow.value)
    loadSim(!!bench.value, true)
    loadTrades(tdMode.value)
  }

  // 逐笔成交明细（2026-12-04）：用户"只有曲线没有买卖记录，无法信服"。
  // 独立接口按需算（约 0.2s、不进 SWR 缓存，避免"曲线已更新、明细还是旧的"），
  // 但首屏自动拉一次，默认就展开——藏在折叠里等于没给。
  const TD_MODES = [
    { k: 'open', label: '次日开盘卖' },
    { k: 'close', label: '次日尾盘卖' },
  ]
  const tdMode = ref('open')
  const tdStrict = ref(false)   // 明细口径：false=乐观（含按涨停价买回封票），true=严格封板
  const td = ref(null)
  const tdLoading = ref(false)
  const tdError = ref('')
  // 首屏 15 条（2026-12-04 用户反馈）：50 条把页面拉太长，看最近两三周足够，
  // 想往后翻再点"再显示 50 笔"。
  const tdLimit = ref(15)
  // 2026-12-22：「买入是买入，卖出时卖出，不必成对出现」—— 持仓中的行（买入已发生、
  // 卖出还没定：盘中实时、或次日K未入库）排在最上面（它们是最近发生的），
  // 已平仓的照旧倒序（最近在上）。持仓中的行不进「笔成交/已实现」那些头条数字。
  const tdOpenRows = computed(() => ((td.value && td.value.openRows) || []))
  // 待卖出·次日日K未入库（2026-12-25）：中间那天买入的票 —— 买得进去，但次日的日K还没入库
  //（当日日K 18:15~20:15 才同步），卖出价定不下来。排在持仓中下面、已平仓上面；
  // 不进已实现、不占本回测资金（所以股数/成本是空的），今晚日K入库后自动补成完整一笔。
  const tdPendingRows = computed(() => ((td.value && td.value.pendingRows) || []))
  const tdRows = computed(() => {
    const opens = ((td.value && td.value.openRows) || [])
    const pending = ((td.value && td.value.pendingRows) || [])
    const closed = ((td.value && td.value.rows) || []).slice().reverse()
    return [...opens, ...pending, ...closed].slice(0, tdLimit.value)
  })
  // 「再显示 50 笔」的分母：持仓中与待卖出的也算一笔（它们就在最上面）
  const tdTotalRows = computed(() =>
    ((td.value && td.value.rows) || []).length + ((td.value && td.value.openRows) || []).length +
    ((td.value && td.value.pendingRows) || []).length
  )
  // 回退一步：tdLimit 只会是 15 + 50n（加载时重置为 15），所以减 50 一定回到
  // 上一次真正点过的档位，不会被 rows.length 截断成 49 这种奇怪的中间态。
  function tdLimitBack() {
    tdLimit.value = Math.max(15, tdLimit.value - 50)
  }
  // 带符号的金额：+210 / −143（负数用真减号，和页面其它地方一致）
  const signed = v => {
    const n = Number(v) || 0
    return `${n > 0 ? '+' : n < 0 ? '−' : ''}${Math.abs(Math.round(n)).toLocaleString('zh-CN')}`
  }
  async function loadTrades(mode, silent = false) {
    if (!silent) tdLoading.value = true
    tdError.value = ''
    try {
      const d = await apiFetch(
        `/api/recommend-sim-trades?months=${months.value}&mode=${mode}&capital=${capital}` +
          `&regime=${regime.value ? 1 : 0}&strict=${tdStrict.value ? 1 : 0}` +
          `&window=${useWindow.value ? '14:30-14:57' : ''}&with_open=1`,
        { timeout: 30000 }   // 与主曲线同一套引擎，冷算同样可能超过默认 10s
      )
      td.value = d.data
      // 静默刷新（盘中 30 秒轮询）不重置用户展开的档位，否则每 30 秒把表格弹回 15 行
      if (!silent) tdLimit.value = 15
    } catch (e) {
      if (!silent || !td.value) tdError.value = '逐笔成交明细加载失败：' + (e.message || e)
    } finally {
      if (!silent) tdLoading.value = false
    }
  }
  function switchTd(mode) {
    if (tdMode.value === mode) return
    tdMode.value = mode
    loadTrades(mode)
    loadLive(true)
  }
  function switchTdStrict() {
    tdStrict.value = !tdStrict.value
    loadTrades(tdMode.value)
    loadLive(true)
  }

  // ── 当日形态（2026-12-22）────────────────────────────────────────────
  // 形态＝**买入日**当天的封板状态：收盘封死 / 触板未封住（炸板）/ 未触板 / 一字买不到。
  // 调研实测（尾盘买→次日开盘卖、扣双边费、剔除一字板）：形态的区分度远大于评分
  // （评分 ≥70 档 t=0.01，已否证）；唯一稳的正形态是「收盘封死」，但它依赖
  // "尾盘排板真能成交"——日K分辨不出，所以**只摆事实、不改判据**。
  const SHAPE_ORDER = ['收盘封死', '触板未封住', '未触板', '一字买不到', '盘中封板', '盘中触板']
  const shapeHistory = computed(() => (td.value && td.value.shapeHistory) || (live.value && live.value.shapeHistory) || {})
  const shapeForward = computed(() => (td.value && td.value.shapeForward) || (live.value && live.value.shapeForward) || {})
  // 本窗口分档（后端算好，前端只摆）：与历史分层并排，一眼看出"这批票里好形态占多少"
  const shapeStatsRows = computed(() => {
    const now = ((td.value && td.value.shapeStats) || {}).shapes || {}
    const hist = shapeHistory.value.rows || {}
    const keys = [...new Set([...SHAPE_ORDER, ...Object.keys(now)])]
    return keys
      .filter(k => now[k] || hist[k])
      .map(k => ({
        shape: k,
        now: now[k] || { n: 0, winRate: null, meanRet: null },
        hist: hist[k] || { n: '—', winRate: null, meanRet: null, t: null },
      }))
  })
  // 悬停提示：这档形态的历史胜率/均值/笔数 + 当前窗口的实测
  function shapeTip(shape) {
    if (!shape) return ''
    const hist = (shapeHistory.value.rows || {})[shape]
    const now = (((td.value && td.value.shapeStats) || {}).shapes || {})[shape]
    const out = ['当日形态：' + shape]
    if (hist && hist.n !== '—' && hist.n != null) {
      const sgn = hist.meanRet > 0 ? '+' : ''
      out.push('历史（' + (shapeHistory.value.window || '历史样本') + '）：' + hist.n + ' 笔 / 胜率 ' + hist.winRate + '% / 均值 ' + sgn + hist.meanRet + '%' + (hist.t != null ? ' / t=' + hist.t : ''))
    } else {
      out.push('历史样本里没有这一档')
    }
    if (now) {
      const sgn = now.meanRet > 0 ? '+' : ''
      out.push('本窗口：' + now.n + ' 笔 / 胜率 ' + now.winRate + '% / 均值 ' + sgn + now.meanRet + '%')
    }
    out.push('形态只描述历史分布，不构成买卖建议；本页不改任何判据')
    return out.join('\n')
  }

  // 今日盘中（实时，2026-12-21）：用户「当天盘中看不到操作，可信度差点」。
  // 只读预览：当日主表推荐 + 实时行情 + 今日批次留痕；盘中每 30 秒静默刷新，
  // 非交易时段不轮询（页面开着也不空打接口）。
  const live = ref(null)
  const liveLoading = ref(false)
  const liveError = ref('')
  let liveTimer = null
  const LIVE_PHASES = ['auction', 'morning', 'lunch', 'mid', 'tail']
  async function loadLive(silent = false) {
    if (!silent) liveLoading.value = true
    liveError.value = ''
    try {
      const d = await apiFetch(
        `/api/recommend-sim-live?mode=${tdMode.value}&strict=${tdStrict.value ? 1 : 0}`,
        { timeout: 15000 }
      )
      if (d && d.data) live.value = d.data
      else if (d && d.detail) liveError.value = '盘中实时板加载失败：' + d.detail
    } catch (e) {
      if (!live.value) liveError.value = '盘中实时板加载失败：' + (e.message || e)
    } finally {
      liveLoading.value = false
    }
  }

  const W = 760,
    H = 230,
    H2 = 160,
    H3 = 140, // 回撤（水下）图：只看 0 到最深，比资金曲线矮
    PAD_L = 54,
    PAD_R = 10,
    PAD_T = 12,
    PAD_B = 22
  // 颜色只表达"卖法"，线型表达"入口"。A股是红涨绿跌，所以红/绿这两个语义色
  // 一律留给数字本身（赚了红、亏了绿），曲线不碰它们，免得看图的人在颜色上读反。
  const HUE = { open: 'var(--accent-info)', close: 'var(--accent-warning)' }
  // am/pm＝上午档/下午档拆批次线（2026-10-21）：虚线/点线只用来区分拆档，不参与主曲线结论
  const DASH = { tailclose: null, am: '9 3', pm: '2 3' }
  const linestyleOf = c =>
    c.entry === 'am' ? 'dashed' : c.entry === 'pm' ? 'dotted' : 'solid'

  const curves = computed(() => (data.value && data.value.curves) || [])
  const batchNote = ref('')
  const shown = ref(new Set())
  const visible = computed(() => curves.value.filter(c => shown.value.has(c.key)))
  const byKey = k => curves.value.find(c => c.key === k) || { retPct: 0, end: capital, nav: [], mdd: 0 }
  // 2026-11-24：假设口径（auction/filled）已从引擎与页面彻底删除，首屏只画两条真实成交曲线。
  // 2026-12-04：再加两条"严格封板"虚线——14:45 记录价已等于涨停价的票视为买不到，
  // 与乐观口径并排，差距就是"买不到的票贡献了多少"。四条一起默认显示，不让人只看好看的那条。
  const PRIOR_SHOWN = ['tailclose_open', 'tailclose_close',
    'tailclose_open_strict', 'tailclose_close_strict',
    // 2026-12-04 区间口径：只在开关打开时后端才会返回这两条，filter 会自动跳过不存在的
    'tailclose_open_win', 'tailclose_close_win']
  const head = computed(() => byKey('tailclose_open')) // 主卡＝唯一可执行的买入口径
  const bench = computed(() =>
    data.value && data.value.benchmark && data.value.benchmark.available ? data.value.benchmark : null
  )
  // 相对同期等权背景（bench 到位才算，算不出就显示 —，不假装跑赢）
  const vsBench = c => (bench.value ? c.retPct - bench.value.avgPct : null)
  const vsBenchTxt = c => {
    const v = vsBench(c)
    return v == null ? '—' : `${v > 0 ? '+' : ''}${v.toFixed(1)}pp`
  }
  const generatedAt = computed(() => (data.value && data.value.generatedAt) || '')
  const w = computed(() => (data.value && data.value.window) || {})
  const metaDays = computed(() => w.value.recDays || 0)
  const metaRec = computed(() => w.value.recCount || 0)
  const meta = computed(
    () => `${w.value.since || '—'} → ${w.value.until || '—'}，${metaDays.value} 个推荐日 / ${metaRec.value} 条推荐`
  )
  // 14:45 快照里已经封死的推荐条数：这个数字决定"尾盘买入"那一档有多少票根本买不到
  const sealedCount = computed(() => {
    const s = byKey('tailclose_open').skipReasons || {}
    return Object.entries(s)
      .filter(([k]) => k.includes('一字') || k.includes('买不到'))
      .reduce((a, [, v]) => a + v, 0)
  })

  // 每日监控点：16:20 定时任务落的 rec_sim_daily，按日期归并成"三种入口各一列"
  const daily = computed(() => {
    const by = {}
    ;(data.value.daily || []).forEach(r => {
      const d = (by[r.run_date] = by[r.run_date] || {
        date: r.run_date, tailcloseOpen: null, tailcloseClose: null
      })
      if (r.mode === 'open' && r.entry === 'tailclose') d.tailcloseOpen = r.ret_pct
      if (r.mode === 'close' && r.entry === 'tailclose') d.tailcloseClose = r.ret_pct
    })
    return Object.values(by).sort((a, b) => (a.date < b.date ? -1 : 1))
  })

  // 模式榜：by_mode 的键是中文模式名，值就是 _aggregate 的结构（t1/t3/exec_t1/noodle_count）
  const modeRows = computed(() =>
    Object.entries(modeBoard.value || {})
      .filter(([, v]) => v && v.t1)
      .map(([mode, v]) => ({ mode, ...v }))
  )
  // 名次列（2026-10-30 借鉴老王量化组合榜）：#N + 较前一交易日的升降（▲红=上升，▼绿=下降）
  const rankTip = '按 T+1 胜率排名（样本 ≥5 才参与）；▲▼ 是与截至前一交易日名次比的升降'
  const rankText = m => {
    if (m.rank == null) return '—'
    const base = `#${m.rank}`
    if (m.rankDelta == null) return base
    if (m.rankDelta > 0) return `${base} ▲${m.rankDelta}`
    if (m.rankDelta < 0) return `${base} ▼${-m.rankDelta}`
    return `${base} —`
  }
  const fmtRate = o => (o && o.win_rate != null ? `${o.win_rate}%（${o.n} 条）` : '—')
  const fmtAvg = o => (o && o.avg != null ? `${o.avg > 0 ? '+' : ''}${o.avg}%` : '—')

  function toggle(k) {
    const n = new Set(shown.value)
    if (n.has(k)) {
      n.delete(k)
    } else {
      n.add(k)
    }
    shown.value = n
  }
  const hueOf = c => HUE[c.mode] || 'var(--text-tertiary)'
  // 严格封板口径（2026-12-04）一律画虚线：同一卖法同色，靠线型区分"乐观/严格"，
  // 这样图例里 4 条线是两组对照，而不是四种不相干的颜色。
  // 线型表达"口径"：区间口径点划线、严格口径虚线、主口径实线。
  // 区间口径优先判（它的 window 字段非空），否则 strict 那条也会命中。
  const dashOf = c => (c.window ? '7 2 2 2' : c.strict ? '5 3' : DASH[c.entry])
  const lineStyle = c => (c.strict ? 'dashed' : linestyleOf(c))
  const short = c =>
    (c.sideLabel
      ? `${c.sideLabel}·${c.modeLabel}`
      : `${c.entryLabel.split('（')[0]}·${c.modeLabel}`) + (c.strict ? '·严格封板' : '')

  /* ---------- 资金曲线（坐标换算全在 utils/chart.js，那边有 Node 断言） ---------- */
  const BOX = { w: W, h: H, pl: PAD_L, pr: PAD_R, pt: PAD_T, pb: PAD_B }
  const BOX2 = { w: W, h: H2, pl: PAD_L, pr: PAD_R, pt: PAD_T, pb: PAD_B }
  const allDates = computed(() => {
    const set = new Set()
    curves.value.forEach(c => (c.nav || []).forEach(p => set.add(p.date)))
    return [...set].sort()
  })
  const navAt = (c, i) => {
    const d = allDates.value[i]
    const hit = (c.nav || []).find(p => p.date === d)
    if (hit) return hit.nav
    const prev = [...(c.nav || [])].reverse().find(p => p.date <= d)
    return prev ? prev.nav : capital // 这条线还没开始买 = 现金原样
  }
  const seriesOf = c => allDates.value.map((_d, i) => navAt(c, i))
  const dom = computed(() => domainOf(visible.value.map(seriesOf), capital))
  const xOf = i => xAt(i, allDates.value.length, BOX)
  const yOf = v => yAt(v, dom.value[0], dom.value[1], BOX)
  const path = c => polyline(seriesOf(c), dom.value[0], dom.value[1], BOX)
  const yGrids = computed(() =>
    gridValues(dom.value[0], dom.value[1], 3).map(v => ({ v, y: yOf(v), label: (v / 10000).toFixed(1) + '万' }))
  )
  const xTicks = computed(() => {
    const n = allDates.value.length
    if (!n) return []
    const step = Math.max(1, Math.floor((n - 1) / 5))
    const out = []
    for (let i = 0; i < n; i += step) out.push({ i, x: xOf(i), label: allDates.value[i].slice(5) })
    // 末点必须标出来（那是"到今天"），但离上一格太近会叠成 "10-30-02" 这种糊字：
    // 太近就替换掉上一格，而不是再挤一个进去（2026-11-02 实拍发现）
    if (out[out.length - 1].i !== n - 1) {
      const last = { i: n - 1, x: xOf(n - 1), label: allDates.value[n - 1].slice(5) }
      if (n - 1 - out[out.length - 1].i < Math.max(2, step / 2)) out[out.length - 1] = last
      else out.push(last)
    }
    return out
  })
  const readRow = computed(() => (readIdx.value === null ? null : { date: allDates.value[readIdx.value] }))

  /* ---------- 回撤（水下曲线，2026-11-02 加）----------
   * 为什么单开一张：资金曲线全在本金线下时，人只看得出"在亏"，看不出"什么时候最深、
   * 有没有回到过前高"。这里画的是**相对自己之前最高点的跌幅**：0 线＝当时的峰值，
   * 越往下越深；一旦创新高就回到 0。表里那个 mdd 是这张图的最低点，两者必须对得上。
   * 口径与上面完全同源（同一批 nav 点），不另算一遍。 */
  const BOX3 = { w: W, h: H3, pl: PAD_L, pr: PAD_R, pt: PAD_T, pb: PAD_B }
  const ddSeriesOf = c => {
    let peak = capital
    return seriesOf(c).map(v => {
      if (v > peak) peak = v
      return (v / peak - 1) * 100
    })
  }
  const ddMap = computed(() => {
    const m = {}
    visible.value.forEach(c => {
      m[c.key] = ddSeriesOf(c)
    })
    return m
  })
  const ddLo = computed(() => {
    let lo = 0
    Object.values(ddMap.value).forEach(s => s.forEach(v => (lo = Math.min(lo, v))))
    // 最深 0（全都一路新高）时也给出一小段下轴，免得图贴着 0 线看不出深浅
    return lo < -1 ? lo * 1.08 : -5
  })
  const yOf3 = v => yAt(v, ddLo.value, 0, BOX3)
  const path3 = c => polyline(ddMap.value[c.key] || [], ddLo.value, 0, BOX3)
  const yGrids3 = computed(() => gridValues(ddLo.value, 0, 3).map(v => ({ v, y: yOf3(v), label: v.toFixed(0) + '%' })))
  // 图上直接标出每条线的最深回撤（与表里 mdd 同一算法），省得看图的人再去对数字
  const ddWorst = c => {
    const s = ddMap.value[c.key] || []
    return s.length ? Math.min(...s) : 0
  }

  function onTap(ev) {
    const box = ev.currentTarget.getBoundingClientRect()
    const px = (((ev.touches ? ev.touches[0].clientX : ev.clientX) - box.left) / box.width) * W
    const n = allDates.value.length
    if (!n) return
    const t = Math.min(1, Math.max(0, (px - PAD_L) / (W - PAD_L - PAD_R)))
    readIdx.value = Math.round(t * (n - 1))
  }

  /* ---------- 胜率走势：0~100 固定量程，两条口径同轴才可比 ---------- */
  const yOf2 = v => yAt(v, 0, 100, BOX2)
  const yGrids2 = computed(() => [0, 25, 50, 75, 100].map(v => ({ v, y: yOf2(v), label: v + '%' })))
  const pairsOf = f => trend.value.map(d => ({ v: d[f], n: d.n, avg: d.avg }))
  const lineLow = computed(() =>
    polyline(
      trend.value.map(d => d.t1),
      0,
      100,
      BOX2
    )
  )
  const lineChase = computed(() =>
    polyline(
      trend.value.map(d => d.exec),
      0,
      100,
      BOX2
    )
  )
  const rollLow = computed(() => polyline(rollingAvg(pairsOf('t1'), 5), 0, 100, BOX2))
  const rollChase = computed(() => polyline(rollingAvg(pairsOf('exec'), 5), 0, 100, BOX2))
  function aggTotal(field) {
    const r = weightedRate(pairsOf(field))
    if (!r) return '无数据'
    return `胜率 ${r.win.toFixed(1)}%（${r.n} 条）·均值 ${r.avg.toFixed(2)}%`
  }
  const verdict = computed(() => {
    const half = Math.floor(trend.value.length / 2)
    if (half < 3) return ''
    const a = weightedRate(pairsOf('exec').slice(0, half))
    const b = weightedRate(pairsOf('exec').slice(half))
    if (!a || !b) return ''
    const d = b.win - a.win
    return (
      `现价追入口径：前半段 ${a.win.toFixed(1)}% → 后半段 ${b.win.toFixed(1)}%` +
      `（${d >= 0 ? '+' : ''}${d.toFixed(1)} 个点，前 ${a.n} 条 / 后 ${b.n} 条）`
    )
  })
  const trendCaveat =
    '两条线是两种成交假设：蓝＝按卡片低吸参考价挂到才买上，红＝看到推荐就用现价追。' +
    '历史推荐是在旧口径下产出的（10-16 之前允许 ST/创业板，评分权重每周还会自动优化），' +
    '所以这条走势里混着"行情变了""口径变了""权重变了"三件事，不能读成"策略在变好"。'

  /* ---------- 载入 ---------- */
  const fmt = v => Math.round(v || 0).toLocaleString('zh-CN')
  const pct = v => `${v >= 0 ? '+' : ''}${(v || 0).toFixed(2)}%`
  const signCls = v => (v > 0 ? 'gain' : v < 0 ? 'loss' : '')

  // 影子对照：一行 "n次 胜率/均值"；n=0 或 NULL 都写"无成熟样本"而不是 0%（0% 会被读成"全都亏"）
  function shCell(n, win, avg) {
    if (!n) return '无成熟样本'
    return `${n}次 ${win}%/${avg >= 0 ? '+' : ''}${avg}%`
  }
  const shVerdict = computed(() => {
    const rows = sh.value.rows || []
    if (!rows.length) return sh.value.note || '还没开始攒'
    const r = rows[0]
    const need = sh.value.minDays || 10
    const have = r.real_days == null ? 0 : r.real_days
    return `${r.verdict}（真名单 ${have}/${need} 天${have >= need ? '' : '，还在攒'}）`
  })

  async function loadSim(withBench, keepShown) {
    loading.value = withBench ? false : true
    error.value = ''
    try {
      // 2026-12-07 用户截图「回测曲线加载失败：请求超时（10s）」。冷启动实测：
      // 第一次 /api/recommend-sim 12.97s（第二次命中缓存 0.34s），默认 10s 必挂。
      // 和 loadExcess 同口径：单独放宽到 30s，超时再自动重试一次（第二次必命中缓存）。
      const url = `/api/recommend-sim?months=${months.value}&bench=${withBench ? 1 : 0}&regime=${regime.value ? 1 : 0}&strict=1` +
        `&window=${useWindow.value ? '14:30-14:57' : ''}`
      let d = null
      for (let attempt = 1; attempt <= 2; attempt++) {
        try {
          d = await apiFetch(url, { timeout: 30000 })
          break
        } catch (e) {
          if (attempt === 2 || !/超时/.test(e.message || '')) throw e
        }
      }
      data.value = d.data
      // 拆批次曲线（上午档/下午档，快照 10-19 起）并进同一组图例；失败不影响主曲线
      try {
        const bd = await apiFetch(`/api/recommend-sim-batch?months=${months.value}`, { timeout: 30000 })
        const bc = (bd.data && bd.data.curves) || []
        bc.forEach(c => {
          c.entry = c.side
        })
        data.value.curves = (data.value.curves || []).concat(bc)
        batchNote.value = (bd.data && bd.data.note) || ''
      } catch (e) {
        batchNote.value = ''
      }
      // 后台补基准时不要把用户已经开关过的图例重置掉
      if (!keepShown || !shown.value.size) {
        const keys = (data.value.curves || []).map(c => c.key)
        const init = PRIOR_SHOWN.filter(k => keys.includes(k))
        shown.value = new Set(init.length ? init : keys.slice(0, 2))
      }
      readIdx.value = null
    } catch (e) {
      error.value = '回测曲线加载失败：' + (e.message || e)
    } finally {
      loading.value = false
    }
  }
  async function loadBench() {
    if (benchLoading.value) return
    benchLoading.value = true
    try {
      // 同一接口带 bench=1：曲线部分 30 分钟缓存里已有，多花的是背景那 2~3 秒
      await loadSim(true, true)
    } finally {
      benchLoading.value = false
    }
  }
  // 可执行超额单独请求：它冷算实测 7.4 秒（6 个月 × 全范围等权基准），不能让主曲线等它。
  // 超时单独放宽到 30s 并自动重试一次（2026-10-27）：默认 10s 在服务冷启动时必然超时——
  // 手机实拍「超额没算出来：请求超时（10s）」，而第二次请求命中服务端缓存只要几毫秒。
  // 注意 `apiFetch` **只在网络错误/超时/401 抛异常，HTTP 500 是 resolve 一个 {detail} 对象的**
  // （09:28 实测：桩一个 500 只发出一次请求、页面也没有红字），所以"算失败"必须自己判结构：
  // 不判就会把 undefined 塞进 excess，标题永远挂着"正在算（冷启动约 8 秒）…"骗人。
  let excessRequestId = 0
  async function loadExcess() {
    const requestId = ++excessRequestId
    excessError.value = ''
    for (let attempt = 1; attempt <= 2; attempt++) {
      let d = null
      let why = ''
      try {
        d = await apiFetch(`/api/recommend-excess?months=6&slippage_bps=${slippageBps.value}`, {
          timeout: 30000,
        })
      } catch (e) {
        why = e.message || String(e)
      }
      if (requestId !== excessRequestId) return
      if (d && d.success && d.data) {
        excess.value = d.data
        excessError.value = ''
        return
      }
      why = why || (d && (d.detail || d.error)) || '服务端返回结构不对'
      if (attempt === 2) excessError.value = '超额没算出来：' + why
    }
  }
  // 因子体检是周更的离线结果，读最近一次即可；读不到就在标题上说明，不静默隐藏
  async function loadLab() {
    labError.value = ''
    try {
      const d = await apiFetch('/api/eval-lab/latest')
      lab.value = (d && d.data) || null
    } catch (e) {
      labError.value = '体检结果读不到：' + (e.message || e)
    }
  }
  const monthly5 = computed(() => {
    const bm = (excess.value && excess.value.byMonth) || {}
    return Object.keys(bm)
      .sort()
      .filter(m => bm[m] && bm[m]['5'])
      .map(m => `${m.slice(5)}月 ${pct(bm[m]['5'].excess)}`)
      .join(' · ')
  })
  const LAB_LABELS = {
    rev20: '20日反转',
    rev5: '5日反转',
    mom60: '60日动量',
    prox60: '距60日高点',
    ma20_gap: '偏离MA20',
    lowvol20: '20日低波',
    vol_shrink: '缩量',
    maxret20: '20日最大单日',
    liq20: '20日流动性',
    limit20: '20日涨停数',
  }
  // 按 IC 从高到低排：正 IC 在上、负 IC 在下，一眼能看出"该加谁、该躲谁"
  const labRows = computed(() => {
    const fs = (lab.value && lab.value.factors) || {}
    return Object.keys(fs)
      .map(k => {
        const f5 = (fs[k] && fs[k].fwd5) || {}
        const q = (fs[k] && fs[k].q5) || {}
        return {
          k,
          label: LAB_LABELS[k] || k,
          ic: Number(f5.meanIC ?? 0),
          t: Number(f5.t ?? 0),
          q: Number(q.q5_q1 ?? 0),
        }
      })
      .sort((a, b) => b.ic - a.ic)
  })
  // 把推荐段拉平，模板里不用层层可选链
  const labView = computed(() => {
    const d = lab.value
    if (!d || !d.available) return null
    const r = d.recommendations || {}
    const ret5 = r.ret5 || {}
    return {
      ...d,
      recN: r.n ?? 0,
      recMean: ret5.mean ?? 0,
      recExcess: ret5.excessMean ?? 0,
    }
  })
  function setMonths(m) {
    months.value = m
    loadSim(!!bench.value)
    loadTrades(tdMode.value) // 窗口变了，明细必须跟着同窗口重算，否则和曲线对不上
  }

  onMounted(async () => {
    // 先把账号的查看偏好从服务端读回（覆盖 localStorage 初值），再按真值出曲线，
    // 避免首屏先按默认关算一次又重算（2026-12-23）
    await loadServerPrefs()
    // 曲线先出（服务端 30 分钟缓存里就那份），同期等权背景要再多 2~3 秒 → 后台补，
    // 不挡首屏；但**必须自动补**，否则默认态只有绝对收益，满屏负数没参照（2026-11-02 改）
    await loadSim(false)
    loadTrades(tdMode.value) // 与曲线并行拉，不挡首屏
    loadLive() // 今日盘中（实时）：首屏就拉，证明不是收盘后才挑的
    liveTimer = setInterval(() => {
      const ph = live.value && live.value.phase
      if (ph && LIVE_PHASES.includes(ph) && !document.hidden) {
        loadLive(true)
        // 2026-12-22：明细里的「持仓中」行也要跟着刷新 —— 盘中封板状态、买价都会变
        loadTrades(tdMode.value, true)
      }
    }, 30000)
    loadBench()
    loadExcess()
    loadLab()
    try {
      const d = await apiFetch('/api/recommend-review?days=120')
      const by = (d.data && d.data.by_date) || {}
      trend.value = Object.entries(by)
        .sort((a, b) => (a[0] < b[0] ? -1 : 1))
        .map(([date, v]) => ({
          date,
          n: (v.t1 && v.t1.n) || 0,
          t1: v.t1 ? v.t1.win_rate : null,
          exec: v.exec_t1 ? v.exec_t1.win_rate : null,
          avg: (v.exec_t1 && v.exec_t1.avg) ?? (v.t1 && v.t1.avg) ?? 0,
        }))
        .filter(r => r.n > 0)
      modeBoard.value = (d.data && d.data.by_mode) || {}
      reviewGenAt.value = (d.data && d.data.generated_at) || ''
    } catch (e) {
      /* 胜率走势拿不到不影响曲线 */
    }
    try {
      const s = await apiFetch('/api/shadow-eval?limit=20')
      sh.value = {
        rows: (s.data && s.data.rows) || [],
        note: (s.data && s.data.note) || '',
        minDays: (s.data && s.data.minDays) || 10,
      }
    } catch (e) {
      /* 影子对照是监控，读不到就整块不显示 */
    }
  })

  onUnmounted(() => {
    if (liveTimer) clearInterval(liveTimer)
    liveTimer = null
  })
</script>

<style scoped>
  .bt {
    padding: var(--spacing-sm);
  }
  .bt-topbar {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 8px;
    flex-wrap: wrap;
  }
  .bt-title {
    margin: 0;
    font-size: 15px;
    color: var(--text-primary);
  }
  .bt-sub {
    margin: 3px 0 0;
    font-size: 11px;
    color: var(--text-tertiary);
  }
  .bt-range {
    display: flex;
    gap: 4px;
  }
  .bt-seg {
    padding: 4px 9px;
    font-size: 11px;
    border-radius: var(--radius-pill);
    cursor: pointer;
    border: 1px solid var(--border-subtle);
    background: var(--bg-secondary);
    color: var(--text-secondary);
  }
  .bt-seg.on {
    border-color: var(--accent-primary);
    color: var(--text-primary);
    background: var(--bg-elevated);
  }
  .bt-loading,
  .bt-error {
    padding: var(--spacing-lg);
    text-align: center;
    font-size: 12px;
    color: var(--text-tertiary);
    background: var(--bg-secondary);
    border-radius: var(--radius-md);
  }
  .bt-error {
    color: var(--accent-danger);
  }

  .bt-kpis {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 8px;
    margin: var(--spacing-sm) 0;
  }
  .bt-kpi {
    background: var(--bg-secondary);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
    padding: 7px 9px;
    display: flex;
    flex-direction: column;
    gap: 2px;
  }
  .bt-kpi-k {
    font-size: 10px;
    color: var(--text-tertiary);
  }
  .bt-kpi-v {
    font-size: 15px;
    font-weight: 600;
    color: var(--text-primary);
  }
  .bt-kpi-x {
    font-size: 10px;
  }
  /* A股口径：红＝涨/盈利，绿＝跌/亏损（与 main.css 里 --accent-danger 注释"红：A股涨"一致）。
     类名特意不叫 up/dn —— 叫 up 而配绿色，是这类页最容易写反还看不出的一处。 */
  .gain {
    color: var(--accent-danger);
  }
  .loss {
    color: var(--accent-success);
  }

  .bt-card {
    background: var(--bg-secondary);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
    padding: var(--spacing-sm);
    margin-bottom: var(--spacing-sm);
  }
  .bt-card-h {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .bt-card-h h3 {
    margin: 0 0 6px;
    font-size: 13px;
    color: var(--text-primary);
  }
  /* 回撤图的标题行：一句"0 是什么"必须贴在图上方，不然水下曲线会被读反 */
  .bt-dd-h {
    margin-top: 10px;
  }
  .bt-dd-tip {
    font-size: 10px;
    font-style: normal;
    color: var(--text-tertiary);
    flex: 1 1 240px;
    min-width: 0;
  }
  .bt-note {
    font-size: 10px;
    color: var(--text-tertiary);
  }
  .bt-legend {
    display: flex;
    flex-wrap: wrap;
    gap: 4px;
    margin-bottom: 6px;
  }
  .bt-legend-2 {
    margin-top: 4px;
  }
  .bt-note {
    font-size: 11px;
    color: var(--text-tertiary);
    background: var(--bg-tertiary);
    border: 1px dashed var(--border-color);
    border-radius: var(--radius-sm);
    padding: 5px 8px;
    margin-bottom: 6px;
  }
  .bt-leg {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    font-size: 10px;
    padding: 3px 7px;
    border-radius: var(--radius-pill);
    border: 1px solid var(--border-subtle);
    background: var(--bg-primary);
    color: var(--text-tertiary);
    cursor: pointer;
  }
  .bt-leg.on {
    color: var(--text-primary);
    border-color: var(--border-medium);
    background: var(--bg-elevated);
  }
  /* 线样样本：颜色＝卖法、线型＝入口，图例与表格共用同一套画法 */
  .bt-swatch {
    display: inline-block;
    width: 14px;
    height: 0;
    border-top-width: 2px;
    border-top-style: solid;
    vertical-align: middle;
    margin-right: 4px;
  }

  .bt-chart {
    width: 100%;
    height: 230px;
    display: block;
    touch-action: manipulation;
  }
  /* 胜率走势那张矮一截：一页要放两张图，超过 1.5 屏就得一直滚 */
  .bt-chart-2 {
    height: 160px;
  }
  /* 回撤（水下）更矮：它是资金曲线的伴图，不单独占一屏 */
  .bt-chart-3 {
    height: 140px;
  }
  .bt-grid {
    stroke: var(--border-subtle);
    stroke-width: 1;
  }
  .bt-zero {
    stroke: var(--border-medium);
    stroke-width: 1;
    stroke-dasharray: 4 3;
  }
  .bt-cursor {
    stroke: var(--text-tertiary);
    stroke-width: 1;
    stroke-dasharray: 3 3;
  }
  .bt-line {
    fill: none;
    stroke-linejoin: round;
  }
  .bt-ax {
    font-size: 9px;
    fill: var(--text-tertiary);
  }
  .bt-ax-x {
    text-anchor: middle;
  }
  .bt-ax-r {
    text-anchor: end;
  }
  .bt-read {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
    font-size: 11px;
    color: var(--text-secondary);
    padding-top: 6px;
    border-top: 1px solid var(--border-subtle);
  }
  .bt-read-d {
    font-weight: 600;
    color: var(--text-primary);
  }
  .bt-read-i {
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }
  .bt-read-hint {
    color: var(--text-tertiary);
  }
  .bt-mini {
    font-size: 10px;
    padding: 2px 8px;
    border-radius: var(--radius-pill);
    cursor: pointer;
    border: 1px solid var(--border-subtle);
    background: var(--bg-primary);
    color: var(--text-secondary);
  }

  .bt-det summary {
    cursor: pointer;
    font-size: 12px;
    color: var(--text-secondary);
  }
  .bt-det summary em {
    margin-left: 8px;
    font-style: normal;
    font-weight: 600;
  }
  .bt-det summary em.bt-ex-err {
    color: var(--accent-warning);
    font-weight: 500;
  }
  .bt-ex-table {
    max-width: 560px;
  }
  .bt-ex-table th:first-child,
  .bt-ex-table td:first-child {
    text-align: left;
  }
  .bt-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 11px;
    margin-top: 8px;
  }
  .bt-table th,
  .bt-table td {
    text-align: right;
    padding: 4px 5px;
    border-bottom: 1px solid var(--border-subtle);
    color: var(--text-secondary);
  }
  .bt-table th {
    color: var(--text-tertiary);
    font-weight: 500;
    font-size: 10px;
  }
  .bt-table .bt-name {
    text-align: left;
  }
  /* 逐笔成交明细（2026-12-04）：表格宽，手机上允许横向滑动，别把整页撑破 */
  /* 口径提醒（2026-12-04）：必须显眼，否则又会变成"只看好看那条" */
  .bt-alert {
    margin: 6px 0 8px;
    padding: 7px 10px;
    border-left: 3px solid var(--accent-warning);
    background: var(--bg-subtle, rgba(127, 127, 127, 0.07));
    border-radius: 4px;
    font-size: 11px;
    line-height: 1.65;
    color: var(--text-secondary);
  }
  .bt-alert b {
    color: var(--text-primary, var(--text-secondary));
  }
  .bt-regime-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 10px;
    margin-top: 6px;
  }
  .bt-regime {
    font-size: 11px;
    padding: 3px 9px;
    border-radius: 999px;
    border: 1px solid var(--border-subtle);
    background: transparent;
    color: var(--text-secondary);
    cursor: pointer;
  }
  .bt-regime.on {
    border-color: var(--accent-warning);
    color: var(--accent-warning);
  }
  .bt-regime-tip {
    font-size: 10px;
    color: var(--text-tertiary);
    line-height: 1.5;
  }
  .bt-td-tabs {
    display: flex;
    gap: 6px;
  }
  /* 摘要行：桌面端字号提到 12px、数字等宽，和下面铺满的表对齐成一块；
     底部分隔线把「汇总结论」与「明细」分开，免得 8 个数字糊成一排。 */
  .bt-td-sum {
    display: flex;
    flex-wrap: wrap;
    gap: 6px 18px;
    margin: 8px 0 10px;
    padding-bottom: 9px;
    border-bottom: 1px solid var(--border-subtle);
    font-size: 12px;
    color: var(--text-secondary);
    font-variant-numeric: tabular-nums;
  }
  .bt-td-sum b {
    font-weight: 600;
    color: var(--text-primary);
  }
  /* 2026-12-07 桌面端优化：原来 table 本身 display:block + overflow-x:auto，
     列宽只按内容收缩，1080 卡片里表格仅占一半、右半边全是空白。
     改成外层 div 负责横向滚动、table 恢复表格布局并 width:100%，
     桌面铺满卡片；手机用 min-width 保住可读性、仍可横向滑。 */
  .bt-td-scroll {
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
  }
  .bt-td-t {
    display: table;
    width: 100%;
    white-space: nowrap;
    font-size: 12px;
  }
  .bt-td-t td,
  .bt-td-t th {
    white-space: nowrap;
    padding: 6px 9px;
    font-variant-numeric: tabular-nums;
  }
  .bt-td-t th {
    font-size: 11px;
    background: var(--bg-hover);
  }
  .bt-td-t tbody tr:nth-child(even) {
    background: var(--bg-tertiary);
  }
  .bt-td-t .bt-code {
    font-variant-numeric: tabular-nums;
    color: var(--text-tertiary);
  }
  /* 持仓中（2026-12-22）：买入已发生、卖出待定 —— 左侧竖线标出，不靠红绿讲收益故事 */
  .bt-td-t tbody tr.bt-td-openrow {
    box-shadow: inset 3px 0 0 var(--accent-info);
  }
  .bt-td-t tbody tr.bt-td-openrow td {
    color: var(--text-secondary);
  }
  /* 待卖出·次日日K未入库（2026-12-25）：中间那天买入的票 —— 左侧浅色竖线，
     与「持仓中」（实心 info 色）区分：它连卖出日都还没定下来 */
  .bt-td-t tbody tr.bt-td-pendrow {
    box-shadow: inset 3px 0 0 var(--text-tertiary);
  }
  .bt-td-t tbody tr.bt-td-pendrow td {
    color: var(--text-tertiary);
  }
  .bt-td-open {
    color: var(--text-secondary);
  }
  .bt-td-open i {
    font-style: normal;
    color: var(--text-tertiary);
  }
  .bt-td-refresh {
    font-size: 11px;
    padding: 4px 10px;
    min-height: 28px;
    cursor: pointer;
  }
  .bt-td-more {
    display: flex;
    justify-content: center;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
    margin-top: 10px;
  }
  .bt-td-more .bt-mini {
    font-size: 11px;
    padding: 6px 14px;
    min-height: 32px;
    cursor: pointer;
    background: var(--bg-primary);
    border: 1px solid var(--border-medium);
    transition: background 0.15s, border-color 0.15s, color 0.15s;
  }
  .bt-td-more .bt-mini:hover {
    background: var(--bg-hover);
    border-color: var(--accent-tertiary);
    color: var(--accent-primary);
  }
  .bt-td-more .bt-mini:active {
    background: var(--bg-tertiary);
  }
  /* 「上一步」别用弱化灰：用户截图反馈「别人还以为不能点击」。
     用主文字色 + 更深边框 + 500 字重，和右侧「再显示」一样明显是可点的。 */
  .bt-td-back {
    color: var(--accent-primary);
    font-weight: 500;
  }
  .bt-td-skip {
    margin-top: 10px;
    font-size: 11px;
    color: var(--text-secondary);
  }
  .bt-td-skip summary {
    cursor: pointer;
    color: var(--text-tertiary);
  }
  .bt-table tr.dim {
    opacity: 0.45;
  }
  .bt-why {
    margin-top: 10px;
    font-size: 11px;
    color: var(--text-secondary);
    line-height: 1.7;
  }
  .bt-why ul {
    margin: 4px 0 4px var(--spacing-md);
    padding: 0;
  }
  .bt-why li {
    margin-bottom: 4px;
  }
  .bt-fine {
    font-size: 10px;
    color: var(--text-tertiary);
    margin-top: 6px;
  }
  /* 每日监控点：入口口径差是这条路线图的验收指标，所以它得常驻，不能藏进折叠区 */
  .bt-daily {
    margin-top: 8px;
    padding-top: 8px;
    border-top: 1px solid var(--border-subtle);
  }
  .bt-modes {
    margin-top: 8px;
    padding-top: 8px;
    border-top: 1px solid var(--border-subtle);
  }
  .bt-daily-h {
    display: flex;
    justify-content: space-between;
    gap: 8px;
    font-size: 11px;
    color: var(--text-secondary);
  }
  .bt-daily-h em {
    font-style: normal;
    color: var(--text-tertiary);
    font-size: 10px;
  }
  .bt-daily-t {
    width: 100%;
    border-collapse: collapse;
    font-size: 11px;
    margin-top: 4px;
  }
  .bt-daily-t th,
  .bt-daily-t td {
    text-align: right;
    padding: 2px 5px;
    color: var(--text-secondary);
  }
  .bt-daily-t th {
    color: var(--text-tertiary);
    font-weight: 500;
    font-size: 10px;
  }
  .bt-daily-t td:first-child,
  .bt-daily-t th:first-child {
    text-align: left;
  }
  .bt-why code {
    font-size: 10px;
    background: var(--bg-primary);
    padding: 1px 4px;
    border-radius: 3px;
  }

  /* 今日盘中（实时，2026-12-21）：只读预览块，样式与逐笔明细同一套表 */
  .bt-live-h {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .bt-live-ts {
    font-size: 11px;
    color: var(--text-tertiary);
    font-variant-numeric: tabular-nums;
  }
  .bt-live-block {
    margin-top: 6px;
  }
  .bt-live-t {
    font-size: 12px;
    font-weight: 600;
    color: var(--text-primary);
    margin: 6px 0 4px;
  }
  .bt-live-t em {
    font-style: normal;
    font-weight: 400;
    font-size: 10px;
    color: var(--text-tertiary);
    margin-left: 6px;
  }
  .bt-live-st {
    white-space: normal;
    color: var(--text-secondary);
  }
  /* 当日形态（2026-12-22）：形态列用等宽小字，鼠标悬停出历史胜率/均值 */
  .bt-shape {
    white-space: normal;
    color: var(--text-secondary);
    font-size: 11px;
    cursor: help;
  }
  .bt-shape-block {
    margin-top: 10px;
    padding-top: 6px;
    border-top: 1px dashed var(--border-color);
  }
  .bt-live-batches {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 10px;
    margin: 8px 0 4px;
    padding: 6px 8px;
    background: var(--bg-tertiary);
    border: 1px dashed var(--border-color);
    border-radius: var(--radius-sm);
    font-size: 11px;
    color: var(--text-secondary);
  }
  .bt-live-bt {
    font-weight: 600;
    color: var(--text-primary);
  }
  .bt-live-b b {
    font-weight: 600;
    color: var(--accent-info);
    margin-right: 3px;
    font-variant-numeric: tabular-nums;
  }

  @media (max-width: 760px) {
    .bt-kpis {
      grid-template-columns: repeat(2, 1fr);
    }
    /* 手机上表格给最小宽度、由 .bt-td-scroll 横向滑动，别把 12 列挤成竖排 */
    .bt-td-t {
      min-width: 780px;
      font-size: 11px;
    }
    /* 展开/回退按钮在手机上给 44px 热区，别再出现「点不准」 */
    .bt-td-more .bt-mini {
      min-height: 44px;
      padding: 10px 16px;
      font-size: 12px;
    }
    .bt-chart {
      height: 190px;
    }
    .bt-chart-2 {
      height: 150px;
    }
    .bt-chart-3 {
      height: 130px;
    }
  }
  @media (max-width: 480px) {
    .bt-table {
      font-size: 10px;
    }
    .bt-leg {
      font-size: 9px;
      padding: 2px 6px;
    }
  }
</style>
