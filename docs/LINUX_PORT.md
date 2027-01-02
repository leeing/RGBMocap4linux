# RGB MoCap Linux 移植架构审计与使用指南

本文档面向 Linux 桌面工作站、WSL2 环境与无头（Headless）GPU 服务器用户及开发者，完整记录 **RGB MoCap (`v1.0.1`)** 的 Linux 移植源码审计结论、跨平台兼容修复细节、一键安装流程、受限模型（MPI-IS / Hugging Face）合规导入方式，以及桌面 GUI（`./scripts/run/rgbmocap.sh`）与无头服务器 CLI（`./scripts/run/rgbmocap-cli.sh`）的完整用法。

> **兼容性原则**：本次移植严格遵循 `AGENTS.md` 规范，100% 保留上游 Windows (`os.name == 'nt'`) 分发包、独立多 Python 运行时隔离架构、推理数值精度、缓存指纹文件（`requirements-windows.txt` 等）以及模型收据校验逻辑。

---

## 1. 源码审计验证报告（对照原始迁移方案 B1–B6 及新发现崩溃缺陷）

在正式修改任何代码前，我们对上游仓库（`toyxyz/toyxyz_RGBMocap` `main` @ `42844135`）进行了全量只读静态审计与端到端实测验证，逐项核验了原始迁移方案（Opus Plan B1–B6），并额外定位、修复了 **7 类原方案未覆盖的 Linux 运行期致命崩溃缺陷**。

### 1.1 原始迁移方案（B1–B6）逐项核验与偏差修正

| 模块编号 | 原始方案假设 | 真实源码审计核验结果与修正方案 |
| --- | --- | --- |
| **B1：原生 C++17 接触修正模块 (`_motion_correction`)** | `CMakeLists.txt` 已有非 MSVC 分支；`mocap/correction.py` 仅匹配 `.pyd`。 | **基本属实，但存在 3 处关键偏差/遗漏**：<br>1. `third_party/KimodoMotionCorrection/CMakeLists.txt:76-79` 确实具备 GCC/Clang 分支（`-Wall -Wextra -msse4.1 -mavx`）并自动拉取 `pybind11 v2.11.1` 与 `Eigen 3.4.0`；我们将 SIMD 参数包裹在 `x86_64\|AMD64` 条件中以兼顾 ARM64。<br>2. Git 仓库中并不存在 `third_party/KimodoMotionCorrection/bin/` 目录——Windows 预编译二进制实际位于 `prebuilt/motion-correction/_motion_correction.cp310-win_amd64.pyd`，由安装器阶段复制到 `bin/`。<br>3. **原方案遗漏第二处 `.pyd` 扫描点**：除 `mocap/correction.py:29` 加载模块外，`mocap/worker.py:76` 在计算 `correct` 阶段缓存指纹（`fingerprint`）时也硬编码了 `.glob('*.pyd')`！已同步纳入 `*.so` 并在 `tools/build_motion_correction.py` 中新增 Linux CMake Release 编译分支。 |
| **B2：进程单实例锁 (`msvcrt.locking`)** | 仅 `tools/session_lock.py` 使用 `msvcrt.locking`。 | **部分属实，遗漏安装引擎锁**：<br>1. `tools/session_lock.py:4,14-17` 确认使用 `msvcrt.locking`，已在 POSIX 下切换为 `fcntl.flock(..., LOCK_EX \| LOCK_NB)`。<br>2. **原方案遗漏 `installer/engine.py:7,271,293`**：该文件在模块顶层直接 `import msvcrt` 并锁定 `.setup/install.lock`，导致 `setup_gemx.py`、`setup_mamma.py`、`setup_prompthmr.py` 等脚本一导入 `installer.engine` 即在 Linux 上崩溃。已同步完成 `fcntl.flock` 跨平台适配。 |
| **B3：多运行时隔离注册表 (`runtime_registry.py`)** | 6 个核心环境硬编码 `python.exe` 与 `Lib/site-packages`。 | **架构确认，补充强耦合哈希与二级运行时适配**：<br>1. 6 个核心 Profile：基于 **Python `3.10.22`** 的 `shared` (`runtime`) 及叠加层 `gui` (`runtime_gui`)、`flow` (`runtime_flow`)、`hand` (`runtime_hand`)、`htd` (`runtime_htd`)，以及基于 **Python `3.12.10`** 的独立 `exmr` (`runtime_exmr`)。POSIX 下已通过 `mocap/platform_paths.py` 适配 `bin/python`、`lib/pythonX.Y/site-packages` 与 `uv` 软链接前缀解析。<br>2. **锁文件哈希强耦合**：`mocap/runtime_registry.py` 的 SHA-256 被 `installer/runtime-lock.json` (`registry_sha256`) 与 `.setup/git-runtime-state.json` 严格校验，修改注册表后必须同步更新锁与状态收据。<br>3. **补全全部二级/可选运行时**：`face_runtime.py`（跳过 `face-windows.lock` 中仅限 `win_amd64` 的 wheel 哈希）、`setup_sam31.py`、`pear_runtime.py` + `pear/alignment_support.py`（Linux 下使用 `kornia_rs==0.1.9` `manylinux` wheel）、`gemx_runtime.py`（移除 `os.name != 'nt'` 限制并支持 Linux CUDA `.so` 解析）、`mamma_gravity.py`、`flow_hamer.py`、`scene_data.py`、`prompthmr_camera_runtime.py`（纳入 `.so` 后缀并替换 MSVC 编译参数）。 |
| **B4：外部媒体与 3D 工具 (`blender`, `ffmpeg`, `ffprobe`)** | `retarget/runtime.py` 找 Blender；`image_io.py`、`video_reader.py`、`preview_export.py` 找 FFmpeg。 | **Blender 属实，FFmpeg 定位点存在偏差**：<br>1. `mocap/retarget/runtime.py` 已补充 `runtime_character/blender`、`$RGBMOCAP_BLENDER/blender`、`/opt/blender-4.5/blender` 及系统 `PATH` 查找。<br>2. `mocap/image_io.py` 实际使用 `cv2.imdecode`（无外部二进制调用），`native_compat/video_reader.py` 使用 PyAV (`av`)，`preview_export.py` 委托给 `mocap.video.executable()`。真正的二进制解析集中在 **`mocap/video.py:14-19`**，已补充 `tools/bin/{ffmpeg,ffprobe}`（无 `.exe`）与系统 `shutil.which` 查找。 |
| **B5：安装器链路与状态收据 Schema** | 提及 `tools/bootstrap.ps1` 与 `requirements-*`。 | **修正引导链路并保护缓存指纹文件**：<br>1. 仓库中不存在 `tools/bootstrap.ps1`；真实链路为 `install.cmd -> tools/git_bootstrap.ps1 -> tools/git_managed_install.py`。<br>2. **`requirements-windows.txt`、`requirements-flow-windows.txt`、`requirements-hand-windows.txt` 被 `mocap/worker.py` 作为只读缓存指纹参与 SHA-256 计算，严禁修改或删除**。<br>3. 新增 `./scripts/setup/install_linux.sh` 及可选 `./scripts/setup/setup_{sam31,gemx,prompthmr,mamma}.sh`，完整产出符合 `launch_source.py` 校验要求的 `.setup/git-runtime-state.json` 与 `SETUP_RECEIPT.json`。 |
| **B6：GUI OpenGL 4.3 视口与冒烟参数** | `app.py` 支持 `--smoke-*` 参数，需验证 OpenGL 上下文。 | **确认 OpenGL 4.3 Compute Shader 机制**：<br>1. `mocap/viewport.py` 与 `mesh_gl.py`/`rig_gl.py` 依赖 **OpenGL 4.3 Core Profile Compute Shaders** (`glDispatchCompute`)。<br>2. 当 `QT_QPA_PLATFORM=offscreen` 时，`ViewportBase` 自动降级为普通 `QWidget`（安全跳过 3D GL 渲染，不崩溃）；在 `xvfb-run`（Mesa `llvmpipe` OpenGL 4.5 Core）或桌面 X11/Wayland/WSLg 下可完整执行 GL 4.3 计算着色器。<br>3. 注意 `app.py --smoke-run-analysis` 仅针对 GVHMR 的 `keypoints.npz`；服务器端完整无头推理请使用新增的 `./scripts/run/rgbmocap-cli.sh run`。 |

### 1.2 审计与实测发现并修复的 7 类致命 Linux 崩溃缺陷（原方案遗漏）

1. **`psutil` Windows 专属内存/句柄属性导致 GPU 推理结束后崩溃**
   - `mocap/batch_worker.py:83` 调用 `psutil.Process().num_handles()`（Windows 专属 API，Linux 下为 `num_fds()`）；
   - `mocap/worker.py:256,290,384`、`mocap/flow_backend.py:435,483`、`mocap/flow_hamer.py:180`、`mocap/playback_check.py:70-71` 直接读取 `.memory_info().peak_wset` 与 `.private`；
   - **后果**：若不修复，**每一次** `exmr_batch`、`flow_batch`、`gvhmr_batch`、`correct`、`export` 在耗费数分钟完成 GPU 推理后，都会在写收据的最后一行抛出 `AttributeError` 导致全阶段失败！
   - **修复**：在 `mocap/platform_paths.py` 中实现跨平台 `process_peak_rss()`（Linux 读取 `/proc/self/status` `VmHWM` 回退 `rss`）、`process_private_bytes()` 与 `process_handle_count()`（POSIX 调用 `num_fds()`）。

2. **`subprocess` 硬编码 `creationflags=0x08000000` 与未保护的 `subprocess.CREATE_NO_WINDOW`**
   - Linux Python 的 `subprocess.Popen`/`run` 只要传入非零 `creationflags` 即抛出 `ValueError: creationflags is only supported on Windows platforms`，直接访问 `subprocess.CREATE_NO_WINDOW` 则抛出 `AttributeError`；
   - 涉及 `mocap/video.py`（全部 `ffprobe`/`ffmpeg` 调用）、`exmr_backend.py`、`mamma_gravity.py`、`mamma_pipeline.py`、`mamma_publish.py`、`mamma_runtime.py`、`prompthmr_pipeline.py`、`prompthmr_publish.py`、`gemx_pipeline.py`、`gemx_correct.py` 及 `tools/setup_*.py`。
   - **修复**：统一封装为 `no_window_flags()`（Windows 返回 `CREATE_NO_WINDOW`，POSIX 返回 `0`）。

3. **Worker 硬编码 `PYOPENGL_PLATFORM='win32'`**
   - `mocap/exmr_backend.py:50` 与 `mocap/handflow_engine.py:31` 无条件设置 `PYOPENGL_PLATFORM='win32'`，导致 Linux 下 PyOpenGL / pyrender 上下文初始化崩溃。
   - **修复**：仅在 `os.name == 'nt'` 时设为 `'win32'`，POSIX 下默认使用无头友好的 `'egl'`（`os.environ.setdefault('PYOPENGL_PLATFORM', 'egl')`）。

4. **未保护的 `st.st_file_attributes` 访问与 `runtime*` 目录软链接误杀**
   - `tools/git_managed_install.py`、`tools/git_transaction.py`、`installer/engine.py` 直接读取 `os.stat_result.st_file_attributes`（Linux 下抛出 `AttributeError`）；
   - `tools/runtime_verification.py` 原先拒绝 `runtime*` 内任何软链接，而 Linux 下 `uv` 托管 Python（`bin/python -> python3.10`）及 PyTorch `nvidia-*` CUDA 动态库（如 `libcudnn.so.9`）广泛使用合法软链接。已全部兼容处理。

5. **角色重定向 UI 硬编码 `taskkill`**
   - `mocap/character_ui.py:353` 在取消 Blender 角色重定向子进程时未判断 `os.name == 'nt'` 即调用 `taskkill`，已补充 POSIX 进程终止分支。

6. **PEAR 实时模式 Windows 内核互斥量与 DirectShow 摄像头耦合**
   - `mocap/pear/camera_stream.py` 原先强制调用 `WinDLL('kernel32')` 创建命名 Mutex，`mocap/pear/worker.py` 仅支持 `CAP_MSMF`/`CAP_DSHOW`，`mocap/pear_ui.py` 使用 `ffmpeg -f dshow` 枚举设备。
   - **修复**：新增 POSIX `fcntl` 文件锁 `Mutex` 实现、`cv.CAP_V4L2` 摄像头采集后端，以及基于 `/sys/class/video4linux` 的 Linux V4L2 摄像头枚举。

7. **Linux 下 `opencv-python` (`cv2/qt/plugins` Qt5) 与 PySide6 (Qt6) 插件路径冲突及 XCB 动态库依赖**
   - Linux `opencv-python` wheel 在导入 `cv2` 时（`cv2/config-3.py`）会无条件将 `QT_QPA_PLATFORM_PLUGIN_PATH` 劫持到自带的 Qt5 `cv2/qt/plugins` 目录并注入 `QT_QPA_FONTDIR`，导致随后初始化的 PySide6 Qt6 `QApplication` 试图加载 Qt5 的 `libqxcb.so` 而直接触发 `SIGABRT`（exit 134）崩溃；同时 PySide6 的 `libqxcb.so` 依赖宿主机的 `libxcb-icccm4` 与 `libxcb-keysyms1`。
   - **修复**：在 `mocap/gui.py` 非 Windows 分支中显式将 `QT_QPA_PLATFORM_PLUGIN_PATH` 恢复至 `PySide6/Qt/plugins` 并清理 `cv2` 字体目录污染；同时在 `scripts/setup/install_linux.sh` 与 `./scripts/run/rgbmocap-cli.sh doctor` 中加入 `libxcb-icccm4`、`libxcb-keysyms1` 等 XCB 动态库的完整性检查；此外 `scripts/run/rgbmocap.sh` 使用 `setdefault` 保留外部传入的 `RGB_MOCAP_DATA` 数据隔离目录。

---

## 2. 环境要求、一键安装与模型权重配置

### 2.1 硬件、驱动与磁盘空间要求

- **操作系统**：Ubuntu 22.04 / 24.04 LTS、Debian 12 / 13 (`x86_64`，CPU 需支持 `SSE4.1` / `AVX` 以加速原生接触修正求解器)，或 Windows 11 **WSL2**。
- **GPU 与驱动**：NVIDIA GPU（支持 CUDA 12.8，建议 RTX 30 / 40 / 50 系列或数据中心 Ampere/Ada/Hopper GPU）：
  - **显存（VRAM）建议**：8 GiB 可在 `--resource-mode low_vram`（Low Memory 卸载模式）下运行短片段；推荐 **12–24 GiB+** 以启用默认高速路径（Automatic）。
  - **系统内存（RAM）建议**：至少 16 GiB，推荐 **32 GiB+**（Low Memory CPU 卸载及多模型切换会增加主机内存占用）。
  - **WSL2 特别说明**：WSL2 通过 `/dev/dxg` 半虚拟化暴露 GPU（无 `/dev/nvidia0` 节点属正常现象），CUDA 驱动库位于 `/usr/lib/wsl/lib/libcuda.so.1`。`scripts/run/rgbmocap.sh` 与 `scripts/run/rgbmocap-cli.sh` 已内置自动检测并将 `/usr/lib/wsl/lib` 安全注入 `LD_LIBRARY_PATH`，即使在非登录 Shell / 自动化脚本中也可直接使用 GPU。
- **磁盘空间规划**：
  - 基础运行时（6 个隔离环境 + Blender 4.5 LTS + 原生 C++ 求解器）：预留至少 **33 GiB** 可用空间；
  - 基础三模型权重（ExMR + FlowHMR + GVHMR 及其插件）：约 **29 GiB**；
  - 若额外安装可选的 MAMMA、PromptHMR、GEM-X 独立运行时与权重，总计约 **72.5 GiB**（不含项目视频与缓存）。

### 2.2 系统依赖与一键安装 (`./scripts/setup/install_linux.sh`)

在 Debian / Ubuntu 系统上，先确保基础编译、多媒体与图形库已就绪（`scripts/setup/install_linux.sh` 也会检查必要工具）：

```bash
sudo apt-get update
sudo apt-get install -y \
  build-essential cmake ninja-build patchelf git curl wget xz-utils ca-certificates \
  ffmpeg libgl1 libegl1 libglib2.0-0 libxkbcommon-x11-0 libxcb-cursor0 \
  libxcb-icccm4 libxcb-keysyms1 libsm6 libxext6 libxrender1 xvfb mesa-utils
```

在仓库根目录执行基础安装脚本：

```bash
chmod +x scripts/setup/install_linux.sh scripts/run/rgbmocap.sh scripts/run/rgbmocap-cli.sh
./scripts/setup/install_linux.sh
```

`./scripts/setup/install_linux.sh` 会自动完成以下工作（幂等、可重入，不会删除 `models/` 或 `projects/`）：
1. 安装/复用 `uv` 并拉取精确锁定的 CPython `3.10.22` 与 `3.12.10`；
2. 构建隔离的 `runtime` (`shared`)、`runtime_gui` (`gui`)、`runtime_flow` (`flow`)、`runtime_hand` (`hand`)、`runtime_htd` (`htd`) 与 `runtime_exmr` (`exmr`) 环境；
3. 下载并校验 25 个上游辅助资产（`installer/external-assets.json`）及 Blender 4.5 LTS Linux x64（`runtime_character/`）；
4. 使用 CMake 编译 C++17 接触修正模块 `_motion_correction*.so` 至 `third_party/KimodoMotionCorrection/bin/`；
5. 部署 MAMMA 相机重力对齐组件（`mocap/camera_alignment_support.py`），写入 `.setup/git-runtime-state.json` 与 `SETUP_RECEIPT.json`。

> **上游功能同步说明（合入 `origin/main`）**：
> - **PEAR 实时追踪已拆分**：上游已将 PEAR 移至独立的 `RGB MoCap Live` 项目（本仓库不再包含 `mocap/pear/`），仅保留供 MAMMA 使用的 `pear_geocalib` 与相机重力对齐支持；原有 `runtime_pear/` 目录不影响运行（如需清理可手动删除）。
> - **新增特性**：合入了 **RIFE 4.9** 帧插值、**ViDiHand2** 第一人称手部追踪（Linux 下可通过 `./scripts/setup/setup_vidihand2.sh --yes` 一键拉取并准备源码，复用 FlowHMR 运行时）、**UE5 Mannequin** 导出与 **Unreal Live Link / MetaHuman** 流式接口（其中 Unreal Live Link 发送端与 `Setup_UnrealStream.cmd` 为 Windows 专属工具）。

#### 可选扩展模型运行时安装

与 Windows 版一致，以下可选模型拥有独立依赖或需本地编译 CUDA 扩展，按需单独执行：

| 可选脚本 | 作用范围 | 额外前提条件 |
| --- | --- | --- |
| `./scripts/setup/setup_sam31.sh` | 为 ExMR / FlowHMR / GVHMR 启用可选 **SAM 3.1** 多人交互式检测跟踪（`runtime_sam31/`） | 已完成 `./scripts/setup/install_linux.sh`；支持原生 `bfloat16` 的 NVIDIA GPU |
| `./scripts/setup/setup_mose3.sh` | 安装 **MoSE3** 物体追踪源码（`third_party/MoSE3/`，非商用许可） | 复用 `runtime_exmr`，无需额外 Python 环境 |
| `./scripts/setup/setup_vidihand2.sh` | 拉取并准备 **ViDiHand2** 第一人称手部/手臂追踪源码（`.setup/vidihand2-source/`） | 需先完成 `./scripts/setup/install_linux.sh --algo flow`，复用 `runtime_flow` |
| `./scripts/setup/setup_gemx.sh` | 安装 **GEM-X** (SOMA Native77 骨架) 独立推理环境（`runtime_gemx/`） | 复用 `runtime_exmr` Python 3.12，无需本地 CUDA 编译器 |
| `./scripts/setup/setup_prompthmr.sh` | 安装 **PromptHMR** 多人交互重建环境（`runtime_prompthmr/`，Python 3.11），可选编译 DroidCalib/LieTorch 运动相机扩展 | `nvcc` (CUDA Toolkit 12.8)、GCC/G++，需审阅非商业研究许可 |
| `./scripts/setup/setup_mamma.sh` | 安装 **MAMMA** 多视角同步相机重建环境（`runtime_mamma/`，Python 3.11，本地编译 SAM 2 + `pytorch_sdf` CUDA 算子） | `nvcc` (CUDA Toolkit 12.8)、GCC/G++，需审阅官方许可协议 |
| `./scripts/setup/setup_sambody4d.sh` | 安装 **SAM-Body4D** 4D 网格重建隔离环境（`runtime_sambody4d/`，支持主界面 `AI Motion Model > SAM-Body4D` 自动桥接、`--to-project` 与 Gradio） | 需申请 Hugging Face Gated 权重（`facebook/sam3`、`facebook/sam-3d-body-dinov3`）；详见 [SAMBODY4D.md](models/SAMBODY4D.md) |
| `./scripts/setup/setup_gnm.sh` | 安装 **Google GNM Head** 面部追踪隔离环境（`runtime_gnm/`，精简 LiteRT + JAX，默认不含 TensorFlow/Mitsuba；支持主界面 `Track Face > Face Engine` 与 `gnm-head` CLI） | Apache 2.0 公开权重；建议预留约 11 GiB 系统内存；详见 [GNM_HEAD.md](models/GNM_HEAD.md) |

安装完成后，随时可通过诊断命令验证全部组件就绪状态：

```bash
./scripts/run/rgbmocap-cli.sh doctor
```

---

### 2.3 模型权重下载与受限许可模型（MPI-IS / Hugging Face）导入流程

RGB MoCap **不会随代码分发受版权或许可证保护的人体参数化模型**。此外，模型注册表（`mocap/models.py`）会对模型文件校验 `.receipt.json`（同时绑定文件字节大小、`mtime_ns` 时间戳与预期 SHA-256 哈希）。

> **重要提示**：请始终通过 `./scripts/run/rgbmocap-cli.sh models download`、`./scripts/run/rgbmocap-cli.sh models import` 或 GUI 内的 **Model Manager** 管理权重，**切勿直接手动 `cp`/`mv` 覆盖 `models/` 下的文件**，否则因缺少或失配 `.receipt.json` 会被判定为 `MISSING`。

#### 第一步：查看模型清单与自动下载公开权重

```bash
# 查看全部模型或指定管线（exmr / flow / gvhmr / sam31 / gemx / prompthmr / mamma）的状态
./scripts/run/rgbmocap-cli.sh models list --group exmr

# 自动下载指定管线的所有公开权重（自动生成 .receipt.json）
./scripts/run/rgbmocap-cli.sh models download --for exmr
./scripts/run/rgbmocap-cli.sh models download --for gvhmr
./scripts/run/rgbmocap-cli.sh models download --for flow
```

#### 第二步：手动申请并导入受限许可模型（MPI-IS & Hugging Face Gated）

对于需要注册账号并同意上游许可协议的模型，请在浏览器中完成官方下载后上传至服务器，再执行 `models import`：

1. **SMPL-X v1.1 Neutral (`smplx`，ExMR / GVHMR / PromptHMR 必需)**
   - 访问 [https://smpl-x.is.tue.mpg.de/](https://smpl-x.is.tue.mpg.de/) 注册并同意许可协议；
   - 在下载页选择 **"Download SMPL-X v1.1 (NPZ+PKL, 830 MB)"** 下载 `models_smplx_v1_1.zip`（注意：不要选 SMPL-X 2020 或 removed-head-bun 版本）；
   - 解压后找到 `models/smplx/SMPLX_NEUTRAL.npz`，执行导入：
     ```bash
     ./scripts/run/rgbmocap-cli.sh models import smplx /path/to/models/smplx/SMPLX_NEUTRAL.npz
     ```

2. **MANO v1.2 Right Hand (`mano_right`，ExMR / GVHMR HandFlow 必需)**
   - 访问 [https://mano.is.tue.mpg.de/](https://mano.is.tue.mpg.de/) 注册并下载 `mano_v1_2.zip`；
   - 解压后找到 `mano_v1_2/models/MANO_RIGHT.pkl`，执行导入：
     ```bash
     ./scripts/run/rgbmocap-cli.sh models import mano_right /path/to/mano_v1_2/models/MANO_RIGHT.pkl
     ```

3. **AMASS SMPL+H Neutral (`smplh`，FlowHMR 必需)**
   - 在 MANO 官网下载标注为 **"Extended SMPL+H model (used in AMASS project)"** 的 `smplh.tar.xz`（16 个形状主成分版本）；
   - 解压后选择 `smplh/neutral/model.npz`，执行导入：
     ```bash
     ./scripts/run/rgbmocap-cli.sh models import smplh /path/to/smplh/neutral/model.npz
     ```

4. **SMPL Neutral (`smpl`，仅 PromptHMR 必需)**
   - 访问 [https://smpl.is.tue.mpg.de/](https://smpl.is.tue.mpg.de/) 下载标准中性模型 `SMPL_NEUTRAL.pkl`，执行导入：
     ```bash
     ./scripts/run/rgbmocap-cli.sh models import smpl /path/to/SMPL_NEUTRAL.pkl
     ```

5. **Meta SAM 3D Body (`flow_sam`, `flow_sam_config`, `flow_mhr`，ExMR 与 FlowHMR 必需) 及 VGGT-Omega (`flow_vggt`，FlowHMR 运动相机必需)**
   - 在 Hugging Face 登录并申请访问 [facebook/sam-3d-body-dinov3](https://huggingface.co/facebook/sam-3d-body-dinov3)（固定提交 `11aaa346c7204874a1cbafe3d39a979080b2c55a`）与 [facebook/VGGT-Omega](https://huggingface.co/facebook/VGGT-Omega)；
   - 下载对应单文件后分别导入（导入器会严格校验 SHA-256 并原子写入 `.receipt.json`）：
     ```bash
     ./scripts/run/rgbmocap-cli.sh models import flow_sam        /path/to/model.ckpt
     ./scripts/run/rgbmocap-cli.sh models import flow_sam_config /path/to/model_config.yaml
     ./scripts/run/rgbmocap-cli.sh models import flow_mhr        /path/to/mhr_model.pt
     ./scripts/run/rgbmocap-cli.sh models import flow_vggt       /path/to/vggt_omega_1b_512.pt
     ```

导入完成后再次运行 `./scripts/run/rgbmocap-cli.sh models list --group exmr`，确认所有必需项均显示为 `READY`。

---

## 3. 启动方式：桌面 GUI、WSLg / Xvfb 冒烟测试与无头服务器 CLI

### 3.1 桌面 GUI 启动 (`./scripts/run/rgbmocap.sh`)

在具备图形界面的 Linux 桌面（X11 或 Wayland）下直接启动：

```bash
./scripts/run/rgbmocap.sh
```

`scripts/run/rgbmocap.sh` 的平台自动处理行为：
- 若用户显式设置了 `QT_QPA_PLATFORM`，原样保留；
- 若检测到 `DISPLAY`，默认使用 `QT_QPA_PLATFORM=xcb`（X11 / XWayland 对 OpenGL 4.3 `QOpenGLWidget` 兼容性最佳）；
- 若仅存在 `WAYLAND_DISPLAY`，使用 `QT_QPA_PLATFORM=wayland`；
- 若未检测到任何显示服务，会给出清晰的虚拟显示（`xvfb-run`）或无头 CLI（`./scripts/run/rgbmocap-cli.sh`）指引并安全退出，避免 Qt 直接触发 `SIGABRT`。

#### WSLg 与无头虚拟帧缓冲（Xvfb）GUI 冒烟测试

- **Windows 11 WSLg 桌面**：通常默认已挂载 `/mnt/wslg`；若非登录子 Shell 中未继承 `DISPLAY`，可显式指定：
  ```bash
  DISPLAY=:0 ./scripts/run/rgbmocap.sh
  ```
- **无显示器服务器上的 Xvfb 完整界面与 OpenGL 4.3 冒烟截图**（使用 Mesa `llvmpipe` 软件光栅化运行 GL 4.3 Compute Shader）：
  ```bash
  xvfb-run -a -s "-screen 0 1600x900x24" ./scripts/run/rgbmocap.sh \
    --smoke-screenshot /tmp/rgbmocap_gui_smoke.png \
    --smoke-report /tmp/rgbmocap_startup_report.json
  ```
- **纯 Offscreen 快速启动自检**（自动降级跳过 3D OpenGL 视口渲染）：
  ```bash
  QT_QPA_PLATFORM=offscreen ./scripts/run/rgbmocap.sh --smoke-screenshot /tmp/rgbmocap_offscreen.png
  ```

#### MacBook 原生屏幕共享与浏览器免客户端远程桌面 (`./scripts/web/rgbmocap-vnc.sh`)

针对使用 **MacBook** 远程连接 Linux / WSL2 GPU 服务器的场景，仓库内置了专为 macOS **屏幕共享（`Screen Sharing.app` / Finder `⌘ + K`）** 与 **noVNC 浏览器直连** 双重调优的远程桌面管理脚本 `./scripts/web/rgbmocap-vnc.sh`：
- **macOS `Screen Sharing.app` 100% 协议兼容**：显式启用经典 **`VncAuth`（24-bit `rgb888` 真彩色、`-UseBlacklist=0`、`-AcceptSetDesktopSize=0`、`-AlwaysShared -DisconnectClients=0`、`1920x1080`）**——既避免了 `TLSVnc`/`VeNCrypt` 与 `ExtendedDesktopSize` 兼容问题，也彻底消除了 macOS 屏幕共享采用“双连接先探测（`RFB 003.003` probe）再认证”机制触发 TigerVNC 默认 `BlacklistThreshold=5` 返回 `sec_type=0 (Too many security failures)` 从而报错 **“远程电脑上的软件似乎与此‘屏幕共享’版本不兼容”** 的问题；
- **内置 `noVNC` 浏览器零配置直连（`:6080`）**：当系统安装有 `novnc` 与 `websockify` 时自动同步暴露 `http://<IP>:6080/vnc.html?autoconnect=true&resize=scale`，无需任何客户端即可在 Safari / Chrome 中直接进入桌面；
- 自动配置 Openbox 窗口管理器、双向剪贴板同步（`vncconfig` + `autocutsel`）、中日韩字体支持（`fonts-noto-cjk` / `fonts-wqy-microhei`）及 **OpenGL >= 4.3 Core Profile**（WSL2 下自动启用 `GALLIUM_DRIVER=d3d12` 调用 NVIDIA GPU 硬件加速 OpenGL 4.6 Core，原生无头服务器回退至 Mesa `llvmpipe` OpenGL 4.5 Core）。

```bash
# 安装所需轻量桌面、VNC 与可选 noVNC 网页组件（首次执行一次）
sudo apt-get install -y tigervnc-standalone-server tigervnc-common tigervnc-tools \
  openbox x11-xserver-utils x11-utils fonts-noto-cjk fonts-wqy-microhei autocutsel xterm \
  novnc websockify

# 启动或管理远程桌面（默认 :1 -> RFB TCP 5901 + noVNC HTTP 6080，默认仅绑定 127.0.0.1；首次自动生成随机 8 位 VNC 密码）
./scripts/web/rgbmocap-vnc.sh start          # 默认绑定 127.0.0.1（推荐配合 SSH 端口转发）；局域网/Tailscale 直连请加 --listen-all
./scripts/web/rgbmocap-vnc.sh status         # 查看运行状态、OpenGL 4.3+ 渲染器与双通道连接地址
./scripts/web/rgbmocap-vnc.sh restart        # 重启 VNC 与 noVNC 会话
./scripts/web/rgbmocap-vnc.sh stop           # 停止 VNC 与 noVNC 会话
VNC_PASSWORD='your8chr' ./scripts/web/rgbmocap-vnc.sh passwd   # 修改 8 位 VNC 专用密码（保存在 ~/.vnc/passwd, 权限 600）

# 网络绑定显式覆盖：
./scripts/web/rgbmocap-vnc.sh restart --localhost    # 仅允许 SSH 隧道本地转发 (127.0.0.1:5901 / 6080，默认)
./scripts/web/rgbmocap-vnc.sh restart --listen-all   # 允许 Tailscale / 局域网直连 (0.0.0.0:5901 / 6080，受 VncAuth 密码保护)
```

在 **MacBook** 上连接（支持两种方式）：
1. **SSH 端口转发隧道（默认推荐）**：终端运行 `ssh -L 5901:127.0.0.1:5901 -L 6080:127.0.0.1:6080 user@<server-ip>`，随后按 **`⌘ + K`** 输入 `vnc://127.0.0.1:5901`（或浏览器访问 `http://127.0.0.1:6080/vnc.html`），输入首次启动打印的随机密码或通过 `passwd` 设置的 VNC 专用密码（注意**不是** Linux 系统的 SSH 登录密码）；
2. **macOS 原生屏幕共享直连（需 `--listen-all`）**：点击桌面（Finder）按 **`⌘ + K`**，输入 `vnc://<Tailscale或局域网IP>:5901`；弹出密码框时输入 VNC 专用密码（若弹窗含用户名栏可留空或任意填写）；
3. **Safari / Chrome 浏览器一键直连（noVNC，需 `--listen-all`）**：直接打开 `http://<Tailscale或局域网IP>:6080/vnc.html?autoconnect=true&resize=scale`，输入 VNC 专用密码即可进入完整的 RGB MoCap 1080p 硬件加速桌面；
4. 若在远程桌面内关闭了主程序窗口，桌面不会断开——在空白桌面处**右键单击**即可通过菜单重新打开 **Launch RGB MoCap**、终端或 `doctor` 体检。

#### 单应用 Web Kiosk & 统一单端口门户：KasmVNC 主力 + Selkies 可选 (`./scripts/web/rgbmocap-web.sh`)

若你希望直接在浏览器里获得接近原生客户端的**单应用无边框体验**（窗口随浏览器动态缩放、内置上传/下载桥接），可以使用 `./scripts/web/rgbmocap-web.sh` 作为 `./scripts/web/rgbmocap-vnc.sh` 的互补方案。它对上游 UI **零重写**（不修改任何 `mocap/*.py`），通过 Openbox 规则让 `RGB MoCap*` 主窗口自动 `decor=no` / `maximized=yes` 并使弹出对话框保持有边框居中显示（`decor=yes`），同时默认启用自签名 **HTTPS** 与 `0600` 权限凭据（`~/.rgbmocap-web/password` 与 `kasmpasswd`，默认用户名 `rgbmocap`）。

| 特性 | `./scripts/web/rgbmocap-vnc.sh`（TigerVNC + noVNC） | `./scripts/web/rgbmocap-web.sh`（默认 KasmVNC） | `./scripts/web/rgbmocap-web.sh --backend selkies` |
| :--- | :--- | :--- | :--- |
| 默认显示号 / 端口 | `:1` / RFB `5901` + noVNC `6080` | `:2` / Web `6901` + File Bridge `6902`（`--single-port`: `6900`） | `:3` / Web `8080` + File Bridge `8081`（`--single-port`: `8079`） |
| 主要客户端 | macOS 屏幕共享（`⌘ + K`）与 noVNC | 浏览器直连（`--single-port` Cookie 登录兼容 Safari / Chromium / Firefox） | 浏览器直连（现代 `selkies` WebSockets / `--webrtc`；兼容旧版 `selkies-gstreamer`） |
| 动态分辨率缩放 | 关闭（兼容 macOS 探测） | 开启，随浏览器窗口自适应缩放 | 开启，随浏览器窗口自适应缩放 |
| 窗口模式 | 完整桌面 | Openbox 无边框单应用 Kiosk（对话框居中） | Openbox 无边框单应用 Kiosk（对话框居中） |
| 内置文件收发桥 | 无 | 纯标准库 File Bridge（`/_files/` 抽屉或独立端口） | 纯标准库 File Bridge（`/_files/` 抽屉或独立端口） |
| 隔离音频 | 无 | 可选 PulseAudio 空汇流排 `rgbmocap_out` | 可选 PulseAudio 空汇流排 `rgbmocap_out` |
| 默认传输安全 | `VncAuth`（默认绑定 `127.0.0.1`） | 默认自签名 HTTPS + `0600` 密码（`127.0.0.1`） | 现代 `selkies` 支持 HTTPS；旧版 `selkies-gstreamer` 仅流端口为 HTTP（文件桥仍为 HTTPS） |

> **Safari 与统一单端口门户（`--single-port`）**：直连 KasmVNC 端口（`6901`）时 Safari 处理 HTTP Basic Auth 容易出现兼容问题。加上 **`--single-port`** 后，纯标准库反向代理 `tools/web_portal_proxy.py` 会统一接管单端口（默认 KasmVNC `6900` / Selkies `8079`）：
> - **`/_portal/login`**：深色表单/JSON 登录页（公开），校验成功后下发 HMAC-SHA256 签名的 `HttpOnly` 会话 Cookie（`rgbmocap_portal_session`，默认 TTL `86400s`），由代理向后端注入 Basic Auth，**彻底解决 Safari 对 KasmVNC Basic Auth 的兼容问题**；
> - **`/_portal/`**：单端口 Web Studio 主壳，全屏内嵌 `/` 桌面流（支持 HTTP/1.1 与 RFC 6455 WebSocket 透明代理），右侧内置可折叠 **File Bridge** 抽屉（`/_files/`，代理自动透传 `X-Forwarded-Prefix: /_files`）；
> - **`/_portal/logout`**（authenticated `POST` 撤销会话并清 Cookie）与 **`/_portal/healthz`**（公开健康检查）。
> - `tools/web_kiosk_config.py portal-cmd` 负责校验并构建代理启动参数。

**一键安装依赖（`install-deps`）**：

```bash
# 预览安装计划（不修改系统）
./scripts/web/rgbmocap-web.sh install-deps --backend kasmvnc --dry-run

# 一键安装 KasmVNC / Selkies / both 及 Openbox 等基础依赖
./scripts/web/rgbmocap-web.sh install-deps --backend kasmvnc --kasmvnc-version 1.5.2 --yes
./scripts/web/rgbmocap-web.sh install-deps --backend both --yes
```

若需手动安装，也可执行：

```bash
sudo apt-get update && sudo apt-get install -y \
  openbox x11-xserver-utils x11-utils fonts-noto-cjk fonts-wqy-microhei xterm openssl \
  pulseaudio pulseaudio-utils
# KasmVNC .deb: https://github.com/kasmtech/KasmVNC/releases
# 可选 Selkies: pip install selkies
```

**常用命令**：

```bash
# 检查主机工具、后端、GPU 渲染配置、磁盘余量与安装建议
./scripts/web/rgbmocap-web.sh doctor

# 启动单端口统一 Web Studio（推荐，只需转发一个端口 6900）
./scripts/web/rgbmocap-web.sh start --single-port
./scripts/web/rgbmocap-web.sh start --single-port --portal-port 6900 --listen-all

# 传统双端口模式与常用选项
./scripts/web/rgbmocap-web.sh start                   # 默认 KasmVNC (:2, 6901 + 文件桥 6902)
./scripts/web/rgbmocap-web.sh start --http            # 关闭 TLS，改用明文 HTTP
./scripts/web/rgbmocap-web.sh start --hw3d            # 仅限已确认 AMD/Intel DRI3 的主机开启 KasmVNC 硬件 3D
./scripts/web/rgbmocap-web.sh start --no-files        # 禁用内置文件收发桥
./scripts/web/rgbmocap-web.sh start --no-audio        # 禁用隔离 PulseAudio null sink (rgbmocap_out)
./scripts/web/rgbmocap-web.sh start --foreground      # 前台运行（供 Docker / systemd 托管）
./scripts/web/rgbmocap-web.sh start --dry-run         # 仅校验配置并打印计划命令与地址，不落盘不启动

# 启用 File Bridge 可选云端同步钩子（POST /api/archive-sync）
./scripts/web/rgbmocap-web.sh start --single-port \
  --sync-drive-root /content/drive/MyDrive/RGBMocap \
  --rclone-remote gdrive:RGBMocapExports

# 切换可选 Selkies 后端（:3，默认单端口 8079 / 双端口 8080 + 8081；可加 --webrtc）
./scripts/web/rgbmocap-web.sh start --backend selkies --single-port
./scripts/web/rgbmocap-web.sh start --backend selkies --webrtc

# 会话管理与密码更新（支持 WEB_PASSWORD 环境变量或终端交互输入）
./scripts/web/rgbmocap-web.sh status
./scripts/web/rgbmocap-web.sh restart
./scripts/web/rgbmocap-web.sh stop
./scripts/web/rgbmocap-web.sh passwd
```

**本地 SSH 隧道访问示例**（保持默认 `--localhost` 绑定）：

```bash
# 单端口模式（推荐，访问 https://127.0.0.1:6900/_portal/）
ssh -L 6900:127.0.0.1:6900 user@<server-ip>

# 传统双端口模式（KasmVNC 6901 + 文件桥 6902）
ssh -L 6901:127.0.0.1:6901 -L 6902:127.0.0.1:6902 user@<server-ip>
```

**升级版文件收发桥 (`tools/web_file_bridge.py`)**：
以 `RGB_MOCAP_DATA`（默认仓库根目录）为数据根，开放 `uploads/`（上传/列表/下载/删除）、`exports/`（列表/下载/删除）与严格**只读**的 `projects/`（列表/下载/打包，上传与删除返回 `403`）。新增能力与 CLI 参数：
- **反代前缀兼容**：`--base-path`（默认 `""`）并自动校验 `X-Forwarded-Prefix` 头（如 `/_files`）；
- **复制服务器路径**：`GET /api/list` 每条记录新增 `abs_path` 字段，UI 每行提供 **Copy Path** 按钮（含 HTTP 环境剪贴板降级）；
- **目录流式打包下载**：`GET`/`HEAD /api/archive?scope=<uploads|exports|projects>&path=<rel>&format=zip|tar`（PAX `.tar` 直接流式输出，`.zip` 使用 16 MiB `SpooledTemporaryFile`，上限 `10000` 个文件，跳过软链与 `.partial.*`；只读 `projects/` 亦允许打包下载）；
- **可选云端同步钩子**：通过 `--sync-drive-root`（环境变量 `WEB_SYNC_DRIVE_ROOT`）与 `--rclone-remote`（环境变量 `WEB_RCLONE_REMOTE`）按需启用；`POST /api/archive-sync` 接收 `{"scope":"exports"|"projects","path":"<rel>","target":"drive"|"rclone"}`（未配置返回 `501`，已配置异步启动后台进程并返回 `202` 与 `job_id`，无 `shell=True`）；`GET /api/jobs` 返回 `{"targets":[...],"jobs":[...]}`；
- **只读批处理队列面板**：`--queue-state-file`（默认 `<data-root>/cache/watch_queue_state.json`），`GET /api/queue` 只读返回队列摘要与任务状态（缺失或损坏时安全返回 `{"available":false,"jobs":[]}`）。

#### 云端 GPU 容器部署 (`Dockerfile` & `docker-compose.yml`)

仓库根目录提供基于 `nvidia/cuda:12.8.0-runtime-ubuntu24.04` 的开箱镜像定义，默认启动单端口 Web Studio（`CMD ["./scripts/web/rgbmocap-web.sh", "start", "--single-port", "--listen-all", "--foreground"]`）：

```bash
# 构建并启动（docker-compose.yml 默认 shm_size: 8gb、端口 6900:6900、挂载 ./data:/data、NVIDIA GPU 全量直通）
WEB_PASSWORD='your-strong-password' docker compose up -d --build

# 可选构建参数预装指定算法运行时（默认 PREINSTALL_RUNTIME=0，镜像轻量）
docker build \
  --build-arg INSTALL_ALGO=flow \
  --build-arg PREINSTALL_RUNTIME=1 \
  --build-arg WITH_BLENDER=0 \
  --build-arg KASMVNC_VERSION=1.5.2 \
  -t rgbmocap4linux:flow .
```

镜像同时暴露 `6900 6901 6902`，并默认设置 `RGB_MOCAP_DATA=/data`。容器内运行时若需持久化权重与项目，请将宿主机目录挂载到 `/data`。

---

#### 监视目录无人值守批量队列 (`./scripts/run/rgbmocap-watch.sh`)

针对“把一批视频丢进 `uploads/inbox/` 就自动跑完动捕、导出并通知”的场景，新增纯标准库守护进程 `tools/watch_queue.py` 与管理脚本 `./scripts/run/rgbmocap-watch.sh`（PID/日志默认位于 `${WATCH_DIR:-$HOME/.rgbmocap-web/watch}`）：

```bash
# 后台启动监视队列（默认监视 <data-root>/uploads/inbox -> <data-root>/exports/batch）
./scripts/run/rgbmocap-watch.sh start --model flowhmr --correct-contacts --export-bvh

# 附带 Webhook 通知与空闲钩子（无 shell=True）
WATCH_WEBHOOK_URL="https://open.feishu.cn/open-apis/bot/v2/hook/..." \
WATCH_WEBHOOK_FORMAT=feishu \
./scripts/run/rgbmocap-watch.sh start \
  --model flowhmr --correct-contacts \
  --webhook-format feishu \
  --on-idle-cmd "python3 tools/colab_sync.py sync-output /data/exports/batch --drive-root /content/drive/MyDrive/RGBMocap"

# 单次处理、状态查看、日志与停止
./scripts/run/rgbmocap-watch.sh once --settle-seconds 0 --model gvhmr --dry-run
./scripts/run/rgbmocap-watch.sh status
./scripts/run/rgbmocap-watch.sh logs 100
./scripts/run/rgbmocap-watch.sh stop
```

核心特性与参数：
- 支持视频扩展名 `.mp4` / `.mov` / `.mkv` / `.avi` / `.webm` / `.m4v`；自动忽略隐藏文件、`.partial.*` 与仍在写入中的文件（`--settle-seconds`，默认 `2.0`）；
- 基于 `(rel_path, size, mtime_ns)` 与可选 `--hash-dedup`（SHA-256）去重续跑，启动时将上次中断的 `running` 状态自动恢复为 `pending`（传 `--reprocess` 强制重跑）；
- **自动 CUDA OOM 降级重试**：检测到 `CUDA out of memory` / `OutOfMemoryError` / `CUBLAS_STATUS_ALLOC_FAILED` / `cuDNN error` 且初始模式非 `low_vram`/`low_memory` 时，自动以 `--resource-mode low_vram` 重试一次并记录 `retried_low_vram: true`；
- **Webhook 通知**：`--webhook-url`（或 `WATCH_WEBHOOK_URL`）配合 `--webhook-format generic|discord|slack|feishu`（或 `WATCH_WEBHOOK_FORMAT`），在 `job_completed`、`job_failed`、`batch_idle` 时发送 JSON POST（失败仅告警不中断队列）；
- 支持 `--moving-camera`、`--correction-preset {weak,normal,strong}`、`--export-fbx`/`--no-export-fbx`（默认开）、`--export-bvh`、`--export-blend`、`--runner-cmd`（自定义模板支持 `{video}`/`{out_dir}`/`{stem}`/`{fbx}`/`{bvh}`/`{blend}`/`{resource_mode}`/`{model}`）、`--poll-interval`（默认 `5.0`）、`--idle-exit-seconds`、`--job-timeout` 与 `--on-idle-cmd`（完成至少 1 个任务且队列转为空闲时执行）；
- 队列状态原子写入 `<data-root>/cache/watch_queue_state.json`，可直接在 File Bridge UI 中通过 `GET /api/queue` 只读查看。

---

### 3.2 统一无头服务器 CLI 完整指南 (`./scripts/run/rgbmocap-cli.sh`)

`./scripts/run/rgbmocap-cli.sh` 无需任何 X11 / Wayland / OpenGL 显示服务器即可在纯 SSH 终端、Docker 容器或 Slurm/云端 GPU 节点上完成环境诊断、模型管理与端到端 3D 动作捕捉导出。底层通过隔离模式（`-I -X utf8`）启动 `tools/linux_cli.py`，并**直接透传全部上游 `cli_boot.py` 子命令**（`check`、`reconstruct`、`correct`、`contacts`、`face`、`character`、`export`、`project`、`prepare-preview`、`preview`、`reference-fbx`、`stream`、`batch`、`open`，亦可用显式 `./scripts/run/rgbmocap-cli.sh upstream <args...>`，详见 [docs/CLI.md](CLI.md)）。

此外，`./scripts/run/rgbmocap-cli.sh run` 新增以下直达参数（当指定 `gemx`、`soma_x`、`vggt_commercial` 或进阶接触选项时会自动路由至上游 `cli_boot.py`）：
- `--model` 现支持 `exmr` / `gvhmr` / `flow` (`flowhmr`) / `gemx` / `prompthmr` (`phmr`) / `sambody4d`；
- `--body-model {smplh,soma_x}`、`--camera-model {vggt_omega,vggt_commercial}`、`--no-hamer`（FlowHMR）、`--gemx-smoothing {off,weak,normal,strong}`（GEM-X）；
- `--body-contact`、`--hand-floor-guard`、`--knee-pin`、`--stay-in-place`、`--finger-smoothing`（配合 `--correct-contacts` / `--correction-preset` / `--hand-lock`）；
- `--people` / `--no-interaction`（PromptHMR 多人控制）；
- `sambody4d` 新增 **`--to-project <DIR>`** 与 `--overwrite`（配合 `--from-dir` 或 `--video --export-smpl` 将 SAM-Body4D `SMPL22` 结果桥接为标准 RGB MoCap 工程，并支持在主界面 `AI Motion Model > SAM-Body4D` 中直接运行与自动桥接，详见 [SAMBODY4D.md](models/SAMBODY4D.md)）；
- 新增 **`gnm-head`** 子命令（Google GNM Head Apache 2.0 面部追踪，支持 `--status`、`--video`、`--project`、`--to-project`、`--mode fast|fit`、`--landmark-preset edge_xxs|vit_large`、`--accelerator cpu|gpu`、`--export-livelink-csv`、`--export-openxr-json` 与 `--export-blend`，并支持主界面 `Track Face > Face Engine` 切换，详见 [GNM_HEAD.md](models/GNM_HEAD.md)）。

#### (1) 环境与硬件全面体检 (`doctor`)

```bash
# 人类可读终端报告
./scripts/run/rgbmocap-cli.sh doctor

# 机器可读 JSON 输出（适合 CI / 自动化运维脚本）
./scripts/run/rgbmocap-cli.sh doctor --json
```

检查项涵盖：OS / WSL2 / `/usr/lib/wsl/lib` 状态、`torch.cuda` 显卡型号、可用显存与矩阵乘实测、`ffmpeg`/`ffprobe`、无头 `blender --version`、`_motion_correction` C++ 求解器版本、`Qt6 xcb` 共享库与 `dlopen` 检查、`shared`/`gui`/`flow`/`hand`/`htd`/`exmr` 全部 6 个隔离 Profile 的子进程 `activate()` 校验、`.setup/git-runtime-state.json` 与 `SETUP_RECEIPT.json` 哈希一致性、各模型权重就绪统计，以及新增的：
- **GPU 渲染与 `--hw3d` 建议诊断**（`remote_gui.gpu_rendering`，复用 `tools/web_kiosk_config.py diagnose-gpu`，识别 `wsl2_d3d12` / `amd_intel_dri3` / `nvidia_desktop_dri` / `nvidia_headless_datacenter` / `cpu_llvmpipe` 并给出 `WEB_GL_DRIVER` 与是否启用 `--hw3d` 建议）；
- **磁盘余量检查**（`disk`，同时探测仓库根目录与 `RGB_MOCAP_DATA`，低于 `20 GiB` 时输出 `[WARN]`）。

#### (2) 模型权重管理 (`models`)

```bash
# 列出全部模型或按组筛选（支持 --json）
./scripts/run/rgbmocap-cli.sh models list
./scripts/run/rgbmocap-cli.sh models list --group gvhmr

# 下载指定模型 key，或按管线批量下载全部公开权重
./scripts/run/rgbmocap-cli.sh models download yolo exmr exmr_config
./scripts/run/rgbmocap-cli.sh models download --for exmr

# 校验并原子导入手动下载的受限模型文件（自动生成 .receipt.json）
./scripts/run/rgbmocap-cli.sh models import smplx /data/downloads/SMPLX_NEUTRAL.npz
```

#### (3) 端到端无头 3D 动作捕捉与导出 (`run`)

**常用示例 1：使用默认推荐模型 ExMR（含手指追踪 + 物理地面接触修正 + 导出 FBX 与 BVH）**

```bash
./scripts/run/rgbmocap-cli.sh run \
  --video /data/videos/dance.mp4 \
  --model exmr \
  --start 0.0 --end 8.0 \
  --correct-contacts \
  --export-fbx /data/outputs/dance_exmr.fbx \
  --export-bvh /data/outputs/dance_exmr.bvh \
  --bvh-preset blender
```

**常用示例 2：运动相机视频 + FlowHMR 高精度重建 + 低显存模式 + 导出便携式 Blender 4.5 工程包与 3ds Max Biped BVH**

```bash
./scripts/run/rgbmocap-cli.sh run \
  --video /data/videos/handheld_shot.mp4 \
  --model flow \
  --moving-camera \
  --resource-mode low_vram \
  --correct-contacts \
  --project /data/projects/handheld_work \
  --export-blend /data/outputs/handheld_bundle/scene.blend \
  --export-bvh /data/outputs/handheld_biped.bvh \
  --bvh-preset max_biped
```

> **关于 `--export-blend` 的目录说明**：RGB MoCap 的便携式 Blender 导出会创建一个包含 `.blend`、同步参考视频 `video.mp4`、`camera_report.json` 与 `README.txt` 的自包含目录包（`mocap.blend_support.Bundle`）。若父目录尚未存在（如上例 `/data/outputs/handheld_bundle/scene.blend`），将直接创建该目录并输出至指定路径；若父目录已存在（例如传入 `/tmp/scene.blend`），则会自动在其下创建无冲突子目录 `/tmp/scene/scene.blend` 并在终端打印最终路径。移动工程时请保持整个文件夹内的视频与 `.blend` 在一起。

**常用示例 3：使用 GVHMR（可选开启 HTD 时序优化、FootMR 脚踝优化与 HandFlow 手指重建）**

```bash
./scripts/run/rgbmocap-cli.sh run \
  --video /data/videos/backflip.mp4 \
  --model gvhmr \
  --htd-refine --footmr --handflow \
  --correct-contacts \
  --resource-mode throughput \
  --export-fbx /data/outputs/backflip_gvhmr.fbx
```

#### `run` 核心参数速查表

| 参数 | 可选值 / 说明 |
| --- | --- |
| `--video <path>` | **必填**，输入视频文件路径（内部自动抽取 30 fps 分析工作片段，不修改原视频） |
| `--model` | `exmr`（默认，速度快、含手指）、`flow` / `flowhmr`（SMPL-H 或实验性 `soma_x`）、`gvhmr`（对空翻等非常规姿态稳健）、`gemx`（原生 SOMA77）、`prompthmr` / `phmr`（多人联合重建）、`sambody4d`（4D 人体网格重建） |
| `--body-model` / `--camera-model` | （FlowHMR）`--body-model {smplh,soma_x}`；`--camera-model {vggt_omega,vggt_commercial}`；另支持 `--no-hamer` |
| `--gemx-smoothing` | （GEM-X）可选时序平滑预设：`off`（默认）/ `weak` / `normal` / `strong` |
| `--start` / `--end` | 视频裁剪起止秒数（默认 `0.0` 至视频末尾，片段需至少包含 4 帧） |
| `--project <dir>` | 指定项目工作区目录（省略则保存在 `projects/<视频名>_<hash>_project/`；生成的项目可直接用 `./scripts/run/rgbmocap.sh --project <dir>` 在桌面 GUI 中打开复查） |
| `--moving-camera` | 启用运动相机估计（ExMR 启用 SimpleVO；FlowHMR 启用 VGGT-Omega / VGGT-Commercial；PromptHMR 启用 DroidCalib / Metric3D） |
| `--resource-mode` | `auto`（默认，按剩余显存自动路由并保留安全余量）、`low_vram` / `low_memory`（启用 CPU 权重加载/分块卸载）、`throughput`（解除 PyTorch 显存分配上限，保留实际 OOM 自动回退） |
| `--correct-contacts` | 启用基于原生 C++ `_motion_correction` 求解器的足底/手掌物理防滑接触修正（可配合 `--correction-preset {weak,normal,strong}`、`--correction-mode {flat,multi_level}`、`--hand-lock`、`--body-contact`、`--hand-floor-guard`、`--knee-pin`、`--stay-in-place`、`--finger-smoothing`、`--floor <Y>`） |
| `--export-fbx <out.fbx>` | 导出 Humanoid52 标准骨骼动画 FBX |
| `--export-bvh <out.bvh>` | 导出米制 Y-up BVH 骨骼动画，配合 `--bvh-preset {blender,max_biped,generic,biped}` 切换解剖学命名或 3ds Max Character Studio Biped 命名 |
| `--export-blend <out.blend>` | 调用无头 Blender 4.5 LTS 构建便携式相机对齐动画工程包 |
| `--force` | 忽略已有阶段缓存，强制重新计算全部推理与导出阶段 |

---

## 4. Google Colab 单包缓存扩展 (`scripts/cloud/colab_deploy.sh` & `tools/colab_sync.py`)

`scripts/cloud/colab_deploy.sh` 与 `tools/colab_sync.py` 坚持 Google Drive **零散装小文件**原则（运行时存为 `cache/rt_<module>_<hash8>.tar.zst`，权重存为 `weights/weights_<pack>.tar`），现已扩展覆盖全部上游及社区可选算法：

- **新增算法名**：`flow_soma`（别名 `soma_x`）、`mose3`、`gemx`、`prompthmr`（别名 `phmr`）、`mamma`、`vidihand2`、`gnm`（别名 `gnm_head`）（与原有 `flow` / `flowhmr`、`exmr`、`gvhmr`、`gvhmr-core`、`sam31`、`sambody4d`、`shared`、`base`、`gui`、`all` 并列）；
- **新增权重包开关 `--with-vggt-commercial`**：可为 `flow` 或 `flow_soma` 额外打包/同步 `vggt_commercial` 权重包（`flow_vggt_commercial`）；
- **ViDiHand2 Linux 安装脚本**：`./scripts/setup/setup_vidihand2.sh [--yes|--accept-licenses]` 自动拉取固定版本的 ViDiHand2 源码至 `.setup/vidihand2-source/` 并复用 `runtime_flow`，可单独执行或由 `scripts/cloud/colab_deploy.sh --algo vidihand2` 触发；
- `--dry-run` 严格只打印 `plan` 而不创建任何数据目录。

```bash
# 仅预览 FlowHMR SOMA-X + VGGT-Commercial 同步计划（不落盘）
bash scripts/cloud/colab_deploy.sh --algo flow_soma --with-vggt-commercial --drive-root /content/drive/MyDrive/RGBMocap --dry-run

# 一键部署多算法组合（支持逗号分隔或重复 --algo）
bash scripts/cloud/colab_deploy.sh --algo exmr,sam31,mose3 --drive-root /content/drive/MyDrive/RGBMocap
```

---

## 5. Linux 持续集成 (`.github/workflows/linux-ci.yml`)

仓库配置了面向 `linux-port`、`feature/**`、`fix/**` 与 PR 的 **Linux CI** 工作流（`.github/workflows/linux-ci.yml`），包含两个并行 Job：

1. **`shell-and-docs`**：
   - 对 `scripts/` 下全部 `*.sh` 执行 `bash -n` 语法检查与 `shellcheck -S error`；
   - 校验关键脚本、文档、容器文件与工作流的 **LF** 换行符（无 `\r`）；
   - 校验 `.agents/skills/rgbmocap-ops/SKILL.md` 的 YAML frontmatter（`name` / `description`）以及 `README.md` 全部本地相对链接可达；
   - 校验 `scripts/cloud/colab_deploy.sh --dry-run`（`flow`、`flow_soma`、`mose3`、`gemx`、`sambody4d`、`gnm`）不会意外创建数据目录。
2. **`python-tests`**（Python 3.10）：
   - 运行全部 Linux 移植测试模块：`test_linux_port_fixes.py`、`test_web_kiosk.py`、`test_web_portal_and_gpu_diag.py`、`test_file_bridge_and_watch.py`、`test_colab_sync_and_cli.py`、`test_sambody4d.py`、`test_sambody4d_to_project.py`、`test_sambody4d_gui.py`、`test_gnm_head.py`；
   - 运行上游 CPU 安全回归套件（`pytest -q --ignore=tests/test_first_person.py`）；
   - 校验 `mocap.cache_compat` 可导入，且 `tools.colab_sync.WEIGHT_PACK_KEYS` 中的所有模型键均能在 `mocap.models.BY_KEY` 中解析。
