<script setup>
import { computed, onMounted, ref } from 'vue'
import { useDialog, useMessage } from 'naive-ui'

import api, { errorMessage } from '../api'
import { formatTime, pretty } from '../utils'

const message = useMessage()
const dialog = useDialog()

const pending = ref([])
const pendingTotal = ref(0)
const pendingLoading = ref(false)
const pendingError = ref('')

const executed = ref([])
const executedLoading = ref(false)
const executedError = ref('')

// 逐项勾选仅作确认清单：{ [proposalId]: boolean[] }，默认全选。
// 后端 approve 为整卡执行，不支持只执行其中几项（见 confirmApprove 的诚实提示）。
const checked = ref({})
const busy = ref({})

const GRADE_LABELS = {
  L1: 'L1 直接执行',
  L2a: 'L2a 默认执行',
  L2b: 'L2b 确认才执行',
  L3: 'L3 只提醒',
  explicit: '显式指令',
}
const GRADE_TYPES = { L1: 'success', L2a: 'info', L2b: 'warning', L3: 'default', explicit: 'info' }
const RISK_LABELS = { high: '高风险', medium: '中风险', low: '低风险' }
const RISK_TYPES = { high: 'error', medium: 'warning', low: 'success' }
const TIMEOUT_LABELS = { execute: '超时未回应将执行', skip: '超时未回应不执行' }

function gradeLabel(item) {
  return GRADE_LABELS[item.grade] || item.grade || '未分级'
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
    checked.value = Object.fromEntries(
      pending.value.map((item) => [item.id, (item.actions || []).map(() => true)]),
    )
  } catch (error) {
    pendingError.value = errorMessage(error)
  } finally {
    pendingLoading.value = false
  }
}

async function loadExecuted() {
  executedLoading.value = true
  executedError.value = ''
  try {
    const { data } = await api.get('/proposal', {
      params: { status: 'executed', page: 1, page_size: 10 },
    })
    executed.value = data.items || []
  } catch (error) {
    executedError.value = errorMessage(error)
  } finally {
    executedLoading.value = false
  }
}

function loadAll() {
  loadPending()
  loadExecuted()
}

async function doApprove(item) {
  setBusy(`approve-${item.id}`, true)
  try {
    await api.post(`/proposal/${item.id}/approve`)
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
    await api.post(`/proposal/${item.id}/reject`)
    message.success('已拒绝')
    loadPending()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    setBusy(`reject-${item.id}`, false)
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
        await api.post(`/proposal/${item.id}/undo`)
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

onMounted(loadAll)
</script>

<template>
  <div>
    <h2 class="page-title">场景卡确认</h2>
    <p class="page-subtitle">管家想做的事先放在这里，你确认后才整卡执行；不想被打扰可以今晚别管。</p>

    <n-space style="margin-bottom: 14px" align="center">
      <n-button :loading="pendingLoading || executedLoading" @click="loadAll">刷新</n-button>
      <span class="muted">待确认 {{ pendingTotal }} 张</span>
    </n-space>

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
            <n-tag size="small" :type="GRADE_TYPES[item.grade] || 'default'">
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

    <h3 class="section-title">已执行</h3>
    <n-alert v-if="executedError" type="error" title="已执行记录加载失败" style="margin-bottom: 14px">
      {{ executedError }}
      <n-button size="small" style="margin-left: 10px" @click="loadExecuted">重试</n-button>
    </n-alert>
    <n-spin :show="executedLoading">
      <n-card size="small" class="section-card">
        <div v-if="!executedError && !executed.length" class="muted">暂无已执行的建议</div>
        <div v-for="item in executed" :key="item.id" class="executed-row">
          <div class="executed-main">
            <div>{{ item.suggestion || item.entity_id }}</div>
            <div class="muted">
              {{ formatTime(item.executed_at || item.created_at) }}
              <span v-if="item.grade">· {{ gradeLabel(item) }}</span>
              <span>· {{ (item.actions || []).length }} 项动作</span>
            </div>
          </div>
          <n-button
            size="small"
            :loading="busy[`undo-${item.id}`]"
            @click="confirmUndo(item)"
          >
            撤销刚才的
          </n-button>
        </div>
      </n-card>
    </n-spin>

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

.executed-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 14px;
  padding: 9px 0;
  border-bottom: 1px solid rgba(128, 128, 128, 0.12);
}

.executed-row:last-child {
  border-bottom: 0;
}

.executed-main {
  min-width: 0;
  line-height: 1.55;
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
