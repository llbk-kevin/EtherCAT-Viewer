<script setup lang="ts">
import { computed, useId } from 'vue'
import ParameterField from '../ParameterField.vue'
import TwoPointCalibration from './TwoPointCalibration.vue'
import { focusTabKey, measurementText, type ChannelEditor, type ProfileTab } from './channelEditor'
import type { ParameterDefinition } from './parameters'
import { channelDisplayName, channelOrigin } from '../../lib/presentation'
import { useViewerStore } from '../../stores/viewer'
import type { Channel } from '../../types'

const props = defineProps<{ channel: Channel; busName: string; editor: ChannelEditor; faultPolicy: boolean }>()
const store = useViewerStore()
const id = useId()
const channelPath = computed(() => ['channels', props.channel.id])
const profile = computed(() => store.config?.channels[props.channel.id])
const title = computed(() => channelDisplayName(props.channel,
  store.config && store.config.revision >= (store.state.config_revision ?? 0)
    ? store.config.channels : store.state.channel_profiles ?? store.config?.channels ?? {},
))
const choices = computed<readonly (readonly [ProfileTab, string])[]>(() => [
  ['calibration', '电气校准'], ['engineering', '物理量映射'],
  ...(props.faultPolicy ? [['policies', '失联策略'] as const] : []),
])
const activeTab = computed(() => choices.value.some(([tab]) => tab === props.editor.tab) ? props.editor.tab : 'calibration')
const calibrationEnable = computed<ParameterDefinition>(() => ({
  path: [...channelPath.value, 'calibration', 'enabled'], label: '启用电气校准', kind: 'switch', fallback: false, compact: true,
  help: 'AI 将原始电压乘增益再加偏移。AO 按校准关系反算 DAC 指令。两点计算保留当前校准开关。',
}))
const direct = computed<ParameterDefinition[]>(() => [
  { path: [...channelPath.value, 'calibration', 'gain'], label: '电气增益', kind: 'number',
    fallback: 1, min: 0.000001, compact: true },
  { path: [...channelPath.value, 'calibration', 'offset'], label: '电气偏移 / V', kind: 'number',
    fallback: 0, compact: true },
])
const mapping: readonly (readonly [string, string, ParameterDefinition['kind'], unknown])[] = [
  ['enabled', '启用物理量映射', 'switch', false],
  ['unit', '物理量单位', 'text', ''],
  ['voltage1', '映射点 1 电压 / V', 'number', 0],
  ['value1', '映射点 1 物理量', 'number', 0],
  ['voltage2', '映射点 2 电压 / V', 'number', 10],
  ['value2', '映射点 2 物理量', 'number', 100],
]
const engineering = computed<ParameterDefinition[]>(() => mapping.map(([key, label, kind, fallback]) => ({
  path: [...channelPath.value, 'engineering', key], label, kind, fallback, compact: true,
  help: key === 'enabled' ? '与电气校准独立。原版中瑞协议保持电压语义，网页可反算物理量输入。' : undefined,
})))
const policies = computed<ParameterDefinition[]>(() => [
  ['bus', '总线故障'], ['web', '网页失联'], ['tcp', 'TCP 控制端失联'],
].map(([key, label]) => ({
  path: ['faults', 'policies', key, props.channel.id], kind: 'policy', label, compact: true,
  fallback: { action: key === 'web' ? 'continue' : 'zero', voltage: 0 }, allowContinue: key === 'web',
  help: key === 'bus' ? '授权后突发总线故障才使用指定电压。人工锁定和每次重新连接优先请求物理 0 V。'
    : key === 'web' ? '管理页断开后开始计时，其他只读页不延长等待时间。只处置网页拥有的通道。'
    : '只影响该通道，其他控制者的通道继续运行。',
})))
const name = computed<ParameterDefinition>(() => ({
  path: [...channelPath.value, 'name'], label: '通道名称', kind: 'text', fallback: '', compact: true,
}))
const records = computed(() => (profile.value?.measurements ?? []).map(measurementText) as string[])
</script>

<template>
  <article class="panel channel-profile" :data-module="channel.module_id" :data-channel="channel.id" role="group" :aria-labelledby="id + '-label'">
    <h3 :id="id + '-label'">{{ title }}</h3>
    <p class="channel-origin">{{ channelOrigin(channel, busName) }}</p>
    <ParameterField :definition="name" />
    <div class="channel-tabs" role="tablist" :aria-label="title + ' 功能'" @keydown="focusTabKey">
      <button v-for="[tab, label] in choices" :id="id + '-' + tab + '-tab'" :key="tab" type="button" role="tab"
        :data-function="tab" :aria-controls="id + '-' + tab" :aria-selected="activeTab === tab" :tabindex="activeTab === tab ? 0 : -1"
        @click="editor.tab = tab">{{ label }}</button>
    </div>
    <div v-show="activeTab === 'calibration'" :id="id + '-calibration'" class="channel-function" role="tabpanel" :aria-labelledby="id + '-calibration-tab'">
      <ParameterField :definition="calibrationEnable" />
      <label class="calibration-method">校准方式
        <select v-model="editor.method" :aria-label="title + ' 校准方式'">
          <option value="direct">直接输入参数</option>
          <option value="two-point">两点计算</option>
        </select>
      </label>
      <div v-show="editor.method === 'direct'" class="calibration-direct">
        <ParameterField v-for="field in direct" :key="field.path.join('/')" :definition="field" />
      </div>
      <TwoPointCalibration v-show="editor.method === 'two-point'" :channel="channel" :editor="editor" />
      <details class="measurement-records">
        <summary>校准记录</summary>
        <p class="muted">保存测量值与计算结果用于追溯。记录本身不改变校准开关或输出。</p>
        <div class="records-text muted" :data-channel="channel.id">
          <p v-if="!records.length">暂无校准记录</p>
          <pre v-for="(record, index) in records" :key="index">{{ record }}</pre>
        </div>
      </details>
    </div>
    <div v-show="activeTab === 'engineering'" :id="id + '-engineering'" class="channel-function" role="tabpanel" :aria-labelledby="id + '-engineering-tab'">
      <ParameterField v-for="field in engineering" :key="field.path.join('/')" :definition="field" />
    </div>
    <div v-if="faultPolicy" v-show="activeTab === 'policies'" :id="id + '-policies'" class="channel-function" role="tabpanel" :aria-labelledby="id + '-policies-tab'">
      <ParameterField v-for="field in policies" :key="field.path.join('/')" :definition="field" />
    </div>
  </article>
</template>

<style scoped>
.calibration-method { margin: 8px 0; }
.measurement-records { margin-top: 10px; }
.records-text pre { font: inherit; white-space: pre-line; }
</style>
