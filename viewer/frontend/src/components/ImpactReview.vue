<script setup lang="ts">
import type { SettingPlan } from '../types'
defineProps<{plan: SettingPlan}>()
</script>
<template>
  <div v-if="plan.mode === 'reconnect'">
    <strong>{{plan.impacts?.bus_name || '本总线'}} 将停止发布并确认全路零输出，重连后保持锁定。</strong>
    <ul v-if="plan.impacts">
      <li v-for="task in plan.impacts.tasks" :key="task.id">{{task.label}}</li>
      <li v-for="card in plan.impacts.listeners" :key="card.id">{{card.name}} · {{card.connections}} 个连接 · {{card.controller || '暂无控制端'}}</li>
      <li v-if="plan.impacts.recording_id">正在进行的 CSV 录制将结束。</li>
    </ul>
  </div>
</template>
