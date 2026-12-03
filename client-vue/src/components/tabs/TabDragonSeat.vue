<template>
  <div class="seat-page">
    <section class="seat-hero">
      <div class="seat-hero-top">
        <div>
          <h2>{{ shortDate }} <span class="sub">人气榜 × 龙虎榜TOP{{ data?.stocks?.length || 13 }}</span></h2>
          <p class="desc">共 {{ data?.boardStocks ?? 0 }} 股强势股上榜；按人气榜排名，未上榜自动跳过顺延，游资绰号与机构为合并口径。盘后按日存档，交易日 17:30 自动生成、21:10 补齐。</p>
        </div>
        <div class="actions">
          <select class="date-pick" :value="pickedDay" :disabled="loading" @change="onDay">
            <option v-for="d in data?.days || []" :key="d" :value="d">{{ d }}</option>
            <option v-if="!data?.days?.length" value="">{{ data?.date || '加载中…' }}</option>
          </select>
          <button class="btn" :disabled="loading || refreshing" @click="refresh">
            {{ refreshing ? '抓取中…' : '↻ 抓取今日席位' }}
          </button>
        </div>
      </div>
      <div class="meta">
        <span>数据日期 <b>{{ data?.date || '—' }}</b><em v-if="data?.fromSnapshot" class="tag">按日存档</em></span>
        <span>席位明细 <b>{{ data?.seatRows ?? 0 }}</b> 行</span>
        <span v-if="data?.source">来源 <b>{{ sourceLabel(data.source) }}</b></span>
        <span v-if="data?.asOf">生成于 {{ data.asOf }}</span>
      </div>
      <p v-if="refreshMsg" class="refresh-msg">{{ refreshMsg }}</p>
    </section>

    <div v-if="loading && !data" class="empty">正在读取席位明细…</div>
    <div v-else-if="error && !data" class="empty err">
      {{ error }} <button class="btn" @click="load">重试</button>
    </div>
    <div v-else-if="!data?.stocks?.length" class="empty">
      暂无席位数据。点上方「抓取今日席位」，或等 17:30 盘后任务自动落库。
    </div>

    <div v-else class="sheet">
      <div class="sheet-head">
        <span>人气排名</span>
        <span>席位动向</span>
      </div>
      <div v-for="s in data.stocks" :key="s.symbol" class="sheet-row">
        <div class="ident">
          <span class="rank-no">{{ s.rank ? pad2(s.rank) : '—' }}</span>
          <div class="ident-body">
            <b :title="s.symbol">{{ s.name }}</b>
            <i :class="chgClass(s.changePercent)">{{ fmtPct(s.changePercent) }}</i>
          </div>
        </div>
        <div class="tags">
          <template v-if="s.seats?.length">
            <span v-for="(x, i) in s.seats" :key="i" class="seat-pill"
                  :class="numClass(x.net)" :title="`${x.alias}｜${x.seat}${x.prob3d ? '｜3日涨 ' + x.prob3d + '%' : ''}`">
              {{ shortAlias(x.alias) }} <b>{{ fmtAmt(x.net) }}</b>
            </span>
          </template>
          <span v-else class="no-seat">当日无席位明细</span>
          <span v-if="!s.onBoard" class="off">未上榜</span>
        </div>
      </div>
      <div class="sheet-foot">
        <div class="legend">
          <span class="legend-up">■ 净买入</span>
          <span class="legend-down">■ 净卖出</span>
          <span class="legend-flat">□ 涨停 / 备注</span>
        </div>
        <p class="disclaimer">公开数据整理，不构成任何投资建议；股市有风险，入市需谨慎。</p>
      </div>
    </div>

    <p class="note">{{ data?.note || '盘后数据，仅复盘资金动向；席位净买入不是买入信号。' }}
      游资绰号为民间称呼（章盟主/上塘路/拉萨天团等），无绰号的席位显示券商+地点短名；鼠标悬停标签可看完整营业部原文。</p>
  </div>
</template>

<script setup>
import { ref, onMounted, computed } from 'vue'
import { apiFetch } from '../../utils/helpers.js'

const data = ref(null)
const loading = ref(false)
const refreshing = ref(false)
const error = ref('')
const refreshMsg = ref('')
const pickedDay = ref('')

const shortDate = computed(() => {
  const d = String(data.value?.date || '')
  const m = d.match(/^\d{4}-(\d{2})-(\d{2})$/)
  return m ? `${m[1]}.${m[2]}` : (d || '龙虎席位')
})
function pad2(n) { return String(n).padStart(2, '0') }
// 截图式榜单只放短标签：证券/股份有限公司等冗余后缀剥掉，完整原文仍在 title。
function shortAlias(a) {
  return String(a || '')
    .replace(/股份有限公司/g, '')
    .replace(/有限责任公司/g, '')
    .replace(/证券(?=[一-龥]{0,4}(总部|营业部|分公司))/, '')
    .replace(/有限公司/g, '')
    .trim()
}
function sourceLabel(s) {
  return String(s).split('+').map(x => (x === 'ths' ? '同花顺兜底' : (x === 'eastmoney' ? '东财' : x))).join(' + ')
}
function numClass(v) {
  const n = Number(v) || 0
  return n > 0 ? 'up' : (n < 0 ? 'down' : 'flat')
}
function chgClass(v) { return numClass(v) }
function fmtPct(v) {
  const n = Number(v) || 0
  return `${n > 0 ? '+' : ''}${n.toFixed(2)}%`
}
function fmtAmt(v) {
  const n = Number(v) || 0
  const a = Math.abs(n)
  const sign = n > 0 ? '+' : (n < 0 ? '−' : '')
  if (a >= 1e8) return `${sign}${(a / 1e8).toFixed(2)}亿`
  if (a >= 1e4) return `${sign}${(a / 1e4).toFixed(0)}万`
  return `${sign}${a.toFixed(0)}`
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const q = pickedDay.value ? `?date=${encodeURIComponent(pickedDay.value)}` : ''
    const r = await apiFetch(`/api/dragon-seat/board${q}`)
    if (!r?.success) throw new Error(r?.detail || '读取失败')
    data.value = r.data
    if (!pickedDay.value && r.data?.date) pickedDay.value = r.data.date
  } catch (e) {
    error.value = e?.message || '席位明细读取失败'
  } finally {
    loading.value = false
  }
}

function onDay(e) {
  pickedDay.value = e.target.value
  load()
}

async function refresh() {
  refreshing.value = true
  refreshMsg.value = ''
  try {
    const r = await apiFetch('/api/dragon-seat/refresh', { method: 'POST' })
    const d = r?.data || {}
    const map = {
      ok: `已落库 ${d.saved} 行（去重 ${d.deduped || 0} 行，来源 ${d.source === 'ths' ? '同花顺兜底' : '东财'}）`,
      already: '当日数据已存在，未重复抓取',
      throttled: '刚抓取过，请稍后再试',
      disabled: '席位明细功能已关闭',
      blocked: '东财接口在熔断冷却中，稍后自动重试',
    }
    refreshMsg.value = map[d.status] || d.status || '刷新完成'
    if (d.snapshot) refreshMsg.value += `（存档 ${d.snapshot}）`
    pickedDay.value = ''
    await load()
  } catch (e) {
    refreshMsg.value = `抓取失败：${e?.message || '未知错误'}（沿用库内旧数据）`
  } finally {
    refreshing.value = false
  }
}

onMounted(load)
</script>

<style scoped>
.seat-page { padding: 14px; max-width: 1400px; margin: 0 auto; }
.seat-hero { background: var(--bg-secondary); border: 1px solid var(--border-subtle); border-radius: 12px; padding: 14px 16px; margin-bottom: 12px; }
.seat-hero-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; }
.seat-hero h2 { margin: 0; font-size: 18px; }
.seat-hero h2 .sub { font-size: 13px; font-weight: 600; color: var(--accent-danger); margin-left: 6px; }
.desc { margin: 5px 0 0; font-size: 12px; color: var(--text-secondary); }
.meta { display: flex; gap: 18px; flex-wrap: wrap; margin-top: 10px; font-size: 12px; color: var(--text-secondary); }
.meta b { color: var(--text-primary); }
.actions { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.date-pick { background: var(--bg-tertiary); color: var(--text-primary); border: 1px solid var(--border-medium); border-radius: 7px; padding: 7px 9px; font-size: 12px; cursor: pointer; }
.tag { font-style: normal; font-size: 10px; margin-left: 6px; padding: 1px 5px; border-radius: 4px; background: var(--accent-info-bg); color: var(--accent-info); }
.btn { background: var(--accent-primary); color: var(--text-inverse); border: 0; border-radius: 7px; padding: 7px 13px; font-size: 12px; cursor: pointer; }
.btn:disabled { opacity: .55; cursor: default; }
.refresh-msg { margin: 8px 0 0; font-size: 12px; color: var(--accent-info); }
.empty { padding: 40px 12px; text-align: center; color: var(--text-secondary); background: var(--bg-secondary); border: 1px dashed var(--border-medium); border-radius: 10px; }
.empty.err { color: var(--accent-danger); }

/* 紧凑榜单：一行一票，左排名/名称/涨幅，右游资净买卖标签流（对齐第三方榜单截图版式） */
.sheet { background: var(--bg-secondary); border: 1px solid var(--border-subtle); border-radius: 10px; overflow: hidden; }
.sheet-head, .sheet-row { display: grid; grid-template-columns: 156px 1fr; }
.sheet-head { background: var(--bg-tertiary); color: var(--text-secondary); font-size: 11px; letter-spacing: .5px; }
.sheet-head span { padding: 8px 12px; }
.sheet-head span + span { border-left: 1px solid var(--border-subtle); }
.sheet-row { border-top: 1px solid var(--border-subtle); min-height: 54px; align-items: stretch; }
.sheet-row:hover { background: var(--bg-tertiary); }
.ident { display: flex; align-items: center; gap: 9px; padding: 8px 10px; }
.rank-no { flex: none; min-width: 26px; height: 26px; padding: 0 3px; border-radius: 6px; background: var(--bg-tertiary); border: 1px solid var(--border-subtle); color: var(--text-secondary); font-size: 12px; font-weight: 700; display: grid; place-items: center; }
.ident-body { min-width: 0; display: flex; flex-direction: column; gap: 1px; }
.ident-body b { font-size: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.ident-body i { font-style: normal; font-size: 11px; font-weight: 600; }
.tags { display: flex; flex-wrap: wrap; align-content: center; gap: 5px; padding: 8px 11px; border-left: 1px solid var(--border-subtle); }
.seat-pill { font-size: 11px; line-height: 1.5; padding: 2px 7px; border-radius: 4px; white-space: nowrap; border: 1px solid transparent; }
.seat-pill b { font-weight: 700; margin-left: 2px; }
.seat-pill.up { color: var(--accent-danger); background: color-mix(in srgb, var(--accent-danger) 9%, transparent); border-color: color-mix(in srgb, var(--accent-danger) 22%, transparent); }
.seat-pill.down { color: var(--accent-success); background: color-mix(in srgb, var(--accent-success) 9%, transparent); border-color: color-mix(in srgb, var(--accent-success) 22%, transparent); }
.seat-pill.flat { color: var(--text-secondary); background: var(--bg-tertiary); }
.no-seat { font-size: 11px; color: var(--text-tertiary); }
.off { font-size: 10px; padding: 2px 6px; border-radius: 4px; background: var(--bg-tertiary); color: var(--text-tertiary); }
.up { color: var(--accent-danger); }
.down { color: var(--accent-success); }
.flat { color: var(--text-secondary); }
.sheet-foot { border-top: 1px solid var(--border-subtle); padding: 9px 12px; display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
.legend { display: flex; gap: 14px; font-size: 11px; }
.legend-up { color: var(--accent-danger); }
.legend-down { color: var(--accent-success); }
.legend-flat { color: var(--text-tertiary); }
.disclaimer { margin: 0; font-size: 11px; color: var(--text-tertiary); }
.note { margin: 12px 2px 0; font-size: 11px; line-height: 1.6; color: var(--text-tertiary); }
@media (max-width: 640px) {
  .seat-page { padding: 9px; }
  .meta { gap: 10px; }
  .sheet-head, .sheet-row { grid-template-columns: 104px 1fr; }
  .ident { gap: 5px; padding: 7px 6px; }
  .rank-no { min-width: 22px; height: 22px; font-size: 11px; }
  .ident-body b { font-size: 12px; }
  .ident-body i { font-size: 10px; }
  .tags { padding: 7px 6px; gap: 4px; }
  .seat-pill { font-size: 10px; padding: 2px 5px; }
}
</style>
