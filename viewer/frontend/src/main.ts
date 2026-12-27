import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { ElButton, ElDialog, ElPopover, ElSwitch, ElTabs, ElTabPane, ElInput, ElInputNumber, ElSelect, ElOption, ElTag, ElAlert, ElCollapse, ElCollapseItem } from 'element-plus'
import 'element-plus/dist/index.css'
import './style.css'
// Only one application is mounted. The read-only entry never imports the
// live dashboard or starts its Pinia store, WebSocket or page management.
const replay = new URL(location.href).searchParams.get('view') === 'replay'
const screen = replay ? await import('./replay/ReplayPage.vue') : await import('./App.vue')
const app = createApp(screen.default)
if (!replay) app.use(createPinia())
for (const component of [ElButton, ElDialog, ElPopover, ElSwitch, ElTabs, ElTabPane, ElInput, ElInputNumber, ElSelect, ElOption, ElTag, ElAlert, ElCollapse, ElCollapseItem]) app.component(component.name!, component)
app.mount('#app')
