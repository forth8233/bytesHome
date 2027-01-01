<script setup>
import { computed, h, onMounted, ref } from 'vue'
import { NTag, useMessage } from 'naive-ui'

import api, { errorMessage } from '../api'
import { formatTime, pretty } from '../utils'

const message = useMessage()

const health = ref(null)
const healthLoading = ref(false)
const healthError = ref('')

const auditItems = ref([])
const auditPage = ref(1)
const auditPageSize = 50
const auditLoading = ref(false)
const auditError = ref('')
const careEventId = ref('')
const careAcking = ref(false)
async function ackCare() {
  if (!careEventId.value.trim()) return
  careAcking.value = true
  try {
    await api.post(`/safety/${encodeURIComponent(careEventId.value.trim())}/ack`)
    message.success('已认领看护事件，升级链已停止')
    careEventId.value = ''
  } catch (error) {
    message.error(errorMessage(error))
  } finally {
    careAcking.value = false
  }
}

const okTag = (ok) =>
  h(NTag, { size: 'small', type: ok ? 'success' : 'error' }, {
    default: () => (ok ? '正常' : '异常'),
  })

const auditColumns = [
  {
    title: '时间',
    key: 'created_at',
    width: 170,
    render: (row) => formatTime(row.created_at),
  },
  { title: '动作', key: 'action', width: 220, ellipsis: { tooltip: true } },
  { title: '对象', key: 'target', width: 180, ellipsis: { tooltip: true } },
  {
    title: '成员',
    key: 'member_id',
    width: 70,
    render: (row) => (row.member_id == null ? '—' : `#${row.member_id}`),
  },
  { title: 'IP', key: 'ip', width: 120, render: (row) => row.ip || '—' },
  {
    title: '明细',
    key: 'detail',
    minWidth: 240,
    ellipsis: { tooltip: true },
    render: (row) => {
      const detail = row.detail
      if (!detail || (typeof detail === 'object' && !Object.keys(detail).length)) return '—'
      return typeof detail === 'object' ? pretty(detail) : String(detail)
    },
  },
]

const auditTotal = ref(0)
const auditHasNext = computed(() => auditPage.value * auditPageSize < auditTotal.value)

async function loadHealth() {
  healthLoading.value = true
  healthError.value = ''
  try {
    const { data } = await api.get('/health/components')
    health.value = data
  } catch (error) {
    healthError.value = errorMessage(error)
  } finally {
    healthLoading.value = false
  }
}

async function loadAudit(page = auditPage.value) {
  auditLoading.value = true
  auditError.value = ''
  try {
    const { data } = await api.get('/audit/log', {
      params: { page, page_size: auditPageSize },
    })
    auditItems.value = data.items || []
    auditTotal.value = data.total ?? auditItems.value.length
    auditPage.value = page
  } catch (error) {
    auditError.value = errorMessage(error)
  } finally {
    auditLoading.value = false
  }
}

function refreshAll() {
  loadHealth()
  loadAudit()
}

onMounted(refreshAll)
</script>

<template>
  <div>
    <h2 class="page-title">审计与健康</h2>
    <p class="page-subtitle">只读查看各组件连通状态和审计日志；不展示密钥，不提供修改入口。</p>

    <n-space style="margin-bottom: 14px" align="center">
      <n-button :loading="healthLoading || auditLoading" @click="refreshAll">刷新</n-button>
    </n-space>

    <n-card class="section-card" size="small" title="组件状态">
      <n-alert v-if="healthError" type="error" title="组件状态加载失败">
        {{ healthError }}
        <n-button size="small" style="margin-left: 10px" @click="loadHealth">重试</n-button>
      </n-alert>
      <n-spin v-else :show="healthLoading">
        <template v-if="health">
          <div class="health-grid">
            <div class="health-item">
              <strong>数据库</strong>
              <n-tag size="small" :type="health.database?.ok ? 'success' : 'error'">
                {{ health.database?.ok ? '正常' : '异常' }}
              </n-tag>
            </div>
            <div class="health-item">
              <strong>Home Assistant</strong>
              <n-tag size="small" :type="health.ha?.connected ? 'success' : 'error'">
                {{ health.ha?.connected ? '已连接' : '未连接' }}
              </n-tag>
              <span class="muted">缓存实体 {{ health.ha?.cached_entities ?? 0 }}</span>
              <span v-if="health.ha?.last_snapshot_at" class="muted">
                最近快照 {{ formatTime(health.ha.last_snapshot_at) }}
              </span>
              <span v-if="health.ha?.last_error" class="error-text">
                {{ health.ha.last_error }}
              </span>
            </div>
            <div class="health-item">
              <strong>大模型</strong>
              <n-tag size="small" :type="health.llm?.configured ? 'success' : 'error'">
                {{ health.llm?.configured ? '已配置' : '未配置' }}
              </n-tag>
              <span class="muted">{{ health.llm?.provider || '—' }} · {{ health.llm?.model_name || '—' }}</span>
              <span class="muted">隐私等级 {{ health.llm?.privacy || '—' }}</span>
              <span class="muted">
                备用模型 {{ health.llm?.fallback_configured ? '已配置' : '未配置' }}
              </span>
              <span class="muted">
                在线模型开关 {{ health.llm?.online_model_enabled ? '开' : '关' }}
              </span>
            </div>
            <div class="health-item">
              <strong>执行与授权</strong>
              <span class="muted">L1 直通 {{ health.m0?.l1_enabled ? '开' : '关' }}</span>
              <span class="muted">
                主动管理 {{ health.control?.paused ? '已暂停' : '运行中' }}
              </span>
              <span class="muted">
                看护独立通道 {{ health.channels?.care_independent_configured ? '已配置' : '未配置' }}
              </span>
              <span class="muted">
                看护自动升级 {{ health.channels?.care_auto_escalation_enabled ? '开' : '关' }}
              </span>
            </div>
            <div class="health-item">
              <strong>事件与记忆</strong>
              <span class="muted">缓存实体 {{ health.ha?.cached_entities ?? 0 }}</span>
              <span v-if="health.space_memory?.recorded != null" class="muted">
                空间记忆 记录 {{ health.space_memory.recorded }} / 失败{{ health.space_memory.failed ?? 0 }}
              </span>
              <span class="muted">
                主动推理统计 {{ Object.keys(health.reasoner || {}).length ? pretty(health.reasoner) : '暂无' }}
              </span>
            </div>
            <div class="health-item">
              <strong>宿主机时钟</strong>
              <n-tag
                size="small"
                :type="health.clock?.status === 'ok' ? 'success' : health.clock?.status === 'drift' ? 'error' : 'warning'"
              >
                {{ health.clock?.status === 'ok' ? '正常' : health.clock?.status === 'drift' ? '偏差过大' : '未校验' }}
              </n-tag>
              <span v-if="health.clock?.offset_seconds != null" class="muted">
                与网络时间偏差 {{ health.clock.offset_seconds }} 秒
                （阈值 {{ health.clock.threshold_seconds ?? 60 }} 秒）
              </span>
              <span v-if="health.clock?.source" class="muted">来源 {{ health.clock.source }}</span>
              <span v-if="health.clock?.checked_at" class="muted">
                最近校验 {{ formatTime(health.clock.checked_at) }}
              </span>
              <span v-if="health.clock?.status === 'drift'" class="error-text">
                请检查宿主机 NTP 同步（程序只报告偏差，不修改系统时间）
              </span>
            </div>
          </div>
        </template>
        <div v-else-if="!healthLoading" class="muted">暂无数据</div>
      </n-spin>
    </n-card>

    <n-card class="section-card" size="small" title="看护事件认领">
      <n-space align="center">
        <n-input v-model:value="careEventId" placeholder="看护事件 ID（通知中附带）" style="width: 320px" />
        <n-button type="primary" :loading="careAcking" @click="ackCare">认领并停止升级</n-button>
      </n-space>
    </n-card>

    <n-card class="section-card" size="small" title="审计日志">
      <n-alert v-if="auditError" type="error" title="审计日志加载失败">
        {{ auditError }}
        <n-button size="small" style="margin-left: 10px" @click="loadAudit()">重试</n-button>
      </n-alert>
      <n-spin v-else :show="auditLoading">
        <n-data-table
          v-if="auditItems.length"
          :columns="auditColumns"
          :data="auditItems"
          :bordered="false"
          :single-line="false"
          :row-key="(row) => row.id"
          size="small"
        />
        <div v-else-if="!auditLoading" class="muted">暂无审计记录</div>
      </n-spin>
      <div style="margin-top: 12px; display: flex; justify-content: flex-end; align-items: center; gap: 8px">
        <n-button size="small" :disabled="auditPage <= 1 || auditLoading" @click="loadAudit(auditPage - 1)">
          上一页
        </n-button>
        <span class="muted">第 {{ auditPage }} 页 · 共 {{ auditTotal }} 条</span>
        <n-button size="small" :disabled="!auditHasNext || auditLoading" @click="loadAudit(auditPage + 1)">
          下一页
        </n-button>
      </div>
    </n-card>
  </div>
</template>

<style scoped>
.health-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 12px 20px;
}

.health-item {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
  font-size: 13px;
  line-height: 1.6;
  word-break: break-word;
}

.error-text {
  color: #d03050;
}
</style>
