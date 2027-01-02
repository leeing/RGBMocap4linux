# RGBMocap4linux

![通过 macOS 屏幕共享远程访问运行在 Linux 服务器上的 RGB MoCap 图形界面](docs/images/remote-vnc-macos.jpg)

[toyxyz/toyxyz_RGBMocap](https://github.com/toyxyz/toyxyz_RGBMocap) 是一款非常出色的本地 AI 视频动作捕捉工具，但原版主要面向 Windows 桌面环境。想了解原项目的完整动捕能力、模型对比与演示视频，可以直接前往**[上游仓库](https://github.com/toyxyz/toyxyz_RGBMocap)**。

**RGBMocap4linux** 是面向 Linux 与云端算力的长期扩展版本。它的出发点很直接：**打破 Windows 桌面限制，让这套动捕工作流能够舒服地运行在 Linux 工作站、WSL2、无头 GPU 服务器和 Google Colab 上，并不断把社区里更好的新算法平滑接进来。**

---

## 设计思想

### 1. 深度原生 Linux 支持，且“按需轻装”
原项目高度依赖 Windows 生态，而真正的 GPU 算力环境往往是 Linux（Ubuntu / Debian / WSL2 / 云主机）。我们不只是把程序“迁到 Linux 能跑”，而是围绕 Linux 使用习惯重构了整套部署体验：
- 一键完成多版本 Python 环境、原生 C++ 求解器与 Blender 4.5 的隔离安装，同时对 WSL2 显卡加速开箱即用；
- 支持**按算法选择性部署**——动捕环境和权重动辄几十 GB，今天只想用 FlowHMR，就只装 FlowHMR 这一套，不必每次都背着全家桶；
- 上游进阶扩展同样提供独立 Linux 安装脚本，按需启用：`./setup_sam31.sh`、`./setup_mose3.sh`（物体追踪）、`./setup_gemx.sh`、`./setup_prompthmr.sh`、`./setup_mamma.sh`、`./setup_vidihand2.sh`（第一人称手部追踪）、`./setup_gnm.sh`（Google GNM Head 面部追踪）。

### 2. 远程优先：单端口 Web Studio、容器部署、批量队列与无头 CLI
很多时候，显卡在远端 Linux 机器或云端，而人坐在 MacBook 或轻薄本前。项目把“远程使用”作为一等公民来设计：
- **单应用 Web Kiosk & 统一单端口门户（`./rgbmocap-web.sh`，浏览器直连推荐）**：对上游 Qt UI 零重写，默认使用 **KasmVNC**（`:2` / HTTPS `6901`），可选 **Selkies**（`--backend selkies`，`:3` / `8080`）。支持一键安装依赖（`install-deps`）与 **`--single-port`** 单端口门户（`6900` / `8079` `/_portal/`）：Cookie 登录彻底解决 Safari 对 KasmVNC Basic Auth 的兼容问题，右侧内置可折叠**文件收发桥**抽屉（`/_files/`，支持复制服务器路径、目录 `.zip`/`.tar` 流式打包下载、可选 Drive/`rclone` 同步及只读队列面板）；
- **云端 GPU 容器部署（`Dockerfile` + `docker-compose.yml`）**：基于 CUDA 12.8 Runtime 开箱运行单端口 Web Studio（默认暴露 `6900`、`shm_size: 8gb`、`RGB_MOCAP_DATA=/data`）；
- **经典远程图形桌面（`./rgbmocap-vnc.sh`，VNC / noVNC）**：端口隔离（`:1` / RFB `5901` + noVNC `6080`），专为 **macOS 原生屏幕共享（`⌘ + K`）** 优化（如顶部截图所示），用完即关；
- **监视目录批量队列（`./rgbmocap-watch.sh`）**：自动监听 `uploads/inbox/` 新视频并无头批处理输出至 `exports/batch/`，内置 CUDA OOM 自动降级 `low_vram` 重试、`generic`/`discord`/`slack`/`feishu` Webhook 通知与空闲钩子（`--on-idle-cmd`）；
- **统一无头命令行（`./rgbmocap-cli.sh`）**：除 Linux 专属 `doctor`（含 GPU 渲染与磁盘余量诊断）、`models`、`run`、`sambody4d`、`gnm-head` 外，直接透传全部上游 `cli_boot.py` 子命令（`reconstruct`/`correct`/`contacts`/`face`/`character`/`export`/`batch` 等）。

### 3. 把远程 Google Colab 变成“即用即走”的弹性算力
没有本地大显存显卡，或者想临时借用云端 L4 / A100 跑大段视频时，Google Colab 是性价比极高的选择。但直接往 Colab 搬重型 AI 项目通常会踩两个坑：每次开机重装重编太慢、往 Google Drive 塞几万个小文件卡到怀疑人生。

我们的思路是把**代码、缓存/权重、运算盘**彻底拆成三层：
- **源代码放 GitHub**：随时拉取最新更新，并由 **Linux GitHub Actions CI**（`.github/workflows/linux-ci.yml`）自动回归校验 Shell 语法、LF 换行、文档链接与 CPU 单元测试；
- **运行环境缓存与模型权重放 Google Drive**：全部按算法打包为**单个大文件**，覆盖 `flow` / `flow_soma`（`soma_x` + 可选 `--with-vggt-commercial`）、`exmr`、`gvhmr`、`sam31`、`mose3`、`gemx`、`prompthmr`、`mamma`、`vidihand2`、`sambody4d` 与 `gnm`（`gnm_head`），彻底杜绝 Drive 上堆满散装小文件；
- **推理与导出落在 Colab 本地高速盘**：按本次选定的算法只同步对应的那几个包，跑完再把成品回写 Drive。

### 4. 持续同步上游并扩展前沿动捕算法，不破坏原有地基
开源 3D/4D 人体动作捕捉领域进展极快，单靠原版内置算法远远不够。项目采用**完全独立的扩展隔离架构**来吸收社区新算法，既能持续接入更前沿的重建与跟踪方案，又绝不影响原有工作流的稳定性：
- **持续跟进上游新能力并完成 Linux 适配**（已同步至上游 `ee8a3f4`）：支持 FlowHMR 实验性 **SOMA-X + VGGT-1B-Commercial** 商用路线、**MoSE3** 物体追踪（`./setup_mose3.sh`）、**ViDiHand2** 第一人称手部追踪（`./setup_vidihand2.sh`）、GEM-X 时序平滑与 SAM 3.1 选人、多视角拆分 3D 预览、角色表情 Shape Keys / PMX 表情眼动与足部 IK 导出、Blender 烘焙体网格，以及 Body Contact 进阶选项与时间轴帧区间控制；
- **独立隔离集成前沿管线**：已集成 **[SAM-Body4D](docs/models/SAMBODY4D.md)**（支持主界面 `AI Motion Model > SAM-Body4D` 与独立 Gradio，自动完成 **SMPL22** 转换并桥接进 GVHMR 兼容工作区）以及 **[Google GNM Head](docs/models/GNM_HEAD.md)**（Apache 2.0 精简 LiteRT + JAX 面部追踪，支持主界面 `Track Face > Face Engine`、OpenXR 68 → ARKit 52 含真实 `tongueOut`、全旋转 Live Link CSV 与 `.blend` 导出）；
- 后续也会沿用同样的独立隔离模式，持续吸纳更多优秀的开源动捕与重定向算法。

### 5. 为 AI Agent 时代准备的自然语言运维体验
动捕管线的部署、远程桌面、批量队列、同步和导出参数天生繁琐。仓库内置了项目级 **AI Agent Skill** 与安全规范：当你用支持 Skill 的 AI Agent 打开本目录时，不需要记一堆命令，直接用自然语言说“启动单端口 Web 界面”“启动监视目录批量队列”“在 Colab 上部署 flow_soma”或“把 SAM-Body4D 结果转成主工程并导出 FBX”，Agent 就会按既定流程自动执行。

---

## 快速体验

```bash
# 1. Linux / WSL2 本地按需安装并无头运行（统一 CLI 直通上游子命令）
./install_linux.sh --algo flow --skip-blender
./rgbmocap-cli.sh run --video demo.mp4 --model flowhmr --correct-contacts --export-fbx out.fbx

# 2. Web Kiosk 单端口门户（推荐）/ 一键装依赖 / Docker 云端部署 / 经典 VNC
./rgbmocap-web.sh install-deps --backend kasmvnc --yes
./rgbmocap-web.sh start --single-port     # 默认 https://127.0.0.1:6900/_portal/（含 /_files/ 抽屉）
docker compose up -d                      # CUDA 12.8 容器启动单端口 Web Studio
./rgbmocap-vnc.sh start                   # 经典 VNC / noVNC（:1 / 5901 + 6080）

# 3. 监视目录无人值守批量队列（OOM 自动降级 low_vram + 可选 Webhook）
./rgbmocap-watch.sh start --model flowhmr --correct-contacts --export-bvh

# 4. Google Colab 一键按算法部署（支持 flow_soma / mose3 / gemx / prompthmr / mamma / vidihand2 / sambody4d / gnm）
bash colab_deploy.sh --algo flow_soma --with-vggt-commercial --drive-root /content/drive/MyDrive/RGBMocap

# 5. SAM-Body4D 导出并桥接至标准 RGB MoCap 工程 / GNM Head 面部追踪
./rgbmocap-cli.sh sambody4d --from-dir projects/sb4d_demo --export-smpl
./rgbmocap-cli.sh sambody4d --from-dir projects/sb4d_demo --to-project projects/sb4d_main
./rgbmocap-cli.sh gnm-head --video demo.mp4 --mode fast --export-livelink-csv face.csv
```

---

## 延伸阅读

- [Linux 移植、单端口 Web Studio、容器、队列与 CLI 详细指南](docs/LINUX_PORT.md)
- [SAM-Body4D 集成、SMPL 导出与主界面/主工程桥接说明](docs/models/SAMBODY4D.md)
- [Google GNM Head 面部追踪集成与 OpenXR/Live Link 导出说明](docs/models/GNM_HEAD.md)
- [Fork 分支管理与上游同步流程](docs/git-workflow.md)
- [AI Agent 运维 Skill](.agents/skills/rgbmocap-ops/SKILL.md) 与 [仓库 Agent 规范](AGENTS.md)
- 上游原版文档：[用户指南](docs/USER_GUIDE.md) · [命令行文档](docs/CLI.md) · [模型说明](docs/models/README.md)

---

## 致谢与许可

感谢 **[toyxyz/toyxyz_RGBMocap](https://github.com/toyxyz/toyxyz_RGBMocap)** 与 **[gaomingqi/sam-body4d](https://github.com/gaomingqi/sam-body4d)** 的开源贡献。原项目代码与文档采用 [MIT License](LICENSE)，各第三方组件与受限模型权重保留其原有许可协议（见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。
