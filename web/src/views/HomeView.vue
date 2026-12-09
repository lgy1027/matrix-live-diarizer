<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { listMeetings, uploadMeeting, type Meeting } from '../api/product'
import { fmtClock, fmtDate } from '../utils/format'

const router = useRouter()
const { t } = useI18n()
const file = ref<File | null>(null)
const input = ref<HTMLInputElement | null>(null)
const mode = ref<'quick' | 'meeting'>('meeting')
const busy = ref(false)
const progress = ref(0)
const error = ref('')
const dragging = ref(false)
const recent = ref<Meeting[]>([])

function choose(next?: File | null) {
  if (!next) return
  file.value = next
  error.value = ''
}

async function submit() {
  if (!file.value || busy.value) return
  busy.value = true
  progress.value = 0
  error.value = ''
  try {
    await uploadMeeting(file.value, mode.value, value => { progress.value = value })
    await router.push({ name: 'meetings', query: { processing: '1' } })
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : String(reason)
  } finally {
    busy.value = false
  }
}

onMounted(async () => {
  try {
    recent.value = (await listMeetings({ limit: 5 })).items
  } catch {
    recent.value = []
  }
})
</script>

<template>
  <section class="product-page home">
    <header class="hero">
      <div class="eyebrow">{{ t('product.home.eyebrow') }}</div>
      <h1>{{ t('product.home.title') }}</h1>
      <p>{{ t('product.home.lead') }}</p>
    </header>

    <div class="entry-grid">
      <section class="entry upload-entry" :class="{ dragging, chosen: file }">
        <button
          class="file-target"
          type="button"
          @click="input?.click()"
          @dragenter.prevent="dragging = true"
          @dragover.prevent="dragging = true"
          @dragleave.prevent="dragging = false"
          @drop.prevent="dragging = false; choose($event.dataTransfer?.files?.[0])"
        >
          <span class="entry-icon">↥</span>
          <b>{{ file?.name || t('product.home.chooseFile') }}</b>
          <small>{{ file ? t('product.home.replaceFile') : t('product.home.fileHint') }}</small>
        </button>
        <input ref="input" class="sr-only" type="file" accept="audio/*,.mp4,.m4a,.wav,.mp3,.flac,.ogg" @change="choose(($event.target as HTMLInputElement).files?.[0])">

        <div v-if="file" class="upload-options">
          <label :class="{ active: mode === 'meeting' }">
            <input v-model="mode" value="meeting" type="radio">
            <span><b>{{ t('product.home.meetingMode') }}</b><small>{{ t('product.home.meetingModeHint') }}</small></span>
          </label>
          <label :class="{ active: mode === 'quick' }">
            <input v-model="mode" value="quick" type="radio">
            <span><b>{{ t('product.home.quickMode') }}</b><small>{{ t('product.home.quickModeHint') }}</small></span>
          </label>
          <button class="primary-action" type="button" :disabled="busy" @click="submit">
            {{ busy ? t('product.home.uploading', { progress }) : t('product.home.start') }}
          </button>
          <div v-if="busy" class="progress" aria-hidden="true"><i :style="{ width: `${progress}%` }" /></div>
        </div>
      </section>

      <button class="entry live-entry" type="button" @click="router.push({ name: 'live' })">
        <span class="live-mark"><i /></span>
        <span class="entry-copy"><b>{{ t('product.home.live') }}</b><small>{{ t('product.home.liveHint') }}</small></span>
        <span class="arrow">→</span>
      </button>
    </div>

    <p v-if="error" class="error" role="alert">{{ error }}</p>

    <section v-if="recent.length" class="recent-section">
      <div class="recent-head">
        <h2>{{ t('view.live.recent') }}</h2>
        <button type="button" class="view-all" @click="router.push({ name: 'meetings' })">
          {{ t('product.meetings.title') }} →
        </button>
      </div>
      <div class="recent-list">
        <button
          v-for="m in recent"
          :key="m.id"
          type="button"
          class="recent-item"
          @click="router.push({ name: 'meeting-detail', params: { id: m.id } })"
        >
          <span class="status" :class="m.status">{{ t(`product.meeting.status.${m.status}`) }}</span>
          <strong class="title">{{ m.title }}</strong>
          <span class="meta">{{ fmtClock(m.duration_sec || 0) }} · {{ fmtDate(m.created_at) }}</span>
          <span class="go">→</span>
        </button>
      </div>
    </section>
  </section>
</template>

<style scoped>
.home{max-width:1100px;padding-top:32px}
.hero{max-width:720px}
.hero h1{font:500 clamp(28px,3.6vw,42px)/1.12 var(--serif);letter-spacing:-.025em;margin:10px 0 12px}
.hero p{font-size:14px;color:var(--text-2);max-width:600px;line-height:1.6}
.entry-grid{display:grid;grid-template-columns:1.25fr .75fr;gap:14px;margin-top:28px}
.entry{position:relative;min-height:200px;border:1px solid var(--border);background:var(--ink-2);border-radius:12px;overflow:hidden}
.file-target{width:100%;min-height:198px;padding:28px 24px;display:flex;flex-direction:column;align-items:flex-start;justify-content:flex-end;text-align:left}
.entry-icon{margin-bottom:auto;color:var(--amber);font:30px/1 var(--mono)}
.entry b{font-size:18px;max-width:100%;overflow-wrap:anywhere}
.entry small{display:block;color:var(--text-3);margin-top:6px;font-size:12px}
.upload-entry{transition:border-color .2s,background .2s}
.upload-entry:hover,.upload-entry.dragging{border-color:var(--amber);background:linear-gradient(145deg,var(--ink-2),var(--amber-soft))}
.upload-entry.chosen{min-height:300px}
.upload-options{padding:0 22px 22px;display:grid;grid-template-columns:1fr 1fr auto;gap:10px}
.upload-options label{display:flex;gap:9px;padding:11px;border:1px solid var(--border);border-radius:8px;cursor:pointer}
.upload-options label.active{border-color:rgba(255,107,53,.6);background:var(--amber-soft)}
.upload-options label input{accent-color:var(--amber);margin-top:3px}
.upload-options label span{min-width:0}
.upload-options label b{font-size:13px}
.upload-options label small{font-size:11px;line-height:1.35}
.progress{grid-column:1/-1;height:3px;background:var(--ink-4);border-radius:3px;overflow:hidden}
.progress i{display:block;height:100%;background:var(--amber)}
.live-entry{display:flex;flex-direction:column;align-items:flex-start;padding:28px 24px;text-align:left;transition:border-color .2s,transform .2s}
.live-entry:hover{border-color:var(--amber);transform:translateY(-2px)}
.live-mark{width:52px;height:52px;border:1px solid rgba(255,107,53,.45);border-radius:50%;display:grid;place-items:center;margin-bottom:auto;box-shadow:0 0 0 10px rgba(255,107,53,.05)}
.live-mark i{width:15px;height:15px;border-radius:50%;background:var(--amber);box-shadow:0 0 18px rgba(255,107,53,.75)}
.entry-copy{display:block}
.arrow{position:absolute;right:22px;bottom:24px;color:var(--amber);font-size:20px}
.error{color:var(--red);margin-top:14px}
.recent-section{margin-top:32px}
.recent-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px}
.recent-head h2{font:12px var(--mono);color:var(--text-3);text-transform:uppercase;letter-spacing:.08em}
.view-all{font:11px var(--mono);color:var(--amber)}
.recent-list{display:grid;gap:6px}
.recent-item{display:grid;grid-template-columns:72px 1fr auto auto;align-items:center;gap:14px;padding:12px 16px;background:var(--ink-2);border:1px solid var(--border-soft);border-radius:8px;text-align:left;transition:border-color .15s,background .15s}
.recent-item:hover{border-color:var(--border);background:var(--ink-3)}
.recent-item .status{font:9px var(--mono);text-transform:uppercase;color:var(--text-3)}
.recent-item .status.ready{color:var(--green)}
.recent-item .status.processing{color:var(--teal)}
.recent-item .status.failed{color:var(--red)}
.recent-item .title{font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.recent-item .meta{font:10px var(--mono);color:var(--text-3)}
.recent-item .go{color:var(--amber)}
.sr-only{position:absolute;width:1px;height:1px;clip:rect(0,0,0,0);overflow:hidden}
.primary-action:disabled{opacity:.55;cursor:wait}
@media(max-width:800px){.entry-grid{grid-template-columns:1fr}.entry,.file-target,.live-entry{min-height:170px}.upload-options{grid-template-columns:1fr}.progress{grid-column:1}.recent-item{grid-template-columns:60px 1fr auto}.recent-item .meta{display:none}}
</style>
