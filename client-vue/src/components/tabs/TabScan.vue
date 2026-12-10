<template>
  <div>
    <div class="refresh-controls">
      <div class="toggle-section"><span class="toggle-label">📊 自动刷新中</span></div>
      <div class="last-update">
        {{ lastUpdateTime }}<template v-if="scanAsOf"> · 数据口径 {{ scanAsOf }}</template>
      </div>
    </div>
    <div class="filter-bar">
      <label class="filter-label">过滤模式：</label>
      <select v-model="filterMode" class="filter-select" @change="resetPage">
        <option v-for="mode in tabConfig.filterModes" :key="mode" :value="mode">
          {{ tabConfig.modeLabels[mode] || mode }}
        </option>
      </select>
      <input
        v-if="filterMode === 'min_score'"
        v-model.number="customMinScore"
        type="number"
        min="0"
        max="100"
        class="filter-input"
        title="改这个数会保存为默认最低分（需管理员），刷新与手机端一致"
        @change="onMinScoreChange"
      />
      <span v-if="filterMode !== 'all'" class="filter-info"> ({{ filteredCount }} / {{ scanResults.length }} 只) </span>
    </div>
    <div v-if="scanning" class="scan-progress">
      <div class="loading-spinner" style="width: 20px; height: 20px; border-width: 2px; margin: 0"></div>
      正在扫描股票池（含趋势池与热门股扩充，覆盖更广）...
    </div>
    <div v-if="scanSummary" class="scan-summary">
      <div class="scan-stat bull">看涨: {{ scanSummary.bull }}只</div>
      <div class="scan-stat bear">看跌: {{ scanSummary.bear }}只</div>
      <div class="scan-stat neutral">观望: {{ scanSummary.neutral }}只</div>
      <div class="scan-stat neutral">共扫描: {{ scanSummary.total }}只</div>
    </div>
    <!-- 2026-12-05：两个动作写明在表格上方——「点股票名看K线 / 点『逻辑』看买入依据」。
         小箭头时代没有任何提示，用户既找不到入口，又常误触整行跳详情。 -->
    <div v-if="scanResults.length" class="scan-howto">
      <span class="sh-howto-item"><b>点股票名</b> → 看 K 线详情</span>
      <span class="sh-howto-sep">｜</span>
      <span class="sh-howto-item"><b>点「逻辑」</b> → 看题材链 / 主线 / 买入依据</span>
    </div>
    <div v-if="scanResults.length">
      <div class="stock-table">
        <div class="stock-table-header">
          <span>名称</span><span>现价</span><span>涨跌幅</span><span>量比</span><span>换手率</span><span>RPS</span
          ><span>综合评分</span><span>目标价/涨幅</span><span>止损</span><span>风控/估值</span>
        </div>
        <template v-for="r in pagedResults" :key="r.symbol">
          <!-- 2026-12-05：取消整行点击（手机上点逻辑按钮常误触跳详情）。
               看详情 = 点股票名；看买入逻辑 = 点评分格里的文字按钮，两个动作彻底分开。 -->
          <div class="stock-table-row">
          <span class="name">
            <button
              type="button"
              class="name-line"
              @click.stop="goToQuote(r.symbol)"
              title="点击查看该股K线详情"
            >{{ r.name }}</button>
            <span
              v-if="mainlineMap[r.symbol]"
              class="mainline-tag"
              :class="'ml-' + mainlineMap[r.symbol].kind"
              :title="mainlineMap[r.symbol].sector + ' · 当前市场主线'"
              >{{ mainlineMap[r.symbol].sector }}</span
            >
            <span
              v-for="s in signalsOf(r)"
              :key="s.k"
              class="sig-tag"
              :class="s.cls"
              :title="s.tip"
              >{{ s.k }}</span
            >
            <br />
            <small style="color: #94a3b8; font-weight: 400">{{ r.symbol.toUpperCase() }}</small>
          </span>
          <span class="price" :style="{ color: changeColor(r.change ?? r.changePercent) }">{{ r.price }}</span>
          <span class="change-pct" :style="{ color: changeColor(r.change ?? r.changePercent), fontWeight: 600 }">{{
            formatChangePct(r.changePercent)
          }}</span>
          <span class="volume-ratio">{{ r.volumeRatio.toFixed(2) }}</span>
          <span class="turnover">{{ r.turnoverRate.toFixed(2) }}%</span>
          <span
            class="rps-cell"
            :style="{
              color:
                r.rps != null
                  ? r.rps >= 90
                    ? 'var(--accent-danger)'
                    : r.rps >= 70
                      ? '#f59e0b'
                      : r.rps >= 50
                        ? '#64748b'
                        : '#94a3b8'
                  : '#94a3b8',
              fontWeight: 700,
            }"
            >{{ r.rps != null ? r.rps.toFixed(0) : '-' }}</span
          >
          <span
            class="score-cell"
            :style="{ color: r.score >= 70 ? 'var(--accent-danger)' : r.score >= 40 ? '#f59e0b' : 'var(--accent-success)' }"
          >
            <span class="score-val">{{ r.score }}</span>
            <br /><span :class="r.score >= 70 ? 'tag-bull' : r.score < 40 ? 'tag-bear' : 'tag-hold'">{{
              r.score >= 70 ? '看涨' : r.score < 40 ? '看跌' : '观望'
            }}</span>
            <!-- 看买入逻辑：文字按钮 + 足够大的触摸热区，不再用 12px 小箭头（手机上误触跳详情） -->
            <button
              type="button"
              class="logic-btn"
              @click.stop="toggleLogic(r.symbol)"
              :title="logicBrief(r.themeLogic) || '展开买入逻辑（题材/主线/归因）'"
              >{{ logicOpen[r.symbol] ? '收起' : '逻辑' }}{{ logicOpen[r.symbol] ? ' ↑' : ' ↓' }}</button
            >
          </span>
          <span class="target-cell">
            <template v-if="expectedGain(r) !== null">
              <div class="target-price">{{ parseFloat(r.buySellPoints.sell).toFixed(2) }}</div>
              <div class="gain-val">+{{ expectedGain(r).toFixed(1) }}%</div>
            </template>
            <span v-else class="na-val">—</span>
          </span>
          <span class="stoploss-cell">
            <template v-if="r.riskControl && r.riskControl.stop_loss != null && r.riskControl.stop_loss > 0">
              <div class="stop-price">{{ r.riskControl.stop_loss.toFixed(2) }}</div>
              <div class="loss-val">-{{ Math.abs(r.riskControl.stop_loss_pct || 0).toFixed(1) }}%</div>
            </template>
            <span v-else class="na-val">—</span>
          </span>
          <span class="risk-cell">
            <span class="risk-badge" :class="riskLevelClass(r.riskControl?.risk_level)">{{
              riskLabel(r.riskControl?.risk_level)
            }}</span>
            <span
              v-if="r.valuation?.overvalued"
              class="val-badge over"
              :title="`PE百分位${r.valuation?.pe_pct}% / PB百分位${r.valuation?.pb_pct}%`"
              >估值{{ r.valuation?.pe_pct }}%</span
            >
          </span>
          </div>
          <!-- 买入逻辑展开面板：与行动台「明日计划」、每日收评共用 focus_reasons 同一套
               结构化聚合（themeLogic）——题材/主线/链条/涨停归因优先，评分依据只作次要展示。 -->
          <div v-if="logicOpen[r.symbol]" class="scan-logic" @click.stop>
            <div class="dl-head">
              <span class="dl-tag">买入逻辑</span>
              <button type="button" class="dl-toggle" @click.stop="toggleLogic(r.symbol)">收起 ↑</button>
            </div>
            <div class="dl-full">
              <div class="dl-row" :class="{ hit: r.themeLogic?.chainHit }">
                <span>主线/链条</span><b>{{ r.themeLogic?.chainText || '暂无数据' }}</b>
              </div>
              <div class="dl-row" v-if="r.themeLogic?.mainlineText">
                <span>主线判定</span><b>{{ r.themeLogic.mainlineText }}</b>
              </div>
              <div class="dl-row" v-if="r.themeLogic?.poolText || r.themeLogic?.themeText">
                <span>题材/梯队</span><b>{{ r.themeLogic?.poolText }}{{ r.themeLogic?.themeText ? ' · ' + r.themeLogic.themeText : '' }}</b>
              </div>
              <div class="dl-row" v-if="r.themeLogic?.upReason">
                <span>归因原文</span><b>{{ r.themeLogic.upReason }}</b>
              </div>
              <div class="dl-plates" v-if="r.themeLogic?.plates?.length">板块标签：{{ r.themeLogic.plates.join(' · ') }}</div>
              <div class="dl-risk" v-for="(risk, ri) in (r.themeLogic?.risk || [])" :key="ri">⚠ {{ risk }}</div>
              <div class="dl-gaps" v-if="r.themeLogic?.gaps?.length">
                数据缺口：{{ r.themeLogic.gaps.join('；') }}（不补 0、不编理由）
              </div>
              <div class="dl-dates">
                数据日期：四池 {{ r.themeLogic?.poolDay || '—' }} · 热门链 {{ r.themeLogic?.chainDay || '—' }} · 主线 {{ r.themeLogic?.mainlineDay || '—' }}
              </div>
              <div class="dl-honest">
                逻辑卡只解释「为什么是它」，不构成买入背书；真·利好（政策/业绩/订单）无结构化数据源，
                系统只有题材归因，不编利好。
              </div>
            </div>
            <!-- 评分区默认折叠：展开面板第一眼必须是题材/主线/归因，不能再被 15 行策略分淹没 -->
            <button type="button" class="dl-sub-toggle" @click.stop="toggleSub(r.symbol)">
              <span>{{ subOpen[r.symbol] ? '收起' : '展开' }} 评分与执行依据（非买入理由）</span>
              <span>{{ subOpen[r.symbol] ? '↑' : '↓' }}</span>
            </button>
            <div v-if="subOpen[r.symbol]" class="sl-body">
            <div class="sl-row">
              <span>综合评分</span>
              <b>{{ r.score }} 分 · {{ r.scoreLabel || getRating(r.score) }} · {{ r.predictDirection === 'bull' ? '看涨' : r.predictDirection === 'bear' ? '看跌' : '观望' }}</b>
            </div>
            <div class="sl-row" v-if="r.industryAdjust">
              <span>行业中性化</span><b>{{ r.industryAdjust > 0 ? '+' : '' }}{{ r.industryAdjust }} 分</b>
            </div>
            <div class="sl-row" v-if="r.buySellPoints?.buyLow || r.buySellPoints?.buyHigh">
              <span>买入区间</span>
              <b>{{ r.buySellPoints.buyLow ?? '--' }}～{{ r.buySellPoints.buyHigh ?? '--' }}</b>
            </div>
            <div class="sl-row" v-if="r.buySellPoints?.limitPrice">
              <span>追价上限</span><b>{{ r.buySellPoints.limitPrice }}</b>
            </div>
            <div class="sl-row" v-if="expectedGain(r) !== null">
              <span>目标卖点</span>
              <b>{{ r.buySellPoints.sell }}（预期 +{{ expectedGain(r).toFixed(1) }}%）</b>
            </div>
            <div class="sl-row" v-if="r.riskControl?.stop_loss != null && r.riskControl.stop_loss > 0">
              <span>止损</span>
              <b>{{ r.riskControl.stop_loss.toFixed(2) }}（-{{ Math.abs(r.riskControl.stop_loss_pct || 0).toFixed(1) }}%）</b>
            </div>
            <div class="sl-row" v-if="r.riskControl?.risk_level">
              <span>风控等级</span><b>{{ riskLabel(r.riskControl.risk_level) }}</b>
            </div>
            <div class="sl-row" v-if="r.riskControl?.position_suggest">
              <span>仓位建议</span><b>{{ r.riskControl.position_suggest }}</b>
            </div>
            <div class="sl-row" v-if="r.valuation?.pe_pct != null || r.valuation?.pb_pct != null">
              <span>估值分位</span>
              <b>PE {{ r.valuation?.pe_pct ?? '--' }}% / PB {{ r.valuation?.pb_pct ?? '--' }}%{{ r.valuation?.overvalued ? '（偏高）' : '' }}</b>
            </div>
            <div class="sl-row" v-if="r.mainInflowRatio != null">
              <span>主力净流入</span><b>{{ Number(r.mainInflowRatio).toFixed(1) }}%</b>
            </div>
            <div class="sl-row" v-if="signalsOf(r).length">
              <span>盘面信号</span>
              <b>{{ signalsOf(r).map(s => `${s.k}：${s.tip}`).join('；') }}</b>
            </div>
            <div class="sl-row" v-if="r.buySellPoints?.buyTiming?.note">
              <span>买入时点</span><b>{{ r.buySellPoints.buyTiming.note }}</b>
            </div>
            <div class="sl-row" v-if="r.buySellPoints?.buyTiming?.execHint">
              <span>执行提示</span><b>{{ r.buySellPoints.buyTiming.execHint }}</b>
            </div>
            <div class="sl-row" v-if="r.buySellPoints?.buyTiming?.exitNote">
              <span>出口口径</span><b>{{ r.buySellPoints.buyTiming.exitNote }}</b>
            </div>
            <div class="sl-honest">
              评分依据 ≠ 买入理由：总分 IC≈0.0137 无预测力，纸面胜率 ≠ 可成交净收益；封板票 T 日不追、T+1 条件化竞价单。
            </div>
            </div>
          </div>
        </template>
      </div>

      <!-- 分页控件 -->
      <div v-if="totalPages > 1" class="pagination">
        <button class="page-btn" :disabled="currentPage === 1" @click="goPage(1)">« 首页</button>
        <button class="page-btn" :disabled="currentPage === 1" @click="goPage(currentPage - 1)">‹ 上一页</button>
        <span class="page-info">第 {{ currentPage }} / {{ totalPages }} 页 · 共 {{ sortedResults.length }} 条</span>
        <button class="page-btn" :disabled="currentPage === totalPages" @click="goPage(currentPage + 1)">
          下一页 ›
        </button>
        <button class="page-btn" :disabled="currentPage === totalPages" @click="goPage(totalPages)">末页 »</button>
      </div>
    </div>
    <div v-else-if="!scanning" style="text-align: center; padding: 2rem; color: #64748b">暂无扫描结果</div>
  </div>
</template>

<script setup>
  import { ref, computed, onMounted, inject, watch } from 'vue'
  import {
    apiFetch,
    isTradingTime,
    getNextRefreshDelay,
    formatNowTime,
    riskLabel,
    riskLevelClass,
  } from '../../utils/helpers'
  import { getRating } from '../../utils/score'
  import { matchMainLine } from '../../utils/mainline'
  import { useStockData } from '../../composables/useStockData'
  import { usePolling } from '../../composables/usePolling'

  // 轮询治理（2026-10-13）：本 Tab 的自动刷新是**全市场扫描**，最贵的一路。
  // Tab 隐藏时必须停掉，否则用户点开过一次之后，它就在后台每 30s 扫一遍。
  const props = defineProps({ active: { type: Boolean, default: true } })

  const showNotification = inject('showNotification')
  const navigateToQuote = inject('navigateToQuote')
  const { scanStockPool, loadScanPool } = useStockData()

  const scanResults = ref([])
  const scanning = ref(false)
  const lastUpdateTime = ref('--:--:--')
  const scanAsOf = ref('') // 服务端 X-Scan-As-Of：这批数据实际算出的时刻（陈旧兜底期间早于现在）
  const scanSummary = ref(null)
  const scanPool = ref([])

  // 过滤模式（2026-07-08 重构）：所有配置从后端 /api/tab-scan-config 拉取
  // 后端单一源：TAB_SCAN_FILTER_MODES / TAB_SCAN_DEFAULT_MODE / TAB_SCAN_BULL_MIN_SCORE / TAB_SCAN_BEAR_MAX_SCORE
  // 区间划分：score < bearMaxScore 看跌；bearMaxScore ≤ score < bullMinScore 观望；score ≥ bullMinScore 看涨
  // "观望以上" = score ≥ bearMaxScore（包含 40-69 观望区 + ≥70 看涨区，排除 <40 看跌）
  const tabConfig = ref({
    // 后端配置缓存
    filterModes: ['all', 'bull_only', 'bull_and_hold', 'min_score'],
    defaultMode: 'min_score',
    defaultMinScore: 60,
    bullMinScore: 70,
    bearMaxScore: 40,
    modeLabels: {
      all: '全部',
      bull_only: '仅看涨',
      bull_and_hold: '观望以上',
      min_score: '自定义最低分',
    },
  })
  const filterMode = ref('min_score')
  const customMinScore = ref(60) // 最低分：以服务端配置页的值为准，出厂兜底 60
  // 上次从服务端拿到的默认值：用来判断"配置页改过没有"，只有真变了才覆盖输入框
  const serverMinScore = ref(null)

  // 异步加载后端配置（不阻塞 onMounted 主流程；失败用默认值兜底）
  async function loadTabConfig() {
    try {
      const r = await apiFetch('/api/tab-scan-config')
      if (r && r.success && r.data) {
        tabConfig.value = { ...tabConfig.value, ...r.data }
        filterMode.value = r.data.defaultMode || 'min_score'
        const ms = Number(r.data.defaultMinScore)
        if (Number.isFinite(ms)) {
          serverMinScore.value = ms
          customMinScore.value = ms
        }
      }
    } catch (e) {
      console.warn('加载 tab-scan-config 失败，使用默认值:', e.message)
    }
  }

  // 最低分默认值由配置页管理（运维 → 口径与开关 → 股票筛选页），存在服务端 app_settings。
  // 在筛选页直接改这个数字＝把默认值改掉：保存成功后刷新、手机端都一致；
  // 非管理员接口回 403，则只对本次浏览生效，并明确提示"没保存"，不假装成功。
  async function onMinScoreChange() {
    resetPage()
    const raw = Number(customMinScore.value)
    if (!Number.isFinite(raw)) return
    const val = Math.min(Math.max(Math.round(raw), 0), 100)
    if (val === serverMinScore.value) {
      customMinScore.value = val
      return
    }
    try {
      const res = await apiFetch('/api/settings/tab_scan_default_min_score', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ value: val }),
      })
      if (res && res.success) {
        serverMinScore.value = val
        customMinScore.value = val
        showNotification(`最低分默认值已改为 ${val} 分（刷新与手机端一致）`, 'success')
      } else {
        // 403 的 detail 是给管理员看的排查说明（含账号 id），手机上会撑满一屏；
        // toast 只给结论，原文留在控制台。其他校验错误通常很短，照原样显示。
        const detail = String((res && res.detail) || '')
        if (detail) console.warn('保存最低分默认值失败:', detail)
        const reason = /无权修改/.test(detail) ? '当前账号无权修改（只有管理员能改）' : (detail || '保存失败')
        showNotification(`未能保存默认值：${reason}；本次仅临时生效`, 'error')
      }
    } catch (e) {
      showNotification(`未能保存默认值（${e.message || e}）；本次仅临时生效`, 'error')
    }
  }

  // 切回本 Tab 时同步一次配置页的改动（组件用 v-show 保活，不会重新挂载）。
  // 只在服务端值真的变了才覆盖输入框，避免冲掉用户刚敲的临时值。
  watch(
    () => props.active,
    async on => {
      if (!on) return
      try {
        const r = await apiFetch('/api/tab-scan-config')
        const ms = Number(r && r.success && r.data && r.data.defaultMinScore)
        if (Number.isFinite(ms) && ms !== serverMinScore.value) {
          serverMinScore.value = ms
          customMinScore.value = ms
        }
      } catch (e) {
        /* 同步失败不影响筛选，保持当前值 */
      }
    }
  )

  const PAGE_SIZE = 10
  const currentPage = ref(1)

  function resetPage() {
    currentPage.value = 1
  }

  // 过滤后的列表：先按分数倒序，再按过滤模式筛选
  // 阈值全部读自 tabConfig（后端单一源），不在前端硬编码
  const sortedResults = computed(() => {
    const sorted = [...scanResults.value].sort((a, b) => b.score - a.score)
    const { bullMinScore, bearMaxScore } = tabConfig.value
    if (filterMode.value === 'all') return sorted
    if (filterMode.value === 'bull_only') {
      // 仅看涨：score >= bullMinScore（看涨区）
      return sorted.filter(r => r.score >= bullMinScore)
    }
    if (filterMode.value === 'bull_and_hold') {
      // 观望以上：score >= bearMaxScore（观望区 + 看涨区，排除看跌）
      return sorted.filter(r => r.score >= bearMaxScore)
    }
    if (filterMode.value === 'min_score') {
      // 自定义最低分
      return sorted.filter(r => r.score >= (customMinScore.value || 0))
    }
    return sorted
  })

  const filteredCount = computed(() => sortedResults.value.length)

  // 主线标记：按股票名称匹配当前主线板块词库，生成 symbol → 板块信息 映射
  const mainlineMap = computed(() => {
    const m = {}
    for (const r of sortedResults.value) {
      const hit = r.name ? matchMainLine(r.name) : null
      if (hit) m[r.symbol] = hit
    }
    return m
  })
  const totalPages = computed(() => Math.max(1, Math.ceil(sortedResults.value.length / PAGE_SIZE)))
  const pagedResults = computed(() => {
    const start = (currentPage.value - 1) * PAGE_SIZE
    return sortedResults.value.slice(start, start + PAGE_SIZE)
  })

  function goPage(p) {
    const target = Math.min(Math.max(1, p), totalPages.value)
    if (target !== currentPage.value) currentPage.value = target
  }

  function goToQuote(symbol) {
    if (navigateToQuote) navigateToQuote(symbol)
  }

  // 买入逻辑展开（2026-12-05，与行动台明日计划同一套小箭头交互）：
  // 按 symbol 记录展开态，翻页/刷新扫描后仍保留已展开的票；排序口径完全不动。
  const logicOpen = ref({})
  // 题材卡按需兜底（2026-12-05）：手机端可能命中旧扫描缓存，行里没有 themeLogic，
  // 展开就显示「暂无数据」。展开时若缺卡，逐票回落到 /api/theme-logic 现取同一套日级聚合。
  const logicFallback = ref({})
  async function ensureLogic(r) {
    if (r.themeLogic && r.themeLogic.chainText) return
    const cached = logicFallback.value[r.symbol]
    if (cached) {
      r.themeLogic = cached
      return
    }
    try {
      const res = await apiFetch(`/api/theme-logic?symbols=${encodeURIComponent(r.symbol)}`)
      const card = res && res[r.symbol]
      if (card && card.chainText) {
        r.themeLogic = card
        logicFallback.value = { ...logicFallback.value, [r.symbol]: card }
      }
    } catch (e) {
      /* 兜底失败只留「暂无数据」，不影响展开本身 */
    }
  }
  function toggleLogic(symbol) {
    const next = !logicOpen.value[symbol]
    logicOpen.value = { ...logicOpen.value, [symbol]: next }
    if (next) {
      const row = scanResults.value.find(x => x.symbol === symbol)
      if (row) ensureLogic(row)
    }
  }
  // 折叠态摘要（与行动台同一口径）：悬停小箭头先看题材/主线，不必展开整卡。
  function logicBrief(l) {
    if (!l) return ''
    return [l.chainText, l.mainlineText, l.poolText, l.themeText]
      .filter(Boolean)
      .join(' · ')
  }
  // 评分区默认收起（2026-12-05 二次修正）：之前 15 行策略分比题材卡还长，
  // 用户展开后满屏还是「什么时候买/止损」，看不到题材逻辑。
  const subOpen = ref({})
  function toggleSub(symbol) {
    subOpen.value = { ...subOpen.value, [symbol]: !subOpen.value[symbol] }
  }

  // 涨跌幅（2026-10-23）：字段偶发缺失时显示「—」，不再整行报错；红涨绿跌、平盘灰
  // 2026-10-24：红绿改用语义令牌（CSS 变量在暗色主题自动翻亮色变体）
  function changeColor(v) {
    const n = Number(v)
    if (!Number.isFinite(n) || n === 0) return '#64748b'
    return n > 0 ? 'var(--accent-danger)' : 'var(--accent-success)'
  }

  function formatChangePct(v) {
    if (v === null || v === undefined || v === '') return '—'
    const n = Number(v)
    if (!Number.isFinite(n)) return '—'
    return `${n > 0 ? '+' : ''}${n.toFixed(2)}%`
  }

  // 预期涨幅：(目标价 - 现价) / 现价 * 100
  // buySellPoints.sell 后端返回字符串（如 "12.34"），需 parseFloat；
  // buySellPoints 为 null/{} 或 sell 为空 → 返回 null，模板显示 "—"
  function expectedGain(r) {
    if (!r.buySellPoints || !r.buySellPoints.sell) return null
    const sell = parseFloat(r.buySellPoints.sell)
    if (isNaN(sell) || !r.price || r.price <= 0) return null
    return ((sell - r.price) / r.price) * 100
  }

  // 2026-10-28 角色体系下线：删除 roleClass（7 级角色徽标与配色）

  async function startScan(silent = false) {
    if (scanning.value) return
    scanning.value = true
    try {
      const codes = scanPool.value.length > 0 ? scanPool.value : scanStockPool.value
      const { data: result, meta } = await apiFetch(`/api/hot-stocks-scan?codes=${codes.join(',')}`, {
        withMeta: true,
      })
      if (result.error) {
        if (!silent) showNotification(result.error)
        return
      }
      // 2026-10-30 数据口径：陈旧兜底期间"读取于"（客户端时钟）会早于数据实际算出的
      // 时刻——服务端 X-Scan-As-Of 给的是后者，两行并排才是诚实的时间。
      if (meta && meta.scanAsOf) scanAsOf.value = meta.scanAsOf
      if (Array.isArray(result) && result.length > 0) {
        scanResults.value = result
        currentPage.value = 1
        lastUpdateTime.value = formatNowTime()
        const bull = result.filter(r => r.score >= 70).length
        const bear = result.filter(r => r.score < 40).length
        scanSummary.value = { bull, bear, neutral: result.length - bull - bear, total: result.length }
      }
    } catch (e) {
      if (!silent) showNotification('扫描失败: ' + e.message)
    } finally {
      scanning.value = false
    }
  }

  // 信号标签（2026-10-30 借鉴老王量化关注清单的"信号"列）：把已有字段压成 1~2 个
  // 小徽标直接放在名称下方，结论不用点进详情才看到。阈值用系统自己的口径：
  // 主力净流入占比 ≥3% 吸筹 / ≤-3% 出逃（strategy.py、trend.py 同一套阈值）；
  // 龙虎榜上榜（smartMoney.on_board）带主买净额。最多 2 个，不放没有数据依据的信号。
  function signalsOf(r) {
    const out = []
    const mir = Number(r.mainInflowRatio)
    if (Number.isFinite(mir) && mir >= 3) {
      out.push({ k: '吸筹', cls: 'sig-in', tip: `主力净流入占比 ${mir.toFixed(1)}%（≥3% 系统口径为吸筹）` })
    } else if (Number.isFinite(mir) && mir <= -3) {
      out.push({ k: '出逃', cls: 'sig-out', tip: `主力净流入占比 ${mir.toFixed(1)}%（≤-3% 系统口径为出逃）` })
    }
    if (r.smartMoney && r.smartMoney.on_board) {
      const net = Number(r.smartMoney.net_amt) || 0
      out.push({
        k: '榜',
        cls: net >= 0 ? 'sig-in' : 'sig-out',
        tip: `龙虎榜上榜，主买净额 ${(net / 1e8).toFixed(2)} 亿（近 5 个交易日）`,
      })
    }
    return out.slice(0, 2)
  }

  // 自动扫描：交易时段 30s，休市时睡到下一个开盘点；仅本 Tab 可见时执行
  const { start: startScanPolling } = usePolling(() => startScan(true), {
    interval: () => (isTradingTime() ? 30000 : getNextRefreshDelay()),
    active: () => props.active,
    immediate: false,
  })

  onMounted(async () => {
    await loadScanPool()
    scanPool.value = scanStockPool.value
    // 2026-07-08：先加载后端配置（设置默认 filterMode），再启动扫描
    // 配置加载失败时使用默认 'all'，扫描仍可正常进行
    await loadTabConfig()
    await startScan(true)
    startScanPolling()
  })
</script>

<style scoped>
  .filter-bar {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    padding: 0.5rem 0;
    margin-bottom: 0.5rem;
    flex-wrap: wrap;
  }
  .filter-label {
    font-size: 0.875rem;
    color: #475569;
    font-weight: 500;
  }
  .filter-select {
    padding: 0.375rem 0.75rem;
    border: 1px solid #cbd5e1;
    border-radius: 0.375rem;
    background: white;
    font-size: 0.875rem;
    color: #1e293b;
    cursor: pointer;
    outline: none;
    transition: border-color 0.15s;
  }
  .filter-select:hover {
    border-color: #94a3b8;
  }
  .filter-select:focus {
    border-color: #3b82f6;
    box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.1);
  }
  .filter-input {
    width: 5rem;
    padding: 0.375rem 0.5rem;
    border: 1px solid #cbd5e1;
    border-radius: 0.375rem;
    font-size: 0.875rem;
    color: #1e293b;
    outline: none;
  }
  .filter-input:focus {
    border-color: #3b82f6;
    box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.1);
  }
  .filter-info {
    font-size: 0.8125rem;
    color: #64748b;
    font-weight: 500;
  }

  /* 表格列（10 列）：名称/现价/涨跌幅/量比/换手率/RPS/综合评分/目标价涨幅/止损/风控估值 */
  /* 移除委比列（盘口瞬时数据，对批量筛选无决策价值）；新增目标价涨幅 + 止损列 */
  .stock-table-header,
  .stock-table-row {
    grid-template-columns: 2fr 1fr 1fr 0.8fr 0.8fr 0.7fr 1.1fr 1.1fr 1fr 1.1fr;
  }
  .rps-cell {
    font-family: 'SF Mono', 'Courier New', monospace;
    font-weight: 700;
  }
  /* 目标价/涨幅列 + 止损列：价格继承默认色，涨幅绿色/止损红色（CSS 变量兼容暗色模式） */
  .target-cell,
  .stoploss-cell {
    font-family: 'SF Mono', 'Courier New', monospace;
    font-size: 0.8125rem;
    line-height: 1.3;
  }
  .target-cell .gain-val {
    color: var(--scan-gain-color, #dc2626);
    font-weight: 600;
  }
  .stoploss-cell .loss-val {
    color: var(--scan-loss-color, #16a34a);
    font-weight: 600;
  }
  .na-val {
    color: var(--scan-na-color, #94a3b8);
  }

  /* 表格上方操作提示：两个动作写明白，不再是「找那个小箭头」 */
  .scan-howto {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.25rem;
    margin: 0.35rem 0;
    padding: 6px 10px;
    border: 1px solid var(--border-subtle, #e2e8f0);
    border-radius: var(--radius-sm, 4px);
    background: var(--bg-tertiary, #f8fafc);
    color: var(--text-secondary, #475569);
    font-size: 0.75rem;
    line-height: 1.5;
  }
  .sh-howto-item b {
    color: var(--accent-info, #2563eb);
  }
  .sh-howto-sep {
    color: var(--text-tertiary, #94a3b8);
  }

  /* 名称：明确做成可点链接（下划线 + 主色），不再是「整行碰巧能点」 */
  button.name-line {
    display: inline-block;
    vertical-align: middle;
    padding: 2px 0;
    border: none;
    background: transparent;
    color: var(--accent-info, #2563eb);
    font: inherit;
    font-weight: 700;
    cursor: pointer;
    border-bottom: 1px dashed currentColor;
  }
  button.name-line:hover {
    border-bottom-style: solid;
  }
  :root[data-theme='dark'] button.name-line {
    color: #93c5fd;
  }

  /* 主线徽标：进攻主线暖色 / 防守主线冷色 */
  .mainline-tag {
    display: inline-block;
    vertical-align: middle;
    margin-left: 6px;
    font-size: 0.625rem;
    font-weight: 700;
    line-height: 1;
    padding: 2px 6px;
    border-radius: 3px;
    white-space: nowrap;
  }
  .mainline-tag.ml-attack {
    color: #b91c1c;
    background: #fef2f2;
    border: 0.5px solid #fecaca;
  }
  .mainline-tag.ml-defense {
    color: #1d4ed8;
    background: #eff6ff;
    border: 0.5px solid #bfdbfe;
  }

  /* 信号徽标（2026-10-30）：红=好信号（吸筹/净买入），绿=坏信号（出逃/净卖出），
     与全站 A 股红涨绿跌一致；样式贴着 mainline-tag，手机上不占新列 */
  .sig-tag {
    display: inline-block;
    vertical-align: middle;
    margin-left: 4px;
    font-size: 0.625rem;
    font-weight: 700;
    line-height: 1;
    padding: 2px 5px;
    border-radius: 3px;
    white-space: nowrap;
  }
  .sig-tag.sig-in {
    color: #b91c1c;
    background: #fef2f2;
    border: 0.5px solid #fecaca;
  }
  .sig-tag.sig-out {
    color: #15803d;
    background: #f0fdf4;
    border: 0.5px solid #bbf7d0;
  }
  :root[data-theme='dark'] .sig-tag.sig-in {
    color: #f87171;
    background: rgba(220, 38, 38, 0.12);
    border-color: rgba(220, 38, 38, 0.35);
  }
  :root[data-theme='dark'] .sig-tag.sig-out {
    color: #4ade80;
    background: rgba(22, 163, 74, 0.12);
    border-color: rgba(22, 163, 74, 0.35);
  }
  :root[data-theme='dark'] .mainline-tag.ml-attack {
    color: #fca5a5;
    background: rgba(185, 28, 28, 0.15);
    border-color: rgba(254, 202, 202, 0.3);
  }
  :root[data-theme='dark'] .mainline-tag.ml-defense {
    color: #93c5fd;
    background: rgba(29, 78, 216, 0.15);
    border-color: rgba(191, 219, 254, 0.3);
  }
  /* 买入逻辑展开（2026-12-05）：小箭头放在评分格内，面板独占整行，不参与 grid 列 */
  .score-val {
    font-weight: 700;
  }
  /* 买入逻辑按钮：文字 + 边框 + 底色，触摸热区 44px（手机可点），
     不再是 12px 的小箭头；与股票名的「看详情」彻底分开。 */
  .logic-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-height: 28px;
    margin-top: 3px;
    padding: 5px 10px;
    border: 1px solid #93c5fd;
    border-radius: 4px;
    background: #eff6ff;
    color: #1d4ed8;
    font-size: 0.75rem;
    font-weight: 700;
    line-height: 1.2;
    white-space: nowrap;
    cursor: pointer;
  }
  .logic-btn:hover {
    background: #dbeafe;
  }
  :root[data-theme='dark'] .logic-btn {
    border-color: rgba(96, 165, 250, 0.4);
    background: rgba(30, 58, 138, 0.35);
    color: #93c5fd;
  }
  :root[data-theme='dark'] .logic-btn:hover {
    background: rgba(30, 58, 138, 0.6);
  }
  @media (max-width: 768px) {
    .logic-btn {
      min-height: 44px;
      padding: 8px 14px;
      font-size: 0.8125rem;
    }
  }
  .scan-logic {
    /* .stock-table 是普通 block 容器（不是 grid），面板作为行的兄弟节点自然全宽，
       不要写 grid-column: 1/-1 —— 那在这里是无效声明 */
    display: block;
    width: 100%;
    padding: 0.6rem 0.9rem;
    margin: -2px 0 4px;
    border: 1px solid #dbeafe;
    border-left: 3px solid #3b82f6;
    border-radius: 0 0 0.375rem 0.375rem;
    background: #f8fafc;
    font-size: 0.8125rem;
    line-height: 1.5;
  }
  :root[data-theme='dark'] .scan-logic {
    border-color: rgba(59, 130, 246, 0.3);
    border-left-color: #60a5fa;
    background: rgba(15, 23, 42, 0.6);
  }
  /* 买入逻辑卡：与行动台、每日收评同一套 dl-* 语义，题材/主线/归因优先 */
  .dl-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
  }
  .dl-tag {
    font-size: 0.6875rem;
    font-weight: 700;
    color: #6366f1;
  }
  .dl-toggle {
    flex-shrink: 0;
    padding: 1px 6px;
    font-size: 0.6875rem;
    color: var(--accent-info);
    background: transparent;
    border: 1px solid var(--border-medium);
    border-radius: var(--radius-xs);
    cursor: pointer;
  }
  .dl-full {
    margin-top: 0.25rem;
    font-size: 0.6875rem;
    line-height: 1.55;
  }
  .dl-row {
    display: flex;
    gap: 6px;
    align-items: flex-start;
  }
  .dl-row + .dl-row {
    margin-top: 2px;
  }
  .dl-row span {
    flex: 0 0 4.5rem;
    color: var(--text-tertiary);
    font-weight: 600;
  }
  .dl-row b {
    flex: 1;
    font-weight: 500;
    color: var(--text-secondary);
    overflow-wrap: anywhere;
  }
  .dl-row.hit b {
    color: #6366f1;
    font-weight: 700;
  }
  .dl-plates,
  .dl-dates,
  .dl-gaps,
  .dl-honest {
    margin-top: 3px;
    color: var(--text-tertiary);
    font-size: 0.66rem;
  }
  .dl-risk {
    margin-top: 2px;
    color: #b45309;
    font-size: 0.66rem;
  }
  .dl-honest {
    border-top: 1px dashed var(--border-subtle);
    padding-top: 3px;
  }
  .dl-sub-toggle {
    display: flex;
    align-items: center;
    justify-content: space-between;
    width: 100%;
    margin-top: 0.4rem;
    padding: 0.3rem 0 0;
    border: none;
    border-top: 1px dashed var(--border-medium);
    background: transparent;
    color: var(--text-tertiary);
    font-size: 0.7rem;
    text-align: left;
    cursor: pointer;
  }
  .dl-sub-toggle:hover {
    color: var(--accent-info);
  }
  .sl-body {
    margin-top: 0.25rem;
  }
  .sl-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 0.35rem;
  }
  .sl-tag {
    font-weight: 700;
    color: #1d4ed8;
  }
  :root[data-theme='dark'] .sl-tag {
    color: #93c5fd;
  }
  .sl-close {
    border: none;
    background: transparent;
    color: #64748b;
    font-size: 0.75rem;
    cursor: pointer;
  }
  .sl-close:hover {
    color: #2563eb;
  }
  .sl-row {
    display: flex;
    gap: 0.6rem;
    padding: 1px 0;
  }
  .sl-row > span:first-child {
    flex: 0 0 5.5rem;
    color: #64748b;
  }
  .sl-row b {
    flex: 1;
    font-weight: 600;
    color: #1e293b;
    overflow-wrap: anywhere;
  }
  :root[data-theme='dark'] .sl-row b {
    color: #e2e8f0;
  }
  .sl-honest {
    margin-top: 0.4rem;
    padding-top: 0.35rem;
    border-top: 1px dashed #e2e8f0;
    color: #64748b;
    font-size: 0.75rem;
  }
  :root[data-theme='dark'] .sl-honest {
    border-top-color: rgba(148, 163, 184, 0.25);
  }

  /* 2026-10-23：断点从 640 提到 768，接管原先全局 nth-child 藏列的窄屏区间；
     手机/窄窗固定保留 名称/现价/涨跌幅/综合评分 四列，不再把涨跌幅整列藏掉。 */
  @media (max-width: 768px) {
    .stock-table-header,
    .stock-table-row {
      grid-template-columns: 2fr 1fr 1fr 1.2fr;
    }
    /* 移动端隐藏：量比(4)/换手(5)/RPS(6)/目标价涨幅(8)/止损(9)/风控估值(10)，保留 名称/现价/涨跌幅/评分 */
    .stock-table-header span:nth-child(4),
    .stock-table-header span:nth-child(5),
    .stock-table-header span:nth-child(6),
    .stock-table-header span:nth-child(8),
    .stock-table-header span:nth-child(9),
    .stock-table-header span:nth-child(10),
    .stock-table-row span:nth-child(4),
    .stock-table-row span:nth-child(5),
    .stock-table-row span:nth-child(6),
    .stock-table-row span:nth-child(8),
    .stock-table-row span:nth-child(9),
    .stock-table-row span:nth-child(10) {
      display: none;
    }
  }
</style>
