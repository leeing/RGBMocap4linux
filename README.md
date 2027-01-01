# RGBMocap4linux

![通过 macOS 屏幕共享远程访问运行在 Linux 服务器上的 RGB MoCap 图形界面](docs/images/remote-vnc-macos.jpg)

[toyxyz/toyxyz_RGBMocap](https://github.com/toyxyz/toyxyz_RGBMocap) 是一款非常出色的本地 AI 视频动作捕捉工具，但原版主要面向 Windows 桌面环境。想了解原项目的完整动捕能力、模型对比与演示视频，可以直接前往**[上游仓库](https://github.com/toyxyz/toyxyz_RGBMocap)**。

**RGBMocap4linux** 是面向 Linux 与云端算力的长期扩展版本。它的出发点很直接：**打破 Windows 桌面限制，让这套动捕工作流能够舒服地运行在 Linux 工作站、WSL2、无头 GPU 服务器和 Google Colab 上，并不断把社区里更好的新算法平滑接进来。**

---

## 设计思想

### 1. 深度原生 Linux 支持，且“按需轻装”
原项目高度依赖 Windows 生态，而真正的 GPU 算力环境往往是 Linux（Ubuntu / Debian / WSL2 / 云主机）。我们不只是把程序“迁到 Linux 能跑”，而是围绕 Linux 使用习惯重构了整套部署体验：
- 一键完成多版本 Python 环境、原生 C++ 求解器与 Blender 4.5 的隔离安装，同时对 WSL2 显卡加速开箱即用；
- 支持**按算法选择性部署**——动捕环境和权重动辄几十 GB，今天只想用 FlowHMR，就只装 FlowHMR 这一套，不必每次都背着全家桶。

### 2. 远程优先：既能无头自动化，也能随时在手边打开完整界面
很多时候，显卡在远端 Linux 机器或云端，而人坐在 MacBook 或轻薄本前。项目把“远程使用”作为一等公民来设计：
- **远程图形桌面（VNC / noVNC / Web Kiosk）**：一条命令即可在无头服务器上拉起完整的 3D 硬件加速界面，支持 **macOS 原生屏幕共享（`⌘ + K`）** 与 **浏览器免客户端直连**（如顶部截图所示，即在 MacBook 上直接操控远端 Linux 的完整 3D 视口与角色重定向预览），用完即关；另提供单应用无边框浏览器模式 `./rgbmocap-web.sh start`（KasmVNC 主力、可选 `--backend selkies`，内置文件收发桥）；
- **无头命令行（CLI）**：不需要任何图形界面，就能在纯 SSH 终端里完成硬件体检、权重管理、批量推理、接触修正与 FBX / BVH / Blender 导出。

### 3. 把远程 Google Colab 变成“即用即走”的弹性算力
没有本地大显存显卡，或者想临时借用云端 L4 / A100 跑大段视频时，Google Colab 是性价比极高的选择。但直接往 Colab 搬重型 AI 项目通常会踩两个坑：每次开机重装重编太慢、往 Google Drive 塞几万个小文件卡到怀疑人生。

我们的思路是把**代码、缓存/权重、运算盘**彻底拆成三层：
- **源代码放 GitHub**：随时拉取最新更新；
- **运行环境缓存与模型权重放 Google Drive**：全部按算法打包为**单个大文件**，彻底杜绝 Drive 上堆满散装小文件；只要依赖没变，开机直接解压复用，不再反复编译；
- **推理与导出落在 Colab 本地高速盘**：按本次选定的算法只同步对应的那几个包，跑完再把成品回写 Drive。

### 4. 持续集成更多前沿动捕算法，不破坏原有地基
开源 3D/4D 人体动作捕捉领域进展极快，单靠原版内置算法远远不够。项目采用**完全独立的扩展隔离架构**来吸收社区新算法，既能持续接入更前沿的重建与跟踪方案，又绝不影响原有工作流的稳定性：
- 目前已率先独立集成 **[SAM-Body4D](docs/models/SAMBODY4D.md)**（基于 SAM 3 + MoGe-2 + SAM 3D Body 的 4D 人体网格重建管线），自带独立 Gradio 交互界面，并补齐了从 4D 网格转标准 **SMPL / BVH / FBX** 的完整导出链路；
- 后续也会沿用同样的独立隔离模式，持续吸纳更多优秀的开源动捕与重定向算法。

### 5. 为 AI Agent 时代准备的自然语言运维体验
动捕管线的部署、同步和导出参数天生繁琐。仓库内置了项目级 **AI Agent Skill** 与安全规范：当你用支持 Skill 的 AI Agent 打开本目录时，不需要记一堆命令，直接用自然语言说“在 Colab 上只部署 flow”“把权重打包同步到 Drive”或“把这段视频转成 FBX 导出”，Agent 就会按既定流程自动执行。

---

## 快速体验

```bash
# 1. Linux / WSL2 本地按需安装并无头运行（以 FlowHMR 为例）
./install_linux.sh --algo flow --skip-blender
./rgbmocap-cli.sh run --video demo.mp4 --model flowhmr --export-fbx out.fbx

# 2. 启动远程图形桌面（MacBook 屏幕共享 / noVNC，或单应用无边框 Web Kiosk）
./rgbmocap-vnc.sh start
./rgbmocap-web.sh start   # KasmVNC 单应用浏览器模式（可选 --backend selkies，内置文件收发桥）

# 3. Google Colab 一键按算法部署（自动复用 Drive 单包缓存）
bash colab_deploy.sh --algo flow --drive-root /content/drive/MyDrive/RGBMocap

# 4. 体验独立集成的 SAM-Body4D（命令行导出或打开 Gradio 界面）
./setup_sambody4d.sh --skip-occlusion-ckpts
./rgbmocap-sambody4d-gradio.sh
```

---

## 延伸阅读

- [Linux 移植与 VNC / CLI 详细指南](docs/LINUX_PORT.md)
- [SAM-Body4D 集成与导出说明](docs/models/SAMBODY4D.md)
- [Fork 分支管理与上游同步流程](docs/git-workflow.md)
- [AI Agent 运维 Skill](.agents/skills/rgbmocap-ops/SKILL.md) 与 [仓库 Agent 规范](AGENTS.md)
- 上游原版文档：[用户指南](docs/USER_GUIDE.md) · [命令行文档](docs/CLI.md) · [模型说明](docs/models/README.md)

---

## 致谢与许可

感谢 **[toyxyz/toyxyz_RGBMocap](https://github.com/toyxyz/toyxyz_RGBMocap)** 与 **[gaomingqi/sam-body4d](https://github.com/gaomingqi/sam-body4d)** 的开源贡献。原项目代码与文档采用 [MIT License](LICENSE)，各第三方组件与受限模型权重保留其原有许可协议（见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。
