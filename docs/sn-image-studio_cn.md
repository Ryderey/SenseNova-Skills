# Image Studio 图片工作台

简体中文 | [English](sn-image-studio.md)

[`sn-image-studio`](../skills/sn-image-studio/SKILL.md) 是本机回环监听的双语网页工作台，可浏览 61 个风格案例、编辑提示词、上传参考图，并用 SenseNova U1.6 生图或改图。它是七技能套件的一部分，复用 `sn-image-base` 的 Runner、共享 Python 环境和图像配置（安装见[安装指南](../INSTALL_CN.md)）。可选 ACP 会话支持 Codex、Claude Code 或 Hermes 改写提示词，并可由 Studio 执行一次后续生图。

## 选择工作方式

| 工作方式 | 执行流程 |
| --- | --- |
| 直接生图或改图 | 网页提交当前提示词与有序上传图；Studio 的统一适配器调用 `sn-image-base` Runner，不经过 Agent。 |
| 按需求改写提示词 | 可选 ACP 会话（`--harness codex`、`claude` 或 `hermes`）改写提示词；选择“改写并生图”时由 Studio 自己执行一次保存的生图动作。 |
| 发布已有案例 | 按[案例发布参考](../skills/sn-image-studio/references/case-authoring.md)运行 `catalog.py add`，再运行 `catalog.py validate`。 |

Agent 的登录与模型配置和 SenseNova 生图 Key 是两套独立配置，只配好 Agent 不会自动获得生图权限。

## 安装与 Python 解释器

Studio 需要 Python 3.10+（原五技能保持 Python 3.9+），推荐使用 uv（支持原生 Windows PowerShell 与 POSIX shell）。共享解释器 `PYTHON` 的解析顺序：已安装同级 `<skills>/sn-image-base/.venv`（Windows 为 `Scripts/python.exe`，macOS/Linux 为 `bin/python`）→ 仓库根目录 `.venv`（仓库布局）→ 宿主明确配置的解释器。

仓库克隆布局（PowerShell）：

```powershell
$py = "<repo>\.venv\Scripts\python.exe"
uv venv --python 3.12 "<repo>\.venv"
uv pip install --python $py -r "<repo>\skills\sn-image-base\requirements.txt"
uv pip check --python $py
```

复制安装布局（只把 `skills/` 下 7 个目录复制到宿主的技能目录）在 `sn-image-base` 内建 `.venv`，可从任意工作目录运行 Doctor：

```powershell
$skills = "<已安装 skills 目录的绝对路径>"
$py = Join-Path $skills "sn-image-base\.venv\Scripts\python.exe"
uv venv --python 3.12 (Join-Path $skills "sn-image-base\.venv")
uv pip install --python $py -r (Join-Path $skills "sn-image-base\requirements.txt")
& $py -B -X utf8 (Join-Path $skills "sn-image-doctor\scripts\check_environment.py") --no-update-check
```

可选 ACP 按需装到同一个共享解释器；不安装它也能正常浏览、上传、改设置和直接生图/改图：

```powershell
uv pip install --python $py -r (Join-Path $skills "sn-image-studio\requirements-acp.txt")
```

`sn-image-studio/requirements.txt` 引用同级 `sn-image-base/requirements.txt`。使用 ACP 时，安装并登录一个对应的适配器即可：`codex`（`codex-acp`，包 `@agentclientprotocol/codex-acp`）、`claude`（`claude-agent-acp`，包 `@agentclientprotocol/claude-agent-acp`）或 `hermes`（`hermes acp`）。固定版本与认证说明见 [ACP 参考](../skills/sn-image-studio/references/acp.md)。`doctor` 与 `/api/health` 分别列出缺失的 Python SDK 与缺失的 harness 可执行文件；缺任一仅禁用改写，直接生图不受影响。

## 配置读取与凭据规则

优先级与 `sn-image-base` 一致（`override=False`，忽略空白值）：Key 按 `SN_IMAGE_GEN_API_KEY` → `SENSENOVA_API_KEY` → Studio 专用旧别名 `SN_API_KEY`（Studio 在启动 Runner 时映射为子进程 `SN_IMAGE_GEN_API_KEY`，不影响其他技能）；Base URL 按 `SN_IMAGE_GEN_BASE_URL` → `SN_BASE_URL` → `https://token.sensenova.cn/v1`；模型 `SN_IMAGE_GEN_MODEL` → `sensenova-u1.6-lite`（须属 U1.6 系列）；协议 `SN_IMAGE_GEN_MODEL_TYPE` → `sensenova`（Studio 强制要求 `sensenova`）。非 U1.6 或非 `sensenova` 配置会明确报为未就绪并保留原值；已退役的 U1.5 型号不受支持。

`.env` 文件查找顺序：显式 `--env-file` → 进程 `SN_ENV_FILE` → 从启动工作目录向上最近的 `.env` → 不存在时用 `<启动目录>/.env` 作为新建目标。显式路径不存在时会给出提示，绝不改读其他项目的 `.env`。进程环境变量优先于文件值，并在设置弹窗中列出受覆盖字段；Studio 不把 `.env` 固化进自身进程环境，因此保存后下一个任务即热加载新值。 注意：进程变量若已存在但值为空字符串，按 `override=False` 仍会遮蔽 `.env`（Studio 会给出提示）；PowerShell 下请用 `Remove-Item Env:SN_IMAGE_GEN_API_KEY` 删除该变量，不要只赋 `$null`。每次任务通过子进程环境传 `SN_ENV_FILE` 给 Runner，绝不在命令行传 Key。文件内赋值按出现顺序逐条展开，后续重定义不会反向改变此前引用（与 `load_dotenv(override=False)` 一致，例如 `ALIAS=first`、`KEY=${ALIAS}`、`ALIAS=second` 得到 `first`）；进程变量仍优先于文件值，空字符串进程变量也会遮蔽文件值。

无有效配置时页面自动弹出设置框，首次保存前显示实际写入文件（`save_target`）、当前凭据来源和受环境变量覆盖的字段。只有用户点击保存才原子写入。保留内容只从实际写入目标读取：首次写入新项目时仅生成图像专用设置和本次输入的 Key，父项目的共享 Key、旧别名、注释和无关配置一律不会被复制进子项目。Key 留空仅在写入后当前凭据的来源与生效值都保持不变时才表示“沿用”；若留空会丢失凭据，或静默改用进程环境提供的共享凭据（即使值相同但来源改变），保存会以 `childKeyRequired` 拒绝；显式填写且实际生效的新 Key 正常保存。若配置自动发现自启动目录的上级父目录，保存只写 `<启动目录>/.env`，绝不修改父项目 `.env`。发现时会记录保存目标当时是否存在：若之后被其他进程新建（即使是空文件），陈旧保存会以 `saveTargetConflict` 拒绝，直到重新读取配置；原先就存在的空 `.env` 仍可正常首次填写。父目录配置来源与已存在的子目录保存目标同时出现按发现冲突处理：页面会重新发现而不是为两者签发版本，持续冲突不签发可写版本并拒绝陈旧保存。文件缺失、真实零字节与无法读取分开处理：读取失败不会签发配置版本也不会替换文件（`configReadFailed`）；非 UTF-8 配置在 HTTP、CLI 与页面均统一返回可读 JSON 错误，错误脱敏不会再次读取已经失败的文件。

保存只写目标文件本身，不复制父级凭据、别名或注释。保存前用与运行时相同的 python-dotenv 解析与展开路径（注释、引号、export、`${VAR}` 变量引用，进程变量优先于同名文件值，与基础层 `load_dotenv(override=False)` 一致）预测保存后的实际生效值；Windows 名称判断统一使用与 `os.environ` 一致的 `upper()` 规则（不使用 `casefold()`）。保存保留 dotenv 顺序展开语义：只改写当前实际生效的顶层赋值，不在不同赋值位置间无条件搬移；重复定义及大小写变体仅在不改变任何无关变量解析值且不丢失注释时才折叠。多行引号值及其中的形似赋值、行尾注释与原有变量名拼写（含 Windows 小写变量引用）保持不变；存在解析错误（如无效引号）或无法维持无关变量值时以 `configParseUnverified` 拒绝。显式填写 Key 后独立复核顶层专用 `SN_IMAGE_GEN_API_KEY` 的文件解析值、最终生效值与来源均来自该专用字段，不能仅因共享 Key 数值相同而判为成功。保存以实际读取的源配置（可能是父目录 `.env`）为历史基线，并针对可影响设置的进程环境变量闭包枚举全部保留/撤销子集（含部分撤销、空值与多级引用，超限保守拒绝），核对当前视图、完全撤销临时变量视图及各投影下的凭据值/来源/原端点、Base URL、模型与全部无关变量展开值：父目录继承的旧 Key 重填、临时覆盖下的长期共享或项目引用凭据、不同来源均不得静默改绑到新端点，无法确认归属或存在多个不同凭据/来源时以 `configCredentialConflict` 拒绝且不复制父配置；持久化文件中的既有凭据换端点时，确认令牌绑定该凭据、来源、原端点、目标端点与 `key_action`（`keep` 令牌不能确认 `refill` 提交，反之亦然），当前进程的另一凭据确认不能替代。每次 `endpointKeyConfirm` 质询返回操作类型和实际待授权 `auth_view` 凭据经筛选的非敏感 `authorization` 描述（`source` 与 `origin`，取值为文件或进程），绝不返回 Key 值、摘要、完整环境变量或启动令牌；页面将待授权对象与当前生效凭据、手动填写的 Key 分开表述，来源无法确认时使用中性提示；授权对象变化即丢弃旧勾选与令牌并要求重新确认。新 Key、Base URL 或模型会被进程变量遮蔽时拒绝（`keyOverriddenByProcess` / `baseURLOverriddenByProcess` / `modelOverriddenByProcess`）；缺少可用依赖、无法可靠定位/复核顶层赋值或专用 Key 字段时以 `configParseUnverified` 拒绝保存且原文件不变。自动发现路径只允许写逻辑启动目录内的普通单链接 `.env`：启动目录或目标含符号链接/目录联接（含启动后被调换）、目标为多硬链接文件时以 `saveTargetConflict` 拒绝，父文件、链接与外部目标保持原样；既有零字节 `.env` 是普通更新目标。保存对每个规范目标加跨进程协作锁（`saveLockUnavailable`）：锁内读取与基线不一致（并发保存冲突或外部改写）即拒绝并提示重读，两个基于同一旧版本的冲突保存至多一个成功；首次创建用独占链接发布（目标已被并发创建即 `saveTargetConflict`，不覆盖竞争者）；临时文件 fsync 后会重新读取并比较来源与目标，再执行替换或链接，读取失败或内容变化即中止且不发布；替换失败保留原文件并只清理本次临时文件。普通文件系统无法对任意非协作写入者做原子比较替换，最终替换前的复核窗口已记录为剩余风险。来源与目标作为同一快照各读取一次（同一文件只读一次），锁内再次复核两者后才计算与写入；首次读取到加锁之间的外部改写会被拒绝，不会当作旧版本接受。实际端点变化而实际凭据不变（含留空或重填相同 Key）时，`endpointKeyConfirm` 要求服务端签发的一次性确认令牌（HTTP API 传 `endpoint_confirmation_token`，绑定实际签发的 `config_version` 令牌、快照、目标端点与凭据选择；该版本因核验轮换或失效后原令牌即作废并要求重新确认，过期、重放、目标不符或版本变化均重新索取）；网页勾选确认后提交，任何地址/Key/模型编辑、关闭重开、重载或保存成功都会清空旧确认，关闭弹窗、修改输入或更新的重载之后才到达的确认/重载响应不会恢复确认、覆盖最新输入或触发自动续提。弹窗按服务端 `authorization` 描述显示实际待授权的既有凭据，不按当前显示的凭据来源猜测，并区分当前生效凭据、手动填写的 Key 与待授权对象；来源无法确认时使用中性提示，授权对象变化时清空旧勾选与令牌并要求重新确认。快速关闭并立即重开时，旧弹窗迟到的 close 事件不会清除新会话的勾选或使新版本失效；若等待 close 事件完成后再重开，则关闭已完成旧令牌失效，旧响应不会覆盖新输入或自动续提。已持有的确认失效时返回 `confirmation_invalid: true` 与新令牌；页面会清勾选和令牌，禁止自动续提，需重新勾选确认。需要确认端点迁移时，跨 `key_action` 的令牌会按失效处理且不写盘。无需确认的请求会忽略附带的令牌。若保存响应被截断、丢失或无法判定，页面立即清除勾选并将配置标记为待核实，绝不自动重发写请求，并尝试读取新的 `/api/config` 快照核对；核实前生成与改写提交保持阻断，重新读取失败、关闭重开或保留草稿均不能解除限制。`studio.py configure` 为一次性调用，仍支持 `allow_endpoint_key_reuse: true` 语义（HTTP 请求中的遗留布尔值不再能绕过确认）。原始 Base URL 含制表符、换行、回车或 NUL 等控制字符时，在清洗与 URL 解析前即以 `invalidBaseURL` 拒绝。锁文件同时使用单点 `.env.*` 主锁与双点旧版兼容锁（均为空、被 Git 忽略且不含凭据）；原子写入临时文件同样被 Git 忽略，发布前或失败清理前可能含待写入的新值，升级前仍应停止旧实例。客户端从 `/api/config` 或 `/api/health` 取得 `config_version`，它标识一个配置快照，并与保存授权时效分开：同一快照且令牌仍足够新鲜时复用，临近过期时返回新的完整时效令牌，新页面不会继承即将到期的保存授权。`POST /api/config` 要求新鲜令牌，缺失、过期或快照变化返回 HTTP 409 `configVersionConflict` 且不写入；带版本的任务按快照摘要核对，快照未变时保存授权到期后仍可接受，真实配置变化才以 HTTP 409 `configurationChanged` 拒绝旧任务版本，核验轮换仍会使旧版本失效。版本令牌只由签发它的 Studio 服务进程校验，并以哈希摘要绑定保存相关进程环境视图与文件快照，保存语义不同的视图不共用令牌（直接调用库时请使用同一进程；跨进程以 HTTP API 为准）。表单固定打开时看到的版本（后台刷新不会悄悄替换），仅在用户点击“重新读取配置”后更新到服务端当前版本；新页面遇到 API 6 以前的旧服务会提示刷新或重启，旧页面未带 `config_version` 时同样从 409 错误得到刷新/重启提示。改写语义校验会在同一组保留/撤销环境子集中比较所有无关字段的实际展开值（含默认值、空值、多级引用、顺序与重复定义）：批量或单项折叠仅在全部投影语义不变时执行，否则保留原始重复绑定；必需改写无法保持语义时以 `configParseUnverified` 拒绝且原文件逐字节不变。留空保存还会在每个投影中核对凭据身份（值、字段来源与文件/进程来源类型）：静默切换、来源变化或空源变为凭据时以 `configCredentialConflict` 拒绝，预期的无凭据状态不复制父级秘密。显式输入的 Key 按每一种环境组合分别核对：若该组合相对保存前凭据身份（值、来源字段与文件/进程来源）新启用了提交凭据，其保存后实际端点必须等于提交的 Base URL；既有凭据迁移继续走原端点确认流程；一个投影中的旧凭据值或确认令牌不能替代另一个投影的授权，不匹配时在写盘及接受令牌前以 `configCredentialConflict` 拒绝。后台新启动的 `/api/health` 与 `serve-runtime.json` 共享随机非敏感 `instance_id`，启动私密令牌只保存在运行记录且不进入健康响应；健康响应经过严格结构校验，失败输出区分健康格式异常、健康状态异常（HTTP 非 2xx）、连接未就绪、子进程退出与启动超时，只保留经过筛选的原因及必要日志定位信息，不输出原始异常、外来响应字段、凭据、令牌或完整运行记录。从 Popen 起至成功结果写出并刷新、日志关闭、健康轮询及各类中断的所有失败路径统一受保护：只回收本次启动拥有的子进程/运行记录，绝不停止合法复用的服务，清理未确认时以受控文本明确报告，并保留原异常或中断以及经脱敏的清理失败信息；Windows taskkill 非零且无法确认后代退出时报告清理未确认；Windows 监听独占绑定端口以避免重复监听与误认响应者。测试兜底只捕获本次 serve 启动句柄与私有令牌，区分已退出、仍存活和身份无法确认且不向非自有 PID 发送信号，清理失败会明确报告；夹具中断附注只保留清理异常类型与受控 pid/未确认诊断，不附加未经筛选的清理异常原文。

Key 留空或只输入普通空格表示沿用当前凭据。去除首尾普通空格后，新 Key 必须是 1 至 4096 个可见 ASCII 字符，不能含空格。格式不符时返回 `invalidKey` 并保留原文件。当前生效的 Key 格式无效时无法生图。

更换地址时，请核对页面显示的凭据来源（`key_source` 和 `key_origin`）。服务端通过 `key_action` 区分沿用（`keep`）与重填（`refill`），并通过 `authorization` 标明待确认的凭据来源。只有操作、已知来源、来源类型和表单均与勾选时一致，页面才会自动续提一次。

保存期间（含确认续提）无法重新读取配置，读取期间也无法保存。即使读取失败，原先的勾选也会清除。若保存完成前又编辑了表单，请先复制尚未保存的内容，再重新读取。

保存响应被截断、丢失，或成功快照缺少凭据来源、警告列表、有效版本格式等必要字段时，都视为结果不明：网页会先清除勾选、停止提交任务并自动核对一次，核对失败后请点击“重新读取配置”。无法签发版本的受阻配置与可用快照分开判定。服务端等正在执行的写入结束，再使待核实的旧版本失效，避免迟到的请求覆盖已核对的配置。其他页面若仍持有旧版本，也需重新读取。

网页在上传参考图前记录配置版本。上传期间若配置改变或仍待核实，任务会停止。确认当前设置后请重新提交。使用 HTTP 接口时，可在生图或改写请求中携带 `config_version`，版本不符会收到 HTTP 409 `configurationChanged`。

Studio 按文件赋值顺序检查公开字段。引用保留读取当时的值。对于 `SN_IMAGE_GEN_API_KEY`、`SENSENOVA_API_KEY` 和 `SN_API_KEY`，各字段最终文件赋值引用的进程变量均受保护，即使生图选用了其他字段或进程值。较早的赋值若展开后与该字段当前有效的非空凭据或实际选用的图像 Key 相同，其来源也受保护。比较使用拼接后的完整值。其他私有字段只与本字段的有效凭据比较。未实际读取的变量及被不同值覆盖的无关登录变量仍可供 Agent 使用。被阻断的快照若自身引用了从未确认过的别名——包括公开字段引用与被遮蔽私有字段的来源——将拒绝产出代理或终端环境，排队中的改写任务按失败关闭处理，而不是以未过滤变量启动 ACP。每次启动 ACP 前都会按当前发现规则重新核实配置源，排队任务因此能识别父转子目录或子转父目录的来源切换；发现不可读或冲突时同样拒绝启动（`configDiscoveryConflict`）。

ACP 及任务终端在服务运行期间持续排除已确认的凭据别名。首次读取和热重载都会同时检查本次与此前确认的来源。只要受保护的进程变量仍保有原值，实际生效的公开字段就不能引用它。遇到此类引用，配置和健康接口不返回该值或配置版本，保存返回 `privateConfigReference`。移除引用或更改原值后可重新读取。被拒绝的配置不会登记新来源。

地址、模型和协议不得直接或间接引用凭据或启动令牌，包括 Base 声明的聊天、文本和视觉私有凭据（`SN_CHAT_API_KEY` / `SN_TEXT_API_KEY` / `SN_VISION_API_KEY`）、其直接或多级上游别名，以及被误用作凭据来源的公开字段；热重载后仍保有原值的已确认进程凭据来源同样受保护。即使存在临时环境变量覆盖，Studio 也会阻止生图和保存：`POST /api/config` 返回 HTTP 400 `privateConfigReference`，而生图/改写提交因配置被阻断返回 HTTP 412 `configureBeforeUse`。请在配置文件中移除相应引用后重新读取。

## 启动与日常使用

所有脚本路径使用绝对路径（Windows PowerShell）：

```powershell
& $py -B -X utf8 "<studio.py 绝对路径>" doctor --env-file "<.env 绝对路径>"
& $py -B -X utf8 "<catalog.py 绝对路径>" validate
& $py -B -X utf8 "<studio.py 绝对路径>" serve --background --language zh-CN --port 4318 --env-file "<.env 绝对路径>" --data-dir "<数据目录绝对路径>"
```

- 加 `--harness codex`（或 `claude`/`hermes`）开启 ACP 改写；不加 `--harness` 时改写不可用，直接生图可用。打开返回的完整回环 URL（含语言查询参数，`--language` 可选 `zh-CN`、`en`、`auto`）。前台运行去掉 `--background`，用 Ctrl+C 停止。
- 参考图上限全链路统一为 **5 张**（服务端强制，网页从 `/api/health` 读取）。超过 5 张的旧草稿恢复时完整保留全部图片、不静默截断，显示超限提示并阻止提交，直到手动删减到 5 张以内。案例最少输入张数（`requiredInputs`）与图片角色、顺序校验照常生效。
- **0 张图（文生图）**：使用 `2k`（默认）或 `4k` 尺寸与 `--aspect-ratio`（`auto` 按案例宽高推导，缺宽高时用 `1:1`；`1:3`–`3:1` 内的 `W:H` 比例映射到最近的官方 2K/4K 尺寸桶）。可选 `negative_prompt` 仅在文生图时以 `Avoid:` 追加。**1–5 张图（改图）**：使用 `--image-size auto`、不传 `--aspect-ratio`；网页在改图时禁用比例和尺寸选项并说明尺寸与比例跟随第 1 张参考图。
- Studio 通过 UTF-8 `--prompt-path` 原样传递提示词（保留换行、中文与 JSON），发送 `prompt_extend=false`、`watermark=false`、`self_correction=true`、`response_format=b64_json`，并固定 `--no-retry`（生图另加 `--no-fallback`），每个任务最多向模型发一次 POST。任何 Runner 子进程启动前（直接命令行、网页提交、ACP 改写后生图）都会校验实际生效配置：必须为 `sensenova` 协议、U1.6 系列模型、合法 Base URL（含端口解析校验：非数字、越界、`0`、空端口和错误 IPv6 括号均拒绝）、具备凭据和共享图像依赖，否则任务以稳定且已脱敏的错误失败、零次模型请求；绝不把不兼容协议强制替换为 `sensenova`。后台复用端口仅在本地 API 契约版本（当前 `api_version` 6）、`VERSION` 实现版本、harness 启动 ID、`explicit_env_file` 来源模式（字段缺失按不匹配处理）、`env_file`、`save_target`、`data_dir` 和启动工作目录全部一致，且 `serve-runtime.json` 中的公开 `instance_id` 与健康响应一致并记录该端口存活进程身份（PID/启动时间）时进行；缺少匹配运行记录的旧版或外来响应一律拒绝且不停掉对方服务；自动发现场景下后台子进程在相同启动目录重新发现 `.env`，启动器不注入显式文件或 `SN_ENV_FILE`；新启动额外核对公开实例标识、一次性启动令牌与运行时记录的进程创建身份以排除同端口其他实例抢先响应，失败只停止本次启动且归属已核实的子进程。配置变更不会把已提交任务静默发往新端点：提交时记录配置指纹（Key 仅以哈希留存），真正调度时在配置锁内取一次不可变执行快照用于指纹核对、预检、脱敏与子进程环境（全部同一版本），之后文件或别名变化不能改投；发现变更即以 `configurationChanged` 停止并要求重新提交。
- 任务与结果资产保存在 `--data-dir`（默认 `~/.cache/sn-image-studio/<端口>/`），刷新或重开网页即可恢复预览与历史，不会重复生图。严禁用 `sn_task_files.py` 清理 `--data-dir` 或整座资产库。网页“下载”按钮保持浏览器下载原语义。

## 超时、退出码、错误码与升级

调用 `serve --background` 时，仅当退出码为 0 且标准输出只有一条完整的 `status` 为 `ok` 的 JSON 结果时才算成功。若中断或退出码非零，请忽略标准输出。标准输出写入或刷新失败时，请从标准错误查看原始启动错误码和清理警告。服务已就绪但结果输出失败时，错误码为 `launchOutputFailed`。Studio 只回收本次新启动的实例，复用的服务继续运行。

| 信号 / 错误码 | 含义与处理 |
| --- | --- |
| `studio.py doctor` 退出码 `0` / `2` / `1` | `0` 配置与本地依赖就绪；`2` 缺图像配置或所选 harness 的 ACP 条件；`1` 启动错误。 |
| Runner 退出码 `3`（任务错误码 `updateRequired`） | 仓库更新策略要求先升级技能包（可能没有 JSON 输出）。展示脱敏原因且不发生计费请求；按[更新说明](../INSTALL_CN.md#更新已安装技能)处理。 |
| 超时（`imageTimeout` 或 timeout 提示） | Runner HTTP `--timeout` 为 900 秒，外层进程上限 1200 秒、回执等待 1260 秒、Agent 默认 1800 秒。超时后服务端结果可能未确认：先查原任务记录，绝不自动重发。 |
| `tooManyInputImages`（400） | 输入图超过 5 张；删减后作为新任务提交。 |
| `requiredImages` / `caseUpdated` / `duplicateTaskId` | 未达到案例最少输入数（400）/ 案例已更新（400）/ 同一请求 ID 携带不同内容（409）。完全相同的重复提交直接返回原任务，不再 POST。 |
| `configureAgent` / `agentNoResult` | 未配置可用 ACP harness 或 SDK（直接生图仍可用）/ Agent 未调用 `execute_task.py` 提交结果即结束（零次模型请求）。 |
| `keyOverriddenByProcess` / `baseURLOverriddenByProcess` / `modelOverriddenByProcess`（400） | 进程变量会遮蔽你正在保存的值，文件未写入；先删除遮蔽变量（如 `Remove-Item Env:SN_IMAGE_GEN_API_KEY`）再保存。 |
| `childKeyRequired`（400） | 留空保存会丢失当前凭据或改变其来源/生效值（例如静默回退到进程环境提供的共享凭据，即使同值但来源改变）；请明确填写保存后实际生效的新 Key，或清除接管凭据的进程变量。 |
| `saveTargetConflict`（400） | 保存目标指向受保护的父配置、父配置来源与已存在的子保存目标并存、含符号链接/目录联接或多硬链接、在配置发现后才出现（即使是新建的空子 `.env`）、被并发修改/删除，或在发布前发生变化；已阻止覆盖并保留原文件，请重新读取配置后重试。 |
| `configCredentialConflict`（400） | 留空保存的凭据、来源或端点在进程覆盖、父目录继承或长期环境视图中不一致，或显式填写的新 Key 在任一保留/撤销/空值环境投影中可能被发往其他、回退或默认端点；已拒绝并保留原文件。请清除相关临时进程变量并重新读取配置后再保存。 |
| `configReadFailed`（400） | 来源或保存目标存在但无法可靠读取（含非 UTF-8 文本；或保存/发布前校验读取失败）；不会签发配置版本，也不会写入或替换文件，且错误脱敏不再二次读取失败文件。请检查文件权限与 UTF-8 内容后重试。 |
| `endpointKeyConfirm`（400） | 端点变更且复用已有凭据。响应含一次性 `confirmation_token` 及实际待授权 `auth_view` 凭据经筛选的非敏感 `authorization` 描述（`source` 与 `origin`，取值为文件或进程）。针对同一授权对象，当前版本第一次确认时，网页在用户明确勾选后允许续提一次；确认令牌绑定实际签发的 `config_version` 令牌，该版本核验轮换或失效后原令牌即作废并要求重新确认；`confirmation_invalid: true` 表示已持有的令牌过期、失效、伪造、重放或目标/版本变化，页面会清勾选与令牌且禁止自动续提；授权对象变化同样会清空旧勾选与令牌并要求重新确认。直接 HTTP 客户端须在重试时携带当前 `endpoint_confirmation_token`。 |
| `configVersionConflict`（409） | 仅用于 `POST /api/config`：保存授权令牌缺少、过期或与表单打开时的 `config_version` 不一致（含保存相关进程环境视图或快照差异）；未写入任何内容。新页面会取得足额时效令牌，不会因复用临期版本而立即失败。请刷新页面或重启旧服务后，点击“重新读取配置”（或 `GET /api/config`）再保存。 |
| `configParseUnverified` / `saveLockUnavailable`（400） | 缺少可用 python-dotenv、配置存在解析错误、重复定义无法保持顺序语义，或无法可靠定位/复核顶层赋值/专用 Key 字段 / 保存锁不可用或等待超时；两者均未写入任何内容且原文件不变。 |
| 任务期 `protocolUnsupported` / `invalidModel` / `invalidBaseURL` / `keyRequired`（400） | 启动前校验拒绝了实际生效配置（含地址原文中嵌入控制字符的情况），未发起任何模型请求；按错误指明的来源修正配置。 |
| `configurationChanged` | 任务携带的配置快照版本与当前快照不符，或任务排队/执行期间端点、凭据、模型发生变更；任务停止而非发往新配置，请重新提交。同一未变快照在保存授权时效到期后仍可提交任务。 |
| `cancelAlreadyGenerating`（409）/ `serviceRestarted` | 生图已提交后拒绝取消 / 服务重启将未完成任务标记为未确认失败；均不自动重试。 |
| `HTTP 401/403`、`HTTP 429`、`HTTP 5xx`、`imageFailed` | 鉴权失败、限流、单次服务端错误，以及非零退出/空或非 JSON/目录外文件/损坏非图片输出。API、`task.json` 与日志均对 Key 和 Bearer 脱敏。 |

后台模式记录返回的 `pid`，空闲时只停止该 Studio 进程（关闭浏览器不会停止后台）。通过 Git 或目录替换升级套件时，原位保留的 `.env`、`sn-image-base/.venv` 和外部 `--data-dir` 数据均不受影响，详见 [INSTALL_CN.md](../INSTALL_CN.md#更新已安装技能)。
