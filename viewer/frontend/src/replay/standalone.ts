import { createApp } from 'vue'
import '../style.css'
import ReplayPage from './ReplayPage.vue'

// No Pinia, live dashboard, HTTP client or WebSocket is linked in this entry.
createApp(ReplayPage).mount('#app')
