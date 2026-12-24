import { createRouter, createWebHistory } from 'vue-router'

import ChatView from './views/ChatView.vue'
import ConfigView from './views/ConfigView.vue'
import LoginView from './views/LoginView.vue'
import MemoriesView from './views/MemoriesView.vue'
import ProposalsView from './views/ProposalsView.vue'
import ScenesView from './views/ScenesView.vue'
import TimersView from './views/TimersView.vue'
import SpacesView from './views/SpacesView.vue'
import GoalsPoliciesView from './views/GoalsPoliciesView.vue'
import SceneCardsView from './views/SceneCardsView.vue'
import HabitsView from './views/HabitsView.vue'
import StatsView from './views/StatsView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/login', component: LoginView },
    { path: '/', redirect: '/spaces' },
    { path: '/chat', component: ChatView },
    { path: '/proposals', component: ProposalsView },
    { path: '/scenes', component: ScenesView },
    { path: '/timers', component: TimersView },
    { path: '/config', component: ConfigView },
    { path: '/memories', component: MemoriesView },
    { path: '/spaces', component: SpacesView },
    { path: '/goals', component: GoalsPoliciesView },
    { path: '/cards', component: SceneCardsView },
    { path: '/habits', component: HabitsView },
    { path: '/stats', component: StatsView },
  ],
})

router.beforeEach((to) => {
  const authenticated = Boolean(localStorage.getItem('ha_access'))
  if (to.path !== '/login' && !authenticated) return '/login'
  if (to.path === '/login' && authenticated) return '/'
  return true
})

export default router
