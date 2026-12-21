<script setup lang="ts">
import { t } from '../i18n'
import { ref, watch } from 'vue'
import { question } from '../store'

// 原生 <dialog>：焦点限制、Esc 关闭、背景不可点都由浏览器处理
const el = ref<HTMLDialogElement | null>(null)
watch(question, (q) => (q ? el.value?.showModal() : el.value?.close()), { flush: 'post' })
</script>

<template>
  <dialog ref="el" aria-labelledby="dialog-title" @cancel.prevent="question?.answer(false)" @click.self="question?.answer(false)">
    <div v-if="question" class="inner">
      <h2 id="dialog-title">{{ question.title }}</h2>
      <p>{{ question.body }}</p>
      <div class="foot">
        <button class="btn" autofocus @click="question.answer(false)">{{ t('返回') }}</button>
        <button class="btn danger" @click="question.answer(true)">{{ question.action }}</button>
      </div>
    </div>
  </dialog>
</template>

<style scoped>
dialog { width: min(420px, calc(100vw - 32px)); padding: 0; border: 0; border-radius: var(--r-lg); background: var(--bg); color: var(--fg); box-shadow: var(--shadow-pop); }
dialog::backdrop { background: #00000080; }
.inner { padding: 20px; }
h2 { font-size: 15px; line-height: 22px; letter-spacing: 0; }
p { margin: 6px 0 20px; color: var(--fg-2); }
.foot { display: flex; justify-content: flex-end; gap: 8px; }
</style>
