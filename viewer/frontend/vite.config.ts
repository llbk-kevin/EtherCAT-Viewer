import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath } from 'node:url'

export default defineConfig({
  plugins: [vue()],
  base: '/static/ui/',
  publicDir: false,
  build: {
    outDir: fileURLToPath(new URL('../../build/frontend', import.meta.url)),
    emptyOutDir: true,
    manifest: true,
    license: true,
    target: 'es2022',
  },
  server: {
    strictPort: true,
    proxy: {
      '/api': 'http://127.0.0.1:8765',
      '/ws': { target: 'ws://127.0.0.1:8765', ws: true },
      '/static/images': 'http://127.0.0.1:8765',
      '/static/icons': 'http://127.0.0.1:8765',
    },
  },
})
