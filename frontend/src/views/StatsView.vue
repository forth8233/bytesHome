<script setup>
import { computed, onMounted, ref } from 'vue'

import api, { errorMessage } from '../api'
import { formatTime } from '../utils'

// 各区块独立加载、独立失败：一个接口挂了不白屏，其余区块照常显示。
function makeSection() {
  return { loading: false, error: '', data: null }
}

const days = ref(7)
const cost = ref(makeSection())
const reminders = ref(makeSection())
const shadow = ref(makeSection())
const weekly = ref(makeSection())
const overview = ref(makeSection())

async function loadSection(section, url, params) {
  section.value.loading = true
  section.value.error = ''
  try {
    const { data } = await api.get(url, params ? { params } : undefined)
    section.value.data = data
  } catch (error) {
    section.value.error = errorMessage(error)
  } finally {
    section.value.loading = false
  }
}

const loadCost = () => loadSection(cost, '/stats/cost', { days: days.value })
const refreshCost = () =>
  loadSection(cost, '/stats/cost', { days: days.value, refresh: true })
const loadReminders = () => loadSection(reminders, '/stats/reminders', { days: days.value })
const loadShadow = () => loadSection(shadow, '/stats/shadow')
const loadWeekly = () => loadSection(weekly, '/stats/weekly')
const loadOverview = () => loadSection(overview, '/stats')

function loadAll() {
  loadCost()
  loadReminders()
  loadShadow()
  loadWeekly()
  loadOverview()
}

function changeDays(value) {
  days.value = value
  loadCost()
  loadReminders()
}

// ---- 防御式读取：字段缺失或类型不对一律显示「暂无数据」，不虚构 ----
function num(value) {
  const parsed = typeof value === 'string' ? Number(value) : value
  return typeof parsed === 'number' && Number.isFinite(parsed) ? parsed : null
}

function pick(object, keys) {
  if (!object || typeof object !== 'object') return null
  for (const key of keys) {
    const value = num(object[key])
    if (value !== null) return value
  }
  return null
}

function fmtInt(value) {
  const parsed = num(value)
  return parsed === null ? '暂无数据' : Math.round(parsed).toLocaleString('zh-CN')
}

function fmtCost(value) {
  const parsed = num(value)
  if (parsed === null) return '暂无数据'
  if (parsed === 0) return '¥0'
  return `¥${parsed >= 1 ? parsed.toFixed(2) : parsed.toFixed(4)}`
}

// 比率字段可能是 0~1 小数，也可能已是百分数；两种都认。
function fmtRate(value) {
  const parsed = num(value)
  if (parsed === null) return '暂无数据'
  const percent = parsed <= 1 ? parsed * 100 : parsed
  return `${percent.toFixed(1)}%`
}

function fmtMedian(value) {
  const parsed = num(value)
  return parsed === null ? '暂无数据' : String(parsed)
}

// { key: {calls, input_tokens, output_tokens, cost} } 或数组两种形态都认。
function bucketRows(bucket) {
  if (!bucket || typeof bucket !== 'object') return []
  const entries = Array.isArray(bucket)
    ? bucket.map((entry, index) => [entry?.day || entry?.name || entry?.key || String(index), entry])
    : Object.entries(bucket)
  return entries
    .filter(([, entry]) => entry && typeof entry === 'object')
    .map(([key, entry]) => ({ key: String(key), ...entry }))
    .sort((a, b) => a.key.localeCompare(b.key))
}

// ---- 成本 ----
const pricing = computed(() => cost.value.data?.pricing || null)
const pricingModels = computed(() =>
  Array.isArray(pricing.value?.models) ? pricing.value.models : [],
)
const pricingProviders = computed(() =>
  Array.isArray(pricing.value?.providers) ? pricing.value.providers : [],
)
const pricingUnit = computed(() => pricing.value?.unit || '元/百万 tokens')
function fmtPrice(value) {
  const parsed = num(value)
  if (parsed === null) return '—'
  return parsed >= 1 ? parsed.toFixed(2) : parsed.toFixed(4)
}
const usage = computed(() => cost.value.data?.usage || null)
const usageTotal = computed(() => usage.value?.total || null)
const budget = computed(() => cost.value.data?.budget || null)
const budgetExceeded = computed(() => budget.value?.exceeded === true)
const budgetPercent = computed(() => {
  const used = num(budget.value?.used_tokens)
  const limit = num(budget.value?.budget)
  if (used === null || !limit) return null
  return Math.min(100, (used / limit) * 100)
})
const fastPath = computed(() => usage.value?.fast_path || null)
const fastShare = computed(() =>
  pick(fastPath.value, ['share', 'fast_path_share', 'ratio', 'rate', 'fast_ratio']),
)
const fastHandled = computed(() =>
  pick(fastPath.value, ['fast_requests', 'fast_handled', 'fast_count', 'handled']),
)
const slowHandled = computed(() =>
  pick(fastPath.value, ['slow_requests', 'slow_calls', 'slow_count']),
)
const userRequests = computed(() =>
  pick(fastPath.value, ['user_requests', 'total_requests', 'requests', 'total']),
)
const byDay = computed(() => bucketRows(usage.value?.by_day))
const byPath = computed(() => bucketRows(usage.value?.by_path))
const byModel = computed(() => bucketRows(usage.value?.by_model))

const PATH_LABELS = {
  proactive: '主动推理',
  slow: '慢思考对话',
  memory: '记忆抽取',
  fast: '快路径',
  fast_path: '快路径',
  chat: '慢思考对话',
  proposal: '主动推理',
  unknown: '未知',
}

// ---- 提醒中位数 ----
const reminderMedian = computed(() =>
  pick(reminders.value.data, ['overall_median', 'median', 'reminder_median', 'median_per_day']),
)
const reminderTarget = computed(() => pick(reminders.value.data, ['target', 'target_median']))
const reminderRows = computed(() => {
  const perMember = reminders.value.data?.per_member
  if (!perMember || typeof perMember !== 'object') return []
  const entries = Array.isArray(perMember)
    ? perMember.map((entry, index) => [entry?.member_id ?? entry?.id ?? index, entry])
    : Object.entries(perMember)
  return entries.map(([key, entry]) => ({
    key: /^\d+$/.test(String(key)) ? `成员 #${key}` : String(key),
    median:
      entry && typeof entry === 'object'
        ? pick(entry, ['median', 'overall_median', 'reminder_median'])
        : num(entry),
    meetsTarget: entry && typeof entry === 'object' ? entry.meets_target : undefined,
  }))
})

// ---- 影子评估 ----
const shadowAssessments = computed(() =>
  pick(shadow.value.data, ['assessments', 'total', 'count']),
)
const shadowWithCandidates = computed(() =>
  pick(shadow.value.data, ['with_candidates', 'candidates', 'with_candidate']),
)
const shadowMatchRate = computed(() =>
  pick(shadow.value.data, ['manual_match_rate', 'match_rate', 'manual_rate']),
)

// ---- 周报 ----
const weeklyText = computed(() => {
  const data = weekly.value.data
  if (!data || typeof data !== 'object') return ''
  return data.text || data.summary || data.digest?.text || ''
})
const weeklyProposals = computed(() => weekly.value.data?.proposals || null)
const weeklyTokenCost = computed(() => weekly.value.data?.token_cost || null)
const weeklyGradeSuggestions = computed(() => {
  const list = weekly.value.data?.grade_suggestions
  return Array.isArray(list) ? list : []
})

// ---- 总览 ----
const proposalStats = computed(() => overview.value.data?.proposal || null)
const llmStats = computed(() => overview.value.data?.llm || null)
const STATUS_LABELS = {
  pending: '待确认',
  approved: '已批准',
  executing: '执行中',
  executed: '已执行',
  failed: '失败',
  rejected: '已拒绝',
  timeout: '超时',
  cancelled: '已取消',
  superseded: '已被取代',
}
const statusRows = computed(() => {
  const byStatus = proposalStats.value?.by_status
  if (!byStatus || typeof byStatus !== 'object') return []
  return Object.entries(byStatus).map(([key, count]) => ({
    key,
    label: STATUS_LABELS[key] || key,
    count,
  }))
})

onMounted(loadAll)
</script>

<template>
  <div>
    <h2 class="page-title">成本与统计</h2>
    <p class="page-subtitle">花了多少、提醒是否克制、影子评估准不准，都以原始数字为准。</p>

    <n-space style="margin-bottom: 14px" align="center">
      <n-radio-group :value="days" size="small" @update:value="changeDays">
        <n-radio-button :value="7">近 7 天</n-radio-button>
        <n-radio-button :value="28">近 28 天</n-radio-button>
      </n-radio-group>
      <n-button @click="loadAll">刷新</n-button>
      <n-button size="small" :loading="cost.loading" @click="refreshCost">刷新单价</n-button>
      <span class="muted">天数切换影响成本与提醒中位数</span>
    </n-space>

    <!-- 周报 -->
    <n-card class="section-card" size="small" title="本周一句话">
      <n-alert v-if="weekly.error" type="error" title="周报加载失败">
        {{ weekly.error }}
        <n-button size="small" style="margin-left: 10px" @click="loadWeekly">重试</n-button>
      </n-alert>
      <n-spin v-else :show="weekly.loading">
        <template v-if="weekly.data">
          <p class="weekly-text">{{ weeklyText || '暂无数据' }}</p>
          <div class="metric-grid">
            <div class="metric">
              <span class="metric-value">{{ fmtInt(weekly.data.new_habits) }}</span>
              <span class="muted">新学习惯</span>
            </div>
            <div class="metric">
              <span class="metric-value">{{ fmtRate(weeklyProposals?.adoption_rate) }}</span>
              <span class="muted">
                提案采纳率（采纳 {{ fmtInt(weeklyProposals?.adopted) }} /
                拒绝 {{ fmtInt(weeklyProposals?.rejected) }} /
                超时 {{ fmtInt(weeklyProposals?.timeout) }}）
              </span>
            </div>
            <div class="metric">
              <span class="metric-value">
                {{ fmtInt(typeof weekly.data.reminders === 'object' ? weekly.data.reminders?.count : weekly.data.reminders) }}
              </span>
              <span class="muted">主动提醒条数</span>
            </div>
            <div class="metric">
              <span class="metric-value">{{ fmtCost(weeklyTokenCost?.cost) }}</span>
              <span class="muted">
                token 成本（{{ fmtInt(weeklyTokenCost?.calls) }} 次调用）
              </span>
            </div>
            <div class="metric">
              <span class="metric-value">{{ weeklyGradeSuggestions.length }}</span>
              <span class="muted">升/降档建议待确认</span>
            </div>
          </div>
          <div v-if="weeklyGradeSuggestions.length" class="muted" style="margin-top: 10px">
            <div v-for="(item, index) in weeklyGradeSuggestions" :key="index">
              {{ item.current_grade || '?' }} → {{ item.suggested_grade || '?' }}
              <span v-if="item.reason">（{{ item.reason }}）</span>
            </div>
          </div>
          <p v-if="weekly.data.period_start" class="muted" style="margin: 10px 0 0">
            统计期 {{ formatTime(weekly.data.period_start) }} 至
            {{ formatTime(weekly.data.period_end) }}
          </p>
        </template>
        <div v-else-if="!weekly.loading" class="muted">暂无数据</div>
      </n-spin>
    </n-card>

    <!-- 成本 -->
    <n-card class="section-card" size="small" :title="`成本（近 ${days} 天）`">
      <n-alert v-if="cost.error" type="error" title="成本加载失败">
        {{ cost.error }}
        <n-button size="small" style="margin-left: 10px" @click="loadCost">重试</n-button>
      </n-alert>
      <n-spin v-else :show="cost.loading">
        <template v-if="cost.data">
          <n-alert
            v-if="budgetExceeded"
            type="error"
            title="今日 token 预算已超限"
            style="margin-bottom: 14px"
          >
            已用 {{ fmtInt(budget?.used_tokens) }} / 预算 {{ fmtInt(budget?.budget) }} tokens。
          </n-alert>

          <div class="metric-grid">
            <div class="metric">
              <span class="metric-value">{{ fmtInt(usageTotal?.calls) }}</span>
              <span class="muted">LLM 调用次数</span>
            </div>
            <div class="metric">
              <span class="metric-value">{{ fmtInt(usageTotal?.input_tokens) }}</span>
              <span class="muted">输入 tokens</span>
            </div>
            <div class="metric">
              <span class="metric-value">{{ fmtInt(usageTotal?.output_tokens) }}</span>
              <span class="muted">输出 tokens</span>
            </div>
            <div class="metric">
              <span class="metric-value">{{ fmtCost(usageTotal?.cost) }}</span>
              <span class="muted">估算成本</span>
            </div>
            <div class="metric">
              <span class="metric-value">{{ fmtRate(fastShare) }}</span>
              <span class="muted">
                快路径分流率（快 {{ fmtInt(fastHandled) }} / 慢 {{ fmtInt(slowHandled) }}
                <template v-if="userRequests !== null">/ 共 {{ fmtInt(userRequests) }} 个请求</template>）
              </span>
            </div>
          </div>
          <p v-if="fastPath?.definition" class="muted" style="margin: 8px 0 0">
            分流率口径：{{ fastPath.definition }}
          </p>

          <div v-if="pricingModels.length" class="pricing-note">
            <div v-for="item in pricingModels" :key="`${item.provider}:${item.model}`">
              <span class="muted">当前模型单价（{{ pricingUnit }}）：</span>
              {{ item.provider_label || item.provider }} · {{ item.model }}：
              <template v-if="item.source === 'local'">本地模型记 ¥0</template>
              <template v-else-if="item.input !== null && item.output !== null">
                输入 ¥{{ fmtPrice(item.input) }} / 输出 ¥{{ fmtPrice(item.output) }}
                <span class="muted">
                  （{{ item.source === 'manual' ? '手动配置' : '自动获取自厂家平台' }}）
                </span>
              </template>
              <template v-else>
                <span class="muted">未从厂家平台获取到该模型单价，成本暂记 0</span>
              </template>
            </div>
            <div
              v-for="src in pricingProviders"
              :key="`source:${src.provider}`"
              class="muted"
            >
              单价来源：{{ src.provider_label || src.provider }} 官方定价页
              （{{ src.url }}）
              <template v-if="src.fetched_at">，更新于 {{ formatTime(src.fetched_at) }}</template>
              <template v-if="src.error">；最近一次刷新失败：{{ src.error }}（沿用上次单价）</template>
            </div>
          </div>

          <div v-if="budget" class="budget-box">
            <div class="budget-head">
              <span>今日 token 预算</span>
              <span v-if="budget.unlimited" class="muted">
                未设上限（已用 {{ fmtInt(budget.used_tokens) }}）
              </span>
              <span v-else :class="{ 'budget-over': budgetExceeded }">
                已用 {{ fmtInt(budget.used_tokens) }} / {{ fmtInt(budget.budget) }}，
                剩余 {{ fmtInt(budget.remaining) }}
              </span>
            </div>
            <n-progress
              v-if="budgetPercent !== null"
              type="line"
              :percentage="budgetPercent"
              :status="budgetExceeded ? 'error' : 'default'"
              :show-indicator="false"
              :height="8"
            />
          </div>
          <p v-else class="muted" style="margin-top: 12px">预算数据暂无数据</p>

          <template v-if="byDay.length">
            <h4 class="sub-title">按天</h4>
            <table class="stat-table">
              <thead>
                <tr><th>日期</th><th>调用</th><th>输入</th><th>输出</th><th>成本</th></tr>
              </thead>
              <tbody>
                <tr v-for="row in byDay" :key="row.key">
                  <td>{{ row.key }}</td>
                  <td>{{ fmtInt(row.calls) }}</td>
                  <td>{{ fmtInt(row.input_tokens) }}</td>
                  <td>{{ fmtInt(row.output_tokens) }}</td>
                  <td>{{ fmtCost(row.cost) }}</td>
                </tr>
              </tbody>
            </table>
          </template>

          <div class="two-col">
            <div v-if="byPath.length">
              <h4 class="sub-title">按路径</h4>
              <table class="stat-table">
                <thead>
                  <tr><th>路径</th><th>调用</th><th>成本</th></tr>
                </thead>
                <tbody>
                  <tr v-for="row in byPath" :key="row.key">
                    <td>{{ PATH_LABELS[row.key] || row.key }}</td>
                    <td>{{ fmtInt(row.calls) }}</td>
                    <td>{{ fmtCost(row.cost) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-if="byModel.length">
              <h4 class="sub-title">按模型</h4>
              <table class="stat-table">
                <thead>
                  <tr><th>模型</th><th>调用</th><th>成本</th></tr>
                </thead>
                <tbody>
                  <tr v-for="row in byModel" :key="row.key">
                    <td>
                      {{ row.key }}
                      <span v-if="row.priced === false" class="muted">（未定价，成本记 0）</span>
                    </td>
                    <td>{{ fmtInt(row.calls) }}</td>
                    <td>{{ fmtCost(row.cost) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
          <p v-if="!byDay.length && !byPath.length && !byModel.length" class="muted">
            这段时间暂无用量明细
          </p>
        </template>
        <div v-else-if="!cost.loading" class="muted">暂无数据</div>
      </n-spin>
    </n-card>

    <div class="two-col">
      <!-- 提醒中位数 -->
      <n-card class="section-card" size="small" :title="`提醒中位数（近 ${days} 天）`">
        <n-alert v-if="reminders.error" type="error" title="提醒统计加载失败">
          {{ reminders.error }}
          <n-button size="small" style="margin-left: 10px" @click="loadReminders">重试</n-button>
        </n-alert>
        <n-spin v-else :show="reminders.loading">
          <template v-if="reminders.data">
            <div class="metric">
              <span class="metric-value">{{ fmtMedian(reminderMedian) }}</span>
              <span class="muted">
                每人每日主动提醒中位数<template v-if="reminders.data.excludes_safety">（不含安全类）</template>
              </span>
            </div>
            <p class="muted" style="margin: 8px 0 0; line-height: 1.7">
              <template v-if="reminderTarget !== null">
                目标 ≤ {{ reminderTarget }}，
                {{ reminders.data.meets_target ? '已达标' : '未达标' }}；
              </template>
              样本 {{ fmtInt(reminders.data.member_days) }} 人·天
              <template v-if="reminders.data.start_day">
                （{{ reminders.data.start_day }} 至 {{ reminders.data.end_day }}）
              </template>
            </p>
            <table v-if="reminderRows.length" class="stat-table" style="margin-top: 10px">
              <thead>
                <tr><th>成员</th><th>中位数</th><th>达标</th></tr>
              </thead>
              <tbody>
                <tr v-for="row in reminderRows" :key="row.key">
                  <td>{{ row.key }}</td>
                  <td>{{ fmtMedian(row.median) }}</td>
                  <td>
                    {{
                      row.meetsTarget === undefined || row.meetsTarget === null
                        ? '暂无数据'
                        : row.meetsTarget
                          ? '是'
                          : '否'
                    }}
                  </td>
                </tr>
              </tbody>
            </table>
          </template>
          <div v-else-if="!reminders.loading" class="muted">暂无数据</div>
        </n-spin>
      </n-card>

      <!-- 影子评估 -->
      <n-card class="section-card" size="small" title="影子评估吻合度">
        <n-alert v-if="shadow.error" type="error" title="影子评估加载失败">
          {{ shadow.error }}
          <n-button size="small" style="margin-left: 10px" @click="loadShadow">重试</n-button>
        </n-alert>
        <n-spin v-else :show="shadow.loading">
          <template v-if="shadow.data">
            <div class="metric-grid metric-grid--compact">
              <div class="metric">
                <span class="metric-value">{{ fmtInt(shadowAssessments) }}</span>
                <span class="muted">评估次数</span>
              </div>
              <div class="metric">
                <span class="metric-value">{{ fmtInt(shadowWithCandidates) }}</span>
                <span class="muted">有候选动作</span>
              </div>
              <div class="metric">
                <span class="metric-value">{{ fmtRate(shadowMatchRate) }}</span>
                <span class="muted">与人工操作吻合率</span>
              </div>
            </div>
            <p v-if="shadowMatchRate === null" class="muted" style="margin: 8px 0 0">
              还没有可比对的人工操作记录，吻合率暂无数据。
            </p>
          </template>
          <div v-else-if="!shadow.loading" class="muted">暂无数据</div>
        </n-spin>
      </n-card>
    </div>

    <!-- 总览 -->
    <n-card class="section-card" size="small" title="提案与 LLM 总览">
      <n-alert v-if="overview.error" type="error" title="总览加载失败">
        {{ overview.error }}
        <n-button size="small" style="margin-left: 10px" @click="loadOverview">重试</n-button>
      </n-alert>
      <n-spin v-else :show="overview.loading">
        <template v-if="overview.data">
          <div class="metric-grid">
            <div class="metric">
              <span class="metric-value">{{ fmtInt(proposalStats?.total) }}</span>
              <span class="muted">提案总数</span>
            </div>
            <div class="metric">
              <span class="metric-value">{{ fmtRate(proposalStats?.approval_rate) }}</span>
              <span class="muted">批准率</span>
            </div>
            <div class="metric">
              <span class="metric-value">{{ fmtInt(llmStats?.calls) }}</span>
              <span class="muted">今日 LLM 调用</span>
            </div>
            <div class="metric">
              <span class="metric-value">
                {{ fmtInt((num(llmStats?.prompt_tokens) ?? 0) + (num(llmStats?.completion_tokens) ?? 0)) }}
              </span>
              <span class="muted">
                今日 tokens（输入 {{ fmtInt(llmStats?.prompt_tokens) }} /
                输出 {{ fmtInt(llmStats?.completion_tokens) }}）
              </span>
            </div>
            <div class="metric">
              <span class="metric-value">{{ fmtRate(llmStats?.error_rate) }}</span>
              <span class="muted">今日 LLM 错误率（{{ fmtInt(llmStats?.errors) }} 次）</span>
            </div>
          </div>
          <n-space v-if="statusRows.length" size="small" style="margin-top: 12px">
            <n-tag v-for="row in statusRows" :key="row.key" size="small" type="default">
              {{ row.label }} {{ fmtInt(row.count) }}
            </n-tag>
          </n-space>
        </template>
        <div v-else-if="!overview.loading" class="muted">暂无数据</div>
      </n-spin>
    </n-card>
  </div>
</template>

<style scoped>
.weekly-text {
  margin: 0 0 14px;
  font-size: 15px;
  line-height: 1.7;
}

.metric-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 14px 18px;
}

.metric-grid--compact {
  grid-template-columns: repeat(auto-fit, minmax(110px, 1fr));
}

.metric {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.metric-value {
  font-size: 22px;
  font-weight: 600;
  line-height: 1.25;
  word-break: break-word;
}

.pricing-note {
  margin-top: 10px;
  font-size: 13px;
  line-height: 1.7;
  word-break: break-word;
}

.budget-box {
  margin-top: 16px;
}

.budget-head {
  display: flex;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
  margin-bottom: 6px;
  font-size: 13px;
}

.budget-over {
  color: #d03050;
  font-weight: 600;
}

.sub-title {
  margin: 18px 0 8px;
  font-size: 14px;
}

.two-col {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
  gap: 0 16px;
}

.stat-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.stat-table th,
.stat-table td {
  padding: 6px 8px;
  text-align: right;
  border-bottom: 1px solid rgba(128, 128, 128, 0.12);
  white-space: nowrap;
}

.stat-table th:first-child,
.stat-table td:first-child {
  text-align: left;
  white-space: normal;
  word-break: break-word;
}

.stat-table th {
  font-weight: 600;
  opacity: 0.65;
}
</style>
