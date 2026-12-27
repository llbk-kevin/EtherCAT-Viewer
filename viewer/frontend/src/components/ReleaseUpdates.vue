<script setup lang="ts">
import { ref } from 'vue'
import { useViewerStore } from '../stores/viewer'

type Release = {
  version:string; current:string; available:boolean; name:string; size:number; url:string; sha256?:string; path?:string
}
const store = useViewerStore()
const releases = 'https://github.com/llbk-kevin/EtherCAT-Viewer/releases'
const latest = ref<Release>()
const busy = ref(''), failure = ref('')
async function run(action: 'check_update' | 'download_update' | 'show_update') {
  if (!store.canManage || busy.value) return
  busy.value = action
  failure.value = ''
  if (action === 'check_update') latest.value = undefined
  try {
    const args = action === 'download_update' ? {version:latest.value?.version} : {}
    const response = await store.requestSetting(action, args)
    if (action !== 'show_update') {
      if (!response.update?.version) throw Error('没有收到发布信息，请重试')
      latest.value = response.update
    }
  } catch (error) {
    failure.value = error instanceof Error ? error.message : '无法获取更新，请稍后重试'
  } finally { busy.value = '' }
}
</script>
<template>
  <article class="panel" aria-labelledby="release-title">
    <div class="section-head">
      <h3 id="release-title">在线更新</h3>
      <a :href="releases" target="_blank" rel="noopener noreferrer">GitHub 正式发布页 ↗</a>
    </div>
    <div class="group">
      <strong>当前版本 {{store.state.app_version || '—'}}</strong>
      <ElButton :disabled="!store.canManage || !!busy" @click="run('check_update')">
        {{busy==='check_update'?'正在检查…':'检查更新'}}
      </ElButton>
      <template v-if="latest">
        <a :href="releases + '/tag/v' + latest.version" target="_blank" rel="noopener noreferrer">最新正式版 v{{latest.version}}</a>
        <span v-if="!latest.available" role="status">没有更高的正式版</span>
        <ElButton v-else-if="!latest.path" type="primary" :disabled="!store.canManage || !!busy" @click="run('download_update')">
          {{busy==='download_update'?'正在下载并校验…':'下载并校验 · '+(latest.size/1048576).toFixed(1)+' MiB'}}
        </ElButton>
        <ElButton v-else :disabled="!store.canManage || !!busy" @click="run('show_update')">打开下载文件夹</ElButton>
      </template>
    </div>
    <p v-if="failure" class="field-error" role="alert">{{failure}}</p>
    <div v-if="latest?.path" class="verified" role="status">
      <strong>校验已通过</strong><code>{{latest.path}}</code><code>SHA-256 {{latest.sha256}}</code>
      <p>请先导出配置，停止发布和录制，全部清零并锁定。核对各总线的零目标回执并正常退出旧后端，再从下载目录启动新版。使用登录启动时请核对启动路径。</p>
    </div>
    <p class="muted">按需检查 Windows x64 正式版。下载不会停止采集、覆盖当前程序、自动运行文件或更改源码。</p>
  </article>
</template>
<style scoped>
.verified {display:grid;gap:6px;margin-top:12px;overflow-wrap:anywhere}
.verified strong {color:#156448}
</style>
