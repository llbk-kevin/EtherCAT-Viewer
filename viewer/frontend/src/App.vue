<script setup lang="ts">
import { computed, onMounted, onBeforeUnmount, ref, watch } from 'vue'
import { useViewerStore } from './stores/viewer'
import { useNavigationStore, pages } from './stores/navigation'
import { useNotifications } from './stores/notifications'
import TopologyPage from './pages/TopologyPage.vue'
import ModulesPage from './pages/ModulesPage.vue'
import ControlPage from './pages/ControlPage.vue'
import BridgePage from './pages/BridgePage.vue'
import DiagnosticsPage from './pages/DiagnosticsPage.vue'
import SystemPage from './pages/SystemPage.vue'
import type { WireRecord } from './types'

const store = useViewerStore(), navigation = useNavigationStore(), notices = useNotifications()
const history = ref<HTMLElement>(), notificationButton = ref<HTMLElement>()
const busDialog = ref(false), busAction = ref('bus_add'), busName = ref(''), busError = ref(''), busBusy = ref(false)
const connection = computed(() => store.transport !== 'online' ? '管理离线' : store.state.health === 'RECOVERING' ? '恢复观察' : store.state.health === 'TOLERATING' ? '容错中' : store.sampleAvailability === 'stale' ? '数据过期' : ({ OP: '已连接 · OP', CONNECTING: '正在连接', REVIEW: '待核对拓扑', DISCOVERED: '待核对拓扑', FAULT: '通信故障' }[store.state.connection || ''] || '未连接'))
const online = computed(() => store.transport === 'online' && store.state.connection === 'OP' && store.sampleAvailability !== 'stale' && !['TOLERATING','RECOVERING'].includes(store.state.health))
const stationCount = computed(() => store.state.devices?.length || store.state.discovery?.devices?.length || store.config?.topology.devices?.length || store.config?.topology.modules?.length || 0)
const unread = computed(() => notices.items.filter(item => !item.read).length)
const activeNotices = computed(() => notices.items.filter(item => item.active).slice(-3))
const operation = computed(() => store.state.operation?.state === 'running' ? store.state.operation.message : '')
const controlPage = computed(() => ['control', 'bridge'].includes(navigation.page))
const dirty = computed(() => store.drafts.dirty)
const progress = computed(() => {
  const data = store.state, recovery = data.recovery
  if (data.health === 'RECOVERING') return '恢复观察 · 连续 ' + (recovery?.consecutive ?? 0) + ' 轮 · ' +
    Math.round((recovery?.duration_ns ?? 0)/1e6) + ' ms，至少 100 轮且持续 100 ms'
  if (data.zero_interlock_pending) return '核对硬件锁零替代值，写入尚未生效'
  if (store.sampleAvailability==='stale') return '回读已过期，输出状态无法确认'
  if (data.health==='TOLERATING') return '通信容错中，已暂停新增输出'
  return ''
})
const warnings = computed(() => {
  const result: {bus:string; text:string; page:string}[] = []
  if (store.configError) result.push({bus:store.selectedBusId,page:'system',text:store.configError})
  if (store.state.journal_error) result.push({bus:store.selectedBusId,page:'diagnostics',
    text:'诊断持久化异常 · '+store.state.journal_error+'。请检查磁盘和目录权限。'})
  for (const bus of store.buses) {
    const row = bus.id===store.selectedBusId ? store.state : bus
    const reason = row.protection_error || row.service_error ||
      (row.connection==='FAULT' && (row.reason || '总线故障'))
    if (reason) result.push({bus:bus.id,page:'diagnostics',text:bus.name+' · '+reason})
  }
  return result
})
async function inspect(bus:string, page:string) {
  try {
    if (store.selectedBusId!==bus) await store.switchBus(bus)
    navigation.navigate(page)
    requestAnimationFrame(()=>window.scrollTo({top:0}))
  } catch (error) {notices.show(error,true)}
}
watch(() => store.lastError, value => { if (value) notices.show(value, true) })
let seenOperation = ''
watch(() => store.state.operation, value => { if (value?.state === 'failed' && value.id !== seenOperation) { seenOperation = value.id; notices.show(value.message, true) } })
async function claim() { try { await store.claim() } catch (error) { notices.show(error, true) } }
async function globalZero() {
  try {
    const data = await store.command('zero')
    const rows = (data.bus_results || []) as WireRecord[]
    if (rows.length) notices.show(rows.map(row => (store.buses.find(bus => bus.id === row.bus_id)?.name || row.bus_id) + ' · ' + (row.ok ? row.zero || '已撤销权限，零目标回执待确认' : '输出状态无法确认')).join('；'), rows.some(row => !row.ok))
    else notices.show('全部清零并锁定命令已完成，请核对各总线回执')
  } catch (error) { notices.show(error, true) }
}
function toggleHistory() {
  if (!history.value) return
  history.value.togglePopover()
  notices.read()
  const rect = notificationButton.value?.getBoundingClientRect()
  const zero = document.querySelector('.global-actions')?.getBoundingClientRect()
  history.value.style.top = Math.max((rect?.bottom || 70) + 12, zero && zero.height ? zero.bottom + 10 : 130) + 'px'
  history.value.style.maxHeight = 'max(110px, calc(100dvh - ' + (parseFloat(history.value.style.top)+12) + 'px))'
}
function openBus(action: string) { busAction.value = action; busName.value = action === 'bus_add' ? '总线 ' + (store.buses.length + 1) : store.buses.find(bus => bus.id === store.selectedBusId)?.name || ''; busError.value = ''; busDialog.value = true }
async function submitBus() {
  if (busBusy.value) return
  busBusy.value = true; busError.value = ''
  try {
    const result = await store.requestSetting(busAction.value, { name: busName.value.trim() })
    const target = busAction.value === 'bus_add' ? result.selected_bus_id || result.bus_id : busAction.value === 'bus_remove' ? result.selected_bus_id || result.result?.buses?.[0]?.id : store.selectedBusId
    if (target && target !== store.selectedBusId) await store.switchBus(target)
    else await store.loadConfig()
    busDialog.value = false
  } catch (error) { busError.value = error instanceof Error ? error.message : String(error) } finally { busBusy.value = false }
}
onMounted(() => { navigation.start(); store.start() })
onBeforeUnmount(() => { navigation.stop(); store.stop() })
</script>
<template>
  <header class="site-header">
    <a href="#ethercat" class="brand" @click.prevent="navigation.navigate('ethercat')"><img :src="'/static/icons/app.svg'" alt=""><strong>EtherCAT Viewer</strong></a>
    <div class="status-strip" aria-label="运行状态">
      <span :class="['status-pill', online ? 'online' : 'offline']">{{ connection }}</span>
      <el-button class="management-button" :disabled="store.hasManagement || store.transport !== 'online'" @click="claim" :title="store.hasManagement ? '本页管理身份与 AO 写权限分别授权' : '切换管理到本页，不改变 TCP 控制归属'">{{ store.hasManagement ? '本页管理' : '本页只读' }}</el-button>
      <span>{{ stationCount || '—' }} 从站</span>
      <span>TCP {{ (store.state.bridge?.cards || []).reduce((n: number, card: WireRecord) => n + (card.connections || 0), 0) }}</span>
      <button ref="notificationButton" type="button" class="icon-button" aria-label="查看通知历史" @click="toggleHistory"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M5 16h14l-2-4V8a5 5 0 0 0-10 0v4zm5 4h4" /></svg><span v-if="unread" class="badge">{{ unread }}</span></button>
    </div>
  </header>
  <nav class="main-nav" aria-label="功能导航"><button v-for="page in pages" :key="page.id" type="button" :class="{ selected: navigation.page === page.id }" :aria-current="navigation.page === page.id ? 'page' : undefined" @click="navigation.navigate(page.id)">{{ page.label }}</button></nav>
  <div class="notice-region" aria-live="polite">
    <div v-if="operation" class="operation-progress" role="status">{{ operation }}</div>
    <div v-for="item in activeNotices" :key="item.id" :class="['notification', { error: item.error }]" :role="item.error ? 'alert' : 'status'"><span>{{ item.message }}{{ item.count > 1 ? '（' + item.count + ' 次）' : '' }}</span><button type="button" aria-label="关闭通知" @click="notices.dismiss(item.id)">×</button></div>
  </div>
  <aside ref="history" popover="auto" class="notification-history" aria-label="通知历史"><div class="section-head"><h3>通知历史</h3><button type="button" aria-label="关闭通知历史" @click="history?.hidePopover(); notificationButton?.focus()">×</button></div><p v-if="!notices.items.length">暂无通知</p><p v-for="item in [...notices.items].reverse().slice(0, 30)" :key="item.id" :class="{ warning: item.error }">{{ new Date(item.time).toLocaleTimeString() }} · {{ item.message }}{{ item.count > 1 ? '（' + item.count + ' 次）' : '' }}</p></aside>
  <main>
    <div class="bus-toolbar" aria-label="EtherCAT 总线选择">
      <label>当前总线 <select :value="store.selectedBusId" :disabled="store.switchingBus || store.pending > 0" aria-label="当前 EtherCAT 总线" @change="store.switchBus(($event.target as HTMLSelectElement).value).catch(error => notices.show(error, true))"><option v-for="bus in store.buses" :key="bus.id" :value="bus.id">{{ bus.name }} · {{ bus.connection === 'OP' ? '已连接' : '未连接' }}</option></select></label>
      <span class="muted">{{ store.buses.length }} 条总线 · {{ store.buses.filter(bus => bus.connection === 'OP').length }} 条运行</span>
      <div class="toolbar-group"><el-button :disabled="!store.canManage || store.pending > 0" @click="openBus('bus_add')">添加总线</el-button><el-button :disabled="!store.canManage || store.pending > 0" @click="openBus('bus_rename')">重命名</el-button><el-button :disabled="!store.canManage || store.pending > 0 || ['OP', 'CONNECTING'].includes(store.state.connection || '')" @click="openBus('bus_remove')">移除总线</el-button></div><span v-if="dirty" class="draft-hint">有未应用修改</span>
    </div>
    <section v-if="warnings.length" class="status-issues" aria-label="需要处理的异常">
      <div v-for="(item,i) in warnings" :key="i">
        <span>{{item.text}}</span>
        <button @click="inspect(item.bus,item.page)">{{item.page==='system' ? '检查配置' : '查看通信与诊断'}}</button>
      </div>
      <p v-if="store.state.authorization_available===false">暂不允许新增输出授权。清零与停止仍可用。</p>
    </section>
    <p v-if="progress" class="observation-warning" role="status">{{progress}}</p>
    <div v-if="controlPage" class="global-actions" aria-label="所有总线保护">
      <span class="muted">所有总线 · 停止发布、撤销写权限并请求物理 0 V</span>
      <el-button type="danger" plain :disabled="!store.hasManagement" @click="globalZero">全部清零并锁定</el-button>
    </div>
    <TopologyPage v-show="navigation.page === 'ethercat'" :active="navigation.page === 'ethercat'" />
    <ModulesPage v-show="navigation.page === 'calibration'" :active="navigation.page === 'calibration'" />
    <ControlPage v-show="navigation.page === 'control'" :active="navigation.page === 'control'" />
    <BridgePage v-show="navigation.page === 'bridge'" :active="navigation.page === 'bridge'" />
    <DiagnosticsPage v-show="navigation.page === 'diagnostics'" :active="navigation.page === 'diagnostics'" />
    <SystemPage v-show="navigation.page === 'system'" :active="navigation.page === 'system'" />
  </main>
  <el-dialog v-model="busDialog" :title="busAction === 'bus_add' ? '添加 EtherCAT 总线' : busAction === 'bus_remove' ? '移除总线' : '重命名总线'" width="480px" :close-on-click-modal="!busBusy" :close-on-press-escape="!busBusy">
    <form @submit.prevent="submitBus"><label v-if="busAction !== 'bus_remove'">总线名称<input v-model="busName" required maxlength="80" :disabled="busBusy"></label><p>{{ busAction === 'bus_remove' ? '将移除当前总线配置和该总线的虚拟卡。请先断开接口。' : '每条总线绑定一块专用有线网卡，连接和周期独立管理。' }}</p><p class="field-error" role="alert">{{ busError }}</p><div class="toolbar-group"><el-button :disabled="busBusy" @click="busDialog = false">取消</el-button><el-button type="primary" native-type="submit" :loading="busBusy">{{ busAction === 'bus_remove' ? '确认移除' : '保存' }}</el-button></div></form>
  </el-dialog>
</template>
