import { call } from './client'

export async function getLlmStatus() {
  return call<{
    enabled: boolean
    available: boolean | null
    last_tested_at?: string | null
    endpoint?: string
    model?: string
    mock: boolean
    provider?: string
    allow_public?: boolean
    timeout_sec?: number
    max_input_tokens?: number
    has_api_key?: boolean
    config_source?: string
    error?: string | null
    fallback: string
  }>({ url: '/v1/llm/status' })
}

export async function testLlmConnection() {
  return call<Awaited<ReturnType<typeof getLlmStatus>>>({
    url: '/v1/llm/test',
    method: 'POST',
  })
}

export interface LlmSettings {
  provider: string
  enabled: boolean
  endpoint: string
  model: string
  allow_public: boolean
  timeout_sec: number
  max_input_tokens: number
  mock: boolean
  has_api_key?: boolean
  config_source?: string
}

export interface LlmSettingsPayload extends LlmSettings {
  api_key?: string | null
  clear_api_key?: boolean
}

export async function getLlmSettings() {
  return call<LlmSettings>({ url: '/v1/llm/settings' })
}

export async function saveLlmSettings(data: LlmSettingsPayload) {
  return call<LlmSettings>({
    url: '/v1/llm/settings',
    method: 'PUT',
    data,
  })
}

export async function fetchLlmModels(data?: {
  endpoint?: string
  api_key?: string
  allow_public?: boolean
  mock?: boolean
}) {
  return call<{ models: string[] }>({
    url: '/v1/llm/models',
    method: 'POST',
    data: data || {},
  })
}

export interface LlmPrompts {
  summarize: string
  action_items: string
  minutes: string
}

export async function getLlmPrompts() {
  return call<LlmPrompts>({ url: '/v1/llm/prompts' })
}

export async function saveLlmPrompts(data: LlmPrompts) {
  return call<LlmPrompts>({
    url: '/v1/llm/prompts',
    method: 'PUT',
    data,
  })
}
