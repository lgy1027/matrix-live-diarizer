<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { fmtSec } from '../utils/format'

const props = withDefaults(
  defineProps<{
    src?: string
    pcm?: Float32Array | null
    sampleRate?: number
  }>(),
  {
    src: '',
    pcm: null,
    sampleRate: 16000,
  },
)

const emit = defineEmits<{ timeupdate: [currentTime: number] }>()

const { t } = useI18n()
const audioEl = ref<HTMLAudioElement | null>(null)
const playing = ref(false)
const muted = ref(false)
const currentTime = ref(0)
const duration = ref(0)
const rates = [1, 1.25, 1.5, 2] as const
const rateIndex = ref(0)

// Web Audio API state for local PCM (avoids CSP fetch/blob restrictions & autoplay blocks)
let webCtx: AudioContext | null = null
let webBuffer: AudioBuffer | null = null
let webSource: AudioBufferSourceNode | null = null
let webGain: GainNode | null = null
let webStartCtxTime = 0
let webStartOffset = 0
let webTimer: number | undefined

const usePcm = computed(() => Boolean(props.pcm && props.pcm.length > 0))

const progressPct = computed(() => {
  if (!duration.value || !Number.isFinite(duration.value)) return 0
  return Math.min(100, Math.max(0, (currentTime.value / duration.value) * 100))
})

function stopWebTimer() {
  if (webTimer !== undefined) {
    window.clearInterval(webTimer)
    webTimer = undefined
  }
}

function stopWebSource() {
  stopWebTimer()
  if (webSource) {
    webSource.onended = null
    try { webSource.stop() } catch { /* already stopped */ }
    webSource.disconnect()
    webSource = null
  }
}

function disposeWebAudio() {
  stopWebSource()
  webBuffer = null
  if (webGain) {
    webGain.disconnect()
    webGain = null
  }
  if (webCtx) {
    void webCtx.close().catch(() => {})
    webCtx = null
  }
}

function ensurePcmBuffer(): boolean {
  const pcm = props.pcm
  if (!pcm || pcm.length === 0) return false
  if (webCtx && webBuffer) return true
  const Ctx = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext
  const ctx = new Ctx()
  const rate = props.sampleRate || 16000
  const buf = ctx.createBuffer(1, pcm.length, rate)
  buf.getChannelData(0).set(pcm)
  const gain = ctx.createGain()
  gain.gain.value = muted.value ? 0 : 1
  gain.connect(ctx.destination)
  webCtx = ctx
  webBuffer = buf
  webGain = gain
  duration.value = buf.duration
  return true
}

async function startWebPlay(offsetSec: number) {
  if (!ensurePcmBuffer() || !webCtx || !webBuffer || !webGain) return
  stopWebSource()
  if (webCtx.state === 'suspended') {
    await webCtx.resume()
  }
  const rate = rates[rateIndex.value]
  const clamped = Math.min(Math.max(0, offsetSec), webBuffer.duration)
  const srcNode = webCtx.createBufferSource()
  srcNode.buffer = webBuffer
  srcNode.playbackRate.value = rate
  srcNode.connect(webGain)
  webStartOffset = clamped
  webStartCtxTime = webCtx.currentTime
  currentTime.value = clamped
  playing.value = true
  srcNode.onended = () => {
    if (webSource !== srcNode) return
    stopWebTimer()
    webSource = null
    playing.value = false
    currentTime.value = webBuffer?.duration || 0
    emit('timeupdate', currentTime.value)
  }
  webSource = srcNode
  srcNode.start(0, clamped)
  webTimer = window.setInterval(() => {
    if (!webCtx || !webBuffer || !playing.value) return
    const elapsed = (webCtx.currentTime - webStartCtxTime) * rate
    const pos = Math.min(webBuffer.duration, webStartOffset + elapsed)
    currentTime.value = pos
    emit('timeupdate', pos)
  }, 80)
}

function pauseWebPlay() {
  if (webCtx && webBuffer && playing.value) {
    const rate = rates[rateIndex.value]
    const elapsed = (webCtx.currentTime - webStartCtxTime) * rate
    currentTime.value = Math.min(webBuffer.duration, webStartOffset + elapsed)
  }
  stopWebSource()
  playing.value = false
}

function syncMeta() {
  const el = audioEl.value
  if (!el) return
  if (Number.isFinite(el.duration) && el.duration > 0) {
    duration.value = el.duration
  }
}

function onTimeUpdate() {
  const el = audioEl.value
  if (!el) return
  currentTime.value = el.currentTime || 0
  syncMeta()
  emit('timeupdate', currentTime.value)
}

function onEnded() {
  playing.value = false
}

function togglePlay() {
  if (usePcm.value) {
    if (playing.value) {
      pauseWebPlay()
    } else {
      const startAt = currentTime.value >= duration.value ? 0 : currentTime.value
      void startWebPlay(startAt)
    }
    return
  }
  const el = audioEl.value
  if (!el) return
  if (el.paused) {
    void el.play()
  } else {
    el.pause()
  }
}

function onScrub(e: Event) {
  const val = Number((e.target as HTMLInputElement).value)
  if (!Number.isFinite(val)) return
  currentTime.value = val
  if (usePcm.value) {
    if (playing.value) {
      void startWebPlay(val)
    }
    return
  }
  if (audioEl.value) {
    audioEl.value.currentTime = val
  }
}

function cycleRate() {
  rateIndex.value = (rateIndex.value + 1) % rates.length
  if (usePcm.value) {
    if (playing.value && webCtx && webBuffer) {
      const prevRate = rates[(rateIndex.value + rates.length - 1) % rates.length]
      const pos = Math.min(
        webBuffer.duration,
        webStartOffset + (webCtx.currentTime - webStartCtxTime) * prevRate,
      )
      void startWebPlay(pos)
    }
    return
  }
  if (audioEl.value) {
    audioEl.value.playbackRate = rates[rateIndex.value]
  }
}

function toggleMute() {
  muted.value = !muted.value
  if (webGain) {
    webGain.gain.value = muted.value ? 0 : 1
  }
  if (audioEl.value) {
    audioEl.value.muted = muted.value
  }
}

function load() {
  if (usePcm.value) {
    disposeWebAudio()
    currentTime.value = 0
    playing.value = false
    duration.value = (props.pcm?.length || 0) / (props.sampleRate || 16000)
    return
  }
  currentTime.value = 0
  duration.value = 0
  playing.value = false
  audioEl.value?.load()
}

function seekTo(sec: number, autoplay = true) {
  if (usePcm.value) {
    currentTime.value = sec
    if (autoplay) void startWebPlay(sec)
    return
  }
  const el = audioEl.value
  if (!el) return
  const apply = () => {
    el.currentTime = sec
    currentTime.value = sec
    if (autoplay) void el.play()
  }
  if (el.readyState >= 1) {
    apply()
  } else {
    el.addEventListener('loadedmetadata', apply, { once: true })
    el.load()
  }
}

watch(
  () => [props.pcm, props.src] as const,
  ([pcm]) => {
    disposeWebAudio()
    currentTime.value = 0
    playing.value = false
    if (pcm && pcm.length > 0) {
      duration.value = pcm.length / (props.sampleRate || 16000)
    } else {
      duration.value = 0
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  disposeWebAudio()
})

defineExpose({
  load,
  play: () => (usePcm.value ? startWebPlay(currentTime.value) : audioEl.value?.play()),
  pause: () => (usePcm.value ? pauseWebPlay() : audioEl.value?.pause()),
  seekTo,
})
</script>

<template>
  <div class="audio-player">
    <audio
      v-if="!usePcm && src"
      ref="audioEl"
      :src="src"
      preload="auto"
      @loadedmetadata="syncMeta"
      @durationchange="syncMeta"
      @timeupdate="onTimeUpdate"
      @play="playing = true"
      @pause="playing = false"
      @ended="onEnded"
    />
    <button
      type="button"
      class="play-btn"
      :aria-label="playing ? t('player.pause') : t('player.play')"
      @click="togglePlay"
    >
      <span v-if="playing">❚❚</span>
      <span v-else class="tri">▶</span>
    </button>
    <span class="time">{{ fmtSec(currentTime) }} <em>/</em> {{ fmtSec(duration) }}</span>
    <input
      class="track"
      type="range"
      min="0"
      :max="duration || 0"
      step="0.05"
      :value="currentTime"
      :disabled="!duration"
      :aria-label="t('player.seek')"
      :style="{ '--p': `${progressPct}%` }"
      @input="onScrub"
    >
    <button
      type="button"
      class="meta-btn"
      :aria-label="t('player.speed')"
      @click="cycleRate"
    >
      {{ rates[rateIndex] }}×
    </button>
    <button
      type="button"
      class="meta-btn"
      :aria-label="muted ? t('player.unmute') : t('player.mute')"
      @click="toggleMute"
    >
      {{ muted ? '🔇' : '🔊' }}
    </button>
  </div>
</template>

<style scoped>
.audio-player {
  display: flex;
  align-items: center;
  gap: 12px;
  width: 100%;
  padding: 10px 14px;
  background: var(--ink-2);
  border: 1px solid var(--border);
  border-radius: 10px;
}

.play-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  flex-shrink: 0;
  border-radius: 999px;
  background: var(--amber);
  color: #160d09;
  font-size: 11px;
  font-weight: 700;
  transition: transform 0.12s, filter 0.12s;
}

.play-btn:hover {
  filter: brightness(1.08);
  transform: scale(1.04);
}

.play-btn .tri {
  margin-left: 2px;
}

.time {
  flex-shrink: 0;
  min-width: 84px;
  font: 12px var(--mono);
  color: var(--text);
  font-variant-numeric: tabular-nums;
}

.time em {
  font-style: normal;
  color: var(--text-3);
}

.track {
  -webkit-appearance: none;
  appearance: none;
  flex: 1;
  height: 6px;
  border-radius: 999px;
  background: linear-gradient(
    90deg,
    var(--amber) var(--p, 0%),
    rgba(255, 255, 255, 0.16) var(--p, 0%)
  );
  outline: none;
  cursor: pointer;
}

.track:disabled {
  opacity: 0.45;
  cursor: default;
}

.track::-webkit-slider-thumb {
  -webkit-appearance: none;
  appearance: none;
  width: 14px;
  height: 14px;
  border-radius: 999px;
  background: var(--amber);
  border: 2px solid #fff3ed;
  box-shadow: 0 0 8px rgba(255, 107, 53, 0.55);
  cursor: pointer;
  transition: transform 0.12s;
}

.track:hover::-webkit-slider-thumb {
  transform: scale(1.18);
}

.track::-moz-range-thumb {
  width: 14px;
  height: 14px;
  border-radius: 999px;
  background: var(--amber);
  border: 2px solid #fff3ed;
  box-shadow: 0 0 8px rgba(255, 107, 53, 0.55);
  cursor: pointer;
}

.meta-btn {
  flex-shrink: 0;
  padding: 5px 8px;
  border-radius: 6px;
  border: 1px solid var(--border-soft);
  background: var(--ink-3);
  color: var(--text-2);
  font: 11px var(--mono);
}

.meta-btn:hover {
  border-color: var(--amber);
  color: var(--amber);
}
</style>
