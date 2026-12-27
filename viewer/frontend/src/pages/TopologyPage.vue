<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import ParameterField from '../components/ParameterField.vue'
import ModulePicture from '../components/modules/ModulePicture.vue'
import InspectionSheet from '../components/InspectionSheet.vue'
import { parameterError, type ParameterDefinition } from '../components/modules/parameters'
import {
  describeDevice, deviceId, groupDevices, messageForIssue, moduleReports, topologyConfirmable, topologyDevices,
  type Issue, type Topology, type TopologyDevice,
} from '../components/modules/topology'
import { ethercatStateText, moduleInfo } from '../lib/presentation'
import { useNavigationStore } from '../stores/navigation'
import { useNotifications } from '../stores/notifications'
import { useViewerStore } from '../stores/viewer'

const props = defineProps<{ active?: boolean }>()
const store = useViewerStore()
const navigation = useNavigationStore()
const notices = useNotifications()
type Adapter = { name: string; interface?: string; speed?: string; status?: string; guid?: string }
const adapterLists = reactive(new Map<string, Adapter[]>())
const adapterChoices = reactive(new Map<string, string>())
const enumerating = ref(false)
const refreshing = ref(0)
const adapters = computed(() => adapterLists.get(store.selectedBusId) ?? [])
const adapter = computed({
  get: () => adapterChoices.get(store.selectedBusId) ?? (store.state.interface || store.config?.hardware.interface || ''),
  set: (value: string) => { adapterChoices.set(store.selectedBusId, value) },
})
const selectedKnown = computed(() => adapters.value.some(item => item.interface === adapter.value))
const selectedAvailable = computed(() => adapters.value.some(item => item.interface === adapter.value && item.status === 'Up'))
const adapterApplied = computed(() => store.config?.hardware.interface || '')
const adapterAppliedName = computed(() => adapters.value.find(item => item.interface === adapterApplied.value)?.name)
const operating = computed(() => ['running','retrying'].includes(store.state.operation?.state))
const closeMessage = ref('')
const connected = computed(() => store.state.connection === 'OP')
const reviewing = computed(() => store.state.connection === 'REVIEW' || store.state.connection === 'DISCOVERED')
const busy = computed(() => !!store.pending || operating.value)
const canOperate = computed(() => store.canManage && !busy.value)
const busName = computed(() => store.buses.find(bus => bus.id === store.selectedBusId)?.name || store.state.bus_name || '当前总线')
const topology = computed<Topology>(() => store.state.discovery ?? store.state.topology ?? store.config?.topology ?? {})
const devices = computed(() => topologyDevices(
  store.state.devices, store.state.discovery, store.state.topology, store.config?.topology,
))
const groups = computed(() => groupDevices(devices.value))
const prepared = computed(() => devices.value.map((device, index) => ({
  device, id: deviceId(device), position: device.position || index + 1,
})))
const availability = computed(() => store.sampleAvailability)
const reports = computed(() => moduleReports(
  store.state.channels ?? store.config?.topology.channels,
  availability.value === 'live' ? store.lastSample : null, store.state.typed, availability.value,
))
const profiles = computed(() => store.config && store.config.revision >= (store.state.config_revision ?? 0)
  ? store.config.channels : store.state.channel_profiles ?? store.config?.channels ?? {})
const issues = computed<Issue[]>(() => topology.value.issues ?? store.state.topology_issues ?? [])
const review = computed(() => !!store.state.discovery || reviewing.value || store.state.topology_review_required)
const fingerprint = computed(() => topology.value.fingerprint || store.state.fingerprint)
const mappingsChecked = ref(false)
const changes = computed(() => {
  const config = store.config
  if (!config?.topology.fingerprint || !review.value || fingerprint.value===config.topology.fingerprint) return []
  const prior = config.topology.channels, next = topology.value.channels
  const reset = new Set(topology.value.modules?.filter(m=>m.requires_new_parameters).map(deviceId))
  const known = new Map([...(next?.ai || []),...(next?.ao || []),...(next?.typed || [])].map(c=>[c.id,c]))
  const previous = new Map([...(prior?.ai||[]),...(prior?.ao||[]),...(prior?.typed||[])].map(c=>[c.id,c]))
  const result: string[] = []
  for (const [id,channel] of previous) {
    const found = known.get(id)
    if (!found || reset.has(channel.module_id)) {
      const effects = []
      const profile = config.channels?.[id]
      if (profile?.calibration?.enabled || profile?.measurements?.length) effects.push('校准和记录')
      if (profile?.engineering?.enabled) effects.push('物理量映射')
      if (Object.values(config.faults?.policies || {}).some((p:any)=>p[id])) effects.push('失联策略')
      result.push((found?'布局已变化，重置 ':'移除 ')+channel.label+(effects.length ? ' · 将移除'+effects.join('、') : ''))
    } else if (found.label!==channel.label) result.push('位置变化 '+channel.label+' → '+found.label)
  }
  for (const [id,channel] of known) if(!previous.has(id)) result.push('新增 '+channel.label+' · 采用初始参数')
  for (const card of config.bridge?.cards || []) {
    const invalid = [...(card.ai||[]),...(card.ao||[]),...(card.typed||[])].filter(id=>id&&
      (!known.has(id) || reset.has(known.get(id)!.module_id)))
    result.push(card.name+' · '+(invalid.length
      ? '解除 '+invalid.map(id=>previous.get(id)?.label||id).join('、')+' 的映射并停用本卡和自动接管'
      : '保留已匹配的映射和端口 '+card.port))
  }
  return result.length ? result : ['模块身份或接线顺序已变化，请按台架重新核对。']
})
watch([fingerprint,()=>store.selectedBusId,()=>store.config?.revision],()=>{mappingsChecked.value=false})
watch([()=>store.selectedBusId,()=>store.state.connection_epoch],()=>{closeMessage.value=''})
const canConfirm = computed(() => canOperate.value && !!fingerprint.value &&
  (!changes.value.length || mappingsChecked.value) && topologyConfirmable(topology.value, issues.value))
const interfaceStartup: ParameterDefinition = {
  path: ['startup', 'auto_connect'], label: '启动时自动连接固定网卡', kind: 'switch', instant: true,
  help: '使用已保存的网卡和拓扑。零输出稳定后按各虚拟卡的启动选项发布，所有输出保持锁定直到重新授权。',
}

async function refreshAdapters() {
  if (store.transport !== 'online' || !store.selectedBusId) return
  const request = ++refreshing.value
  const bus = store.selectedBusId
  enumerating.value = true
  try {
    const result = await store.get<{ items: Adapter[]; error?: string }>('/api/adapters')
    if (request !== refreshing.value || store.selectedBusId !== bus) return
    adapterLists.set(bus, result.items ?? [])
    if (result.error) notices.show(result.error, true)
  } catch (error) {
    if (request === refreshing.value && store.selectedBusId === bus) notices.show(parameterError(error), true)
  } finally {
    if (request === refreshing.value) enumerating.value = false
  }
}
watch([() => props.active ?? true, () => store.transport, () => store.selectedBusId], () => {
  if ((props.active ?? true) && store.transport === 'online' && store.selectedBusId) void refreshAdapters()
  else { refreshing.value += 1; enumerating.value = false }
}, { immediate: true })

function adapterLabel(item: Adapter): string {
  return [item.name, item.status === 'Up' ? '链路已连接' : '链路未连接', item.speed,
    !item.interface ? 'Npcap 不可用' : ''].filter(Boolean).join(' · ')
}
function deviceStatus(device: TopologyDevice): string {
  if ((!connected.value || availability.value === 'offline' || availability.value === 'stale') && !reviewing.value) return '等待连接'
  return ethercatStateText(device.state == null || device.state === '' ? undefined : Number(device.state))
}
function diagnostic(device: TopologyDevice) {
  return describeDevice(device, reports.value.get(deviceId(device)) ?? [], store.state.connection, availability.value, profiles.value)
}
function openModule(device: TopologyDevice) {
  const id = deviceId(device)
  if (id) navigation.selectModule(store.selectedBusId, id)
}
async function operate(action: 'scan' | 'connect' | 'disconnect' | 'confirm_topology') {
  if (action==='disconnect' ? !store.canManage : !canOperate.value) return
  const args = action === 'confirm_topology' ? { fingerprint: fingerprint.value,
    ...(changes.value.length ? { review_mappings:mappingsChecked.value,review_revision:store.config?.revision } : {}) }
    : action === 'disconnect' ? {} : { interface: adapter.value }
  try {
    const result = await store.command(action, args)
    if (action==='disconnect') {
      const receipt = result?.close_receipt
      closeMessage.value = receipt?.kind === 'close_zero' && receipt.state === 'acknowledged'
        ? '已断开接口，零目标已确认' : '接口已断开，未取得本次退出的零目标回执。请核对设备。'
    }
    if (action === 'connect') adapterChoices.delete(store.selectedBusId)
    if (action === 'confirm_topology') await store.loadConfig()
    notices.show({
      scan: '已完成从站扫描',
      connect: '正在连接所选接口',
      confirm_topology: '拓扑已确认，可建立零输出连接',
      disconnect: '接口已断开',
    }[action])
  } catch (error) {
    notices.show(parameterError(error), true)
  }
}
</script>

<template>
  <div class="page-stack" data-view="ethercat">
    <article class="panel">
      <h3>EtherCAT 接口</h3>
      <div class="interface-row">
        <label for="adapters">专用有线网卡
          <select id="adapters" v-model="adapter" :disabled="!canOperate">
            <option value="">{{ enumerating && !adapters.length ? '读取网卡中…'
              : adapters.length ? '请选择专用有线网卡' : '未发现物理有线网卡' }}</option>
            <option v-for="(item, index) in adapters" :key="item.interface || item.guid || index"
              :value="item.interface || 'unavailable-' + index" :disabled="item.status !== 'Up' || !item.interface">
              {{ adapterLabel(item) }}
            </option>
            <option v-if="adapter && !selectedKnown" :value="adapter" disabled>网卡当前不可用 · {{ adapter }}</option>
          </select>
        </label>
        <ElButton id="refresh" :disabled="store.transport !== 'online' || busy || enumerating" @click="refreshAdapters">刷新</ElButton>
        <div class="connection-segment group" aria-label="EtherCAT 连接">
          <ElButton id="scan" :disabled="!canOperate || !selectedAvailable || connected" @click="operate('scan')">扫描从站</ElButton>
          <ElButton id="retry" :disabled="!canOperate || !selectedAvailable || (connected && adapter === store.state.interface)"
            @click="operate('connect')">连接</ElButton>
          <ElButton id="disconnect" :disabled="!store.canManage || !store.state.connection || store.state.connection === 'DISCONNECTED'"
            @click="operate('disconnect')">断开</ElButton>
        </div>
      </div>
      <div class="interface-startup">
        <div id="interface-settings"><ParameterField :definition="interfaceStartup" /></div>
        <span id="saved-adapter" class="muted">{{ adapterApplied ? '已保存网卡：' + (adapterAppliedName
          ? adapterAppliedName + ' · ' : '') + adapterApplied : '尚未保存网卡' }}</span>
      </div>
      <p v-if="store.state.operation?.state==='retrying'" role="status">{{ store.state.operation.message }} · 可点击断开取消</p>
      <p v-if="closeMessage" role="status">{{ closeMessage }}</p>
    </article>
    <article class="panel">
      <div class="section-head">
        <h3>从站拓扑</h3>
        <span id="bus-summary" class="muted">{{ devices.length ? devices.length + ' 个从站 · '
          + groups.filter(group => group.id !== 'unassigned').length + ' 组耦合器' : '等待扫描' }}</span>
      </div>
      <div v-if="review" id="topology-review" class="notice">
        <p id="topology-review-message">{{ topology.review_reason || store.state.reason || '请核对站组、模块和通道。确认后建立零输出连接。' }}</p>
        <ul v-if="issues.length" id="topology-review-issues">
          <li v-for="(issue, index) in issues" :key="index">{{ messageForIssue(issue) }}</li>
        </ul>
        <div v-if="changes.length" class="topology-changes">
          <strong>本次确认会影响的通道与虚拟卡</strong>
          <ul><li v-for="(change,i) in changes" :key="i">{{change}}</li></ul>
          <label><input type="checkbox" v-model="mappingsChecked">已核对模块、接线、校准和写入映射</label>
        </div>
        <ElButton id="confirm-topology" :disabled="!canConfirm" @click="operate('confirm_topology')">确认本次拓扑</ElButton>
      </div>
      <div id="topology" class="topology topology-groups">
        <section v-for="group in groups" :key="group.id" class="station-group topology-group">
          <h4 class="station-heading">{{ busName }}／{{ group.stationIndex ? '耦合器 ' + group.stationIndex : '未确认站组' }}</h4>
          <div class="station-modules topology-modules">
            <div v-for="(device, index) in group.devices" :key="deviceId(device) || index" class="slave-node">
              <button type="button" class="module-link" :data-module="deviceId(device)" :disabled="!deviceId(device)"
                :aria-label="'查看' + (device.label || device.name || '未知模块')" @click="openModule(device)">
                <ModulePicture :model="moduleInfo(device, store.moduleCatalog).model" :image="moduleInfo(device, store.moduleCatalog).image" />
                <strong>从站 {{ device.position || index + 1 }} · {{ device.name || device.model || '未知模块' }}</strong>
              </button>
            </div>
          </div>
        </section>
      </div>
      <p v-if="topology.identity_notice" id="topology-identity-note" class="muted">{{ topology.identity_notice }}</p>
      <div class="table-wrap">
        <table>
          <thead><tr><th>位置</th><th>模块</th><th>工作状态</th><th>诊断</th></tr></thead>
          <tbody id="devices">
            <tr v-for="{device, id, position} in prepared" :key="id || position">
              <td>{{ position }}</td><td>{{ device.label || device.name || '未知模块' }}</td>
              <td>{{ deviceStatus(device) }}</td><td>{{ diagnostic(device) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </article>
    <InspectionSheet/>
  </div>
</template>

<style scoped>
.interface-row, .interface-startup { display: flex; flex-wrap: wrap; align-items: end; gap: 10px; }
.interface-row > label { flex: 1 1 280px; max-width: 620px; min-width: 0; }
.interface-startup { align-items: center; justify-content: space-between; margin-top: 8px; }
.interface-startup > span { overflow-wrap: anywhere; }
.topology-groups { margin-top: 10px; margin-bottom: 14px; }
.topology-group { flex: 0 1 auto; min-width: 0; }
.station-heading { margin-bottom: 8px; }
.topology-modules .module-link { width: 106px; min-height: 155px; padding: 8px; color: #25415f; }
.module-link > strong { display: block; font-size: 12px; line-height: 1.4; }
.topology-modules :deep(.module-picture) { height: 100px; min-height: 100px; }
#topology-review { margin-bottom: 12px; padding: 12px; border: 1px solid #dfbd97; border-radius: 6px; background: #fff9ed; }
</style>
