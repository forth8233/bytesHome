<script setup>
import { computed, h, onMounted, ref } from 'vue'
import { NTag, useDialog, useMessage } from 'naive-ui'

import api, { errorMessage } from '../api'
import { useAuthStore } from '../stores/auth'
import { formatTime, pretty } from '../utils'

const auth = useAuthStore()
const message = useMessage()
const dialog = useDialog()

// ---- 成员偏好与反馈（按成员） ----
const members = ref([])
const memberId = ref(auth.user?.id || null)
const preferences = ref([])
const feedback = ref([])
const loading = ref(false)
const loadError = ref('')
const newKey = ref('')
const newValue = ref('')
const newValueType = ref('text')
const newValueJson = ref('')

// ---- 分类概览 / 空间画像 / 抑制标记（全部可见范围） ----
const overview = ref(null)
const habitsLoading = ref(false)
const habitsError = ref('')
const selectedCategory = ref(null)
const deletingId = ref(null)

const SOURCE_LABELS = { manual: '手写', llm: '自动', rule: '规则', voice: '语音' }
const SCOPE_LABELS = { member: '本成员', home: '全家', global: '全局', space: '空间' }
const TYPE_LABELS = {
  text: '文本',
  number: '数字',
  number_range: '数值区间',
  boolean: '布尔',
  string_enum: '枚举',
  json: 'JSON',
}
const VALUE_TYPE_OPTIONS = Object.entries(TYPE_LABELS).map(([value, label]) => ({
  label,
  value,
}))
const CATEGORY_LABELS = {
  member: '成员信息',
  lifestyle: '生活偏好',
  routine: '作息习惯',
  environment: '环境偏好',
  space: '空间信息',
  event: '重要事件',
  device: '设备习惯',
  energy: '用能习惯',
  uncategorized: '未分类',
}
const CATEGORY_ORDER = Object.keys(CATEGORY_LABELS)
const TIME_BUCKET_LABELS = {
  dawn: '清晨',
  morning: '上午',
  noon: '中午',
  afternoon: '下午',
  evening: '傍晚',
  night: '夜晚',
  midnight: '深夜',
}
const TIME_BUCKET_ORDER = Object.keys(TIME_BUCKET_LABELS)
const READINESS_LABELS = { observe: '只观察', propose: '可提案', auto: '可自动' }
const READINESS_TYPES = { observe: 'default', propose: 'info', auto: 'success' }

const isAdmin = computed(() => auth.isAdmin)
const memberOptions = computed(() =>
  members.value.map((item) => ({
    label: `${item.display_name || item.username}（${item.role}）`,
    value: item.id,
  })),
)
const selectedMember = computed(() => members.value.find((item) => item.id === memberId.value))

const categoryCounts = computed(() => overview.value?.category_counts || {})
const totalHabits = computed(
  () => overview.value?.total_habits ?? (overview.value?.habits || []).length,
)
const spaces = computed(() => overview.value?.spaces || [])
const spacesWithProfile = computed(() => spaces.value.filter((s) => (s.profile || []).length))
const spacesWithoutProfile = computed(() => spaces.value.filter((s) => !(s.profile || []).length))
const suppressions = computed(() => overview.value?.suppressions || [])

const filteredPreferences = computed(() => {
  if (!selectedCategory.value) return preferences.value
  return preferences.value.filter((row) => {
    const category = row.category || ''
    return selectedCategory.value === 'uncategorized'
      ? !CATEGORY_LABELS[category] || category === 'uncategorized'
      : category === selectedCategory.value
  })
})

function categoryLabel(category) {
  return CATEGORY_LABELS[category] || category || '未分类'
}

function valueText(value) {
  if (value === null || value === undefined || value === '') return '—'
  return typeof value === 'object' ? pretty(value) : String(value)
}

function profileGroups(space) {
  const groups = new Map()
  for (const entry of space.profile || []) {
    const bucket = entry.time_bucket || 'unknown'
    if (!groups.has(bucket)) groups.set(bucket, [])
    groups.get(bucket).push(entry)
  }
  return [...groups.entries()]
    .sort(([a], [b]) => {
      const ia = TIME_BUCKET_ORDER.indexOf(a)
      const ib = TIME_BUCKET_ORDER.indexOf(b)
      return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib)
    })
    .map(([bucket, entries]) => ({
      bucket,
      label: TIME_BUCKET_LABELS[bucket] || bucket,
      entries,
    }))
}

function toggleCategory(category) {
  selectedCategory.value = selectedCategory.value === category ? null : category
}

async function loadMembers() {
  if (!isAdmin.value) {
    members.value = [auth.user].filter(Boolean)
    return
  }
  try {
    const { data } = await api.get('/members')
    members.value = data
  } catch (error) {
    message.error(errorMessage(error))
  }
}

async function loadMemories() {
  if (!memberId.value) return
  loading.value = true
  loadError.value = ''
  try {
    const params = { member_id: memberId.value }
    const [prefs, rows] = await Promise.all([
      api.get('/memories/preference', { params }),
      api.get('/memories/feedback', { params }),
    ])
    preferences.value = prefs.data.map((item) => ({
      ...item,
      draftValue: item.value,
      draftValueType: item.value_type || 'text',
      draftValueJson: item.value_json || '',
    }))
    feedback.value = rows.data
  } catch (error) {
    loadError.value = errorMessage(error)
  } finally {
    loading.value = false
  }
}

async function loadOverview() {
  habitsLoading.value = true
  habitsError.value = ''
  try {
    const { data } = await api.get('/memory/habits')
    overview.value = data
  } catch (error) {
    habitsError.value = errorMessage(error)
  } finally {
    habitsLoading.value = false
  }
}

function refreshAll() {
  loadMemories()
  loadOverview()
}

async function addPreference() {
  if (!newKey.value.trim()) {
    message.warning('请填写 key')
    return
  }
  const value = newValue.value.trim() || newValueJson.value.trim()
  if (!value) {
    message.warning('请填写 value 或结构化值')
    return
  }
  try {
    await api.post('/memories/preference', {
      key: newKey.value.trim(),
      value,
      value_type: newValueType.value,
      value_json: newValueJson.value.trim() || null,
      member_id: memberId.value,
    })
    newKey.value = ''
    newValue.value = ''
    newValueJson.value = ''
    newValueType.value = 'text'
    message.success('已保存')
    refreshAll()
  } catch (error) {
    message.error(errorMessage(error))
  }
}

async function savePreference(row) {
  const changed = {
    value: row.draftValue,
    value_type: row.draftValueType,
    value_json: row.draftValueJson.trim() || null,
  }
  const same =
    row.value === changed.value &&
    row.value_type === changed.value_type &&
    (row.value_json || '') === changed.value_json
  if (same) return
  try {
    await api.put(`/memories/preference/${row.id}`, changed)
    Object.assign(row, {
      value: changed.value,
      value_type: changed.value_type,
      value_json: changed.value_json,
    })
    message.success('已更新')
  } catch (error) {
    message.error(errorMessage(error))
  }
}

function removePreference(row) {
  dialog.warning({
    title: '删除这条习惯/偏好',
    content:
      `确定删除「${row.key}」吗？删除后不会再学回来：` +
      '系统会留下抑制标记，之后观察到同样的行为也不会重新记成习惯。',
    positiveText: '删除',
    negativeText: '取消',
    onPositiveClick: async () => {
      deletingId.value = row.id
      try {
        await api.delete(`/memory/habits/${row.id}`)
        message.success('已删除，不会再学回来')
        refreshAll()
      } catch (error) {
        message.error(errorMessage(error))
      } finally {
        deletingId.value = null
      }
    },
  })
}

async function exportMemberData() {
  if (!memberId.value) return
  try {
    const { data } = await api.post(`/members/${memberId.value}/privacy/export`)
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `member-${memberId.value}-data.json`
    link.click()
    URL.revokeObjectURL(url)
    message.success('已导出该成员数据')
  } catch (error) {
    message.error(errorMessage(error))
  }
}

function deleteMemberProfile() {
  const name = selectedMember.value?.display_name || selectedMember.value?.username || '该成员'
  dialog.warning({
    title: '删除该成员画像数据',
    content:
      `将删除 ${name} 的偏好、反馈、会话消息、私有常识、提案与定时任务等个人数据，` +
      '并写入审计日志。账号本身不会被删除。此操作不可恢复，确定继续？',
    positiveText: '继续',
    negativeText: '取消',
    onPositiveClick: () => {
      dialog.error({
        title: '再次确认',
        content: '删除后模型将不再记得这些数据，确定删除？',
        positiveText: '确认删除',
        negativeText: '返回',
        onPositiveClick: async () => {
          try {
            const { data } = await api.post(`/members/${memberId.value}/privacy/delete`)
            const deleted = data.deleted || {}
            const total = Object.values(deleted).reduce(
              (sum, value) => sum + Number(value || 0),
              0,
            )
            message.success(`已删除该成员个人数据，共 ${total} 条`)
            refreshAll()
          } catch (error) {
            message.error(errorMessage(error))
          }
        },
      })
    },
  })
}

function purgeMemories() {
  const name = selectedMember.value?.display_name || selectedMember.value?.username || '该成员'
  dialog.warning({
    title: '清空记忆',
    content: `将清空 ${name} 的全部偏好与反馈记忆，此操作不可恢复。`,
    positiveText: '继续',
    negativeText: '取消',
    onPositiveClick: () => {
      dialog.error({
        title: '再次确认',
        content: '清空后模型将不再记得这些偏好和反馈，确定继续？',
        positiveText: '确认清空',
        negativeText: '返回',
        onPositiveClick: async () => {
          try {
            const { data } = await api.post('/memories/purge', {
              confirm: true,
              member_id: memberId.value,
            })
            message.success(
              `已清空偏好 ${data.purged_preferences} 条、反馈 ${data.purged_feedback} 条`,
            )
            refreshAll()
          } catch (error) {
            message.error(errorMessage(error))
          }
        },
      })
    },
  })
}

const FEEDBACK_EVENT_LABELS = {
  proposal_rejected: '提案被拒绝',
  proposal_approved: '提案被批准',
  proposal_undone: '执行被撤销',
  manual_reverted: '手动改回',
}
const FEEDBACK_DECISION_LABELS = {
  rejected: '拒绝',
  approved: '批准',
  undone: '撤销',
  accepted: '接受',
}
const feedbackColumns = [
  { title: '事件类型', key: 'event_type', width: 110,
    render: (row) => FEEDBACK_EVENT_LABELS[row.event_type] || row.event_type },
  { title: '动作签名', key: 'action_signature', width: 220, ellipsis: { tooltip: true } },
  { title: '最近决定', key: 'decision', width: 100,
    render: (row) => FEEDBACK_DECISION_LABELS[row.decision] || row.decision || '—' },
  { title: '次数', key: 'count', width: 70 },
  {
    title: '连续拒绝',
    key: 'consecutive_rejects',
    width: 100,
    render: (row) =>
      h(
        NTag,
        {
          size: 'small',
          type: row.consecutive_rejects >= 2 ? 'error' : 'default',
        },
        { default: () => String(row.consecutive_rejects) },
      ),
  },
  {
    title: '最近触发',
    key: 'last_triggered_at',
    width: 170,
    render: (row) => formatTime(row.last_triggered_at),
  },
]

onMounted(async () => {
  await loadMembers()
  if (!memberId.value && members.value.length) memberId.value = members.value[0].id
  refreshAll()
})
</script>

<template>
  <div>
    <h2 class="page-title">记忆与习惯</h2>
    <p class="page-subtitle">
      管家从日常里学到的偏好、习惯和空间画像都在这里；能力越用越稳，但学习不扩大授权，删除后不会再学回来。
    </p>

    <div class="memory-toolbar">
      <n-select
        v-if="isAdmin"
        v-model:value="memberId"
        :options="memberOptions"
        style="width: 220px"
        placeholder="选择成员"
        @update:value="loadMemories"
      />
      <n-button :loading="loading || habitsLoading" @click="refreshAll">刷新</n-button>
      <span v-if="overview" class="muted">共 {{ totalHabits }} 条习惯/偏好</span>
      <n-button :disabled="!memberId" @click="exportMemberData">导出该成员数据</n-button>
      <n-button type="error" secondary :disabled="!isAdmin" @click="purgeMemories">
        清空该成员记忆
      </n-button>
      <n-button type="error" ghost :disabled="!memberId" @click="deleteMemberProfile">
        删除该成员画像数据
      </n-button>
      <span v-if="!isAdmin" class="muted">仅管理员可以清空记忆</span>
    </div>

    <n-alert v-if="habitsError" type="error" title="分类概览加载失败" style="margin-bottom: 14px">
      {{ habitsError }}
      <n-button size="small" style="margin-left: 10px" @click="loadOverview">重试</n-button>
    </n-alert>
    <n-spin :show="habitsLoading">
      <template v-if="overview">
        <div class="category-grid">
          <button
            v-for="category in CATEGORY_ORDER"
            :key="category"
            type="button"
            class="category-card"
            :class="{ active: selectedCategory === category }"
            @click="toggleCategory(category)"
          >
            <span class="category-count">{{ categoryCounts[category] ?? 0 }}</span>
            <span class="muted">{{ CATEGORY_LABELS[category] }}</span>
          </button>
        </div>
        <p class="muted" style="margin: 8px 0 0">
          以上是全部可见范围内习惯/偏好按分类的条数，不是成员账号数；成员账号当前
          {{ overview.member_count ?? 0 }} 个，在「配置」页的成员管理里维护。
        </p>
        <p v-if="selectedCategory" class="muted" style="margin: 8px 0 0">
          下方「偏好记忆」正在只看「{{ CATEGORY_LABELS[selectedCategory] }}」，
          再点一次该卡片恢复全部。
        </p>

        <h3 class="section-title">
          空间画像
          <span v-if="spaces.length" class="muted section-count">
            有画像 {{ spacesWithProfile.length }} / 共 {{ spaces.length }} 个空间
          </span>
        </h3>
        <div v-if="!spaces.length" class="muted">暂无空间画像</div>
        <template v-else>
          <div v-if="spacesWithProfile.length" class="profile-list">
            <div v-for="space in spacesWithProfile" :key="space.space_id" class="profile-card">
              <div class="profile-head">
                <span class="profile-name">{{ space.space_name || `空间 ${space.space_id}` }}</span>
                <span v-if="space.room_type" class="muted">{{ space.room_type }}</span>
                <span class="profile-spacer" />
                <n-tag
                  v-for="tier in ['observe', 'propose', 'auto']"
                  :key="tier"
                  size="small"
                  :type="READINESS_TYPES[tier]"
                >
                  {{ READINESS_LABELS[tier] }} {{ space.readiness_counts?.[tier] ?? 0 }}
                </n-tag>
              </div>
              <div v-for="group in profileGroups(space)" :key="group.bucket" class="profile-line">
                <span class="bucket-inline">{{ group.label }}</span>
                <span v-for="(entry, index) in group.entries" :key="index" class="profile-entry">
                  <span class="profile-dimension">{{ entry.dimension || '—' }}</span>
                  <span class="profile-value">{{ valueText(entry.value) }}</span>
                  <span class="muted">证据 {{ entry.evidence_count ?? '—' }} 次</span>
                  <n-tag size="tiny" :type="READINESS_TYPES[entry.readiness] || 'default'">
                    {{ READINESS_LABELS[entry.readiness] || entry.readiness || '未知' }}
                  </n-tag>
                </span>
              </div>
            </div>
          </div>
          <p v-if="spacesWithoutProfile.length" class="muted profile-idle">
            仍在观察（还没有学到画像）：{{ spacesWithoutProfile.map((s) => s.space_name || `空间 ${s.space_id}`).join('、') }}
          </p>
        </template>
      </template>
    </n-spin>

    <h3 class="section-title">
      偏好记忆
      <span v-if="selectedMember" class="muted section-count">
        {{ selectedMember.display_name || selectedMember.username }}
      </span>
    </h3>
    <n-alert v-if="loadError" type="error" title="偏好记忆加载失败" style="margin-bottom: 14px">
      {{ loadError }}
      <n-button size="small" style="margin-left: 10px" @click="loadMemories">重试</n-button>
    </n-alert>
    <n-card class="section-card" size="small">
      <div class="memory-toolbar" style="flex-wrap: wrap; gap: 8px">
        <n-input v-model:value="newKey" placeholder="key，如 climate.夏季空调温度" style="width: 240px" />
        <n-input v-model:value="newValue" placeholder="value 说明，如 26 左右" style="width: 180px" />
        <n-select v-model:value="newValueType" :options="VALUE_TYPE_OPTIONS" style="width: 130px" />
        <n-input
          v-model:value="newValueJson"
          placeholder="结构化值，如 26 或 [22,28] 或 true"
          style="width: 220px"
        />
        <n-button type="primary" @click="addPreference">新增</n-button>
      </div>
      <n-spin :show="loading">
        <div v-if="!filteredPreferences.length" class="muted">
          {{ selectedCategory ? '这一类还没有偏好记忆' : '暂无偏好记忆' }}
        </div>
        <div
          v-for="row in filteredPreferences"
          :key="row.id"
          style="
            display: flex;
            gap: 10px;
            align-items: center;
            padding: 9px 0;
            border-bottom: 1px solid rgba(128, 128, 128, 0.14);
            flex-wrap: wrap;
          "
        >
          <code style="min-width: 200px">{{ row.key }}</code>
          <n-tag size="small" type="default">{{ categoryLabel(row.category) }}</n-tag>
          <n-tag size="small" type="default">{{ TYPE_LABELS[row.value_type] || row.value_type }}</n-tag>
          <n-tag size="small" :type="row.source === 'llm' ? 'info' : 'default'">
            来源：{{ SOURCE_LABELS[row.source] || row.source }}
          </n-tag>
          <n-tag v-if="row.source === 'llm'" size="small" type="warning">
            置信度：{{ row.confidence }}
          </n-tag>
          <n-input v-model:value="row.draftValue" size="small" style="flex: 1; min-width: 180px" />
          <n-select
            v-model:value="row.draftValueType"
            :options="VALUE_TYPE_OPTIONS"
            size="small"
            style="width: 120px"
          />
          <n-input
            v-model:value="row.draftValueJson"
            size="small"
            placeholder="结构化值（可空）"
            style="flex: 1; min-width: 160px"
          />
          <n-button
            size="small"
            :disabled="
              row.value === row.draftValue &&
              row.value_type === row.draftValueType &&
              (row.value_json || '') === (row.draftValueJson || '')
            "
            @click="savePreference(row)"
          >
            保存
          </n-button>
          <n-button
            size="small"
            type="error"
            quaternary
            :loading="deletingId === row.id"
            @click="removePreference(row)"
          >
            删除
          </n-button>
        </div>
      </n-spin>
    </n-card>

    <h3 class="section-title">反馈记忆</h3>
    <n-card class="section-card" size="small">
      <n-data-table
        :columns="feedbackColumns"
        :data="feedback"
        :loading="loading"
        :bordered="false"
        :single-line="false"
        size="small"
      />
    </n-card>

    <template v-if="suppressions.length">
      <h3 class="section-title">已删除、不再学习</h3>
      <n-card class="section-card" size="small">
        <div v-for="item in suppressions" :key="item.id" class="suppression-row">
          <code>{{ item.key }}</code>
          <n-tag size="small" type="default">{{ categoryLabel(item.category) }}</n-tag>
          <span class="muted">{{ SCOPE_LABELS[item.scope] || item.scope || '' }}</span>
          <span v-if="item.expires_at" class="muted">
            抑制至 {{ formatTime(item.expires_at) }}
          </span>
        </div>
      </n-card>
    </template>
  </div>
</template>

<style scoped>
.category-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(110px, 1fr));
  gap: 10px;
}

.category-card {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  padding: 12px 14px;
  border: 1px solid rgba(128, 128, 128, 0.22);
  border-radius: 10px;
  background: transparent;
  color: inherit;
  font: inherit;
  cursor: pointer;
  text-align: left;
}

.category-card:hover {
  border-color: rgba(64, 128, 255, 0.5);
}

.category-card.active {
  border-color: rgba(64, 128, 255, 0.75);
  background: rgba(64, 128, 255, 0.1);
}

.category-count {
  font-size: 22px;
  font-weight: 600;
  line-height: 1.2;
}

.section-count {
  margin-left: 8px;
  font-weight: normal;
}

.profile-list {
  display: grid;
  gap: 8px;
}

.profile-card {
  padding: 10px 14px;
  border: 1px solid rgba(128, 128, 128, 0.18);
  border-radius: 10px;
}

.profile-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.profile-name {
  font-weight: 600;
}

.profile-spacer {
  flex: 1;
}

.profile-line {
  display: flex;
  align-items: center;
  gap: 4px 12px;
  flex-wrap: wrap;
  margin-top: 6px;
  font-size: 13px;
}

.bucket-inline {
  font-weight: 600;
}

.profile-entry {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.profile-value {
  word-break: break-word;
}

.profile-idle {
  margin: 8px 0 0;
}

.suppression-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  padding: 7px 0;
  border-bottom: 1px solid rgba(128, 128, 128, 0.1);
  font-size: 13px;
}

.suppression-row:last-child {
  border-bottom: 0;
}
</style>
