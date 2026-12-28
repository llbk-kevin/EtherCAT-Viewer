"""只在专项进程提供 Vue 真实页面和只读 API，允许用户中止实验、紧急清零。"""
import asyncio
from contextlib import asynccontextmanager, nullcontext
import socket
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
import uvicorn

from viewer import server
from viewer.paths import frontend_root

# 只在实验页计数实际绘制过的图，不读取 Canvas 内容。隐藏、切页和绘图停止都中止计量。
MONITOR = """
<script>
(() => {
  const drawn = new Set()
  const clear = CanvasRenderingContext2D.prototype.clearRect
  CanvasRenderingContext2D.prototype.clearRect = function(...args) {
    if (this.canvas.closest('.uplot')) drawn.add(this.canvas)
    return clear.apply(this, args)
  }
  function pulse() {
    const plots = [...drawn].filter(c => c.getClientRects().length > 0).length
    drawn.clear()
    const active = !document.hidden && location.hash === '#control'
    navigator.sendBeacon('/_experiment/pulse?active=' + Number(active) + '&plots=' + plots)
  }
  document.addEventListener('visibilitychange', pulse)
  window.addEventListener('hashchange', pulse)
  setInterval(pulse, 500)
})()
</script>
"""
BANNER = '<aside style="text-align:center;background:#fff5dc;color:#654100;padding:8px">联合负载试验 · 输出锁定 · 请保持此页可见 · 点击全部清零并锁定或在终端按 Ctrl+C 结束</aside>'


class Monitor:
    def __init__(self):
        self.last_draw = self.count = self.peak_plots = 0
        self.measuring = self.interrupted = self.stopped = False

    def update(self, active, plots):
        if not active and self.measuring:
            self.interrupted = True
        if active and plots > 0:
            self.count += 1
            self.last_draw = time.monotonic()
            self.peak_plots = max(self.peak_plots, plots)

    def drawing(self):
        return self.last_draw > 0 and time.monotonic()-self.last_draw < 3

    def check(self):
        if self.stopped:
            raise RuntimeError("用户请求全部清零并结束实验")
        if self.interrupted or self.measuring and not self.drawing():
            raise RuntimeError("曲线页被隐藏、切走或连续 3 秒未检测到绘图，不能认定为完整负载")


def create_page(manager, monitor, index):
    api = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    api.state.service = manager
    api.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])
    api.mount("/static/ui", StaticFiles(directory=frontend_root(), check_dir=False))
    api.mount("/static", StaticFiles(directory=server.STATIC))
    api.add_api_websocket_route("/ws", server.websocket)
    for path, handler in (("status", server.status), ("config", server.config),
                          ("diagnostics/history", server.history), ("events", server.events),
                          ("commands/{command_id}", server.command_result)):
        api.add_api_route("/api/" + path, handler, methods=["GET"])

    @api.get("/")
    async def page():
        return HTMLResponse(index.replace("<head>", "<head>" + MONITOR, 1).replace("<body>", "<body>" + BANNER, 1),
                            headers={"Cache-Control": "no-store"})

    @api.post("/_experiment/pulse")
    async def pulse(request: Request, active: bool, plots: int):
        if request.headers.get("origin") != f"http://{request.headers.get('host')}":
            raise HTTPException(403, "需要本机同源实验页")
        monitor.update(active, plots)
        return True

    @api.post("/api/commands")
    async def command(command: server.Command, request: Request):
        if command.action != "zero":
            raise HTTPException(403, "实验页仅提供观察和全部清零")
        result = await server.commands(command, request)
        monitor.stopped = True
        return result

    return api


class LocalServer(uvicorn.Server):
    # Ctrl+C 交给 asyncio.run 的 finally 统一收尾。
    def capture_signals(self):
        return nullcontext()


@asynccontextmanager
async def page_server(app):
    with socket.socket(socket.AF_INET) as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/#control"
        http = LocalServer(uvicorn.Config(app, lifespan="off", access_log=False, log_level="warning",
                                         timeout_graceful_shutdown=2, use_colors=False))
        task = asyncio.create_task(http.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not http.started:
                    if task.done():
                        task.result()
                        raise RuntimeError("实验页面未能启动")
                    await asyncio.sleep(.02)
            yield url
        finally:
            http.should_exit = True
            await asyncio.wait_for(task, 5)
