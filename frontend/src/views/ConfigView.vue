<script setup>
import { computed, h, onMounted, reactive, ref } from 'vue'
import { NButton, NSelect, NSpace, NSwitch, NTag, NDynamicTags, useDialog, useMessage } from 'naive-ui'

import api, { errorMessage } from '../api'
import { formatTime as formatTimeUtil } from '../utils'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const message = useMessage()
const dialog = useDialog()
const isAdmin = computed(() => auth.isAdmin)

const tab = ref('ha')
const saving = ref(false)
const savingKey = ref('')
function savingFor(key) {
  return saving.value && savingKey.value === key
}

const ha = reactive({ base_url: '', token: '', test: true, connected: false, token_set: false })
const llm = reactive({
  provider: 'deepseek',
  model_name: '',
  api_base: '',
  api_key: '',
  temperature: 0.1,
  timeout: 60,
  max_tokens: 1024,
  fallback_provider: null,
  fallback_model: '',
  fallback_api_base: '',
  fallback_api_key: '',
  online_model_enabled: false,
  allow_overseas_habit_summary: false,
})
const providers = ref({})

const globalForm = reactive({
  active_reasoning_enabled: true,
  proposal_timeout_seconds: 900,
  proposal_dedupe_seconds: 600,
  feedback_cooldown_seconds: 3600,
  feedback_reject_threshold: 2,
  notify_min_interval_seconds: 300,
  llm_rate_limit_per_minute: 30,
  debounce_seconds: '{}',
  storm_limit: '{}',
  retention: '{}',
  fast_path_enabled: true,
  fast_path_state_max_age_seconds: 60,
  fast_path_session_entity_ttl_seconds: 120,
  fast_path_max_candidates: 3,
  fast_path_member_rate_limit_per_minute: 30,
  voice_enabled: true,
  voice_max_group_actions: 50,
  voice_default_steps: '{}',
  voice_terminal_floor_id: null,
  voice_terminal_area_id: null,
  care_shadow_validation: true,
  care_auto_escalation_enabled: false,
  care_independent_channel_configured: false,
})

const fpRules = ref([])
const fpAliases = ref([])
const fpStats = ref(null)
const fpTestText = ref('关客厅灯')
const fpTestResult = ref(null)
const fpTesting = ref(false)
const ruleModal = ref(false)
const aliasModal = ref(false)
const versionModal = ref(false)
const versionRule = ref(null)
const versionItems = ref([])
const versionLoading = ref(false)
const versionDiff = ref(null)
const rollbacking = ref(false)
const ruleForm = reactive({
  id: null,
  name: '',
  priority: 100,
  enabled: true,
  phrasesText: '',
  actionsText: '',
  reply_template: '',
})
const aliasForm = reactive({
  id: null,
  entity_id: '',
  alias: '',
  display_name: '',
  area_id: '',
  can_control: true,
})

// 自动策略（auto_policy）：后端保存签名并回传 domain/service/entity_id/data 展示字段。
const autoPolicies = ref([])
const autoPolicyLoading = ref(false)
const autoPolicyModal = ref(false)
const autoPolicyForm = reactive({
  event_type: 'state_changed',
  domain: '',
  service: '',
  entity_id: '',
  dataText: '',
  enabled: true,
})

const LEXICON_LABELS = {
  floorName: '楼层名称',
  areaName: '区域名称',
  deviceName: '设备名称',
  sceneName: '场景名称',
  function: '功能名称',
  enum: '枚举值',
  value: '属性数值',
  max: '最大值',
  min: '最小值',
  increase: '相对调高',
  decrease: '相对调低',
  query: '查询',
  little: '一点',
  unit: '单位',
  deviceType: '设备类型',
  negation: '否定与撤销',
  time: '时间限定',
  feeling: '感受词',
}

const voiceLexicons = ref([])
const voiceEntries = ref([])
const voiceTotal = ref(0)
const voicePage = ref(1)
const voicePageSize = 20
const voiceFilters = reactive({ lexicon: null, keyword: '', enabled: null })
const voiceEntriesLoading = ref(false)
const voiceTestText = ref('客厅灯亮度调到50%')
const voiceTestResult = ref(null)
const voiceTesting = ref(false)
const voiceImporting = ref(false)
const voiceImportResult = ref(null)
const voiceProfiles = ref([])
const voiceEntryModal = ref(false)
const voiceEntryForm = reactive({
  id: null, // 编辑时为组内第一个词的 id（仅用于判定系统/自定义与锁定词库）
  entryIds: [],
  lexicon: 'value',
  entryType: 2,
  term: '',
  origTerm: '', // 编辑时的原词条名，改名时作为组定位键
  alias: '',
  aliases: [], // 编辑时整组别名，保存时整体替换
  canonical: '',
  functionsText: '',
  unit: '',
  numericValue: null,
})
const voiceProfileModal = ref(false)
const voiceProfileForm = reactive({
  editing: false,
  entity_id: '',
  device_type: '',
  functionsText: '{}',
  stepsText: '{}',
  rangesText: '{}',
  enabled: true,
})
const voiceDirectory = ref({ floors: [], areas: [], entities: [] })
const voiceGroupLists = ref([])
const voiceGroupModal = ref(false)
const voiceGroupForm = reactive({
  id: null,
  name: '',
  device_type: null,
  floor_id: null,
  area_id: null,
  entity_ids: [],
  enabled: true,
})

// ---------- 常识库（RAG） ----------
// 非结构化自然语言家庭规则的向量常识库：embedding 由 llm.embedding 配置提供，
// 存储为 SQLite 内嵌向量，主动流与对话慢路径按语义召回。
const embeddingForm = reactive({
  enabled: false,
  provider: 'minimax',
  model: '',
  api_base: '',
  api_key: '',
  top_k: 3,
  min_score: 0.35,
  timeout: 10,
})
const embeddingProviders = ref({})
const embeddingTesting = ref(false)
const embeddingShared = ref(false)

const ragStatus = ref(null)
const ragEntries = ref([])
const ragTotal = ref(0)
const ragPage = ref(1)
const ragPageSize = 20
const ragKeyword = ref('')
const ragEnabledFilter = ref(null)
const ragLoading = ref(false)
const ragTestText = ref('')
const ragTestResult = ref(null)
const ragTesting = ref(false)
const ragModal = ref(false)
const ragSaving = ref(false)
const ragForm = reactive({
  id: null,
  title: '',
  content: '',
  tags: '',
  member_id: null,
  enabled: true,
})

// 常识库自动积累：对话 + 执行反馈双闭环 → 每日聚合人审提案 → 确认后才入库
const accumulationForm = reactive({
  enabled: false,
  daily_time: '20:00',
  chat_min_confidence: 0.85,
  feedback_accumulate_threshold: 3,
  proposal_cap: 10,
  expire_hours: 24,
  confirm_member_id: null,
})

// 与后端 capabilities.DEVICE_TYPE_LABELS 对齐
const VOICE_DEVICE_TYPES = {
  light: '灯光',
  AC: '空调',
  floorHeating: '地暖',
  freshAir: '新风',
  coverCurtain: '窗帘',
  coverWindow: '窗户',
  speaker: '音箱',
  fan: '风扇',
  tv: '电视',
  humidifier: '加湿器',
  dehumidifier: '除湿机',
  airPurifier: '空气净化器',
  lock: '智能锁',
  switch: '开关',
  vacuum: '扫地机器人',
  categoryCleaning: '清洁类',
  categoryCooking: '厨电类',
  categoryFurniture: '家私类',
  categoryBedding: '寝具类',
  environmentSensor: '环境传感',
  securitySensor: '安防传感',
  fireSensor: '消防传感',
}

const whitelistText = ref('')
const members = ref([])
const memberModal = ref(false)
const memberForm = reactive({
  id: null,
  username: '',
  password: '',
  display_name: '',
  role: 'member',
  notify_service: '',
  enabled: true,
})

// 成员设备权限：普通成员默认什么都看不到，必须在这里显式授权
const permissionModal = ref(false)
const permissionMember = ref(null)
const permissionRows = ref([])
const permissionSaving = ref(false)
const permissionEntityOptions = computed(() =>
  voiceDirectory.value.entities.map((item) => ({
    label: `${item.name}（${item.entity_id}）`,
    value: item.entity_id,
  })),
)

const PROVIDER_GROUPS = [
  ['domestic', '国内'],
  ['overseas', '国外'],
  ['aggregator', '聚合 / 供应商'],
  ['local', '本地'],
  ['custom', '自定义'],
]
const PRIVACY_BADGES = {
  local: { text: '本地不出家', type: 'success' },
  online_cn: { text: '国内云', type: 'info' },
  online_overseas: { text: '数据出境', type: 'warning' },
}
function groupedProviderOptions(source) {
  return PROVIDER_GROUPS.map(([group, label]) => ({
    type: 'group',
    label,
    key: group,
    children: Object.entries(source || {})
      .filter(([, meta]) => (meta.group || 'custom') === group)
      .map(([value, meta]) => ({
        label: `${meta.label || value} · ${PRIVACY_BADGES[meta.privacy]?.text || ''}`,
        value,
      })),
  })).filter((group) => group.children.length)
}
const providerOptions = computed(() => groupedProviderOptions(providers.value))
function providerPrivacy(provider, baseUrl) {
  const meta = providers.value[provider]
  if (!meta) return null
  const host = (() => { try { return new URL(baseUrl || meta.default_base_url || '').hostname } catch { return '' } })()
  if (host === 'localhost' || host.endsWith('.local') || host.endsWith('.lan')
      || /^127\./.test(host) || /^192\.168\./.test(host) || /^10\./.test(host)) return 'local'
  if (provider === 'minimax' && host.endsWith('.minimax.cn')) return 'online_cn'
  if (provider === 'custom') return host ? 'online_overseas' : 'local'
  return meta.privacy || 'online_overseas'
}
const primaryPrivacy = computed(() => providerPrivacy(llm.provider, llm.api_base))
const fallbackPrivacy = computed(() =>
  llm.fallback_provider ? providerPrivacy(llm.fallback_provider, llm.fallback_api_base) : null)
const llmIsOnline = computed(() =>
  primaryPrivacy.value !== 'local' || (fallbackPrivacy.value && fallbackPrivacy.value !== 'local'))
const llmOverseas = computed(() =>
  primaryPrivacy.value === 'online_overseas' || fallbackPrivacy.value === 'online_overseas')
const primaryModelOptions = computed(() =>
  (providers.value[llm.provider]?.models || []).map((m) => ({ label: m, value: m })))
const fallbackModelOptions = computed(() =>
  (providers.value[llm.fallback_provider]?.models || []).map((m) => ({ label: m, value: m })))

// ---------- 消息渠道 ----------
// 多飞书实例：每行一个自建应用，实例名跟随行保存（feishu / feishu_2 …），
// 渠道绑定和推送都按实例名路由，增删应用不会让已绑定的账号错位
const feishuInstances = ref([])
const qqInstances = ref([])
const wecomInstances = ref([])
const weixinClawInstances = ref([])
const weixinVerifyCodes = reactive({})
const channelStatus = ref(null)
const channelIdentities = ref([])
const identityModal = ref(false)
const identityForm = reactive({
  id: null,
  channel: 'feishu',
  external_id: '',
  member_id: null,
  display_name: '',
  chat_id: '',
  enabled: true,
})

const feishuRuntime = computed(() => {
  const list = channelStatus.value?.channels || []
  return (name) => list.find((item) => item.name === name) || null
})
// 绑定弹窗的渠道下拉：列出全部已配置渠道实例（后端只放行这些名字）
const feishuChannelOptions = computed(() =>
  ['feishu', 'qq', 'wecom', 'weixin_claw'].flatMap((kind) =>
    (channelStatus.value?.[kind]?.instances || []).map((item) => ({
      label: `${item.remark || item.name}（${kind}）`,
      value: item.name,
    })),
  ),
)
const dispatcherStats = computed(() => channelStatus.value?.dispatcher || null)
// 语音识别：渠道页顶部卡片，密钥回显只给「已保存」标记
const asrForm = reactive({
  enabled: false,
  api_base: '',
  api_key: '',
  api_key_set: false,
  model: 'FunAudioLLM/SenseVoiceSmall',
  language: 'zh',
})
const asrRuntime = computed(() => channelStatus.value?.asr || null)
const asrRuntimeHint = computed(() => {
  const errors = Object.values(asrRuntime.value?.instances || {})
    .map((item) => item.error)
    .filter(Boolean)
  if (errors.length) return `注意：${errors[0]}`
  const stats = Object.values(asrRuntime.value?.instances || {})
  if (stats.some((item) => item.transcribed > 0)) return '语音识别工作正常。'
  return ''
})
// 未绑定账号的最近来信，管理员点一下就能绑定，不用去开发者后台翻 open_id
const pendingAccounts = computed(() => channelStatus.value?.pending || [])
// 「渠道账号 ID」下拉的候选：待绑定账号 + 已绑定账号，省得管理员手抄 open_id
const accountOptions = computed(() => {
  const options = pendingAccounts.value.map((item) => ({
    label: `${item.display_name || '未命名账号'}（${item.external_id}）· 待绑定`,
    value: item.external_id,
  }))
  for (const item of channelIdentities.value) {
    if (pendingAccounts.value.some((p) => p.external_id === item.external_id)) continue
    options.push({
      label: `${item.member_name || item.display_name || '已绑定'}（${item.external_id}）· 已绑定`,
      value: item.external_id,
    })
  }
  return options
})
const memberOptions = computed(() =>
  members.value.map((item) => ({
    label: item.display_name || item.username,
    value: item.id,
  })),
)

async function loadHa() {
  const { data } = await api.get('/config/ha')
  ha.base_url = data.base_url
  ha.connected = data.connected
  ha.token_set = data.token_set
  ha.token = ''
}

async function loadLlm() {
  const [configResponse, providerResponse] = await Promise.all([
    api.get('/config/llm'),
    api.get('/config/llm/providers'),
  ])
  providers.value = providerResponse.data.providers || {}
  const primary = configResponse.data.primary || {}
  Object.assign(llm, {
    provider: primary.provider || 'deepseek',
    model_name: primary.model_name || '',
    api_base: primary.api_base || '',
    api_key: primary.api_key === '***' ? '' : primary.api_key || '',
    temperature: primary.temperature ?? 0.1,
    timeout: primary.timeout ?? 60,
    max_tokens: primary.max_tokens ?? 1024,
    fallback_provider: configResponse.data.fallback?.provider || null,
    fallback_model: configResponse.data.fallback?.model_name || '',
    fallback_api_base: configResponse.data.fallback?.api_base || '',
    fallback_api_key:
      configResponse.data.fallback?.api_key === '***'
        ? ''
        : configResponse.data.fallback?.api_key || '',
    allow_overseas_habit_summary: Boolean(
      configResponse.data.allow_overseas_habit_summary),
  })
  // 已保存的在线配置视为已显式开启；切换到在线 provider 时需重新勾选确认
  llm.online_model_enabled = llmIsOnline.value
}

async function loadGlobal() {
  const { data } = await api.get('/config/global')
  const fastPath = data.fast_path || {}
  Object.assign(globalForm, {
    active_reasoning_enabled: Boolean(data.active_reasoning_enabled),
    proposal_timeout_seconds: data.proposal_timeout_seconds,
    proposal_dedupe_seconds: data.proposal_dedupe_seconds,
    feedback_cooldown_seconds: data.feedback_cooldown_seconds,
    feedback_reject_threshold: data.feedback_reject_threshold,
    notify_min_interval_seconds: data.notify_min_interval_seconds,
    llm_rate_limit_per_minute: data.llm_rate_limit_per_minute,
    debounce_seconds: JSON.stringify(data.debounce_seconds || {}, null, 2),
    storm_limit: JSON.stringify(data.storm_limit || {}, null, 2),
    retention: JSON.stringify(data.retention || {}, null, 2),
    fast_path_enabled: Boolean(fastPath.enabled),
    fast_path_state_max_age_seconds: fastPath.state_max_age_seconds ?? 60,
    fast_path_session_entity_ttl_seconds: fastPath.session_entity_ttl_seconds ?? 120,
    fast_path_max_candidates: fastPath.max_candidates ?? 3,
    fast_path_member_rate_limit_per_minute: fastPath.member_rate_limit_per_minute ?? 30,
    voice_enabled: Boolean(fastPath.voice_enabled ?? true),
    voice_max_group_actions: fastPath.voice_max_group_actions ?? 50,
    voice_default_steps: JSON.stringify(fastPath.voice_default_steps || {}, null, 2),
    voice_terminal_floor_id: fastPath.voice_terminal_floor_id || null,
    voice_terminal_area_id: fastPath.voice_terminal_area_id || null,
    care_shadow_validation: Boolean(data.care?.shadow_validation ?? true),
    care_auto_escalation_enabled: Boolean(data.care?.auto_escalation_enabled),
    care_independent_channel_configured: Boolean(data.care?.independent_channel_configured),
  })
}

async function loadFastPath() {
  const [rules, aliases, stats] = await Promise.all([
    api.get('/fastpath/rules'),
    api.get('/fastpath/aliases'),
    api.get('/stats/fastpath'),
  ])
  fpRules.value = rules.data.items || []
  fpAliases.value = aliases.data.items || []
  fpStats.value = stats.data
}

async function loadVoiceLexicons() {
  const { data } = await api.get('/fastpath/voice/lexicons')
  voiceLexicons.value = data.items || []
}

async function loadVoiceEntries() {
  voiceEntriesLoading.value = true
  try {
    const params = { page: voicePage.value, page_size: voicePageSize }
    if (voiceFilters.lexicon) params.lexicon = voiceFilters.lexicon
    if (voiceFilters.keyword.trim()) params.keyword = voiceFilters.keyword.trim()
    if (voiceFilters.enabled !== null) params.enabled = voiceFilters.enabled
    const { data } = await api.get('/fastpath/voice/entries', { params })
    voiceEntries.value = data.items || []
    voiceTotal.value = data.total || 0
  } finally {
    voiceEntriesLoading.value = false
  }
}

async function loadVoiceProfiles() {
  const { data } = await api.get('/fastpath/voice/profiles')
  voiceProfiles.value = data.items || []
}

async function loadVoiceDirectory() {
  const { data } = await api.get('/fastpath/voice/directory')
  voiceDirectory.value = {
    floors: data.floors || [],
    areas: data.areas || [],
    entities: data.entities || [],
  }
}

async function loadVoiceGroupLists() {
  const { data } = await api.get('/fastpath/voice/group-lists')
  voiceGroupLists.value = data.items || []
}

function areaOptionsFor(floorId) {
  return voiceDirectory.value.areas
    .filter((item) => !floorId || item.floor_id === floorId)
    .map((item) => ({ label: item.name, value: item.id }))
}

function onTerminalFloorChange() {
  const area = voiceDirectory.value.areas.find(
    (item) => item.id === globalForm.voice_terminal_area_id,
  )
  if (area && globalForm.voice_terminal_floor_id && area.floor_id !== globalForm.voice_terminal_floor_id) {
    globalForm.voice_terminal_area_id = null
  }
}

function openVoiceGroup(row = null) {
  Object.assign(voiceGroupForm, {
    id: row?.id || null,
    name: row?.name || '',
    device_type: row?.device_type || null,
    floor_id: row?.floor_id || null,
    area_id: row?.area_id || null,
    entity_ids: row?.entity_ids || [],
    enabled: row?.enabled ?? true,
  })
  voiceGroupModal.value = true
}

function onGroupFloorChange() {
  const area = voiceDirectory.value.areas.find(
    (item) => item.id === voiceGroupForm.area_id,
  )
  if (area && voiceGroupForm.floor_id && area.floor_id !== voiceGroupForm.floor_id) {
    voiceGroupForm.area_id = null
  }
}

function onGroupTypeChange() {
  const allowed = new Set(
    voiceDirectory.value.entities
      .filter((item) => item.device_type === voiceGroupForm.device_type)
      .map((item) => item.entity_id),
  )
  voiceGroupForm.entity_ids = (voiceGroupForm.entity_ids || []).filter((id) => allowed.has(id))
}

async function saveVoiceGroup() {
  if (!voiceGroupForm.device_type) {
    message.warning('请先选择设备类型')
    return
  }
  const payload = {
    name: voiceGroupForm.name.trim(),
    device_type: voiceGroupForm.device_type,
    floor_id: voiceGroupForm.floor_id || '',
    area_id: voiceGroupForm.area_id || '',
    entity_ids: [...(voiceGroupForm.entity_ids || [])],
    enabled: voiceGroupForm.enabled,
  }
  try {
    if (voiceGroupForm.id) {
      await api.put(`/fastpath/voice/group-lists/${voiceGroupForm.id}`, payload)
    } else {
      await api.post('/fastpath/voice/group-lists', payload)
    }
    voiceGroupModal.value = false
    message.success('群控设备列表已保存，语音已重载')
    await loadVoiceGroupLists()
  } catch (error) {
    message.error(errorMessage(error))
  }
}

function removeVoiceGroup(row) {
  dialog.warning({
    title: '删除群控设备列表',
    content: `确认删除「${row.name || row.device_type}」？`,
    positiveText: '删除',
    negativeText: '取消',
    onPositiveClick: async () => {
      try {
        await api.delete(`/fastpath/voice/group-lists/${row.id}`)
        message.success('已删除，语音已重载')
        await loadVoiceGroupLists()
      } catch (error) {
        message.error(errorMessage(error))
      }
    },
  })
}

async function loadVoice() {
  const results = await Promise.allSettled([
    loadVoiceLexicons(),
    loadVoiceEntries(),
    loadVoiceProfiles(),
    loadVoiceDirectory(),
    loadVoiceGroupLists(),
    loadFastPath(),
  ])
  for (const result of results) {
    if (result.status === 'rejected') message.error(errorMessage(result.reason))
  }
}

function searchVoiceEntries() {
  voicePage.value = 1
  loadVoiceEntries().catch((error) => message.error(errorMessage(error)))
}

function onVoicePageChange(page) {
  voicePage.value = page
  loadVoiceEntries().catch((error) => message.error(errorMessage(error)))
}

async function testVoice() {
  if (!voiceTestText.value.trim()) return
  voiceTesting.value = true
  try {
    const { data } = await api.post('/fastpath/voice/test', {
      text: voiceTestText.value.trim(),
    })
    voiceTestResult.value = data
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    voiceTesting.value = false
  }
}

function openVoiceEntry(row = null) {
  const aliases =
    row?.aliases && row.aliases.length ? row.aliases : row?.alias ? [row.alias] : []
  Object.assign(voiceEntryForm, {
    id: row?.id || row?.entry_ids?.[0] || null,
    entryIds: row?.entry_ids || [],
    lexicon: row?.lexicon || 'value',
    entryType: row?.entry_type ?? 2,
    term: row?.term || '',
    origTerm: row?.term || '',
    alias: '',
    aliases,
    canonical: row?.canonical || '',
    functionsText: (row?.functions || []).join(', '),
    unit: row?.unit || '',
    numericValue: row?.numeric_value ?? null,
  })
  voiceEntryModal.value = true
}

function parseFunctions(text) {
  return text
    .split(/[,，、\s]+/)
    .map((item) => item.trim())
    .filter(Boolean)
}

function parseAliases(text) {
  const seen = new Set()
  const out = []
  for (const item of text.split(/[,，、\s]+/)) {
    const alias = item.trim()
    if (alias && !seen.has(alias)) {
      seen.add(alias)
      out.push(alias)
    }
  }
  return out
}

async function saveVoiceEntry() {
  const term = voiceEntryForm.term.trim()
  const mergedAliases = parseAliases(voiceEntryForm.aliases.join(','))
  if (!mergedAliases.length) {
    message.error('请至少填写一个别名')
    return
  }
  // 未填词条名时用第一条别名兜底，与后端 create 语义一致
  const actingTerm = term || mergedAliases[0]
  const payload = {
    lexicon: voiceEntryForm.lexicon,
    term: actingTerm,
    aliases: mergedAliases,
    canonical: voiceEntryForm.canonical.trim(),
    functions: parseFunctions(voiceEntryForm.functionsText),
    unit: voiceEntryForm.unit.trim(),
    numeric_value: voiceEntryForm.numericValue,
  }
  try {
    if (voiceEntryForm.id) {
      // 整组编辑：以原词条定位，整体替换别名集合；仅当显式改名时发送 new_term
      const body = {
        lexicon: voiceEntryForm.lexicon,
        term: voiceEntryForm.origTerm,
        aliases: mergedAliases,
        canonical: payload.canonical,
        functions: payload.functions,
        unit: payload.unit,
        numeric_value: payload.numeric_value,
      }
      if (term && term !== voiceEntryForm.origTerm) {
        body.new_term = actingTerm
      }
      await api.put(`/fastpath/voice/entries/group`, body)
    } else {
      await api.post('/fastpath/voice/entries', {
        ...payload,
        lexicon: voiceEntryForm.lexicon,
      })
    }
    voiceEntryModal.value = false
    message.success('词条已保存，词库已重载')
    voicePage.value = 1
    await loadVoice()
  } catch (error) {
    message.error(errorMessage(error))
  }
}

async function toggleVoiceEntry(row, enabled) {
  try {
    await api.put(`/fastpath/voice/entries/group`, {
      lexicon: row.lexicon,
      term: row.term,
      enabled,
    })
    row.enabled = enabled
    await Promise.allSettled([loadVoiceLexicons(), loadFastPath()])
  } catch (error) {
    row.enabled = !enabled
    message.error(errorMessage(error))
  }
}

function removeVoiceEntry(row) {
  const aliases = row.aliases && row.aliases.length ? row.aliases : [row.alias]
  dialog.warning({
    title: '删除自定义词条',
    content: `确认删除整组「${row.term}」及其 ${aliases.length} 个别名？`,
    positiveText: '删除',
    negativeText: '取消',
    onPositiveClick: async () => {
      try {
        await api.delete(`/fastpath/voice/entries/group`, {
          data: { lexicon: row.lexicon, term: row.term },
        })
        message.success('已删除，词库已重载')
        await loadVoice()
      } catch (error) {
        message.error(errorMessage(error))
      }
    },
  })
}

async function importVoice({ file, onFinish, onError }) {
  voiceImporting.value = true
  voiceImportResult.value = null
  try {
    const form = new FormData()
    form.append('file', file.file)
    const { data } = await api.post('/fastpath/voice/import', form, {
      headers: { 'Content-Type': 'multipart/form-data' },
    })
    voiceImportResult.value = data
    if (data.imported) {
      message.success(`已导入 ${data.entries ?? 0} 条词条`)
    } else {
      message.warning(data.error || data.message || '文件已导入过，未产生变更')
    }
    voicePage.value = 1
    await loadVoice()
    onFinish()
  } catch (error) {
    message.error(errorMessage(error))
    onError()
  } finally {
    voiceImporting.value = false
  }
}

async function reloadVoice() {
  try {
    await api.post('/fastpath/voice/reload')
    message.success('语音词库已重载')
    await loadVoice()
  } catch (error) {
    message.error(errorMessage(error))
  }
}

function openVoiceProfile(row = null) {
  Object.assign(voiceProfileForm, {
    editing: Boolean(row),
    entity_id: row?.entity_id || '',
    device_type: row?.device_type || '',
    functionsText: JSON.stringify(row?.functions || {}, null, 2),
    stepsText: JSON.stringify(row?.steps || {}, null, 2),
    rangesText: JSON.stringify(row?.ranges || {}, null, 2),
    enabled: row?.enabled ?? true,
  })
  voiceProfileModal.value = true
}

async function saveVoiceProfile() {
  let functions
  let steps
  let ranges
  try {
    functions = JSON.parse(voiceProfileForm.functionsText || '{}')
    steps = JSON.parse(voiceProfileForm.stepsText || '{}')
    ranges = JSON.parse(voiceProfileForm.rangesText || '{}')
  } catch {
    message.error('覆盖项必须是合法 JSON 对象')
    return
  }
  const entityId = voiceProfileForm.entity_id.trim()
  if (!entityId) {
    message.error('实体 ID 不能为空')
    return
  }
  try {
    await api.put(`/fastpath/voice/profiles/${encodeURIComponent(entityId)}`, {
      device_type: voiceProfileForm.device_type.trim(),
      functions,
      steps,
      ranges,
      enabled: voiceProfileForm.enabled,
    })
    voiceProfileModal.value = false
    message.success('设备能力覆盖已保存')
    await loadVoiceProfiles()
  } catch (error) {
    message.error(errorMessage(error))
  }
}

function removeVoiceProfile(row) {
  dialog.warning({
    title: '删除设备能力覆盖',
    content: `确认删除「${row.entity_id}」的覆盖配置？删除后按 HA 属性自动推导。`,
    positiveText: '删除',
    negativeText: '取消',
    onPositiveClick: async () => {
      try {
        await api.delete(`/fastpath/voice/profiles/${encodeURIComponent(row.entity_id)}`)
        message.success('已删除')
        await loadVoiceProfiles()
      } catch (error) {
        message.error(errorMessage(error))
      }
    },
  })
}

async function loadWhitelist() {
  const { data } = await api.get('/config/whitelist')
  whitelistText.value = JSON.stringify(data || {}, null, 2)
}

async function loadMembers() {
  const { data } = await api.get('/members')
  members.value = data
}

async function loadChannels() {
  const [overview, identities] = await Promise.all([
    api.get('/channels'),
    api.get('/channels/identities'),
  ])
  channelStatus.value = overview.data
  channelIdentities.value = identities.data
  // 密钥不回显：留空表示沿用旧值
  feishuInstances.value = (overview.data?.feishu?.instances || []).map((item) => ({
    ...item,
    app_secret: '',
  }))
  qqInstances.value = (overview.data?.qq?.instances || []).map((item) => ({
    ...item,
    app_secret: '',
  }))
  wecomInstances.value = (overview.data?.wecom?.instances || []).map((item) => ({
    ...item,
    corpsecret: '',
    callback_token: '',
    encoding_aes_key: '',
    webhook_url: '',
  }))
  weixinClawInstances.value = (overview.data?.weixin_claw?.instances || []).map(
    (item) => ({ ...item }),
  )
  // 语音识别配置：密钥同样只给「已保存」标记
  const asr = overview.data?.asr?.config || {}
  Object.assign(asrForm, {
    enabled: Boolean(asr.enabled),
    api_base: asr.api_base || '',
    api_key: '',
    api_key_set: Boolean(asr.api_key),
    model: asr.model || 'FunAudioLLM/SenseVoiceSmall',
    language: asr.language || 'zh',
  })
}

// 保存/重载后，长连接是异步建立的：后端 apply() 返回的瞬间适配器还在「连接中」。
// 只在拉取状态、不动表单（避免把正在编辑的密钥字段清空），轮询几秒直到连上或报错。
async function settleChannelStatus(timeoutMs = 6000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    const { data } = await api.get('/channels')
    channelStatus.value = data
    // 徽标渲染源是 channels[]（按 name 匹配），不是 feishu.instances（那是配置列表，无当场状态）
    // 未定态 = 既没连上也没报错（连接中 或 未运行 都算），连上/报错即视为落定
    const channels = data?.channels || []
    const pending = channels.some((it) => !it.connected && !it.error)
    if (!pending) return
    await new Promise((resolve) => setTimeout(resolve, 800))
  }
}

function addFeishuInstance() {
  feishuInstances.value.push({
    name: '',
    enabled: false,
    app_id: '',
    app_secret: '',
    app_secret_set: false,
    push_enabled: true,
    remark: '',
  })
}

function removeFeishuInstance(index) {
  feishuInstances.value.splice(index, 1)
}

async function saveFeishuChannels() {
  savingKey.value = 'feishu'
  saving.value = true
  try {
    const instances = feishuInstances.value.map((item) => {
      const payload = {
        name: item.name || '',
        enabled: Boolean(item.enabled),
        app_id: item.app_id || '',
        push_enabled: Boolean(item.push_enabled),
        remark: item.remark || '',
      }
      if (item.app_secret) payload.app_secret = item.app_secret
      return payload
    })
    const { data } = await api.put('/channels/feishu', { instances })
    channelStatus.value = data
    message.success('已保存，正在重连长连接')
    await loadChannels()
    await settleChannelStatus()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    saving.value = false
  }
}

function addQqInstance() {
  qqInstances.value.push({
    name: '', enabled: false, app_id: '', app_secret: '',
    app_secret_set: false, push_enabled: true, remark: '',
  })
}
function addWecomInstance() {
  wecomInstances.value.push({
    name: '', enabled: false, corpid: '', corpsecret: '', corpsecret_set: false,
    agent_id: '', callback_token: '', callback_token_set: false,
    encoding_aes_key: '', encoding_aes_key_set: false,
    webhook_url: '', webhook_url_set: false,
    push_enabled: true, remark: '', callback_path: '',
  })
}
function addWeixinClawInstance() {
  weixinClawInstances.value.push({
    name: '', enabled: false, logged_in: false, needs_relogin: true,
    push_enabled: true, remark: '', login_state: '', login_qrcode_url: '',
    login_message: '',
  })
}

async function saveChannelInstances(kind, instances, secretFields) {
  savingKey.value = kind
  saving.value = true
  try {
    const payload = instances.map((item) => {
      const row = { ...item }
      for (const field of secretFields) {
        if (!row[field]) delete row[field]
      }
      return row
    })
    const { data } = await api.put(`/channels/${kind.replace('_', '-')}`, {
      instances: payload,
    })
    channelStatus.value = data
    message.success('已保存，正在重连渠道')
    await loadChannels()
    await settleChannelStatus()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    saving.value = false
  }
}
const saveQqChannels = () =>
  saveChannelInstances('qq', qqInstances.value, ['app_secret'])
const saveWecomChannels = () =>
  saveChannelInstances('wecom', wecomInstances.value, [
    'corpsecret', 'callback_token', 'encoding_aes_key', 'webhook_url',
  ])
const saveWeixinClawChannels = () =>
  saveChannelInstances('weixin_claw', weixinClawInstances.value, [])

async function startWeixinLogin(instance) {
  try {
    if (!instance.name) {
      message.warning('请先保存实例，再扫码登录')
      return
    }
    const { data } = await api.post('/channels/weixin-claw/login/start', {
      name: instance.name,
    })
    instance.login_state = data.state
    instance.login_qrcode_url = data.qrcode_url
    instance.login_message = data.message
    pollWeixinLogin(instance)
  } catch (error) {
    message.error(errorMessage(error))
  }
}

async function pollWeixinLogin(instance) {
  // 轮询登录状态直到 confirmed/failed/need_verifycode 落定展示
  for (let i = 0; i < 120; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 2000))
    const { data } = await api.get('/channels')
    channelStatus.value = data
    const fresh = (data?.weixin_claw?.instances || []).find(
      (item) => item.name === instance.name,
    )
    if (!fresh) return
    Object.assign(instance, fresh)
    if (['confirmed', 'failed'].includes(fresh.login_state)) {
      message[fresh.login_state === 'confirmed' ? 'success' : 'error'](
        fresh.login_message || fresh.login_state,
      )
      await loadChannels()
      return
    }
  }
}

async function submitWeixinVerifyCode(instance) {
  try {
    await api.post('/channels/weixin-claw/login/verify-code', {
      name: instance.name,
      code: weixinVerifyCodes[instance.name] || '',
    })
    message.success('配对码已提交')
  } catch (error) {
    message.error(errorMessage(error))
  }
}

async function reloadChannels() {
  savingKey.value = 'reloadChannels'
  saving.value = true
  try {
    const { data } = await api.post('/channels/feishu/reload')
    channelStatus.value = data
    message.success('已重新加载渠道')
    await loadChannels()
    await settleChannelStatus()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    saving.value = false
  }
}

async function saveAsrConfig() {
  savingKey.value = 'asr'
  saving.value = true
  try {
    const payload = {
      enabled: Boolean(asrForm.enabled),
      api_base: asrForm.api_base || '',
      model: asrForm.model || '',
      language: asrForm.language || 'zh',
    }
    if (asrForm.api_key) payload.api_key = asrForm.api_key // 留空沿用旧密钥
    const { data } = await api.put('/channels/asr', payload)
    channelStatus.value = data
    message.success(asrForm.enabled ? '语音识别已启用' : '语音识别已关闭')
    await loadChannels()
    await settleChannelStatus()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    saving.value = false
  }
}

function bindPending(row) {
  // 直接带出 open_id / 会话 ID / 昵称，管理员只需选成员
  openIdentity({
    channel: row.channel,
    external_id: row.external_id,
    display_name: row.display_name || '',
    chat_id: row.chat_id || '',
    enabled: true,
  })
}

function openNewIdentity() {
  // 有未绑定账号就直接带出最近那条，管理员只需选成员
  const latest = pendingAccounts.value[0]
  if (latest) {
    bindPending(latest)
    return
  }
  openIdentity()
}

function openIdentity(row) {
  identityForm.id = row ? row.id : null
  identityForm.channel = row?.channel || 'feishu'
  identityForm.external_id = row?.external_id || ''
  identityForm.member_id = row?.member_id ?? null
  identityForm.display_name = row?.display_name || ''
  identityForm.chat_id = row?.chat_id || ''
  identityForm.enabled = row ? row.enabled : true
  identityModal.value = true
}

async function saveIdentity() {
  if (!identityForm.member_id) {
    message.warning('请先选择绑定成员')
    return
  }
  savingKey.value = 'identity'
  saving.value = true
  try {
    if (identityForm.id) {
      await api.patch(`/channels/identities/${identityForm.id}`, {
        member_id: identityForm.member_id,
        display_name: identityForm.display_name,
        chat_id: identityForm.chat_id,
        enabled: identityForm.enabled,
      })
    } else {
      await api.post('/channels/identities', {
        channel: identityForm.channel,
        external_id: identityForm.external_id.trim(),
        member_id: identityForm.member_id,
        display_name: identityForm.display_name,
        chat_id: identityForm.chat_id,
        enabled: identityForm.enabled,
      })
    }
    identityModal.value = false
    message.success('已保存绑定')
    await loadChannels()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    saving.value = false
  }
}

function deleteIdentity(row) {
  dialog.warning({
    title: '删除绑定',
    content: `确定删除 ${row.channel} 账号 ${row.external_id} 的绑定吗？`,
    positiveText: '删除',
    negativeText: '取消',
    onPositiveClick: async () => {
      try {
        await api.delete(`/channels/identities/${row.id}`)
        message.success('已删除')
        await loadChannels()
      } catch (error) {
        message.error(errorMessage(error))
      }
    },
  })
}

async function loadAutoPolicies() {
  autoPolicyLoading.value = true
  try {
    const { data } = await api.get('/auto-policies')
    const items = (data.items || []).map((item) => ({
      ...item,
      domain: item.domain || '',
      service: item.service || '',
      entity_id: item.entity_id || '',
      params: item.data || {},
    }))
    autoPolicies.value = items
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    autoPolicyLoading.value = false
  }
}

function openAutoPolicy() {
  Object.assign(autoPolicyForm, {
    event_type: 'state_changed',
    domain: '',
    service: '',
    entity_id: '',
    dataText: '',
    enabled: true,
  })
  autoPolicyModal.value = true
}

async function saveAutoPolicy() {
  const domain = autoPolicyForm.domain.trim()
  const service = autoPolicyForm.service.trim()
  if (!domain || !service) {
    message.error('服务(domain)和服务动作(service)不能为空')
    return
  }
  let data = {}
  if (autoPolicyForm.dataText.trim()) {
    try {
      data = JSON.parse(autoPolicyForm.dataText)
    } catch {
      message.error('参数必须是合法 JSON 对象')
      return
    }
  }
  try {
    const payload = {
      event_type: autoPolicyForm.event_type.trim() || 'state_changed',
      domain,
      service,
      entity_id: autoPolicyForm.entity_id.trim() || null,
      data: data && Object.keys(data).length ? data : null,
      enabled: autoPolicyForm.enabled,
    }
    await api.post('/auto-policies', payload)
    autoPolicyModal.value = false
    message.success('自动放行策略已新增')
    await loadAutoPolicies()
  } catch (error) {
    message.error(errorMessage(error))
  }
}

async function applyToggleAutoPolicy(row, value) {
  try {
    await api.patch(`/auto-policies/${row.id}`, { enabled: value })
    message.success(value ? '已启用' : '已停用')
    await loadAutoPolicies()
  } catch (error) {
    message.error(errorMessage(error))
    await loadAutoPolicies()
  }
}

function toggleAutoPolicy(row, value) {
  if (!value) {
    applyToggleAutoPolicy(row, false)
    return
  }
  const target = `${row.domain}.${row.service} ${row.entity_id || ''}`.trim()
  dialog.warning({
    title: '启用自动放行',
    content:
      `启用后，匹配「${row.event_type}」（${target || row.action_signature}）的提案` +
      '将通过 ActionGuard 后跳过人工确认直接执行，不再询问你。确定启用吗？',
    positiveText: '启用自动放行',
    negativeText: '取消',
    onPositiveClick: () => applyToggleAutoPolicy(row, true),
  })
}

function removeAutoPolicy(row) {
  const label = row.domain
    ? `${row.domain}.${row.service} ${row.entity_id || ''}`
    : row.action_signature
  dialog.warning({
    title: '删除自动放行策略',
    content: `确认删除「${label}」？删除后该动作将回落到人工确认。`,
    positiveText: '删除',
    negativeText: '取消',
    onPositiveClick: async () => {
      try {
        await api.delete(`/auto-policies/${row.id}`)
        message.success('已删除')
        await loadAutoPolicies()
      } catch (error) {
        message.error(errorMessage(error))
      }
    },
  })
}

async function loadRagStatus() {
  try {
    const { data } = await api.get('/rag/status')
    ragStatus.value = data
  } catch {
    ragStatus.value = null
  }
}

async function loadAll() {
  if (!isAdmin.value) return
  const results = await Promise.allSettled([
    loadHa(),
    loadLlm(),
    loadGlobal(),
    loadWhitelist(),
    loadVoice(),
    loadMembers(),
    loadChannels(),
    loadAutoPolicies(),
    loadEmbedding(),
    loadAccumulation(),
    loadRagEntries(),
    loadRagStatus(),
  ])
  for (const result of results) {
    if (result.status === 'rejected') message.error(errorMessage(result.reason))
  }
}

async function saveHa() {
  savingKey.value = 'ha'
  saving.value = true
  try {
    const payload = { base_url: ha.base_url, test: ha.test }
    if (ha.token) payload.token = ha.token
    const { data } = await api.post('/config/ha', payload)
    if (data.test) {
      message[data.test.ok ? 'success' : 'error'](data.test.message)
    } else {
      message.success('已保存')
    }
    await loadHa()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    saving.value = false
  }
}

function onProviderChange(value) {
  const meta = providers.value[value]
  if (!meta) return
  if (!llm.api_base || Object.values(providers.value).some((m) => m.default_base_url === llm.api_base)) {
    llm.api_base = meta.default_base_url || ''
  }
  const allPresets = Object.values(providers.value).flatMap((m) => m.models || [])
  if (meta.models?.length && (!llm.model_name || allPresets.includes(llm.model_name))) {
    llm.model_name = meta.models[0]
  }
  llm.online_model_enabled = providerPrivacy(value, llm.api_base) === 'local'
}
function onFallbackProviderChange(value) {
  const meta = providers.value[value]
  if (!meta) return
  llm.fallback_api_base = meta.default_base_url || ''
  if (meta.models?.length) llm.fallback_model = meta.models[0]
  if (providerPrivacy(value, llm.fallback_api_base) !== 'local') {
    llm.online_model_enabled = false
  }
}

async function saveLlm() {
  savingKey.value = 'llm'
  saving.value = true
  try {
    const payload = {
      provider: llm.provider,
      model_name: llm.model_name,
      api_base: llm.api_base || null,
      api_key: llm.api_key || null,
      temperature: Number(llm.temperature),
      timeout: Number(llm.timeout),
      max_tokens: Number(llm.max_tokens),
      fallback_provider: llm.fallback_provider || null,
      fallback_model: llm.fallback_model || null,
      fallback_api_base: llm.fallback_api_base || null,
      fallback_api_key: llm.fallback_api_key || null,
      online_model_enabled: Boolean(llm.online_model_enabled),
      allow_overseas_habit_summary: Boolean(llm.allow_overseas_habit_summary),
    }
    await api.post('/config/llm', payload)
    message.success('LLM 配置已保存')
    await loadLlm()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    saving.value = false
  }
}

async function testLlm(which) {
  try {
    // 优先携带表单中当前正在编辑的值进行测试，未填的字段回退到已保存配置
    const payload = which === 'fallback'
      ? {
          which,
          provider: llm.fallback_provider || null,
          model_name: llm.fallback_model || null,
          api_base: llm.fallback_api_base || null,
          api_key: llm.fallback_api_key || null,
        }
      : {
          which,
          provider: llm.provider || null,
          model_name: llm.model_name || null,
          api_base: llm.api_base || null,
          api_key: llm.api_key || null,
        }
    const { data } = await api.post('/config/llm/test', payload)
    message[data.ok ? 'success' : 'error'](data.message)
  } catch (error) {
    message.error(errorMessage(error))
  }
}

// ---------- 常识库（RAG） ----------
const embeddingProviderOptions = computed(() =>
  groupedProviderOptions(embeddingProviders.value))
const embeddingPrivacy = computed(() => {
  const meta = embeddingProviders.value[embeddingForm.provider]
  return meta?.privacy || null
})
const primaryHasEmbedding = computed(() =>
  Boolean(providers.value[llm.provider]?.embedding_model))
const ragPagination = computed(() => ({
  page: ragPage.value,
  pageSize: ragPageSize,
  itemCount: ragTotal.value,
  prefix: ({ itemCount }) => `共 ${itemCount} 条`,
}))

async function loadEmbedding() {
  const { data } = await api.get('/config/embedding')
  embeddingProviders.value = data.providers || {}
  const settings = data.settings || {}
  embeddingShared.value = Boolean(data.shared)
  const savedApiKey = settings.api_key
  Object.assign(embeddingForm, {
    enabled: Boolean(settings.enabled),
    provider: settings.provider || 'minimax',
    model: settings.model || '',
    api_base: settings.api_base || '',
    api_key: savedApiKey === '***' ? '' : savedApiKey || '',
    top_k: settings.top_k ?? 3,
    min_score: settings.min_score ?? 0.35,
    timeout: settings.timeout ?? 10,
  })
}

async function loadRagEntries() {
  ragLoading.value = true
  try {
    const params = { page: ragPage.value, page_size: ragPageSize }
    if (ragKeyword.value.trim()) params.keyword = ragKeyword.value.trim()
    if (ragEnabledFilter.value !== null) params.enabled = ragEnabledFilter.value
    const { data } = await api.get('/rag/entries', { params })
    ragEntries.value = data.items || []
    ragTotal.value = data.total || 0
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    ragLoading.value = false
  }
}

function searchRagEntries() {
  ragPage.value = 1
  loadRagEntries().catch((error) => message.error(errorMessage(error)))
}

function onRagPageChange(page) {
  ragPage.value = page
  loadRagEntries().catch((error) => message.error(errorMessage(error)))
}

function onEmbeddingProviderChange(value) {
  if (value === (llm.provider || 'minimax')) {
    // 与主 LLM 同服务商：保持共用，base/key 交后端按 provider 匹配继承
    embeddingShared.value = true
    embeddingForm.api_base = ''
    embeddingForm.api_key = ''
    return
  }
  // 切换到不同服务商即放弃共用：清空 base/key，用新提供方默认值
  embeddingShared.value = false
  embeddingForm.api_base = ''
  embeddingForm.api_key = ''
  const meta = embeddingProviders.value[value]
  if (meta && meta.default_base_url) {
    embeddingForm.api_base = meta.default_base_url
  }
}

function embeddingSwitchToShared() {
  // 回到共用主 LLM：服务商对齐主 LLM，base/key 置空交给后端按 provider 匹配继承
  embeddingForm.provider = llm.provider || 'minimax'
  embeddingForm.api_base = ''
  embeddingForm.api_key = ''
  embeddingShared.value = true
}

function embeddingLeaveShared() {
  // 退出共用态，进入独立配置：清空 base/key，让用户填自己的向量服务
  embeddingShared.value = false
  embeddingForm.api_base = ''
  embeddingForm.api_key = ''
  const meta = embeddingProviders.value[embeddingForm.provider]
  if (meta && meta.default_base_url) {
    embeddingForm.api_base = meta.default_base_url
  }
}

async function saveEmbedding() {
  savingKey.value = 'embedding'
  saving.value = true
  try {
    const payload = {
      enabled: embeddingForm.enabled,
      provider: embeddingForm.provider,
      model: embeddingForm.model,
      shared: embeddingShared.value,
      // 共用量（provider 与主 LLM 一致）不提交 base/key：后端按空值走共用逻辑
      api_base: embeddingShared.value ? null : embeddingForm.api_base || null,
      api_key: embeddingShared.value ? null : embeddingForm.api_key || null,
      top_k: Number(embeddingForm.top_k),
      min_score: Number(embeddingForm.min_score),
      timeout: Number(embeddingForm.timeout),
    }
    const { data } = await api.post('/config/embedding', payload)
    message.success('常识库配置已保存')
    embeddingShared.value = Boolean(data.shared)
    await loadEmbedding()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    saving.value = false
  }
}

async function testEmbedding() {
  embeddingTesting.value = true
  try {
    const payload = {
      provider: embeddingForm.provider || null,
      model: embeddingForm.model || null,
      api_base: embeddingForm.api_base || null,
      api_key: embeddingForm.api_key || null,
    }
    const { data } = await api.post('/config/embedding/test', payload)
    message[data.ok ? 'success' : 'error'](data.message)
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    embeddingTesting.value = false
  }
}

async function loadAccumulation() {
  const { data } = await api.get('/config/rag-auto-accumulation')
  const settings = data.settings || {}
  const defaults = data.defaults || {}
  Object.assign(accumulationForm, {
    enabled: Boolean(settings.enabled ?? defaults.enabled),
    daily_time: settings.daily_time || defaults.daily_time || '20:00',
    chat_min_confidence: settings.chat_min_confidence ?? defaults.chat_min_confidence ?? 0.85,
    feedback_accumulate_threshold:
      settings.feedback_accumulate_threshold ?? defaults.feedback_accumulate_threshold ?? 3,
    proposal_cap: settings.proposal_cap ?? defaults.proposal_cap ?? 10,
    expire_hours: settings.expire_hours ?? defaults.expire_hours ?? 24,
    confirm_member_id: settings.confirm_member_id ? Number(settings.confirm_member_id) : null,
  })
}

async function saveAccumulation() {
  savingKey.value = 'accumulation'
  saving.value = true
  try {
    const payload = {
      enabled: accumulationForm.enabled,
      daily_time: accumulationForm.daily_time || '20:00',
      chat_min_confidence: Number(accumulationForm.chat_min_confidence),
      feedback_accumulate_threshold: Number(accumulationForm.feedback_accumulate_threshold),
      proposal_cap: Number(accumulationForm.proposal_cap),
      expire_hours: Number(accumulationForm.expire_hours),
      confirm_member_id: accumulationForm.confirm_member_id ?? '',
    }
    await api.post('/config/rag-auto-accumulation', payload)
    message.success('自动积累配置已保存')
    await loadAccumulation()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    saving.value = false
  }
}

function openRagEntry(row = null) {
  Object.assign(ragForm, {
    id: row?.id || null,
    title: row?.title || '',
    content: row?.content || '',
    tags: row?.tags || '',
    member_id: row?.member_id ?? null,
    enabled: row?.enabled ?? true,
  })
  ragModal.value = true
}

async function saveRagEntry() {
  const title = ragForm.title.trim()
  const content = ragForm.content.trim()
  if (!title) {
    message.error('请填写标题')
    return
  }
  if (!content) {
    message.error('请填写知识内容')
    return
  }
  ragSaving.value = true
  try {
    const payload = {
      title,
      content,
      tags: ragForm.tags.trim(),
      member_id: ragForm.member_id ?? null,
      enabled: ragForm.enabled,
    }
    if (ragForm.id) {
      const { data } = await api.put(`/rag/entries/${ragForm.id}`, payload)
      if (data.item?.embed_warning) message.warning(data.item.embed_warning)
    } else {
      const { data } = await api.post('/rag/entries', payload)
      if (data.item?.embed_warning) message.warning(data.item.embed_warning)
    }
    ragModal.value = false
    message.success('常识条目已保存')
    await loadRagEntries()
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    ragSaving.value = false
  }
}

async function toggleRagEntry(row, enabled) {
  try {
    await api.patch(`/rag/entries/${row.id}`, { enabled })
    row.enabled = enabled
    message.success(enabled ? '已启用' : '已停用')
  } catch (error) {
    row.enabled = !enabled
    message.error(errorMessage(error))
  }
}

function removeRagEntry(row) {
  dialog.warning({
    title: '删除常识条目',
    content: `确认删除「${row.title}」？删除后无法恢复。`,
    positiveText: '删除',
    negativeText: '取消',
    onPositiveClick: async () => {
      try {
        await api.delete(`/rag/entries/${row.id}`)
        message.success('已删除')
        await loadRagEntries()
      } catch (error) {
        message.error(errorMessage(error))
      }
    },
  })
}

async function runRagTest() {
  if (!ragTestText.value.trim()) return
  ragTesting.value = true
  try {
    const { data } = await api.post('/rag/test', { text: ragTestText.value.trim() })
    ragTestResult.value = data
  } catch (error) {
    ragTestResult.value = null
    message.error(errorMessage(error))
  } finally {
    ragTesting.value = false
  }
}

function parseJsonObject(text, label) {
  const value = JSON.parse(text || '{}')
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error(`${label}必须是 JSON 对象`)
  }
  return value
}

function finiteNumber(value, label) {
  const parsed = Number(value)
  if (!Number.isFinite(parsed)) throw new Error(`${label}必须为数字`)
  return parsed
}

async function saveGlobal() {
  savingKey.value = 'global'
  saving.value = true
  try {
    const payload = {
      active_reasoning_enabled: globalForm.active_reasoning_enabled,
      proposal_timeout_seconds: finiteNumber(globalForm.proposal_timeout_seconds, '提案超时'),
      proposal_dedupe_seconds: finiteNumber(globalForm.proposal_dedupe_seconds, '提案去重时间'),
      feedback_cooldown_seconds: finiteNumber(globalForm.feedback_cooldown_seconds, '反馈冷却时间'),
      feedback_reject_threshold: finiteNumber(globalForm.feedback_reject_threshold, '连续拒绝阈值'),
      notify_min_interval_seconds: finiteNumber(globalForm.notify_min_interval_seconds, '通知最小间隔'),
      llm_rate_limit_per_minute: finiteNumber(globalForm.llm_rate_limit_per_minute, 'LLM 限速'),
      debounce_seconds: parseJsonObject(globalForm.debounce_seconds, '去抖设置'),
      storm_limit: parseJsonObject(globalForm.storm_limit, '风暴限制'),
      retention: parseJsonObject(globalForm.retention, '数据保留策略'),
      care: {
        shadow_validation: globalForm.care_shadow_validation,
        auto_escalation_enabled: globalForm.care_auto_escalation_enabled,
        independent_channel_configured: globalForm.care_independent_channel_configured,
      },
      fast_path: {
        enabled: globalForm.fast_path_enabled,
        state_max_age_seconds: Number(globalForm.fast_path_state_max_age_seconds),
        session_entity_ttl_seconds: Number(globalForm.fast_path_session_entity_ttl_seconds),
        max_candidates: Number(globalForm.fast_path_max_candidates),
        member_rate_limit_per_minute: Number(
          globalForm.fast_path_member_rate_limit_per_minute,
        ),
        voice_enabled: globalForm.voice_enabled,
        voice_max_group_actions: Number(globalForm.voice_max_group_actions),
        voice_default_steps: parseJsonObject(globalForm.voice_default_steps, '语音默认步长'),
        voice_terminal_floor_id: globalForm.voice_terminal_floor_id || '',
        voice_terminal_area_id: globalForm.voice_terminal_area_id || '',
      },
    }
    await api.post('/config/global', payload)
    message.success('全局设置已保存')
  } catch (error) {
    message.error(
      error instanceof SyntaxError
        ? '嵌套字段不是合法 JSON'
        : errorMessage(error),
    )
  } finally {
    saving.value = false
  }
}

async function saveWhitelist() {
  savingKey.value = 'whitelist'
  saving.value = true
  try {
    const payload = parseJsonObject(whitelistText.value, '白名单')
    if (!payload.entities || !payload.services) {
      throw new Error('白名单必须包含 entities 和 services 字段')
    }
    const { data } = await api.post('/config/whitelist', payload)
    message.success(`已保存，当前可见实体 ${data.visible_entities} 个`)
    await loadWhitelist()
  } catch (error) {
    message.error(error instanceof SyntaxError ? '白名单不是合法 JSON' : errorMessage(error))
  } finally {
    saving.value = false
  }
}

function openMember(member = null) {
  Object.assign(memberForm, {
    id: member?.id || null,
    username: member?.username || '',
    password: '',
    display_name: member?.display_name || '',
    role: member?.role || 'member',
    notify_service: member?.notify_service || '',
    enabled: member?.enabled ?? true,
  })
  memberModal.value = true
}

async function saveMember() {
  try {
    if (memberForm.id) {
      const payload = {
        display_name: memberForm.display_name,
        role: memberForm.role,
        notify_service: memberForm.notify_service || '',
        enabled: memberForm.enabled,
      }
      if (memberForm.password) payload.password = memberForm.password
      await api.put(`/members/${memberForm.id}`, payload)
    } else {
      await api.post('/members', {
        username: memberForm.username,
        password: memberForm.password,
        display_name: memberForm.display_name,
        role: memberForm.role,
        notify_service: memberForm.notify_service || null,
      })
    }
    memberModal.value = false
    message.success('成员已保存')
    await loadMembers()
  } catch (error) {
    message.error(errorMessage(error))
  }
}

async function applyToggleMember(member, enabled) {
  try {
    await api.put(`/members/${member.id}`, { enabled })
    member.enabled = enabled
  } catch (error) {
    member.enabled = !enabled
    message.error(errorMessage(error))
  }
}

function toggleMember(member, enabled) {
  if (enabled) {
    applyToggleMember(member, true)
    return
  }
  const name = member.display_name || member.username
  dialog.warning({
    title: '停用成员',
    content: `停用「${name}」后，该账号将无法登录和使用管家，也不再接收通知。确定停用吗？`,
    positiveText: '停用',
    negativeText: '取消',
    onPositiveClick: () => applyToggleMember(member, false),
  })
}

function openDeleteMember(member) {
  dialog.warning({
    title: '删除成员',
    content: `确定要删除成员「${member.display_name || member.username}」吗？此操作不可恢复。`,
    positiveText: '删除',
    negativeText: '取消',
    onPositiveClick: async () => {
      try {
        await api.delete(`/members/${member.id}`)
        message.success('成员已删除')
        await loadMembers()
      } catch (error) {
        message.error(errorMessage(error))
      }
    },
  })
}

async function openPermissions(member) {
  permissionMember.value = member
  permissionRows.value = []
  permissionModal.value = true
  try {
    const { data } = await api.get(`/members/${member.id}/permissions`)
    permissionRows.value = (data || []).map((item) => ({ ...item }))
  } catch (error) {
    message.error(errorMessage(error))
  }
}

function addPermissionRow(pattern = '') {
  permissionRows.value.push({ entity_pattern: pattern, can_view: true, can_control: false })
}

function removePermissionRow(index) {
  permissionRows.value.splice(index, 1)
}

function applyPermissionPreset({ pattern, can_control }) {
  const existing = permissionRows.value.find((row) => row.entity_pattern === pattern)
  if (existing) {
    existing.can_view = true
    existing.can_control = can_control
    return
  }
  permissionRows.value.push({ entity_pattern: pattern, can_view: true, can_control })
}

async function savePermissions() {
  if (!permissionMember.value) return
  const rows = permissionRows.value
    .map((row) => ({
      entity_pattern: String(row.entity_pattern || '').trim(),
      can_view: Boolean(row.can_view),
      can_control: Boolean(row.can_control),
    }))
    .filter((row) => row.entity_pattern)
  if (rows.some((row) => !row.can_view && !row.can_control)) {
    message.warning('有一行既不可查看也不可控制，请勾选至少一项或删除该行')
    return
  }
  permissionSaving.value = true
  try {
    await api.put(`/members/${permissionMember.value.id}/permissions`, { permissions: rows })
    message.success('设备权限已保存')
    permissionModal.value = false
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    permissionSaving.value = false
  }
}

function openRule(row = null) {
  Object.assign(ruleForm, {
    id: row?.id || null,
    name: row?.name || '',
    priority: row?.priority ?? 100,
    enabled: row?.enabled ?? true,
    phrasesText: (row?.phrases || []).join('\n'),
    actionsText: JSON.stringify(row?.actions || [], null, 2),
    reply_template: row?.reply_template || '',
  })
  ruleModal.value = true
}

function parsePhrases(text) {
  return text
    .split(/[\n,，]/)
    .map((item) => item.trim())
    .filter(Boolean)
}

async function saveRule() {
  let actions
  try {
    actions = JSON.parse(ruleForm.actionsText || '[]')
  } catch {
    message.error('动作必须是合法 JSON 数组')
    return
  }
  const payload = {
    name: ruleForm.name.trim(),
    priority: Number(ruleForm.priority),
    enabled: ruleForm.enabled,
    phrases: parsePhrases(ruleForm.phrasesText),
    actions,
    reply_template: ruleForm.reply_template,
  }
  if (!payload.name || !payload.phrases.length) {
    message.error('名称和触发词不能为空')
    return
  }
  try {
    if (ruleForm.id) {
      await api.put(`/fastpath/rules/${ruleForm.id}`, payload)
    } else {
      await api.post('/fastpath/rules', payload)
    }
    ruleModal.value = false
    message.success('快捷规则已保存')
    await loadFastPath()
  } catch (error) {
    message.error(errorMessage(error))
  }
}

function removeRule(row) {
  dialog.warning({
    title: '删除快捷规则',
    content: `确认删除「${row.name}」？历史版本也会一并删除。`,
    positiveText: '删除',
    negativeText: '取消',
    onPositiveClick: async () => {
      try {
        await api.delete(`/fastpath/rules/${row.id}`)
        message.success('已删除')
        await loadFastPath()
      } catch (error) {
        message.error(errorMessage(error))
      }
    },
  })
}

async function openVersions(row) {
  versionRule.value = row
  versionItems.value = []
  versionDiff.value = null
  versionModal.value = true
  versionLoading.value = true
  try {
    const { data } = await api.get(`/fastpath/rules/${row.id}/versions`)
    versionItems.value = data.items || []
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    versionLoading.value = false
  }
}

function formatDateTime(value) {
  if (!value) return '—'
  return formatTimeUtil(value) || value
}

function changedByName(row) {
  if (!row || !row.changed_by) return '—'
  const member = members.value.find((item) => item.id === row.changed_by)
  return member ? member.display_name || member.username : `#${row.changed_by}`
}

function parseNestedJson(value) {
  if (typeof value === 'string') {
    try {
      return JSON.parse(value)
    } catch {
      return null
    }
  }
  return value
}

function previewVersion(row) {
  const snapshot = row.snapshot || {}
  const match = parseNestedJson(snapshot.match_json) || {}
  const phrases = Array.isArray(match.phrases) ? match.phrases : []
  const actions = parseNestedJson(snapshot.action_json)
  versionDiff.value = {
    name: snapshot.name || '',
    enabled: Boolean(snapshot.enabled),
    priority: snapshot.priority ?? 100,
    phrases: Array.isArray(phrases) ? phrases : [],
    actions,
    reply_template: snapshot.reply_template || '',
  }
}

function rollbackTo(row) {
  const current = versionRule.value
  if (!current) return
  dialog.warning({
    title: '回滚快捷规则',
    content: `确认将「${current.name}」回滚到版本 v${row.version}？当前配置会被该版本的快照覆盖，并生成一个新版本。`,
    positiveText: '回滚',
    negativeText: '取消',
    onPositiveClick: async () => {
      rollbacking.value = true
      try {
        await api.post(`/fastpath/rules/${current.id}/rollback`, { version: row.version })
        versionModal.value = false
        message.success(`已回滚到版本 v${row.version}`)
        await loadFastPath()
      } catch (error) {
        message.error(errorMessage(error))
      } finally {
        rollbacking.value = false
      }
    },
  })
}

const versionColumns = [
  {
    title: '版本',
    key: 'version',
    width: 80,
    render: (row) => h(NTag, { size: 'small', type: 'info' }, { default: () => `v${row.version}` }),
  },
  {
    title: '更新人',
    key: 'changed_by',
    minWidth: 100,
    render: (row) => changedByName(row),
  },
  {
    title: '更新时间',
    key: 'created_at',
    minWidth: 150,
    render: (row) => formatDateTime(row.created_at),
  },
  {
    title: '操作',
    key: 'actions',
    width: 150,
    render: (row) =>
      h(NSpace, { size: 4 }, {
        default: () => [
          h(
            NButton,
            { size: 'tiny', onClick: () => previewVersion(row) },
            { default: () => '预览' },
          ),
          h(
            NButton,
            { size: 'tiny', type: 'warning', ghost: true, onClick: () => rollbackTo(row) },
            { default: () => '回滚' },
          ),
        ],
      }),
  },
]

function openAlias(row = null) {
  Object.assign(aliasForm, {
    id: row?.id || null,
    entity_id: row?.entity_id || '',
    alias: row?.alias || '',
    display_name: row?.display_name || '',
    area_id: row?.area_id || '',
    can_control: row?.can_control ?? true,
  })
  aliasModal.value = true
}

async function saveAlias() {
  const payload = {
    entity_id: aliasForm.entity_id.trim(),
    alias: aliasForm.alias.trim(),
    display_name: aliasForm.display_name.trim(),
    area_id: aliasForm.area_id.trim() || null,
    can_control: aliasForm.can_control,
  }
  if (!payload.entity_id || !payload.alias) {
    message.error('实体 ID 和别名不能为空')
    return
  }
  try {
    if (aliasForm.id) {
      await api.put(`/fastpath/aliases/${aliasForm.id}`, payload)
    } else {
      await api.post('/fastpath/aliases', payload)
    }
    aliasModal.value = false
    message.success('别名已保存')
    await loadFastPath()
  } catch (error) {
    message.error(errorMessage(error))
  }
}

function removeAlias(row) {
  dialog.warning({
    title: '删除别名',
    content: `确认删除别名「${row.alias}」？`,
    positiveText: '删除',
    negativeText: '取消',
    onPositiveClick: async () => {
      try {
        await api.delete(`/fastpath/aliases/${row.id}`)
        message.success('已删除')
        await loadFastPath()
      } catch (error) {
        message.error(errorMessage(error))
      }
    },
  })
}

async function testFastPath() {
  if (!fpTestText.value.trim()) return
  fpTesting.value = true
  try {
    const { data } = await api.post('/fastpath/test', { text: fpTestText.value.trim() })
    fpTestResult.value = data
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    fpTesting.value = false
  }
}

const ruleColumns = [
  { title: '名称', key: 'name', minWidth: 140 },
  {
    title: '触发词',
    key: 'phrases',
    minWidth: 200,
    render: (row) => row.phrases.join('、') || '—',
  },
  { title: '优先级', key: 'priority', width: 80 },
  { title: '版本', key: 'version', width: 70 },
  {
    title: '状态',
    key: 'enabled',
    width: 80,
    render: (row) =>
      h(
        NTag,
        { size: 'small', type: row.enabled ? 'success' : 'default' },
        { default: () => (row.enabled ? '启用' : '停用') },
      ),
  },
  {
    title: '操作',
    key: 'actions',
    width: 190,
    render: (row) =>
      h(NSpace, { size: 4, wrap: true }, {
        default: () => [
          h(NButton, { size: 'tiny', onClick: () => openRule(row) }, { default: () => '编辑' }),
          h(
            NButton,
            { size: 'tiny', onClick: () => openVersions(row) },
            { default: () => '历史版本' },
          ),
          h(
            NButton,
            { size: 'tiny', type: 'error', ghost: true, onClick: () => removeRule(row) },
            { default: () => '删除' },
          ),
        ],
      }),
  },
]

const aliasColumns = [
  { title: '别名', key: 'alias', minWidth: 130 },
  { title: '实体 ID', key: 'entity_id', minWidth: 180 },
  { title: '显示名', key: 'display_name', minWidth: 120 },
  { title: '区域', key: 'area_id', width: 100 },
  {
    title: '可控',
    key: 'can_control',
    width: 80,
    render: (row) =>
      h(
        NTag,
        { size: 'small', type: row.can_control ? 'success' : 'default' },
        { default: () => (row.can_control ? '是' : '否') },
      ),
  },
  {
    title: '操作',
    key: 'actions',
    width: 130,
    render: (row) =>
      h(NSpace, { size: 4 }, {
        default: () => [
          h(NButton, { size: 'tiny', onClick: () => openAlias(row) }, { default: () => '编辑' }),
          h(
            NButton,
            { size: 'tiny', type: 'error', ghost: true, onClick: () => removeAlias(row) },
            { default: () => '删除' },
          ),
        ],
      }),
  },
]

const autoPolicyColumns = [
  { title: '事件类型', key: 'event_type', width: 130 },
  { title: '服务', key: 'service', minWidth: 140, render: (row) => row.service || '—' },
  { title: '实体', key: 'entity_id', minWidth: 160, render: (row) => row.entity_id || '—' },
  {
    title: '参数',
    key: 'params',
    minWidth: 160,
    render: (row) => {
      const keys = Object.keys(row.params || {})
      if (!keys.length) return '—'
      return h(NTag, { size: 'small' }, {
        default: () => keys.map((k) => `${k}=${row.params[k]}`).join(' '),
      })
    },
  },
  {
    title: '启用',
    key: 'enabled',
    width: 70,
    render: (row) =>
      h(NSwitch, {
        value: row.enabled,
        size: 'small',
        'onUpdate:value': (value) => toggleAutoPolicy(row, value),
      }),
  },
  {
    title: '操作',
    key: 'actions',
    width: 80,
    render: (row) =>
      h(
        NButton,
        { size: 'tiny', type: 'error', ghost: true, onClick: () => removeAutoPolicy(row) },
        { default: () => '删除' },
      ),
  },
]

const lexiconOptions = computed(() =>
  voiceLexicons.value.map((item) => ({
    label: `${LEXICON_LABELS[item.lexicon] || item.lexicon}（${item.total}）`,
    value: item.lexicon,
  })),
)

const voiceEntryColumns = [
  {
    title: '词库',
    key: 'lexicon',
    width: 110,
    render: (row) => LEXICON_LABELS[row.lexicon] || row.lexicon,
  },
  { title: '词条', key: 'term', minWidth: 120 },
  {
    title: '别名',
    key: 'aliases',
    minWidth: 220,
    render: (row) => {
      const aliases =
        row.aliases && row.aliases.length ? row.aliases : [row.alias].filter(Boolean)
      return h(
        NSpace,
        { size: 4, wrap: true },
        {
          default: () =>
            aliases.map((alias) => h(NTag, { size: 'small' }, { default: () => alias })),
        },
      )
    },
  },
  { title: '标识符', key: 'canonical', minWidth: 120 },
  {
    title: '功能',
    key: 'functions',
    minWidth: 130,
    render: (row) => (row.functions || []).join(', ') || '—',
  },
  {
    title: '来源',
    key: 'source',
    width: 90,
    render: (row) =>
      h(
        NTag,
        { size: 'small', type: row.entry_type === 2 ? 'info' : 'default' },
        { default: () => (row.entry_type === 2 ? '自定义' : row.source) },
      ),
  },
  {
    title: '启用',
    key: 'enabled',
    width: 70,
    render: (row) =>
      h(NSwitch, {
        value: row.enabled,
        size: 'small',
        'onUpdate:value': (value) => toggleVoiceEntry(row, value),
      }),
  },
  {
    title: '操作',
    key: 'actions',
    width: 130,
    render: (row) =>
      h(NSpace, { size: 4 }, {
        default: () => [
          h(
            NButton,
            { size: 'tiny', onClick: () => openVoiceEntry(row) },
            { default: () => '编辑' },
          ),
          row.entry_type === 2
            ? h(
                NButton,
                {
                  size: 'tiny',
                  type: 'error',
                  ghost: true,
                  onClick: () => removeVoiceEntry(row),
                },
                { default: () => '删除' },
              )
            : null,
        ].filter(Boolean),
      }),
  },
]

const voicePagination = computed(() => ({
  page: voicePage.value,
  pageSize: voicePageSize,
  itemCount: voiceTotal.value,
  prefix: ({ itemCount }) => `共 ${itemCount} 条`,
}))

const ragEntryColumns = [
  { title: '标题', key: 'title', minWidth: 160 },
  {
    title: '标签',
    key: 'tags',
    minWidth: 120,
    render: (row) => (row.tags || '').split(/[,，]/).filter(Boolean).join('、') || '—',
  },
  {
    title: '范围',
    key: 'scope',
    width: 90,
    render: (row) =>
      h(
        NTag,
        { size: 'small', type: row.scope === 'member' ? 'warning' : 'default' },
        { default: () => (row.scope === 'member' ? '成员' : '全局') },
      ),
  },
  { title: '内容预览', key: 'content', ellipsis: { tooltip: true }, minWidth: 260 },
  {
    title: '启用',
    key: 'enabled',
    width: 70,
    render: (row) =>
      h(NSwitch, {
        value: row.enabled,
        size: 'small',
        'onUpdate:value': (value) => toggleRagEntry(row, value),
      }),
  },
  {
    title: '更新时间',
    key: 'updated_at',
    width: 165,
    render: (row) => (row.updated_at ? String(row.updated_at).slice(0, 19).replace('T', ' ') : '—'),
  },
  {
    title: '操作',
    key: 'actions',
    width: 120,
    render: (row) =>
      h(NSpace, { size: 4 }, {
        default: () => [
          h(
            NButton,
            { size: 'tiny', onClick: () => openRagEntry(row) },
            { default: () => '编辑' },
          ),
          h(
            NButton,
            {
              size: 'tiny',
              type: 'error',
              ghost: true,
              onClick: () => removeRagEntry(row),
            },
            { default: () => '删除' },
          ),
        ],
      }),
  },
]

const voiceFloorOptions = computed(() =>
  voiceDirectory.value.floors.map((item) => ({ label: item.name, value: item.id })),
)

const voiceTerminalAreaOptions = computed(() => areaOptionsFor(globalForm.voice_terminal_floor_id))

const voiceTypeOptions = computed(() =>
  Object.entries(VOICE_DEVICE_TYPES).map(([value, label]) => ({ label, value })),
)

const voiceGroupAreaOptions = computed(() => areaOptionsFor(voiceGroupForm.floor_id))

const voiceGroupEntityOptions = computed(() =>
  voiceDirectory.value.entities
    .filter(
      (item) =>
        (!voiceGroupForm.device_type || item.device_type === voiceGroupForm.device_type) &&
        (!voiceGroupForm.floor_id || item.floor_id === voiceGroupForm.floor_id) &&
        (!voiceGroupForm.area_id || item.area_id === voiceGroupForm.area_id),
    )
    .map((item) => ({ label: `${item.name}（${VOICE_DEVICE_TYPES[item.device_type] || item.device_type || '未知'}）`, value: item.entity_id })),
)

function floorLabel(floorId) {
  const floor = voiceDirectory.value.floors.find((item) => item.id === floorId)
  return floor?.name || '全屋'
}

function areaLabel(areaId) {
  const area = voiceDirectory.value.areas.find((item) => item.id === areaId)
  return area?.name || '全部区域'
}

const voiceGroupColumns = [
  { title: '名称', key: 'name', minWidth: 140, render: (row) => row.name || '—' },
  {
    title: '设备类型',
    key: 'device_type',
    width: 110,
    render: (row) => VOICE_DEVICE_TYPES[row.device_type] || row.device_type,
  },
  {
    title: '楼层',
    key: 'floor_id',
    width: 110,
    render: (row) => (row.floor_id ? floorLabel(row.floor_id) : '不限'),
  },
  {
    title: '区域',
    key: 'area_id',
    width: 120,
    render: (row) => (row.area_id ? areaLabel(row.area_id) : '不限'),
  },
  {
    title: '设备数',
    key: 'entity_ids',
    width: 90,
    render: (row) => (row.entity_ids || []).length,
  },
  {
    title: '启用',
    key: 'enabled',
    width: 80,
    render: (row) =>
      h(
        NTag,
        { size: 'small', type: row.enabled ? 'success' : 'default' },
        { default: () => (row.enabled ? '启用' : '停用') },
      ),
  },
  {
    title: '操作',
    key: 'actions',
    width: 130,
    render: (row) =>
      h(NSpace, { size: 4 }, {
        default: () => [
          h(
            NButton,
            { size: 'tiny', onClick: () => openVoiceGroup(row) },
            { default: () => '编辑' },
          ),
          h(
            NButton,
            {
              size: 'tiny',
              type: 'error',
              ghost: true,
              onClick: () => removeVoiceGroup(row),
            },
            { default: () => '删除' },
          ),
        ],
      }),
  },
]

const voiceProfileColumns = [
  { title: '实体 ID', key: 'entity_id', minWidth: 220 },
  { title: '设备类型', key: 'device_type', width: 110, render: (row) => row.device_type || '自动' },
  {
    title: '功能覆盖',
    key: 'functions',
    minWidth: 200,
    render: (row) => {
      const keys = Object.keys(row.functions || {})
      return keys.length ? keys.join(', ') : '—'
    },
  },
  {
    title: '步长',
    key: 'steps',
    minWidth: 160,
    render: (row) => {
      const entries = Object.entries(row.steps || {})
      return entries.length ? entries.map(([k, v]) => `${k}: ${v}`).join(', ') : '—'
    },
  },
  {
    title: '启用',
    key: 'enabled',
    width: 80,
    render: (row) =>
      h(
        NTag,
        { size: 'small', type: row.enabled ? 'success' : 'default' },
        { default: () => (row.enabled ? '启用' : '停用') },
      ),
  },
  {
    title: '操作',
    key: 'actions',
    width: 130,
    render: (row) =>
      h(NSpace, { size: 4 }, {
        default: () => [
          h(
            NButton,
            { size: 'tiny', onClick: () => openVoiceProfile(row) },
            { default: () => '编辑' },
          ),
          h(
            NButton,
            {
              size: 'tiny',
              type: 'error',
              ghost: true,
              onClick: () => removeVoiceProfile(row),
            },
            { default: () => '删除' },
          ),
        ],
      }),
  },
]

const memberColumns = [
  { title: '#', key: 'id', width: 60 },
  { title: '用户名', key: 'username', width: 140 },
  { title: '显示名', key: 'display_name', width: 140 },
  {
    title: '角色',
    key: 'role',
    width: 90,
    render: (row) => h(NTag, { size: 'small' }, { default: () => row.role }),
  },
  {
    title: '通知服务',
    key: 'notify_service',
    minWidth: 180,
    render: (row) => row.notify_service || '—',
  },
  {
    title: '启用',
    key: 'enabled',
    width: 80,
    render: (row) =>
      h(NSwitch, {
        value: row.enabled,
        size: 'small',
        'onUpdate:value': (value) => toggleMember(row, value),
      }),
  },
  {
    title: '操作',
    key: 'actions',
    width: 240,
    render: (row) =>
      h(NSpace, { size: 6 }, {
        default: () => [
          h(NButton, { size: 'tiny', onClick: () => openMember(row) }, { default: () => '编辑' }),
          h(
            NButton,
            { size: 'tiny', type: 'error', secondary: true, onClick: () => openDeleteMember(row) },
            { default: () => '删除' },
          ),
          row.role === 'admin'
            ? h(
                NTag,
                { size: 'tiny', type: 'success' },
                { default: () => '全部设备' },
              )
            : h(
                NButton,
                { size: 'tiny', onClick: () => openPermissions(row) },
                { default: () => '设备权限' },
              ),
        ],
      }),
  },
]

const permissionColumns = [
  {
    title: '设备匹配规则',
    key: 'entity_pattern',
    minWidth: 240,
    render: (row) =>
      h(NSelect, {
        value: row.entity_pattern,
        size: 'small',
        filterable: true,
        tag: true,
        clearable: false,
        options: permissionEntityOptions.value,
        placeholder: '选择设备，或直接输入 entity_id / 通配符',
        'onUpdate:value': (value) => {
          row.entity_pattern = value || ''
        },
      }),
  },
  {
    title: '可查看',
    key: 'can_view',
    width: 90,
    render: (row) =>
      h(NSwitch, {
        value: row.can_view,
        size: 'small',
        'onUpdate:value': (value) => {
          row.can_view = value
        },
      }),
  },
  {
    title: '可控制',
    key: 'can_control',
    width: 90,
    render: (row) =>
      h(NSwitch, {
        value: row.can_control,
        size: 'small',
        'onUpdate:value': (value) => {
          row.can_control = value
        },
      }),
  },
  {
    title: '操作',
    key: 'actions',
    width: 80,
    render: (row) =>
      h(
        NButton,
        { size: 'tiny', quaternary: true, type: 'error', onClick: () => removePermissionRow(permissionRows.value.indexOf(row)) },
        { default: () => '删除' },
      ),
  },
]

const channelTagType = (adapter) => {
  if (!adapter) return 'default'
  if (adapter.connected) return 'success'
  if (adapter.error) return 'error'
  return 'warning'
}

const channelTagText = (adapter) => {
  if (!adapter) return '未启用'
  if (adapter.connected) return '已连接'
  if (adapter.error) return '连接异常'
  return adapter.running ? '连接中' : '未运行'
}

const identityColumns = [
  { title: '#', key: 'id', width: 60 },
  {
    title: '渠道',
    key: 'channel',
    width: 90,
    render: (row) => h(NTag, { size: 'small', type: 'info' }, { default: () => row.channel }),
  },
  {
    title: '渠道账号',
    key: 'external_id',
    minWidth: 200,
    render: (row) => row.external_id,
  },
  { title: '绑定成员', key: 'member_name', minWidth: 120 },
  {
    title: '会话 ID',
    key: 'chat_id',
    minWidth: 180,
    render: (row) => row.chat_id || '—',
  },
  {
    title: '启用',
    key: 'enabled',
    width: 80,
    render: (row) =>
      h(NSwitch, {
        value: row.enabled,
        size: 'small',
        'onUpdate:value': (value) => toggleIdentity(row, value),
      }),
  },
  {
    title: '操作',
    key: 'actions',
    width: 120,
    render: (row) =>
      h(NSpace, { size: 4 }, {
        default: () => [
          h(NButton, { size: 'tiny', onClick: () => openIdentity(row) }, { default: () => '编辑' }),
          h(
            NButton,
            { size: 'tiny', type: 'error', onClick: () => deleteIdentity(row) },
            { default: () => '删除' },
          ),
        ],
      }),
  },
]

const pendingColumns = [
  {
    title: '渠道',
    key: 'channel',
    width: 90,
    render: (row) => h(NTag, { size: 'small', type: 'warning' }, { default: () => row.channel }),
  },
  {
    title: '账号',
    key: 'external_id',
    minWidth: 220,
    render: (row) =>
      h('div', [
        h('div', { style: 'font-family: monospace' }, row.external_id),
        h('div', { class: 'muted', style: 'font-size: 12px' }, row.display_name || '未获取到昵称'),
      ]),
  },
  {
    title: '最近来信',
    key: 'last_text',
    minWidth: 200,
    render: (row) =>
      h('div', [
        h('div', row.last_text || '—'),
        h('div', { class: 'muted', style: 'font-size: 12px' }, `${row.count || 0} 条`),
      ]),
  },
  {
    title: '操作',
    key: 'actions',
    width: 100,
    render: (row) =>
      h(
        NButton,
        { size: 'tiny', type: 'primary', onClick: () => bindPending(row) },
        { default: () => '绑定' },
      ),
  },
]

async function toggleIdentity(row, value) {
  try {
    await api.patch(`/channels/identities/${row.id}`, { enabled: value })
    await loadChannels()
  } catch (error) {
    message.error(errorMessage(error))
  }
}

onMounted(loadAll)
</script>

<template>
  <div>
    <h2 class="page-title">配置</h2>
    <p class="page-subtitle">所有配置保存后立即生效；HA 连接变更会触发重连。</p>

    <n-alert v-if="!isAdmin" type="warning" :bordered="false">
      仅管理员可以查看和修改配置。
    </n-alert>

    <div v-else class="config-tabs">
      <n-tabs v-model:value="tab" type="line" animated>
        <n-tab-pane name="ha" tab="Home Assistant">
          <n-card size="small">
            <div class="form-grid">
              <n-form-item label="HA 地址">
                <n-input v-model:value="ha.base_url" placeholder="http://homeassistant.local:8123" />
              </n-form-item>
              <n-form-item label="长期访问令牌">
                <n-input
                  v-model:value="ha.token"
                  type="password"
                  show-password-on="click"
                  :placeholder="ha.token_set ? '已配置，留空保持不变' : '粘贴长期访问令牌'"
                />
              </n-form-item>
            </div>
            <n-space align="center" style="margin-top: 8px">
              <n-tag :type="ha.connected ? 'success' : 'warning'" size="small">
                {{ ha.connected ? '已连接' : '未连接' }}
              </n-tag>
              <n-checkbox v-model:checked="ha.test">保存前测试连接</n-checkbox>
            </n-space>
            <div class="form-actions">
              <n-button type="primary" :loading="savingFor('ha')" @click="saveHa">保存并重连</n-button>
            </div>
          </n-card>
        </n-tab-pane>

        <n-tab-pane name="llm" tab="LLM">
          <n-card size="small" title="主模型">
            <div class="form-grid">
              <n-form-item label="Provider">
                <n-space align="center" :wrap="false" style="width: 100%">
                  <n-select
                    v-model:value="llm.provider"
                    :options="providerOptions"
                    filterable
                    style="flex: 1"
                    @update:value="onProviderChange"
                  />
                  <n-tag v-if="primaryPrivacy" :type="PRIVACY_BADGES[primaryPrivacy].type" size="small">
                    {{ PRIVACY_BADGES[primaryPrivacy].text }}
                  </n-tag>
                </n-space>
              </n-form-item>
              <n-form-item label="模型名（可选预设，可手填）">
                <n-auto-complete
                  v-model:value="llm.model_name"
                  :options="primaryModelOptions"
                  placeholder="选择预设或手填模型名"
                  clearable
                />
              </n-form-item>
              <n-form-item label="API Base">
                <n-input v-model:value="llm.api_base" />
              </n-form-item>
              <n-form-item label="API Key">
                <n-input
                  v-model:value="llm.api_key"
                  type="password"
                  show-password-on="click"
                  placeholder="留空保持不变"
                />
              </n-form-item>
              <n-form-item label="Temperature">
                <n-input-number v-model:value="llm.temperature" :min="0" :max="2" :step="0.1" />
              </n-form-item>
              <n-form-item label="超时（秒）">
                <n-input-number v-model:value="llm.timeout" :min="5" :max="300" />
              </n-form-item>
              <n-form-item label="Max Tokens">
                <n-input-number v-model:value="llm.max_tokens" :min="64" :max="8192" />
              </n-form-item>
            </div>
            <n-space style="margin-top: 10px">
              <n-button size="small" @click="testLlm('primary')">测试主模型</n-button>
            </n-space>
          </n-card>

          <n-card size="small" title="备用模型（可选）" style="margin-top: 14px">
            <div class="form-grid">
              <n-form-item label="Provider">
                <n-space align="center" :wrap="false" style="width: 100%">
                  <n-select
                    v-model:value="llm.fallback_provider"
                    :options="providerOptions"
                    filterable
                    clearable
                    placeholder="不启用"
                    style="flex: 1"
                    @update:value="onFallbackProviderChange"
                  />
                  <n-tag v-if="fallbackPrivacy" :type="PRIVACY_BADGES[fallbackPrivacy].type" size="small">
                    {{ PRIVACY_BADGES[fallbackPrivacy].text }}
                  </n-tag>
                </n-space>
              </n-form-item>
              <n-form-item label="模型名（可选预设，可手填）">
                <n-auto-complete
                  v-model:value="llm.fallback_model"
                  :options="fallbackModelOptions"
                  :disabled="!llm.fallback_provider"
                  placeholder="选择预设或手填模型名"
                  clearable
                />
              </n-form-item>
              <n-form-item label="API Base">
                <n-input v-model:value="llm.fallback_api_base" :disabled="!llm.fallback_provider" />
              </n-form-item>
              <n-form-item label="API Key">
                <n-input
                  v-model:value="llm.fallback_api_key"
                  type="password"
                  show-password-on="click"
                  :disabled="!llm.fallback_provider"
                  placeholder="留空保持不变"
                />
              </n-form-item>
            </div>
            <n-space style="margin-top: 10px">
              <n-button size="small" :disabled="!llm.fallback_provider" @click="testLlm('fallback')">
                测试备用模型
              </n-button>
            </n-space>
          </n-card>

          <n-card size="small" title="数据与隐私" style="margin-top: 14px">
            <n-space vertical>
              <n-checkbox
                v-if="llmIsOnline"
                v-model:checked="llm.online_model_enabled"
              >
                启用在线模型：设备状态摘要等数据将发送至所选在线服务（D5 显式开启）
              </n-checkbox>
              <n-alert v-if="llmOverseas" type="warning" :bordered="false">
                所选 provider 为国外运营，家庭数据将出境。习惯摘要类调用（记忆抽取、主动提案）
                默认禁止走国外 provider，会自动降级到合规的备用模型或明确报错。
              </n-alert>
              <n-space align="center">
                <n-switch v-model:value="llm.allow_overseas_habit_summary" />
                <span>放行习惯摘要走国外 provider（默认关；开启即知悉习惯摘要数据出境）</span>
              </n-space>
              <span v-if="providers[llm.provider]?.notes" class="muted">
                {{ providers[llm.provider].notes }}
              </span>
            </n-space>
          </n-card>

          <div class="form-actions">
            <n-button type="primary" :loading="savingFor('llm')" @click="saveLlm">保存 LLM 配置</n-button>
            <span class="muted">模型返回的 JSON 会经过校验，失败自动重试一次并切换备用模型。</span>
          </div>
        </n-tab-pane>

        <n-tab-pane name="global" tab="全局">
          <n-card size="small">
            <n-form-item label="启用主动推理">
              <n-switch v-model:value="globalForm.active_reasoning_enabled" />
            </n-form-item>
            <div class="form-grid">
              <n-form-item label="提案超时（秒）">
                <n-input-number v-model:value="globalForm.proposal_timeout_seconds" :min="60" />
              </n-form-item>
              <n-form-item label="提案去重窗口（秒）">
                <n-input-number v-model:value="globalForm.proposal_dedupe_seconds" :min="0" />
              </n-form-item>
              <n-form-item label="反馈冷却（秒）">
                <n-input-number v-model:value="globalForm.feedback_cooldown_seconds" :min="0" />
              </n-form-item>
              <n-form-item label="连续拒绝阈值">
                <n-input-number v-model:value="globalForm.feedback_reject_threshold" :min="1" />
              </n-form-item>
              <n-form-item label="通知最小间隔（秒）">
                <n-input-number v-model:value="globalForm.notify_min_interval_seconds" :min="0" />
              </n-form-item>
              <n-form-item label="LLM 每分钟上限">
                <n-input-number v-model:value="globalForm.llm_rate_limit_per_minute" :min="1" />
              </n-form-item>
            </div>
            <h4 class="section-title">看护</h4>
            <div class="form-grid">
              <n-form-item label="影子验证（只记录不升级）">
                <n-switch v-model:value="globalForm.care_shadow_validation" />
              </n-form-item>
              <n-form-item label="自动升级">
                <n-switch v-model:value="globalForm.care_auto_escalation_enabled" />
              </n-form-item>
              <n-form-item label="独立通知通道已配置">
                <n-switch v-model:value="globalForm.care_independent_channel_configured" />
              </n-form-item>
            </div>
            <h4 class="section-title">快路径</h4>
            <n-form-item label="启用快路径">
              <n-switch v-model:value="globalForm.fast_path_enabled" />
            </n-form-item>
            <div class="form-grid">
              <n-form-item label="状态新鲜度（秒）">
                <n-input-number v-model:value="globalForm.fast_path_state_max_age_seconds" :min="1" />
              </n-form-item>
              <n-form-item label="会话指代有效期（秒）">
                <n-input-number
                  v-model:value="globalForm.fast_path_session_entity_ttl_seconds"
                  :min="10"
                />
              </n-form-item>
              <n-form-item label="最多候选数">
                <n-input-number
                  v-model:value="globalForm.fast_path_max_candidates"
                  :min="1"
                  :max="5"
                />
              </n-form-item>
              <n-form-item label="成员每分钟上限">
                <n-input-number
                  v-model:value="globalForm.fast_path_member_rate_limit_per_minute"
                  :min="1"
                />
              </n-form-item>
              <n-form-item label="语音技能">
                <n-switch v-model:value="globalForm.voice_enabled" />
              </n-form-item>
              <n-form-item label="群控动作上限">
                <n-input-number v-model:value="globalForm.voice_max_group_actions" :min="1" />
              </n-form-item>
              <n-form-item label="语音终端所在楼层">
                <n-select
                  v-model:value="globalForm.voice_terminal_floor_id"
                  :options="voiceFloorOptions"
                  clearable
                  placeholder="未设置"
                  @update:value="onTerminalFloorChange"
                />
              </n-form-item>
              <n-form-item label="语音终端所在区域">
                <n-select
                  v-model:value="globalForm.voice_terminal_area_id"
                  :options="voiceTerminalAreaOptions"
                  clearable
                  placeholder="未设置"
                />
              </n-form-item>
            </div>
            <p class="muted" style="margin-top: -6px">
              指令未说明楼层或区域时，按语音终端位置补齐；两者都未设置时只按全屋匹配。
            </p>
            <n-form-item label="语音相对调节默认步长（JSON）">
              <n-input
                v-model:value="globalForm.voice_default_steps"
                type="textarea"
                class="mono"
                :rows="5"
              />
            </n-form-item>
            <n-form-item label="防抖 debounce_seconds（JSON）">
              <n-input v-model:value="globalForm.debounce_seconds" type="textarea" class="mono" :rows="4" />
            </n-form-item>
            <n-form-item label="风暴限制 storm_limit（JSON）">
              <n-input v-model:value="globalForm.storm_limit" type="textarea" class="mono" :rows="6" />
            </n-form-item>
            <n-form-item label="数据保留 retention（JSON）">
              <n-input v-model:value="globalForm.retention" type="textarea" class="mono" :rows="5" />
            </n-form-item>
            <div class="form-actions">
              <n-button type="primary" :loading="savingFor('global')" @click="saveGlobal">保存全局设置</n-button>
            </div>
          </n-card>
        </n-tab-pane>

        <n-tab-pane name="whitelist" tab="白名单">
          <n-card size="small">
            <p class="muted" style="margin-top: 0">
              entities/services 的 allow/deny 使用通配符；param_rules 限制数值范围。保存后立即重同步 HA。
            </p>
            <n-input v-model:value="whitelistText" type="textarea" class="mono" :rows="22" />
            <div class="form-actions">
              <n-button type="primary" :loading="savingFor('whitelist')" @click="saveWhitelist">保存白名单</n-button>
            </div>
          </n-card>
        </n-tab-pane>

        <n-tab-pane name="fastpath" tab="快捷规则">
          <n-card size="small" title="试跑">
            <n-space align="center">
              <n-input
                v-model:value="fpTestText"
                placeholder="输入一句话，例如：关客厅灯"
                style="max-width: 320px"
                @keydown.enter.exact.prevent="testFastPath"
              />
              <n-button type="primary" size="small" :loading="fpTesting" @click="testFastPath">
                试跑
              </n-button>
            </n-space>
            <pre v-if="fpTestResult" class="mono test-result">{{
              JSON.stringify(fpTestResult, null, 2)
            }}</pre>
            <p class="muted" style="margin-bottom: 0">
              试跑只做解析与安全检查预览，不会执行设备动作。
            </p>
          </n-card>

          <n-card size="small" title="运行指标" style="margin-top: 14px">
            <n-space v-if="fpStats" align="center">
              <n-tag size="small" :type="fpStats.enabled ? 'success' : 'default'">
                {{ fpStats.enabled ? '已启用' : '已停用' }}
              </n-tag>
              <span>规则 {{ fpStats.rules_loaded }} 条</span>
              <span>别名 {{ fpStats.aliases_loaded }} 条</span>
              <span>p50 {{ fpStats.latency_ms?.p50 ?? 0 }} ms</span>
              <span>p95 {{ fpStats.latency_ms?.p95 ?? 0 }} ms</span>
              <n-button size="tiny" @click="loadFastPath">刷新</n-button>
            </n-space>
            <pre v-if="fpStats" class="mono">{{ JSON.stringify(fpStats.counters || {}, null, 2) }}</pre>
          </n-card>

          <n-card size="small" title="场景规则" style="margin-top: 14px">
            <div style="margin-bottom: 12px">
              <n-button type="primary" size="small" @click="openRule()">新增规则</n-button>
            </div>
            <n-data-table
              :columns="ruleColumns"
              :data="fpRules"
              :bordered="false"
              :single-line="false"
              size="small"
            />
          </n-card>

          <n-card size="small" title="实体别名" style="margin-top: 14px">
            <div style="margin-bottom: 12px">
              <n-button type="primary" size="small" @click="openAlias()">新增别名</n-button>
            </div>
            <n-data-table
              :columns="aliasColumns"
              :data="fpAliases"
              :bordered="false"
              :single-line="false"
              size="small"
            />
          </n-card>
        </n-tab-pane>

        <n-tab-pane name="autopolicy" tab="自动策略">
          <n-alert type="info" :bordered="false" style="margin-bottom: 12px">
            自动放行只作用于主动提案链路中已通过安全检查（guard）且非高风险的设备动作。命中启用中的策略时跳过人工确认直接执行；<b>高风险动作永不自动放行</b>，全部写入审计。
          </n-alert>
          <n-card size="small" title="自动放行策略">
            <div style="margin-bottom: 12px">
              <n-button type="primary" size="small" @click="openAutoPolicy">新增策略</n-button>
            </div>
            <n-data-table
              :columns="autoPolicyColumns"
              :data="autoPolicies"
              :loading="autoPolicyLoading"
              :bordered="false"
              :single-line="false"
              size="small"
            />
          </n-card>
        </n-tab-pane>

        <n-tab-pane name="voice" tab="语音词库">
          <n-card size="small" title="语音试跑">
            <n-space align="center" :wrap="true">
              <n-input
                v-model:value="voiceTestText"
                placeholder="输入一句话，例如：客厅灯亮度调到50%"
                style="max-width: 360px"
                @keydown.enter.exact.prevent="testVoice"
              />
              <n-button type="primary" size="small" :loading="voiceTesting" @click="testVoice">
                解析预览
              </n-button>
              <n-button size="small" @click="reloadVoice">重载词库</n-button>
            </n-space>
            <pre v-if="voiceTestResult" class="mono test-result">{{
              JSON.stringify(voiceTestResult, null, 2)
            }}</pre>
            <p class="muted" style="margin-bottom: 0">
              只做语义解析与安全检查预览，不会执行设备动作；没有明确目标时会交给慢思考。
            </p>
          </n-card>

          <n-card size="small" title="运行指标" style="margin-top: 14px">
            <n-space v-if="fpStats" align="center" :wrap="true">
              <n-tag size="small" :type="fpStats.voice_loaded ? 'success' : 'default'">
                {{ fpStats.voice_loaded ? '词库已加载' : '词库未加载' }}
              </n-tag>
              <span>词条 {{ fpStats.voice_entries ?? 0 }} 条</span>
              <span>命中 {{ fpStats.counters?.voice_hit ?? 0 }}</span>
              <span>澄清 {{ fpStats.counters?.voice_clarify ?? 0 }}</span>
              <span>拒绝 {{ fpStats.counters?.voice_rejected ?? 0 }}</span>
              <span>未识别 {{ fpStats.counters?.voice_none ?? 0 }}</span>
              <span>群控动作 {{ fpStats.counters?.voice_group_actions ?? 0 }}</span>
              <n-button size="tiny" @click="loadFastPath">刷新</n-button>
            </n-space>
            <p v-else class="muted" style="margin: 0">暂无指标。</p>
          </n-card>

          <n-card size="small" title="导入词库" style="margin-top: 14px">
            <n-space align="center" :wrap="true">
              <n-upload
                accept=".xlsx"
                :show-file-list="false"
                :custom-request="importVoice"
                :disabled="voiceImporting"
              >
                <n-button size="small" :loading="voiceImporting">上传 xlsx</n-button>
              </n-upload>
              <span class="muted">仅支持汇总版 xlsx，导入后自动热重载；相同文件不会重复导入。</span>
              <n-button
                tag="a"
                size="small"
                href="/api/fastpath/voice/template"
                target="_blank"
              >下载模板</n-button>
            </n-space>
            <pre v-if="voiceImportResult" class="mono test-result">{{
              JSON.stringify(voiceImportResult, null, 2)
            }}</pre>
          </n-card>

          <n-card size="small" title="词条列表" style="margin-top: 14px">
            <n-space align="center" :wrap="true" style="margin-bottom: 12px">
              <n-select
                v-model:value="voiceFilters.lexicon"
                :options="lexiconOptions"
                clearable
                placeholder="全部词库"
                style="width: 200px"
                @update:value="searchVoiceEntries"
              />
              <n-input
                v-model:value="voiceFilters.keyword"
                placeholder="搜索词条 / 别名 / 标识符"
                clearable
                style="width: 240px"
                @keydown.enter.exact.prevent="searchVoiceEntries"
              />
              <n-select
                v-model:value="voiceFilters.enabled"
                :options="[
                  { label: '全部状态', value: null },
                  { label: '启用', value: true },
                  { label: '停用', value: false },
                ]"
                placeholder="全部状态"
                style="width: 130px"
                @update:value="searchVoiceEntries"
              />
              <n-button size="small" @click="searchVoiceEntries">搜索</n-button>
              <n-button type="primary" size="small" @click="openVoiceEntry()">新增词条</n-button>
            </n-space>
            <n-data-table
              remote
              :columns="voiceEntryColumns"
              :data="voiceEntries"
              :loading="voiceEntriesLoading"
              :pagination="voicePagination"
              :bordered="false"
              :single-line="false"
              size="small"
              @update:page="onVoicePageChange"
            />
          </n-card>

          <n-card size="small" title="设备能力覆盖" style="margin-top: 14px">
            <div style="margin-bottom: 12px">
              <n-button type="primary" size="small" @click="openVoiceProfile()">
                新增覆盖
              </n-button>
            </div>
            <n-data-table
              :columns="voiceProfileColumns"
              :data="voiceProfiles"
              :bordered="false"
              :single-line="false"
              size="small"
            />
            <p class="muted" style="margin-bottom: 0">
              没有覆盖的实体按 HA 属性自动推导功能、量程与步长。
            </p>
          </n-card>

          <n-card size="small" title="群控设备列表" style="margin-top: 14px">
            <div style="margin-bottom: 12px">
              <n-button type="primary" size="small" @click="openVoiceGroup()">
                新增列表
              </n-button>
            </div>
            <n-data-table
              :columns="voiceGroupColumns"
              :data="voiceGroupLists"
              :bordered="false"
              :single-line="false"
              size="small"
            />
            <p class="muted" style="margin-bottom: 0">
              同一设备类型命中多个列表时，按区域、楼层、全屋的顺序取最具体的一个；列表内设备仍受可见性和可控性约束。
            </p>
          </n-card>
        </n-tab-pane>

        <n-tab-pane name="members" tab="成员">
          <n-card size="small">
            <div style="margin-bottom: 12px">
              <n-button type="primary" size="small" @click="openMember()">新增成员</n-button>
            </div>
            <n-data-table
              :columns="memberColumns"
              :data="members"
              :bordered="false"
              :single-line="false"
              size="small"
            />
          </n-card>
        </n-tab-pane>

        <n-tab-pane name="channels" tab="消息渠道">
          <n-card size="small" title="语音识别（飞书语音消息转文字）" style="margin-bottom: 14px">
            <template #header-extra>
              <n-button type="primary" size="small" :loading="savingFor('asr')" @click="saveAsrConfig">
                保存语音识别
              </n-button>
            </template>
            <n-form>
              <div class="form-grid">
                <n-form-item label="启用">
                  <n-switch v-model:value="asrForm.enabled" />
                </n-form-item>
                <n-form-item label="接口地址（OpenAI 兼容 /audio/transcriptions）">
                  <n-input
                    v-model:value="asrForm.api_base"
                    placeholder="例如：https://api.siliconflow.cn/v1"
                  />
                </n-form-item>
              </div>
              <div class="form-grid">
                <n-form-item label="API Key">
                  <n-input
                    v-model:value="asrForm.api_key"
                    type="password"
                    show-password-on="click"
                    :placeholder="asrForm.api_key_set ? '已保存，留空不修改' : '填语音识别服务密钥'"
                  />
                </n-form-item>
                <n-form-item label="模型">
                  <n-input
                    v-model:value="asrForm.model"
                    placeholder="例如：FunAudioLLM/SenseVoiceSmall"
                  />
                </n-form-item>
              </div>
            </n-form>
            <p class="muted" style="margin-bottom: 0">
              <template v-if="asrForm.enabled">
                已启用：在飞书里发语音即可当文字指令用。{{ asrRuntimeHint }}
              </template>
              <template v-else>
                未启用：收到语音会提示仅支持文字。兼容 SiliconFlow、Groq、阿里云百炼等 OpenAI
                风格转写接口，密钥加密保存。
              </template>
            </p>
          </n-card>

          <n-card size="small" title="飞书">
            <template #header-extra>
              <n-space size="small">
                <n-button size="small" @click="addFeishuInstance">新增应用</n-button>
                <n-button type="primary" size="small" :loading="savingFor('feishu')" @click="saveFeishuChannels">
                  保存并重连
                </n-button>
                <n-button size="small" :loading="savingFor('reloadChannels')" @click="reloadChannels">
                  重新加载
                </n-button>
              </n-space>
            </template>
            <n-alert
              v-if="!feishuInstances.length"
              type="info"
              :bordered="false"
              style="margin-bottom: 12px"
            >
              还没有接入飞书应用。点「新增应用」填入 App ID / App Secret，保存后即可收发消息。
            </n-alert>
            <n-card
              v-for="(instance, index) in feishuInstances"
              :key="index"
              size="small"
              embedded
              style="margin-bottom: 12px"
            >
              <template #header>
                <n-space align="center" size="small">
                  <span>{{ instance.remark || instance.name || `应用 ${index + 1}` }}</span>
                  <n-tag size="small" :type="instance.enabled ? 'info' : 'default'">
                    {{ instance.enabled ? '启用' : '停用' }}
                  </n-tag>
                  <n-tag
                    v-if="instance.enabled"
                    size="small"
                    :type="channelTagType(feishuRuntime(instance.name))"
                  >
                    {{ channelTagText(feishuRuntime(instance.name)) }}
                  </n-tag>
                </n-space>
              </template>
              <template #header-extra>
                <n-button size="tiny" type="error" quaternary @click="removeFeishuInstance(index)">
                  删除
                </n-button>
              </template>
              <n-form>
                <div class="form-grid">
                  <n-form-item label="备注名（应用列表展示用）">
                    <n-input
                      v-model:value="instance.remark"
                      maxlength="64"
                      placeholder="例如：主力飞书"
                    />
                  </n-form-item>
                  <n-form-item label="启用">
                    <n-switch v-model:value="instance.enabled" />
                  </n-form-item>
                </div>
                <div class="form-grid">
                  <n-form-item label="App ID">
                    <n-input v-model:value="instance.app_id" placeholder="cli_xxxxxxxxxxxx" />
                  </n-form-item>
                  <n-form-item label="App Secret">
                    <n-input
                      v-model:value="instance.app_secret"
                      type="password"
                      show-password-on="click"
                      :placeholder="instance.app_secret_set ? '已保存，留空不修改' : '填写应用密钥'"
                    />
                  </n-form-item>
                </div>
                <n-form-item label="允许主动推送（提案 / 告警）">
                  <n-switch v-model:value="instance.push_enabled" />
                </n-form-item>
              </n-form>
              <n-alert
                v-if="instance.enabled && feishuRuntime(instance.name)?.error"
                type="error"
                :bordered="false"
              >
                {{ feishuRuntime(instance.name).error }}
              </n-alert>
            </n-card>
            <p class="muted" style="margin-bottom: 0">
              使用自建应用的长连接（WebSocket）收事件，无需公网 IP。请在飞书开发者后台开启「长连接接收事件」并发布版本；应用需具备 im:message.p2p_msg:readonly、im:message:send_as_bot
              权限。先在飞书里给机器人发一条消息，账号会自动出现在下方待绑定列表。
            </p>
            <div v-if="dispatcherStats" class="form-grid" style="margin-top: 12px">
              <span class="muted">收到 {{ dispatcherStats.received }} 条</span>
              <span class="muted">处理 {{ dispatcherStats.handled }} 条</span>
              <span class="muted">未绑定 {{ dispatcherStats.unbound }} 条</span>
              <span class="muted">失败 {{ dispatcherStats.failed }} 条</span>
              <span class="muted">队列 {{ dispatcherStats.queue_size }}</span>
              <n-button size="tiny" quaternary @click="loadChannels">刷新统计</n-button>
            </div>
          </n-card>

          <n-card size="small" title="微信 ClawBot（个人微信官方插件）" style="margin-top: 14px">
            <template #header-extra>
              <n-space size="small">
                <n-button size="small" @click="addWeixinClawInstance">新增实例</n-button>
                <n-button type="primary" size="small" :loading="savingFor('weixin_claw')" @click="saveWeixinClawChannels">
                  保存并重连
                </n-button>
              </n-space>
            </template>
            <n-alert type="info" :bordered="false" style="margin-bottom: 12px">
              微信官方 ClawBot 插件通道（iLink 协议）：需微信 8.0.70+，在「我 → 设置 → 插件」
              启用微信 ClawBot 后扫码绑定。官方只支持私聊、不支持群聊，这是个人助理通道。
              先保存实例，再点「扫码登录」；登录态失效时状态会提示重新扫码。
            </n-alert>
            <n-card
              v-for="(instance, index) in weixinClawInstances"
              :key="index"
              size="small"
              embedded
              style="margin-bottom: 12px"
            >
              <template #header>
                <n-space align="center" size="small">
                  <span>{{ instance.remark || instance.name || `实例 ${index + 1}` }}</span>
                  <n-tag size="small" :type="instance.enabled ? 'info' : 'default'">
                    {{ instance.enabled ? '启用' : '停用' }}
                  </n-tag>
                  <n-tag
                    v-if="instance.enabled"
                    size="small"
                    :type="channelTagType(feishuRuntime(instance.name))"
                  >
                    {{ instance.needs_relogin ? '待扫码' : channelTagText(feishuRuntime(instance.name)) }}
                  </n-tag>
                </n-space>
              </template>
              <template #header-extra>
                <n-button size="tiny" type="error" quaternary @click="weixinClawInstances.splice(index, 1)">
                  删除
                </n-button>
              </template>
              <n-form>
                <div class="form-grid">
                  <n-form-item label="备注名">
                    <n-input v-model:value="instance.remark" maxlength="64" placeholder="例如：我的微信" />
                  </n-form-item>
                  <n-form-item label="启用">
                    <n-switch v-model:value="instance.enabled" />
                  </n-form-item>
                </div>
                <n-form-item label="允许主动推送（提案 / 告警）">
                  <n-switch v-model:value="instance.push_enabled" />
                </n-form-item>
              </n-form>
              <n-space align="center" :wrap="true">
                <n-button size="small" type="primary" @click="startWeixinLogin(instance)">
                  {{ instance.logged_in ? '重新扫码登录' : '扫码登录' }}
                </n-button>
                <span class="muted">{{ instance.login_message || (instance.logged_in ? '已登录' : '未登录') }}</span>
              </n-space>
              <div v-if="instance.login_qrcode_url" style="margin-top: 12px">
                <n-qr-code :value="instance.login_qrcode_url" :size="180" />
                <p class="muted">用手机微信扫描二维码绑定 ClawBot。</p>
              </div>
              <n-space v-if="instance.login_state === 'need_verifycode'" align="center" style="margin-top: 8px">
                <n-input
                  v-model:value="weixinVerifyCodes[instance.name]"
                  placeholder="输入手机微信显示的数字配对码"
                  style="width: 240px"
                />
                <n-button size="small" @click="submitWeixinVerifyCode(instance)">提交配对码</n-button>
              </n-space>
              <n-alert
                v-if="instance.enabled && feishuRuntime(instance.name)?.error"
                type="error"
                :bordered="false"
                style="margin-top: 8px"
              >
                {{ feishuRuntime(instance.name).error }}
              </n-alert>
            </n-card>
          </n-card>

          <n-card size="small" title="QQ 机器人" style="margin-top: 14px">
            <template #header-extra>
              <n-space size="small">
                <n-button size="small" @click="addQqInstance">新增应用</n-button>
                <n-button type="primary" size="small" :loading="savingFor('qq')" @click="saveQqChannels">
                  保存并重连
                </n-button>
              </n-space>
            </template>
            <n-card
              v-for="(instance, index) in qqInstances"
              :key="index"
              size="small"
              embedded
              style="margin-bottom: 12px"
            >
              <template #header>
                <n-space align="center" size="small">
                  <span>{{ instance.remark || instance.name || `应用 ${index + 1}` }}</span>
                  <n-tag size="small" :type="instance.enabled ? 'info' : 'default'">
                    {{ instance.enabled ? '启用' : '停用' }}
                  </n-tag>
                  <n-tag
                    v-if="instance.enabled"
                    size="small"
                    :type="channelTagType(feishuRuntime(instance.name))"
                  >
                    {{ channelTagText(feishuRuntime(instance.name)) }}
                  </n-tag>
                </n-space>
              </template>
              <template #header-extra>
                <n-button size="tiny" type="error" quaternary @click="qqInstances.splice(index, 1)">
                  删除
                </n-button>
              </template>
              <n-form>
                <div class="form-grid">
                  <n-form-item label="备注名">
                    <n-input v-model:value="instance.remark" maxlength="64" placeholder="例如：家庭 QQ 群" />
                  </n-form-item>
                  <n-form-item label="启用">
                    <n-switch v-model:value="instance.enabled" />
                  </n-form-item>
                </div>
                <div class="form-grid">
                  <n-form-item label="AppID（QQ 开放平台）">
                    <n-input v-model:value="instance.app_id" placeholder="机器人 AppID" />
                  </n-form-item>
                  <n-form-item label="AppSecret">
                    <n-input
                      v-model:value="instance.app_secret"
                      type="password"
                      show-password-on="click"
                      :placeholder="instance.app_secret_set ? '已保存，留空不修改' : '填写 AppSecret'"
                    />
                  </n-form-item>
                </div>
                <n-form-item label="允许主动推送（提案 / 告警）">
                  <n-switch v-model:value="instance.push_enabled" />
                </n-form-item>
              </n-form>
              <n-alert
                v-if="instance.enabled && feishuRuntime(instance.name)?.error"
                type="error"
                :bordered="false"
              >
                {{ feishuRuntime(instance.name).error }}
              </n-alert>
            </n-card>
            <p class="muted" style="margin-bottom: 0">
              走 QQ 开放平台官方机器人 API（WebSocket 网关收消息），支持私聊与群聊 @ 机器人，
              无需公网 IP。提案确认在 QQ 内回复「确认 #编号 / 拒绝 #编号」。
              先给机器人发一条消息，账号会出现在下方待绑定列表。
            </p>
          </n-card>

          <n-card size="small" title="企业微信（可选）" style="margin-top: 14px">
            <template #header-extra>
              <n-space size="small">
                <n-button size="small" @click="addWecomInstance">新增实例</n-button>
                <n-button type="primary" size="small" :loading="savingFor('wecom')" @click="saveWecomChannels">
                  保存并重连
                </n-button>
              </n-space>
            </template>
            <n-card
              v-for="(instance, index) in wecomInstances"
              :key="index"
              size="small"
              embedded
              style="margin-bottom: 12px"
            >
              <template #header>
                <n-space align="center" size="small">
                  <span>{{ instance.remark || instance.name || `实例 ${index + 1}` }}</span>
                  <n-tag size="small" :type="instance.enabled ? 'info' : 'default'">
                    {{ instance.enabled ? '启用' : '停用' }}
                  </n-tag>
                  <n-tag
                    v-if="instance.enabled"
                    size="small"
                    :type="channelTagType(feishuRuntime(instance.name))"
                  >
                    {{ channelTagText(feishuRuntime(instance.name)) }}
                  </n-tag>
                </n-space>
              </template>
              <template #header-extra>
                <n-button size="tiny" type="error" quaternary @click="wecomInstances.splice(index, 1)">
                  删除
                </n-button>
              </template>
              <n-form>
                <div class="form-grid">
                  <n-form-item label="备注名">
                    <n-input v-model:value="instance.remark" maxlength="64" placeholder="例如：家庭企微群" />
                  </n-form-item>
                  <n-form-item label="启用">
                    <n-switch v-model:value="instance.enabled" />
                  </n-form-item>
                </div>
                <n-form-item label="群机器人 Webhook（只发不收，推送通知到企微群）">
                  <n-input
                    v-model:value="instance.webhook_url"
                    type="password"
                    show-password-on="click"
                    :placeholder="instance.webhook_url_set ? '已保存，留空不修改' : 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...'"
                  />
                </n-form-item>
                <div class="form-grid">
                  <n-form-item label="CorpID（自建应用）">
                    <n-input v-model:value="instance.corpid" placeholder="wwxxxxxxxx" />
                  </n-form-item>
                  <n-form-item label="CorpSecret">
                    <n-input
                      v-model:value="instance.corpsecret"
                      type="password"
                      show-password-on="click"
                      :placeholder="instance.corpsecret_set ? '已保存，留空不修改' : '填写应用 Secret'"
                    />
                  </n-form-item>
                </div>
                <div class="form-grid">
                  <n-form-item label="AgentId">
                    <n-input v-model:value="instance.agent_id" placeholder="1000002" />
                  </n-form-item>
                  <n-form-item label="回调 Token">
                    <n-input
                      v-model:value="instance.callback_token"
                      type="password"
                      show-password-on="click"
                      :placeholder="instance.callback_token_set ? '已保存，留空不修改' : '回调配置的 Token'"
                    />
                  </n-form-item>
                </div>
                <n-form-item label="EncodingAESKey（43 字符）">
                  <n-input
                    v-model:value="instance.encoding_aes_key"
                    type="password"
                    show-password-on="click"
                    :placeholder="instance.encoding_aes_key_set ? '已保存，留空不修改' : '回调配置的 EncodingAESKey'"
                  />
                </n-form-item>
                <n-form-item label="允许主动推送（提案 / 告警）">
                  <n-switch v-model:value="instance.push_enabled" />
                </n-form-item>
              </n-form>
              <n-alert
                v-if="instance.enabled && feishuRuntime(instance.name)?.error"
                type="error"
                :bordered="false"
              >
                {{ feishuRuntime(instance.name).error }}
              </n-alert>
            </n-card>
            <p class="muted" style="margin-bottom: 0">
              群机器人 webhook 只发不收，无需公网地址。自建应用双向收消息需要回调 URL
              公网可达：在企微管理后台把回调地址填为
              「https://你的域名{{ wecomInstances[0]?.callback_path || '/api/channels/wecom/callback/wecom' }}」，
              并与上方 Token / EncodingAESKey 保持一致；没有公网入口时只用群机器人推送即可。
              个人微信请用上方微信 ClawBot，不要使用非官方 hook（封号风险）。
            </p>
          </n-card>

          <n-card v-if="pendingAccounts.length" size="small" title="待绑定账号" style="margin-top: 14px">
            <template #header-extra>
              <n-button size="tiny" @click="loadChannels">刷新</n-button>
            </template>
            <n-alert type="warning" :bordered="false" style="margin-bottom: 12px">
              这些账号发来消息但还没有绑定成员，所以收不到回复。点「绑定」选一位成员即可。
            </n-alert>
            <n-data-table
              :columns="pendingColumns"
              :data="pendingAccounts"
              :bordered="false"
              :single-line="false"
              size="small"
            />
          </n-card>

          <n-card size="small" title="账号绑定" style="margin-top: 14px">
            <div style="margin-bottom: 12px">
              <n-button type="primary" size="small" @click="openNewIdentity()">新增绑定</n-button>
              <span v-if="pendingAccounts.length" class="muted" style="margin-left: 10px">
                已自动带出最近发消息的账号
              </span>
            </div>
            <n-data-table
              :columns="identityColumns"
              :data="channelIdentities"
              :bordered="false"
              :single-line="false"
              size="small"
            />
            <p class="muted" style="margin-bottom: 0">
              渠道账号（飞书 open_id / QQ openid / 企业微信 userid / 微信用户 ID）绑定到成员后，才能通过该渠道下发指令；未绑定账号不会执行任何指令。权限、风控与审计沿用成员本身的设置。
            </p>
          </n-card>
        </n-tab-pane>

        <n-tab-pane name="rag" tab="常识库(RAG)">
          <n-card size="small" title="Embedding 设置">
            <template #header-extra>
              <n-button type="primary" size="small" :loading="savingFor('embedding')" @click="saveEmbedding">
                保存设置
              </n-button>
            </template>
            <n-form>
              <div class="form-grid">
                <n-form-item label="启用">
                  <n-switch v-model:value="embeddingForm.enabled" />
                </n-form-item>
                <n-form-item label="召回数量 Top K">
                  <n-input-number v-model:value="embeddingForm.top_k" :min="1" :max="10" />
                </n-form-item>
              </div>
              <div class="form-grid">
                <n-form-item label="相关度阈值 Min Score">
                  <n-input-number
                    v-model:value="embeddingForm.min_score"
                    :min="0"
                    :max="1"
                    :step="0.05"
                  />
                </n-form-item>
                <n-form-item label="超时（秒）">
                  <n-input-number v-model:value="embeddingForm.timeout" :min="1" :max="60" />
                </n-form-item>
              </div>
              <template v-if="!embeddingShared">
                <div class="form-grid">
                  <n-form-item label="服务商">
                    <n-space align="center" :wrap="false" style="width: 100%">
                      <n-select
                        v-model:value="embeddingForm.provider"
                        :options="embeddingProviderOptions"
                        filterable
                        style="flex: 1"
                        @update:value="onEmbeddingProviderChange"
                      />
                      <n-tag v-if="embeddingPrivacy" :type="PRIVACY_BADGES[embeddingPrivacy].type" size="small">
                        {{ PRIVACY_BADGES[embeddingPrivacy].text }}
                      </n-tag>
                    </n-space>
                  </n-form-item>
                  <n-form-item label="模型">
                    <n-input
                      v-model:value="embeddingForm.model"
                      placeholder="embo-01 / nomic-embed-text"
                    />
                  </n-form-item>
                </div>
                <div class="form-grid">
                  <n-form-item label="接口地址 API Base">
                    <n-input
                      v-model:value="embeddingForm.api_base"
                      placeholder="例：https://api.minimax.cn/v1"
                    />
                  </n-form-item>
                  <n-form-item label="API Key">
                    <n-input
                      v-model:value="embeddingForm.api_key"
                      type="password"
                      show-password-on="click"
                      :placeholder="embeddingForm.api_key ? '已保存，留空不修改' : '填语义向量服务密钥'"
                    />
                  </n-form-item>
                </div>
              </template>
            </n-form>
            <n-space align="center" :wrap="true">
              <n-button
                size="small"
                :loading="embeddingTesting"
                :disabled="embeddingShared"
                @click="testEmbedding"
              >
                测试连接
              </n-button>
              <n-button
                v-if="embeddingShared"
                size="small"
                type="primary"
                tertiary
                @click="embeddingLeaveShared"
              >
                单独配置
              </n-button>
              <n-button
                v-else
                size="small"
                type="primary"
                tertiary
                @click="embeddingSwitchToShared"
              >
                共用 LLM
              </n-button>
              <span class="muted">
                向量服务商随主 LLM 注册表派生（无向量服务的厂商不在列表）；测试会发送 1 次 embedding 调用。
              </span>
            </n-space>
            <n-alert
              v-if="embeddingShared && !primaryHasEmbedding"
              type="warning"
              :bordered="false"
              style="margin: 10px 0 8px"
            >
              当前主 LLM 的 provider 没有向量服务，共用模式下 embedding 不可用；
              请点击「单独配置」选择带向量模型的服务商（如通义、智谱、OpenAI、本地 Ollama）。
            </n-alert>
            <n-alert
              v-else-if="embeddingShared"
              type="success"
              :bordered="false"
              style="margin: 10px 0 8px"
            >
              已共用主 LLM：服务商、模型、接口地址与密钥全部跟随主 LLM 配置，改主 LLM 即自动联动，
              无需单独设置。如需单独使用不同的向量服务，点击「单独配置」自行填写。
            </n-alert>
            <p class="muted" style="margin-bottom: 0">
              <template v-if="embeddingForm.enabled">已启用：主动流与对话慢路径会按语义检索常识。</template>
              <template v-else>未启用：不会产生 embedding 调用，语义召回功能关闭。</template>
            </p>
          </n-card>

          <n-card size="small" title="自动积累" style="margin-top: 14px">
            <template #header-extra>
              <n-button type="primary" size="small" :loading="savingFor('accumulation')" @click="saveAccumulation">
                保存设置
              </n-button>
            </template>
            <n-form>
              <div class="form-grid">
                <n-form-item label="启用">
                  <n-switch v-model:value="accumulationForm.enabled" />
                </n-form-item>
                <n-form-item label="每日聚合时间">
                  <n-time-picker
                    v-model:formatted-value="accumulationForm.daily_time"
                    value-format="HH:mm"
                    format="HH:mm"
                    style="width: 140px"
                  />
                </n-form-item>
              </div>
              <div class="form-grid">
                <n-form-item label="对话最低置信度">
                  <n-input-number
                    v-model:value="accumulationForm.chat_min_confidence"
                    :min="0"
                    :max="1"
                    :step="0.05"
                  />
                </n-form-item>
                <n-form-item label="反馈累积阈值">
                  <n-input-number
                    v-model:value="accumulationForm.feedback_accumulate_threshold"
                    :min="1"
                  />
                </n-form-item>
              </div>
              <div class="form-grid">
                <n-form-item label="单次提案上限">
                  <n-input-number v-model:value="accumulationForm.proposal_cap" :min="1" :max="50" />
                </n-form-item>
                <n-form-item label="提案有效期（小时）">
                  <n-input-number v-model:value="accumulationForm.expire_hours" :min="1" :max="168" />
                </n-form-item>
              </div>
              <div class="form-grid">
                <n-form-item label="确认人">
                  <n-select
                    v-model:value="accumulationForm.confirm_member_id"
                    :options="memberOptions"
                    placeholder="不指定（不发飞书推送）"
                    clearable
                  />
                </n-form-item>
              </div>
            </n-form>
            <p class="muted" style="margin-bottom: 0">
              从对话高置信偏好（置信度 ≥ 阈值）与反复被确认的动作中挑选候选，每天到点汇成一条确认提案；
              只有你在「提案」页或飞书卡片确认后才会写入常识库，确认列表在「提案」页查看。
              默认关闭，打开后当天到点即生效。
            </p>
          </n-card>

          <n-card size="small" title="常识条目" style="margin-top: 14px">
            <p v-if="ragStatus" class="muted" style="margin: 0 0 10px">
              常识库状态：{{ ragStatus.enabled ? '已启用' : '未启用' }}，
              共 {{ ragStatus.total }} 条（启用 {{ ragStatus.enabled_count }} 条），
              向量维度 {{ ragStatus.embedding_dim }}，模型 {{ ragStatus.provider }} · {{ ragStatus.model }}
              <template v-if="ragStatus.last_embed_error">
                ；最近错误：{{ ragStatus.last_embed_error }}
              </template>
            </p>
            <n-space align="center" :wrap="true" style="margin-bottom: 12px">
              <n-input
                v-model:value="ragKeyword"
                placeholder="搜索标题 / 内容 / 标签"
                clearable
                style="width: 240px"
                @keydown.enter.exact.prevent="searchRagEntries"
              />
              <n-select
                v-model:value="ragEnabledFilter"
                :options="[
                  { label: '全部状态', value: null },
                  { label: '启用', value: true },
                  { label: '停用', value: false },
                ]"
                placeholder="全部状态"
                style="width: 130px"
                @update:value="searchRagEntries"
              />
              <n-button size="small" @click="searchRagEntries">搜索</n-button>
              <n-button type="primary" size="small" @click="openRagEntry()">新增条目</n-button>
            </n-space>
            <n-data-table
              remote
              :columns="ragEntryColumns"
              :data="ragEntries"
              :loading="ragLoading"
              :pagination="ragPagination"
              :row-key="(row) => row.id"
              :bordered="false"
              :single-line="false"
              size="small"
              @update:page="onRagPageChange"
            />
            <p class="muted" style="margin-top: 12px; margin-bottom: 0">
              存非结构化的家庭规则自然语言，比如「冬天洗澡前十分钟开暖气」；按语义召回，不打标签也能命中。
            </p>
          </n-card>

          <n-card size="small" title="试跑召回" style="margin-top: 14px">
            <n-space align="center" :wrap="true">
              <n-input
                v-model:value="ragTestText"
                placeholder="输入一句话，例如：主人在洗澡"
                style="max-width: 360px"
                @keydown.enter.exact.prevent="runRagTest"
              />
              <n-button type="primary" size="small" :loading="ragTesting" @click="runRagTest">
                试跑召回
              </n-button>
            </n-space>
            <pre v-if="ragTestResult" class="mono test-result">{{
              JSON.stringify(ragTestResult, null, 2)
            }}</pre>
            <p class="muted" style="margin-bottom: 0">
              只做语义检索预览，不会执行任何动作；试跑会消耗 embedding 调用。
            </p>
          </n-card>
        </n-tab-pane>
      </n-tabs>
    </div>

    <n-modal v-model:show="memberModal" preset="card" style="width: 460px" title="成员">
      <n-form>
        <n-form-item v-if="!memberForm.id" label="用户名">
          <n-input v-model:value="memberForm.username" />
        </n-form-item>
        <n-form-item label="密码">
          <n-input
            v-model:value="memberForm.password"
            type="password"
            show-password-on="click"
            :placeholder="memberForm.id ? '留空不修改' : '至少 8 位'"
          />
        </n-form-item>
        <n-form-item label="显示名">
          <n-input v-model:value="memberForm.display_name" />
        </n-form-item>
        <n-form-item label="角色">
          <n-select
            v-model:value="memberForm.role"
            :options="[
              { label: '成员', value: 'member' },
              { label: '管理员', value: 'admin' },
            ]"
          />
        </n-form-item>
        <n-form-item label="通知服务">
          <n-input v-model:value="memberForm.notify_service" placeholder="notify.mobile_app_xxx" />
        </n-form-item>
        <n-form-item v-if="memberForm.id" label="启用">
          <n-switch v-model:value="memberForm.enabled" />
        </n-form-item>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button @click="memberModal = false">取消</n-button>
          <n-button type="primary" @click="saveMember">保存</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal
      v-model:show="permissionModal"
      preset="card"
      style="width: 720px"
      :title="`设备权限 · ${permissionMember?.display_name || permissionMember?.username || ''}`"
    >
      <n-alert type="info" :bordered="false" style="margin-bottom: 12px">
        普通成员默认看不到任何设备，未授权时对话里会说「没有找到设备」。用通配符
        <code>*</code> 表示全部，例如 <code>light.*</code> 表示所有灯。
      </n-alert>
      <n-space style="margin-bottom: 12px">
        <n-button size="small" @click="applyPermissionPreset({ pattern: '*', can_control: false })">
          全部设备可查看
        </n-button>
        <n-button size="small" @click="applyPermissionPreset({ pattern: '*', can_control: true })">
          全部设备可控制
        </n-button>
        <n-button size="small" @click="applyPermissionPreset({ pattern: 'light.*', can_control: true })">
          所有灯可控
        </n-button>
        <n-button size="small" type="primary" @click="addPermissionRow()">新增规则</n-button>
      </n-space>
      <n-data-table
        :columns="permissionColumns"
        :data="permissionRows"
        :bordered="false"
        :single-line="false"
        size="small"
      />
      <p class="muted" style="margin: 10px 0 0">
        只能看到「快捷规则 → 语音词库」里已收录的可控设备；其它设备请直接输入 entity_id。
      </p>
      <template #footer>
        <n-space justify="end">
          <n-button @click="permissionModal = false">取消</n-button>
          <n-button type="primary" :loading="permissionSaving" @click="savePermissions">
            保存
          </n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal v-model:show="identityModal" preset="card" style="width: 480px" title="渠道绑定">
      <n-form>
        <n-form-item label="渠道">
          <n-select
            v-model:value="identityForm.channel"
            :disabled="Boolean(identityForm.id)"
            :options="feishuChannelOptions.length ? feishuChannelOptions : [{ label: '飞书', value: 'feishu' }]"
          />
        </n-form-item>
        <n-form-item label="渠道账号 ID">
          <n-select
            v-model:value="identityForm.external_id"
            :disabled="Boolean(identityForm.id)"
            filterable
            tag
            :options="accountOptions"
            :placeholder="accountOptions.length ? '选择发过消息的账号' : '还没有账号发过消息'"
          />
          <template #feedback>
            <span class="muted">
              列表里是这个应用收到过消息的账号（ou_ 开头）。还没有的话，先在飞书里给机器人发一条消息，再回来点「刷新」。
            </span>
          </template>
        </n-form-item>
        <n-form-item label="绑定成员">
          <n-select
            v-model:value="identityForm.member_id"
            :options="memberOptions"
            filterable
            placeholder="选择家庭成员"
          />
        </n-form-item>
        <n-form-item label="会话 ID（可留空）">
          <n-input
            v-model:value="identityForm.chat_id"
            placeholder="留空则收到第一条消息后自动记录"
          />
        </n-form-item>
        <n-form-item label="显示名（备注）">
          <n-input v-model:value="identityForm.display_name" />
        </n-form-item>
        <n-form-item label="启用">
          <n-switch v-model:value="identityForm.enabled" />
        </n-form-item>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button @click="identityModal = false">取消</n-button>
          <n-button type="primary" :loading="savingFor('identity')" @click="saveIdentity">保存</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal v-model:show="autoPolicyModal" preset="card" style="width: 560px" title="新增自动放行策略">
      <n-form>
        <n-form-item label="事件类型">
          <n-select
            v-model:value="autoPolicyForm.event_type"
            :options="[
              { label: 'state_changed（状态变化）', value: 'state_changed' },
              { label: 'active.reasoned（主动推理）', value: 'active.reasoned' },
            ]"
          />
        </n-form-item>
        <div class="form-grid">
          <n-form-item label="服务(domain)">
            <n-input v-model:value="autoPolicyForm.domain" placeholder="例如：light / switch / lock" />
          </n-form-item>
          <n-form-item label="服务动作(service)">
            <n-input v-model:value="autoPolicyForm.service" placeholder="例如：turn_on" />
          </n-form-item>
        </div>
        <n-form-item label="实体 ID（可选）">
          <n-input v-model:value="autoPolicyForm.entity_id" placeholder="例如：light.living（留空则匹配该服务全部实体）" />
        </n-form-item>
        <n-form-item label="参数（可选，JSON 对象）">
          <n-input
            v-model:value="autoPolicyForm.dataText"
            type="textarea"
            class="mono"
            :rows="3"
            placeholder='{"brightness_pct": 50}'
          />
        </n-form-item>
        <n-form-item label="启用">
          <n-switch v-model:value="autoPolicyForm.enabled" />
        </n-form-item>
        <p class="muted" style="margin-bottom: 0">
          保存后将按服务、实体、参数精确计算 SHA1 签名匹配；参数留空表示不限定参数。事件类型须与真实链路一致，否则不会命中。
        </p>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button @click="autoPolicyModal = false">取消</n-button>
          <n-button type="primary" @click="saveAutoPolicy">保存</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal v-model:show="ruleModal" preset="card" style="width: 560px" title="快捷规则">
      <n-form>
        <n-form-item label="名称">
          <n-input v-model:value="ruleForm.name" placeholder="例如：回家模式" />
        </n-form-item>
        <n-form-item label="触发词（每行一个，也可逗号分隔）">
          <n-input
            v-model:value="ruleForm.phrasesText"
            type="textarea"
            :rows="3"
            placeholder="我回家了&#10;到家了"
          />
        </n-form-item>
        <n-form-item label="动作（JSON 数组）">
          <n-input
            v-model:value="ruleForm.actionsText"
            type="textarea"
            class="mono"
            :rows="9"
            placeholder='[{"domain":"light","service":"turn_on","target":{"type":"domain_all","domain":"light"}}]'
          />
        </n-form-item>
        <n-form-item label="回复模板（可选，支持 {count}）">
          <n-input v-model:value="ruleForm.reply_template" placeholder="已执行回家模式。" />
        </n-form-item>
        <div class="form-grid">
          <n-form-item label="优先级">
            <n-input-number v-model:value="ruleForm.priority" :min="0" :max="1000" />
          </n-form-item>
          <n-form-item label="启用">
            <n-switch v-model:value="ruleForm.enabled" />
          </n-form-item>
        </div>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button @click="ruleModal = false">取消</n-button>
          <n-button type="primary" @click="saveRule">保存</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal
      v-model:show="versionModal"
      preset="card"
      style="width: 720px"
      :title="`历史版本 · ${versionRule?.name || ''}`"
    >
      <n-data-table
        :columns="versionColumns"
        :data="versionItems"
        :loading="versionLoading"
        :bordered="false"
        :single-line="false"
        size="small"
      />
      <p v-if="!versionLoading && !versionItems.length" class="muted" style="margin: 10px 0 0">
        暂无历史版本。
      </p>
      <template v-if="versionDiff">
        <n-divider style="margin: 14px 0 10px" />
        <div class="form-grid">
          <span class="muted">名称：{{ versionDiff.name }}</span>
          <span class="muted">优先级：{{ versionDiff.priority }}</span>
          <span class="muted">
            状态：
            <n-tag size="small" :type="versionDiff.enabled ? 'success' : 'default'">
              {{ versionDiff.enabled ? '启用' : '停用' }}
            </n-tag>
          </span>
        </div>
        <p style="margin: 6px 0 2px"><b>触发词：</b></p>
        <p class="mono" style="margin: 0 0 8px">{{ versionDiff.phrases.join('、') || '—' }}</p>
        <p style="margin: 6px 0 2px"><b>动作：</b></p>
        <pre class="mono" style="margin: 0 0 8px">{{ JSON.stringify(versionDiff.actions, null, 2) }}</pre>
        <p style="margin: 6px 0 2px"><b>回复模板：</b></p>
        <p class="mono" style="margin: 0">{{ versionDiff.reply_template || '—' }}</p>
      </template>
      <template #footer>
        <n-space justify="end">
          <n-button @click="versionModal = false">关闭</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal v-model:show="aliasModal" preset="card" style="width: 480px" title="实体别名">
      <n-form>
        <n-form-item label="实体 ID">
          <n-input v-model:value="aliasForm.entity_id" placeholder="light.living_room" />
        </n-form-item>
        <n-form-item label="别名">
          <n-input v-model:value="aliasForm.alias" placeholder="客厅主灯" />
        </n-form-item>
        <n-form-item label="显示名">
          <n-input v-model:value="aliasForm.display_name" placeholder="客厅主灯" />
        </n-form-item>
        <n-form-item label="HA 区域 ID（可选）">
          <n-input v-model:value="aliasForm.area_id" placeholder="living_room" />
        </n-form-item>
        <n-form-item label="允许控制">
          <n-switch v-model:value="aliasForm.can_control" />
        </n-form-item>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button @click="aliasModal = false">取消</n-button>
          <n-button type="primary" @click="saveAlias">保存</n-button>
        </n-space>
      </template>
    </n-modal>
    <n-modal v-model:show="voiceEntryModal" preset="card" style="width: 520px" title="语音词条">
      <n-form>
        <n-form-item label="词库">
          <n-select
            v-model:value="voiceEntryForm.lexicon"
            :options="lexiconOptions"
            :disabled="Boolean(voiceEntryForm.id)"
          />
        </n-form-item>
        <n-form-item label="词条名">
          <n-input v-model:value="voiceEntryForm.term" />
        </n-form-item>
        <n-form-item
          :label="voiceEntryForm.id ? '别名（可多个）' : '别名'"
        >
          <n-dynamic-tags
            v-model:value="voiceEntryForm.aliases"
            :max="30"
            placeholder="输入后回车添加别名"
          />
        </n-form-item>
        <n-form-item label="标识符（canonical）">
          <n-input v-model:value="voiceEntryForm.canonical" placeholder="brightness / 90% / on" />
        </n-form-item>
        <n-form-item label="推断功能（逗号分隔）">
          <n-input
            v-model:value="voiceEntryForm.functionsText"
            placeholder="brightness, colorTempKelvin"
          />
        </n-form-item>
        <div class="form-grid">
          <n-form-item label="单位">
            <n-input v-model:value="voiceEntryForm.unit" placeholder="% / ° / K / 档" />
          </n-form-item>
          <n-form-item label="数值">
            <n-input-number v-model:value="voiceEntryForm.numericValue" clearable />
          </n-form-item>
        </div>
        <p v-if="voiceEntryForm.id && voiceEntryForm.entryType !== 2" class="muted">
          系统词条只能启停，不能修改字段或删除。
        </p>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button @click="voiceEntryModal = false">取消</n-button>
          <n-button type="primary" @click="saveVoiceEntry">保存</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal
      v-model:show="voiceProfileModal"
      preset="card"
      style="width: 560px"
      title="设备能力覆盖"
    >
      <n-form>
        <n-form-item label="实体 ID">
          <n-input
            v-model:value="voiceProfileForm.entity_id"
            :disabled="voiceProfileForm.editing"
            placeholder="light.living_room"
          />
        </n-form-item>
        <n-form-item label="设备类型（留空自动识别）">
          <n-input v-model:value="voiceProfileForm.device_type" placeholder="light / AC / coverCurtain" />
        </n-form-item>
        <n-form-item label="功能覆盖（JSON）">
          <n-input
            v-model:value="voiceProfileForm.functionsText"
            type="textarea"
            class="mono"
            :rows="4"
          />
        </n-form-item>
        <n-form-item label="步长覆盖（JSON）">
          <n-input
            v-model:value="voiceProfileForm.stepsText"
            type="textarea"
            class="mono"
            :rows="4"
          />
        </n-form-item>
        <n-form-item label="量程覆盖（JSON）">
          <n-input
            v-model:value="voiceProfileForm.rangesText"
            type="textarea"
            class="mono"
            :rows="4"
            placeholder='{"brightness": [1, 100]}'
          />
        </n-form-item>
        <n-form-item label="启用">
          <n-switch v-model:value="voiceProfileForm.enabled" />
        </n-form-item>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button @click="voiceProfileModal = false">取消</n-button>
          <n-button type="primary" @click="saveVoiceProfile">保存</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal
      v-model:show="voiceGroupModal"
      preset="card"
      style="width: 600px"
      title="群控设备列表"
    >
      <n-form>
        <n-form-item label="列表名称">
          <n-input v-model:value="voiceGroupForm.name" placeholder="例如：客厅主灯组" />
        </n-form-item>
        <n-form-item label="设备类型">
          <n-select
            v-model:value="voiceGroupForm.device_type"
            :options="voiceTypeOptions"
            filterable
            @update:value="onGroupTypeChange"
          />
        </n-form-item>
        <div class="form-grid">
          <n-form-item label="楼层（不限留空）">
            <n-select
              v-model:value="voiceGroupForm.floor_id"
              :options="voiceFloorOptions"
              clearable
              placeholder="不限"
              @update:value="onGroupFloorChange"
            />
          </n-form-item>
          <n-form-item label="区域（不限留空）">
            <n-select
              v-model:value="voiceGroupForm.area_id"
              :options="voiceGroupAreaOptions"
              clearable
              placeholder="不限"
            />
          </n-form-item>
        </div>
        <n-form-item label="设备">
          <n-select
            v-model:value="voiceGroupForm.entity_ids"
            :options="voiceGroupEntityOptions"
            multiple
            filterable
            placeholder="选择参与群控的设备"
          />
        </n-form-item>
        <n-form-item label="启用">
          <n-switch v-model:value="voiceGroupForm.enabled" />
        </n-form-item>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button @click="voiceGroupModal = false">取消</n-button>
          <n-button type="primary" @click="saveVoiceGroup">保存</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal v-model:show="ragModal" preset="card" style="width: 600px" title="常识条目">
      <n-form>
        <n-form-item label="标题">
          <n-input v-model:value="ragForm.title" maxlength="128" placeholder="例如：洗澡前开暖气" />
        </n-form-item>
        <n-form-item label="范围">
          <n-select
            v-model:value="ragForm.member_id"
            :options="memberOptions"
            clearable
            placeholder="全局（所有成员可见）"
          />
        </n-form-item>
        <n-form-item label="标签（逗号分隔）">
          <n-input v-model:value="ragForm.tags" maxlength="128" placeholder="例如：浴室, 取暖" />
        </n-form-item>
        <n-form-item label="内容">
          <n-input
            v-model:value="ragForm.content"
            type="textarea"
            maxlength="4000"
            :autosize="{ minRows: 5, maxRows: 12 }"
            placeholder="用一句话描述这条家庭规则，例如：冬天洗澡前十分钟打开暖气预热，水温不要开太高。"
          />
        </n-form-item>
        <n-form-item label="启用">
          <n-switch v-model:value="ragForm.enabled" />
        </n-form-item>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button @click="ragModal = false">取消</n-button>
          <n-button type="primary" :loading="ragSaving" @click="saveRagEntry">保存</n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>
