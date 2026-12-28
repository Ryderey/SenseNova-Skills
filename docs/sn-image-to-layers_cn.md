# 图片分层（拆图与可编辑图层）

[English](sn-image-to-layers.md) | 简体中文

[`sn-image-to-layers`](../skills/sn-image-to-layers/SKILL.md) 将一张海报、截图或单页设计拆解为独立图层素材与合成预览，支持遮挡内容重建、执行已有图层计划，并提供本地交互式编辑器。默认交付图层素材和合成预览；用户需要演示文稿时再交付可编辑 PPTX。完整规则见 [skill 契约](../skills/sn-image-to-layers/SKILL.md)与[规划参考](../skills/sn-image-to-layers/references/planning.md)。

## 运行模型与前置条件

图层规划由当前宿主 Agent 的模型完成，宿主路线任务（`vector_svg` 绘制与 `generate` 图像重绘）由宿主自身的工具完成，本地脚本负责渲染、合成、PPTX 导出和编辑器。本 skill 自身不调用任何外部模型 API，也不读取 `SN_IMAGE_GEN_*` 选择端点或密钥。宿主工具自身的认证、配额、费用和数据规则依然适用，不能据此向用户承诺宿主工具免费或完全离线。

- Python 3.10+（共享启动解释器）、Node.js 22+；首次 `setup` 需要 npm 和 uv 在 `PATH` 中。从已就绪缓存运行时只需 Python 3.10+ 与 Node.js 22+。
- 可写的运行时缓存目录；首次 `setup` 需要网络（或预热过的 uv/npm 缓存）。离线复用要求缓存匹配当前系统/架构、启动 Python 的绝对路径与版本、Node ABI。
- 宿主 Agent 能查看原图、编写 `layer-plan-v15` JSON 计划、执行本地命令并编写 SVG。
- `generate` 路线需要宿主提供**图片编辑**工具：能接收参考图、输出真实 PNG 且前景保留真实 alpha 透明通道、比例与参考图一致或可显式指定。仅有文生图不够；缺少任一能力时必须在写计划前停止并说明缺项，绝不静默改走其他流程、由脚本直调云端接口或伪造透明通道。

## 安装、诊断与首次 setup（支持原生 Windows PowerShell）

按[安装指南](../INSTALL_CN.md)安装全部七个技能。`host.py` 只使用按 `sn-image-base` 规则解析出的共享解释器 `PYTHON` 运行：优先同级 `sn-image-base/.venv`，其次仓库根目录 `.venv`（仓库克隆），最后宿主明确指定的解释器。复制安装时先按 [INSTALL_CN.md](../INSTALL_CN.md#安装到-agent-skills-宿主)在 `sn-image-base` 下创建 `.venv`。

Windows PowerShell（所有脚本路径用绝对路径）：

```powershell
$skills = "<skills 目录绝对路径>"
$py = Join-Path $skills "sn-image-base\.venv\Scripts\python.exe"
$hostPy = Join-Path $skills "sn-image-to-layers\scripts\host.py"
& $py -B -X utf8 $hostPy doctor
& $py -B -X utf8 $hostPy setup
& $py -B -X utf8 $hostPy doctor
```

macOS/Linux 对应使用 `PYTHON=<skills>/sn-image-base/.venv/bin/python` 并以 `"$PYTHON" -B -X utf8 "<HOST 绝对路径>" doctor` 从任意工作目录执行。

`doctor` 严格只做本地只读探测（绝不下载或安装，也不需要 SenseNova Key）。只有 Python ≥3.10、Node ≥22、缓存可写且依赖全部验证通过时退出码为 `0`（`status: "ready"`），否则退出码为 `1`（`status: "missing"`）并给出 `next` 指引。JSON 中 `cache_ready`（专用环境与 Python 模块、`sharp`/`mathjax-full` 实际加载验证通过）与 `install_tools_ready`（npm、uv 在 `PATH`）分开报告，可清楚区分“缺安装工具”与“已有缓存可直接离线运行”。

`setup` 在独立缓存版本目录中通过参数数组执行 `uv venv`、`uv pip install -r <绝对 runtime/requirements.txt>`、`uv pip check` 与 `npm ci --no-audit --no-fund`。分层专用依赖（`Pillow<12`、OpenCV、SciPy、numpy 等）不会进入共享环境。Windows 下解析真实 `npm.cmd`/`npm.exe`（不会误用无扩展名的 POSIX shim），支持带空格和中文的路径。

- 缓存位置：优先读 shell/进程环境变量 `LAYER_SKILL_CACHE`（`host.py` 不读 `.env`），默认 `~/.cache/sn-image-to-layers`。版本目录哈希包含布局版本、系统/架构、启动解释器绝对路径与版本、Node ABI、`package-lock.json` 与 `requirements.txt` 的 SHA-256。不同解释器或依赖版本互不覆盖，旧缓存目录保留以便回退；旧版 `interpreter.txt` 会被忽略，绝不再据其切换解释器。
- 二次运行与离线复用：模块验证通过后，`setup` 与 `doctor` 在无网络时直接复用成功、不重装。`setup` 持有由操作系统释放的文件锁，先验证全部模块再原子写入 `ready`。失败或中断的安装不会留下 `ready`，重跑即可恢复；`ready` 存在但模块损坏时，`doctor`/`setup` 能检出并由 `setup` 重建该版本 venv。多个并发 `setup` 会串行执行并复用已完成结果。
- 也可通过 Doctor 查看非阻断诊断：`<绝对 python> <绝对 check_environment.py> --check-layers`（`--require-layers` 则作为阻断条件；详见 [sn-image-doctor](../skills/sn-image-doctor/SKILL.md)）。

## 六条路线与宿主交付约束

| 路线 | 适用 kind | 执行者与要求 |
| --- | --- | --- |
| `text_svg` | `text` | 本地字体脚本按 `parameters.lines` 渲染文字 SVG/PNG 与排版数据（PPTX 中尽量转为原生文本框）。 |
| `geometry_svg` | `object` | 本地脚本将 `parameters.primitives` 编译为 SVG/PNG（PPTX 中转为原生形状）。 |
| `background_script` | `background` | 本地脚本按 `parameters` 绘制纯色、渐变或图层化整页底色。 |
| `direct_extract` | `object` | 本地脚本从原图抠出原像素（`contour_clip`、`rectangular_crop`、`simple_matting`）；要求外轮廓硬边且无遮挡。 |
| `vector_svg` | `object` | 宿主读任务参考图、原图和提示词绘制局部坐标 SVG，导入后本地校验渲染。 |
| `generate` | 宿主图片编辑 | 宿主对每个图层调用一次自身图片编辑工具；背景返回整页 PNG，前景返回真实透明 PNG。 |

`import` 在写入任何文件前统一校验：未知或重复图层 ID、脚本图层 ID 一律拒绝；前景 `generate` PNG 比例与参考框偏差须在 **2%** 以内且同时包含有像素与透明像素（全不透明、全透明或超差比例均拒绝）。导入成功才原子写入 `assets/<id>.png|.svg` 并删除旧的 `result.json`；导入失败不会改动已有 `assets/` 或 `result.json`。每个计划 ID 对应一份素材，禁止合并图层、跨层借用或把未导入图层算作完成。

## 全流程、断点恢复、PPTX 与编辑器

每个新计划使用**全新的 `--run` 目录**（`prepare` 不覆盖已有目录）。`PYTHON` 与 `HOST` 使用上文绝对路径：

| 阶段 | 命令与职责 |
| --- | --- |
| 读规划规则 | `host.py plan-prompt` 无需安装依赖即可原样输出 `references/planning.md`。 |
| 准备 | `host.py prepare --input <原图绝对路径> --plan <plan.json 绝对路径> --run <新目录绝对路径>` 校验计划，写出 `source.png` 与原文 `plan.json`、裁剪参考图，返回 `scriptLayers` 与 `jobs`。 |
| 本地渲染 | `host.py render-local --run <目录>` 渲染脚本路线（默认并发为可用 CPU 与脚本图层数的较小者，`--jobs N` 可调低）。`tasks --run <目录>` 列出未完成宿主任务。 |
| 宿主任务与导入 | 完成 `vector_svg` 与 `generate`，图片先放 `incoming/`，写 `assets.json`（如 `[{"id":"b003","file":"emblem.svg"}]` 或内联 `"svg"`），执行 `host.py import --run <目录> --batch <目录>/assets.json`；相对路径相对该 JSON 所在目录解析。 |
| 导出 | `host.py finish --run <目录>` 补齐未跑的本地图层、按 `z_index` 合成，写出 `result.json` 与新的不可变 `renders/render-*` 版本目录。 |

缺宿主素材时 `finish` 以退出码 **`2`** 返回 JSON `{"status":"awaiting_host_assets", ...}` 并列出剩余 `jobs`——这是可恢复的中间状态而非失败。补齐并 `import` 后重跑 `finish` 即可。重新导入会使旧 `result.json` 失效，必须重跑 `finish`；历史渲染版本目录会保留。

`result.json` 的 `products` 给出 `preview`、`scene`、`pptx`、`pptxReport` 路径。`scene.json` 中 `image`/`svg`/`source` 均为相对该文件解析的相对路径；`source.png`、`plan.json`、`assets/` 保留在运行目录内。解包 PPTX 可看到原生文本框/矢量形状（支持的图层）以及栅格图层的嵌入媒体与关系；`layers-report.json` 的 `summary` 与 `warnings` 记录明细，`pptxStatus` 出现 `needs_attention` 时表示有提示级警告（如文字边界接近字形边缘），应阅读报告并人工核对而非视为已完成视觉验收。

交付前务必亲自打开对比 `source.png` 与 `preview.png`，核对文字、位置、大小、层叠遮挡与透明边缘，并如实报告差异和无法辨认的文字。用户要 PPTX 时再交付 `layers.pptx`，并说明生成和抠图图层在 PPTX 中仍为图片素材。

交互式编辑在 `finish` 成功后运行 `host.py editor --run <运行目录绝对路径> --port 0`。编辑器只绑定 `127.0.0.1`，使用缓存专用 Python 启动，并输出一行 JSON；只有收到 `"event": "editor_ready"` 且 `"verification": {"status": "passed"}` 后才把 URL 交给用户。页面中选中图层可移动、缩放或改文字，点击 **Save**（`#save` 或 Ctrl+S）保存草稿（未保存时导出按钮禁用），再点击 **Export PPTX** 导出 `image-layers.pptx`。完成后只停止该编辑器进程树。升级七技能包不会改动你的 `LAYER_SKILL_CACHE` 或外部运行目录。
