<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref } from 'vue'
defineProps<{ text: string; label?: string }>()
const visible = ref(false), pinned = ref(false), button = ref<HTMLElement>(), content = ref<HTMLElement>()
function close(event?: Event) { if (event && (button.value?.contains(event.target as Node) || content.value?.contains(event.target as Node))) return; pinned.value = false; visible.value = false }
onMounted(() => document.addEventListener('click', close))
onBeforeUnmount(() => document.removeEventListener('click', close))
</script>
<template>
  <el-popover :visible="visible" :width="320" :teleported="true">
    <template #reference><button ref="button" type="button" class="help-tip" :aria-label="label || '查看说明'" :aria-expanded="visible" @mouseenter="visible = true" @mouseleave="!pinned && (visible = false)" @focus="visible = true" @blur="!pinned && (visible = false)" @click.stop="pinned = !pinned; visible = pinned" @keydown.esc.stop="close()">i</button></template>
    <div ref="content" role="tooltip">{{ text }}</div>
  </el-popover>
</template>
