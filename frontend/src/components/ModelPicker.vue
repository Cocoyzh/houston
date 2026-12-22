<script setup lang="ts">
// 输入框里的"Agent"小按钮（A 方案）：平台托管的是 Agent，模型只是它的一项配置、key 是它用的凭证。
// 新建任务时可选 Pi（默认）/ Rove；追问时沿用该任务创建时选定的 Agent（传 readonlyAgent，只读展示）。
import { computed, ref } from 'vue'
import { t } from '../i18n'
import { llmKeys } from '../store'
import Icon from './Icon.vue'
import Popover from './Popover.vue'

type AgentKind = 'rove' | 'pi'
const AGENTS: readonly { id: AgentKind; label: string }[] = [
  { id: 'pi', label: 'Pi' },
  { id: 'rove', label: 'Rove' },
]

const props = defineProps<{ up?: boolean; readonlyAgent?: 'mock' | 'rove' | 'pi' }>()
const agent = defineModel<AgentKind>('agent', { default: 'pi' })
const keyId = defineModel<string>('keyId', { required: true })
const model = defineModel<string>('model', { required: true })
const open = ref(false)
const key = computed(() => llmKeys.value?.find((k) => k.id === keyId.value))
const label = computed(() => model.value.trim() || key.value?.model || t('选择模型'))
const activeAgent = computed(() => props.readonlyAgent ?? agent.value)
const agentLabel = computed(() => (activeAgent.value === 'pi' ? 'Pi' : activeAgent.value === 'mock' ? 'Mock' : 'Rove'))
</script>

<template>
  <RouterLink v-if="llmKeys && !llmKeys.length" to="/settings/model" class="chip"><Icon name="key" /><span>{{ t('添加模型凭证') }}</span></RouterLink>
  <Popover v-else v-model="open" :up="up" :width="300">
    <template #trigger>
      <button type="button" class="chip" :title="key ? `${key.name} · ${label}` : ''" @click="open = !open"><Icon name="model" /><span>{{ agentLabel }} · {{ label }}</span><Icon name="chev" /></button>
    </template>
    <div v-if="readonlyAgent" class="agent">Agent<b>{{ agentLabel }}</b></div>
    <template v-else>
      <div class="h">Agent</div>
      <button v-for="a in AGENTS" :key="a.id" type="button" :class="['opt', { sel: agent === a.id }]" @click="agent = a.id">
        <Icon v-if="agent === a.id" name="check" /><span v-else />
        <span>{{ a.label }}</span>
      </button>
    </template>
    <div class="h">{{ t('模型凭证') }}</div>
    <button v-for="k in llmKeys" :key="k.id" type="button" :class="['opt', { sel: k.id === keyId }]" @click="keyId = k.id; model = ''">
      <Icon v-if="k.id === keyId" name="check" /><span v-else />
      <span>{{ k.name }}<small>{{ k.provider }} · {{ k.model }}</small></span>
    </button>
    <div class="h">{{ t('模型') }}</div>
    <input v-model="model" class="input mono" maxlength="100" spellcheck="false" :placeholder="key ? t('默认 {m}', { m: key.model }) : ''" @keydown.enter.prevent="open = false" />
  </Popover>
</template>

<style scoped>
.agent { display: flex; align-items: baseline; gap: 8px; padding: 4px 6px 8px; font-size: 12px; color: var(--muted); border-bottom: 1px solid var(--line); margin-bottom: 4px; }
.agent b { color: var(--fg); font-size: 13px; }
.h { font-size: 12px; color: var(--muted); padding: 6px 6px 4px; }
.opt { width: 100%; display: grid; grid-template-columns: 16px minmax(0, 1fr); gap: 8px; align-items: center; padding: 6px; border: 0; border-radius: var(--r-sm); background: none; color: var(--fg); font: 13px/20px var(--sans); text-align: left; cursor: pointer; }
.opt:hover { background: var(--hover); }
.opt.sel { background: var(--surface-2); }
small { display: block; color: var(--muted); font: 11.5px/16px var(--mono); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.input { height: 30px; font-size: 12.5px; background: var(--surface-2); }
.note { margin: 6px 6px 2px; font-size: 11.5px; line-height: 16px; color: var(--muted); }
</style>
