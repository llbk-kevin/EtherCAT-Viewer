<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useViewerStore } from '../stores/viewer'
import { inspection, safeCsv } from '../lib/inspection'

const store=useViewerStore()
const opened=ref(false), showAddresses=ref(false), filter=ref(''), page=ref(0)
const view=computed(()=>store.config && opened.value && store.config.topology.channels
  ? inspection(store.config,store.transport==='offline' || store.sampleAvailability==='stale'
      ? {...store.state,status_pending:true} : store.state, showAddresses.value) : {columns:[],rows:[]})
const rows=computed(()=>view.value.rows.filter(row=>row.join(' ').toLowerCase().includes(filter.value.trim().toLowerCase())))
const pages=computed(()=>Math.max(1,Math.ceil(rows.value.length/50)))
watch([filter,showAddresses,()=>store.selectedBusId],()=>{page.value=0})
watch([()=>store.selectedBusId,opened],()=>{showAddresses.value=false;filter.value=''})
watch(pages,()=>{page.value=Math.min(page.value,pages.value-1)})
function download(){
  const file=new Blob([safeCsv([view.value.columns,...rows.value])],{type:'text/csv;charset=utf-8'})
  const anchor=document.createElement('a')
  anchor.href=URL.createObjectURL(file)
  anchor.download='EtherCAT-通道核对清单-r'+store.config?.revision+'.csv'
  anchor.click()
  setTimeout(()=>URL.revokeObjectURL(anchor.href),1500)
}
</script>
<template>
  <details class="panel" @toggle="opened=($event.target as HTMLDetailsElement).open">
    <summary>启动前核对 · 通道与 TCP 映射</summary>
    <template v-if="opened">
      <p class="muted">已保存的配置修订 {{store.config?.revision}}。当前控制方和卡的写权限分别列出。清单不改变接线、配置或输出。</p>
      <div class="group">
        <label>筛选<input type="search" placeholder="卡名、端口、通道、站组" v-model="filter"></label>
        <label><input type="checkbox" v-model="showAddresses"> 显示并导出网卡与网络地址</label>
        <button :disabled="!rows.length" @click="download">导出筛选结果 · {{rows.length}} 行</button>
        <button v-if="pages>1" :disabled="page===0" @click="page--">上一页</button>
        <button v-if="pages>1" :disabled="page===pages-1" @click="page++">下一页</button>
      </div>
      <p v-if="!rows.length">暂无匹配通道。</p>
      <div v-else class="inspect-table" tabindex="0" aria-label="设备及通道核对清单">
        <table><thead><tr><th v-for="column in view.columns" :key="column">{{column}}</th></tr></thead>
        <tbody><tr v-for="(row,i) in rows.slice(page*50,page*50+50)" :key="i">
          <td v-for="(col,j) in row" :key="j">{{col}}</td>
        </tr></tbody></table>
      </div>
    </template>
  </details>
</template>
<style scoped>
.inspect-table {overflow:auto;max-height:50vh;margin-top:12px;white-space:nowrap}
.inspect-table thead {position:sticky;top:0;background:#eff4f9}
.inspect-table td:first-child {position:sticky;left:0;background:white}
.inspect-table td {padding:9px 12px}
.group label {display:flex;align-items:center;gap:8px;white-space:nowrap}
.group label input {margin:0}
</style>
