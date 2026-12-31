import { createRouter, createWebHistory } from 'vue-router'

import ChatView from './views/ChatView.vue'
import ConfigView from './views/ConfigView.vue'
import LoginView from './views/LoginView.vue'
import MemoriesView from './views/MemoriesView.vue'
import ProposalsView from './views/ProposalsView.vue'
import CandidatesView from './views/CandidatesView.vue'
import ScenesView from './views/ScenesView.vue'
import TimersView from './views/TimersView.vue'
import SpacesView from './views/SpacesView.vue'
import GoalsPoliciesView from './views/GoalsPoliciesView.vue'
import StatsView from './views/StatsView.vue'
import AuditView from './views/AuditView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/login', component: LoginView },
    { path: '/', redirect: '/spaces' },
    { path: '/chat', component: ChatView },
    { path: '/proposals', component: ProposalsView },
    { path: '/candidates', component: CandidatesView, meta: { adminOnly: true } },
    { path: '/scenes', component: ScenesView, meta: { adminOnly: true } },
    { path: '/timers', component: TimersView },
    { path: '/audit', component: AuditView, meta: { adminOnly: true } },
    { path: '/config', component: ConfigView, meta: { adminOnly: true } },
    { path: '/memories', component: MemoriesView },
    { path: '/spaces', component: SpacesView },
    { path: '/goals', component: GoalsPoliciesView },
    // 「待确认」已并入「提案审批」，旧链接统一跳转
    { path: '/cards', redirect: '/proposals' },
    // 「习惯」已并入「记忆」，旧链接统一跳转
    { path: '/habits', redirect: '/memories' },
    { path: '/stats', component: StatsView },
  ],
})

router.beforeEach((to) => {
  const authenticated = Boolean(localStorage.getItem('ha_access'))
  if (to.path !== '/login' && !authenticated) return '/login'
  if (to.path === '/login' && authenticated) return '/'
  if (to.meta?.adminOnly && authenticated) {
    let role = ''
    try {
      role = JSON.parse(localStorage.getItem('ha_user') || 'null')?.role || ''
    } catch {
      role = ''
    }
    if (role !== 'admin') return '/spaces'
  }
  return true
})

export default router
