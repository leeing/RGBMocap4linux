# RGBMocap4linux

![RGB MoCap workspace](docs/images/rgbmocap-workspace.png)

[toyxyz/toyxyz_RGBMocap](https://github.com/toyxyz/toyxyz_RGBMocap) 是一款非常出色的本地 AI 视频动作捕捉工具，但原版主要面向 Windows 桌面环境。想了解原项目的完整动捕能力、模型对比与演示视频，可以直接前往**[上游仓库](https://github.com/toyxyz/toyxyz_RGBMocap)**。

**RGBMocap4linux** 是面向长期演进的 Linux 与云端扩展分支。它的出发点很简单：**让这套动捕能力能够优雅地跑在 Linux 工作站、WSL2、无头 GPU 服务器和 Google Colab 上，并且能用远程桌面、命令行甚至 AI Agent 自然语言轻松驾驭。**

---

## 设计思想

### 1. 原生 Linux，并且“按需轻装”
很多移植项目止步于“勉强能跑”，但动捕工具的运行环境和权重动辄几十 GB。我们的思路是：**既要完整兼容 Linux / WSL2，也要避免每次都背着全家桶**。
因此除了完整的一键安装，项目还支持按算法选择性部署——今天只想用 FlowHMR，就只装它需要的最小环境，跳过用不到的算法和工具。

### 2. 算力在远端，操作在手边（无头 CLI + 远程桌面）
实际使用中，GPU 往往在机房或云端，而人坐在 MacBook 或轻薄本前。项目同时提供两种互不干扰的使用方式：
- **无头命令行**：适合批量处理、自动化脚本与纯终端导出（FBX / BVH / Blender）；
- **内置 VNC / 网页远程桌面**：需要直观地看 3D 预览、在画面里点选目标人物时，一键拉起远程桌面，支持 macOS 原生屏幕共享和浏览器直连，用完即关。

### 3. 把 Google Colab 当作“即用即走”的算力
在 Colab 上跑重型 AI 项目，最大的痛点是每次重启都要重新编译环境、重新下载几十 GB 权重，以及 Google Drive 面对海量小文件时奇慢无比。

我们的解法是把所有东西清晰拆成三层：
- **源代码放 GitHub**：随时拉取最新更新；
- **环境缓存与权重放 Google Drive**：全部打包成**单个大文件**（彻底杜绝 Drive 上堆满零碎小文件），依赖没变就直接复用，不再反复编译；
- **运行与推理落在 Colab 本地高速盘**：按本次选定的算法只拉取对应那几个包，跑完再把成品回写 Drive。

### 4. 拥抱新算法，但不破坏原有地基（SAM-Body4D 集成）
社区的 4D 人体网格重建方案（如 **SAM-Body4D**）迭代很快，但依赖与原版算法差异较大。我们将其作为**完全独立的扩展模块**集成进来，自带独立环境与 Gradio 交互界面，并补齐了从 4D 网格到标准骨骼（SMPL / BVH / FBX）的导出链路——既能第一时间用上新算法，又绝不污染原有稳定的工作流。

### 5. 为 AI Agent 时代准备的运维体验
动捕管线的参数和步骤天生繁琐。我们在仓库里内置了项目级 **AI Agent Skill** 与安全规范：当你用支持 Skill 的 AI Agent 打开本目录时，不需要记一堆命令，直接用自然语言说“在 Colab 上只部署 flow”“把权重打包同步到 Drive”或“把这个视频转成 FBX 导出”，Agent 就会按既定规范自动执行。

### 6. 长期跟随上游，克制侵入
Fork 项目最怕时间一长就和上游彻底脱节。本仓库采用双分支长期维护机制：
- `main` 始终保持为上游的纯净镜像，由 GitHub Actions **每天自动同步**；
- `linux-port` 作为默认开发分支，通过低侵入解耦设计持续吸收上游新特性，把未来的合并成本降到最低。

---

## 快速体验

```bash
# 1. Linux / WSL2 本地按需安装并无头运行（以 FlowHMR 为例）
./install_linux.sh --algo flow --skip-blender
./rgbmocap-cli.sh run --video demo.mp4 --model flowhmr --export-fbx out.fbx

# 2. 远程桌面（适合 MacBook 屏幕共享或浏览器直连）
./rgbmocap-vnc.sh start

# 3. Google Colab 一键按算法部署（自动复用 Drive 单包缓存）
bash colab_deploy.sh --algo flow --drive-root /content/drive/MyDrive/RGBMocap

# 4. 独立体验 SAM-Body4D（命令行导出或打开 Gradio 界面）
./setup_sambody4d.sh --skip-occlusion-ckpts
./rgbmocap-sambody4d-gradio.sh
```

---

## 延伸阅读

如果你需要具体的命令参数、排错手册或工程细节，可以按需查阅：

- [Linux 移植与 VNC / CLI 详细指南](docs/LINUX_PORT.md)
- [SAM-Body4D 集成与导出说明](docs/models/SAMBODY4D.md)
- [Fork 分支管理与上游同步流程](docs/git-workflow.md)
- [AI Agent 运维 Skill](.agents/skills/rgbmocap-ops/SKILL.md) 与 [仓库 Agent 规范](AGENTS.md)
- 上游原版文档：[用户指南](docs/USER_GUIDE.md) · [命令行文档](docs/CLI.md) · [模型说明](docs/models/README.md)

---

## 致谢与许可

感谢 **[toyxyz/toyxyz_RGBMocap](https://github.com/toyxyz/toyxyz_RGBMocap)** 与 **[gaomingqi/sam-body4d](https://github.com/gaomingqi/sam-body4d)** 的开源贡献。原项目代码与文档采用 [MIT License](LICENSE)，各第三方组件与受限模型权重保留其原有许可协议（见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。
