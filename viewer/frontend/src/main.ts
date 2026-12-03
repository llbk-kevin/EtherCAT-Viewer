import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { ElButton, ElDialog, ElPopover, ElSwitch, ElTabs, ElTabPane, ElInput, ElInputNumber, ElSelect, ElOption, ElTag, ElAlert, ElCollapse, ElCollapseItem } from 'element-plus'
import 'element-plus/dist/index.css'
import './style.css'
import App from './App.vue'

const app = createApp(App).use(createPinia())
for (const component of [ElButton, ElDialog, ElPopover, ElSwitch, ElTabs, ElTabPane, ElInput, ElInputNumber, ElSelect, ElOption, ElTag, ElAlert, ElCollapse, ElCollapseItem]) app.component(component.name!, component)
app.mount('#app')
