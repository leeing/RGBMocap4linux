# RGBMocap4linux

![在浏览器/远程端访问运行在 Linux 服务器上的 RGB MoCap 图形界面](docs/images/remote-vnc-macos.jpg)

[toyxyz/toyxyz_RGBMocap](https://github.com/toyxyz/toyxyz_RGBMocap) 是一款非常出色的本地 AI 视频动作捕捉工具，但原版主要面向 Windows 桌面环境。想了解原项目的完整动捕能力、模型对比与演示视频，可以直接前往**[上游仓库](https://github.com/toyxyz/toyxyz_RGBMocap)**。

**RGBMocap4linux** 是面向 Linux 与云端算力的 **Web 优先（Web-First）** 长期扩展版本。它的目标很直接：**让你在任何电脑打开一个浏览器端口，就能直接操控远端 Linux / WSL2 / 云端 GPU 上的完整 3D 动捕工作站，同时保留无头 CLI、批量队列与 Colab 弹性算力作为可选补充。**

---

## 设计思想

### 1. Web 优先：浏览器即工作站（默认主力使用方式）
大多数时候显卡在远端 Linux 服务器或云算力平台上，而人坐在 MacBook 或轻薄本前。项目把**单端口 Web Studio**作为默认主力入口：
- **单端口统一 Web Studio（`./scripts/web/rgbmocap-web.sh start --single-port`）**：对上游 Qt 3D UI 零重写，默认使用 **KasmVNC**，可选低延迟 **Selkies**（`--backend selkies`，支持 WebSockets / `--webrtc`，WSL2 只读 `/tmp/.X11-unix` 已自动隔离挂载）；仅暴露 **1 个端口**（`6900` / `8079` `/_portal/`），支持无边框自适应缩放、自签名 HTTPS、Cookie 登录（统一认证并彻底解决 Safari Basic Auth 兼容问题），配套 `./scripts/web/rgbmocap-web.sh install-deps` 一键装依赖与 `doctor` GPU 渲染诊断；
- **内置可折叠文件收发桥抽屉（`/_files/`）**：直接在浏览器右侧上传视频（`uploads/`）、一键复制服务器路径粘贴到 Qt 打开框、流式打包下载导出目录（`.zip`/`.tar`，`projects/` 严格只读防误删）、按需回传 Drive/`rclone` 并查看批处理队列；
- **云端 GPU 容器开箱即用（`Dockerfile` + `docker-compose.yml`）**：基于 CUDA 12.8 Runtime 直接启动单端口 Web Studio（默认暴露 `6900`、`shm_size: 8gb`、`RGB_MOCAP_DATA=/data`），适合 Seele / AutoDL / RunPod 等单端口云算力平台；
- （原经典 VNC `./scripts/web/rgbmocap-vnc.sh` 保留为独立端口 `:1 / 5901 + 6080` 的兼容备选，供 macOS 原生屏幕共享等场景使用。）

### 2. 深度原生 Linux 支持，且“按需轻装”
围绕 Linux 使用习惯（Ubuntu / Debian / WSL2 / 云主机）重构部署体验：
- 一键完成多版本 Python 环境、原生 C++ 求解器与 Blender 4.5 的隔离安装，对 WSL2 显卡加速开箱即用；
- 支持**按算法选择性部署**——今天只想用 FlowHMR，就只装 FlowHMR 这一套，不必背着几十 GB 全家桶；
- 上游进阶扩展同样提供独立安装脚本，按需启用：`./scripts/setup/setup_sam31.sh`、`./scripts/setup/setup_mose3.sh`（物体追踪）、`./scripts/setup/setup_vidihand2.sh`（第一人称手部追踪）、`./scripts/setup/setup_gemx.sh`、`./scripts/setup/setup_prompthmr.sh`、`./scripts/setup/setup_mamma.sh`、`./scripts/setup/setup_gnm.sh`（Google GNM Head 面部追踪）。

### 3. 自动化批处理与云端弹性算力（Watch 队列 / 统一 CLI / Colab）
在主力 Web 界面之外，保留轻量的非交互式自动化能力：
- **监视目录批处理（`./scripts/run/rgbmocap-watch.sh`）**：上传到 `uploads/inbox/` 自动无头批处理输出至 `exports/batch/`，内置 CUDA OOM 自动降级 `low_vram` 重试、`generic`/`discord`/`slack`/`feishu` Webhook 通知与 `--on-idle-cmd`；
- **统一无头 CLI（`./scripts/run/rgbmocap-cli.sh`）**：集成 `doctor`、`models`、`run`、`sambody4d`、`gnm-head` 并直接透传全部上游 `cli_boot.py` 子命令；
- **Google Colab 单包缓存与 Linux CI**：代码由 `.github/workflows/linux-ci.yml` 自动回归校验，运行环境与权重按算法打成单个大文件存 Google Drive（覆盖 `flow` / `flow_soma` + `--with-vggt-commercial` / `exmr` / `gvhmr` / `sam31` / `mose3` / `gemx` / `prompthmr` / `mamma` / `vidihand2` / `sambody4d` / `gnm`），彻底杜绝小文件卡顿。

### 4. 持续同步上游并扩展前沿动捕算法，不破坏原有地基
- **持续跟进上游新能力并完成 Linux 适配**（已同步至上游 `ee8a3f4`）：支持 FlowHMR 实验性 **SOMA-X + VGGT-1B-Commercial** 商用路线、**MoSE3** 物体追踪、**ViDiHand2** 第一人称手部追踪、GEM-X 时序平滑与 SAM 3.1 选人、多视角拆分 3D 预览、角色表情 Shape Keys / PMX 表情眼动与足部 IK 导出、Blender 烘焙体网格，以及 Body Contact 进阶选项与时间轴帧区间控制；
- **独立隔离集成前沿管线**：已集成 **[SAM-Body4D](docs/models/SAMBODY4D.md)**（支持主界面 `AI Motion Model > SAM-Body4D` 与独立 Gradio，自动完成 **SMPL22** 转换并桥接进 GVHMR 兼容工作区）以及 **[Google GNM Head](docs/models/GNM_HEAD.md)**（Apache 2.0 精简 LiteRT + JAX 面部追踪，支持主界面 `Track Face > Face Engine`、OpenXR 68 → ARKit 52 含真实 `tongueOut`、全旋转 Live Link CSV 与 `.blend` 导出）。

### 5. Web 优先的 AI Agent 自然语言运维体验
仓库内置项目级 **AI Agent Skill** 与安全规范：当你用支持 Skill 的 AI Agent 打开本目录时，直接用自然语言说“帮我装好 Web 依赖并启动单端口浏览器界面”“切换到 Selkies 后端”“体检 GPU 渲染与端口状态”“开启监视目录批处理队列”或“把 SAM-Body4D 结果转成主工程并导出 FBX”，Agent 就会按既定流程自动执行。

---

## 快速体验

```bash
# 1. 推荐：启动单端口 Web Studio（浏览器打开完整 3D 界面 + 文件收发桥）
./scripts/setup/install_linux.sh --algo flow --skip-blender
./scripts/web/rgbmocap-web.sh install-deps --backend kasmvnc --yes
./scripts/web/rgbmocap-web.sh start --single-port          # 打开 https://127.0.0.1:6900/_portal/（SSH: ssh -L 6900:127.0.0.1:6900 user@host）
# 或切 Selkies 流式后端：./scripts/web/rgbmocap-web.sh start --backend selkies --single-port
# 或云端 GPU 容器一键起：WEB_PASSWORD='strong-password' docker compose up -d

# 2. 可选：监视目录批量队列与统一无头 CLI（自动化补充）
./scripts/run/rgbmocap-watch.sh start --model flowhmr --correct-contacts --export-bvh
./scripts/run/rgbmocap-cli.sh run --video demo.mp4 --model flowhmr --correct-contacts --export-fbx out.fbx

# 3. 可选：Google Colab 按算法单包部署
bash scripts/cloud/colab_deploy.sh --algo flow_soma --with-vggt-commercial --drive-root /content/drive/MyDrive/RGBMocap

# 4. 可选：SAM-Body4D 导出并桥接进 Web 主界面精修与重定向 / Google GNM Head 面部追踪
./scripts/run/rgbmocap-cli.sh sambody4d --from-dir projects/sb4d_demo --export-smpl
./scripts/run/rgbmocap-cli.sh sambody4d --from-dir projects/sb4d_demo --to-project projects/sb4d_main
./scripts/run/rgbmocap-cli.sh gnm-head --video demo.mp4 --mode fast --export-livelink-csv face.csv
```

---

## 延伸阅读

- [单端口 Web Studio、Linux 移植、容器、队列与 CLI 详细指南](docs/LINUX_PORT.md)
- [SAM-Body4D 集成、SMPL 导出与主界面/主工程桥接说明](docs/models/SAMBODY4D.md)
- [Google GNM Head 面部追踪集成与 OpenXR/Live Link 导出说明](docs/models/GNM_HEAD.md)
- [Fork 分支管理与上游同步流程](docs/git-workflow.md)
- [AI Agent 运维 Skill](.agents/skills/rgbmocap-ops/SKILL.md) 与 [仓库 Agent 规范](AGENTS.md)
- 上游原版文档：[用户指南](docs/USER_GUIDE.md) · [命令行文档](docs/CLI.md) · [模型说明](docs/models/README.md)

---

## 致谢与许可

感谢 **[toyxyz/toyxyz_RGBMocap](https://github.com/toyxyz/toyxyz_RGBMocap)** 与 **[gaomingqi/sam-body4d](https://github.com/gaomingqi/sam-body4d)** 的开源贡献。原项目代码与文档采用 [MIT License](LICENSE)，各第三方组件与受限模型权重保留其原有许可协议（见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。
