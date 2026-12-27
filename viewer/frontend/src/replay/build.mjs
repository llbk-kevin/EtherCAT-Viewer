import { createHash } from 'node:crypto'
import { readFile, writeFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import { build } from 'vite'
import vue from '@vitejs/plugin-vue'

// Single-file reader for field handoff. The package and standalone file use
// exactly the same parser and chart. No remote runtime or server is required.
const dist = resolve('../../build/frontend')
const result = await build({
  configFile:false, publicDir:false, plugins:[vue()],
  define:{ 'process.env.NODE_ENV': JSON.stringify('production') },
  build:{
    write:false, target:'es2022', cssCodeSplit:false, copyPublicDir:false,
    lib:{entry:resolve('src/replay/standalone.ts'),name:'ViewerReplay',formats:['iife']},
  },
})
const {output} = Array.isArray(result) ? result[0] : result
const scripts=output.filter(x=>x.type==='chunk')
const stylesheet=output.find(x=>x.type==='asset' && x.fileName.endsWith('.css'))
if (scripts.length!==1 || !stylesheet) throw Error('离线回放页需要独立脚本和样式')
const code=scripts[0].code.replace(/\r\n/g,'\n').replace(/<\/script/gi,'<\\/script')
const integrity=createHash('sha256').update(code).digest('base64')
if (/\bprocess\.env\b|\bWebSocket\s*\(|\bfetch\s*\(/.test(code)) throw Error('离线回放页包含外部运行时或请求依赖')
const license=(await readFile(resolve(dist,'.vite/license.md'),'utf8')).replaceAll('&','&amp;').replaceAll('<','&lt;')
const csp="default-src 'none'; connect-src 'none'; script-src 'sha256-"+integrity+"'; style-src 'unsafe-inline'; img-src data:; form-action 'none'; base-uri 'none'"
await writeFile(resolve(dist,'replay.html'),'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'+
  '<meta http-equiv="Content-Security-Policy" content="'+csp+'"><meta name="viewport" content="width=device-width,initial-scale=1">'+
  '<title>离线回放 · EtherCAT Viewer</title><style>'+stylesheet.source+'</style></head><body><div id="app"></div>'+
  '<details style="margin:0 3%"><summary>第三方许可</summary><pre style="white-space:pre-wrap">'+license+
  '</pre></details><script>'+code+'</script></body></html>\n','utf8')
