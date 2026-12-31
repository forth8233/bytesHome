<script setup>
import { computed, onMounted, ref } from 'vue'
import { createDiscreteApi } from 'naive-ui'
import { darkTheme } from 'naive-ui'
import { useRoute, useRouter } from 'vue-router'

import api, { errorMessage } from './api.js'
import { useAuthStore } from './stores/auth'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()
const dark = ref(localStorage.getItem('ha_theme') === 'dark')

const appVersion = ref('')
onMounted(async () => {
  try {
    const { data } = await api.get('/info')
    appVersion.value = data.version || ''
  } catch {
    // 静默：拿不到版本号就不显示
  }
})

const navItems = [
  { path: '/spaces', label: '空间' },
  { path: '/chat', label: '聊天' },
  { path: '/goals', label: '目标与策略' },
  { path: '/stats', label: '统计' },
  { path: '/scenes', label: '场景与自动化', adminOnly: true },
  { path: '/timers', label: '定时任务' },
  { path: '/proposals', label: '提案审批' },
  { path: '/candidates', label: '候选规则', adminOnly: true },
  { path: '/memories', label: '记忆' },
  { path: '/audit', label: '审计', adminOnly: true },
  { path: '/config', label: '配置', adminOnly: true },
]
const visibleNavItems = computed(() =>
  navItems.filter((item) => !item.adminOnly || auth.isAdmin),
)

// 非管理员三入口：别动 / 撤销刚才的 / 为什么这么做
const { message, dialog } = createDiscreteApi(['message', 'dialog'])
const control = ref(null)
const explainData = ref(null)
const showExplain = ref(false)

async function loadControl() {
  try {
    const { data } = await api.get('/control')
    control.value = data.control
  } catch { /* 静默：拿不到就不显示暂停态 */ }
}
onMounted(loadControl)

const pauseOptions = [
  { label: '暂停 2 小时', key: '2h' },
  { label: '今天别管我', key: 'today' },
  { label: '恢复主动管理', key: 'resume' },
]

async function onPauseSelect(key) {
  try {
    if (key === 'resume') {
      const { data } = await api.post('/control/resume', { scope: 'global' })
      control.value = data.control
      message.success('已恢复主动管理')
      return
    }
    let minutes = 120
    if (key === 'today') {
      const end = new Date(); end.setHours(23, 59, 0, 0)
      minutes = Math.max(1, Math.round((end - Date.now()) / 60000))
    }
    const { data } = await api.post('/control/pause', { scope: 'global', duration_minutes: minutes })
    control.value = data.control
    message.success(key === 'today' ? '今天不再主动打扰（安全提醒不受影响）' : '已暂停 2 小时（安全提醒不受影响）')
  } catch (e) {
    message.error(errorMessage(e))
  }
}

async function undoLatest() {
  try {
    const { data } = await api.get('/proposal', { params: { status: 'executed', page: 1, page_size: 1 } })
    const latest = data.items?.[0]
    if (!latest) { message.info('没有可撤销的动作'); return }
    dialog.warning({
      title: '撤销刚才的动作',
      content: latest.suggestion || latest.entity_id,
      positiveText: '撤销',
      negativeText: '返回',
      onPositiveClick: async () => {
        try {
          await api.post(`/proposal/${latest.id}/undo`)
          message.success('已撤销')
        } catch (e) {
          message.error(errorMessage(e))
        }
      },
    })
  } catch (e) {
    message.error(errorMessage(e))
  }
}

async function explainLatest() {
  try {
    const { data } = await api.get('/proposal', { params: { page: 1, page_size: 1 } })
    const latest = data.items?.[0]
    if (!latest) { message.info('还没有提案记录'); return }
    const { data: ex } = await api.get(`/proposal/${latest.id}/explain`)
    explainData.value = { ...ex, context: latest.context, suggestion: latest.suggestion }
    showExplain.value = true
  } catch (e) {
    message.error(errorMessage(e))
  }
}
const showShell = computed(() => auth.isAuthenticated && route.path !== '/login')

function toggleTheme() {
  dark.value = !dark.value
  localStorage.setItem('ha_theme', dark.value ? 'dark' : 'light')
}

function logout() {
  auth.logout()
  router.replace('/login')
}
</script>

<template>
  <n-config-provider :theme="dark ? darkTheme : null">
    <n-message-provider>
      <n-dialog-provider>
        <div v-if="!showShell" class="plain-shell">
          <router-view />
        </div>
        <n-layout v-else position="absolute">
          <n-layout-header bordered class="app-header">
            <div class="brand">
              家庭管家
              <span v-if="appVersion" class="brand-version">v{{ appVersion }}</span>
            </div>
            <nav class="nav">
              <router-link
                v-for="item in visibleNavItems"
                :key="item.path"
                :to="item.path"
                class="nav-link"
                :class="{ active: route.path === item.path }"
              >
                {{ item.label }}
              </router-link>
            </nav>
            <div class="header-right">
              <n-tag v-if="control?.paused" type="warning" size="small">主动管理已暂停</n-tag>
              <n-dropdown :options="pauseOptions" @select="onPauseSelect">
                <n-button size="small">别动</n-button>
              </n-dropdown>
              <n-button size="small" @click="undoLatest">撤销刚才的</n-button>
              <n-button size="small" @click="explainLatest">为什么这么做</n-button>
              <span class="user-name">{{ auth.user?.display_name || auth.user?.username }}</span>
              <n-button quaternary size="small" @click="toggleTheme">
                {{ dark ? '浅色' : '深色' }}
              </n-button>
              <n-button quaternary size="small" @click="logout">退出</n-button>
            </div>
          </n-layout-header>
          <n-layout-content
            class="app-content"
            :class="{ 'app-content--chat': route.path === '/chat' }"
            :native-scrollbar="false"
          >
            <router-view />
          </n-layout-content>
          <n-drawer v-model:show="showExplain" :width="480">
            <n-drawer-content title="为什么这么做" closable>
              <template v-if="explainData">
                <p>{{ explainData.explanation }}</p>
                <n-descriptions label-placement="left" :column="1" size="small" bordered>
                  <n-descriptions-item label="档位">{{ explainData.grade }}（{{ explainData.grade_label }}）</n-descriptions-item>
                  <n-descriptions-item label="状态">{{ explainData.status }}</n-descriptions-item>
                  <n-descriptions-item label="可撤销">{{ explainData.can_undo ? '是' : '否' }}</n-descriptions-item>
                </n-descriptions>
                <template v-if="explainData.context && Object.keys(explainData.context).length">
                  <h4>决策依据</h4>
                  <pre class="json-view">{{ JSON.stringify(explainData.context, null, 2) }}</pre>
                </template>
              </template>
            </n-drawer-content>
          </n-drawer>
        </n-layout>
      </n-dialog-provider>
    </n-message-provider>
  </n-config-provider>
</template>

<style scoped>
.brand-version {
  font-size: 12px;
  font-weight: normal;
  opacity: 0.65;
  margin-left: 6px;
}
</style>
