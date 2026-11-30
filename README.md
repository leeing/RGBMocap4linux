# RGBMocap4linux

![RGB MoCap workspace](docs/images/rgbmocap-workspace.png)

**RGBMocap4linux** 是开源本地 AI 视频动作捕捉工具 **[toyxyz/toyxyz_RGBMocap](https://github.com/toyxyz/toyxyz_RGBMocap)** 的长期维护 Linux / 云端扩展分支（默认维护分支：`linux-port`）。

> **关于原项目核心能力**：上游 [toyxyz/toyxyz_RGBMocap](https://github.com/toyxyz/toyxyz_RGBMocap) 原生面向 Windows，提供基于单目/多视角 RGB 视频的本地 3D 人体动作捕捉与编辑能力（支持 ExMR、FlowHMR、GVHMR、MAMMA、PromptHMR、GEM-X、ViDiHand2、SAM 3.1 选人追踪、物理地面/身体接触修正、角色重定向及 FBX/BVH/Blender/VMD/Unreal 导出）。如需了解原项目完整功能、演示视频与参数说明，请直接查阅**[上游仓库](https://github.com/toyxyz/toyxyz_RGBMocap)**及本地 [用户指南](docs/USER_GUIDE.md) / [模型指南](docs/models/README.md)。

本仓库在 100% 保留上游推理精度、隔离运行时与模型收据校验机制的前提下，重点构建了 **Linux / WSL2 原生支持、远程桌面与无头服务器自动化、Google Colab 单包缓存部署、SAM-Body4D 4D 重建集成、AI Agent 自然语言运维能力** 以及可持续同步上游的分支管理体系。

---

## 本项目核心新增与增强特性

### 1. 原生 Linux / WSL2 全栈支持与按算法精简安装
- **完整跨平台移植**：补齐 POSIX 进程锁（`fcntl`）、路径/解释器解析（`mocap/platform_paths.py`）、`psutil` Linux 内存/句柄统计、无头 `PYOPENGL_PLATFORM=egl`、`opencv-python` 与 PySide6 Qt5/Qt6 插件路径隔离、进程组取消及 WSL2 `/usr/lib/wsl/lib` GPU 自动探测（详见 [docs/LINUX_PORT.md](docs/LINUX_PORT.md)）。
- **一键确定性安装（`./install_linux.sh`）**：基于 `uv` 自动构建精确锁定的多 Python 隔离运行时（CPython `3.10.22` + `3.12.10`，CUDA 12.8）、CMake 编译原生 C++17 接触修正求解器 `_motion_correction*.so`，并按需部署无头 Blender 4.5 LTS。
- **按算法按需安装（`--algo`）**：支持指定只安装所需算法环境，跳过不需要的运行时与 Blender（例如只跑 FlowHMR 跳过 7.2 GiB 的 `runtime_exmr` 与 `gui`/`hand`/`htd`）：
  ```bash
  # 仅安装 FlowHMR（跳过 ExMR/GVHMR/GUI/Blender）
  ./install_linux.sh --algo flow --skip-blender

  # 按需安装多个算法或完整 6 套核心环境
  ./install_linux.sh --algo exmr,flow
  ./install_linux.sh --algo all
  ```
- **可选扩展运行时 Linux 安装脚本**：提供 `./setup_sam31.sh`、`./setup_gemx.sh`、`./setup_prompthmr.sh`、`./setup_mamma.sh`。

### 2. 无头服务器 CLI 与批处理自动化（`./rgbmocap-cli.sh`）
- 无需 X11 / Wayland / OpenGL 显示服务，可直接在 SSH 终端、Docker 容器、Slurm 节点与云端 GPU 上运行：
  - `doctor`：全链路硬件/CUDA/FFmpeg/Blender/C++ 求解器/多运行时与权重就绪体检（支持 `--json`）；
  - `models list / download / import`：公开权重下载与受限权重（SMPL-X / MANO / SMPL+H / SAM 3D Body / VGGT-Omega）原子校验导入，支持 `--in-place` 原地注册零拷贝；
  - `run`：端到端视频动作捕捉、接触修正与 FBX / BVH / 便携式 Blender `.blend` 导出；
  - `sambody4d`：SAM-Body4D 4D 重建、状态检查、端到端自检与 SMPL/BVH/FBX 导出。
- 同时完全兼容上游全功能 CLI（`./runtime/bin/python -I -X utf8 cli_boot.py`，详见 [docs/CLI.md](docs/CLI.md)），支持 SAM 3.1 文本/点选追踪、UE5 Mannequin（Manny/Quinn）FBX、VRM/PMX/VMD 重定向与 `batch` 队列。

### 3. VNC / noVNC 远程桌面集成与远程管理（`./rgbmocap-vnc.sh`）
- 专为远程操控无头 Linux / WSL2 GPU 服务器打造，内置 **TigerVNC + Openbox + noVNC** 一键生命周期管理（`start` / `stop` / `restart` / `status` / `passwd`）。
- **macOS 原生屏幕共享（`Screen Sharing.app` / `⌘ + K`）开箱即用**：显式启用 `VncAuth`（24-bit `rgb888`、规避 macOS 探测连接触发黑名单问题），同时暴露浏览器免客户端 **noVNC**（`:6080`）。
- **默认安全监听**：默认仅绑定 `127.0.0.1:5901 / 6080`（推荐 SSH 端口转发），支持 `--listen-all` 供局域网 / Tailscale 直连；自动配置 OpenGL >= 4.3 Core Profile（WSL2 走 D3D12 硬件加速，无头服务器回退 Mesa `llvmpipe`）、剪贴板同步与中文字体。

### 4. Google Colab 一键部署与「零小文件」Google Drive 同步
- 面向临时 GPU 实例（推荐 Colab **L4 24GB / A100**；T4 不支持原生 BF16，无法运行 SAM 3.1），实现 **代码（GitHub） / 缓存与权重（Google Drive） / 运行盘（Colab SSD）** 三层解耦：
  - **`colab_deploy.sh`**：单条命令按算法拉取最新源码 → 命中 Drive 缓存或按需构建并回存 → 按需同步权重到本地 SSD。
  - **`tools/colab_sync.py`（「零小文件」设计）**：
    - **运行时缓存**：每个模块打包为 **1 个**带依赖锁哈希的 `.tar.zst`（如 `rt_shared_<hash8>.tar.zst`、`rt_flow_<hash8>.tar.zst`）。源码更新只要依赖未变即秒级命中缓存、**免重装免编译**；解压后自动修复 `uv` Python 软链接与 `pyvenv.cfg`。
    - **权重同步**：按非重叠分组打成**单个无压缩 PAX `.tar`**（`weights_common.tar`、`weights_sam3d_body.tar`、`weights_flow.tar` 等），流式高速解压并完整保留纳秒级 `mtime_ns` 与 `.receipt.json`（缺失收据时自动原地注册修复）。
    - **产物回写**：`sync-output` 将导出文件回传 Drive，目录自动打包为单个 `.tar`，杜绝 Drive 堆积散装小文件。

### 5. SAM-Body4D 独立集成（4D 人体网格重建 + MHR→SMPL/BVH/FBX 导出）
- 集成 [gaomingqi/sam-body4d](https://github.com/gaomingqi/sam-body4d)（SAM 3 + MoGe-2 + SAM 3D Body + 可选 Diffusion-VAS/Depth-Anything V2 遮挡补全），默认参数针对 24 GB 显存调优（`--batch-size 16`）。
- **完全独立运行时（`runtime_sambody4d/`）**：通过 `./setup_sambody4d.sh` 单独部署，**不依赖且不干扰**核心 6 套运行时。
- **结构化输出与骨骼导出**：产出版本化 `manifest.json`（v1）、无 pickle 的 MHR `params/track_<id>.npz`、无头 Blender `.blend` 网格序列，并内置 **`mhr2smpl` 转换管线**一键导出标准 **SMPL22 `.npz` / `.bvh` / 二进制 `.fbx`**。
- **工程化工具链**：提供 `--selftest`（API 契约 + 短片段 GPU 自检）、`--engine-ref`（带自动回滚的上游引擎升级）以及独立 Gradio Web UI（`./rgbmocap-sambody4d-gradio.sh`）。详见 [docs/models/SAMBODY4D.md](docs/models/SAMBODY4D.md)。

### 6. AI Agent 自然语言运维支持（Workspace Skill + 规范护栏）
- 内置标准工作区 Skill **[.agents/skills/rgbmocap-ops/SKILL.md](.agents/skills/rgbmocap-ops/SKILL.md)**（可被 Antigravity、Codex、Claude Code、Cursor 等主流 Agent 自动发现）。
- 在本项目目录中可直接用自然语言指挥 Agent 完成：按算法部署、打包/同步 Drive 缓存与权重、硬件/模型体检，以及命令行动作捕捉、接触修正、角色重定向与多格式导出。
- 根目录 [AGENTS.md](AGENTS.md) 明确声明数据保护红线与分支管理约束，防止 Agent 误删权重/工程或污染 `main` 分支。

### 7. 长期 Fork 分支治理与上游自动同步
- **`main`**：`upstream/main` 的纯净镜像，仅通过 Fast-forward 同步；配置 [.github/workflows/sync-upstream-main.yml](.github/workflows/sync-upstream-main.yml) **每日定时自动同步**上游更新。
- **`linux-port`**：默认主维护分支，通过 `./scripts/sync-upstream.sh`（支持 `--dry-run`、脏工作区拦截、冲突安全停机、合并后不自动推送）以 Merge 方式吸收 `main` 更新，不重写历史。详见 [docs/git-workflow.md](docs/git-workflow.md)。

---

## 快速开始

### A. Linux / WSL2 本地部署与无头运行
```bash
git clone -b linux-port https://github.com/leeing/RGBMocap4linux.git
cd RGBMocap4linux

# 按需安装（例如仅装 FlowHMR；完整安装直接运行 ./install_linux.sh）
./install_linux.sh --algo flow --skip-blender

# 体检与查看模型清单
./rgbmocap-cli.sh doctor
./rgbmocap-cli.sh models list --group flow

# 端到端无头动作捕捉 + 地面接触修正 + 导出 FBX & BVH
./rgbmocap-cli.sh run \
  --video /path/to/dance.mp4 --start 0.0 --end 8.0 \
  --model flowhmr --moving-camera --correct-contacts \
  --export-fbx ./out/dance.fbx --export-bvh ./out/dance.bvh
```

### B. Google Colab 按算法一键部署（零小文件缓存）
```bash
# 1) 首次在已有权重的机器上打包单文件权重到 Drive：
python3 tools/colab_sync.py pack-weights --algo flow --drive-root /content/drive/MyDrive/RGBMocap

# 2) 在 Colab VM 上一键只部署 FlowHMR（自动命中缓存并同步权重到本地 SSD）：
bash colab_deploy.sh \
  --repo https://github.com/leeing/RGBMocap4linux.git \
  --algo flow \
  --drive-root /content/drive/MyDrive/RGBMocap \
  --data-root /content/mocap_data

# 3) 导出产物回写 Drive（文件夹自动打成单个 .tar）：
python3 tools/colab_sync.py sync-output /content/out/dance.fbx --drive-root /content/drive/MyDrive/RGBMocap
```

### C. SAM-Body4D 独立部署与导出
```bash
./setup_sambody4d.sh --skip-occlusion-ckpts
./rgbmocap-cli.sh sambody4d \
  --video /path/to/clip.mp4 --start 0.0 --end 5.0 \
  --batch-size 16 --export-smpl --export-bvh --export-fbx

# 或启动 Gradio 交互界面（默认 127.0.0.1:7860）
./rgbmocap-sambody4d-gradio.sh
```

### D. 远程桌面 VNC / noVNC
```bash
./rgbmocap-vnc.sh start          # 默认绑定 127.0.0.1:5901 (VNC) / 6080 (noVNC)
./rgbmocap-vnc.sh status         # 查看 OpenGL 渲染器与连接地址
```

---

## 文档索引

- **Linux 移植架构、安装、VNC 与无头 CLI**：[docs/LINUX_PORT.md](docs/LINUX_PORT.md)
- **SAM-Body4D 安装、输出契约、自检与 SMPL/BVH/FBX 导出**：[docs/models/SAMBODY4D.md](docs/models/SAMBODY4D.md)
- **Fork 分支管理、每日同步 Actions 与冲突恢复**：[docs/git-workflow.md](docs/git-workflow.md)
- **AI Agent 运维 Skill**：[.agents/skills/rgbmocap-ops/SKILL.md](.agents/skills/rgbmocap-ops/SKILL.md) & [AGENTS.md](AGENTS.md)
- **上游文档**：[用户指南](docs/USER_GUIDE.md) · [命令行指南](docs/CLI.md) · [模型指南](docs/models/README.md) · [性能与显存实测](docs/PERFORMANCE.md) · [第三方声明](THIRD_PARTY_NOTICES.md)

---

## 致谢与许可证

- 本项目基于 **[toyxyz/toyxyz_RGBMocap](https://github.com/toyxyz/toyxyz_RGBMocap)** 长期维护演进，SAM-Body4D 集成基于 **[gaomingqi/sam-body4d](https://github.com/gaomingqi/sam-body4d)**。
- 原始 RGB MoCap 代码与文档遵循 [MIT License](LICENSE)；第三方组件、扩展模型及受限权重（SMPL-X / MANO / SMPL+H / Meta SAM 等）各自保留其原始许可协议，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
