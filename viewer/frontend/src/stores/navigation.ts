import { defineStore } from 'pinia'
import { ref, reactive, watch } from 'vue'

export const pages = [
  { id: 'ethercat', label: 'EtherCAT 拓扑' }, { id: 'calibration', label: '模块与通道' },
  { id: 'control', label: '实时波形与控制' }, { id: 'bridge', label: '中瑞桥接' },
  { id: 'diagnostics', label: '通信与诊断' }, { id: 'system', label: '系统设置' },
] as const
export type PageId = typeof pages[number]['id']
export function validPage(value: string): PageId {
  return pages.some(page => page.id === value) ? value as PageId : 'ethercat'
}
export const useNavigationStore = defineStore('navigation', () => {
  const page = ref<PageId>(validPage(location.hash.slice(1)))
  let saved: Record<string, string> = {}
  try { const value = JSON.parse(sessionStorage.getItem('viewer-modules') || '{}'); if (value && typeof value === 'object' && !Array.isArray(value)) saved = Object.fromEntries(Object.entries(value).filter(([, id]) => typeof id === 'string')) as Record<string, string> } catch { /* 存储不可用时继续使用本页状态。 */ }
  const selectedModules = reactive<Record<string, string>>(saved)
  watch(selectedModules, value => { try { sessionStorage.setItem('viewer-modules', JSON.stringify(value)) } catch { /* 不影响硬件配置。 */ } }, { deep: true })
  const scroll = new Map<PageId, number>()
  function sync() {
    scroll.set(page.value, window.scrollY)
    page.value = validPage(location.hash.slice(1))
    requestAnimationFrame(() => window.scrollTo({ top: scroll.get(page.value) ?? 0, behavior: 'instant' }))
  }
  function navigate(value: string) {
    const next = validPage(value)
    if (page.value === next) return
    history.pushState(null, '', '#' + next)
    sync()
  }
  function selectModule(busId: string, id: string) {
    selectedModules[busId] = id
    navigate('calibration')
  }
  function start() { window.addEventListener('hashchange', sync); window.addEventListener('popstate', sync) }
  function stop() { window.removeEventListener('hashchange', sync); window.removeEventListener('popstate', sync) }
  return { page, selectedModules, navigate, selectModule, start, stop }
})
