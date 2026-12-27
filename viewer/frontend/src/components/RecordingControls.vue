<script setup lang="ts">
import { computed } from 'vue'
import { useViewerStore } from '../stores/viewer'
const emit = defineEmits<{ request: [action: string] }>()
const store = useViewerStore()
const state = computed(() => store.state)
const flushing = computed(() => state.value.recording_state === 'flushing')
const file = computed(() => state.value.recording_state === 'complete' ?
  state.value.recording_info : state.value.previous_recording)
const suffix = computed(() => {
  const value = file.value
  return value ? '?' + new URLSearchParams({ bus_id: store.selectedBusId, recording_id: value.recording_id }) : ''
})
</script>
<template>
  <div class="record-controls">
    <el-button :disabled="!store.canManage || (state.connection !== 'OP' && !state.recording) || flushing || store.pending > 0"
      @click="emit('request', state.recording ? 'record_stop' : 'record_start')">{{ state.recording ? '停止记录' : flushing ? '正在写完末批…' : '开始记录' }}</el-button>
    <span v-if="state.recording">记录中 · {{ state.recording_info?.started_at?.substring(11,19) }}</span>
    <strong v-if="state.recording_state === 'failed' || state.record_error" class="field-error" role="alert">{{ state.record_error || '本次写入失败' }}</strong>
    <span v-if="state.record_stop_reason" role="status">{{ state.record_stop_reason }}</span>
    <template v-if="file">
      <a :href="'/api/recording' + suffix" :title="file.filename">{{ state.recording_state === 'complete' ? '下载 CSV' : '上次完成的 CSV' }} · {{ file.started_at?.slice(0,19).replace('T', ' ') }}</a>
      <a :href="'/api/recording' + suffix + '&format=metadata'">通道说明 JSON</a>
      <span v-if="(file.tail || state.record_tail) === 'missing'" class="warning">末尾样本有缺失</span>
      <span v-else-if="(file.tail || state.record_tail) === 'unknown'" class="warning">末尾完整性未知</span>
    </template>
    <a href="/static/ui/replay.html" target="_blank" rel="noopener">离线回放</a>
    <a href="/static/ui/replay.html" download="EtherCAT-Viewer-离线回放.html">下载回放页</a>
  </div>
</template>
<style scoped>
.record-controls {display:flex;align-items:center;gap:8px 12px;flex-wrap:wrap;min-width:0;font-size:13px}
.record-controls a {color:#185ba6}
</style>
