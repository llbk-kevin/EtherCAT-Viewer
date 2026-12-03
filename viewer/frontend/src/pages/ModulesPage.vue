<script setup lang="ts">
import { computed, nextTick, reactive, ref, watch } from 'vue'
import ParameterField from '../components/ParameterField.vue'
import ModulePicture from '../components/modules/ModulePicture.vue'
import TypedChannelCard from '../components/modules/TypedChannelCard.vue'
import VoltageChannelCard from '../components/modules/VoltageChannelCard.vue'
import { catalogField, createChannelEditor, focusTabKey, type ChannelEditor } from '../components/modules/channelEditor'
import type { ParameterDefinition } from '../components/modules/parameters'
import { deviceId, type TopologyDevice } from '../components/modules/topology'
import { moduleInfo } from '../lib/presentation'
import { useNavigationStore } from '../stores/navigation'
import { useViewerStore } from '../stores/viewer'
import type { Channel } from '../types'

const props = defineProps<{ active?: boolean }>()
const store = useViewerStore()
const navigation = useNavigationStore()
const tabs = ref<HTMLElement>()
const busName = computed(() => store.buses.find(bus => bus.id === store.selectedBusId)?.name
  || store.state.bus_name || '当前总线')
const editors = reactive(new Map<string, ChannelEditor>())
function channelEditor(channelId: string) {
  const key = JSON.stringify([store.selectedBusId, channelId])
  if (!editors.has(key)) editors.set(key, createChannelEditor())
  return editors.get(key)!
}

type ManagedModule = { id: string; device: TopologyDevice; position: number; channels: Channel[]; editable: boolean }
const modules = computed(() => {
  const byId = new Map<string, ManagedModule>()
  const topology = store.config?.topology
  const devices: TopologyDevice[] = topology?.devices?.length ? topology.devices : topology?.modules ?? []
  for (const [position, device] of devices.entries()) {
    const id = deviceId(device)
    if (id) byId.set(id, { id, device, position: device.position ?? position + 1, channels: [], editable: true })
  }
  for (const kind of ['ai', 'ao', 'typed'] as const) {
    for (const source of topology?.channels[kind] ?? []) {
      let module = byId.get(source.module_id)
      if (!module) {
        module = { id: source.module_id, device: { id: source.module_id, name: source.module, station_index: source.station_index },
          position: source.slave_position ?? 0, channels: [], editable: true }
        byId.set(source.module_id, module)
      }
      module.channels.push(source.kind ? source : { ...source, kind })
    }
  }
  const selected = navigation.selectedModules[store.selectedBusId]
  if (selected && !byId.has(selected)) {
    const found: TopologyDevice | undefined = (store.state.discovery?.devices ?? store.state.devices ?? [])
      .find((device: TopologyDevice) => deviceId(device) === selected)
    if (found) byId.set(selected, { id: selected, device: found, position: found.position ?? 0, channels: [], editable: false })
  }
  return [...byId.values()].sort((left, right) => left.position - right.position)
    .map(module => ({ ...module, capability: moduleInfo(module.device, store.moduleCatalog) }))
})
const selected = computed(() => {
  const id = navigation.selectedModules[store.selectedBusId]
  return modules.value.find(module => module.id === id) ?? modules.value.find(module => module.channels.length) ?? modules.value[0]
})
const fields = computed(() => {
  const module = selected.value
  if (!module?.editable) return []
  return module.capability.moduleFields.map(field => catalogField(field, ['modules', module.id]))
    .filter((field): field is ParameterDefinition => !!field)
})
const activeModuleKey = computed(() => JSON.stringify([store.selectedBusId, selected.value?.id]))

function revealModule(focus = false) {
  void nextTick(() => {
    const tab = tabs.value?.querySelector<HTMLElement>('[aria-selected="true"]')
    if (!tab || !tab.getClientRects().length) return
    const strip = tabs.value!
    const parent = strip.getBoundingClientRect()
    const child = tab.getBoundingClientRect()
    if (child.right > parent.right) strip.scrollLeft += child.right - parent.right
    if (child.left < parent.left) strip.scrollLeft += child.left - parent.left
    if (focus) tab.focus({ preventScroll: true })
  })
}
watch([() => props.active ?? true, () => selected.value?.id], ([active]) => {
  if (active) revealModule()
})
watch(() => navigation.selectedModules[store.selectedBusId], (id, previous) => {
  if (id && id !== previous && navigation.page === 'calibration') revealModule(true)
}, { flush: 'post' })
</script>

<template>
  <div class="page-stack" data-view="calibration">
    <nav v-if="modules.length" id="module-tabs" ref="tabs" class="module-tabs" role="tablist"
      aria-label="选择从站模块" @keydown="focusTabKey">
      <button v-for="module in modules" :id="'module-tab-' + module.id" :key="module.id" type="button" role="tab"
        class="module-tab" :data-module="module.id" :aria-selected="module.id === selected?.id"
        :aria-controls="'module-panel-' + module.id" :tabindex="module.id === selected?.id ? 0 : -1"
        @click="navigation.selectModule(store.selectedBusId, module.id)">
        <ModulePicture :model="module.capability.model" :image="module.capability.image" />
        <strong>{{ module.device.station_index ? '耦合器 ' + module.device.station_index : '未确认站组' }} · {{ module.capability.model }}</strong>
        <span class="module-origin">从站 {{ module.position || '—' }} · {{ module.capability.description }}</span>
      </button>
    </nav>
    <div id="module-settings">
      <p v-if="!selected" class="muted">扫描并确认拓扑后，可查看模块与通道配置。</p>
      <section v-else :id="'module-panel-' + selected.id" :key="activeModuleKey"
        role="tabpanel" :aria-labelledby="'module-tab-' + selected.id">
        <article v-if="fields.length || !selected.channels.length" class="panel module-config">
          <template v-if="!selected.channels.length">
            <h3>{{ selected.capability.description }}</h3>
            <p v-if="!selected.editable">核对并确认拓扑后可查看模块与通道参数。</p>
            <p v-else-if="selected.capability.kind === 'coupler'">将专用以太网接口与后续 E-bus 模块连接。</p>
            <p v-else>此从站没有可配置的通道。</p>
          </template>
          <ParameterField v-for="field in fields" :key="field.path.join('/')" :definition="field" />
        </article>
        <div v-if="selected.channels.length" class="channel-grid">
          <template v-for="source in selected.channels" :key="source.id">
            <VoltageChannelCard v-if="selected.capability.features.includes('voltage_profiles')" :channel="source"
              :bus-name="busName" :editor="channelEditor(source.id)" :fault-policy="selected.capability.features.includes('fault_policy')" />
            <TypedChannelCard v-else :channel="source" :bus-name="busName" :editor="channelEditor(source.id)" :capability="selected.capability" />
          </template>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.module-origin { display: block; font-size: 12px; color: #68788b; margin-top: 4px; }
.module-config p:last-child { margin-bottom: 0; }
</style>
