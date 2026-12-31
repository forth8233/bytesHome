<script setup>
import { h, onMounted, ref } from 'vue'
import { useDialog, useMessage } from 'naive-ui'

import api, { errorMessage } from '../api'
import { formatTime } from '../utils'

const message = useMessage()
const dialog = useDialog()

const candidates = ref([])
const loading = ref(false)
const loadError = ref('')
const busy = ref({})

const SOURCE_LABELS = {
  slow_path: '慢路径回流',
}
const STATUS_LABELS = {
  pending: '待确认',
  confirmed: '已转正',
  rejected: '已拒绝',
}
const STATUS_TYPES = {
  pending: 'warning',
  confirmed: 'success',
  rejected: 'default',
}

function sourceLabel(source) {
  return SOURCE_LABELS[source] || source || '未知来源'
}

function setBusy(key, value) {
  busy.value = { ...busy.value, [key]: value }
}

function isBusy(candidate) {
  return Boolean(busy.value[`confirm-${candidate.phrase}`] || busy.value[`reject-${candidate.phrase}`])
}

// 把一条动作渲染成可读文本：domain.service + entity_id + data 关键参数。
function actionText(action) {
  if (!action || typeof action !== 'object') return String(action ?? '（空动作）')
  const domain = action.domain || ''
  const service = action.service || ''
  let serviceText = service
  if (domain && service && !service.startsWith(`${domain}.`)) {
    serviceText = `${domain}.${service}`
  } else if (domain && !service) {
    serviceText = domain
  }

  const data = action.data && typeof action.data === 'object' ? action.data : {}
  const target = action.target && typeof action.target === 'object' ? action.target : {}
  const entityId = action.entity_id || target.entity_id || data.entity_id || ''
  const entityText = Array.isArray(entityId) ? entityId.join('、') : String(entityId)

  const params = Object.entries(data)
    .filter(([key, value]) => key !== 'entity_id' && value !== undefined && value !== null && value !== '')
    .map(([key, value]) => {
      const rendered = Array.isArray(value)
        ? value.join('、')
        : typeof value === 'object'
          ? JSON.stringify(value)
          : String(value)
      return `${key}=${rendered}`
    })

  return [serviceText, entityText, params.length ? `（${params.join('，')}）` : '']
    .filter(Boolean)
    .join(' · ') || '（无动作细节）'
}

function actionLines(candidate) {
  const actions = Array.isArray(candidate.actions) ? candidate.actions : []
  return actions.length ? actions.map(actionText) : ['（无动作细节）']
}

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    const { data } = await api.get('/fastpath/candidates')
    candidates.value = data.candidates || []
  } catch (error) {
    loadError.value = errorMessage(error)
  } finally {
    loading.value = false
  }
}

async function doConfirm(candidate) {
  setBusy(`confirm-${candidate.phrase}`, true)
  try {
    await api.post('/fastpath/candidates/confirm', { phrase: candidate.phrase })
    message.success(`已转正「${candidate.phrase}」，以后相同说法将走快路径`)
    await load()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    setBusy(`confirm-${candidate.phrase}`, false)
  }
}

async function doReject(candidate) {
  setBusy(`reject-${candidate.phrase}`, true)
  try {
    await api.post('/fastpath/candidates/reject', { phrase: candidate.phrase })
    message.success(`已拒绝「${candidate.phrase}」，该说法不会转正`)
    await load()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    setBusy(`reject-${candidate.phrase}`, false)
  }
}

function dialogContent(intro, candidate, outro) {
  return () =>
    h('div', { style: 'line-height: 1.7' }, [
      h('p', { style: 'margin: 0 0 8px' }, intro),
      h('p', { style: 'margin: 0 0 8px; font-weight: 600' }, `说法：「${candidate.phrase}」`),
      h(
        'ul',
        { style: 'margin: 0 0 8px; padding-left: 20px' },
        actionLines(candidate).map((line) => h('li', line)),
      ),
      h('p', { style: 'margin: 0' }, outro),
    ])
}

function confirmConfirm(candidate) {
  dialog.warning({
    title: '确认转正这条候选规则',
    content: dialogContent(
      '转正后，以后说出相同说法将直接走快路径，执行以下动作，不再经慢路径理解。请逐条核对说法与动作是否正确：',
      candidate,
      '只有你这次显式确认才会转正；不操作则一直保持待确认，不会自动生效。',
    ),
    positiveText: '确认转正',
    negativeText: '返回',
    onPositiveClick: () => doConfirm(candidate),
  })
}

function confirmReject(candidate) {
  dialog.warning({
    title: '拒绝这条候选规则',
    content: dialogContent(
      '拒绝后，以下说法与动作不会转正为快路径规则：',
      candidate,
      '之后该说法再出现，系统也不会自动把它放回待确认列表。',
    ),
    positiveText: '拒绝',
    negativeText: '返回',
    onPositiveClick: () => doReject(candidate),
  })
}

onMounted(load)
</script>

<template>
  <div>
    <h2 class="page-title">候选规则</h2>
    <p class="page-subtitle">
      慢路径成功执行过的说法会回流到这里，成为候选规则；你逐条确认转正后，相同说法以后直接走快路径。
    </p>

    <n-alert type="info" title="沉默不是同意" style="margin-bottom: 14px">
      候选规则不会自动转正，出现次数再多也一样；不操作就一直保持待确认。
      这里没有批量确认——每条都要你看过说法与动作后，逐条显式点击确认或拒绝。
    </n-alert>

    <n-space style="margin-bottom: 14px" align="center">
      <n-button :loading="loading" @click="load">刷新</n-button>
      <span class="muted">待确认 {{ candidates.length }} 条</span>
    </n-space>

    <n-alert v-if="loadError" type="error" title="候选规则加载失败" style="margin-bottom: 14px">
      {{ loadError }}
      <n-button size="small" style="margin-left: 10px" @click="load">重试</n-button>
    </n-alert>

    <n-spin :show="loading">
      <n-empty
        v-if="!loadError && !loading && !candidates.length"
        description="暂无待确认的候选规则"
        style="padding: 36px 0"
      >
        <template #extra>
          <p class="muted empty-note">
            候选来自慢路径成功指令的回流：快路径没命中的说法经慢路径理解并成功执行后，会出现在这里等你确认。
            确认转正后，相同说法以后直接走快路径；不确认则不会生效。
          </p>
        </template>
      </n-empty>

      <n-card
        v-for="candidate in candidates"
        :key="candidate.phrase"
        class="section-card"
        size="small"
      >
        <div class="card-head">
          <div class="phrase">「{{ candidate.phrase }}」</div>
          <n-space size="small" :wrap="false">
            <n-tag size="small" :type="STATUS_TYPES[candidate.status] || 'default'">
              {{ STATUS_LABELS[candidate.status] || candidate.status || '待确认' }}
            </n-tag>
            <n-tag size="small" type="info">出现 {{ candidate.hit_count ?? 1 }} 次</n-tag>
          </n-space>
        </div>

        <div class="muted card-meta">
          <span>来源 {{ sourceLabel(candidate.source) }}</span>
          <span v-if="candidate.created_at">首次出现 {{ formatTime(candidate.created_at) }}</span>
          <span v-if="candidate.updated_at">最近出现 {{ formatTime(candidate.updated_at) }}</span>
        </div>

        <div class="action-list">
          <div class="muted action-title">确认后将执行的动作</div>
          <div v-for="(line, index) in actionLines(candidate)" :key="index" class="action-row">
            {{ line }}
          </div>
        </div>

        <n-space style="margin-top: 12px" align="center">
          <n-button
            type="primary"
            :loading="busy[`confirm-${candidate.phrase}`]"
            :disabled="isBusy(candidate)"
            @click="confirmConfirm(candidate)"
          >
            确认转正
          </n-button>
          <n-button
            type="error"
            secondary
            :loading="busy[`reject-${candidate.phrase}`]"
            :disabled="isBusy(candidate)"
            @click="confirmReject(candidate)"
          >
            拒绝
          </n-button>
        </n-space>
      </n-card>
    </n-spin>
  </div>
</template>

<style scoped>
.card-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 14px;
}

.phrase {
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
  padding-top: 8px;
}

.action-title {
  margin-bottom: 4px;
}

.action-row {
  padding: 3px 0;
  line-height: 1.6;
  word-break: break-all;
}

.empty-note {
  max-width: 560px;
  margin: 0 auto;
  line-height: 1.7;
  text-align: center;
}
</style>
