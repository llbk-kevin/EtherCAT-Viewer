<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref, watch } from 'vue'
import uPlot from 'uplot'
import 'uplot/dist/uPlot.min.css'
import { channelPlotRange, channelAxisValues } from '../lib/plot'

const props = withDefaults(defineProps<{
  data: [number[], (number | null)[]]; range: [number, number]; unit?: string; kind?: string
  compare?: [number[], (number | null)[]]
  color?: string; height?: number; step?: boolean; visible?: boolean; time?: boolean; eventTimes?: number[]
}>(), { unit: '', kind: '', color: '#165eaa', height: 150, step: false, visible: true, time: false, eventTimes: () => [] })
const emit = defineEmits<{ range: [from: number, to: number]; follow: [] }>()
const host = ref<HTMLElement>()
const available = ref(false)
let plot: uPlot | undefined, observer: ResizeObserver | undefined, scheduled = 0
function schedule() {
  if (scheduled || !props.visible || document.hidden) return
  scheduled = requestAnimationFrame(() => { scheduled = 0; draw() })
}
function draw() {
  if (!plot || !host.value || !props.visible || document.hidden || !host.value.clientWidth) return
  available.value = props.data[1].some(Number.isFinite) || !!props.compare?.[1].some(Number.isFinite)
  const width = Math.max(160, host.value.clientWidth)
  if (plot.width !== width || plot.height !== props.height) plot.setSize({ width, height: props.height })
  plot.batch(() => {
    plot!.setData(props.compare ? uPlot.join([props.data,props.compare]) : props.data, false)
    plot!.setScale('x', { min: props.range[0], max: props.range[1] })
    plot!.setScale('y', { min: null as unknown as number, max: null as unknown as number })
  })
}
function wheel(event: WheelEvent) {
  event.preventDefault()
  if (!plot) return
  const rectangle = plot.over.getBoundingClientRect()
  const fraction = Math.max(0, Math.min(1, (event.clientX - rectangle.left) / rectangle.width))
  const span = Math.max(.05, (props.range[1] - props.range[0]) * (event.deltaY < 0 ? .8 : 1.25))
  const anchor = props.range[0] + fraction * (props.range[1] - props.range[0])
  emit('range', anchor - fraction * span, anchor + (1 - fraction) * span)
}
onMounted(() => {
  plot = new uPlot({
    width: Math.max(160, host.value!.clientWidth), height: props.height, legend: { show: false },
    scales: { x: { time: props.time }, y: { range: (_u, min, max) => channelPlotRange(props.kind, min, max) } },
    axes: [ { stroke: '#506075', grid: { stroke: '#e6ebf1' }, size: 26, space: 65 }, { stroke: '#506075', grid: { stroke: '#e6ebf1' }, size: props.kind === 'counter' ? 80 : 48,
      ...(props.kind === 'counter' ? { incrs: [1,2,5,10,20,50,100,200,500,1000,2000,5000,10000,20000,50000,100000,200000,500000,1000000,2000000,5000000,10000000,20000000,50000000,100000000,200000000,500000000,1000000000,2000000000] } : {}),
      values: (_u, values) => channelAxisValues(props.kind, values, available.value) } ],
    cursor: { drag: { x: true, y: false, setScale: false, dist: 6 } },
    series: [{}, { stroke: props.color, width: 1.5, spanGaps: false, ...(props.step ? { paths: uPlot.paths.stepped!({ align: 1 }) } : {}) },
      ...(props.compare ? [{stroke:'#c75a13', width:1.6,spanGaps:false}] : [])],
    hooks: { setSelect: [u => { if (u.select.width >= 6) { emit('range', u.posToVal(u.select.left, 'x'), u.posToVal(u.select.left + u.select.width, 'x')); u.setSelect({ left: 0, top: 0, width: 0, height: 0 }, false) } }], draw: [u => {
      const ctx = u.ctx; ctx.save(); ctx.strokeStyle = '#bf6b24'; ctx.setLineDash([3, 3]);
      for (const t of props.eventTimes) { if (t < props.range[0] || t > props.range[1]) continue; const x = u.valToPos(t, 'x', true); ctx.beginPath(); ctx.moveTo(x, u.bbox.top); ctx.lineTo(x, u.bbox.top + u.bbox.height); ctx.stroke() }
      ctx.restore()
    }] },
  }, props.compare ? [[], [], []] : [[], []], host.value!)
  plot.over.addEventListener('wheel', wheel, { passive: false })
  plot.over.addEventListener('dblclick', follow)
  observer = new ResizeObserver(schedule); observer.observe(host.value!)
  document.addEventListener('visibilitychange', schedule)
  schedule()
})
function follow() { emit('follow') }
watch(() => [props.data, props.compare, props.range, props.visible, props.height, props.eventTimes], schedule)
onBeforeUnmount(() => { cancelAnimationFrame(scheduled); observer?.disconnect(); document.removeEventListener('visibilitychange', schedule); plot?.over.removeEventListener('wheel', wheel); plot?.over.removeEventListener('dblclick', follow); plot?.destroy() })
</script>
<template><div class="time-plot"><span class="plot-unit">纵轴 / {{ unit || '数值' }}</span><div ref="host" class="plot-host" /><p v-if="!available" class="plot-empty">此时间窗暂无有效数据</p></div></template>
