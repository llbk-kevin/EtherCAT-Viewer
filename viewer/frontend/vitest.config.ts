import { defineConfig } from 'vitest/config'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath } from 'node:url'

export default defineConfig({
  cacheDir: fileURLToPath(new URL('./node_modules/.vite', import.meta.url)),
  plugins: [vue()],
  resolve: {
    alias: Object.fromEntries(['vue', 'pinia', 'vitest', '@vue/test-utils'].map(name => [name, fileURLToPath(new URL('./node_modules/' + name, import.meta.url))])),
    dedupe: ['vue', 'pinia'],
  },
  test: {
    fsModuleCachePath: fileURLToPath(new URL('./node_modules/.vitest-cache', import.meta.url)),
    root: fileURLToPath(new URL('../../', import.meta.url)),
    include: ['tests/frontend/**/*.test.ts'],
    environment: 'happy-dom',
    globals: false,
    restoreMocks: true,
  },
})
