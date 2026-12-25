<script setup>
import { computed, h, onMounted, ref } from 'vue'
import { NButton, NSpace, NTag, useDialog, useMessage } from 'naive-ui'

import api, { errorMessage } from '../api'
import { useSSE } from '../composables/useSSE'
import { formatTime, pretty } from '../utils'

const message = useMessage()
const dialog = useDialog()

// ---- 待确认卡片：status=pending，整卡执行 / 拒绝 / 今晚别管 ----
const pending = ref([])
const pendingTotal = ref(0)
const pendingLoading = ref(false)
const pendingError = ref('')
// 逐项勾选仅作确认清单：{ [proposalId]: boolean[] }，默认全选。
// 后端 approve 为整卡执行，不支持只执行其中几项（见 confirmApprove 的诚实提示）。
const checked = ref({})

// ---- 全部提案：可筛选、分页；历史记录与撤销从这里进入 ----
const items = ref([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const status = ref(null)
const risk = ref(null)
const tableLoading = ref(false)

const busy = ref({})
const selected = ref(null)
const showDetail = ref(false)

const GRADE_LABELS = {
  L1: 'L1 直接执行',
  L2b: 'L2b 确认才执行',
  L3: 'L3 只提醒',
  explicit: '显式指令',
}
const GRADE_TYPES = { L1: 'success', L2b: 'warning', L3: 'default', explicit: 'info' }
// 历史 L2a 已并入 L2b（超时不执行），展示时统一按 L2b 处理
function gradeKey(item) {
  return item.grade === 'L2a' ? 'L2b' : item.grade
}
const RISK_LABELS = { high: '高风险', medium: '中风险', low: '低风险' }
const RISK_TYPES = { high: 'error', medium: 'warning', low: 'success' }
const TIMEOUT_LABELS = { execute: '超时未回应将执行', skip: '超时未回应不执行' }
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
const STATUS_TYPES = {
  pending: 'warning',
  approved: 'info',
  executing: 'info',
  executed: 'success',
  failed: 'error',
  rejected: 'default',
  timeout: 'default',
  cancelled: 'default',
  superseded: 'default',
}

const statusOptions = [
  { label: '全部状态', value: null },
  ...Object.entries(STATUS_LABELS).map(([value, label]) => ({ label, value })),
]
const riskOptions = [
  { label: '全部风险', value: null },
  { label: '高风险', value: 'high' },
  { label: '中风险', value: 'medium' },
  { label: '低风险', value: 'low' },
]

function gradeLabel(item) {
  return GRADE_LABELS[gradeKey(item)] || item.grade || '未分级'
}

function actionLabel(action) {
  return action.item_name || action.entity_id || '未命名设备'
}

function actionService(action) {
  return [action.domain, action.service].filter(Boolean).join('.')
}

function hasData(action) {
  return action.data && typeof action.data === 'object' && Object.keys(action.data).length > 0
}

function uncheckedCount(item) {
  const list = checked.value[item.id] || []
  return list.filter((value) => !value).length
}

function setBusy(key, value) {
  busy.value = { ...busy.value, [key]: value }
}

async function loadPending() {
  pendingLoading.value = true
  pendingError.value = ''
  try {
    const { data } = await api.get('/proposal', {
      params: { status: 'pending', page: 1, page_size: 50 },
    })
    pending.value = data.items || []
    pendingTotal.value = data.total ?? pending.value.length
    // 刷新时保留已有勾选，避免实时事件把用户正在做的勾选清空
    const next = {}
    for (const item of pending.value) {
      const previous = checked.value[item.id]
      next[item.id] = (item.actions || []).map((_, index) =>
        previous && previous[index] !== undefined ? previous[index] : true,
      )
    }
    checked.value = next
  } catch (error) {
    pendingError.value = errorMessage(error)
  } finally {
    pendingLoading.value = false
  }
}

async function loadTable() {
  tableLoading.value = true
  try {
    const params = { page: page.value, page_size: pageSize.value }
    if (status.value) params.status = status.value
    if (risk.value) params.risk_level = risk.value
    const { data } = await api.get('/proposal', { params })
    items.value = data.items || []
    total.value = data.total ?? 0
    if (selected.value) {
      const fresh = items.value.find((item) => item.id === selected.value.id)
      if (fresh) selected.value = fresh
    }
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    tableLoading.value = false
  }
}

function loadAll() {
  loadPending()
  loadTable()
}

function reloadFirstPage() {
  page.value = 1
  loadTable()
}

function openDetail(row) {
  selected.value = row
  showDetail.value = true
}

async function doApprove(item) {
  setBusy(`approve-${item.id}`, true)
  try {
    const { data } = await api.post(`/proposal/${item.id}/approve`)
    if (selected.value?.id === item.id) selected.value = data
    message.success('已执行')
    loadAll()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    setBusy(`approve-${item.id}`, false)
  }
}

async function doReject(item) {
  setBusy(`reject-${item.id}`, true)
  try {
    const { data } = await api.post(`/proposal/${item.id}/reject`)
    if (selected.value?.id === item.id) selected.value = data
    message.success('已拒绝')
    loadAll()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    setBusy(`reject-${item.id}`, false)
  }
}

async function doCancel(item) {
  try {
    const { data } = await api.post(`/proposal/${item.id}/cancel`)
    if (selected.value?.id === item.id) selected.value = data
    message.success('已取消')
    loadAll()
  } catch (error) {
    message.error(errorMessage(error))
  }
}

function confirmApprove(item) {
  const unchecked = uncheckedCount(item)
  if (unchecked > 0) {
    // 诚实文案：勾选不改变执行范围，后端只能整卡执行或整卡拒绝。
    dialog.warning({
      title: '不能只执行勾选的几项',
      content:
        `你取消勾选了 ${unchecked} 项，但后端按整卡执行，不支持只执行其中几项。` +
        '如果不想执行被取消勾选的动作，只能整卡拒绝；' +
        '如果可以接受整卡执行，请返回并重新勾选全部动作。',
      positiveText: '整卡拒绝',
      negativeText: '返回重新勾选',
      onPositiveClick: () => doReject(item),
    })
    return
  }
  dialog.warning({
    title: '确认执行',
    content: `将整卡执行这 ${(item.actions || []).length} 项动作，且不会自动重试。`,
    positiveText: '确认执行',
    negativeText: '返回',
    onPositiveClick: () => doApprove(item),
  })
}

function confirmReject(item) {
  dialog.warning({
    title: '拒绝这张卡',
    content: '拒绝后该建议会写入反馈记忆，连续拒绝可能触发冷却，之后同类建议会减少。',
    positiveText: '拒绝',
    negativeText: '返回',
    onPositiveClick: () => doReject(item),
  })
}

function confirmCancel(item) {
  dialog.warning({
    title: '取消提案',
    content: '取消后该提案不再可审批，也不会写入反馈记忆。',
    positiveText: '取消提案',
    negativeText: '返回',
    onPositiveClick: () => doCancel(item),
  })
}

// 到下一个早上 7 点的分钟数（今早 7 点未过则到今早，否则到明早）。
function minutesUntilMorningSeven(now = new Date()) {
  const target = new Date(now)
  target.setHours(7, 0, 0, 0)
  if (target <= now) target.setDate(target.getDate() + 1)
  return { target, minutes: Math.max(1, Math.ceil((target - now) / 60000)) }
}

function confirmPauseTonight(item) {
  const { target, minutes } = minutesUntilMorningSeven()
  dialog.warning({
    title: '今晚别管',
    content:
      `将暂停全屋主动动作到 ${formatTime(target.toISOString())}（约 ${minutes} 分钟）。` +
      '这张卡不会被执行，也不会被拒绝；暂停只影响主动动作，不影响你手动控制设备。',
    positiveText: '暂停到明早 7 点',
    negativeText: '返回',
    onPositiveClick: async () => {
      setBusy(`pause-${item.id}`, true)
      try {
        await api.post('/control/pause', { scope: 'global', duration_minutes: minutes })
        message.success('已暂停主动动作到明早 7 点')
      } catch (error) {
        message.error(errorMessage(error))
      } finally {
        setBusy(`pause-${item.id}`, false)
      }
    },
  })
}

function confirmUndo(item) {
  dialog.warning({
    title: '撤销刚才的执行',
    content: `将按执行前状态反向恢复「${item.suggestion || item.entity_id}」的动作。`,
    positiveText: '撤销',
    negativeText: '返回',
    onPositiveClick: async () => {
      setBusy(`undo-${item.id}`, true)
      try {
        const { data } = await api.post(`/proposal/${item.id}/undo`)
        if (selected.value?.id === item.id) selected.value = data
        message.success('已撤销')
        loadAll()
      } catch (error) {
        message.error(errorMessage(error))
      } finally {
        setBusy(`undo-${item.id}`, false)
      }
    },
  })
}

// ---- 为什么这么做（抽屉） ----
const showExplain = ref(false)
const explainItem = ref(null)
const explain = ref(null)
const explainLoading = ref(false)
const explainError = ref('')

async function loadExplain() {
  if (!explainItem.value) return
  explainLoading.value = true
  explainError.value = ''
  try {
    const { data } = await api.get(`/proposal/${explainItem.value.id}/explain`)
    explain.value = data
  } catch (error) {
    explainError.value = errorMessage(error)
  } finally {
    explainLoading.value = false
  }
}

function openExplain(item) {
  explainItem.value = item
  explain.value = null
  showExplain.value = true
  loadExplain()
}

// context 为决策快照，字段可能缺失：按触发信号 / 画像 / 分级依据三组防御式拾取。
const CONTEXT_GROUPS = [
  { title: '触发信号', keys: ['trigger', 'trigger_signal', 'event', 'signals', 'presence', 'device_states'] },
  { title: '画像与习惯', keys: ['recalled_preferences', 'preferences', 'profile', 'space_profile', 'habits'] },
  {
    title: '分级依据',
    keys: ['grading', 'grade_reasons', 'grading_reasons', 'reasons', 'confidence', 'decision', 'threshold_version'],
  },
]

const contextSections = computed(() => {
  const context = explainItem.value?.context
  if (!context || typeof context !== 'object') return []
  const used = new Set()
  const sections = []
  for (const group of CONTEXT_GROUPS) {
    const entries = group.keys
      .filter((key) => context[key] !== undefined && context[key] !== null)
      .map((key) => {
        used.add(key)
        return { key, value: context[key] }
      })
    if (entries.length) sections.push({ title: group.title, entries })
  }
  const rest = Object.keys(context)
    .filter((key) => !used.has(key) && key !== 'schema_version' && context[key] != null)
    .map((key) => ({ key, value: context[key] }))
  if (rest.length) sections.push({ title: '其他上下文', entries: rest })
  return sections
})

function contextValueText(value) {
  return typeof value === 'object' ? pretty(value) : String(value)
}

const columns = [
  { title: '#', key: 'id', width: 64 },
  {
    title: '时间',
    key: 'created_at',
    width: 160,
    render: (row) => formatTime(row.created_at),
  },
  { title: '实体', key: 'entity_id', minWidth: 180, ellipsis: { tooltip: true } },
  {
    title: '风险',
    key: 'risk_level',
    width: 82,
    render: (row) =>
      h(NTag, { size: 'small', type: RISK_TYPES[row.risk_level] || 'default' }, {
        default: () => RISK_LABELS[row.risk_level] || row.risk_level || '—',
      }),
  },
  {
    title: '状态',
    key: 'status',
    width: 90,
    render: (row) =>
      h(NTag, { size: 'small', type: STATUS_TYPES[row.status] || 'default' }, {
        default: () => STATUS_LABELS[row.status] || row.status,
      }),
  },
  { title: '建议', key: 'suggestion', minWidth: 260, ellipsis: { tooltip: true } },
  {
    title: '操作',
    key: 'actions',
    width: 230,
    render: (row) =>
      h(NSpace, { size: 6 }, {
        default: () => [
          h(NButton, { size: 'tiny', onClick: () => openDetail(row) }, { default: () => '详情' }),
          row.status === 'pending'
            ? h(NButton, { size: 'tiny', type: 'primary', onClick: () => confirmApprove(row) }, {
                default: () => '批准',
              })
            : null,
          row.status === 'pending'
            ? h(NButton, { size: 'tiny', type: 'error', onClick: () => confirmReject(row) }, {
                default: () => '拒绝',
              })
            : null,
          row.status === 'executed'
            ? h(
                NButton,
                {
                  size: 'tiny',
                  loading: busy.value[`undo-${row.id}`],
                  onClick: () => confirmUndo(row),
                },
                { default: () => '撤销' },
              )
            : null,
        ],
      }),
  },
]

const { connect } = useSSE({
  'proposal.created': () => loadAll(),
  'proposal.updated': () => loadAll(),
  alert: (payload) => {
    dialog.warning({
      title: '高风险告警',
      content: `${payload.entity_name || payload.entity_id}\n\n${payload.suggestion}`,
      positiveText: '知道了',
    })
    loadAll()
  },
})

onMounted(() => {
  loadAll()
  connect()
})
</script>

<template>
  <div>
    <h2 class="page-title">提案审批</h2>
    <p class="page-subtitle">
      管家想做的事先放在上面，你确认后才执行；所有设备动作都经过安全策略校验，高风险动作必须人工确认。
      不想被打扰可以今晚别管。
    </p>

    <n-space style="margin-bottom: 14px" align="center">
      <n-button :loading="pendingLoading || tableLoading" @click="loadAll">刷新</n-button>
      <span class="muted">待确认 {{ pendingTotal }} 张</span>
    </n-space>

    <h3 class="section-title">待确认</h3>
    <n-alert v-if="pendingError" type="error" title="待确认建议加载失败" style="margin-bottom: 14px">
      {{ pendingError }}
      <n-button size="small" style="margin-left: 10px" @click="loadPending">重试</n-button>
    </n-alert>

    <n-spin :show="pendingLoading">
      <n-empty
        v-if="!pendingError && !pendingLoading && !pending.length"
        description="没有待确认的建议"
        style="padding: 36px 0"
      />

      <n-card v-for="item in pending" :key="item.id" class="section-card" size="small">
        <div class="card-head">
          <div class="suggestion">{{ item.suggestion || item.thought || '（无建议文案）' }}</div>
          <n-space size="small" :wrap="false">
            <n-tag size="small" :type="GRADE_TYPES[gradeKey(item)] || 'default'">
              {{ gradeLabel(item) }}
            </n-tag>
            <n-tag v-if="item.risk_level" size="small" :type="RISK_TYPES[item.risk_level] || 'default'">
              {{ RISK_LABELS[item.risk_level] || item.risk_level }}
            </n-tag>
          </n-space>
        </div>

        <div class="muted card-meta">
          <span>{{ formatTime(item.created_at) }}</span>
          <span v-if="item.source">来源 {{ item.source }}</span>
          <span v-if="TIMEOUT_LABELS[item.timeout_default]">
            {{ TIMEOUT_LABELS[item.timeout_default] }}
          </span>
          <span v-if="item.expire_at">过期 {{ formatTime(item.expire_at) }}</span>
        </div>

        <div v-if="(item.actions || []).length" class="action-list">
          <div v-for="(action, index) in item.actions" :key="index" class="action-row">
            <n-checkbox v-model:checked="checked[item.id][index]">
              {{ actionLabel(action) }}
              <span class="muted">{{ actionService(action) }}</span>
              <span v-if="action.entity_id && action.item_name" class="muted">
                {{ action.entity_id }}
              </span>
            </n-checkbox>
            <pre v-if="hasData(action)" class="json-view action-data">{{ pretty(action.data) }}</pre>
          </div>
          <p class="muted checklist-note">
            勾选仅作确认清单：后端按整卡执行，不支持只执行其中几项。取消勾选后点「确认执行」，
            会提示整卡拒绝或重新勾选。
          </p>
        </div>
        <p v-else class="muted">这张卡没有设备动作。</p>

        <n-space style="margin-top: 12px" align="center">
          <n-button
            type="primary"
            :loading="busy[`approve-${item.id}`]"
            @click="confirmApprove(item)"
          >
            确认执行
          </n-button>
          <n-button
            type="error"
            secondary
            :loading="busy[`reject-${item.id}`]"
            @click="confirmReject(item)"
          >
            拒绝
          </n-button>
          <n-button :loading="busy[`pause-${item.id}`]" @click="confirmPauseTonight(item)">
            今晚别管
          </n-button>
          <n-button quaternary @click="openExplain(item)">为什么这么做</n-button>
          <span v-if="uncheckedCount(item)" class="muted">
            已取消勾选 {{ uncheckedCount(item) }} 项
          </span>
        </n-space>
      </n-card>
    </n-spin>
    <p v-if="pendingTotal > pending.length" class="muted" style="margin-top: 8px">
      还有 {{ pendingTotal - pending.length }} 张未显示，可在下方「全部提案」里按「待确认」筛选处理。
    </p>

    <h3 class="section-title">全部提案</h3>
    <n-space style="margin-bottom: 14px" align="center">
      <n-select
        v-model:value="status"
        :options="statusOptions"
        placeholder="全部状态"
        style="width: 140px"
        @update:value="reloadFirstPage"
      />
      <n-select
        v-model:value="risk"
        :options="riskOptions"
        placeholder="全部风险"
        style="width: 140px"
        @update:value="reloadFirstPage"
      />
      <span class="muted">共 {{ total }} 条</span>
    </n-space>

    <n-data-table
      :columns="columns"
      :data="items"
      :loading="tableLoading"
      :bordered="false"
      :single-line="false"
      :row-key="(row) => row.id"
      size="small"
    />

    <div style="margin-top: 14px; display: flex; justify-content: flex-end">
      <n-pagination
        v-model:page="page"
        :page-size="pageSize"
        :item-count="total"
        @update:page="loadTable"
      />
    </div>

    <n-drawer v-model:show="showDetail" :width="520">
      <n-drawer-content title="提案详情" closable>
        <template v-if="selected">
          <n-descriptions label-placement="left" :column="1" size="small" bordered>
            <n-descriptions-item label="编号">{{ selected.id }}</n-descriptions-item>
            <n-descriptions-item label="实体">{{ selected.entity_id }}</n-descriptions-item>
            <n-descriptions-item label="状态">
              {{ STATUS_LABELS[selected.status] || selected.status }}
            </n-descriptions-item>
            <n-descriptions-item label="风险">
              {{ RISK_LABELS[selected.risk_level] || selected.risk_level }}（来源 {{ selected.risk_source }}）
            </n-descriptions-item>
            <n-descriptions-item label="来源">{{ selected.source }}</n-descriptions-item>
            <n-descriptions-item label="创建时间">
              {{ formatTime(selected.created_at) }}
            </n-descriptions-item>
            <n-descriptions-item label="过期时间">
              {{ formatTime(selected.expire_at) }}
            </n-descriptions-item>
            <n-descriptions-item label="推理">
              {{ selected.thought || '—' }}
            </n-descriptions-item>
            <n-descriptions-item label="建议">
              {{ selected.suggestion || '—' }}
            </n-descriptions-item>
            <n-descriptions-item v-if="selected.reject_reason" label="拒绝原因">
              {{ selected.reject_reason }}
            </n-descriptions-item>
          </n-descriptions>

          <h4>动作</h4>
          <pre class="json-view">{{ pretty(selected.actions) }}</pre>
          <template v-if="selected.execution_result">
            <h4>执行结果</h4>
            <pre class="json-view">{{ pretty(selected.execution_result) }}</pre>
          </template>

          <n-space style="margin-top: 16px" wrap>
            <template v-if="selected.status === 'pending'">
              <n-button type="primary" @click="confirmApprove(selected)">批准执行</n-button>
              <n-button type="error" @click="confirmReject(selected)">拒绝</n-button>
              <n-button @click="confirmCancel(selected)">取消</n-button>
            </template>
            <n-button
              v-if="selected.status === 'executed'"
              :loading="busy[`undo-${selected.id}`]"
              @click="confirmUndo(selected)"
            >
              撤销刚才的
            </n-button>
            <n-button quaternary @click="openExplain(selected)">为什么这么做</n-button>
          </n-space>
        </template>
      </n-drawer-content>
    </n-drawer>

    <n-drawer v-model:show="showExplain" :width="520">
      <n-drawer-content title="为什么这么做" closable>
        <template v-if="explainItem">
          <n-alert v-if="explainError" type="error" title="解释加载失败">
            {{ explainError }}
            <n-button size="small" style="margin-left: 10px" @click="loadExplain">重试</n-button>
          </n-alert>

          <n-spin :show="explainLoading">
            <template v-if="explain">
              <p class="explain-text">{{ explain.explanation || '暂无解释' }}</p>
              <n-descriptions label-placement="left" :column="1" size="small" bordered>
                <n-descriptions-item label="档位">
                  {{ explain.grade_label || gradeLabel(explainItem) }}
                </n-descriptions-item>
                <n-descriptions-item v-if="TIMEOUT_LABELS[explain.timeout_default]" label="超时默认">
                  {{ TIMEOUT_LABELS[explain.timeout_default] }}
                </n-descriptions-item>
                <n-descriptions-item label="能否撤销">
                  {{ explain.can_undo ? '可以撤销' : '当前不可撤销' }}
                </n-descriptions-item>
                <n-descriptions-item v-if="explainItem.thought" label="推理">
                  {{ explainItem.thought }}
                </n-descriptions-item>
              </n-descriptions>

              <template v-if="(explain.actions || []).length">
                <h4 class="drawer-subtitle">计划动作</h4>
                <div v-for="(action, index) in explain.actions" :key="index" class="muted">
                  {{ actionLabel(action) }} · {{ actionService(action) }}
                </div>
              </template>
            </template>
          </n-spin>

          <template v-if="contextSections.length">
            <div v-for="section in contextSections" :key="section.title">
              <h4 class="drawer-subtitle">{{ section.title }}</h4>
              <div v-for="entry in section.entries" :key="entry.key">
                <div class="muted">{{ entry.key }}</div>
                <pre class="json-view">{{ contextValueText(entry.value) }}</pre>
              </div>
            </div>
          </template>
          <p v-else class="muted" style="margin-top: 14px">
            这张卡没有保存触发信号、画像或分级依据快照。
          </p>
        </template>
      </n-drawer-content>
    </n-drawer>
  </div>
</template>

<style scoped>
.section-count {
  margin-left: 8px;
  font-weight: normal;
}

.card-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 14px;
}

.suggestion {
  font-size: 15px;
  line-height: 1.55;
}

.card-meta {
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
  margin-top: 6px;
}

.action-list {
  margin-top: 12px;
  border-top: 1px solid rgba(128, 128, 128, 0.14);
}

.action-row {
  padding: 8px 0;
  border-bottom: 1px solid rgba(128, 128, 128, 0.1);
}

.action-data {
  margin: 6px 0 2px 24px;
}

.checklist-note {
  margin: 8px 0 0;
  line-height: 1.6;
}

.explain-text {
  margin: 0 0 14px;
  line-height: 1.7;
}

.drawer-subtitle {
  margin: 18px 0 8px;
  font-size: 14px;
}
</style>
