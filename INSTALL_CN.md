# 安装图像与可视化技能

[English](INSTALL.md)

## 环境要求

- Git 和 [uv](https://github.com/astral-sh/uv)（推荐；共享环境也可用 `python -m venv` + `python -m pip`）。
- 核心五个技能（`sn-image-base`、`sn-image-doctor`、`sn-infographic`、`sn-image-imitate`、`sn-image-resume`）需要 Python 3.9+。**Image Studio（`sn-image-studio`）与图片分层（`sn-image-to-layers`）需要 Python 3.10+**（已在原生 Windows 上用 Python 3.12 实测）。
- 兼容 Agent Skills 的宿主，或直接使用 CLI。图像生成/编辑需要具备图像能力的 SenseNova API Key；分层的本地诊断和本地渲染不需要 SenseNova Key。
- **仅图片分层需要：** Node.js 22+、npm 和可写缓存目录。首次 `setup` 需要 uv 和 npm；缓存就绪后离线复用只需 Python 与 Node.js。分层 `generate` 路线还要求宿主有图片编辑工具，能接收参考图、按匹配比例输出带真实透明通道的 PNG。
- **仅 Studio 可选 ACP 提示词改写需要：** `requirements-acp.txt` 中的 `agent-client-protocol==0.12.1` Python SDK，以及为 `codex`、`claude` 或 `hermes` 之一安装并登录的 ACP 服务程序。Studio 直接生图/改图不依赖 ACP。

## 克隆与安装

```bash
git clone https://github.com/Ryderey/SenseNova-Skills.git
cd SenseNova-Skills
uv venv --python 3.12 .venv
```

如需固定某个发布版本（例如宿主可复现安装），可以改为克隆发布标签，如 `git clone --branch v1.0.0 --single-branch https://github.com/Ryderey/SenseNova-Skills.git`。标签发布后不会移动。

用 uv 把共享运行依赖（`sn-image-base/requirements.txt`）安装进 `.venv`：

```powershell
# Windows PowerShell（使用 --python 指定解释器时无需激活）
uv pip install --python .venv\Scripts\python.exe -r skills\sn-image-base\requirements.txt
uv pip check --python .venv\Scripts\python.exe
```

```bash
# macOS / Linux
uv pip install --python .venv/bin/python -r skills/sn-image-base/requirements.txt
uv pip check --python .venv/bin/python
```

习惯激活环境的话，PowerShell 执行 `.venv\Scripts\Activate.ps1`，macOS/Linux 执行 `source .venv/bin/activate`，然后运行 `uv pip install -r skills/sn-image-base/requirements.txt` 即可。没有 uv 时，`python -m venv .venv` 加 `python -m pip install -r skills/sn-image-base/requirements.txt` 会生成同样的共享环境。

宿主运行 Doctor、Runner、Studio 和分层 `host.py` 时必须使用同一个解释器。若宿主不会继承终端环境，请把 `.venv\Scripts\python.exe`（Windows）或 `.venv/bin/python`（macOS/Linux）的绝对路径配置给宿主。七个技能统一的解释器查找顺序：已安装同级 `sn-image-base/.venv` → 仓库根目录 `.venv` → 宿主明确指定的解释器。始终用绝对路径加 `-B` 调用脚本（Studio 与分层脚本加 `-X utf8`）。

可选 ACP SDK 装入同一共享解释器（只在需要 Studio 提示词改写时安装）：

```powershell
uv pip install --python .venv\Scripts\python.exe -r skills\sn-image-studio\requirements-acp.txt
uv pip check --python .venv\Scripts\python.exe
```

`skills/sn-image-studio/requirements.txt` 引用了 `../sn-image-base/requirements.txt`，从任意工作目录执行 `uv pip install --python <py> -r <sn-image-studio/requirements.txt 绝对路径>` 也能安装共享基础依赖（不含 ACP）。

可选的分层渲染缓存初始化（用共享解释器从任意目录执行；首次从网络拉取依赖到独立缓存目录，绝不写入共享 venv）：

```powershell
& .venv\Scripts\python.exe -B -X utf8 skills\sn-image-to-layers\scripts\host.py doctor
& .venv\Scripts\python.exe -B -X utf8 skills\sn-image-to-layers\scripts\host.py setup
```

## 配置

复制 `.env.example` 为 `.env` 并填写 Key；`.env` 已被 Git 忽略。进程环境变量优先于文件值（`override=False`，忽略空白值）：进程已有非空值优先；否则读 `SN_ENV_FILE`（Studio 也可显式 `--env-file`）指定的文件；否则从当前工作目录向上找最近的 `.env`。

```dotenv
SENSENOVA_API_KEY=your-key
```

默认配置使用这一个共享 Key 即可。仅当某项能力需要不同凭证时，才使用以下可选覆盖项：

- `SN_IMAGE_GEN_API_KEY`：图片生成与编辑（也是 Studio 的第一优先级）。
- `SN_CHAT_API_KEY`：显式配置的文本与视觉适配器共用的后备 Key。
- `SN_TEXT_API_KEY`：仅用于文本适配器，优先于 `SN_CHAT_API_KEY`。
- `SN_VISION_API_KEY`：仅用于视觉适配器，优先于 `SN_CHAT_API_KEY`。

Key 读取顺序为命令行 `--api-key`（仅限手动 CLI；脚本调用禁止在命令行传 Key）> 当前能力专用 Key > 适用时的 `SN_CHAT_API_KEY` > `SENSENOVA_API_KEY`。Studio 额外支持末级兼容别名 `SN_API_KEY`（仅 Studio 识别，原五个技能不读它，Studio 会在启动 Runner 时映射为图像专用变量）。

图像默认值已内置：

```dotenv
SN_IMAGE_GEN_BASE_URL=https://token.sensenova.cn/v1
SN_IMAGE_GEN_MODEL_TYPE=sensenova
SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite
SN_IMAGE_GEN_FALLBACK_MODEL=
```

Studio 同样要求 `SN_IMAGE_GEN_MODEL_TYPE=sensenova` 且模型名属于 U1.6 系列。自动回退默认关闭（`SN_IMAGE_GEN_FALLBACK_MODEL` 留空）。除非明确需要外部文本/视觉适配器，否则不要设置 `SN_CHAT_MODEL`。

Studio 网页设置弹窗会在首次保存前显示目标 `.env` 路径和被进程环境变量覆盖的字段；只有点击保存才原子写入并保留注释与无关配置。若 `.env` 是从启动目录的上级目录自动发现的，Studio 不会修改父项目文件，而是写入 `<启动目录>/.env`。切换 Base URL 且留空 Key（沿用原 Key）时需勾选确认。`LAYER_SKILL_CACHE` 是 shell/进程环境变量（不写在 `.env` 中，`host.py` 不读 `.env`）；Studio 每端口数据目录由 `--data-dir` 指定。

## 验证

```powershell
& .venv\Scripts\python.exe -B skills\sn-image-doctor\scripts\check_environment.py --verbose --no-update-check
& .venv\Scripts\python.exe -B skills\sn-image-studio\scripts\studio.py doctor --env-file <.env 绝对路径>
& .venv\Scripts\python.exe -B skills\sn-image-studio\scripts\catalog.py validate
```

输出中的 Python 路径应与宿主实际使用的解释器一致。默认 Doctor 检查全部七个技能的分发文件与版本一致性、共享 Python 依赖、图像端点/模型/无水印默认与可选文本视觉适配器，同时以**非阻断**方式报告 Studio ACP 和分层本地运行时状态。按需独立检查参数：`--require-acp`（缺 ACP SDK 时失败退出 1）、`--check-layers`（打印分层本地诊断明细，本身不阻断）、`--require-layers`（分层渲染缓存未就绪时失败退出 1）。`--require-edit`、`--require-text`、`--require-vision`、`--check-update` 与 `--no-update-check` 的退出码语义保持不变；去掉 `--no-update-check` 即可执行正常的 24 小时缓存 Release 更新检查。

## 安装到 Agent Skills 宿主

把 `skills/` 下 **7 个**目录原样复制或软链接到宿主的技能目录：

- `sn-image-base`
- `sn-image-doctor`
- `sn-infographic`
- `sn-image-imitate`
- `sn-image-resume`
- `sn-image-studio`
- `sn-image-to-layers`

重启或刷新宿主，使其重新发现 `SKILL.md`。宿主目录中已有的其他无关技能允许共存，不会被修改。请保留完整的 `assets/`（含 Studio `assets/web` 与分层 `scripts/runtime`）、`references/`、`scripts/`（含子目录 `.gitattributes` 隐藏文件与 `vendor/` 文件）以及 `requirements*.txt`。

仅使用复制安装时，在安装后的 `sn-image-base` 目录内创建一个共享 uv 环境。在宿主技能目录下执行（Windows PowerShell）：

```powershell
uv venv --python 3.12 sn-image-base/.venv
uv pip install --python sn-image-base/.venv/Scripts/python.exe -r sn-image-base/requirements.txt
sn-image-base/.venv/Scripts/python.exe -B sn-image-doctor/scripts/check_environment.py --verbose
```

macOS/Linux 将 `Scripts/python.exe` 换为 `bin/python`。各项目直接使用 Doctor 显示的解释器绝对路径，无需激活或重复安装。用该解释器启动 Studio 或 `host.py` 时，两者也会自动定位同级 `sn-image-base/.venv` 作为共享环境。

复制安装中的可选功能：

- Studio ACP：执行 `uv pip install --python sn-image-base/.venv/Scripts/python.exe -r sn-image-studio/requirements-acp.txt`，并安装、登录一个 harness 的 ACP 服务（`codex-acp`、`claude-agent-acp` 或 `hermes acp`）。
- 分层渲染：用 `<sn-image-base/.venv python 绝对路径> -B -X utf8 <sn-image-to-layers/scripts/host.py 绝对路径> setup`（可在 shell 环境中先设 `LAYER_SKILL_CACHE`）。分层依赖装入缓存内的专用 venv，不会装进 `sn-image-base/.venv`。同一 `LAYER_SKILL_CACHE` 与同一启动 Python 在首次就绪后可离线复用。

## 更新已安装技能

七个技能共享同一版本（`VERSION`、`SKILL.md` `metadata.version` 与 `release.json` 一致）。Runner 和 Doctor 会缓存检查仓库的最新正式 GitHub Release，每 24 小时最多检查一次；检查不访问 SenseNova 模型端点，不发送 Key、提示词、图片或机器标识。断网不会新增阻断，但此前已缓存的必需更新仍会阻断受影响操作。

强制检查：

```bash
python skills/sn-image-doctor/scripts/check_environment.py --check-update
```

或运行 `python skills/sn-image-base/scripts/sn_agent_runner.py sn-check-update`。设置 `SN_SKILLS_NO_UPDATE_CHECK=1` 可关闭自动检查；显式的 `--check-update` 和 `sn-check-update` 仍会执行。

根据安装方式更新：

- **Git 克隆（默认分支）**：在克隆目录执行 `git pull --ff-only`。
- **Git 克隆（固定 tag）**：执行 `git fetch --tags`，再 `git checkout v<新版本>`。
- **软链接安装**：更新软链接指向的源仓库，然后刷新宿主。
- **复制安装**：下载新 Release，备份并整体替换**七个**目录（`sn-image-base`、`sn-image-doctor`、`sn-infographic`、`sn-image-imitate`、`sn-image-resume`、`sn-image-studio`、`sn-image-to-layers`），切勿混装不同版本（Doctor 对混合 `VERSION` 会判失败）。原位保留 `sn-image-base/.venv`（若删除需重建并重装 `sn-image-base/requirements.txt`），保留 `.env` 与自定义配置，然后刷新宿主。使用默认路径时，Studio `--data-dir`（`~/.cache/sn-image-studio/<端口>/`）和 `LAYER_SKILL_CACHE`（`~/.cache/sn-image-to-layers`）都在被替换的技能目录之外，升级不受影响；若自定义把数据放进了技能目录内，替换前请先备份。分层缓存键包含脚本与依赖摘要，下次运行会自动同步脚本副本；依赖未变的已就绪缓存可离线复用。旧 `interpreter.txt` 文件会被忽略。

普通更新显示 `UPDATE INFO`，建议更新显示 `UPDATE RECOMMENDED`。如果更新被标记为必需、本地版本低于最低支持版本，或任一当前配置模型（包括回退、文本和视觉模型）已在发布清单中标记为下线，相关 Runner 命令会以**退出码 3** 停止并每次显示原因。Studio 会将 Runner 退出码 3 转换为脱敏的 `updateRequired` 任务错误，绝不自动重发生图。

## 可选外部适配器

如需兼容显式选择的文本/视觉服务，请配置 Key、Base URL、模型和协议；模型名没有代码默认值：

```dotenv
SN_TEXT_MODEL=your-text-model
SN_VISION_MODEL=your-vision-model
SN_CHAT_TYPE=openai-completions
```

Studio 提示词改写不使用 `SN_TEXT_MODEL`，而是使用所选 harness 自身登录与模型配置的 ACP 会话。

## 维护者发布约束

默认模型、模型下线状态或接口兼容性发生变化时，必须同步更新**七个**技能目录中的 `VERSION`、各 `SKILL.md` 的 `metadata.version` 和根目录 `release.json`（无 `v` 前缀规范 `X.Y.Z`，`severity` 取 `info`/`recommended`/`required`），再运行测试：

```bash
python -m unittest discover -s skills/sn-image-base/tests -p "test_*.py" -v
python -m unittest discover -s skills/sn-image-studio/tests -p "test_*.py" -v
python -m unittest discover -s skills/sn-image-to-layers/tests -p "test_*.py" -v
python skills/sn-image-studio/scripts/catalog.py validate
python skills/sn-image-doctor/scripts/check_repository_scope.py
python skills/sn-image-doctor/scripts/prepare_release_manifest.py --output sensenova-release.json
```

分层的缓存/全流程/编辑器重型集成测试在存在已就绪分层缓存（设置 `LAYER_SKILL_CACHE`）时离线执行；否则以明确原因跳过，而离线单元测试始终运行。破坏性生命周期测试（全新安装、断网安装失败、并发安装、损坏修复、中断恢复）仅在显式设 `SN_RUN_LAYER_INTEGRATION=1` 时运行：它们始终在临时目录内自建运行缓存，绝不触碰你已有的缓存，且首次隔离安装可能联网下载。设置开关但前置条件缺失时，会带原因直接失败，不会静默跳过。

发布时创建对应 `vX.Y.Z` tag，发布为非草稿、非预发行的 GitHub Release 并上传 `sensenova-release.json`。也可在 `Actions` 页面从 `main` 手动运行 [Release workflow](.github/workflows/release.yml)，输入规范版本号和可选 Markdown 发布说明。首次使用前请在 **Settings > Environments** 创建 `release` Environment 并配置必需审批人。校验作业在 `main` 上以只读权限运行，执行基础、Studio 与分层离线单元测试、目录校验、Ruff 与仓库范围检查；发布作业随后等待审批，使用工作流 Token 的 `contents: write` 权限创建附注标签、发布最新正式 Release 并核对资产摘要。Gitee 标签与 Release 镜像仍手动同步。

## 排障

- 401/403：检查 Key、端点区域与账号模型权限；不会用回退掩盖。Studio 中换端点沿用旧 Key 必须显式确认。
- 400 或安全错误：修正提示词/参数；不会回退。
- 5xx 或 429：Runner 默认对 5xx 重试 2 次，除非传 `--no-retry`（Studio 固定传 `--no-retry` 与 `--no-fallback`，每个任务最多发一次 POST）。Studio 的 `HTTP 429`/`HTTP 5xx` 失败不自动重发。
- Studio 图片超过 5 张（`tooManyInputImages`）：删减参考图到 5 张以内；超过 5 张的旧草稿在浏览器中完整保留，需手动删减。改图模式比例和尺寸选项禁用，因为改图尺寸跟随第 1 张参考图（`size=auto`）。
- Studio 改写不可用：运行 `studio.py doctor --harness <名称>` 查看分别缺失的 SDK 或 harness 程序，安装 `sn-image-studio/requirements-acp.txt` 与对应 ACP 服务；直接生图不受影响。
- 分层 `doctor` 非零或 `setup` 失败：查看 `next` 与各检查项详情（Node 22+、npm、uv、缓存可写性）。分层 `finish` 退出码 `2` 且返回 `awaiting_host_assets` 表示还缺宿主素材——补齐对应 ID 的 `import` 后重跑 `finish`。`setup` 失败或中断后直接重跑即可（锁由操作系统释放，不会残留半截 `ready`）。

更多命令、参数和输出字段见[图像 CLI 指南](docs/sn-image-generate.md)、[Image Studio 指南](docs/sn-image-studio_cn.md)与[图片分层指南](docs/sn-image-to-layers_cn.md)。
