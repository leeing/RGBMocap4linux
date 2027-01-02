# Git 分支管理与上游同步维护指南

本文档定义 `RGBMocap4linux`（长期维护 Fork 仓库）的 Git 分支模型、日常开发规范、上游同步流程、冲突处理、回归测试与异常恢复方法。

## 1. 仓库与分支架构

### Remote 配置

| Remote | 地址 | 角色 |
| --- | --- | --- |
| `origin` | `https://github.com/leeing/RGBMocap4linux.git` | 个人长期维护 Fork 仓库（默认推送目标） |
| `upstream` | `https://github.com/toyxyz/toyxyz_RGBMocap.git` | 原作者上游仓库（只读拉取，**禁止未经授权推送或提 PR**） |

### 分支角色

| 分支 | 定位 | 规则 |
| --- | --- | --- |
| `main` | `upstream/main` 的纯净镜像 | **禁止任何自主开发**；仅通过 Fast-forward only 同步上游 |
| `linux-port` | GitHub 默认分支 & 长期主维护分支 | 承载全部 Linux 适配、功能扩展、文档与脚本；通过 **Merge** 吸收 `main` 更新，**禁止 Rebase 和 Force Push** |
| `feature/*` | 复杂独立功能分支 | 从 `linux-port` 切出，完成验证后合并回 `linux-port` |
| `fix/*` | 独立缺陷修复分支 | 从 `linux-port` 切出，验证通过后合并回 `linux-port` |

### 仓库级 Git 安全配置

仅保存在当前仓库 `.git/config`（不改动全局配置）：

```bash
git config --local pull.ff only
git config --local rerere.enabled true
```

- `pull.ff=only`：防止意外产生非预期合并提交；
- `rerere.enabled=true`：自动记忆已解决的冲突模式，后续合并上游时可复用相同冲突解法。

---

## 2. 日常开发流程

1. **开发前先检查分支与工作区**：
   ```bash
   git status -sb
   git branch -vv
   ```
   确认当前在 `linux-port`（或其衍生的 `feature/*` / `fix/*` 分支），**绝不在 `main` 上做任何修改**。

2. **选择合适分支**：
   - 简单修改（文档、小脚本、局部兼容修复）：可直接在 `linux-port` 上提交；
   - 复杂功能或风险较高的重构：切独立分支开发：
     ```bash
     git checkout -b feature/<topic> linux-port
     # 或
     git checkout -b fix/<issue> linux-port
     ```

3. **保持最小侵入与原子提交**：
   - 尽量把 Linux 专属逻辑放在独立模块（如 `mocap/platform_paths.py`、`tools/linux_install.py`、`tools/colab_sync.py`、`scripts/`）中，减少直接修改上游核心文件，从根源降低未来合并冲突概率；
   - 每个提交只做一件清晰的事，附简洁明确的提交说明。

4. **推送至 `origin`**：
   ```bash
   git push origin linux-port
   # 首次推送或新建特性分支时绑定跟踪关系：
   git push -u origin linux-port
   ```

---

## 3. 同步上游更新（标准流程）

统一使用仓库内置的非破坏性脚本 `scripts/sync-upstream.sh`：

```bash
# 第一步：干跑预览（仅 fetch，不修改任何本地分支、工作区或远程分支）
./scripts/sync-upstream.sh --dry-run

# 第二步：正式同步（FF-only 更新本地与 origin/main，再 Merge 到 linux-port）
./scripts/sync-upstream.sh
```

脚本行为保证：
- 工作区不干净或存在未完成合并时立即停止；
- 若本地 `main` 或 `origin/main` 意外包含非上游提交，立即停止并拒绝覆盖；
- 若本地 `linux-port` 落后于 `origin/linux-port`，先停止提示同步；
- 合并完成后**不会自动推送 `linux-port`**，待完成回归测试后再手动 `git push origin linux-port`。

### 自动每日同步 `main`（GitHub Actions）

仓库在 `.github/workflows/sync-upstream-main.yml` 中配置了每日定时任务（每天 `02:00 UTC` / 北京时间 `10:00`，亦支持在 GitHub Actions 页面手动触发 `workflow_dispatch`）：
- 仅将 `origin/main` 以 Fast-forward only 方式同步至 `upstream/main`（遇非上游提交直接报错退出，绝不强推）；
- 不会自动改写或合并 `linux-port`，后续仍由开发者在本地执行 `./scripts/sync-upstream.sh` 完成合并与回归测试；
- **注意**：GitHub Actions 的 `schedule` 仅在仓库默认分支生效，请确保仓库默认分支已设为 `linux-port`，且在 `Settings → Actions → General → Workflow permissions` 中允许 `Read and write permissions`（或依赖工作流内声明的 `contents: write`）。

---

## 4. 合并冲突处理指南

当 `./scripts/sync-upstream.sh` 遇到合并冲突时会安全停在 `linux-port` 分支：

1. 查看冲突清单：
   ```bash
   git status
   ```
2. 逐文件解决冲突，重点核对以下高频跨平台点：
   - **子进程与路径**：保留 `mocap.platform_paths` 的 `runtime_python()`、`no_window_flags()`、`process_peak_rss()`、`process_handle_count()`，避免上游重新引入 `python.exe`、`creationflags=0x08000000` 或 `psutil.num_handles()`；
   - **缓存别名**：合并 `mocap/resource_cache.py` 时，同时保留上游新增兼容表（如 `CAMERA_ALIGNMENT_COMPAT`）与本仓库的 `PLATFORM_ONLY` / `alias()`；
   - **模型下载与原地导入**：合并 `mocap/models.py` 时，保留上游新下载逻辑及 Linux 分支的 `destination` / `remember_location` / `model.receipt`；
   - **行尾符**：上游部分 `.py` 文件为 CRLF，尽量保持文件原有行尾符以减少无意义 diff。
3. 扫描上游本次**新增文件**是否含 Windows 硬编码 API：
   ```bash
   git diff --name-only --diff-filter=A HEAD~1..HEAD | xargs -r grep -n "CREATE_NO_WINDOW\|0x08000000\|peak_wset\|num_handles\|python\.exe\|msvcrt" || true
   ```
4. 标记已解决并提交合并：
   ```bash
   git add <已解决文件>
   git commit
   ```
   若暂时不想继续合并，可无损撤回：
   ```bash
   git merge --abort
   ```

---

## 5. 合并后回归测试清单

每次将 `main` 合并进 `linux-port` 后，在推送 `origin/linux-port` 前至少完成以下检查：

```bash
# 1. 核心与改动 Python 文件字节码编译检查
python3 -m py_compile mocap/*.py tools/*.py

# 2. Shell 脚本语法检查
bash -n scripts/setup/install_linux.sh scripts/run/rgbmocap-cli.sh scripts/cloud/colab_deploy.sh scripts/sync-upstream.sh

# 3. 环境体检（使用隔离运行时）
./scripts/run/rgbmocap-cli.sh doctor

# 4. 运行核心单元测试（使用 shared 运行时中的 pytest）
./runtime/bin/python -I -X utf8 -m pytest tests/test_body_contacts.py tests/test_camera_alignment.py tests/test_model_manager.py -q

# 5. 验证 Colab 同步计划与按算法安装参数
bash scripts/cloud/colab_deploy.sh --algo flow --drive-root /tmp/dryrun-drive --dry-run
```

如上游更新涉及 `third_party/KimodoMotionCorrection` C++ 源码或 `installer/runtime-lock.json` 依赖，还需补跑 `./scripts/setup/install_linux.sh --verify-only` 或对应模块的重新编译与校验。

测试全部通过后，再推送维护分支：

```bash
git push origin linux-port
```

---

## 6. 异常情况与非破坏性恢复

### 场景 A：不小心在 `main` 上提交了自主代码
**不要**对 `main` 执行 `reset --hard` 丢弃提交！先将提交转移保留：

```bash
# 1. 在当前 main 上打一个救援分支保留提交
git branch rescue/accidental-main-commits main

# 2. 切回 linux-port，把需要的提交 cherry-pick 过去
git checkout linux-port
git cherry-pick upstream/main..rescue/accidental-main-commits

# 3. 确认提交已安全保存到 linux-port 后，再将本地 main 指回 upstream/main
git branch -f main upstream/main
```

### 场景 B：拉取 `origin/linux-port` 提示无法 Fast-forward（因 `pull.ff=only`）
说明本地与远端 `linux-port` 出现分叉，先查看差异再决定显式合并：

```bash
git fetch origin
git log --oneline --graph --decorate linux-port origin/linux-port -n 20
git merge origin/linux-port
```

### 场景 C：GitHub 认证与分支保护配置
在有认证权限的终端（已配置 GitHub PAT 或 `gh auth login`）执行：

```bash
# 1. 首次推送 linux-port 并建立跟踪关系
git push -u origin linux-port

# 2. 将 GitHub 默认分支设为 linux-port
gh repo edit leeing/RGBMocap4linux --default-branch linux-port

# 3. 为 main 与 linux-port 开启基础防误删/防强推保护（不阻止 main 正常 FF 同步上游）
for br in main linux-port; do
  gh api --method PUT "repos/leeing/RGBMocap4linux/branches/$br/protection" \
    -F required_status_checks=null \
    -F enforce_admins=false \
    -F required_pull_request_reviews=null \
    -F restrictions=null \
    -F allow_force_pushes=false \
    -F allow_deletions=false
done
```
*(若为 GitHub Free 私有仓库，分支保护 API 需 GitHub Pro/Team 或公开仓库方可生效，也可在网页端 Settings → Branches / Rulesets 中按套餐权限配置。)*
