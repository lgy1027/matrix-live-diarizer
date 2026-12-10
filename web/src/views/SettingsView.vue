<script setup lang="ts">
import { onMounted, ref, computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { getEngines, getExternalAsrSettings, getHotwordsSettings, getModels, getWebhookSettings, saveExternalAsrSettings, saveHotwordsSettings, saveWebhookSettings, switchAsrEngine, switchEngine, testWebhookSettings, type AsrInfo, type EngineInfo, type ExternalAsrSettings, type HotwordsSettings, type ModelsInfo, type WebhookSettings } from '../api/engines'
import { fetchLlmModels, getLlmSettings, getLlmStatus, saveLlmSettings, testLlmConnection, getLlmPrompts, saveLlmPrompts, type LlmSettings, type LlmPrompts } from '../api/llm'
type LlmResp = Awaited<ReturnType<typeof getLlmStatus>>
import { useDialog } from '../composables/useDialog'
import EmText from '../components/EmText.vue'
import PromptEditorDialog from '../components/PromptEditorDialog.vue'

const { t, locale } = useI18n()
const dialog = useDialog()

const engines = ref<Record<string, EngineInfo>>({})
const currentEngine = ref<string | null>(null)
const models = ref<ModelsInfo | null>(null)
const llm = ref<LlmResp | null>(null)
const llmSettings = ref<LlmSettings | null>(null)
const llmApiKey = ref('')
const clearLlmKey = ref(false)
const llmModelOptions = ref<string[]>([])
const loadingLlmModels = ref(false)
const modelDropdownOpen = ref(false)
const externalAsr = ref<ExternalAsrSettings | null>(null)
const externalAsrApiKey = ref('')
const clearExternalAsrKey = ref(false)
const savingExternalAsr = ref(false)
const showExternalAsrForm = ref(false)
const llmPrompts = ref<LlmPrompts | null>(null)
const savingLlm = ref(false)
const savingPrompts = ref(false)
const showPrompts = ref(false)
const testingLlm = ref(false)
const switchingEngine = ref<string | null>(null)
const switchingAsr = ref<string | null>(null)
const applyingPreset = ref<string | null>(null)

const scenarioPresets = computed(() => {
  const fastAsr = asrList.value.find(
    (k) => asrEngines.value[k]?.supports_streaming && asrEngines.value[k]?.available !== false,
  )
    || (asrEngines.value['sensevoice']?.available !== false ? 'sensevoice' : null)
    || (asrEngines.value['qwen3']?.available !== false ? 'qwen3' : currentAsr.value)
  const balancedAsr = asrEngines.value['qwen3']?.available !== false ? 'qwen3' : currentAsr.value
  const highSpk = engineList.value.find((k) => k === 'eres2net' || k === '3dspeaker' || k === 'wespeaker')
    || (engines.value['campplus'] ? 'campplus' : currentEngine.value)
  const balancedSpk = engines.value['campplus'] ? 'campplus' : currentEngine.value
  return [
    { key: 'balanced', title: t('settings.preset.balanced'), hint: t('settings.preset.balancedHint'), asr: balancedAsr, speaker: balancedSpk },
    { key: 'realtime', title: t('settings.preset.realtime'), hint: t('settings.preset.realtimeHint'), asr: fastAsr, speaker: balancedSpk },
    { key: 'accuracy', title: t('settings.preset.accuracy'), hint: t('settings.preset.accuracyHint'), asr: balancedAsr, speaker: highSpk },
  ]
})

const activePresetKey = computed(() =>
  scenarioPresets.value.find((p) => p.asr === currentAsr.value && p.speaker === currentEngine.value)?.key ?? null,
)

async function applyPreset(preset: { key: string; title: string; asr: string | null; speaker: string | null }) {
  if (applyingPreset.value || switchingAsr.value || switchingEngine.value) return
  if (models.value?.asr_engines?.switching) {
    const pending = models.value.asr_engines.pending || ''
    window.toast?.(t('settings.asr.switching', pending) || `正在切换 ASR: ${pending}`, 'info')
    return
  }
  applyingPreset.value = preset.key
  try {
    if (preset.asr && preset.asr !== currentAsr.value && asrEngines.value[preset.asr]?.available !== false) {
      await switchAsrEngine(preset.asr)
    }
    if (preset.speaker && preset.speaker !== currentEngine.value && engines.value[preset.speaker]) {
      await switchEngine(preset.speaker)
      currentEngine.value = preset.speaker
    }
    models.value = await getModels()
    window.toast?.(t('settings.preset.applied', { name: preset.title }), 'ok')
  } catch (e) {
    models.value = await getModels().catch(() => models.value)
    window.toast?.(`${t('toast.error')}: ${e instanceof Error ? e.message : e}`, 'error')
  } finally {
    applyingPreset.value = null
  }
}

const engineList = computed(() => {
  const order = ['campplus', 'eres2net', 'wespeaker']
  const e = engines.value
  return [...order.filter((k) => e[k]), ...Object.keys(e).filter((k) => !order.includes(k))]
})

const asrEngines = computed<Record<string, AsrInfo>>(() => models.value?.asr_engines?.engines || {})
const currentAsr = computed(() => models.value?.asr_engines?.current || models.value?.asr?.type || 'qwen3')
const cachedAsr = computed(() => new Set(models.value?.asr_engines?.cached || [currentAsr.value]))
const asrList = computed(() => {
  const order = ['qwen3', 'sensevoice', 'paraformer', 'paraformer_streaming']
  const e = asrEngines.value
  return [...order.filter((k) => e[k]), ...Object.keys(e).filter((k) => !order.includes(k))]
})
const isEnglish = computed(() => String(locale.value).startsWith('en'))

function asrLanguages(info?: AsrInfo) {
  if (!info) return '—'
  return isEnglish.value ? (info.languages_en || info.languages || '—') : (info.languages || info.languages_en || '—')
}

function asrDescription(info?: AsrInfo) {
  if (!info) return ''
  return isEnglish.value ? (info.description_en || info.description || '') : (info.description || info.description_en || '')
}

function asrUnavailableMessage(info?: AsrInfo) {
  if (!info) return ''
  if (isEnglish.value) return info.install_hint_en || info.reason || asrDescription(info)
  return info.install_hint || asrDescription(info)
}

function yesNo(v: unknown) {
  return v ? (t('common.yes') || 'Yes') : (t('common.no') || 'No')
}

function asrCapabilityNote(info?: AsrInfo) {
  const caps = info?.capabilities || {}
  const note = isEnglish.value ? (caps.notes_en || caps.notes) : (caps.notes || caps.notes_en)
  const parts = [
    `${t('settings.asr.cap.upload') || 'Upload'}: ${yesNo(caps.upload)}`,
    `${t('settings.asr.cap.realtime') || 'Realtime'}: ${yesNo(caps.realtime_segmented)}`,
    `${t('settings.asr.cap.words') || 'Word timestamps'}: ${yesNo(caps.word_timestamps)}`,
    `${t('settings.asr.cap.speaker') || 'Speaker ID'}: ${yesNo(caps.speaker_diarization)}`,
  ]
  if (caps.true_streaming === 'adapter_not_yet') {
    parts.push(t('settings.asr.cap.streamingAdapter') || 'Token streaming: adapter not yet')
  } else {
    parts.push(`${t('settings.asr.cap.tokenStreaming') || 'Token streaming'}: ${yesNo(caps.true_streaming)}`)
  }
  if (info?.customized) {
    parts.push(t('settings.asr.cap.customized') || 'Customized')
  }
  if (note) parts.push(String(note))
  return parts.join(' · ')
}

function engineSpeed(info?: EngineInfo) {
  if (!info) return '—'
  return isEnglish.value ? (info.speed_en || info.speed || '—') : (info.speed || info.speed_en || '—')
}

function engineDescription(info?: EngineInfo) {
  if (!info) return ''
  return isEnglish.value ? (info.description_en || info.description || '') : (info.description || info.description_en || '')
}

const llmProviders = [
  { key: 'ollama', label: 'Ollama', endpoint: 'http://127.0.0.1:11434/v1', model: 'qwen2.5:1.5b', allowPublic: false },
  { key: 'lmstudio', label: 'LM Studio', endpoint: 'http://127.0.0.1:1234/v1', model: 'qwen2.5-1.5b-instruct', allowPublic: false },
  { key: 'localai', label: 'LocalAI', endpoint: 'http://127.0.0.1:8080/v1', model: 'qwen2.5:1.5b', allowPublic: false },
  { key: 'vllm', label: 'vLLM', endpoint: 'http://127.0.0.1:8000/v1', model: 'Qwen/Qwen2.5-1.5B-Instruct', allowPublic: false },
  { key: 'openai', label: 'OpenAI-compatible', endpoint: 'https://api.openai.com/v1', model: 'gpt-4o-mini', allowPublic: true },
  { key: 'custom', label: 'Custom', endpoint: '', model: '', allowPublic: false },
]

async function load() {
  try {
    const r = await getEngines()
    engines.value = r.engines
    currentEngine.value = r.current
  } catch { /* 后端 8000 不通时静默 */ }
  try {
    models.value = await getModels()
  } catch {
    models.value = null
  }
  try {
    externalAsr.value = await getExternalAsrSettings()
  } catch {
    externalAsr.value = null
  }
  try {
    const hw = await getHotwordsSettings()
    hotwordsList.value = hw.words
    hotwordsText.value = hw.raw_text
    hotwordsIncludePeople.value = hw.include_people
    hotwordsEffective.value = hw.effective_words
  } catch {
    /* ignore */
  }
  try {
    webhook.value = await getWebhookSettings()
  } catch {
    webhook.value = null
  }
  try {
    llm.value = await getLlmStatus()
    llmSettings.value = await getLlmSettings()
  } catch {
    llm.value = null
    llmSettings.value = null
  }
  try {
    llmPrompts.value = await getLlmPrompts()
  } catch {
    llmPrompts.value = null
  }
}

async function pickEngine(key: string) {
  if (key === currentEngine.value || switchingEngine.value) return
  const info = engines.value[key]
  const ok = await dialog.showConfirm({
    title: t('settings.engine.switchTitle', info?.name || key) || `切换到 ${info?.name || key}?`,
    message: t('settings.engine.switchMessage') || '切换声纹引擎会重新加载对应模型,完成前请避免开始新的识别任务。',
    detail: [
      `${t('settings.engine.params') || '参数量'}: ${info?.params || '—'}`,
      `${t('settings.engine.speed') || '速度'}: ${engineSpeed(info)}`,
      engineDescription(info),
    ].filter(Boolean).join('\n'),
    confirmText: t('settings.engine.switchConfirm') || '切换',
    cancelText: t('btn.cancel') || '取消',
    danger: false,
  })
  if (!ok) return
  try {
    switchingEngine.value = key
    window.toast?.(t('settings.engine.switching', info?.name || key) || `正在切换声纹引擎: ${info?.name || key}`, 'info')
    await switchEngine(key)
    currentEngine.value = key
    models.value = await getModels()
    window.toast?.(t('settings.engine.switched', key) || `已切换到 ${key}`, 'ok')
  } catch (e) {
    window.toast?.(`${t('toast.error')}: ${e instanceof Error ? e.message : e}`, 'error')
  } finally {
    switchingEngine.value = null
  }
}

async function pickAsr(key: string) {
  if (key === currentAsr.value || switchingAsr.value) return
  const info = asrEngines.value[key]
  if (info?.available === false) {
    if (key === 'external_openai') {
      showExternalAsrForm.value = true
      return
    }
    window.toast?.(info.install_hint || info.reason || (t('settings.asr.unavailable') || '当前环境不可用'), 'error')
    return
  }
  const cached = cachedAsr.value.has(key)
  const ok = await dialog.showConfirm({
    title: t('settings.asr.switchTitle', info?.name || key) || `切换到 ${info?.name || key}?`,
    message: cached
      ? (t('settings.asr.switchCached') || '该模型已加载,切换通常很快。')
      : (t('settings.asr.switchDownload') || '如果本机还没有该模型,后端会先下载并加载。下载/加载期间旧 ASR 会继续工作,完成后才切换。'),
    confirmText: t('settings.asr.switchConfirm') || '切换',
    cancelText: t('btn.cancel') || '取消',
    danger: false,
  })
  if (!ok) return
  try {
    switchingAsr.value = key
    window.toast?.(t('settings.asr.switching', info?.name || key) || `正在切换 ASR: ${info?.name || key}`, 'info')
    await switchAsrEngine(key)
    models.value = await getModels()
    window.toast?.(t('settings.asr.switched', info?.name || key) || `ASR 已切换到 ${info?.name || key}`, 'ok')
  } catch (e) {
    window.toast?.(`${t('settings.asr.switchFail') || 'ASR 切换失败'}: ${e instanceof Error ? e.message : e}`, 'error')
  } finally {
    switchingAsr.value = null
  }
}

function toggleLlm(on: boolean) {
  if (llmSettings.value) {
    llmSettings.value.enabled = on
  }
}

function pickLlmProvider(providerKey: string) {
  if (!llmSettings.value) return
  const preset = llmProviders.find((p) => p.key === providerKey)
  llmSettings.value.provider = providerKey
  if (preset && providerKey !== 'custom') {
    llmSettings.value.endpoint = preset.endpoint
    llmSettings.value.model = preset.model
    llmSettings.value.allow_public = preset.allowPublic
  }
}

async function saveLlmConfig() {
  if (!llmSettings.value) return
  try {
    savingLlm.value = true
    await saveLlmSettings({
      ...llmSettings.value,
      api_key: llmApiKey.value.trim() || undefined,
      clear_api_key: clearLlmKey.value,
    })
    llmApiKey.value = ''
    clearLlmKey.value = false
    llm.value = await getLlmStatus()
    llmSettings.value = await getLlmSettings()
    window.toast?.(t('settings.llm.savedPassive') || 'LLM 配置已保存，未发起连接测试', 'ok')
  } catch (e) {
    window.toast?.(`${t('settings.llm.saveFail') || '保存失败'}: ${e instanceof Error ? e.message : e}`, 'error')
  } finally {
    savingLlm.value = false
  }
}

async function loadLlmModels() {
  if (!llmSettings.value || loadingLlmModels.value) return
  try {
    loadingLlmModels.value = true
    const res = await fetchLlmModels({
      endpoint: llmSettings.value.endpoint,
      api_key: llmApiKey.value.trim() || undefined,
      allow_public: llmSettings.value.allow_public,
      mock: llmSettings.value.mock,
    })
    llmModelOptions.value = res.models || []
    if (llmModelOptions.value.length > 0) {
      modelDropdownOpen.value = true
      if (!llmSettings.value.model && llmModelOptions.value[0]) {
        llmSettings.value.model = llmModelOptions.value[0]
      }
      window.toast?.(t('settings.llm.modelsLoaded', { count: llmModelOptions.value.length }), 'ok')
    } else {
      window.toast?.(t('settings.llm.modelsEmpty'), 'info')
    }
  } catch (e) {
    window.toast?.(`${t('toast.error')}: ${e instanceof Error ? e.message : e}`, 'error')
  } finally {
    loadingLlmModels.value = false
  }
}

async function saveExternalAsrConfig(activate = false) {
  if (!externalAsr.value) return
  try {
    savingExternalAsr.value = true
    externalAsr.value = await saveExternalAsrSettings({
      base_url: externalAsr.value.base_url,
      model: externalAsr.value.model || 'whisper-1',
      language: externalAsr.value.language || '',
      allow_public: externalAsr.value.allow_public,
      api_key: externalAsrApiKey.value.trim() || undefined,
      clear_api_key: clearExternalAsrKey.value,
    })
    externalAsrApiKey.value = ''
    clearExternalAsrKey.value = false
    if (activate && externalAsr.value.base_url) {
      await switchAsrEngine('external_openai')
      showExternalAsrForm.value = false
      models.value = await getModels()
      window.toast?.(t('settings.asr.switched', asrEngines.value['external_openai']?.name || 'External HTTP ASR'), 'ok')
      return
    }
    models.value = await getModels()
    window.toast?.(t('settings.asr.externalSaved'), 'ok')
  } catch (e) {
    window.toast?.(`${t('settings.llm.saveFail') || '保存失败'}: ${e instanceof Error ? e.message : e}`, 'error')
  } finally {
    savingExternalAsr.value = false
  }
}

const hotwordsList = ref<string[]>([])
const hotwordsText = ref('')
const hotwordsIncludePeople = ref(true)
const hotwordsEffective = ref<string[]>([])
const hotwordDraft = ref('')
const hotwordsBulkMode = ref(false)
const savingHotwords = ref(false)

const peopleHotwords = computed(() => {
  if (!hotwordsIncludePeople.value) return []
  const custom = new Set(hotwordsList.value)
  return hotwordsEffective.value.filter((w) => !custom.has(w))
})

function addHotwordDraft() {
  const raw = hotwordDraft.value.trim()
  if (!raw) return
  const parts = raw.split(/[\r\n,，;；]+/).map((s) => s.trim()).filter(Boolean)
  const next = [...hotwordsList.value]
  for (const p of parts) {
    if (!next.includes(p)) next.push(p)
  }
  hotwordsList.value = next
  hotwordsText.value = next.join('\n')
  hotwordDraft.value = ''
}

function removeHotword(word: string) {
  hotwordsList.value = hotwordsList.value.filter((w) => w !== word)
  hotwordsText.value = hotwordsList.value.join('\n')
}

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

async function saveHotwordsConfig() {
  try {
    savingHotwords.value = true
    const payload = hotwordsBulkMode.value ? hotwordsText.value : hotwordsList.value
    const saved: HotwordsSettings = await saveHotwordsSettings({
      words: payload,
      include_people: hotwordsIncludePeople.value,
    })
    hotwordsList.value = saved.words
    hotwordsText.value = saved.raw_text
    hotwordsIncludePeople.value = saved.include_people
    hotwordsEffective.value = saved.effective_words
    window.toast?.(t('settings.hotwords.saved'), 'ok')
  } catch (e) {
    window.toast?.(`${t('settings.llm.saveFail') || '保存失败'}: ${e instanceof Error ? e.message : e}`, 'error')
  } finally {
    savingHotwords.value = false
  }
}

const webhook = ref<WebhookSettings | null>(null)
const webhookSecret = ref('')
const clearWebhookSecret = ref(false)
const savingWebhook = ref(false)
const testingWebhook = ref(false)

async function saveWebhookConfig() {
  if (!webhook.value || savingWebhook.value) return
  try {
    savingWebhook.value = true
    webhook.value = await saveWebhookSettings({
      enabled: webhook.value.enabled,
      url: webhook.value.url,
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

async function savePrompts(payload: LlmPrompts) {
  try {
    savingPrompts.value = true
    llmPrompts.value = await saveLlmPrompts(payload)
    showPrompts.value = false
    window.toast?.(t('settings.llm.promptsSaved') || 'Prompt 模板已保存', 'ok')
  } catch (e) {
    window.toast?.(`${t('settings.llm.promptsSaveFail') || 'Prompt 保存失败'}: ${e instanceof Error ? e.message : e}`, 'error')
  } finally {
    savingPrompts.value = false
  }
}

async function testLlmConfig() {
  if (!llm.value?.enabled || testingLlm.value) return
  const ok = await dialog.showConfirm({
    title: t('view.settings.llm.test') || '测试连接',
    message: t('settings.llm.testNotice', llm.value.endpoint || '—')
      || `测试将向已保存的 ${llm.value.endpoint || '—'} 发送一次最小 ping 请求。`,
    detail: t('settings.llm.testPrivacy') || '不会发送会议文稿，但可能产生极少量 API 用量。',
    confirmText: t('settings.llm.testConfirm') || '继续测试',
    cancelText: t('btn.cancel') || '取消',
    danger: false,
  })
  if (!ok) return
  try {
    testingLlm.value = true
    if (llmSettings.value) {
      await saveLlmSettings({
        ...llmSettings.value,
        api_key: llmApiKey.value.trim() || undefined,
        clear_api_key: clearLlmKey.value,
      })
      llmApiKey.value = ''
      clearLlmKey.value = false
      llmSettings.value = await getLlmSettings()
    }
    llm.value = await testLlmConnection()
    window.toast?.(
      llm.value.available
        ? (t('settings.llm.testSuccess') || 'LLM 连接可用')
        : (llm.value.error || t('settings.llm.testFailed') || 'LLM 连接不可用'),
      llm.value.available ? 'ok' : 'error',
    )
  } catch (e) {
    window.toast?.(`${t('settings.llm.testFailed') || '连接测试失败'}: ${e instanceof Error ? e.message : e}`, 'error')
  } finally {
    testingLlm.value = false
  }
}

function formatTestedAt(value?: string | null) {
  if (!value) return ''
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString(locale.value)
}

function showLlmHelp() {
  dialog.showConfirm({
    title: t('settings.llm.helpTitle') || '本地 LLM 配置说明',
    message: t('settings.llm.helpBody') || '支持任意 OpenAI-compatible 接口规范',
    detail: [
      'Ollama    →  http://127.0.0.1:11434/v1   (默认端口 11434)',
      '                ollama pull qwen2.5:1.5b',
      'LM Studio →  http://127.0.0.1:1234/v1    (默认端口 1234)',
      'LocalAI   →  http://127.0.0.1:8080/v1',
      'vLLM      →  http://127.0.0.1:8000/v1    (自部署)',
      'OpenRouter / 自建反向代理 (OpenAI 协议)',
      '在下方直接启用并保存即可实时生效，无需重启。',
    ].join('\n'),
    confirmText: t('btn.confirm') || '知道了',
    cancelText: t('btn.cancel') || '关闭',
    danger: false,
  })
}

const activeTab = ref<'audio' | 'hotwords' | 'llm' | 'integrations'>('audio')

onMounted(load)
</script>

<template>
  <section class="set-wrap">
    <header class="set-head">
      <div>
        <h1 class="page-title"><EmText :text="t('view.settings.title')" /></h1>
        <p class="page-sub">{{ t('view.settings.sub') || '声纹引擎 / 本地 LLM / 历史存储' }}</p>
      </div>
      <nav class="set-tabs" role="tablist">
        <button
          v-for="tabItem in ([
            { id: 'audio', label: t('settings.tab.audio') },
            { id: 'hotwords', label: t('settings.tab.hotwords') },
            { id: 'llm', label: t('settings.tab.llm') },
            { id: 'integrations', label: t('settings.tab.integrations') },
          ] as const)"
          :key="tabItem.id"
          type="button"
          role="tab"
          :aria-selected="activeTab === tabItem.id"
          :class="{ active: activeTab === tabItem.id }"
          @click="activeTab = tabItem.id"
        >
          {{ tabItem.label }}
        </button>
      </nav>
    </header>
    <div v-show="activeTab === 'audio'" class="set-grid">

    <!-- 场景化推荐预设 -->
    <div v-if="asrList.length && engineList.length" class="set-row preset-row">
      <div class="l">
        <span>{{ t('settings.preset.label') }}</span>
        <em>PRESET</em>
      </div>
      <div class="d">{{ t('settings.preset.desc') }}</div>
      <div class="preset-cards">
        <button
          v-for="p in scenarioPresets"
          :key="p.key"
          type="button"
          class="preset-card"
          :class="{ active: activePresetKey === p.key }"
          :disabled="!!applyingPreset"
          @click="applyPreset(p)"
        >
          <b>{{ p.title }}</b>
          <small>{{ p.hint }}</small>
          <span v-if="applyingPreset === p.key" class="pill">{{ t('settings.preset.applying') }}</span>
        </button>
      </div>
    </div>

    <!-- ASR 引擎 -->
    <div class="set-row asr-row">
      <div class="l">
        <span>{{ t('settings.asr.label') || 'ASR 引擎' }}</span>
        <em>ASR</em>
      </div>
      <div class="d">{{ t('settings.asr.dynamicHint') || '点击可动态切换;新模型加载完成前继续使用旧 ASR' }}</div>
      <div class="eng-list compact">
        <div
          v-for="key in asrList"
          :key="key"
          class="eng-row"
          :class="{ active: key === currentAsr, switching: key === switchingAsr, disabled: asrEngines[key]?.available === false && key !== 'external_openai' }"
          @click="pickAsr(key)"
        >
          <div class="eng-row-head">
            <div class="radio" />
            <div class="info">
              <div class="n">{{ asrEngines[key]?.name || key }}</div>
              <div class="m">
                <b>{{ asrLanguages(asrEngines[key]) }}</b>
                <span class="sep">·</span>
                {{ asrEngines[key]?.supports_streaming ? (t('settings.asr.streaming') || '实时') : (t('settings.asr.offline') || '离线') }}
                <span v-if="asrEngines[key]?.available === false" class="sep">·</span>
                <span v-if="asrEngines[key]?.available === false">{{ t('settings.asr.unavailable') || '不可用' }}</span>
              </div>
              <div class="m muted">{{ key === 'external_openai' && externalAsr?.base_url ? t('settings.asr.externalConfigured', { url: externalAsr.base_url }) : (asrEngines[key]?.available === false ? asrUnavailableMessage(asrEngines[key]) : asrDescription(asrEngines[key])) }}</div>
            </div>
            <div class="eng-row-right">
              <button
                v-if="key === 'external_openai' && externalAsr"
                type="button"
                class="ext-cfg-btn"
                @click.stop="showExternalAsrForm = !showExternalAsrForm"
              >
                {{ showExternalAsrForm ? t('settings.asr.externalConfigClose') : t('settings.asr.externalConfigBtn') }}
              </button>
              <span v-if="key === currentAsr" class="pill">{{ t('settings.asr.current') || '当前' }}</span>
              <span v-else-if="key === switchingAsr" class="pill">{{ t('settings.asr.switchingShort') || '切换中' }}</span>
            </div>
          </div>
          <div
            v-if="key === 'external_openai' && showExternalAsrForm && externalAsr"
            class="ext-asr-inline"
            @click.stop
          >
            <div class="llm-form">
              <label class="full">
                <span>{{ t('settings.asr.externalBaseUrl') }}</span>
                <input v-model.trim="externalAsr.base_url" placeholder="http://127.0.0.1:8080/v1" />
              </label>
              <label>
                <span>{{ t('settings.asr.externalModel') }}</span>
                <input v-model.trim="externalAsr.model" placeholder="whisper-1" />
              </label>
              <label>
                <span>{{ t('settings.asr.externalLanguage') }}</span>
                <input v-model.trim="externalAsr.language" placeholder="zh / en" />
              </label>
              <label class="full">
                <span>{{ t('settings.llm.apiKeyLabel') }}</span>
                <input
                  v-model="externalAsrApiKey"
                  type="password"
                  autocomplete="off"
                  :placeholder="externalAsr.has_api_key ? t('settings.llm.apiKeySetPlaceholder') : t('settings.llm.apiKeyEmptyPlaceholder')"
                />
              </label>
            </div>
            <div class="llm-options llm-toggles">
              <label>
                <input v-model="externalAsr.allow_public" type="checkbox" />
                <span>{{ t('settings.asr.externalAllowPublic') }}</span>
              </label>
              <label v-if="externalAsr.has_api_key">
                <input v-model="clearExternalAsrKey" type="checkbox" />
                <span>{{ t('settings.llm.clearApiKey') }}</span>
              </label>
            </div>
            <div class="llm-options llm-actions">
              <button class="btn primary sm" type="button" :disabled="savingExternalAsr || !externalAsr.base_url" @click="saveExternalAsrConfig(true)">
                {{ savingExternalAsr ? (t('settings.llm.saving') || '保存中…') : t('settings.asr.externalSaveAndUse') }}
              </button>
              <button class="btn ghost sm" type="button" :disabled="savingExternalAsr" @click="saveExternalAsrConfig(false)">
                {{ t('settings.asr.externalSave') }}
              </button>
            </div>
          </div>
        </div>
        <div v-if="asrList.length === 0" class="empty">
          {{ t('settings.engine.loading') }}
        </div>
      </div>
    </div>

    <!-- 声纹引擎 -->
    <div class="set-row engine-row">
      <div class="l">
        <span>{{ t('settings.engine.label') }}</span>
        <em>{{ t('view.settings.engine') }}</em>
      </div>
      <div class="d">{{ t('settings.engine.desc') }}</div>
      <div class="eng-list">
        <div
          v-for="key in engineList"
          :key="key"
          class="eng-row"
          :class="{ active: key === currentEngine, switching: key === switchingEngine }"
          @click="pickEngine(key)"
        >
          <div class="radio" />
          <div class="info">
            <div class="n">{{ engines[key]?.name || key }}</div>
            <div class="m">
              <b>{{ engines[key]?.params || '—' }}</b>
              <span class="sep">·</span>
              {{ engineSpeed(engines[key]) }}
              <span class="sep">·</span>
              {{ engineDescription(engines[key]) }}
            </div>
          </div>
          <span v-if="key === currentEngine" class="pill">{{ t('settings.asr.current') || '当前' }}</span>
          <span v-else-if="key === switchingEngine" class="pill">{{ t('settings.asr.switchingShort') || '切换中' }}</span>
        </div>
        <div v-if="engineList.length === 0" class="empty">
          {{ t('settings.engine.loading') }}
        </div>
      </div>
    </div>
    </div>

    <!-- LLM -->
    <div v-show="activeTab === 'llm'" class="set-single">
    <div v-if="llm && llmSettings" class="set-row llm-row">
      <div class="l llm-head">
        <span class="llm-title"><span>{{ t('view.settings.llm') }}</span><em>LLM</em></span>
        <button class="btn ghost sm help" type="button" @click="showLlmHelp" :title="t('settings.llm.help') || '配置说明'">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="12" cy="12" r="10" />
            <path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3M12 17h.01" />
          </svg>
          {{ t('settings.llm.help') || '配置说明' }}
        </button>
      </div>
      <div class="d">{{ t('view.settings.llm.desc') }}</div>
      <div class="toggle-group">
        <button
          :class="{ active: !llmSettings.enabled }"
          type="button"
          @click="toggleLlm(false)"
        >
          <span class="r" />
          <span>{{ t('settings.llm.off') }}</span>
        </button>
        <button
          :class="{ active: llmSettings.enabled }"
          type="button"
          @click="toggleLlm(true)"
        >
          <span class="r" />
          <span>{{ t('settings.llm.on') }}</span>
        </button>
      </div>
      <div class="llm-form">
        <label>
          <span>{{ t('settings.llm.provider') || '提供商' }}</span>
          <select v-model="llmSettings.provider" @change="pickLlmProvider(llmSettings.provider)">
            <option v-for="p in llmProviders" :key="p.key" :value="p.key">{{ p.label }}</option>
          </select>
        </label>
        <label class="model-field">
          <span>Model</span>
          <div class="model-picker">
            <div class="model-combo">
              <input
                v-model.trim="llmSettings.model"
                :title="llmSettings.model"
                placeholder="qwen2.5:1.5b"
                @focus="llmModelOptions.length && (modelDropdownOpen = true)"
                @blur="modelDropdownOpen = false"
              />
              <button
                v-if="llmModelOptions.length"
                type="button"
                class="combo-arrow"
                tabindex="-1"
                @mousedown.prevent="modelDropdownOpen = !modelDropdownOpen"
              >▾</button>
              <ul v-if="modelDropdownOpen && llmModelOptions.length" class="model-dropdown">
                <li
                  v-for="m in llmModelOptions"
                  :key="m"
                  :title="m"
                  :class="{ active: m === llmSettings.model }"
                  @mousedown.prevent="llmSettings.model = m; modelDropdownOpen = false"
                >{{ m }}</li>
              </ul>
            </div>
            <button
              type="button"
              class="btn ghost sm"
              :disabled="loadingLlmModels || !llmSettings.endpoint"
              @click="loadLlmModels"
            >
              {{ loadingLlmModels ? t('settings.llm.loadingModels') : t('settings.llm.loadModels') }}
            </button>
          </div>
        </label>
        <label class="full">
          <span>Endpoint</span>
          <input v-model.trim="llmSettings.endpoint" placeholder="http://127.0.0.1:11434/v1" />
        </label>
        <label class="full">
          <span>{{ t('settings.llm.apiKeyLabel') }}</span>
          <input
            v-model="llmApiKey"
            type="password"
            autocomplete="off"
            :placeholder="llmSettings.has_api_key ? t('settings.llm.apiKeySetPlaceholder') : t('settings.llm.apiKeyEmptyPlaceholder')"
          />
        </label>
      </div>
      <div class="llm-options llm-toggles">
        <label>
          <input v-model="llmSettings.allow_public" type="checkbox" />
          <span>{{ t('settings.llm.allowPublic') || '允许公网 endpoint' }}</span>
        </label>
        <label>
          <input v-model="llmSettings.mock" type="checkbox" />
          <span>{{ t('settings.llm.mock') || 'Mock 模式' }}</span>
        </label>
        <label v-if="llmSettings.has_api_key">
          <input v-model="clearLlmKey" type="checkbox" />
          <span>{{ t('settings.llm.clearApiKey') }}</span>
        </label>
      </div>
      <div class="llm-options llm-actions">
        <button class="btn primary sm" type="button" :disabled="savingLlm" @click="saveLlmConfig">
          {{ savingLlm ? (t('settings.llm.saving') || '保存中…') : (t('settings.llm.save') || '保存配置') }}
        </button>
        <button
          class="btn ghost sm"
          type="button"
          :disabled="!llm.enabled || savingLlm || testingLlm"
          @click="testLlmConfig"
        >
          {{ testingLlm ? t('view.settings.llm.testing') : t('view.settings.llm.test') }}
        </button>
        <button
          class="btn ghost sm prompts-open"
          type="button"
          :disabled="!llmPrompts"
          @click="showPrompts = true"
        >
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
            <polyline points="14 2 14 8 20 8" />
            <line x1="8" y1="13" x2="16" y2="13" />
            <line x1="8" y1="17" x2="13" y2="17" />
          </svg>
          {{ t('settings.llm.promptsOpen') || '编辑 Prompt 模板' }}
        </button>
      </div>
      <div v-if="llm.error" class="llm-error">{{ llm.error }}</div>
    </div>
    </div>

    <!-- Hotwords -->
    <div v-show="activeTab === 'hotwords'" class="set-single">
    <div class="set-row">
      <div class="l llm-head">
        <span><EmText :text="t('settings.hotwords.title')" /></span>
        <button type="button" class="btn ghost sm" @click="hotwordsBulkMode = !hotwordsBulkMode">
          {{ hotwordsBulkMode ? t('settings.hotwords.chipMode') : t('settings.hotwords.bulkMode') }}
        </button>
      </div>
      <div class="d">{{ t('settings.hotwords.hint') }}</div>
      <div class="hw-engines">
        <span class="hw-scope">Qwen3-ASR</span>
        <span class="hw-scope">Paraformer</span>
        <span class="hw-scope">External HTTP ASR</span>
        <span class="hw-scope">LLM Prompts</span>
      </div>
      <template v-if="!hotwordsBulkMode">
        <div class="hw-add-row">
          <input
            v-model="hotwordDraft"
            :placeholder="t('settings.hotwords.addPlaceholder')"
            @keydown.enter.prevent="addHotwordDraft"
          />
          <button type="button" class="btn ghost sm" :disabled="!hotwordDraft.trim()" @click="addHotwordDraft">
            + {{ t('settings.hotwords.addBtn') }}
          </button>
        </div>
        <div v-if="hotwordsList.length" class="hw-chips">
          <span v-for="w in hotwordsList" :key="w" class="hw-chip">
            <span>{{ w }}</span>
            <button type="button" :aria-label="w" @click="removeHotword(w)">×</button>
          </span>
        </div>
        <div v-else class="hw-empty">{{ t('settings.hotwords.empty') }}</div>
      </template>
      <textarea
        v-else
        v-model="hotwordsText"
        class="hotwords-input"
        rows="5"
        :placeholder="t('settings.hotwords.placeholder')"
      />
      <div class="llm-options" style="margin-top: 12px">
        <label>
          <input v-model="hotwordsIncludePeople" type="checkbox" />
          <span>{{ t('settings.hotwords.includePeople') }}</span>
        </label>
        <span class="hotwords-count">
          {{ t('settings.hotwords.effectiveCount', { count: hotwordsEffective.length }) }}
        </span>
      </div>
      <div v-if="peopleHotwords.length" class="hw-people-box">
        <small>{{ t('settings.hotwords.peoplePreview') }}</small>
        <div class="hw-chips">
          <span v-for="pw in peopleHotwords" :key="pw" class="hw-chip auto">{{ pw }}</span>
        </div>
      </div>
      <div class="llm-options llm-actions">
        <button class="btn primary sm" type="button" :disabled="savingHotwords" @click="saveHotwordsConfig">
          {{ savingHotwords ? (t('settings.llm.saving') || '保存中…') : t('settings.hotwords.save') }}
        </button>
      </div>
    </div>
    </div>

    <!-- Webhook -->
    <div v-show="activeTab === 'integrations'" class="set-single">
    <div v-if="webhook" class="set-row">
      <div class="l llm-head">
        <span><EmText :text="t('settings.webhook.title')" /></span>
        <span class="wh-proto">JSON POST · HMAC-SHA256</span>
      </div>
      <div class="d">{{ t('settings.webhook.hint') }}</div>
      <div class="llm-mode">
        <button
          type="button"
          :class="{ active: !webhook.enabled }"
          @click="webhook.enabled = false"
        >
          {{ t('settings.llm.off') || '关闭' }}
        </button>
        <button
          type="button"
          :class="{ active: webhook.enabled }"
          @click="webhook.enabled = true"
        >
          {{ t('settings.webhook.enabled') }}
        </button>
      </div>
      <div class="llm-form">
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
    </div>
    <PromptEditorDialog
      v-if="showPrompts && llmPrompts"
      :initial="llmPrompts"
      :saving="savingPrompts"
      @close="showPrompts = false"
      @save="savePrompts"
    />
  </section>
</template>

<style scoped>
.advanced-engines{margin-top:10px}.advanced-engines>summary{cursor:pointer;padding:10px 12px;border:1px solid var(--border);border-radius:7px;background:var(--ink-3);font:11px var(--mono);color:var(--text-2);user-select:none}.advanced-engines>summary:hover{border-color:var(--amber);color:var(--text)}.advanced-engines[open]>summary{margin-bottom:10px;border-color:var(--amber);color:var(--amber)}
.hotwords-input{width:100%;margin-top:10px;padding:10px 12px;border:1px solid var(--border);border-radius:7px;background:var(--ink-3);color:var(--text);font:12px/1.6 var(--mono);resize:vertical}
.hotwords-input:focus{outline:none;border-color:var(--amber)}
.hotwords-count{margin-left:auto;font:11px var(--mono);color:var(--text-3)}
.hw-engines{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
.hw-scope{padding:3px 8px;border-radius:999px;background:var(--ink-3);border:1px solid var(--border-soft);font:10px var(--mono);color:var(--text-3)}
.hw-add-row{display:flex;gap:8px;margin-top:12px}
.hw-add-row input{flex:1;padding:8px 12px;border:1px solid var(--border);border-radius:7px;background:var(--ink-3);color:var(--text);font:12px var(--mono)}
.hw-add-row input:focus{outline:none;border-color:var(--amber)}
.hw-chips{display:flex;flex-wrap:wrap;gap:7px;margin-top:10px}
.hw-chip{display:inline-flex;align-items:center;gap:6px;padding:5px 10px;border-radius:999px;background:var(--amber-soft);border:1px solid rgba(255,107,53,.35);color:var(--text);font:12px var(--mono)}
.hw-chip button{color:var(--amber);font-size:14px;line-height:1;cursor:pointer}
.hw-chip.auto{background:rgba(78,205,196,.09);border-color:rgba(78,205,196,.3);color:var(--teal)}
.hw-empty{margin-top:10px;padding:14px;border:1px dashed var(--border);border-radius:7px;color:var(--text-3);font:11px var(--mono);text-align:center}
.hw-people-box{margin-top:12px;padding-top:10px;border-top:1px solid var(--border-soft)}
.hw-people-box small{display:block;font:10px var(--mono);color:var(--text-3)}
.wh-proto{font:10px var(--mono);color:var(--text-3);padding:3px 8px;border-radius:999px;background:var(--ink-3);border:1px solid var(--border-soft)}
.wh-events{margin-top:12px;padding-top:10px;border-top:1px solid var(--border-soft)}
.wh-events-label{display:block;font:11px var(--mono);color:var(--text-3);margin-bottom:6px}
.preset-row{grid-column:1 / -1}.preset-cards{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-top:8px}.preset-card{display:flex;flex-direction:column;align-items:flex-start;gap:6px;padding:12px 14px;border:1px solid var(--border);border-radius:8px;background:var(--ink-3);text-align:left;cursor:pointer;transition:border-color .15s,background .15s}.preset-card:hover{border-color:var(--amber)}.preset-card.active{border-color:var(--amber);background:var(--amber-soft)}.preset-card b{font-size:13px;color:var(--text)}.preset-card small{font-size:11px;color:var(--text-3);line-height:1.45}@media(max-width:760px){.preset-cards{grid-template-columns:1fr}}
.eng-row-head{grid-column:1 / -1;display:flex;align-items:center;gap:14px;width:100%}.eng-row-head .info{flex:1;min-width:0}.eng-row-right{display:flex;align-items:center;gap:8px}.ext-cfg-btn{padding:6px 12px;border:1px solid rgba(255,107,53,.55);border-radius:6px;background:var(--amber-soft);color:var(--amber);font:11px var(--mono);cursor:pointer;white-space:nowrap;transition:background .15s,border-color .15s}.ext-cfg-btn:hover{border-color:var(--amber);background:rgba(255,107,53,.22)}.ext-asr-inline{grid-column:1 / -1;margin-top:4px;padding-top:12px;border-top:1px solid var(--border-soft);width:100%;cursor:default}
.ext-asr-hint{margin:0 0 10px;font-size:12px;color:var(--text-3)}
.model-picker{display:flex;gap:8px;align-items:center}
.model-combo{position:relative;flex:1;min-width:0;display:flex;align-items:center}
.model-combo input{width:100%;padding-right:28px}
.combo-arrow{position:absolute;right:6px;width:22px;height:22px;display:grid;place-items:center;color:var(--text-3);font-size:12px;cursor:pointer}
.combo-arrow:hover{color:var(--text)}
.model-dropdown{position:absolute;left:auto;right:0;top:calc(100% + 4px);z-index:20;min-width:100%;width:max-content;max-width:min(420px,76vw);max-height:240px;overflow-y:auto;list-style:none;margin:0;padding:4px;background:var(--ink-2);border:1px solid var(--border);border-radius:7px;box-shadow:0 8px 24px rgba(0,0,0,.45)}
.model-dropdown li{padding:7px 10px;border-radius:5px;font:12px var(--mono);color:var(--text-2);cursor:pointer;word-break:break-word}
.model-dropdown li:hover,.model-dropdown li.active{background:var(--amber-soft);color:var(--amber)}
.model-picker>button{white-space:nowrap;flex-shrink:0}
.set-wrap { padding: 32px 48px 48px; }
.set-head { display: flex; flex-wrap: wrap; align-items: flex-end; justify-content: space-between; gap: 18px; padding-bottom: 18px; border-bottom: 1px solid var(--border); margin-bottom: 20px; }
.set-tabs { display: flex; flex-wrap: wrap; gap: 8px; }
.set-tabs button { padding: 8px 14px; border: 1px solid var(--border); border-radius: 999px; background: var(--ink-2); color: var(--text-2); font: 12px var(--mono); cursor: pointer; transition: border-color .15s, background .15s, color .15s; }
.set-tabs button:hover { border-color: var(--amber); color: var(--text); }
.set-tabs button.active { border-color: var(--amber); background: var(--amber-soft); color: var(--amber); }
.set-single { display: grid; gap: 16px; max-width: 820px; }
.set-single .set-row { background: var(--ink-2); border: 1px solid var(--border-soft); border-radius: 8px; padding: 22px 24px; }
/* Page title styles are shared through components.css. */
.set-grid {
  display: grid;
  grid-template-columns: 1.15fr 1fr;
  align-items: start;
  gap: 16px;
}
.set-grid .set-row { background: var(--ink-2); border: 1px solid var(--border-soft); border-radius: 8px; padding: 22px 24px; }
.set-grid .set-row.asr-row { grid-column: 1; }
.set-grid .set-row.engine-row { grid-column: 2; }
@media (max-width: 1080px) {
  .set-wrap { padding: 24px 20px 40px; }
  .set-grid { grid-template-columns: 1fr; }
  .set-grid .set-row.asr-row,
  .set-grid .set-row.engine-row { grid-column: 1; }
}
.set-row { padding: 22px 24px; background: var(--ink-2); }
.set-row + .set-row { border-top: 1px solid var(--border-soft); }
.set-row .l {
  font-family: var(--serif);
  font-size: 18px;
  color: var(--text);
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin-bottom: 4px;
}
.set-row .l span { color: var(--text); }
.set-row .l em { font-style: italic; color: var(--amber); font-variation-settings: 'SOFT' 100, 'WONK' 1; opacity: 0.55; }
.set-row .d {
  font-family: var(--mono);
  font-size: 11px;
  color: var(--text-3);
  letter-spacing: 0.04em;
  line-height: 1.5;
  margin-bottom: 14px;
}
.eng-list { display: flex; flex-direction: column; gap: 0; border: 1px solid var(--border-soft); border-radius: 8px; overflow: hidden; }
.eng-row {
  display: grid;
  grid-template-columns: auto 1fr auto;
  gap: 14px;
  align-items: center;
  padding: 14px 18px;
  background: var(--ink-2);
  cursor: pointer;
  transition: background 0.15s;
  border-bottom: 1px solid var(--border-soft);
}
.eng-row:last-child { border-bottom: none; }
.eng-row:hover { background: var(--ink-3); }
.eng-row.readonly { cursor: default; }
.eng-row.readonly:hover { background: var(--ink-2); }
.eng-row.readonly.active:hover { background: var(--ink-3); }
.eng-row.switching { opacity: 0.72; pointer-events: none; }
.eng-row.disabled { opacity: 0.58; cursor: not-allowed; }
.eng-row.disabled:hover { background: var(--ink-2); }
.eng-row.active { background: var(--ink-3); }
.eng-list.compact .eng-row { padding: 12px 14px; }
.radio { width: 14px; height: 14px; border-radius: 50%; border: 1.5px solid var(--text-3); position: relative; }
.eng-row.active .radio { border-color: var(--amber); }
.eng-row.active .radio::after { content: ''; position: absolute; inset: 3px; border-radius: 50%; background: var(--amber); }
.info .n { font-family: var(--serif); font-size: 16px; color: var(--text); }
.info .m { font-family: var(--mono); font-size: 11px; color: var(--text-2); margin-top: 2px; }
.info .m b { color: var(--teal); font-weight: 500; margin-right: 4px; }
.info .m .sep { color: var(--text-3); margin: 0 4px; }
.info .m.muted { color: var(--text-3); line-height: 1.45; }
.pill {
  padding: 4px 8px;
  border: 1px solid var(--amber);
  border-radius: 999px;
  color: var(--amber);
  font-family: var(--mono);
  font-size: 10px;
  letter-spacing: 0.06em;
}

.swatch { width: 4px; height: 28px; border-radius: 2px; }
.toggle-group { display: inline-flex; gap: 0; border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }
.toggle-group button {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 14px;
  background: var(--ink-2);
  color: var(--text-2);
  font-family: 'Outfit', sans-serif;
  font-size: 12px;
  font-weight: 500;
  border: none;
  cursor: pointer;
  transition: all 0.15s;
}
.toggle-group button.active { background: var(--amber); color: var(--ink); }
.toggle-group button .r { width: 6px; height: 6px; border-radius: 50%; background: var(--text-3); }
.toggle-group button.active .r { background: var(--ink); }
.llm-status {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 12px;
  font-family: 'JetBrains Mono', monospace;
  font-size: 11px;
  color: var(--text-2);
  letter-spacing: 0.04em;
}
.llm-status b.on { color: var(--green); }
.llm-status b.off { color: var(--text-3); }
.llm-status .model { color: var(--text-3); }
.llm-head { justify-content: space-between; align-items: center; }
.llm-head .llm-title { display: flex; align-items: baseline; gap: 8px; }
.llm-form {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
  margin-top: 14px;
}
.llm-form label {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}
.llm-form label.full { grid-column: 1 / -1; }
.llm-form label span,
.llm-options label span {
  font-family: var(--mono);
  font-size: 10px;
  color: var(--text-3);
  letter-spacing: 0.06em;
}
.model-source{overflow-wrap:anywhere;color:var(--text-3)}
.run-provenance-hint{margin-top:12px;color:var(--text-3);font-size:10px;line-height:1.55}

.llm-secret-note {
  grid-column: 1 / -1;
  color: var(--text-muted);
  font-size: 0.82rem;
  line-height: 1.5;
}
.llm-form input,
.llm-form select {
  width: 100%;
  min-width: 0;
  height: 34px;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--ink-1);
  color: var(--text);
  padding: 0 10px;
  font-family: var(--mono);
  font-size: 11px;
}
.llm-options {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 12px;
}
.llm-options label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.llm-actions { margin-top: 6px; }
.llm-error {
  margin-top: 10px;
  font-family: var(--mono);
  font-size: 11px;
  line-height: 1.5;
  color: #ff5f6d;
}
.config-hint {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
  font-family: var(--mono);
  font-size: 10px;
  color: var(--text-3);
  letter-spacing: 0.05em;
}
.config-hint code { color: var(--amber); font-family: var(--mono); font-size: 10px; }
.about { font-family: 'JetBrains Mono', monospace; font-size: 12px; color: var(--text-2); line-height: 1.7; }
.about a { color: var(--amber); }
.about a:hover { text-decoration: underline; }
.empty { padding: 30px; text-align: center; color: var(--text-3); font-family: var(--mono); font-size: 12px; }

/* 移动端适配:主网格原本固定三列(1.6fr 1fr 1fr)且无断点,手机上引擎卡片被挤、内容看不全。
   窄屏改单列堆叠,取消 engine/asr-row 的跨行(span 2 在单列无意义且会留空行),
   LLM 表单两列改单列,外边距收紧。eng-row 内部 auto/1fr/auto 不动(外层单列后已有足够宽度)。 */
@media (max-width: 900px) {
  .set-wrap { padding: 24px 20px 32px; }
  .set-grid { grid-template-columns: 1fr; }
  .set-grid .set-row.engine-row,
  .set-grid .set-row.asr-row { grid-row: auto; }
  .llm-form { grid-template-columns: 1fr; }
  .llm-detail .help { margin-left: 0; }
}
</style>
