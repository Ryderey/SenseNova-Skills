# SN 图像与可视化指南

简体中文 | [English](sn-image-generate_en.md)

本指南介绍图像生成与编辑命令。使用网页工作台或拆分图层，请参阅 [Image Studio](sn-image-studio_cn.md) 和[图片分层](sn-image-to-layers_cn.md)。

## 默认行为

- `sensenova-u1.6-lite`：首选文生图和图片编辑模型。
- 自动回退默认关闭；可显式指定 `SN_IMAGE_GEN_FALLBACK_MODEL` 或 `--fallback-model`。`sensenova-u1.5-fast` / `sensenova-u1-fast` 已退役且不再受支持，请迁移到 `sensenova-u1.6-lite`。
- `watermark=false`、`prompt_extend=true`、`self_correction=true`、`response_format=b64_json`，结果立即落盘。
- 没有默认 `SN_CHAT_MODEL`；优先由当前 Agent 规划、看图和评审。

模型调用按账号套餐及积分规则计费。`watermark=false` 当前仅在公测期免费，官方说明公测结束后将作为高级付费特性。

请打开 [SenseNova API 官方文档](https://platform.sensenova.cn/docs)，按标题查找 `SenseNova U1.6 Lite`（当前模型总览中唯一的图像模型）。文档站的深链接在首次加载时不能可靠定位。

## 配置与检查

```dotenv
SENSENOVA_API_KEY=your-key
SN_IMAGE_GEN_BASE_URL=https://token.sensenova.cn/v1
SN_IMAGE_GEN_MODEL=sensenova-u1.6-lite
# 可选回退，默认留空即关闭自动回退；u1.5-fast / u1-fast 已退役且不再受支持
SN_IMAGE_GEN_FALLBACK_MODEL=
```

默认只需配置 `SENSENOVA_API_KEY`。只有不同能力使用不同凭证时才设置覆盖项：

运行时先使用已有进程环境，再读取 `SN_ENV_FILE` 指定的文件，最后从当前工作目录向上查找最近的 `.env`。Doctor 的详细输出会显示所用 Python 和配置文件路径，但不会显示 Key。

| 变量 | 用途 | 读取优先级 |
| --- | --- | --- |
| `SENSENOVA_API_KEY` | 所有能力共用的默认 Key | 共享后备 |
| `SN_IMAGE_GEN_API_KEY` | 图片生成与编辑 | `--api-key` > 本变量 > 共享 Key |
| `SN_CHAT_API_KEY` | 文本与视觉适配器共用的可选 Key | `--api-key` > 能力专用 Key > 本变量 > 共享 Key |
| `SN_TEXT_API_KEY` | 仅文本适配器 | `--api-key` > 本变量 > Chat Key > 共享 Key |
| `SN_VISION_API_KEY` | 仅视觉适配器 | `--api-key` > 本变量 > Chat Key > 共享 Key |

以下命令假定已按[安装说明](../INSTALL_CN.md)创建并激活虚拟环境，`python` 指向安装依赖时使用的解释器。若未激活，请使用该解释器的绝对路径；Agent 宿主也须使用同一解释器。

```bash
python skills/sn-image-doctor/scripts/check_environment.py --verbose
```

宿主必须使用这里通过检查的同一个 Python。Doctor 的本地配置检查离线执行，默认还会检查仓库 Release；可用 `--no-update-check` 关闭。原生编辑任务可加 `--require-edit`。

## 文生图

SenseNova 文生图支持 `--negative-prompt`。运行时把非空约束以 `Avoid:` 开头另起一行追加到主提示词，兼容 `--prompt` 和 `--prompt-path`。其他后端会拒绝此参数。

```bash
python skills/sn-image-base/scripts/sn_agent_runner.py sn-image-generate \
  --prompt "产品架构信息图，准确中文标签" \
  --image-size 2k \
  --aspect-ratio 16:9 \
  --save-path result.png \
  --output-format json
```

服务端 `size` 默认为 `auto`（编辑时自动适配主图，文生图时由服务端选择分辨率），本运行时文生图默认发送 `2k`，也接受 `--image-size auto`（不可与 `--aspect-ratio` 同用，预设比例默认 16:9）。支持官方常量 `2k` / `4k`、本仓库兼容预设 `1k`，以及 `WIDTHxHEIGHT`。`1k` 不是服务端常量，会映射为合法显式尺寸。U1.6 的 2K 16:9 / 9:16 使用官方建议的 `2720x1536` / `1536x2720`。显式宽高必须为 32 的倍数、512–4096、比例最大 3:1。格式支持 PNG/JPEG/WEBP；显式配置回退时保留尺寸、格式和返回方式。

选择 URL 返回时会立即下载：U1.6 Lite 生成与编辑 URL 均有效 24 小时。默认 Base64 路径不受 URL 时效影响。

可用 `--model`、`--fallback-model`、`--no-fallback` 控制模型。自动回退默认关闭；显式指定回退模型后，仅 404、429 或同模型重试后仍失败的 5xx 会自动回退。400/安全拦截、401/403、文件错误不会回退。

长提示词可保存为 UTF-8 文件并用 `--prompt-path prompt.txt` 传入；它与 `--prompt` 互斥。信息图、简历和包含大量中文标点的请求优先使用文件方式。

## 图片编辑

```bash
python skills/sn-image-base/scripts/sn_agent_runner.py sn-image-edit \
  --prompt "保持构图，修正标题并加强层级" \
  --images result.png https://example.com/reference.webp \
  --image-size auto \
  --save-path revised.png \
  --output-format json
```

本地图片、公开 URL 与 Data URL 都会经过统一校验，限制为 64 MiB / 4000 万解码像素，必要时规范化为 PNG/JPEG 后再以 Data URL 发送。支持多参考图和把上一轮输出继续编辑；编辑默认使用 U1.6 Lite，最多 5 张参考图且第 1 张为主编辑图。已退役的 U1.5 ID 不再受支持，请使用 `sensenova-u1.6-lite`；编辑不自动回退。

## 五个核心技能

- `sn-image-base`：生成、编辑，以及显式配置的文本/视觉兼容适配器。
- `sn-image-doctor`：离线诊断模型、端点、依赖、尺寸、水印和 Key，并可检查仓库 Release 更新。
- `sn-infographic`：87 布局、66 风格、用户限定的 1–15 轮、视觉评审和排序；后续按错误范围选择编辑或重新生成。
- `sn-image-imitate`：参考图解析、内容改写、原生编辑仿制、多轮一致性评审。
- `sn-image-resume`：正文优先或作品集两种视觉模式、事实防虚构，以及生成后文字/层级/布局纠错。

## JSON 字段

成功结果保留 `status`、`output`、`message`，并增加 `model`、`operation`、`retry_count`、`fallback_used`、`fallback_reason`。失败时包含 `error_type`、`error`，有 HTTP 响应时还包含 `http_status`。

## 模型迁移（U1.5 → U1.6）

官方已宣布下线 `sensenova-u1.5-lite`、`sensenova-u1.5-fast` 与 `sensenova-u1-fast`，本仓库不再支持这些 ID。过渡期平台路由不构成兼容保障；发布清单会将它们标记为 retired，更新检查会阻断相关配置。本仓库默认模型为 `sensenova-u1.6-lite`，自动回退默认关闭。

- 自行配置过 env 的用户须把 `SN_IMAGE_GEN_MODEL` 改为 `sensenova-u1.6-lite`，并检查显式设置的 `SN_IMAGE_GEN_FALLBACK_MODEL` 与 `--model` / `--fallback-model`。
- 不要把这些退役 ID 配置为主模型、回退、文本或视觉模型；更新检查会以退出码 3 停止受影响命令。
- 迁移后用 Doctor 复核实际生效的模型名与端点：`python skills/sn-image-doctor/scripts/check_environment.py --verbose`。

## 常见问题

- 401/403：Key 或权限问题，不回退。
- 400/安全拦截：修正参数或内容，不回退。
- 429：文生图可回退；编辑不可回退。
- 5xx：默认先做同模型重试（最多 2 次，共 3 次请求）；传 `--no-retry` 时 `max_retries=0` 只发一次请求（同时作用于显式回退分支）。耗尽后文生图在显式配置回退模型且未传 `--no-fallback` 时才回退。`--aspect-ratio` 支持 1:3 到 3:1 之间的 `W:H` 整数比，预设尺寸映射到最接近的官方尺寸桶。Image Studio 工作台默认关闭扩写、关闭回退并使用 `--no-retry`。
- 图片编辑失败：确认图片路径存在，URL 可公开访问，参考图不超过 5 张（第 1 张为主编辑图）。
- 外部文本/视觉命令提示缺少模型：显式传 `--model` 或设置 `SN_TEXT_MODEL` / `SN_VISION_MODEL`；Skill 不会替你选择。
