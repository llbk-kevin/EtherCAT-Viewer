// Only decode the project's diagnostic history entries, in memory. No path
// from a ZIP member is ever opened or written to the user's filesystem.
export type HistoryEntry = { label:string; load:()=>Promise<Record<string,unknown>> }
const max=48*1024*1024
const crcTable=Uint32Array.from({length:256},(_,i)=>{
  let v=i
  for (let bit=0;bit<8;bit++) v=(v>>>1)^((v&1)?0xedb88320:0)
  return v>>>0
})
async function bytes(file:Blob,offset:number,size:number) {
  if (offset<0 || size<0 || offset+size>file.size) throw Error('诊断压缩包已截断')
  return new DataView(await file.slice(offset,offset+size).arrayBuffer())
}
async function history(file:Blob, offset:number, compressed:number, size:number, method:number, crc:number) {
  if (compressed>max || size>max || ![0,8].includes(method)) throw Error('该条目的压缩方式或大小不受支持')
  const head=await bytes(file,offset,30)
  if (head.getUint32(0,true)!==0x04034b50 || head.getUint16(8,true)!==method) throw Error('ZIP 条目头不符')
  const start=offset+30+head.getUint16(26,true)+head.getUint16(28,true)
  if (start+compressed>file.size) throw Error('诊断历史数据已截断')
  const input=file.slice(start,start+compressed).stream()
  const reader=(method===8?input.pipeThrough(new DecompressionStream('deflate-raw')):input).getReader()
  const raw=new Uint8Array(size)
  let length=0, actual=0xffffffff
  for (;;) {
    const {value,done}=await reader.read()
    if (done) break
    if (length+value.length>size) { await reader.cancel(); throw Error('解压大小超出声明') }
    raw.set(value,length); length+=value.length
    for (const b of value) actual=crcTable[(actual^b)&255]!^(actual>>>8)
  }
  if (length!==size || ((actual^0xffffffff)>>>0)!==crc) throw Error('诊断历史大小或 CRC 不符')
  return JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(raw))
}
export async function diagnosticEntries(file:Blob):Promise<HistoryEntry[]> {
  const tail=await bytes(file,Math.max(0,file.size-65557),Math.min(file.size,65557))
  let end=tail.byteLength-22
  while(end>=0 && (tail.getUint32(end,true)!==0x06054b50 || end+22+tail.getUint16(end+20,true)!==tail.byteLength)) end--
  if (end<0) throw Error('请使用完整的项目诊断 ZIP')
  const count=tail.getUint16(end+10,true), len=tail.getUint32(end+12,true)
  if (count>4096 || len>2*1024*1024) throw Error('诊断包目录超出限制')
  const dir=await bytes(file,tail.getUint32(end+16,true),len)
  const results:HistoryEntry[]=[]
  const labels = new Set<string>()
  for(let pos=0,n=0;n<count;n++) {
    if(pos+46>dir.byteLength || dir.getUint32(pos,true)!==0x02014b50) throw Error('ZIP 目录损坏')
    const nameLen=dir.getUint16(pos+28,true)
    const name=new TextDecoder('utf-8',{fatal:true}).decode(new Uint8Array(dir.buffer,pos+46,nameLen))
    if (/^(?:[^/\\]+\/)?诊断历史\.json$/.test(name)) {
      const offset=dir.getUint32(pos+42,true), compressed=dir.getUint32(pos+20,true), size=dir.getUint32(pos+24,true)
      const method=dir.getUint16(pos+10,true), crc=dir.getUint32(pos+16,true)
      if (dir.getUint16(pos+8,true)&1) throw Error('不支持加密的诊断包')
      if (labels.has(name)) throw Error('诊断包包含重复的总线历史条目')
      labels.add(name)
      results.push({label:name,load:async()=>{
        const data=await history(file,offset,compressed,size,method,crc)
        if (name.includes('/') && data?.bus_id!==name.split('/')[0]) throw Error('目录与诊断数据的总线标识不一致')
        return data
      }})
    }
    pos+=46+nameLen+dir.getUint16(pos+30,true)+dir.getUint16(pos+32,true)
  }
  if (!results.length) throw Error('未找到本项目的诊断历史.json')
  return results
}
