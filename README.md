# EtherCAT Viewer

在 Windows 上用浏览器管理倍福 EtherCAT 总线。支持多块专用网卡、多组 EK1100 和 EL3104、EL4134、EL5152、EL3202，可查看电压、计数和温度，生成 AO 波形，记录 CSV，并通过中瑞兼容或扩展 TCP 接口连接上位机。

**首次开发**先读[第 09 篇 · 环境重建与离线验收](docs/09-版本交接与离线验收.md)。当前主线采用 Vue、Python 管理服务和每总线独立的 C++/SOEM 进程。已有[精选实验记录](docs/05-现场现状与验收记录.md)，历史台架的 [1 ms 验收未通过](docs/08-原生通信内核与性能对比.md)。

![管理界面中的双耦合器与五种设备，截图来自隔离测试模型](docs/images/ethercat-topology.png)

## 一、启动

- **使用正式版**。从 [GitHub Releases](https://github.com/llbk-kevin/EtherCAT-Viewer/releases/latest) 下载 Windows x64 单文件及同名 SHA-256 文件，校验后双击运行。无需另装 Python 或 Node.js。正式版功能以对应发行说明为准。
- **使用主线源码**。按 [安装说明](docs/01-安装与首次启动.md) 准备 Python 3.12 x64、Git、Visual Studio 2022 C++ 工具、Windows SDK、CMake、Node.js 与 npm，再运行以下命令。

```powershell
git clone https://github.com/llbk-kevin/EtherCAT-Viewer.git
cd EtherCAT-Viewer
.\start-viewer.cmd
```

连接实机还需单独安装 [Npcap](https://npcap.com/#download)，勾选 **Install Npcap in WinPcap API-compatible Mode**。打开 [本机仪表盘](http://127.0.0.1:8765/)，选择总线和直连 EK1100 X1 的网卡，扫描并核对拓扑后连接。确认通信和零目标回执后逐路授权。换线或退出前执行“全部清零并锁定”，检查各总线结果。

## 二、没有设备时查看记录

当前源码的“实时波形与控制”页可下载独立回放页。已有该 HTML 时，直接双击即可查看本地 CSV、诊断 ZIP 或内置教学样例。回放不启动主站，不上传文件。下图使用合成数据演示两路曲线和异常定位。

![只读回放对照 AO2 目标与 AI1 回读，并定位 WKC、漏期和源缺口](docs/images/offline-replay.png)

## 三、文档导航

1. [安装与首次启动](docs/01-安装与首次启动.md)
2. [实机接线与仪表盘操作](docs/02-实机接线与仪表盘操作.md)
3. [系统架构与实现细节](docs/03-系统架构与实现细节.md)
4. [通信诊断与故障排查](docs/04-通信诊断与故障排查.md)
5. [现场现状与验收记录](docs/05-现场现状与验收记录.md)
6. [开发、打包与发布](docs/06-开发、打包与发布.md)，含目录与 Git 同步规范、依赖体积和专项实验命令
7. [中瑞协议桥接与兼容说明](docs/07-中瑞协议桥接与兼容说明.md)
8. [原生通信内核与性能对比](docs/08-原生通信内核与性能对比.md)
9. [长期维护、环境重建与离线验收](docs/09-版本交接与离线验收.md)，含复验步骤、五批改动和现场待办入口

## 四、外部参考

[中瑞 E1682 TCP/IP 通信协议](reference/中瑞E1682-TCP-IP通信协议.md) · [第三方组件与许可](THIRD-PARTY-NOTICES.md)
