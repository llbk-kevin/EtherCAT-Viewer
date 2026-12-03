<script setup lang="ts">
import { computed, ref, useId } from 'vue'
import HelpTip from '../HelpTip.vue'
import ParameterField from '../ParameterField.vue'
import { channelDisplayName, channelOrigin, channelStatus, encoderSignalHelp, typedMeasurements, typedReading,
  type ModuleCapability } from '../../lib/presentation'
import { useViewerStore } from '../../stores/viewer'
import type { Channel } from '../../types'
import { catalogField, type ChannelEditor } from './channelEditor'
import { parameterError, type ParameterDefinition } from './parameters'
import { typedSample } from './topology'

const props = defineProps<{ channel: Channel; busName: string; editor: ChannelEditor; capability: ModuleCapability }>()
const store = useViewerStore()
const id = useId()
const title = computed(() => channelDisplayName(props.channel,
  store.config && store.config.revision >= (store.state.config_revision ?? 0)
    ? store.config.channels : store.state.channel_profiles ?? store.config?.channels ?? {},
))
const name = computed<ParameterDefinition>(() => ({
  path: ['channels', props.channel.id, 'name'], label: '通道名称', kind: 'text', fallback: '', compact: true,
}))
const fields = computed(() => props.capability.channelFields.map(field => catalogField(
  field, ['modules', props.channel.module_id], String(props.channel.channel - 1),
)).filter((field): field is ParameterDefinition => !!field))
const availability = computed(() => store.sampleAvailability)
const sample = computed(() => typedSample(
  availability.value === 'live' ? store.lastSample : null, store.state.typed, props.channel.id,
))
const state = computed(() => channelStatus(sample.value, availability.value))
const value = computed(() => typedReading(sample.value, props.channel, availability.value))
const measurements = computed(() => typedMeasurements(sample.value, availability.value))
const busy = ref(false)
const feedback = ref('')
const failure = ref(false)
const minimum = computed(() => props.channel.min ?? -2147483648)
const maximum = computed(() => props.channel.max ?? 2147483647)
const canPreset = computed(() => props.capability.features.includes('encoder_preset')
  && store.canManage && store.state.connection === 'OP' && !busy.value)

async function preset(value: number | string) {
  if (!canPreset.value) return
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < minimum.value || value > maximum.value) {
    feedback.value = '请输入 ' + minimum.value + ' 至 ' + maximum.value + ' 之间的整数'
    failure.value = true
    return
  }
  busy.value = true
  failure.value = false
  feedback.value = '等待设备握手与读回…'
  try {
    await store.requestSetting('encoder_preset', { channel_id: props.channel.id, value })
    feedback.value = '计数预置已获设备确认'
  } catch (error) {
    failure.value = true
    feedback.value = parameterError(error)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <article class="panel channel-profile typed-profile" :data-module="channel.module_id" :data-channel="channel.id"
    role="group" :aria-labelledby="id + '-label'">
    <h3 :id="id + '-label'">{{ title }}</h3>
    <p class="channel-origin">{{ channelOrigin(channel, busName) }}</p>
    <output class="typed-value" :data-typed-value="channel.id">{{ value }}</output>
    <div class="typed-state-line">
      <p class="typed-state channel-state" :data-status="state.kind" :data-typed-state="channel.id">{{ state.label }}</p>
      <HelpTip v-if="capability.features.includes('encoder_preset')" :text="encoderSignalHelp" label="查看计数、A/B 电平与脉冲周期说明" />
    </div>
    <p v-if="measurements" class="typed-extra muted">{{ measurements }}</p>
    <ParameterField :definition="name" />
    <ParameterField v-for="field in fields" :key="field.path.join('/')" :definition="field" />
    <form v-if="capability.features.includes('encoder_preset')" class="typed-control" :data-busy="busy || undefined"
      @submit.prevent="preset(editor.preset)">
      <label :for="id + '-preset'">预置计数
        <input :id="id + '-preset'" v-model.number="editor.preset" type="number" required step="1"
          :min="minimum" :max="maximum" :disabled="!canPreset" :aria-label="title + ' 预置计数'">
      </label>
      <ElButton native-type="submit" :disabled="!canPreset">预置</ElButton>
      <HelpTip text="输入有符号整数并点击预置，等待设备握手确认。" label="查看预置计数说明" />
      <ElButton :disabled="!canPreset" @click="preset(0)">计数清零</ElButton>
      <HelpTip text="向本通道预置 0，收到设备回执后显示确认，后续脉冲仍会继续计数。" label="查看计数清零说明" />
    </form>
    <p v-if="feedback" :class="failure ? 'field-error' : 'muted'" role="status">{{ feedback }}</p>
  </article>
</template>

<style scoped>
.typed-state-line, .typed-control { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.typed-state-line { margin: 5px 0; }
.typed-state-line p { margin: 0; }
.typed-control { margin-top: 10px; }
.typed-control label { flex-basis: 100%; }
.typed-control input { max-width: 210px; }
</style>
