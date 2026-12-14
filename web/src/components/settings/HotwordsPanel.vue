<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { getHotwordsSettings, saveHotwordsSettings, type HotwordsSettings } from '../../api/engines'
import EmText from '../EmText.vue'

const { t } = useI18n()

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

async function load() {
  try {
    const hw = await getHotwordsSettings()
    hotwordsList.value = hw.words
    hotwordsText.value = hw.raw_text
    hotwordsIncludePeople.value = hw.include_people
    hotwordsEffective.value = hw.effective_words
  } catch {
    /* ignore */
  }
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

onMounted(load)
</script>

<template>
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
</template>

<style scoped>
.set-row { background: var(--ink-2); border: 1px solid var(--border-soft); border-radius: 8px; padding: 22px 24px; }
.l { font-family: var(--serif); font-size: 18px; color: var(--text); display: flex; align-items: baseline; justify-content: space-between; gap: 8px; margin-bottom: 4px; }
.d { font-family: var(--mono); font-size: 11px; color: var(--text-3); margin-bottom: 12px; }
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
.llm-options{display:flex;flex-wrap:wrap;align-items:center;gap:14px;margin-top:10px}
.llm-options label{display:inline-flex;align-items:center;gap:7px;font:12px var(--mono);color:var(--text-2);cursor:pointer}
.llm-options input[type="checkbox"]{accent-color:var(--amber)}
.llm-actions{margin-top:14px}
</style>
