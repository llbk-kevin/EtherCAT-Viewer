<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import ParameterField from '../ParameterField.vue'
import { useNotifications } from '../../stores/notifications'
import { useViewerStore } from '../../stores/viewer'
import { parameterError, type FieldChoice, type ParameterDefinition, type Readback } from './parameters'

const store = useViewerStore()
const notices = useNotifications()
const masks: Record<string, number> = { freerun: 1, sm: 2, dc: 12 }
const syncChoices: readonly FieldChoice[] = [
  ['current', '保留设备模式'],
  ['freerun', '自由运行'],
  ['sm', '帧同步'],
  ['dc', 'DC 分布式时钟'],
]
const relevantDevices = computed(() => {
  const live = store.state.hardware_details
  const devices: { kind: string; supported_modes?: number }[] = live?.length ? live : store.capabilities
  return devices.filter(device => device.kind === 'ai' || device.kind === 'ao')
})
const syncOptions = computed(() => syncChoices.filter(([mode]) => mode === 'current'
  || relevantDevices.value.every(device => device.supported_modes == null
    || (device.supported_modes & masks[String(mode)]) !== 0)))
const communication = computed<ParameterDefinition[]>(() => [
  { path: ['hardware', 'period_ms'], label: '通信周期 / ms', kind: 'number', min: 1, max: 50, step: 1, fallback: 10,
    help: '主站计划的 PDO 交换间隔。实际间隔与独立 ADC 采样率不同。DC 模式改变周期需要重连。' },
  { path: ['hardware', 'sync'], label: '电压模块同步模式', kind: 'select', options: syncOptions.value, fallback: 'current',
    help: '应用于电压模块。编码器和温度模块使用独立自由运行模式。帧同步与 DC 需要关闭电压输入滤波，关联变化会在应用前列出。' },
  { path: ['hardware', 'receive_timeout_us'], label: '收包超时 / μs', kind: 'number', min: 100, max: 20000, step: 1, fallback: 2000,
    help: '等待一轮 PDO 回应的最长时间，太短可能增加接收超时。' },
])
const faults: ParameterDefinition[] = [
  { path: ['faults', 'consecutive'], label: '连续 WKC 异常 / 次', kind: 'number', min: 1, max: 10000, step: 1, fallback: 10,
    help: '连续异常的次数或持续时间达到任一阈值时执行故障策略。' },
  { path: ['faults', 'duration_ms'], label: '最长容错时间 / ms', kind: 'number', min: 1, max: 10000, step: 1, fallback: 500,
    help: '容错期间冻结确认目标、暂停输入发送。增加该时间可能需要同时增加输出模块看门狗。' },
  { path: ['faults', 'web_wait_ms'], label: '网页失联等待 / ms', kind: 'number', min: 0, max: 3600000, step: 1, fallback: 5000 },
  { path: ['faults', 'auto_reconnect'], label: '总线故障后自动重连', kind: 'switch', fallback: true,
    help: '手动断开会停止重连。恢复后先确认零输出，从锁定状态重新授权。' },
]

type Target = 'parameter' | 'diagnostic'
const maintenanceTarget = ref<Target>()
const maintenanceBusy = ref(false)
const available = computed(() => {
  const readback: Readback | undefined = store.state.parameter_readback
  return {
    parameter: Object.values(readback?.fields ?? {}).some(field => {
      const updated = field.polling ?? field
      return updated.status === 'needs_maintenance' || !!updated.maintenance_pending
    }),
    diagnostic: Number(store.state.diagnostic?.needs_maintenance) > 0,
  }
})
const canMaintain = computed(() => store.canManage && store.state.connection === 'OP' && store.state.ready
  && (store.state.connection_epoch ?? store.state.session) != null && !maintenanceBusy.value)
const currentBusName = computed(() => store.buses.find(bus => bus.id === store.selectedBusId)?.name
  || store.state.bus_name || store.selectedBusId || '当前总线')
const labels: Record<string, string> = {
  ok: '本项回读已完成',
  partial: '已取得部分读数，复合字段仍待维护',
  deferred: '维护预算不足，本项仍待维护',
  unavailable: '设备回读不可用',
}
watch([() => store.selectedBusId, () => store.state.run_id, () => store.state.connection_epoch ?? store.state.session], () => {
  maintenanceTarget.value = undefined
}, { flush: 'sync' })
watch([() => available.value.parameter, () => available.value.diagnostic, canMaintain], ([parameter, diagnostic, allowed]) => {
  const target = maintenanceTarget.value
  if (target && (!allowed || !(target === 'parameter' ? parameter : diagnostic))) maintenanceTarget.value = undefined
})
async function runMaintenance() {
  const target = maintenanceTarget.value
  if (!target || !canMaintain.value || !available.value[target]) return
  const bus = currentBusName.value
  maintenanceTarget.value = undefined
  maintenanceBusy.value = true
  try {
    const response = await store.command('maintenance_read', { target })
    const receipt = response.maintenance
    if (receipt?.protection?.state !== 'acknowledged') throw new Error('维护结束时的零输出回执未知，请核对总线状态')
    const readback = receipt.readback
    const outcome = !readback ? '当前没有待维护项' : readback.status === 'error'
      ? '读取失败：' + (readback.error || '未知原因') : labels[readback.status] ?? '回读状态未知'
    notices.show(bus + ' · ' + outcome + ' · 已收到零输出回执，输出保持锁定', readback?.status === 'error')
  } catch (error) {
    notices.show(bus + ' · ' + parameterError(error), true)
  } finally {
    maintenanceBusy.value = false
  }
}
</script>

<template>
  <div class="settings-grid">
    <article class="panel">
      <h3>通信参数</h3>
      <div id="communication-settings">
        <ParameterField v-for="field in communication" :key="field.path.join('/')" :definition="field" />
        <div v-if="maintenanceBusy || available.parameter || available.diagnostic" class="maintenance-read">
          <p v-if="maintenanceBusy" class="setting-plan" role="status">正在读取一项设备参数或诊断…</p>
          <template v-else-if="maintenanceTarget">
            <p class="setting-plan" role="status">{{ currentBusName }} 将停止输出任务及桥接发布，全路请求物理零值并锁定。维护前后均检查通信回执，结束后保持锁定。</p>
            <div class="group">
              <ElButton type="danger" :disabled="!canMaintain" @click="runMaintenance">确认清零锁定并读取</ElButton>
              <ElButton @click="maintenanceTarget = undefined">取消</ElButton>
            </div>
          </template>
          <template v-else>
            <p class="setting-plan" role="status">部分设备读取超出当前 PDO 周期预算。每次维护读取一项，复合字段可能需要多次读取。</p>
            <div class="group">
              <ElButton v-if="available.parameter" :disabled="!canMaintain" @click="maintenanceTarget = 'parameter'">读取一项待维护参数</ElButton>
              <ElButton v-if="available.diagnostic" :disabled="!canMaintain" @click="maintenanceTarget = 'diagnostic'">读取一项待维护诊断</ElButton>
            </div>
          </template>
        </div>
      </div>
    </article>
    <article class="panel">
      <h3>容错与恢复</h3>
      <div id="fault-settings">
        <ParameterField v-for="field in faults" :key="field.path.join('/')" :definition="field" />
      </div>
    </article>
  </div>
</template>

<style scoped>
.settings-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
.maintenance-read { margin-top: 10px; }
@media (max-width: 800px) {
  .settings-grid { grid-template-columns: 1fr; }
}
</style>
