<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  getWebhookSettings,
  saveWebhookSettings,
  testWebhookSettings,
  type WebhookFormat,
  type WebhookSettings,
} from '../../api/engines'
import EmText from '../EmText.vue'

const { t } = useI18n()

const webhook = ref<WebhookSettings | null>(null)
const webhookSecret = ref('')
const clearWebhookSecret = ref(false)
const savingWebhook = ref(false)
const testingWebhook = ref(false)

const formatOptions: { id: WebhookFormat; key: string }[] = [
  { id: 'generic', key: 'settings.webhook.formatGeneric' },
  { id: 'feishu', key: 'settings.webhook.formatFeishu' },
  { id: 'dingtalk', key: 'settings.webhook.formatDingtalk' },
  { id: 'slack', key: 'settings.webhook.formatSlack' },
]

function toggleWebhookEvent(ev: string) {
  if (!webhook.value) return
  const set = new Set(webhook.value.events)
  if (set.has(ev)) {
    if (set.size <= 1) return
    set.delete(ev)
  } else {
    set.add(ev)
  }
  webhook.value.events = [...set]
}

async function load() {
  try {
    webhook.value = await getWebhookSettings()
  } catch {
    webhook.value = null
  }
}

async function saveWebhookConfig() {
  if (!webhook.value || savingWebhook.value) return
  try {
    savingWebhook.value = true
    webhook.value = await saveWebhookSettings({
      enabled: webhook.value.enabled,
      url: webhook.value.url,
      format: webhook.value.format,
      allow_public: webhook.value.allow_public,
      events: webhook.value.events,
      secret: webhookSecret.value.trim() || undefined,
      clear_secret: clearWebhookSecret.value,
    })
    webhookSecret.value = ''
    clearWebhookSecret.value = false
    window.toast?.(t('settings.webhook.saved'), 'ok')
  } catch (e) {
    window.toast?.(`${t('settings.llm.saveFail') || '保存失败'}: ${e instanceof Error ? e.message : e}`, 'error')
  } finally {
    savingWebhook.value = false
  }
}

async function runWebhookTest() {
  if (!webhook.value || testingWebhook.value) return
  try {
    testingWebhook.value = true
    await saveWebhookSettings({
      enabled: webhook.value.enabled,
      url: webhook.value.url,
      format: webhook.value.format,
      allow_public: webhook.value.allow_public,
      events: webhook.value.events,
      secret: webhookSecret.value.trim() || undefined,
      clear_secret: clearWebhookSecret.value,
    })
    webhookSecret.value = ''
    clearWebhookSecret.value = false
    const res = await testWebhookSettings()
    window.toast?.(
      t('settings.webhook.testOk', { status: res.status_code ?? 200 }),
      'ok',
    )
  } catch (e) {
    window.toast?.(`${t('settings.webhook.testFail')}: ${e instanceof Error ? e.message : e}`, 'error')
  } finally {
    testingWebhook.value = false
  }
}

onMounted(load)
</script>

<template>
  <div v-if="webhook" class="set-row">
    <div class="l">
      <span><EmText :text="t('settings.webhook.title')" /></span>
      <span class="wh-proto">{{ webhook.format.toUpperCase() }}</span>
    </div>
    <div class="d">{{ t('settings.webhook.hint') }}</div>
    <div class="llm-mode">
      <button type="button" :class="{ active: !webhook.enabled }" @click="webhook.enabled = false">
        {{ t('settings.llm.off') || '关闭' }}
      </button>
      <button type="button" :class="{ active: webhook.enabled }" @click="webhook.enabled = true">
        {{ t('settings.webhook.enabled') }}
      </button>
    </div>
    <div class="llm-form">
      <label class="full">
        <span>{{ t('settings.webhook.formatLabel') }}</span>
        <select v-model="webhook.format">
          <option v-for="opt in formatOptions" :key="opt.id" :value="opt.id">
            {{ t(opt.key) }}
          </option>
        </select>
      </label>
      <label class="full">
        <span>URL</span>
        <input v-model="webhook.url" type="url" placeholder="http://127.0.0.1:9000/webhook" />
      </label>
      <label class="full">
        <span>{{ t('settings.webhook.secret') }}</span>
        <input
          v-model="webhookSecret"
          type="password"
          autocomplete="off"
          :placeholder="webhook.has_secret ? t('settings.llm.apiKeySetPlaceholder') : t('settings.webhook.secretPlaceholder')"
        />
      </label>
    </div>
    <div class="wh-events">
      <span class="wh-events-label">{{ t('settings.webhook.eventsLabel') }}</span>
      <div class="llm-options">
        <label>
          <input
            type="checkbox"
            :checked="webhook.events.includes('meeting.completed')"
            @change="toggleWebhookEvent('meeting.completed')"
          />
          <span>{{ t('settings.webhook.eventMeeting') }}</span>
        </label>
        <label>
          <input
            type="checkbox"
            :checked="webhook.events.includes('note.generated')"
            @change="toggleWebhookEvent('note.generated')"
          />
          <span>{{ t('settings.webhook.eventNote') }}</span>
        </label>
      </div>
    </div>
    <div class="llm-options llm-toggles">
      <label>
        <input v-model="webhook.allow_public" type="checkbox" />
        <span>{{ t('settings.webhook.allowPublic') }}</span>
      </label>
      <label v-if="webhook.has_secret">
        <input v-model="clearWebhookSecret" type="checkbox" />
        <span>{{ t('settings.webhook.clearSecret') }}</span>
      </label>
    </div>
    <div class="llm-options llm-actions">
      <button class="btn primary sm" type="button" :disabled="savingWebhook" @click="saveWebhookConfig">
        {{ savingWebhook ? (t('settings.llm.saving') || '保存中…') : t('settings.webhook.save') }}
      </button>
      <button
        class="btn ghost sm"
        type="button"
        :disabled="!webhook.url.trim() || testingWebhook"
        @click="runWebhookTest"
      >
        {{ testingWebhook ? t('settings.webhook.testing') : t('settings.webhook.test') }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.set-row { background: var(--ink-2); border: 1px solid var(--border-soft); border-radius: 8px; padding: 22px 24px; }
.l { font-family: var(--serif); font-size: 18px; color: var(--text); display: flex; align-items: baseline; justify-content: space-between; gap: 8px; margin-bottom: 4px; }
.d { font-family: var(--mono); font-size: 11px; color: var(--text-3); margin-bottom: 12px; }
.wh-proto{font:10px var(--mono);color:var(--text-3);padding:3px 8px;border-radius:999px;background:var(--ink-3);border:1px solid var(--border-soft)}
.llm-mode { display: inline-flex; border: 1px solid var(--border); border-radius: 7px; overflow: hidden; background: var(--ink-3); margin-bottom: 12px; }
.llm-mode button { padding: 7px 14px; font: 12px var(--mono); color: var(--text-2); cursor: pointer; }
.llm-mode button.active { background: var(--amber); color: #160d09; font-weight: 700; }
.llm-form { display: grid; gap: 10px; }
.llm-form label.full { display: grid; gap: 5px; }
.llm-form span { font: 11px var(--mono); color: var(--text-3); }
.llm-form input, .llm-form select { padding: 9px 12px; border: 1px solid var(--border); border-radius: 7px; background: var(--ink-3); color: var(--text); font: 12px var(--mono); }
.llm-form input:focus, .llm-form select:focus { outline: none; border-color: var(--amber); }
.wh-events{margin-top:12px;padding-top:10px;border-top:1px solid var(--border-soft)}
.wh-events-label{display:block;font:11px var(--mono);color:var(--text-3);margin-bottom:6px}
.llm-options{display:flex;flex-wrap:wrap;align-items:center;gap:14px;margin-top:10px}
.llm-options label{display:inline-flex;align-items:center;gap:7px;font:12px var(--mono);color:var(--text-2);cursor:pointer}
.llm-options input[type="checkbox"]{accent-color:var(--amber)}
.llm-actions{margin-top:14px}
</style>
