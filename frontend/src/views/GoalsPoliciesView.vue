<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { useDialog, useMessage } from 'naive-ui'

import api, { errorMessage } from '../api'

const message = useMessage()
const dialog = useDialog()

const DOMAIN_ORDER = ['temperature', 'air', 'light', 'sound', 'safety', 'entertainment']
const DOMAIN_LABELS = {
  temperature: '温度',
  air: '空气',
  light: '光',
  sound: '声音',
  safety: '安全',
  entertainment: '娱乐',
}
// 与后端 DOMAINS 的指标清单保持一致；指标也可手动输入自定义值。
const DOMAIN_METRICS = {
  temperature: ['temperature', 'humidity'],
  air: ['co2', 'pm25', 'voc', 'humidity'],
  light: ['illuminance'],
  sound: ['noise_level'],
  safety: ['smoke', 'gas', 'water_leak', 'door', 'window'],
  entertainment: ['media_state'],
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
const APPROVAL_LABELS = {
  approved: { label: '已生效', type: 'success' },
  pending: { label: '待确认', type: 'warning' },
  disabled: { label: '已停用', type: 'default' },
}
const SOURCE_LABELS = {
  explicit_user: '你亲自设定',
  inferred_suggestion: '系统推断建议',
}
const POLICY_SOURCE_LABELS = {
  user: '用户主动创建',
  learning: '学习',
  llm: '模型',
}
const POLICY_STATUS_LABELS = {
  active: { label: '生效中', type: 'success' },
  paused: { label: '已暂停', type: 'warning' },
  revoked: { label: '已撤销', type: 'default' },
}

const spaces = ref([])
const spacesLoading = ref(false)
const spacesError = ref('')
const selectedSpaceId = ref(null)

const goals = ref([])
const goalsLoading = ref(false)
const goalsError = ref('')
let goalsSeq = 0

const policies = ref([])
const policiesLoading = ref(false)
const policiesError = ref('')

const goalForm = reactive({
  domain: 'temperature',
  metric: 'temperature',
  target_value: null,
  target_min: null,
  target_max: null,
  deadband: 0,
  priority: 50,
})
const goalSaving = ref(false)

const policyForm = reactive({
  name: '',
  space_ids: [],
  domains: [],
  capability_types: [],
  allowed_actions: [],
  time_windows: [],
  max_frequency_per_day: 0,
})
const policySaving = ref(false)

const domainOptions = DOMAIN_ORDER.map((domain) => ({
  label: DOMAIN_LABELS[domain],
  value: domain,
}))
const policyDomainOptions = DOMAIN_ORDER.map((domain) => ({
  label: DOMAIN_LABELS[domain],
  value: domain,
}))
const metricOptions = computed(() =>
  (DOMAIN_METRICS[goalForm.domain] || []).map((metric) => ({
    label: METRIC_UNITS[metric]
      ? `${METRIC_LABELS[metric] || metric}（${metric}，${METRIC_UNITS[metric]}）`
      : `${METRIC_LABELS[metric] || metric}（${metric}）`,
    value: metric,
  })),
)

// 空间选择器按层级缩进，与空间总览的树序一致。
const spaceOptions = computed(() => {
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
  const options = []
  const visited = new Set()
  const walk = (space, depth) => {
    if (visited.has(space.id)) return
    visited.add(space.id)
    const type = SPACE_TYPE_LABELS[space.space_type] || space.space_type
    options.push({
      label: `${'　'.repeat(depth)}${space.name}（${type}）`,
      value: space.id,
    })
    for (const child of children.get(space.id) || []) walk(child, depth + 1)
  }
  for (const root of roots) walk(root, 0)
  for (const space of spaces.value) {
    if (!visited.has(space.id)) walk(space, 0)
  }
  return options
})

const selectedSpaceName = computed(
  () => spaces.value.find((space) => space.id === selectedSpaceId.value)?.name || '',
)
const spaceNameById = computed(() => new Map(spaces.value.map((space) => [space.id, space.name])))

function fmtNum(value) {
  if (value == null || value === '') return '—'
  const num = Number(value)
  if (Number.isNaN(num)) return String(value)
  return String(Math.round(num * 1000) / 1000)
}

function targetText(goal) {
  const unit = METRIC_UNITS[goal.metric] ? ` ${METRIC_UNITS[goal.metric]}` : ''
  if (goal.target_min != null || goal.target_max != null) {
    const lo = goal.target_min != null ? fmtNum(goal.target_min) : '不限'
    const hi = goal.target_max != null ? fmtNum(goal.target_max) : '不限'
    return `${lo} ~ ${hi}${unit}`
  }
  if (goal.target_value != null) return `${fmtNum(goal.target_value)}${unit}`
  return '未设目标值'
}

function joinOrUnlimited(values, mapLabel) {
  if (!values || !values.length) return '未限定'
  return values.map((value) => (mapLabel ? mapLabel(value) : value)).join('、')
}

async function loadSpaces() {
  spacesLoading.value = true
  spacesError.value = ''
  try {
    const { data } = await api.get('/spaces')
    spaces.value = data.items || []
    if (!spaces.value.some((space) => space.id === selectedSpaceId.value)) {
      selectedSpaceId.value = spaces.value[0]?.id ?? null
    }
    if (selectedSpaceId.value != null) await loadGoals(selectedSpaceId.value)
    else goals.value = []
  } catch (error) {
    spacesError.value = errorMessage(error)
  } finally {
    spacesLoading.value = false
  }
}

async function loadGoals(spaceId) {
  const seq = ++goalsSeq
  goalsLoading.value = true
  goalsError.value = ''
  try {
    const { data } = await api.get(`/spaces/${spaceId}/goals`)
    if (seq !== goalsSeq) return
    goals.value = data.items || []
  } catch (error) {
    if (seq !== goalsSeq) return
    goals.value = []
    goalsError.value = errorMessage(error)
  } finally {
    if (seq === goalsSeq) goalsLoading.value = false
  }
}

async function loadPolicies() {
  policiesLoading.value = true
  policiesError.value = ''
  try {
    const { data } = await api.get('/policies')
    policies.value = data.items || []
  } catch (error) {
    policiesError.value = errorMessage(error)
  } finally {
    policiesLoading.value = false
  }
}

function onSpaceChange(spaceId) {
  selectedSpaceId.value = spaceId
  if (spaceId != null) loadGoals(spaceId)
  else goals.value = []
}

function onDomainChange(domain) {
  goalForm.domain = domain
  // 指标不属于新域时切到该域第一个指标，避免提交错配组合。
  if (!(DOMAIN_METRICS[domain] || []).includes(goalForm.metric)) {
    goalForm.metric = (DOMAIN_METRICS[domain] || [])[0] || ''
  }
}

async function createGoal() {
  if (selectedSpaceId.value == null) {
    message.warning('请先选择空间')
    return
  }
  if (!goalForm.domain || !String(goalForm.metric || '').trim()) {
    message.warning('请选择环境域和指标')
    return
  }
  if (
    goalForm.target_value == null &&
    goalForm.target_min == null &&
    goalForm.target_max == null
  ) {
    message.warning('目标值、目标下限、目标上限至少填写一项')
    return
  }
  if (
    goalForm.target_min != null &&
    goalForm.target_max != null &&
    goalForm.target_min > goalForm.target_max
  ) {
    message.warning('目标下限不能大于目标上限')
    return
  }
  if (goalForm.deadband == null || goalForm.deadband < 0) {
    message.warning('死区不能为负数')
    return
  }
  goalSaving.value = true
  try {
    await api.post(`/spaces/${selectedSpaceId.value}/goals`, {
      domain: goalForm.domain,
      metric: String(goalForm.metric).trim(),
      target_value: goalForm.target_value,
      target_min: goalForm.target_min,
      target_max: goalForm.target_max,
      deadband: goalForm.deadband,
      priority: goalForm.priority ?? 50,
    })
    message.success(`已为「${selectedSpaceName.value}」新建目标`)
    goalForm.target_value = null
    goalForm.target_min = null
    goalForm.target_max = null
    loadGoals(selectedSpaceId.value)
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    goalSaving.value = false
  }
}

function confirmDisableGoal(goal) {
  dialog.warning({
    title: '停用目标',
    content: `停用「${selectedSpaceName.value}」的${DOMAIN_LABELS[goal.domain] || goal.domain}目标（${METRIC_LABELS[goal.metric] || goal.metric} ${targetText(goal)}）后，该目标不再参与环境评估。`,
    positiveText: '停用',
    negativeText: '返回',
    onPositiveClick: async () => {
      try {
        await api.post(`/spaces/${selectedSpaceId.value}/goals/${goal.id}/disable`)
        message.success('目标已停用')
        loadGoals(selectedSpaceId.value)
      } catch (error) {
        message.error(errorMessage(error))
      }
    },
  })
}

async function decideGoal(goal, approve) {
  try {
    await api.post(
      `/spaces/${selectedSpaceId.value}/goals/${goal.id}/${approve ? 'approve' : 'reject'}`,
    )
    message.success(approve ? '目标已确认生效' : '目标已拒绝')
    loadGoals(selectedSpaceId.value)
  } catch (error) {
    message.error(errorMessage(error))
  }
}

async function createPolicy() {
  if (!policyForm.name.trim()) {
    message.warning('请填写策略名称')
    return
  }
  if (!policyForm.domains.length && !policyForm.capability_types.length) {
    message.warning('至少选择环境域或填写能力类型')
    return
  }
  policySaving.value = true
  try {
    await api.post('/policies', {
      name: policyForm.name.trim(),
      space_ids: policyForm.space_ids,
      domains: policyForm.domains,
      capability_types: policyForm.capability_types,
      allowed_actions: policyForm.allowed_actions,
      time_windows: policyForm.time_windows,
      max_frequency_per_day: Number(policyForm.max_frequency_per_day || 0),
    })
    message.success('策略已创建')
    Object.assign(policyForm, {
      name: '',
      space_ids: [],
      domains: [],
      capability_types: [],
      allowed_actions: [],
      time_windows: [],
      max_frequency_per_day: 0,
    })
    loadPolicies()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    policySaving.value = false
  }
}

function confirmPolicyAction(policy, kind) {
  const isPause = kind === 'pause'
  dialog.warning({
    title: isPause ? '暂停策略' : '撤销策略',
    content: isPause
      ? `暂停策略「${policy.name || `#${policy.id}`}」后，它不再授权任何自动动作；之后可由你重新处理。`
      : `撤销策略「${policy.name || `#${policy.id}`}」后，它永久不再授权任何自动动作。如需恢复，只能由你亲自重新创建。`,
    positiveText: isPause ? '暂停' : '撤销',
    negativeText: '返回',
    onPositiveClick: async () => {
      try {
        await api.post(`/policies/${policy.id}/${kind}`)
        message.success(isPause ? '策略已暂停' : '策略已撤销')
        loadPolicies()
      } catch (error) {
        message.error(errorMessage(error))
      }
    },
  })
}

onMounted(() => {
  loadSpaces()
  loadPolicies()
})
</script>

<template>
  <div>
    <h2 class="page-title">目标与策略</h2>
    <p class="page-subtitle">
      目标是你给空间定的显式边界；策略是你亲自授予的自动动作范围。学习只形成偏好，不会越过这两条线。
    </p>

    <n-card size="small" title="环境目标" style="margin-bottom: 14px">
      <n-alert v-if="spacesError" type="error" title="空间列表加载失败">
        <div>{{ spacesError }}</div>
        <n-button size="small" style="margin-top: 8px" :loading="spacesLoading" @click="loadSpaces">
          重试
        </n-button>
      </n-alert>

      <template v-else>
        <n-space align="center" style="margin-bottom: 14px">
          <n-select
            :value="selectedSpaceId"
            :options="spaceOptions"
            :loading="spacesLoading"
            placeholder="选择空间"
            style="width: 280px"
            @update:value="onSpaceChange"
          />
          <n-button
            :loading="goalsLoading"
            :disabled="selectedSpaceId == null"
            @click="loadGoals(selectedSpaceId)"
          >
            刷新
          </n-button>
          <span v-if="selectedSpaceId != null" class="muted">共 {{ goals.length }} 个目标</span>
        </n-space>

        <n-empty
          v-if="!spacesLoading && !spaces.length"
          description="还没有空间，无法设定环境目标。先创建空间，再回来定目标。"
          style="padding: 24px 0"
        />

        <template v-else-if="selectedSpaceId != null">
          <n-alert v-if="goalsError" type="error" title="目标列表加载失败">
            <div>{{ goalsError }}</div>
            <n-button
              size="small"
              style="margin-top: 8px"
              :loading="goalsLoading"
              @click="loadGoals(selectedSpaceId)"
            >
              重试
            </n-button>
          </n-alert>

          <n-spin v-else :show="goalsLoading">
            <n-empty
              v-if="!goals.length"
              :description="`「${selectedSpaceName}」还没有环境目标。没有目标时，对应域只显示「未配置」，系统不会自行设定。`"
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
                <n-space :size="6">
                  <template v-if="goal.approval_status === 'pending'">
                    <n-button size="tiny" type="primary" @click="decideGoal(goal, true)">
                      确认生效
                    </n-button>
                    <n-button size="tiny" type="error" ghost @click="decideGoal(goal, false)">
                      拒绝
                    </n-button>
                  </template>
                  <n-button
                    v-else-if="goal.approval_status !== 'disabled'"
                    size="tiny"
                    type="error"
                    ghost
                    @click="confirmDisableGoal(goal)"
                  >
                    停用
                  </n-button>
                </n-space>
              </div>
            </div>
          </n-spin>

          <h4 class="section-title">新建目标</h4>
          <p class="muted form-hint">
            为「{{ selectedSpaceName }}」设定。目标值与上下限可只填其一：填上下限表示区间目标；
            死区内不反复调节，优先级数字越大越先考虑。
          </p>
          <n-form label-placement="top" :show-feedback="false">
            <div class="form-grid">
              <n-form-item label="环境域">
                <n-select
                  :value="goalForm.domain"
                  :options="domainOptions"
                  @update:value="onDomainChange"
                />
              </n-form-item>
              <n-form-item label="指标">
                <n-select
                  v-model:value="goalForm.metric"
                  :options="metricOptions"
                  filterable
                  tag
                  placeholder="选择或输入指标"
                />
              </n-form-item>
              <n-form-item label="目标值">
                <n-input-number
                  v-model:value="goalForm.target_value"
                  clearable
                  placeholder="可空"
                  style="width: 100%"
                />
              </n-form-item>
              <n-form-item label="目标下限">
                <n-input-number
                  v-model:value="goalForm.target_min"
                  clearable
                  placeholder="可空"
                  style="width: 100%"
                />
              </n-form-item>
              <n-form-item label="目标上限">
                <n-input-number
                  v-model:value="goalForm.target_max"
                  clearable
                  placeholder="可空"
                  style="width: 100%"
                />
              </n-form-item>
              <n-form-item label="死区">
                <n-input-number
                  v-model:value="goalForm.deadband"
                  :min="0"
                  style="width: 100%"
                />
              </n-form-item>
              <n-form-item label="优先级（越大越优先）">
                <n-input-number
                  v-model:value="goalForm.priority"
                  :min="0"
                  :max="100"
                  :precision="0"
                  style="width: 100%"
                />
              </n-form-item>
            </div>
            <div class="form-actions">
              <n-button type="primary" :loading="goalSaving" @click="createGoal">
                新建目标
              </n-button>
            </div>
          </n-form>
        </template>
      </template>
    </n-card>

    <n-card size="small" title="策略">
      <template #header-extra>
        <n-button size="tiny" :loading="policiesLoading" @click="loadPolicies">刷新</n-button>
      </template>

      <n-alert type="info" :bordered="false" style="margin-bottom: 14px">
        策略只能由你亲自创建，学习不会自动生成或扩大策略。
        暂停与撤销都会立即收回它授权的自动动作范围；未接入执行链的策略不会自动执行设备动作。
      </n-alert>

      <h4 class="section-title">新建策略</h4>
      <p class="muted form-hint">
        留空的字段表示不限定。策略必须由你主动创建，可随时暂停或撤销。
      </p>
      <n-form label-placement="top" :show-feedback="false" style="margin-bottom: 18px">
        <div class="form-grid">
          <n-form-item label="策略名称">
            <n-input v-model:value="policyForm.name" placeholder="如：晚间温度调节" />
          </n-form-item>
          <n-form-item label="每日上限（0=不限）">
            <n-input-number v-model:value="policyForm.max_frequency_per_day" :min="0" :precision="0" style="width: 100%" />
          </n-form-item>
        </div>
        <div class="form-grid">
          <n-form-item label="适用空间（不选=全部）">
            <n-select
              v-model:value="policyForm.space_ids"
              :options="spaceOptions"
              multiple
              placeholder="全部空间"
            />
          </n-form-item>
          <n-form-item label="环境域（不选=全部）">
            <n-select
              v-model:value="policyForm.domains"
              :options="policyDomainOptions"
              multiple
              placeholder="全部环境域"
            />
          </n-form-item>
        </div>
        <n-form-item label="能力类型（如 temperature.set_target，可留空）">
          <n-dynamic-tags v-model:value="policyForm.capability_types" />
        </n-form-item>
        <n-form-item label="允许动作（如 set_temperature，可留空）">
          <n-dynamic-tags v-model:value="policyForm.allowed_actions" />
        </n-form-item>
        <n-form-item label="时段（HH:MM-HH:MM，如 18:00-23:00，可留空）">
          <n-dynamic-tags v-model:value="policyForm.time_windows" />
        </n-form-item>
        <div class="form-actions">
          <n-button type="primary" :loading="policySaving" @click="createPolicy">
            新建策略
          </n-button>
        </div>
      </n-form>

      <n-alert v-if="policiesError" type="error" title="策略列表加载失败">
        <div>{{ policiesError }}</div>
        <n-button size="small" style="margin-top: 8px" :loading="policiesLoading" @click="loadPolicies">
          重试
        </n-button>
      </n-alert>

      <n-spin v-else :show="policiesLoading">
        <n-empty
          v-if="!policies.length"
          description="还没有策略。没有策略时，自动动作一律先经你确认，不会自行执行。"
          style="padding: 24px 0"
        />
        <div v-else>
          <div v-for="policy in policies" :key="policy.id" class="policy-row">
            <div class="policy-main">
              <n-space align="center" :size="8" wrap>
                <strong>{{ policy.name || `策略 #${policy.id}` }}</strong>
                <n-tag
                  size="small"
                  :type="(POLICY_STATUS_LABELS[policy.status] || {}).type || 'default'"
                >
                  {{ (POLICY_STATUS_LABELS[policy.status] || {}).label || policy.status }}
                </n-tag>
                <span class="muted">来源 {{ POLICY_SOURCE_LABELS[policy.source] || policy.source || '—' }}</span>
              </n-space>
              <n-descriptions
                label-placement="left"
                :column="2"
                size="small"
                style="margin-top: 8px"
              >
                <n-descriptions-item label="适用空间">
                  {{
                    joinOrUnlimited(policy.space_ids, (id) => spaceNameById.get(id) || `#${id}`)
                  }}
                </n-descriptions-item>
                <n-descriptions-item label="环境域">
                  {{ joinOrUnlimited(policy.domains, (domain) => DOMAIN_LABELS[domain] || domain) }}
                </n-descriptions-item>
                <n-descriptions-item label="能力类型">
                  {{ joinOrUnlimited(policy.capability_types) }}
                </n-descriptions-item>
                <n-descriptions-item label="允许动作">
                  {{ joinOrUnlimited(policy.allowed_actions) }}
                </n-descriptions-item>
                <n-descriptions-item label="时段">
                  {{ joinOrUnlimited(policy.time_windows) }}
                </n-descriptions-item>
                <n-descriptions-item label="每日上限">
                  {{ policy.max_frequency_per_day ? `${policy.max_frequency_per_day} 次` : '未限定' }}
                </n-descriptions-item>
              </n-descriptions>
            </div>
            <n-space v-if="policy.status !== 'revoked'" :size="6" class="policy-actions">
              <n-button
                v-if="policy.status === 'active'"
                size="tiny"
                @click="confirmPolicyAction(policy, 'pause')"
              >
                暂停
              </n-button>
              <n-button size="tiny" type="error" ghost @click="confirmPolicyAction(policy, 'revoke')">
                撤销
              </n-button>
            </n-space>
          </div>
        </div>
      </n-spin>
    </n-card>
  </div>
</template>

<style scoped>
.goal-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 0;
  border-bottom: 1px solid rgba(128, 128, 128, 0.14);
  font-size: 13px;
}

.goal-row:last-child {
  border-bottom: 0;
}

.form-hint {
  margin: 0 0 12px;
  line-height: 1.6;
}

.policy-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  padding: 12px 0;
  border-bottom: 1px solid rgba(128, 128, 128, 0.14);
  font-size: 13px;
}

.policy-row:last-child {
  border-bottom: 0;
  padding-bottom: 0;
}

.policy-main {
  flex: 1;
  min-width: 0;
}

.policy-actions {
  flex: none;
  padding-top: 2px;
}
</style>
