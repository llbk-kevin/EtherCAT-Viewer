import { defineStore } from 'pinia'
import { ref } from 'vue'

export interface Notice { id: number; message: string; error: boolean; time: number; count: number; active: boolean; read: boolean }
export const useNotifications = defineStore('notifications', () => {
  const items = ref<Notice[]>([])
  let sequence = 0
  function show(message: unknown, error = false) {
    const text = message instanceof Error ? message.message : String(message ?? '')
    if (!text) return
    const previous = items.value.find(item => item.active && item.error === error && item.message === text)
    if (previous) { previous.count++; previous.time = Date.now(); return }
    const id = ++sequence
    items.value.push({ id, message: text, error, time: Date.now(), count: 1, active: true, read: false })
    if (items.value.length > 100) items.value.shift()
    if (!error) setTimeout(() => dismiss(id), 5000)
  }
  function dismiss(id: number) { const item = items.value.find(item => item.id === id); if (item) item.active = false }
  function read() { items.value.forEach(item => item.read = true) }
  return { items, show, dismiss, read }
})
