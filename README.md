# EtherCAT Viewer

在 Windows 上连接 Beckhoff EK1100、EL3104、EL4134、EL5152 和 EL3202，支持多网卡独立总线、多组耦合器、电压、温度和编码器模块、波形发生器、通信诊断，以及中瑞采集卡 TCP 协议桥接。仪表盘运行在本机浏览器中。

当前源码由 Python 管理服务、每总线独立的 C++/SOEM 通信进程和 Vue 管理界面组成。原生内核的实测范围与限制见 [第 08 篇](docs/08-原生通信内核与性能对比.md)；本台架的 1 ms 验收未通过。GitHub 已发布版本的能力以其发行说明为准。

以下配图保留自 v0.3.0，用于介绍设备与页面功能；当前 Vue 界面的整页截图尚待补充。新版的操作和验收范围见 [第 02 篇](docs/02-实机接线与仪表盘操作.md)及 [第 05 篇](docs/05-现场现状与验收记录.md#十五2026-12-03-vue-迁移与-dev5-交付验收)。

![多耦合器拓扑与总线选择](docs/images/ethercat-topology.png)

*六个主页面分别负责拓扑、模块与通道、波形控制、桥接、通信诊断和系统设置。拓扑按总线、耦合器和模块组织，点击模块进入对应的通道与参数。*

![EL3202 产品图、温度通道与采集报警](docs/images/modules-and-channels.png)

*电压、计数和温度通道均可命名；通信状态与测量报警分别显示，产品图片离线提供。*

## 一、下载 EXE 启动

从 [GitHub Releases](https://github.com/llbk-kevin/EtherCAT-Viewer/releases/latest) 下载 Windows x64 单文件 EXE。双击运行，控制台提示服务就绪后按启动设置打开 [仪表盘](http://127.0.0.1:8765/)。运行已打包 EXE 无需安装 Git、Python、Node.js 或编译工具。连接实机要先安装 [Npcap](https://npcap.com/#download)，勾选 **Install Npcap in WinPcap API-compatible Mode**。

## 二、从源码启动

安装 [Git for Windows](https://git-scm.com/download/win)、[Python 3.12 x64](https://www.python.org/downloads/windows/) 和 [第 01 篇列出的固定原生及 Node.js 构建工具链](docs/01-安装与首次启动.md)。确保 `python.exe` 在 PATH 中；访问受限副本时按 Git Credential Manager 提示登录。

```powershell
git clone https://github.com/llbk-kevin/EtherCAT-Viewer.git
cd EtherCAT-Viewer
python viewer/native/build.py --test
.\start-viewer.cmd
```

先构建原生通信进程，再启动管理服务。启动脚本会创建 Python 环境、核对前端源码与资源哈希，并在首次运行或前端变更后按锁定依赖构建 Vue 页面；已有资源一致时可离线复用。更新原生代码后仍需重新构建内核。

## 三、连接 EtherCAT 实机

用专用有线网卡直连已供电的第一台 EK1100 **X1**。在「EtherCAT 拓扑」页选择总线和网卡，先点击“扫描从站”，核对耦合器及模块后确认拓扑，再点击“连接”；刷新网页恢复当前连接。首次连接保持输出锁定，确认 OP 和 WKC 实际值符合预期后再做回环实验。当前八从站、双耦合器台架的预期 WKC 为 `10`，其他拓扑由主站计算。在控制页按通道允许网页控制，或在桥接页授权 TCP。停止可按控制台 **Ctrl+C** 或关闭窗口；按 **O** 可随时打开管理页。

## 四、中瑞协议桥接

在网页配置原版 8 AI/2 AO 虚拟卡或可变通道的扩展卡，公司软件连接对应 TCP 地址与端口。支持混合类型虚拟卡、逐通道读写权限、电气校准和首次配置后的无人值守启动。支持任意波形和可选的 0–3.3 V → ±10 V 输出映射；逻辑补点速率与真实采样能力分别显示。操作、协议和限制见 [中瑞协议桥接与兼容说明](docs/07-中瑞协议桥接与兼容说明.md)。v0.3.0 支持多总线与类型化通道。每张虚拟卡绑定一条总线，可跨该总线的耦合器选通道。扩展协议支持温度和计数订阅。

![多组电压、温度与计数通道](docs/images/multibus-channels.png)

*曲线使用统一通道目录，区分电压、计数和温度；未接探头产生的无效温度显示为缺失值。通道名称包含总线与耦合器归属。*

![通信诊断的周期、抖动、收发耗时与 WKC 曲线](docs/images/communication-diagnostics.png)

*诊断图展示周期、抖动与异常，展开事件可查看故障前后四项曲线；近期事件重启后仍可查询。1 ms 为可选目标，实际表现以时间线和实测统计为准。*

## 五、文档

1. [Windows 安装与首次启动](docs/01-安装与首次启动.md)
2. [实机接线与仪表盘操作](docs/02-实机接线与仪表盘操作.md)
3. [系统架构与实现细节](docs/03-系统架构与实现细节.md)
4. [通信诊断与故障排查](docs/04-通信诊断与故障排查.md)
5. [现场现状与验收记录](docs/05-现场现状与验收记录.md)
6. [开发、打包与发布](docs/06-开发、打包与发布.md)：项目目录与文件职责、目录与文件新增规则、开发规范，以及测试、打包和发布流程。
7. [中瑞协议桥接与兼容说明](docs/07-中瑞协议桥接与兼容说明.md)
8. [原生通信内核与性能对比](docs/08-原生通信内核与性能对比.md)（开发阶段、测量基线与验收证据）

第三方依赖的许可与对应源码见 [第三方组件与许可](THIRD-PARTY-NOTICES.md)。

## 六、外部参考资料

- [中瑞 E1682 TCP/IP 通信协议](reference/中瑞E1682-TCP-IP通信协议.md)
