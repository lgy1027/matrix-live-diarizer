import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
// 注: 'computed' 仅用于 segments/speakers 等响应式数据,timer 用普通函数
import { useRouter } from 'vue-router'
import { LiveWs, type AsrMessage, type FinalUtterance, type WsState } from '../ws/liveStream'
import { useAuthStore } from './auth'
import { startMic, floatToInt16, rms, resampleTo16k, resampleStereoTo16k, type AudioCaptureMode, type MicHandle } from '../utils/audio'
import { i18n } from '../i18n'

export interface LiveSegment {
  id: number
  speaker: string
  text: string            // 服务端最终文本
  displayed: string       // 打字机当前显示到第几个字
  typewriterId?: number   // setTimeout 链 ID,新 ASR 到达时清掉旧链
  time: string
  words?: { text: string; start: number; end: number }[]
  status?: 'transcribing' | 'normal' | 'stale' | 'timeout'
  seq?: number            // 用于占位段 ↔ ASR 结果配对
  score?: number          // 声纹识别置信度 0-1,来自后端 compare_and_identify
  start?: number
  end?: number
  timebase?: 'meeting'
  isFinal?: boolean
  speakerState?: 'unknown' | 'provisional' | 'final'
  suggestedPersonName?: string
}

export const useLiveStore = defineStore('live', () => {
  const auth = useAuthStore()
  const router = useRouter()
  const clientId = ref<string>('studio_' + Math.random().toString(36).slice(2, 10))
  const sessionId = ref<string | null>(null)
  const sessionTitle = ref<string | null>(null)
  const refinementStatus = ref<'idle'|'queued'|'ready'|'unavailable'>('idle')
  const refinementJobId = ref<string | null>(null)
  const wsState = ref<WsState>('idle')
  const rec = ref(false)
  const finalizing = ref(false)
  const recRMS = ref(0)
  const recStart = ref(0)
  const recTimer = ref(0)
  const segments = ref<LiveSegment[]>([])
  const speakers = ref<Map<string, number>>(new Map())
  // 友好名:Spk_xxx → Speaker N (N 按会话内首次出现的顺序)
  // 同会话内稳定:同一个 Spk_xxx 始终映射到同一个 N
  const sessionSpeakers = ref<Map<string, number>>(new Map())
  const sessionPersonNames = ref<Map<string, string>>(new Map())

  const segCount = computed(() => segments.value.length)
  const spkCount = computed(() => speakers.value.size)
  const recTick = () => rec.value ? Math.floor((Date.now() - recStart.value) / 1000) : 0

  let mic: MicHandle | null = null
  let ws: LiveWs | null = null
  let timerId: ReturnType<typeof setInterval> | null = null
  let segSeq = 0
  let finalizeResolver: (() => void) | null = null
  const pendingTimeouts = new Set<number>()

  function startTypewriter(target: LiveSegment, fullText: string, _startFrom = 0) {
    if (target.typewriterId) {
      clearTimeout(target.typewriterId)
      target.typewriterId = undefined
    }
    target.displayed = fullText
  }

  function registerSpeaker(speaker: string) {
    if (!speaker) return
    const cur = speakers.value.get(speaker) || 0
    speakers.value.set(speaker, cur + 1)
    speakers.value = new Map(speakers.value)
    if (speaker.startsWith('Spk_') && !sessionSpeakers.value.has(speaker)) {
      sessionSpeakers.value.set(speaker, sessionSpeakers.value.size + 1)
      sessionSpeakers.value = new Map(sessionSpeakers.value)
    }
  }

  function onMessage(m: AsrMessage) {
    if ('type' in m && (m.type === 'meeting' || m.type === 'meeting_finalized')) {
      sessionId.value = m.meeting_id
      if (m.type === 'meeting') sessionTitle.value = m.title
      if (m.type === 'meeting_finalized') {
        refinementStatus.value = m.refinement_status
        refinementJobId.value = m.job_id || null
        if (finalizeResolver) {
          const resolve = finalizeResolver
          finalizeResolver = null
          resolve()
        }
      }
      return
    }
    if ('type' in m && m.type === 'renamed') {
      sessionTitle.value = m.title
      if (m.meeting_id) sessionId.value = m.meeting_id
      return
    }
    // 转写中占位: VAD 进入 SPEECH 时服务端立刻推这条消息
    if ('type' in m && m.type === 'transcribing') {
      const seq = m.seq as number
      // 如果已有占位段,标 stale(折叠成灰色细行)
      const existing = segments.value.find(s => s.status === 'transcribing')
      if (existing) {
        existing.status = 'stale'
      }
      segments.value.push({
        id: ++segSeq,
        speaker: '',
        text: '',
        displayed: `▌ ${i18n.global.t('live.transcribing')}`,
        status: 'transcribing',
        seq,
        time: new Date().toLocaleTimeString('zh-CN', { hour12: false }),
      })
      // 8s 超时兜底(超过则置为 timeout,UI 折叠)
      const tid = window.setTimeout(() => {
        pendingTimeouts.delete(tid)
        const ph = segments.value.find(s => s.seq === seq && s.status === 'transcribing')
        if (ph && !ph.text) ph.status = 'timeout'
      }, 8000)
      pendingTimeouts.add(tid)
      return
    }
    // 局部预览: 说话满 1.1s 起每秒推送当前缓冲的识别预览
    if ('type' in m && m.type === 'partial') {
      const ph = segments.value.find(s => (s.status === 'transcribing' || s.status === 'timeout') && s.seq === m.seq)
      if (ph && m.text) {
        ph.status = 'transcribing'
        ph.text = m.text
        ph.displayed = m.text
      }
      return
    }
    if ('speaker' in m && m.speaker === 'SYSTEM') {
      if ('text' in m && m.text === 'LINK_IDLE_TIMEOUT') {
        stopRec()
      }
      return
    }
    // ASR 片段
    if ('text' in m && 'speaker' in m && m.speaker !== 'SYSTEM') {
      const asr = m as FinalUtterance
      registerSpeaker(asr.speaker)
      // 在线声纹预标定：高置信度自动匹配直接映射显示人名
      if (asr.person_name && asr.speaker_state === 'final') {
        sessionPersonNames.value.set(asr.speaker, asr.person_name)
        sessionPersonNames.value = new Map(sessionPersonNames.value)
      }
      // 如果有匹配 seq 的占位段,用 ASR 结果替换它(而不是创建新段)
      const placeholder = segments.value.find(s => s.status === 'transcribing' && s.seq === asr.seq)
      if (placeholder) {
        placeholder.speaker = asr.speaker
        placeholder.text = asr.text
        placeholder.status = 'normal'
        placeholder.displayed = ''
        placeholder.time = asr.time || placeholder.time
        placeholder.seq = undefined
        if (asr.words) placeholder.words = asr.words
        placeholder.start = asr.start
        placeholder.end = asr.end
        placeholder.timebase = asr.timebase
        placeholder.isFinal = asr.is_final
        placeholder.speakerState = asr.speaker_state
        if (asr.person_name && asr.speaker_state !== 'final') {
          placeholder.suggestedPersonName = asr.person_name
        }
        if (typeof asr.score === 'number') placeholder.score = asr.score
        startTypewriter(placeholder, asr.text, 0)
        return
      }
      // 服务端已经做过 get_incremental_text(),这里 asr.text 是增量(不是完整文本)
      // bug-fix: 之前 last.text = asr.text (覆盖) 导致后续 ASR 把前面覆盖,只剩一段
      // 正确: last.text += asr.text (追加)
      const last = segments.value[segments.value.length - 1]
      const isMerge = last && last.speaker === asr.speaker

      let target: LiveSegment

      if (isMerge) {
        // merge: 把增量字符追加到 last.text,清掉旧打字机链,新链从 displayed 继续
        last.text = (last.text || '') + asr.text
        if (asr.words) last.words = [...(last.words || []), ...asr.words]
        last.start = Math.min(last.start ?? asr.start, asr.start)
        last.end = Math.max(last.end ?? asr.end, asr.end)
        last.timebase = asr.timebase
        last.isFinal = asr.is_final
        last.speakerState = asr.speaker_state
        if (asr.person_name && asr.speaker_state !== 'final') {
          last.suggestedPersonName = asr.person_name
        }
        if (typeof asr.score === 'number') last.score = asr.score
        if (last.typewriterId) {
          clearTimeout(last.typewriterId)
          last.typewriterId = undefined
        }
        target = last
      } else {
        // 新段:创建 + push
        target = {
          id: ++segSeq,
          speaker: asr.speaker,
          text: asr.text,
          displayed: '',
          time: asr.time || new Date().toLocaleTimeString('zh-CN', { hour12: false }),
          words: asr.words,
          score: typeof asr.score === 'number' ? asr.score : undefined,
          start: asr.start,
          end: asr.end,
          timebase: asr.timebase,
          isFinal: asr.is_final,
          speakerState: asr.speaker_state,
          suggestedPersonName: asr.person_name && asr.speaker_state !== 'final' ? asr.person_name : undefined,
        }
        segments.value.push(target)
      }

      const fullText = target.text
      const startFrom = Math.min(target.displayed.length, fullText.length)
      startTypewriter(target, fullText, startFrom)
    }
  }

  // 说话人手动覆盖:session 内本地生效,刷新重置
  // 不持久化到数据库,跟"实时显示"对齐
  const speakerOverride = ref<Map<number, string>>(new Map())

  function renameSpeakerGlobal(rawSpeaker: string, newName: string) {
    const clean = newName.trim()
    if (!rawSpeaker || !clean) return
    const next = new Map(speakerOverride.value)
    for (const seg of segments.value) {
      if (seg.speaker === rawSpeaker) {
        next.set(seg.id, clean)
      }
    }
    speakerOverride.value = next
  }

  function renameSegmentSpeaker(segId: number, newName: string) {
    if (!newName) return
    speakerOverride.value.set(segId, newName)
    speakerOverride.value = new Map(speakerOverride.value)  // Vue 响应式触发
  }

  function revertSegmentRename(segId: number) {
    speakerOverride.value.delete(segId)
    speakerOverride.value = new Map(speakerOverride.value)
  }

  function mergeSegmentSpeaker(segId: number, targetSpeakerId: string) {
    const seg = segments.value.find(s => s.id === segId)
    if (!seg) return
    // 直接修改 speaker,让 getDisplayName 派生出 target 的友好名
    seg.speaker = targetSpeakerId
    // 清掉 override(避免覆盖)
    speakerOverride.value.delete(segId)
    speakerOverride.value = new Map(speakerOverride.value)
  }

  function getDisplayName(seg: LiveSegment): string {
    // override 优先(用户手动改的名字)
    const overridden = speakerOverride.value.get(seg.id)
    if (overridden) return overridden
    const autoName = sessionPersonNames.value.get(seg.speaker)
    if (autoName) return autoName

    if (!seg.speaker) return i18n.global.t('speaker.unknown')
    if (seg.speaker === 'SYSTEM') return 'SYSTEM'
    if (seg.speaker.startsWith('Spk_')) {
      const n = sessionSpeakers.value.get(seg.speaker)
      return n !== undefined ? `Speaker ${n}` : i18n.global.t('speaker.unknown')
    }
    // 已注册声纹的 ID (非 Spk_ 前缀) — 走 speakers store 解析别名
    // 这里先返回原值;后续 commit 接 alias
    return seg.speaker
  }

  // 简单版: 找出 a → b 的新增部分 (类似 SequenceMatcher)
  function diffText(a: string, b: string): string | null {
    if (b.length <= a.length) return null
    if (b.startsWith(a)) return b
    // 找最长公共前缀
    let i = 0
    while (i < a.length && i < b.length && a[i] === b[i]) i++
    if (i < a.length * 0.6) return null
    return b.slice(i)
  }

  async function startRec(
    initialTitle?: string,
    opts?: { includeSystemAudio?: boolean; mode?: AudioCaptureMode },
  ) {
    if (rec.value) return
    sessionTitle.value = initialTitle?.trim() || null
    sessionId.value = null
    refinementStatus.value = 'idle'
    refinementJobId.value = null
    clearTypewriters()
    segments.value = []
    speakers.value = new Map()
    sessionSpeakers.value = new Map()
    sessionPersonNames.value = new Map()
    speakerOverride.value = new Map()
    segSeq = 0
    recStart.value = Date.now()
    rec.value = true
    try {
      const handle = await startMic({
        includeSystemAudio: opts?.includeSystemAudio,
        mode: opts?.mode,
        onSystemAudioEnded: () => {
          window.toast?.(i18n.global.t('product.live.systemAudioEnded'), 'info')
        },
      })
      if (!rec.value) {
        handle.stop()
        return
      }
      mic = handle
      // bug-fix: 浏览器可能忽略 sampleRate:16000,实际 48kHz — 实时降采样到 16kHz
      const fromRate = mic.actualSampleRate
      const channels = mic.channels
      const needResample = fromRate !== 16000
      if (needResample) {
        console.info(`[live] 降采样 ${fromRate}→16000 Hz (${channels}ch)`)
      }
      mic.onFrame((inp) => {
        if (!mic) return
        recRMS.value = rms(inp)
        const pcm16k = needResample
          ? (channels === 2 ? resampleStereoTo16k(inp, fromRate) : resampleTo16k(inp, fromRate))
          : inp
        const i16 = floatToInt16(pcm16k)
        ws?.sendAudio(i16)
      })
      // 启动 WS
      ws = new LiveWs({
        clientId: clientId.value,
        token: auth.token || '',
        initialTitle: sessionTitle.value || undefined,
        channels,
        onMessage,
        onState: (s) => {
          wsState.value = s
          // disconnected 表示重连已耗尽 5 次尝试,此时才终止录音
          if (s === 'disconnected' && rec.value) {
            window.toast?.(i18n.global.t('live.disconnected'), 'error')
            stopRec()
          }
        },
        onClose: (code) => {
          if (finalizeResolver) {
            const resolve = finalizeResolver
            finalizeResolver = null
            resolve()
          }
          if (code === 4401) {
            stopRec()
            auth.clear()
            router.push({ name: 'login', query: { next: '/live' } })
          }
        },
        onReconnectAttempt: (attempt, _max, delayMs) => {
          window.toast?.(
            i18n.global.t('live.reconnecting', { 0: Math.round(delayMs / 1000), 1: attempt }),
            'info',
          )
        },
        onReconnected: () => {
          // 重连后服务端会话状态可能与本地不同步,重置避免增量文本串接错乱
          clearTypewriters()
          sessionId.value = null
          sessionTitle.value = null
          refinementStatus.value = 'idle'
          refinementJobId.value = null
          segments.value = []
          speakers.value = new Map()
          sessionSpeakers.value = new Map()
          speakerOverride.value = new Map()
          segSeq = 0
          window.toast?.(i18n.global.t('live.reconnected'), 'ok')
        },
        onReconnectFailed: () => {
          window.toast?.(i18n.global.t('live.reconnectFailed'), 'error')
        },
      })
      ws.connect()
      // 启动 timer
      timerId = setInterval(() => { recTimer.value = recTick() }, 1000)
    } catch (e) {
      window.toast?.(`${e instanceof Error ? e.message : String(e)}`, 'error')
      stopRec()
    }
  }

  function stopRec() {
    rec.value = false
    finalizing.value = false
    if (finalizeResolver) {
      const resolve = finalizeResolver
      finalizeResolver = null
      resolve()
    }
    clearTypewriters()
    // 停录后清理未拿到结果的占位行(正在识别/超时/过期),避免"已停止却一直显示正在识别…"
    segments.value = segments.value
      .filter((s) => {
        if (s.status === 'transcribing' || s.status === 'stale' || s.status === 'timeout') {
          return Boolean(s.text && s.text.trim())
        }
        return true
      })
      .map((s) => (s.status === 'transcribing' ? { ...s, status: 'normal' as const } : s))
    if (timerId) { clearInterval(timerId); timerId = null }
    if (mic) { mic.stop(); mic = null }
    if (ws) { ws.close(); ws = null }
    recRMS.value = 0
  }

  async function finishRec(): Promise<string | null> {
    if (!rec.value) return sessionId.value
    rec.value = false
    if (timerId) { clearInterval(timerId); timerId = null }
    if (mic) { mic.stop(); mic = null }
    recRMS.value = 0
    if (!ws || wsState.value !== 'live') {
      stopRec()
      return sessionId.value
    }
    finalizing.value = true
    await new Promise<void>((resolve) => {
      const timer = window.setTimeout(() => {
        if (finalizeResolver) {
          finalizeResolver = null
          resolve()
        }
      }, 6000)
      finalizeResolver = () => {
        window.clearTimeout(timer)
        resolve()
      }
      ws?.sendStop()
    })
    const id = sessionId.value
    stopRec()
    return id
  }

  function rename(title: string) {
    if (!title) return
    if (ws) {
      // ws 已连:发到服务端 + 本地更新
      ws.sendRename(title)
    } else {
      // 没录音时:本地更新 sessionTitle 用于显示,后端下次重连不会自动同步
      // (实际场景:rename 按钮只在 live.rec 时显示,所以这个分支几乎不会触发)
      console.warn('[live] rename called but ws not connected, sessionTitle 仅本地生效')
    }
    sessionTitle.value = title
  }

  // 清掉所有 segment 上残留的打字机 setTimeout 自递归链。
  // 重置 segments 前若不清,被丢弃的 segment 闭包仍持有定时器并继续自调度,
  // 在已不渲染的 store 数据上空转(每段最多 text.length × 50ms,长转写十余秒)。
  function clearTypewriters() {
    for (const tid of pendingTimeouts) clearTimeout(tid)
    pendingTimeouts.clear()
    for (const s of segments.value) {
      if (s.typewriterId) {
        clearTimeout(s.typewriterId)
        s.typewriterId = undefined
      }
    }
  }

  async function clearTranscript() {
    clearTypewriters()
    segments.value = []
    speakers.value = new Map()
    sessionSpeakers.value = new Map()
    console.info('[live] 转写视图已清空(服务端会话不受影响)')
  }

  function resetSession() {
    if (rec.value || finalizing.value) return
    clearTypewriters()
    segments.value = []
    speakers.value = new Map()
    sessionSpeakers.value = new Map()
    sessionId.value = null
    sessionTitle.value = null
    refinementStatus.value = 'idle'
    refinementJobId.value = null
    recTimer.value = 0
    recRMS.value = 0
  }

  return {
    clientId,
    sessionId,
    sessionTitle,
    refinementStatus,
    refinementJobId,
    wsState,
    rec,
    finalizing,
    recRMS,
    recTimer,
    segments,
    speakers,
    sessionSpeakers,
    segCount,
    spkCount,
    speakerOverride,
    startRec,
    finishRec,
    stopRec,
    rename,
    clearTranscript,
    resetSession,
    getDisplayName,
    renameSpeakerGlobal,
    renameSegmentSpeaker,
    revertSegmentRename,
    mergeSegmentSpeaker,
    // 测试用:让 Playwright 能注入假 ASR 消息(无需真实麦克风)
    __testInject: (m: unknown) => onMessage(m as never),
  }
})
