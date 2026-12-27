import type { CommandResponse, FieldPath, WireRecord } from '../types'

export class ApiError extends Error {
  constructor(message: string, readonly status = 0, readonly paths: FieldPath[] = [], readonly outcome?: string,
              readonly commandId?: string, readonly busResults: WireRecord[] = []) {
    super(commandId && outcome ? message + '（命令 ID ' + commandId + '）' : message)
  }
}
export class StaleScopeError extends Error {
  constructor() { super('原请求所属的总线、连接或页面管理身份已改变，请核对当前状态') }
}
export function busUrl(path: string, busId: string) {
  const url = new URL(path, location.origin)
  if (url.origin !== location.origin) throw Error('服务接口必须与页面同源')
  if (busId) url.searchParams.set('bus_id', busId)
  return url.pathname + url.search
}
export function readSession(key: string) {
  try { return sessionStorage.getItem(key) ?? '' } catch { return '' }
}
export function writeSession(key: string, value: string) {
  try { sessionStorage.setItem(key, value) } catch { /* In-memory sessions still work. */ }
}
function detailError(data: WireRecord, status: number, id?: string) {
  const detail = data?.detail ?? data?.error
  return new ApiError(typeof detail === 'string' ? detail : detail?.message || '服务请求失败',
    status, detail?.paths ?? [], data?.outcome || detail?.outcome, id, detail?.bus_results ?? [])
}
export async function readJson<T>(path: string, busId: string, token: string, signal?: AbortSignal): Promise<T> {
  const timeout = AbortSignal.timeout(10_000)
  const response = await fetch(busUrl(path, busId), { headers: { 'x-viewer-session': token }, cache: 'no-store',
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout })
  const data = await response.json()
  if (!response.ok) throw detailError(data, response.status)
  return data
}
export interface CommandRequest {
  id: string
  sequence: number
  action: string
  args: WireRecord
}
export interface LedgerResult {
  state: 'complete' | 'pending' | 'partial' | 'unknown' | 'failed' | 'expired_or_unknown'
  response?: CommandResponse
  error?: string | WireRecord
  late?: boolean
}
export const queryCommand = (id: string, busId: string, token: string) =>
  readJson<LedgerResult>('/api/commands/' + encodeURIComponent(id), busId, token)

export async function postCommand(request: CommandRequest, token: string): Promise<CommandResponse> {
  const { action, id } = request
  let response: Response
  let data: CommandResponse
  try {
    response = await fetch('/api/commands', { method: 'POST', headers: {
      'content-type': 'application/json', 'x-viewer-session': token }, body: JSON.stringify(request),
      signal: AbortSignal.timeout(action === 'download_update' ? 240_000 :
        ['check_update','apply_settings','config_save'].includes(action) ? 45_000 : action === 'claim' ? 5_000 : 18_000) })
    data = await response.json()
  } catch {
    return recoverCommand(request, token)
  }
  if (response.status === 504 || data?.detail?.outcome === 'unknown') return recoverCommand(request, token)
  if (data?.outcome === 'superseded') throw new ApiError('命令已收到执行回执，后续控制已被撤销', response.status, [], data.outcome, id)
  if (!response.ok || !data?.ok) throw detailError(data, response.status, id)
  if (data.id !== id) throw new ApiError('收到其他命令的回执，当前结果未知', 0, [], 'unknown', id)
  return data
}
async function recoverCommand(request: CommandRequest, token: string) {
  const { id } = request
  let result: LedgerResult
  try { result = await queryCommand(id, request.args.bus_id, token) }
  catch { throw new ApiError('命令结果暂时无法查询', 0, [], 'unknown', id) }
  if (result.state === 'complete' && result.response?.ok && result.response.outcome !== 'superseded') {
    // Late single-step worker receipts identify the worker action, not the HTTP request.
    if (result.late) return { id, ok: true, receipt: result.response, late: true }
    if (result.response.id === id) return result.response
  }
  if (result.state === 'failed') {
    const error = detailError({ detail: result.error ?? result.response?.error }, 409, id)
    throw error
  }
  const message = result.state === 'partial' ? '部分步骤已确认，请核对设备和配置状态' :
    result.state === 'pending' ? '命令仍在执行，可按原命令 ID 查询' : '命令结果未知，请核对状态或按原命令 ID 查询'
  throw new ApiError(message, 0, [], result.state, id)
}
