# sn-image-base

五个技能[共用一个环境](SKILL.md#shared-python-environment)。复制安装时优先使用本技能目录下的 `.venv`，源码安装可复用仓库根目录的虚拟环境。

面向 `sensenova-u1.6-lite` 文生图与原生图片编辑的底层运行时。默认无水印、从 `b64_json` 立即落盘；自动回退默认关闭，可通过 `SN_IMAGE_GEN_FALLBACK_MODEL` 显式开启（仅限规定的可恢复故障）。

设置 `SENSENOVA_API_KEY`，然后阅读 [SKILL.md](SKILL.md) 与 [references/api_spec.md](references/api_spec.md)。Agent 从其他目录调用时，应解析技能目录，并使用通过 Doctor 的同一个 Python 解释器与绝对脚本路径。复杂中文提示词优先通过 UTF-8 `--prompt-path` 传入。

运行时先使用进程环境，再读取 `SN_ENV_FILE` 指定的文件，最后从当前工作目录向上查找 `.env`。

文本/视觉模型没有默认值；只有显式配置时才使用外部适配器。
