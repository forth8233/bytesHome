<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { useMessage } from 'naive-ui'

import api, { errorMessage } from '../api'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const message = useMessage()

const DOMAIN_ORDER = ['temperature', 'air', 'light', 'sound', 'safety', 'entertainment']
const DOMAIN_LABELS = {
  temperature: '温度',
  air: '空气',
  light: '光',
  sound: '声音',
  safety: '安全',
  entertainment: '娱乐',
}
const METRIC_LABELS = {
  temperature: '温度',
  humidity: '湿度',
  co2: 'CO2',
  pm25: 'PM2.5',
  voc: 'VOC',
  illuminance: '照度',
  noise_level: '噪声',
  smoke: '烟雾',
  gas: '燃气',
  water_leak: '漏水',
  door: '门',
  window: '窗',
  media_state: '媒体状态',
}
const METRIC_UNITS = {
  temperature: '℃',
  humidity: '%',
  co2: 'ppm',
  pm25: 'μg/m³',
  voc: 'μg/m³',
  illuminance: 'lx',
  noise_level: 'dB',
}
const SPACE_TYPE_LABELS = {
  home: '全屋',
  floor: '楼层',
  room: '房间',
  zone: '区域',
  virtual: '虚拟空间',
}
const GAP_STATUS = {
  within: { label: '在目标内', type: 'success' },
  below: { label: '低于目标', type: 'warning' },
  above: { label: '高于目标', type: 'warning' },
  unknown: { label: '无观测', type: 'default' },
  stale: { label: '观测已过期', type: 'warning' },
  invalid: { label: '观测无效', type: 'error' },
}
const OBS_QUALITY = {
  suspect: { label: '可疑', type: 'warning' },
  stale: { label: '观测已过期', type: 'warning' },
  invalid: { label: '观测无效', type: 'error' },
}
const OCCUPANCY_LABELS = {
  occupied: { label: '有人', type: 'info' },
  unoccupied: { label: '无人', type: 'default' },
  vacant: { label: '无人', type: 'default' },
  unknown: { label: '未知', type: 'default' },
}
const APPROVAL_LABELS = {
  approved: { label: '已生效', type: 'success' },
  pending: { label: '待确认', type: 'warning' },
  disabled: { label: '已停用', type: 'default' },
}
const SOURCE_LABELS = {
  explicit_user: '你亲自设定',
  inferred_suggestion: '系统推断建议',
}
const ROOM_TYPE_LABELS = { normal: '普通', elderly: '老人房', child: '儿童房' }
const PRIVACY_LABELS = { normal: '普通', private: '私密' }
const PRECEDENCE_LABELS = {
  explicit_goal_over_profile: '显式目标优先于学习偏好',
  profile_hint_only: '仅有学习偏好，不能据此授权执行',
}
const IMPORT_STATUS = {
  new: { label: '将新建', type: 'success' },
  existing: { label: '已关联，跳过', type: 'default' },
  name_conflict: { label: '同名未关联，跳过', type: 'warning' },
}

const spaces = ref([])
const spacesLoading = ref(false)
const spacesError = ref('')
const selectedId = ref(null)

const detailLoading = ref(false)
const detailErrors = ref([])
const spaceState = ref(null)
const environment = ref(null)
const goals = ref([])
let detailSeq = 0

const importOpen = ref(false)
const importLoading = ref(false)
const importSubmitting = ref(false)
const importError = ref('')
const importPlan = ref(null)
const importResult = ref(null)
const importNewCount = computed(() => {
  const summary = importPlan.value?.summary
  return summary ? summary.new_floors + summary.new_areas : 0
})

const spaceModal = ref(false)
const spaceSaving = ref(false)
const spaceEditingId = ref(null)
const spaceForm = reactive({
  name: '',
  space_type: 'room',
  parent_space_id: null,
  room_type: 'normal',
  privacy_level: 'normal',
  usage_type: '',
  ha_area_id: '',
})
const spaceTypeOptions = Object.entries(SPACE_TYPE_LABELS).map(([value, label]) => ({
  label,
  value,
}))

// 按 parent_space_id 展平为带深度的列表；父级缺失或成环的空间不丢弃，落到顶层。
const spaceTree = computed(() => {
  const byId = new Map(spaces.value.map((space) => [space.id, space]))
  const children = new Map()
  const roots = []
  for (const space of spaces.value) {
    if (space.parent_space_id != null && byId.has(space.parent_space_id)) {
      const siblings = children.get(space.parent_space_id) || []
      siblings.push(space)
      children.set(space.parent_space_id, siblings)
    } else {
      roots.push(space)
    }
  }
  const rows = []
  const visited = new Set()
  const walk = (space, depth) => {
    if (visited.has(space.id)) return
    visited.add(space.id)
    rows.push({ space, depth })
    for (const child of children.get(space.id) || []) walk(child, depth + 1)
  }
  for (const root of roots) walk(root, 0)
  for (const space of spaces.value) {
    if (!visited.has(space.id)) walk(space, 0)
  }
  return rows
})

const selectedSpace = computed(
  () => spaces.value.find((space) => space.id === selectedId.value) || null,
)
const parentSpaceOptions = computed(() =>
  spaceTree.value
    .filter(({ space }) => space.id !== spaceEditingId.value)
    .map(({ space, depth }) => ({
      label: `${'　'.repeat(depth)}${space.name}（${SPACE_TYPE_LABELS[space.space_type] || space.space_type}）`,
      value: space.id,
    })),
)
// 详情优先用 /state 返回的空间对象，接口部分失败时退回列表里的数据，不白屏。
const detailSpace = computed(() => spaceState.value?.space || selectedSpace.value)
const occupancy = computed(() => {
  const raw = spaceState.value?.occupancy
  if (!raw) return { label: '未知', type: 'default' }
  return OCCUPANCY_LABELS[raw] || { label: `未知（${raw}）`, type: 'default' }
})
const goalById = computed(() => new Map(goals.value.map((goal) => [goal.id, goal])))

function domainData(domain) {
  return environment.value?.domains?.[domain] || null
}

function fmtNum(value) {
  if (value == null || value === '') return '—'
  const num = Number(value)
  if (Number.isNaN(num)) return String(value)
  return String(Math.round(num * 1000) / 1000)
}

function fmtMetricValue(metric, value) {
  if (value == null || value === '') return '—'
  const unit = METRIC_UNITS[metric]
  return unit ? `${fmtNum(value)} ${unit}` : fmtNum(value)
}

function targetText(goal) {
  if (!goal) return '—'
  const unit = METRIC_UNITS[goal.metric] ? ` ${METRIC_UNITS[goal.metric]}` : ''
  if (goal.target_min != null || goal.target_max != null) {
    const lo = goal.target_min != null ? fmtNum(goal.target_min) : '不限'
    const hi = goal.target_max != null ? fmtNum(goal.target_max) : '不限'
    return `${lo} ~ ${hi}${unit}`
  }
  if (goal.target_value != null) return `${fmtNum(goal.target_value)}${unit}`
  return '未设目标值'
}

function gapText(gap) {
  if (gap.status === 'within') return '差距 0'
  if (gap.gap == null) return ''
  const direction =
    gap.direction === 'increase' ? '需升高' : gap.direction === 'decrease' ? '需降低' : ''
  return `差距 ${fmtMetricValue(gap.metric, gap.gap)}${direction ? `（${direction}）` : ''}`
}

function gapNote(gap) {
  if (gap.status === 'stale') return '观测已过期，不据此判断当前状态。'
  if (gap.status === 'invalid') return '观测值无效（缺失或不可用），不据此判断。'
  if (gap.status === 'unknown') return '尚无观测值，差距未知。'
  return ''
}

async function loadSpaces() {
  spacesLoading.value = true
  spacesError.value = ''
  try {
    const { data } = await api.get('/spaces')
    spaces.value = data.items || []
    if (!spaces.value.some((space) => space.id === selectedId.value)) {
      selectedId.value = spaces.value[0]?.id ?? null
    }
    if (selectedId.value != null) {
      await loadDetail(selectedId.value)
    } else {
      spaceState.value = null
      environment.value = null
      goals.value = []
      detailErrors.value = []
    }
  } catch (error) {
    spacesError.value = errorMessage(error)
  } finally {
    spacesLoading.value = false
  }
}

async function loadDetail(spaceId) {
  const seq = ++detailSeq
  detailLoading.value = true
  detailErrors.value = []
  const [stateRes, envRes, goalsRes] = await Promise.allSettled([
    api.get(`/spaces/${spaceId}/state`),
    api.get(`/spaces/${spaceId}/environment`),
    api.get(`/spaces/${spaceId}/goals`),
  ])
  if (seq !== detailSeq) return // 已切换空间，丢弃过期响应
  const errors = []
  if (stateRes.status === 'fulfilled') {
    spaceState.value = stateRes.value.data
  } else {
    spaceState.value = null
    errors.push({ label: '空间状态', message: errorMessage(stateRes.reason) })
  }
  if (envRes.status === 'fulfilled') {
    environment.value = envRes.value.data
  } else {
    environment.value = null
    errors.push({ label: '环境评估', message: errorMessage(envRes.reason) })
  }
  if (goalsRes.status === 'fulfilled') {
    goals.value = goalsRes.value.data.items || []
  } else {
    goals.value = []
    errors.push({ label: '环境目标', message: errorMessage(goalsRes.reason) })
  }
  detailErrors.value = errors
  detailLoading.value = false
}

function selectSpace(spaceId) {
  if (spaceId === selectedId.value) return
  selectedId.value = spaceId
  loadDetail(spaceId)
}

function retryDetail() {
  if (selectedId.value != null) loadDetail(selectedId.value)
}

function openCreateSpace() {
  spaceEditingId.value = null
  Object.assign(spaceForm, {
    name: '',
    space_type: 'room',
    parent_space_id: null,
    room_type: 'normal',
    privacy_level: 'normal',
    usage_type: '',
    ha_area_id: '',
  })
  spaceModal.value = true
}

function openEditSpace(space) {
  if (!space) return
  spaceEditingId.value = space.id
  Object.assign(spaceForm, {
    name: space.name || '',
    space_type: space.space_type || 'room',
    parent_space_id: space.parent_space_id ?? null,
    room_type: space.room_type || 'normal',
    privacy_level: space.privacy_level || 'normal',
    usage_type: space.usage_type || '',
    ha_area_id: space.ha_area_id || '',
  })
  spaceModal.value = true
}

async function saveSpace() {
  if (!spaceForm.name.trim()) {
    message.warning('请填写空间名称')
    return
  }
  spaceSaving.value = true
  const payload = {
    name: spaceForm.name.trim(),
    space_type: spaceForm.space_type,
    parent_space_id: spaceForm.parent_space_id ?? null,
    room_type: spaceForm.room_type || 'normal',
    privacy_level: spaceForm.privacy_level || 'normal',
    usage_type: spaceForm.usage_type || '',
    ha_area_id: spaceForm.ha_area_id.trim() || null,
  }
  try {
    if (spaceEditingId.value != null) {
      const { data } = await api.patch(`/spaces/${spaceEditingId.value}`, payload)
      message.success('空间已更新')
      selectedId.value = data.id
    } else {
      const { data } = await api.post('/spaces', payload)
      message.success('空间已创建')
      selectedId.value = data.id
    }
    spaceModal.value = false
    await loadSpaces()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    spaceSaving.value = false
  }
}

async function decideGoal(goal, approve) {
  try {
    await api.post(
      `/spaces/${selectedId.value}/goals/${goal.id}/${approve ? 'approve' : 'reject'}`,
    )
    message.success(approve ? '目标已确认生效' : '目标已拒绝')
    if (selectedId.value != null) loadDetail(selectedId.value)
  } catch (error) {
    message.error(errorMessage(error))
  }
}

function importStatus(status) {
  return IMPORT_STATUS[status] || { label: status, type: 'default' }
}

function importFloorText(row) {
  if (row.floor_name) return row.floor_name
  return row.floor_status === 'unknown' ? 'HA 里没有这个楼层' : '未分配楼层'
}

async function openImport() {
  importOpen.value = true
  importLoading.value = true
  importError.value = ''
  importPlan.value = null
  importResult.value = null
  try {
    const { data } = await api.get('/spaces/ha-import/preview')
    importPlan.value = data
  } catch (error) {
    importError.value = errorMessage(error)
  } finally {
    importLoading.value = false
  }
}

async function confirmImport() {
  importSubmitting.value = true
  importError.value = ''
  try {
    const { data } = await api.post('/spaces/ha-import')
    importResult.value = data.created
    message.success(
      `已导入：楼层 ${data.created.floors.length} 个、房间 ${data.created.areas.length} 个`,
    )
    try {
      const { data: plan } = await api.get('/spaces/ha-import/preview')
      importPlan.value = plan
    } catch {
      importPlan.value = null
    }
    await loadSpaces()
  } catch (error) {
    importError.value = errorMessage(error)
  } finally {
    importSubmitting.value = false
  }
}

onMounted(loadSpaces)
</script>

<template>
  <div>
    <h2 class="page-title">空间总览</h2>
    <p class="page-subtitle">
      以空间为单位看环境：没有配置传感器或目标的域如实标注「未配置」，不推断、不虚构状态。
    </p>

    <div v-if="auth.isAdmin" class="page-actions">
      <n-button size="small" type="primary" @click="openCreateSpace">
        新建空间
      </n-button>
      <n-button size="small" :loading="importLoading" @click="openImport">
        从 HA 导入区域
      </n-button>
      <span class="muted">
        只新建未关联的区域和楼层；已有空间不改名、不移动、不删除。
      </span>
    </div>

    <n-alert v-if="spacesError" type="error" title="空间列表加载失败" style="margin-bottom: 14px">
      <div>{{ spacesError }}</div>
      <n-button size="small" style="margin-top: 8px" :loading="spacesLoading" @click="loadSpaces">
        重试
      </n-button>
    </n-alert>

    <n-spin :show="spacesLoading && !spaces.length">
      <n-empty
        v-if="!spacesLoading && !spacesError && !spaces.length"
        description="还没有空间。创建空间后，这里会按全屋 / 楼层 / 房间 / 区域的层级展示。"
        style="padding: 48px 0"
      />

      <div v-else-if="spaces.length" class="spaces-layout">
        <n-card size="small" title="空间" class="space-list-card">
          <template #header-extra>
            <n-button size="tiny" :loading="spacesLoading" @click="loadSpaces">刷新</n-button>
          </template>
          <div class="space-list">
            <button
              v-for="{ space, depth } in spaceTree"
              :key="space.id"
              type="button"
              class="space-item"
              :class="{ active: space.id === selectedId }"
              :style="{ paddingLeft: `${10 + depth * 18}px` }"
              @click="selectSpace(space.id)"
            >
              <span class="space-item-name">{{ space.name }}</span>
              <span class="muted">
                {{ SPACE_TYPE_LABELS[space.space_type] || space.space_type }}
                <template v-if="space.floor != null"> · {{ space.floor }} 层</template>
              </span>
              <n-tag v-if="space.enabled === false" size="tiny" type="default">已停用</n-tag>
            </button>
          </div>
        </n-card>

        <div class="space-detail">
          <n-alert
            v-if="detailErrors.length"
            type="error"
            title="部分数据加载失败"
            style="margin-bottom: 14px"
          >
            <div v-for="item in detailErrors" :key="item.label">
              {{ item.label }}：{{ item.message }}
            </div>
            <n-button size="small" style="margin-top: 8px" :loading="detailLoading" @click="retryDetail">
              重试
            </n-button>
          </n-alert>

          <n-spin :show="detailLoading">
            <template v-if="detailSpace">
              <n-card size="small" style="margin-bottom: 14px">
                <template #header>
                  <n-space align="center" :size="8">
                    <span>{{ detailSpace.name }}</span>
                    <n-tag size="small" :type="occupancy.type">占用：{{ occupancy.label }}</n-tag>
                    <n-tag v-if="detailSpace.enabled === false" size="small" type="default">
                      已停用
                    </n-tag>
                  </n-space>
                </template>
                <template v-if="auth.isAdmin" #header-extra>
                  <n-button size="tiny" @click="openEditSpace(detailSpace)">编辑空间</n-button>
                </template>
                <n-descriptions label-placement="left" :column="3" size="small">
                  <n-descriptions-item label="类型">
                    {{ SPACE_TYPE_LABELS[detailSpace.space_type] || detailSpace.space_type || '—' }}
                  </n-descriptions-item>
                  <n-descriptions-item label="楼层">
                    {{ detailSpace.floor != null ? `${detailSpace.floor} 层` : '—' }}
                  </n-descriptions-item>
                  <n-descriptions-item label="房间类型">
                    {{ ROOM_TYPE_LABELS[detailSpace.room_type] || detailSpace.room_type || '—' }}
                  </n-descriptions-item>
                  <n-descriptions-item label="隐私等级">
                    {{ PRIVACY_LABELS[detailSpace.privacy_level] || detailSpace.privacy_level || '—' }}
                  </n-descriptions-item>
                  <n-descriptions-item label="用途">
                    {{ detailSpace.usage_type || '—' }}
                  </n-descriptions-item>
                  <n-descriptions-item label="主要成员">
                    {{ detailSpace.primary_member_id != null ? `#${detailSpace.primary_member_id}` : '—' }}
                  </n-descriptions-item>
                  <n-descriptions-item label="别名">
                    {{ (detailSpace.aliases || []).join('、') || '—' }}
                  </n-descriptions-item>
                </n-descriptions>
                <p v-if="spaceState?.note" class="muted" style="margin: 8px 0 0">
                  {{ spaceState.note }}
                </p>
              </n-card>

              <div class="domain-grid">
                <n-card v-for="domain in DOMAIN_ORDER" :key="domain" size="small">
                  <template #header>
                    <n-space align="center" :size="8">
                      <span>{{ DOMAIN_LABELS[domain] }}</span>
                      <n-tag v-if="!domainData(domain)" size="small" type="default">
                        未返回
                      </n-tag>
                      <n-tag
                        v-else-if="domainData(domain).status === 'not_configured'"
                        size="small"
                        type="default"
                      >
                        未配置
                      </n-tag>
                      <n-tag v-else size="small" type="info">已评估</n-tag>
                    </n-space>
                  </template>

                  <p v-if="!domainData(domain)" class="muted domain-empty">
                    环境评估未返回（见上方错误提示），不做判断。
                  </p>
                  <p
                    v-else-if="domainData(domain).status === 'not_configured'"
                    class="muted domain-empty"
                  >
                    {{ domainData(domain).explanation || '未配置传感器或目标，不虚构状态。' }}
                  </p>

                  <template v-else>
                    <div v-if="(domainData(domain).observations || []).length" class="obs-row">
                      <span class="muted">当前观测</span>
                      <span
                        v-for="obs in domainData(domain).observations"
                        :key="`obs-${obs.metric}`"
                        class="obs-item"
                      >
                        <strong>{{ METRIC_LABELS[obs.metric] || obs.metric }}</strong>
                        {{ fmtMetricValue(obs.metric, obs.value) }}
                        <n-tag
                          v-if="obs.quality !== 'valid'"
                          size="tiny"
                          :type="(OBS_QUALITY[obs.quality] || {}).type || 'default'"
                        >
                          {{ (OBS_QUALITY[obs.quality] || {}).label || obs.quality }}
                        </n-tag>
                      </span>
                    </div>
                    <div
                      v-for="gap in domainData(domain).gaps || []"
                      :key="`${gap.metric}-${gap.goal_id}`"
                      class="gap-row"
                    >
                      <n-space align="center" :size="8" wrap>
                        <strong>{{ METRIC_LABELS[gap.metric] || gap.metric }}</strong>
                        <n-tag
                          size="small"
                          :type="(GAP_STATUS[gap.status] || {}).type || 'default'"
                        >
                          {{ (GAP_STATUS[gap.status] || {}).label || gap.status }}
                        </n-tag>
                      </n-space>
                      <div class="gap-detail">
                        观测 {{ fmtMetricValue(gap.metric, gap.observed) }}
                        · 目标 {{ targetText(goalById.get(gap.goal_id)) }}
                        <template v-if="gapText(gap)"> · {{ gapText(gap) }}</template>
                      </div>
                      <div v-if="gapNote(gap)" class="muted">{{ gapNote(gap) }}</div>
                    </div>
                    <p v-if="!(domainData(domain).gaps || []).length" class="muted domain-empty">
                      已配置，但暂无可评估的目标差距。
                    </p>

                    <div v-if="(domainData(domain).candidates || []).length" class="candidates">
                      <div class="muted">
                        候选动作 {{ domainData(domain).candidates.length }} 个，均需确认后才执行：
                      </div>
                      <div
                        v-for="candidate in domainData(domain).candidates"
                        :key="candidate.capability_id"
                        class="candidate-row"
                      >
                        <span>{{ candidate.entity_id || candidate.capability_type }}</span>
                        <span class="muted">{{ candidate.capability_type }}</span>
                        <n-tag v-if="candidate.requires_confirmation" size="tiny" type="warning">
                          需确认
                        </n-tag>
                      </div>
                    </div>

                    <p v-if="domainData(domain).explanation" class="muted domain-note">
                      {{ domainData(domain).explanation }}
                      <template v-if="PRECEDENCE_LABELS[domainData(domain).precedence]">
                        · {{ PRECEDENCE_LABELS[domainData(domain).precedence] }}
                      </template>
                    </p>
                  </template>
                </n-card>
              </div>

              <n-card size="small" title="该空间的环境目标" style="margin-top: 14px">
                <p
                  v-if="!goals.length && detailErrors.some((item) => item.label === '环境目标')"
                  class="muted domain-empty"
                >
                  目标加载失败（见上方错误提示），不代表该空间没有目标。
                </p>
                <n-empty
                  v-else-if="!goals.length"
                  description="该空间还没有环境目标。没有目标时，对应域只会显示「未配置」，不会自行设定。"
                  size="small"
                  style="padding: 16px 0"
                />
                <div v-else>
                  <div v-for="goal in goals" :key="goal.id" class="goal-row">
                    <n-space align="center" :size="8" wrap>
                      <n-tag size="small" type="info">
                        {{ DOMAIN_LABELS[goal.domain] || goal.domain }}
                      </n-tag>
                      <strong>{{ METRIC_LABELS[goal.metric] || goal.metric }}</strong>
                      <span>目标 {{ targetText(goal) }}</span>
                      <span class="muted">死区 {{ fmtNum(goal.deadband) }}</span>
                      <span class="muted">优先级 {{ goal.priority }}</span>
                      <span class="muted">{{ SOURCE_LABELS[goal.source] || goal.source }}</span>
                      <n-tag
                        size="small"
                        :type="(APPROVAL_LABELS[goal.approval_status] || {}).type || 'default'"
                      >
                        {{ (APPROVAL_LABELS[goal.approval_status] || {}).label || goal.approval_status }}
                      </n-tag>
                    </n-space>
                    <n-space v-if="goal.approval_status === 'pending' && auth.isAdmin" :size="6">
                      <n-button size="tiny" type="primary" @click="decideGoal(goal, true)">
                        确认生效
                      </n-button>
                      <n-button size="tiny" type="error" ghost @click="decideGoal(goal, false)">
                        拒绝
                      </n-button>
                    </n-space>
                  </div>
                </div>
              </n-card>
            </template>
          </n-spin>
        </div>
      </div>
    </n-spin>

    <n-modal
      v-model:show="importOpen"
      preset="card"
      style="width: 720px"
      title="从 Home Assistant 导入区域"
    >
      <n-spin :show="importLoading">
        <n-alert v-if="importError" type="error" title="导入失败" style="margin-bottom: 12px">
          {{ importError }}
        </n-alert>
        <n-alert
          v-if="importResult"
          type="success"
          title="导入完成"
          style="margin-bottom: 12px"
        >
          新建楼层 {{ importResult.floors.length }} 个、房间 {{ importResult.areas.length }} 个。
        </n-alert>

        <template v-if="importPlan">
          <p class="import-summary">
            将新建楼层 {{ importPlan.summary.new_floors }} 个、房间
            {{ importPlan.summary.new_areas }} 个；已关联跳过
            {{ importPlan.summary.existing }} 个；同名未关联跳过
            {{ importPlan.summary.name_conflicts }} 个。
          </p>

          <n-alert
            v-if="importPlan.missing_in_ha.length"
            type="warning"
            title="有空间关联的 HA 区域或楼层已不存在"
            style="margin-bottom: 12px"
          >
            <div v-for="item in importPlan.missing_in_ha" :key="`${item.kind}-${item.space_id}`">
              {{ item.name }}（{{ item.kind === 'area' ? '区域' : '楼层' }} {{ item.ha_id }}）
            </div>
            <div class="muted">导入不会删除或停用它们，需要你手动处理。</div>
          </n-alert>

          <h4>楼层</h4>
          <p v-if="!importPlan.floors.length" class="muted">HA 没有楼层。</p>
          <div v-for="row in importPlan.floors" :key="row.ha_floor_id" class="import-row">
            <span class="import-name">{{ row.name }}</span>
            <span class="mono muted">{{ row.ha_floor_id }}</span>
            <n-tag size="tiny" :type="importStatus(row.status).type">
              {{ importStatus(row.status).label }}
            </n-tag>
          </div>

          <h4>区域</h4>
          <p v-if="!importPlan.areas.length" class="muted">HA 没有区域。</p>
          <div v-for="row in importPlan.areas" :key="row.ha_area_id" class="import-row">
            <span class="import-name">{{ row.name }}</span>
            <span class="mono muted">{{ row.ha_area_id }}</span>
            <span class="muted">{{ importFloorText(row) }}</span>
            <n-tag size="tiny" :type="importStatus(row.status).type">
              {{ importStatus(row.status).label }}
            </n-tag>
          </div>
        </template>
        <p v-else-if="!importLoading && !importError" class="muted">没有可显示的导入预览。</p>
      </n-spin>

      <template #footer>
        <n-space justify="end">
          <n-button :disabled="importSubmitting" @click="importOpen = false">关闭</n-button>
          <n-button
            type="primary"
            :loading="importSubmitting"
            :disabled="importLoading || !importPlan || importNewCount === 0"
            @click="confirmImport"
          >
            导入 {{ importNewCount }} 个空间
          </n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal v-model:show="spaceModal" preset="card" style="width: 620px" :title="spaceEditingId != null ? '编辑空间' : '新建空间'">
      <n-form label-placement="top" :show-feedback="false">
        <div class="space-form-grid">
          <n-form-item label="空间名称">
            <n-input v-model:value="spaceForm.name" placeholder="如：客厅" />
          </n-form-item>
          <n-form-item label="类型">
            <n-select v-model:value="spaceForm.space_type" :options="spaceTypeOptions" />
          </n-form-item>
          <n-form-item label="上级空间">
            <n-select
              v-model:value="spaceForm.parent_space_id"
              :options="parentSpaceOptions"
              clearable
              placeholder="不挂在上级下"
            />
          </n-form-item>
          <n-form-item label="房间类型">
            <n-select
              v-model:value="spaceForm.room_type"
              :options="[
                { label: '普通', value: 'normal' },
                { label: '老人房', value: 'elderly' },
                { label: '儿童房', value: 'child' },
              ]"
            />
          </n-form-item>
          <n-form-item label="隐私等级">
            <n-input v-model:value="spaceForm.privacy_level" placeholder="normal / private" />
          </n-form-item>
          <n-form-item label="用途">
            <n-input v-model:value="spaceForm.usage_type" placeholder="如：卧室 / 书房" />
          </n-form-item>
          <n-form-item label="HA 区域 ID（可选）">
            <n-input v-model:value="spaceForm.ha_area_id" placeholder="与 Home Assistant 区域关联，唯一" />
          </n-form-item>
        </div>
        <div class="form-actions">
          <n-button type="primary" :loading="spaceSaving" @click="saveSpace">
            {{ spaceEditingId != null ? '保存修改' : '创建空间' }}
          </n-button>
        </div>
      </n-form>
    </n-modal>
  </div>
</template>

<style scoped>
.space-form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 0 14px;
}

.spaces-layout {
  display: grid;
  grid-template-columns: 260px minmax(0, 1fr);
  gap: 14px;
  align-items: start;
}

.page-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}

.import-summary {
  margin: 0 0 12px;
  line-height: 1.6;
}

.import-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 6px 0;
  border-bottom: 1px solid rgba(128, 128, 128, 0.14);
  font-size: 13px;
}

.import-row:last-of-type {
  border-bottom: 0;
}

.import-name {
  font-weight: 500;
}

.space-list {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.space-item {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 8px 10px;
  border: 1px solid transparent;
  border-radius: 8px;
  background: transparent;
  color: inherit;
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}

.space-item:hover {
  background: rgba(128, 128, 128, 0.1);
}

.space-item.active {
  border-color: rgba(64, 128, 255, 0.45);
  background: rgba(64, 128, 255, 0.1);
}

.space-item-name {
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.domain-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
  gap: 14px;
}

.domain-empty {
  margin: 0;
  line-height: 1.6;
}

.gap-row {
  padding: 8px 0;
  border-bottom: 1px solid rgba(128, 128, 128, 0.14);
}

.obs-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 12px;
  margin-bottom: 6px;
  font-size: 13px;
}

.obs-item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.gap-row:last-of-type {
  border-bottom: 0;
}

.gap-detail {
  margin-top: 4px;
  font-size: 13px;
}

.candidates {
  margin-top: 10px;
  font-size: 13px;
}

.candidate-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 4px;
  flex-wrap: wrap;
}

.domain-note {
  margin: 10px 0 0;
  line-height: 1.6;
}

.goal-row {
  padding: 8px 0;
  border-bottom: 1px solid rgba(128, 128, 128, 0.14);
  font-size: 13px;
}

.goal-row:last-child {
  border-bottom: 0;
}

@media (max-width: 860px) {
  .spaces-layout {
    grid-template-columns: 1fr;
  }
}
</style>
