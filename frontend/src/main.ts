import { createApp } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import '@fontsource/b612/400.css'
import '@fontsource/b612/700.css'
import App from './App.vue'
import NewTask from './views/NewTask.vue'
import TaskDetail from './views/TaskDetail.vue'
import Usage from './views/Usage.vue'
import Settings from './views/Settings.vue'
import Archived from './views/Archived.vue'
import Login from './views/Login.vue'
import { setUnauthorizedHandler } from './api'
import './prefs' // 尽早应用主题

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', component: NewTask },
    { path: '/login', component: Login },
    { path: '/tasks/:id', component: TaskDetail, props: true },
    { path: '/usage', component: Usage },
    { path: '/archived', component: Archived },
    // 设置分几个页签，页签放在地址里（DESIGN.md）。原来的 /model 和 /keys 挪进来了，旧链接跳过去
    { path: '/settings/:tab(account|prefs|model|keys)?', component: Settings, props: true },
    { path: '/model', redirect: '/settings/model' },
    { path: '/keys', redirect: '/settings/keys' },
  ],
})

// 不在路由守卫里检查登录：前端的检查拦不住任何人，真正的检查在后端。这里只负责把 401 变成跳转
setUnauthorizedHandler(() => {
  const here = router.currentRoute.value
  if (here.path !== '/login') router.replace({ path: '/login', query: { next: here.fullPath } })
})

createApp(App).use(router).mount('#app')
