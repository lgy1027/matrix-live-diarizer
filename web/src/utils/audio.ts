// 浏览器麦克风采集 + AudioWorkletNode 优先（退化回 ScriptProcessor）+ 降采样工具

export interface MicHandle {
  stream: MediaStream
  audioCtx: AudioContext
  source: MediaStreamAudioSourceNode
  processor: ScriptProcessorNode | AudioWorkletNode
  actualSampleRate: number
  onFrame: (cb: (samples: Float32Array) => void) => void
  stop: () => void
}

const WORKLET_CODE = `
class MatrixPcmProcessor extends AudioWorkletProcessor {
  constructor() {
    super()
    this._buf = new Float32Array(2048)
    this._offset = 0
  }
  process(inputs) {
    const input = inputs[0] && inputs[0][0]
    if (!input) return true
    let i = 0
    while (i < input.length) {
      const space = this._buf.length - this._offset
      const take = Math.min(space, input.length - i)
      this._buf.set(input.subarray(i, i + take), this._offset)
      this._offset += take
      i += take
      if (this._offset >= this._buf.length) {
        const out = this._buf
        this.port.postMessage(out, [out.buffer])
        this._buf = new Float32Array(2048)
        this._offset = 0
      }
    }
    return true
  }
}
registerProcessor('matrix-pcm-processor', MatrixPcmProcessor)
`

export function floatToInt16(f: Float32Array): Int16Array {
  const i = new Int16Array(f.length)
  for (let k = 0; k < f.length; k++) {
    const s = Math.max(-1, Math.min(1, f[k]))
    i[k] = s < 0 ? s * 0x8000 : s * 0x7fff
  }
  return i
}

export function rms(f: Float32Array): number {
  let sum = 0
  for (let k = 0; k < f.length; k++) sum += f[k] * f[k]
  return Math.sqrt(sum / Math.max(1, f.length))
}

/**
 * 线性插值实时降采样 (例如 48000 Hz → 16000 Hz)
 * 浏览器常忽略 AudioContext({sampleRate: 16000}) 而使用硬件 48kHz,
 * 直接把 48k 数据当 16k 发给服务端会让音频变慢 3 倍,ASR 完全无法识别。
 */
export function resampleTo16k(input: Float32Array, fromRate: number): Float32Array {
  if (fromRate === 16000 || fromRate < 16000) return input
  const ratio = fromRate / 16000
  const outLen = Math.floor(input.length / ratio)
  const out = new Float32Array(outLen)
  if (outLen === 0) return out
  if (Number.isInteger(ratio)) {
    const step = ratio
    for (let i = 0; i < outLen; i++) {
      const start = i * step
      const end = Math.min(start + step, input.length)
      let sum = 0
      for (let j = start; j < end; j++) sum += input[j]
      out[i] = sum / (end - start)
    }
    return out
  }
  for (let i = 0; i < outLen; i++) {
    const srcPos = i * ratio
    const idx = Math.floor(srcPos)
    const frac = srcPos - idx
    const a = input[idx]
    const b = idx + 1 < input.length ? input[idx + 1] : a
    out[i] = a + (b - a) * frac
  }
  return out
}

export type AudioCaptureMode = 'mic' | 'mic+system' | 'system'

export interface StartMicOpts {
  includeSystemAudio?: boolean
  mode?: AudioCaptureMode
  onSystemAudioEnded?: () => void
}

export async function startMic(opts?: StartMicOpts): Promise<MicHandle> {
  const mode: AudioCaptureMode = opts?.mode ?? (opts?.includeSystemAudio ? 'mic+system' : 'mic')
  const wantMic = mode !== 'system'
  const wantSystem = mode === 'mic+system' || mode === 'system'

  let micStream: MediaStream | null = null
  if (wantMic) {
    if (!navigator.mediaDevices?.getUserMedia) {
      const secure = typeof window !== 'undefined' ? window.isSecureContext : true
      throw new Error(
        secure
          ? '当前浏览器不支持麦克风采集 (mediaDevices.getUserMedia 不可用)'
          : '浏览器禁用非安全上下文的麦克风采集，请改用 https:// 或 http://127.0.0.1 访问',
      )
    }
    micStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
      },
    })
  }

  let sysStream: MediaStream | null = null
  if (wantSystem) {
    if (!navigator.mediaDevices?.getDisplayMedia) {
      micStream?.getTracks().forEach((t) => t.stop())
      throw new Error('当前浏览器不支持采集系统/标签页音频')
    }
    try {
      sysStream = await navigator.mediaDevices.getDisplayMedia({
        audio: true,
        video: true,
      })
      // 仅需音频轨，立即释放视频轨
      sysStream.getVideoTracks().forEach((t) => t.stop())
      if (!sysStream.getAudioTracks().length) {
        sysStream.getTracks().forEach((t) => t.stop())
        micStream?.getTracks().forEach((t) => t.stop())
        throw new Error('未检测到共享音频，请在弹窗中勾选“分享音频/系统声音”')
      }
    } catch (err) {
      micStream?.getTracks().forEach((t) => t.stop())
      sysStream?.getTracks().forEach((t) => t.stop())
      throw err
    }
  }
  // 即使传 sampleRate:16000,部分浏览器(尤其 Mac Chrome)仍用 48000
  const audioCtx = new AudioContext({ sampleRate: 16000 })
  if (audioCtx.state === 'suspended') {
    await audioCtx.resume().catch(() => {})
  }
  const actualSampleRate = audioCtx.sampleRate
  if (actualSampleRate !== 16000) {
    console.warn(
      `[mic] AudioContext 强制 16kHz 失败, 实际 ${actualSampleRate} Hz — 启用实时降采样`,
    )
  }
  const micSource = micStream ? audioCtx.createMediaStreamSource(micStream) : null
  const sysSource = sysStream ? audioCtx.createMediaStreamSource(sysStream) : null
  const primaryStream = micStream ?? sysStream!
  const primarySource = micSource ?? sysSource!

  // 双轨混音时适当衰减单路增益，避免叠加后削波失真
  const mixGain = audioCtx.createGain()
  mixGain.gain.value = micSource && sysSource ? 0.8 : 1.0
  micSource?.connect(mixGain)
  sysSource?.connect(mixGain)

  const handleSysEnded = () => {
    opts?.onSystemAudioEnded?.()
  }
  const sysAudioTracks = sysStream?.getAudioTracks() ?? []
  sysAudioTracks.forEach((track) => {
    track.addEventListener('ended', handleSysEnded, { once: true })
  })

  const stopAllStreams = () => {
    sysAudioTracks.forEach((track) => {
      track.removeEventListener('ended', handleSysEnded)
    })
    micStream?.getTracks().forEach((t) => t.stop())
    sysStream?.getTracks().forEach((t) => t.stop())
  }

  let frameCb: ((samples: Float32Array) => void) | null = null
  let workletUrl: string | null = null

  if (
    typeof AudioWorkletNode !== 'undefined' &&
    audioCtx.audioWorklet &&
    typeof URL !== 'undefined' &&
    typeof Blob !== 'undefined'
  ) {
    try {
      workletUrl = URL.createObjectURL(
        new Blob([WORKLET_CODE], { type: 'application/javascript' }),
      )
      await audioCtx.audioWorklet.addModule(workletUrl)
      const worklet = new AudioWorkletNode(audioCtx, 'matrix-pcm-processor')
      worklet.port.onmessage = (ev: MessageEvent<Float32Array>) => {
        if (frameCb && ev.data) frameCb(ev.data)
      }
      mixGain.connect(worklet)
      worklet.connect(audioCtx.destination)
      return {
        stream: primaryStream,
        audioCtx,
        source: primarySource,
        processor: worklet,
        actualSampleRate,
        onFrame: (cb) => {
          frameCb = cb
        },
        stop: () => {
          frameCb = null
          worklet.port.onmessage = null
          worklet.disconnect()
          mixGain.disconnect()
          micSource?.disconnect()
          sysSource?.disconnect()
          stopAllStreams()
          if (workletUrl) {
            URL.revokeObjectURL(workletUrl)
            workletUrl = null
          }
          if (audioCtx.state !== 'closed') {
            void audioCtx.close().catch(() => {})
          }
        },
      }
    } catch {
      if (workletUrl) {
        URL.revokeObjectURL(workletUrl)
        workletUrl = null
      }
    }
  }

  const processor = audioCtx.createScriptProcessor(2048, 1, 1)
  processor.onaudioprocess = (ev) => {
    if (frameCb) frameCb(ev.inputBuffer.getChannelData(0))
  }
  mixGain.connect(processor)
  processor.connect(audioCtx.destination)
  return {
    stream: primaryStream,
    audioCtx,
    source: primarySource,
    processor,
    actualSampleRate,
    onFrame: (cb) => {
      frameCb = cb
    },
    stop: () => {
      frameCb = null
      processor.onaudioprocess = null
      processor.disconnect()
      mixGain.disconnect()
      micSource?.disconnect()
      sysSource?.disconnect()
      stopAllStreams()
      if (audioCtx.state !== 'closed') {
        void audioCtx.close().catch(() => {})
      }
    },
  }
}
