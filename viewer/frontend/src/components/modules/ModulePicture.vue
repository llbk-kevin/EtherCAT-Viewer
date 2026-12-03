<script setup lang="ts">
import { ref, watch } from 'vue'

const props = defineProps<{ model: string; image?: string }>()
const failed = ref(false)
watch(() => props.image, () => { failed.value = false })
</script>

<template>
  <img v-if="image && !failed" class="module-picture" :src="image" :alt="model + ' 产品图'" @error="failed = true">
  <span v-else class="module-picture picture-fallback">暂无产品图</span>
</template>
