<script setup>
import { computed, h, onMounted, ref } from 'vue'
import { NButton, NTag, useDialog, useMessage } from 'naive-ui'

import api, { errorMessage } from '../api'
import { formatTime, pretty } from '../utils'

const message = useMessage()
const dialog = useDialog()

const loading = ref(false)
const loadError = ref('')
const data = ref(null)
const selectedCategory = ref(null)
const deletingId = ref(null)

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
const SCOPE_LABELS = { member: '个人', home: '家庭', global: '全局', space: '空间' }

const categoryCounts = computed(() => data.value?.category_counts || {})
const totalHabits = computed(() => data.value?.total_habits ?? (data.value?.habits || []).length)
const habits = computed(() => data.value?.habits || [])
const spaces = computed(() => data.value?.spaces || [])
const spacesWithProfile = computed(() => spaces.value.filter((s) => (s.profile || []).length))
const spacesWithoutProfile = computed(() => spaces.value.filter((s) => !(s.profile || []).length))
const suppressions = computed(() => data.value?.suppressions || [])

const filteredHabits = computed(() => {
  if (!selectedCategory.value) return habits.value
  return habits.value.filter((row) =>
    selectedCategory.value === 'uncategorized'
      ? !CATEGORY_LABELS[row.category] || row.category === 'uncategorized'
      : row.category === selectedCategory.value,
  )
})

function categoryLabel(category) {
  return CATEGORY_LABELS[category] || category || '未分类'
}

function valueText(value) {
  if (value === null || value === undefined || value === '') return '—'
  return typeof value === 'object' ? pretty(value) : String(value)
}

// 空间画像按时段分组展示；未知时段排在已知时段之后，原样显示。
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

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    const { data: payload } = await api.get('/memory/habits')
    data.value = payload
  } catch (error) {
    loadError.value = errorMessage(error)
  } finally {
    loading.value = false
  }
}

function toggleCategory(category) {
  selectedCategory.value = selectedCategory.value === category ? null : category
}

function confirmDelete(row) {
  dialog.warning({
    title: '删除这条习惯',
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
        await load()
      } catch (error) {
        message.error(errorMessage(error))
      } finally {
        deletingId.value = null
      }
    },
  })
}

const habitColumns = [
  { title: '键', key: 'key', minWidth: 200, ellipsis: { tooltip: true } },
  {
    title: '分类',
    key: 'category',
    width: 100,
    render: (row) =>
      h(NTag, { size: 'small', type: 'default' }, { default: () => categoryLabel(row.category) }),
  },
  {
    title: '范围',
    key: 'scope',
    width: 80,
    render: (row) => SCOPE_LABELS[row.scope] || row.scope || '—',
  },
  {
    title: '值',
    key: 'value',
    minWidth: 180,
    ellipsis: { tooltip: true },
    render: (row) => valueText(row.value),
  },
  {
    title: '证据次数',
    key: 'evidence_count',
    width: 90,
    render: (row) => (row.evidence_count ?? '—'),
  },
  {
    title: '有效期至',
    key: 'valid_until',
    width: 160,
    render: (row) => (row.valid_until ? formatTime(row.valid_until) : '长期'),
  },
  {
    title: '操作',
    key: 'actions',
    width: 80,
    render: (row) =>
      h(
        NButton,
        {
          size: 'tiny',
          type: 'error',
          quaternary: true,
          loading: deletingId.value === row.id,
          onClick: () => confirmDelete(row),
        },
        { default: () => '删除' },
      ),
  },
]

onMounted(load)
</script>

<template>
  <div>
    <h2 class="page-title">习惯与记忆</h2>
    <p class="page-subtitle">管家从日常里学到的东西都在这里；删掉的习惯不会再学回来。</p>

    <n-space style="margin-bottom: 14px" align="center">
      <n-button :loading="loading" @click="load">刷新</n-button>
      <span v-if="data" class="muted">共 {{ totalHabits }} 条习惯</span>
    </n-space>

    <n-alert v-if="loadError" type="error" title="习惯与记忆加载失败" style="margin-bottom: 14px">
      {{ loadError }}
      <n-button size="small" style="margin-left: 10px" @click="load">重试</n-button>
    </n-alert>

    <n-spin :show="loading">
      <template v-if="data">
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
          以上是管家学到的习惯/偏好按分类的条数，不是成员账号数；成员账号当前
          {{ data.member_count ?? 0 }} 个，在「配置」页的成员管理里维护。
        </p>
        <p v-if="selectedCategory" class="muted" style="margin: 8px 0 0">
          正在只看「{{ CATEGORY_LABELS[selectedCategory] }}」，再点一次该卡片恢复全部。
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

        <h3 class="section-title">习惯清单</h3>
        <n-card class="section-card" size="small">
          <div v-if="!filteredHabits.length" class="muted">
            {{ selectedCategory ? '这一类还没有习惯' : '还没有学到习惯' }}
          </div>
          <n-data-table
            v-else
            :columns="habitColumns"
            :data="filteredHabits"
            :bordered="false"
            :single-line="false"
            :row-key="(row) => row.id"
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
      </template>
    </n-spin>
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

.bucket-group {
  padding: 8px 0;
  border-bottom: 1px solid rgba(128, 128, 128, 0.1);
}

.bucket-group:last-child {
  border-bottom: 0;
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
