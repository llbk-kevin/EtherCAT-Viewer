<script setup lang="ts">
import { computed, ref } from 'vue'
import ParameterField from '../components/ParameterField.vue'
import { parameterError, type ParameterDefinition } from '../components/modules/parameters'
import { useNotifications } from '../stores/notifications'
import { useViewerStore } from '../stores/viewer'
import type { WireRecord } from '../types'

const store = useViewerStore()
const notices = useNotifications()
const fileInput = ref<HTMLInputElement>()
const importing = ref(false)
const opening = ref(false)
const pending = ref<{ data: WireRecord; revision: number; count: number }>()
const error = ref('')
let fileSelection = 0
const startup: ParameterDefinition[] = [
  { path: ['startup', 'login'], label: '登录 Windows 后启动', kind: 'switch', instant: true, scope: 'document',
    help: '注册或撤销当前用户的 Windows 登录启动项。' },
  { path: ['startup', 'minimized'], label: '控制台自动最小化', kind: 'switch', instant: true, scope: 'document',
    help: '拨动即保存，下次应用启动生效。' },
  { path: ['startup', 'open_browser'], label: '自动打开管理网页', kind: 'switch', instant: true, scope: 'document',
    help: '拨动即保存，下次应用启动生效。' },
]
const loginStatus = computed(() => {
  const login = store.login
  if (login?.enabled && !login.current) return '登录启动路径已变化，请重新应用登录启动设置。'
  if (login?.supported && !!store.config?.startup.login !== !!login.enabled) {
    return '登录启动设置与 Windows 注册结果不一致，请重新核对。'
  }
  return ''
})

async function copyPath() {
  try {
    await navigator.clipboard.writeText(store.configPath)
    notices.show('已复制配置路径')
  } catch (failure) {
    notices.show('复制失败：' + parameterError(failure), true)
  }
}
async function openDirectory() {
  if (!store.canManage || opening.value) return
  opening.value = true
  try {
    await store.requestSetting('open_config_directory')
    notices.show('已打开配置文件夹')
  } catch (failure) {
    notices.show(parameterError(failure), true)
  } finally {
    opening.value = false
  }
}
async function exportConfig() {
  try {
    const response = await store.loadConfig()
    const file = new Blob([JSON.stringify(response.document, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(file)
    const link = document.createElement('a')
    link.href = url
    link.download = 'EtherCAT-Viewer配置.json'
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  } catch (failure) {
    notices.show('导出配置失败：' + parameterError(failure), true)
  }
}
async function chooseConfig(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file || !store.canManage) return
  const selection = ++fileSelection
  pending.value = undefined
  error.value = ''
  try {
    const data = JSON.parse(await file.text())
    if (data?.version !== 4) throw new Error('配置版本必须为 4')
    if (!Array.isArray(data.buses) || !data.buses.length) throw new Error('配置至少包含一条总线')
    const { document } = await store.loadConfig()
    if (!Number.isInteger(document.revision)) throw new Error('当前配置修订号未知，请重新读取配置')
    if (selection === fileSelection && store.canManage) pending.value = { data, revision: document.revision, count: data.buses.length }
  } catch (failure) {
    if (selection === fileSelection) error.value = parameterError(failure)
  }
}
async function importConfig() {
  const request = pending.value
  if (!request || !store.canManage || importing.value) return
  error.value = ''
  importing.value = true
  try {
    const response = await store.command('config_save', { config: request.data, revision: request.revision })
    pending.value = undefined
    if (response.selected_bus_id && response.selected_bus_id !== store.selectedBusId) {
      await store.switchBus(response.selected_bus_id)
    } else await store.loadConfig()
    notices.show('配置已导入，重新核对网卡后手动连接')
  } catch (failure) {
    error.value = parameterError(failure)
  } finally {
    importing.value = false
  }
}
</script>

<template>
  <div class="page-stack" data-view="system">
    <article class="panel">
      <h3>应用启动</h3>
      <div id="startup-settings">
        <ParameterField v-for="field in startup" :key="field.path.join('/')" :definition="field" />
      </div>
      <p v-if="loginStatus" id="login-status" class="warning" role="status">{{ loginStatus }}</p>
    </article>
    <article class="panel">
      <h3>配置文件</h3>
      <div class="config-path group">
        <code id="config-location">{{ store.configPath || '等待配置文件路径' }}</code>
        <ElButton id="config-copy" :disabled="!store.configPath" @click="copyPath">复制路径</ElButton>
        <ElButton id="config-open" :disabled="!store.canManage || opening" @click="openDirectory">打开文件夹</ElButton>
      </div>
      <div class="group">
        <ElButton id="config-export" :disabled="!store.config" @click="exportConfig">导出配置</ElButton>
        <ElButton id="config-import-label" :disabled="!store.canManage || importing" @click="fileInput?.click()">导入配置</ElButton>
        <input id="config-import" ref="fileInput" type="file" accept=".json,application/json" hidden @change="chooseConfig">
      </div>
      <div v-if="pending" id="import-preview" class="notice">
        <p id="import-summary">将替换本机配置为 {{ pending.count }} 条总线。导入会清零并断开全部总线。</p>
        <div class="group">
          <ElButton id="config-import-apply" type="danger" :disabled="!store.canManage || importing"
            @click="importConfig">{{ importing ? '正在导入…' : '清零断开并导入' }}</ElButton>
          <ElButton id="config-import-cancel" :disabled="importing" @click="pending = undefined; error = ''">取消导入</ElButton>
        </div>
      </div>
      <p v-if="error" class="field-error" role="status">{{ error }}</p>
    </article>
  </div>
</template>

<style scoped>
#import-preview { margin-top: 12px; padding: 12px; border: 1px solid #dfbd97; border-radius: 6px; background: #fff9ed; }
</style>
