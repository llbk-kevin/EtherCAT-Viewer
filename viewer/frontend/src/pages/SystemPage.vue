<script setup lang="ts">
import { computed, ref } from 'vue'
import ParameterField from '../components/ParameterField.vue'
import ReleaseUpdates from '../components/ReleaseUpdates.vue'
import { configurationChanges } from '../lib/configurationReview'
import { ApiError } from '../lib/api'
import { parameterError, type ParameterDefinition } from '../components/modules/parameters'
import { useNotifications } from '../stores/notifications'
import { useViewerStore } from '../stores/viewer'
import type { WireRecord } from '../types'

const store = useViewerStore()
const notices = useNotifications()
const fileInput = ref<HTMLInputElement>()
const importing = ref(false)
const opening = ref(false)
const pending = ref<{ data: WireRecord; revision: number; count: number; source: string; changes: string[] }>()
const receipts = ref<WireRecord[]>([])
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
  receipts.value = []
  error.value = ''
  try {
    if (file.size > 16*1024*1024) throw new Error('配置超过 16 MiB，请先检查文件')
    const data = JSON.parse(await file.text())
    if (data?.version !== 4) throw new Error('配置版本必须为 4')
    if (!Array.isArray(data.buses) || !data.buses.length) throw new Error('配置至少包含一条总线')
    const { document } = await store.loadConfig()
    if (!Number.isInteger(document.revision)) throw new Error('当前配置修订号未知，请重新读取配置')
    if (selection === fileSelection && store.canManage)
      pending.value = { data, revision: document.revision, count: data.buses.length,
        source: file.name, changes: configurationChanges(document,data) }
  } catch (failure) {
    if (selection === fileSelection) error.value = parameterError(failure)
  }
}
async function recover(source: 'backup'|'defaults') {
  const selection = ++fileSelection
  pending.value = undefined
  receipts.value = []
  error.value = ''
  try {
    const {document} = await store.loadConfig()
    const {proposed} = await store.requestSetting('recovery_preview',{source})
    if (selection !== fileSelection || !store.canManage) return
    pending.value = { data:proposed, revision:document.revision, count:proposed.buses.length,
      source:source==='backup'?'已校验的本地备份':'默认配置（重建）',changes:configurationChanges(document,proposed) }
  } catch (failure) {
    if (selection===fileSelection) error.value=parameterError(failure)
  }
}
async function importConfig() {
  const request = pending.value
  if (!request || !store.canManage || importing.value) return
  error.value = ''
  importing.value = true
  try {
    const response = await store.command('config_save', { config: request.data, revision: request.revision })
    receipts.value = response.bus_results ?? []
    pending.value = undefined
    if (response.selected_bus_id && response.selected_bus_id !== store.selectedBusId) {
      await store.switchBus(response.selected_bus_id)
    } else await store.loadConfig()
    notices.show('配置已导入，重新核对网卡后手动连接')
  } catch (failure) {
    if (failure instanceof ApiError) receipts.value = failure.busResults
    error.value = parameterError(failure)
  } finally {
    importing.value = false
  }
}
</script>

<template>
  <div class="page-stack" data-view="system">
    <section class="panel" v-if="store.configError" role="alert">
      <h3>配置需要恢复</h3>
      <p>{{store.configError}}</p>
      <p>已暂停普通保存和无人值守启动。可检查已验证的备份、选择其他配置文件，或预览默认配置。确认后才会归档原文件。</p>
      <div class="group">
        <ElButton :disabled="!store.canManage||importing" @click="recover('backup')">检查本地备份</ElButton>
        <ElButton :disabled="!store.canManage||importing" @click="recover('defaults')">预览重建为默认配置</ElButton>
      </div>
    </section>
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
        <ElButton id="config-export" :disabled="!store.config || !!store.configError" @click="exportConfig">导出配置</ElButton>
        <ElButton id="config-import-label" :disabled="!store.canManage || importing" @click="fileInput?.click()">导入配置</ElButton>
        <input id="config-import" ref="fileInput" type="file" accept=".json,application/json" hidden @change="chooseConfig">
      </div>
      <div v-if="pending" id="import-preview" class="notice">
        <p id="import-summary">{{pending.source}} · 将替换本机配置为 {{ pending.count }} 条总线。导入会清零并断开全部总线。</p>
        <p>请核对写权限、输出量程和失联电压。导入后不会自动恢复本次运行的输出。</p>
        <ul class="review-changes" v-if="pending.changes.length"><li v-for="(change,index) in pending.changes" :key="index">{{change}}</li></ul>
        <div class="group">
          <ElButton id="config-import-apply" type="danger" :disabled="!store.canManage || importing"
            @click="importConfig">{{ importing ? '正在导入…' : '清零断开并导入' }}</ElButton>
          <ElButton id="config-import-cancel" :disabled="importing" @click="pending = undefined; error = ''">取消导入</ElButton>
        </div>
      </div>
      <div v-if="receipts.length" role="status">
        <h4>导入前的退出回执</h4>
        <p v-for="row in receipts" :key="row.bus_id" :class="{ warning:!row.ok }">{{row.bus_name}} · {{row.result}} {{row.error}}</p>
      </div>
      <p v-if="error" class="field-error" role="status">{{ error }}</p>
    </article>
    <ReleaseUpdates/>
  </div>
</template>

<style scoped>
.review-changes {max-height: min(36vh, 340px);overflow:auto;overflow-wrap:anywhere;line-height:1.8}
#import-preview { margin-top: 12px; padding: 12px; border: 1px solid #dfbd97; border-radius: 6px; background: #fff9ed; }
</style>
