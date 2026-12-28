# 第三方组件与许可

## 一、EtherCAT 主站库

P0/P1 对照版本使用 MIT 许可的 PySOEM 1.1.13。当前原生版本从该发行包构建 SOEM，使用 GPL-2.0 与链接例外。单文件随包提供固定源码和许可，无需安装 PySOEM 扩展。

- [PySOEM 1.1.13 对应源码包](https://files.pythonhosted.org/packages/76/32/69116eb84c8f11a64561080a1401187a904afcaee4d7bd4e9717b0a21d4e/pysoem-1.1.13.tar.gz) · [发行页及校验值](https://pypi.org/project/pysoem/1.1.13/#files)
- 源码包 `pysoem-1.1.13.tar.gz` 的 SHA-256 为 `4be98d8531e492f2ee5d21f6ef51e51493a10ee1322ed22e909c91a8bcfff950`。其中 `soem/` 为 SOEM 源码。
- [SOEM 1.4 许可证及例外](licenses/SOEM-LICENSE.txt) · [GPL-2.0 完整许可](licenses/GPL-2.0.txt)

[仓库中的上游原件](viewer/native/third_party/soem/pysoem-1.1.13.tar.gz) 保留完整发行包与 PySOEM 的 `pysoem-1.1.13/LICENSE`。SOEM 子模块快照为 `f8cb60b05f74e2329e2153640948bb2cef882449`。工具链、哈希及修复清单见 [原生依赖锁定文件](viewer/native/dependencies.json)。不使用 SOEM 2.0。

原件内 `soem/oshw/win32/wpcap/` 保留 WinPcap / libpcap 头文件和导入库。Windows x64 构建链接 `Lib/x64/Packet.lib`、`Lib/x64/wpcap.lib`。随原件保留 `Include/Packet32.h`、`Include/pcap/pcap.h` 等文件开头的版权、许可条件与免责声明，参阅 [WinPcap 许可说明](https://www.winpcap.org/misc/copyright.htm)。运行时 Npcap 的驱动、抓包 DLL 和安装器单独安装。

本项目按依赖锁定文件的顺序，在该固定版本上应用两份局部补丁：

1. [旁路诊断补丁](viewer/native/patches/soem-win32-pdo-trace.patch)观察普通 PDO 的 Npcap 调用及匹配结果，观测默认关闭；这份补丁本身不修改收发算法或超时。公共观测布局见 [C 绑定头](viewer/native/patches/soem_pdo_trace.h)。
2. [PDO 附读及接收边界补丁](viewer/native/patches/soem-win32-pdo-esc.patch)允许在普通 PDO 帧中附带一项只读 ESC 寄存器请求，分别核对 PDO、附读和 DC 回执，并修正 Windows 捕获长度、缓存、分段容量及映射表边界。接口见 [附读 C 绑定头](viewer/native/patches/soem_pdo_esc.h)。这份补丁会改变相应组帧和接收校验行为，不应视为仅增加日志。实测范围及限制见[原生内核与性能对比](docs/08-原生通信内核与性能对比.md)。

原始归档哈希不变。每份补丁、绑定头和各阶段目标文件的字节分别锁定，构建时依次校验。单文件构建将原始源码、全部补丁、绑定头和原许可证一并保存于运行资源的 `licenses/SOEM/`。这些资料对应包内 SOEM 组件，完整应用源码以本仓库对应提交为准；不从 SOEM 2.0 或其他许可版本复制实现。

原生控制管道使用 [nlohmann/json 3.11.3 单头文件](viewer/native/third_party/nlohmann/json.hpp)，遵循 [MIT 许可](licenses/nlohmann-json-LICENSE.MIT)，对应 [上游发行](https://github.com/nlohmann/json/releases/tag/v3.11.3)。构建脚本分别校验头文件与许可文本的 SHA-256。JSON 只用于低频控制消息。

## 二、网页和打包依赖

网页运行依赖及构建工具的固定版本见 [package.json](viewer/frontend/package.json)，传递依赖和下载完整性由 [package-lock.json](viewer/frontend/package-lock.json) 固定。

| 组件 | 用途 | 许可及来源 |
| --- | --- | --- |
| Vue 3 | 页面与组件运行时 | MIT。[Vue 上游许可](https://github.com/vuejs/core/blob/main/LICENSE) |
| Pinia | 页面业务状态 | MIT。[Pinia 上游许可](https://github.com/vuejs/pinia/blob/v3/LICENSE) |
| Element Plus | 网页组件 | MIT。[Element Plus 上游许可](https://github.com/element-plus/element-plus/blob/dev/LICENSE) |
| uPlot | 波形和诊断图表 | MIT。[uPlot 上游许可](https://github.com/leeoniya/uPlot/blob/master/LICENSE) · [仓库许可副本](viewer/static/vendor/LICENSE) |
| Vite | 构建工具 | MIT。[Vite 上游许可](https://github.com/vitejs/vite/blob/main/LICENSE) |
| TypeScript | 类型检查和编译工具 | Apache-2.0。[TypeScript 上游许可](https://github.com/microsoft/TypeScript/blob/main/LICENSE.txt) |

Vite 生成 `.vite/license.md`，收录实际打包进网页产物的依赖许可。源码构建产物中的路径为 `build/frontend/.vite/license.md`，单文件 EXE 解包后位于 `viewer/static/ui/.vite/license.md`。构建清单记录该文件的 SHA-256。Python 和随包收集的 Python 依赖许可位于 EXE 运行资源的 `licenses/` 目录。

刷新图标使用 Lucide 的 `rotate-cw.svg`，按 ISC 许可证提供。原图与完整许可保存在仓库中。 [项目内 SVG 与许可](viewer/static/vendor/lucide/) · [Lucide 官方源码](https://github.com/lucide-icons/lucide/blob/main/icons/rotate-cw.svg)

## 三、系统驱动

实机所需 Npcap 由使用者单独下载和安装。驱动、安装器以及 Npcap DLL 由 [Npcap 官网](https://npcap.com/#download) 提供。

## 四、设备产品图片

离线模块缩略图来自 Beckhoff 官方公开产品资料，图片版权归 Beckhoff Automation 所有，用于在本项目中识别对应真实模块，未修改产品内容。

- EK1100：[官方产品页](https://www.beckhoff.com/en-us/products/i-o/ethercat-terminals/ek1xxx-bk1xx0-ethercat-coupler/ek1100.html) · [图片来源](https://multimedia.beckhoff.com/media/ek1100__web_preview.png)
- EL3104：[官方产品页](https://www.beckhoff.com/en-us/products/i-o/ethercat-terminals/el-ed3xxx-analog-input/el3104.html) · [图片来源](https://multimedia.beckhoff.com/media/el3104__web_preview.png)
- EL4134：[官方产品页](https://www.beckhoff.com/en-us/products/i-o/ethercat-terminals/el-ed4xxx-analog-output/el4134.html) · [图片来源](https://multimedia.beckhoff.com/media/el4134_es4134__web_preview.png)
- EL5152：[官方产品页](https://www.beckhoff.com/en-us/products/i-o/ethercat-terminals/el-ed5xxx-position-measurement/el5152.html) · [图片来源](https://multimedia.beckhoff.com/media/el5152_es5152__web_preview.png)
- EL3202：[官方产品页](https://www.beckhoff.com/en-us/products/i-o/ethercat-terminals/el-ed3xxx-analog-input/el3202.html) · [图片来源](https://multimedia.beckhoff.com/media/el3202_es3202__web_preview.png)

文件位于 viewer/static/images/modules/，未使用在线运行依赖。

中瑞 E1682 产品缩略图来自厂家提供的《E1682_说明书_V1.0.1.pdf》封面，版权归原权利人所有。保留原图透明蒙版，随程序离线保存于 viewer/static/images/modules/e1682.png；原始手册不随仓库分发。原版和扩展虚拟卡共用此识别图片，扩展卡以“扩展 v1”文字区分，不表示存在对应的新型号实物。
