# Skydive 与 Freefall 调研：它们各自是什么、核心机制是什么、哪些设计值得借鉴

> 调研日期：2026-12-17｜只读调研，未修改任何代码｜代码基线：`b2d7c9a`
>
> 证据分级：
> - **【官方】** OpenAI 官方页面 / 系统卡 / 官方 X 账号
> - **【自述】** Freefall 项目 README / 官网（第一方，但不是第三方验证）
> - **【媒体】** 二手报道或测评
> - **【代码】** 本仓库 `D:\personal_agent` 的实际实现（行号对应当前工作树）
>
> 范围：两个产品本质上都是"用语音/文字操作电脑"，本报告**不讨论 CUA（纯视觉桌面/浏览器操作）与本机器人的对照**。
> 只讨论能迁移到"文本助手 + router/worker"的那部分设计。

---

## 0. 先纠正两个名字

| 名称 | 实际是什么 | 谁做的 | 形态 | 时间 |
|---|---|---|---|---|
| **Skydive** | ChatGPT macOS 桌面端里的"语音/打字实时操作电脑"功能 | **OpenAI** | 闭源产品功能（不是新模型、不是独立 App） | 2026-12-14 |
| **Freefall** | macOS 菜单栏 App + Python 后端，Skydive 的开源平替 | **个人开发者 Walid Boulanouar** | MIT 开源项目，托管在 GitHub | 2026-12-14（Skydive 发布当天） |

**"GitHub 推出的 Freefall"不成立。** 反复检索没有发现 GitHub 官方发布过同名产品；GitHub 在这个事件里只是托管平台。所有一手材料（仓库、官网 `freefall.run`、安装包）都指向个人开发者。这一点必须写清楚，否则会把"社区项目"误读成"平台战略"。

时间差异说明：官方 blog 标注 December 14, 2026（美西时间），中文媒体按北京时间写成 12 月 15 日，指的是同一件事。

---

## 1. Skydive 是什么

### 1.1 一句话

Skydive 不是更强的模型，而是一个**新的交互层**：在 ChatGPT macOS 桌面 App 里，你说（或打字），它实时看着你的屏幕，在你的应用里点击、输入、导航；官方称比原有的 computer use 快 10 倍以上。

### 1.2 官方发布信息

| 项 | 官方说明 |
|---|---|
| 发布 | 2026-12-14，OpenAI |
| 形态 | ChatGPT macOS 桌面 App 内的功能，入口在左下角图标 |
| 输入 | 语音或打字，同一会话可切换 |
| 输出 | 在应用里点击/输入/导航；屏幕上叠加文字、绘图、圈注（例如圈出"该点这里"） |
| 平台 | 首发 macOS；Windows 与 EEA/UK/CH 地区"soon" |
| 资格 | Pro 用户（EEA、英国、瑞士之外）+ Business Premium（全球） |
| 速度 | 比原有 computer use 快 **10× 以上**；响应时间 **17×**（Default）/ **26×**（Fastest） |
| 任务指标 | OSWorld 2.1：约 **2 分钟/任务**，此前 11 分钟；准确率相近；人类中位 1.6 小时 |
| 档位 | Default 全员可用；Fastest 仅 Pro 500 |
| 计费 | 占用 ChatGPT / Codex 额度，**听的时候也算**：Pro 100 5h/周、Pro 200 10h/周、Pro 500 Default 25h/周、Pro 500 Fastest 2.7h/周、Business Premium 5h/周 |
| 终止 | 屏幕停止按钮、**Esc 按两次**、或同一快捷键 |
| 隐私 | 不保存屏幕图像/视频/麦克风音频；安全标记时可能保留转写、屏幕文本摘要、动作记录 |
| 限制 | 仍要等应用/网页响应，慢页面会拖慢它 |

### 1.3 官方给出的核心机制（只有这些是一手）

1. **连续视频流替代"截图—发送—再截图"**：模型看到整个桌面，动作执行过程中也能看到变化，因此获得"时间流逝"的理解；官方原话是"rebuilt every part of our computer use implementation from the ground up"。
2. **语音直接以 audio tokens 入模**：跳过"语音转文字再送模型"的一跳。
3. **边说边开工**：你还在描述完整请求时，它已经开始做第一步。
4. **速度与成本分档**：Default / Fastest 两档，Fastest 更贵、额度更少。
5. **实时安全栈**：在它"即将说/即将做"时检查，可疑就拦截；**用户输入始终优先于 agent 输入**（动鼠标即可接管）；发消息、永久删除这类动作会暂停几秒等确认。
6. **屏幕叠加层**：用文字、绘图、圈注和用户沟通，而不只靠语音回合。

### 1.4 它的设计重心（我的归纳，不是官方措辞）

- 把"感知—决策—执行—监督"从**串行回合**改成**并行流**：延迟不是靠更快的模型，而是靠去掉"看一眼—想一下—再看一眼"的往返。
- **监督必须前置**：动作发生在毫秒级，安全判断只能在执行前做，不能事后审计。
- **人必须永远能接管**：机器速度快于人，所以"打断"要设计成一等公民（Esc×2、动鼠标）。
- **连续流很贵**：所以按时间计费、分档、把"听"也算进成本。
- 它卖的是**界面**，不是模型能力；模型只是被嵌进这个界面。

### 1.5 官方没说、媒体在猜的

| 说法 | 级别 | 判定 |
|---|---|---|
| 内部是不是多模型/多智能体 | 官方未披露 | 无一手证据，不能当事实 |
| "对标初代 iPhone，改变人使用电脑的方式" | 媒体修辞 | 观点，不是产品事实 |
| 由 GPT-6.1 Terra 驱动 | 官方系统卡附录 | 可采信（Terra 是 GPT-6 家族中偏快、偏 computer use 的型号） |
| 欧洲/Windows 具体时间 | 官方只说 soon | 未知 |
| "每周只能用 2.7 小时" | 官方额度表 | 属实，但这是 Pro 500 的 Fastest 档，不是所有档位 |

---

## 2. Freefall 是什么

### 2.1 身份

| 项 | 说明 |
|---|---|
| 作者 | Walid Boulanouar（个人，法国开发者） |
| 协议 | MIT |
| 平台 | macOS 14+；Linux/Windows 在 README 中写的是 planned（媒体说"已有实验版"，以 README 为准） |
| 形态 | 菜单栏 App（Swift）+ Python brain；也可纯命令行运行 |
| 定位 | 自述 "The #1 open-source alternative to OpenAI Skydive"（**自我定位**，不是第三方排名） |
| 模型 | 任意：OpenAI / Anthropic / Gemini / OpenRouter / Ollama / LM Studio / vLLM / 任意 OpenAI 兼容；也可复用已登录的 Codex CLI 订阅 |
| 与 Skydive 的关系 | 发布当天出现的开源平替；作者称用 Skydive 辅助逆向、约 30 分钟做出初版（作者自述，媒体转述） |

### 2.2 项目自述的机制（一手）

**执行模型**
- Planner 模型**一行写一条命令**（`click` / `type` / `press` / `drag` / `scroll` …），每行写完整就立刻执行，不等整个计划写完。
- 常见动作有**命令语法短路**：滚动、切 tab、缩放、`press cmd+t`、`click`、`type hello`、`open Safari`、`again` 等，约 1ms 内执行，**不调用模型**。

**决策模型（快慢双脑）**
- 大模型只做规划；"是不是在对我说话 / 这一步做完没有 / 这个动作有没有风险 / 计划是否过期"这四类**有界问题**交给一个快决策模型。
- 决策后端是 typed 接口，可换：OpenAI Decisions、任意厂商的结构化输出、TypeSafe、**离线启发式**。

**权限模型**
- 所有命令都经过**同一个 safety gate**（规则、风险、确认），再做执行。
- 默认**不生效**：命令行默认 dry-run，必须显式 `--live`；App 默认 Background 模式；还有 Dry-run / Background / Drive / Guide 四种模式（Guide 只讲解、指位置、画出来，不动手）。
- 发送消息、删除、付款、输入密码四类动作前要确认。
- **Esc 一秒内按两次**停止一切；碰鼠标或键盘就暂停。

**状态管理**
- 屏幕只发**变化的帧**（ScreenCaptureKit，降采样、带时间戳、多显示器）。
- 语音用**部分转写**：一边说一边判断请求是否已经完整，完整就开工。
- 每个 app 可写 notes（最多 10 个 app、每个 5 条），**只在该 app 是目标或在前台时才随请求发送**，存在 `~/.freefall/app-notes.json`。

**可观测与可替换**
- **六时钟**：observation / transport / inference / dispatch / app response / feedback，每次动作写本地 JSONL；`freefall replay` 打表，`freefall bench` 测延迟。
- 无厂商 SDK，每个适配器都是薄 HTTP 客户端；`vendor:model` 一个字符串换模型。
- 自带 MCP server 和 brain server（本地 WebSocket），方便别的 agent 复用同一套安全闸门。

### 2.3 它的设计重心（我的归纳）

- **把延迟拆成可以分别优化的段**：捕获、传输、推理、派发、应用响应、反馈各自计时，各自优化；不是笼统"让模型快一点"。
- **把判断从规划里拆出来**：是非题便宜、可缓存、可换小模型甚至规则；规划才用大模型。
- **把权限做成一个关口 + 默认关闭**：不是分散在每个动作里各写一套。
- **一切可替换、可回放**：模型可换、决策后端可换、动作可复现、延迟可测量。

### 2.4 媒体与社区说法（与一手材料区分）

| 说法 | 级别 | 判定 |
|---|---|---|
| 30 分钟做出初版，用 Skydive 自己逆向自己 | 作者自述 + 媒体转述 | 有戏剧性，但不影响机制判断；未独立验证 |
| 用 Astra 6.3 和 Fable 5.2 构建 | 作者自述 | 未验证 |
| Star 数 6.3k / 18.3k / 23k | 媒体不同时点 | 只能当热度参考，数字互相矛盾 |
| 支持 macOS 26+ | 媒体 | 与 README 的 macOS 14+ 冲突，以 README 为准 |
| Windows/Linux 已有实验版 | 媒体 | 与 README 的 planned 冲突，以 README 为准 |
| "零遥测" | 媒体 | README 未见明确表述，标为未验证 |
| 决策 736ms vs 常规首字 2619ms | 第三方测评 | 不可复现，仅作量级参考 |

---

## 3. 从它们的设计里提炼出的 8 个原语

先给骨架，再逐个对照。判断标准只有一条：**这个原语解决的问题，在本机器人里是否真实存在？**

| # | 原语 | Skydive | Freefall | 本质 |
|---|---|---|---|---|
| A | 连续感知 | 整个桌面的实时视频流 | 变化才发帧 | 把"看"从离散请求变成持续输入 |
| B | 预测性开工 | 没说完就开始第一步 | 部分转写判断请求已完整即开工 | 用重叠隐藏延迟 |
| C | 判断外置 | 未公开（安全栈实时判断） | 四类有界问题交给快决策模型 | 让大模型只做规划 |
| D | 单一闸门 | 实时安全栈，动作前拦截 | 所有命令过同一 safety gate | 权限集中、执行前生效 |
| E | 默认不生效 / 分档 | 速度与时长分档计费 | dry-run 默认、`--live` 才动 | 让不可逆风险与成本显性 |
| F | 随时打断 | 动鼠标即接管 | Esc×2、碰键鼠暂停 | 人始终优先 |
| G | 分阶段计时 | 官方只给端到端指标 | 六时钟 + JSONL + replay | 延迟可拆、可回放 |
| H | 可替换后端 | 不适用（闭源单一供应商） | `vendor:model` + 薄适配器 | 换模型不改架构 |

### 3.1 A 连续感知：它们为什么要"流"，你需不需要

**它们怎么做**
Skydive 把"截屏→发模型→等结果→再截屏"的串行循环换成持续视频流，模型在动作执行期间也能看到屏幕变化；Freefall 用"画面变化才发帧"降低带宽，再用时间戳保留时序。

**为什么这么做**
视觉操作里，每一次"再看一眼"都是一次网络往返，任务越长，串行往返的复利越可怕。连续流是把 N 次往返压成 1 条长连接。

**你这边有没有对应位置**
有，而且已经同构：你的输入侧是**事件推送**而不是轮询——gateway 收消息后 `XADD` 到 Redis Streams，router 用消费者组消费（[README.md:8-23](../README.md#L8-L23)）；worker 的结果、进度、提问也以事件回到 router（[main_router.py:142-159](../main_router.py#L142-L159)）。真正还在轮询的只有控制面：worker 每 0.3s 读 `stop_key`（[agents/worker/control.py:60-93](../agents/worker/control.py#L60-L93)）、gateway 每 300s 巡检一次任务（[main_gateway.py:852-889](../main_gateway.py#L852-L889)）。

**判断：不需要迁移。**
文本消息没有"每秒 30 帧"的约束；把事件变成连续流只会增加无效唤醒和成本。控制面的 0.3s / 300s 是合理量级。唯一值得确认的是批处理窗口（200ms、最多 10 条，[config.py:133-134](../config.py#L133-L134)）是否与真实消息节奏匹配——这是调参，不是机制。

> 不要把"连续/流式"本身当成先进。它们流式是因为视觉帧高频且必须实时；你的瓶颈不在感知，而在判断与派发。

### 3.2 B 预测性开工：能不能"边理解边做"

**它们怎么做**
Skydive 在你还在描述时就开始第一步；Freefall 用部分转写判断"请求已经完整"，然后立刻开工。

**为什么这么做**
用户表达意图的时间和机器执行的时间可以重叠，感知上就"快"了。

**你这边有没有对应位置**
有半个：你的 router 被要求"先回执、再派发"（[agents/prompt.py:41-44](../agents/prompt.py#L41-L44)），也就是先给用户一个可见动作，再去干活。这是用**安全的**方式拿到同样的感知收益。

**判断：不迁移"先做后确认"。**
你的执行单元是 worker 任务，提前开工会产生三种真实代价：重复劳动（用户下一句改了需求）、半成品（写了一半的文件/目录）、返工（worker 没有对话历史，改向要重新派发）。"回执先行"已经覆盖了用户等待感。

如果一定要借，只借一条 prompt 级策略：对**可并行的只读子任务**（检索、读日志、查状态）可以在主任务确认前先派；这属于调度习惯，不是机制，收益也有限。

### 3.3 C 判断外置：把"是非题"从主模型里拆出来

**它们怎么做**
Freefall 把四类有界问题（是不是在对我说话 / 这一步完成没有 / 这个动作有没有风险 / 计划是否过期）交给快决策模型，后端可以是结构化输出、专门 API，甚至离线启发式；大模型只负责写计划。Skydive 没有公开这一层，但它的安全栈本质也是高频、有界、必须低延迟的判断（此处为我的推断，非官方）。

**为什么这么做**
有界问题的输出空间小、可类型化、可缓存、可用小模型；把这类问题留在主模型里，等于用最贵的算力做最简单的判断，而且会被长上下文拖慢。

**你这边有没有对应位置**
有，而且位置很明确：router 每次被唤醒，都是**一次主模型调用同时承担**理解事件、决定是否回复、决定自己做还是派 worker、写派发文本、选择带哪些记忆、写汇报（[agents/prompt.py:28-111](../agents/prompt.py#L28-L111)）。策略全部沉淀在 prompt 里，靠文字约束。成本上，router 是高频调用，且带着完整上下文。

**判断：值得做，但只做有界分类，不要外置任务规划。**

可以切的三个有界问题（只处理**非用户事件**）：
1. 这批事件是否值得唤醒主模型（默认：否）；
2. 这条 worker 进度/通知是否值得转告用户（默认：否）；
3. 本轮是否需要回复（默认：否）。

**不要切的**："要不要派 worker""派给谁""任务怎么写"——这些需要任务理解，正是主模型该做的。判定层一旦越界，就会变成"用小模型做规划"，错误代价极高。

**最小形态**
typed decider 接口（输入：事件类型 + 摘要 + 会话状态；输出：布尔/枚举 + 置信度）+ 规则兜底 + 小模型；超时或异常一律落到"沉默"；判定结果落日志，便于回放和调阈值。用户消息永远直达主模型，不经过判定层——这条硬规则能挡住"该回不回"的最坏情况。

这与既有偏好一致：判定层独立小模型、默认沉默、错误代价不对称（插嘴的代价高于不插嘴）。

**收益**
主要是成本与延迟：大多数 worker 进度事件、定时事件、系统通知不需要主模型带着全量上下文跑一轮。**风险**是漏判，所以先只做"跳过唤醒"这种可回退的判断，不要让它改写回复内容。

### 3.4 D 单一执行闸门：权限集中在一处

**它们怎么做**
Freefall 的所有命令，不论哪种模式，都先过同一个 safety gate（规则、风险、确认），再到执行器；确认发生在宿主端，而不是让模型自己决定要不要确认（媒体表述，README 的 safety gate 支持这一点）。Skydive 把安全栈放在"即将说/即将做"之前，实时拦截。

**为什么这么做**
动作一旦发出去就不可逆，拦截点必须唯一、前置、可审计；分散在各个动作里，漏一个就是事故。

**你这边有没有对应位置**
有，但是**分散的**：
- fs 工具靠 `write_roots` 限制写范围（[agents/router/graph.py:38-48](../agents/router/graph.py#L38-L48)）；
- shell 工具靠 `write_roots` + `tools/rules.py` 的 R1–R8 规则（拒绝 / 需确认）在命令执行前判定（[tools/shell.py:496-502](../tools/shell.py#L496-L502)、[tools/rules.py:1-23](../tools/rules.py#L1-L23)）；
- ReplyUser 自己做路径与附件校验（[tools/reply.py:80-108](../tools/reply.py#L80-L108)）；
- 停止是独立通道（[tools/sessions.py:516-578](../tools/sessions.py#L516-L578)）；
- 记忆写入边界只写在 prompt 里，明确"靠纪律不靠强制"（[docs/MEMORY_DESIGN.md:112-119](MEMORY_DESIGN.md#L112-L119)）。

**判断：中期值得，第一步只做审计，不做大改。**

你的风险面是文件与进程，不是鼠标点击；单一闸门对你的价值主要是"策略集中 + 可审计"，而不是"能不能拦住"。所以低成本的第一步是：把所有**副作用事件**（哪个进程、哪个工具、哪个路径、结果如何）统一记一条结构化日志，先让"谁动了什么"可查；策略收口放在第二步。

**不要做**：为了统一闸门去动冻结契约（`config.py`、`contracts.py` 等），或给 fs/shell 做大规模重构。收益不值这个风险。

### 3.5 E 默认不生效与分档成本：把风险和时间显性化

**它们怎么做**
Freefall 命令行默认 dry-run，必须 `--live` 才真的动；App 默认后台模式；还有只讲解不动手的 Guide 模式。Skydive 把速度分成 Default/Fastest，并把"每周能用几小时"直接摆出来。

**为什么这么做**
不可逆动作需要"预览"；连续流很贵，用户必须知道自己在花什么。

**你这边有没有对应位置**
动作是**立即生效**的；成本只回灌给模型（`TokenUsageReminderMiddleware` 把 token 用量写进上下文，[agents/middleware.py:357-382](../agents/middleware.py#L357-L382)），用户和控制台看不到。

**判断：拆成两半。**

- **"默认不生效"不迁移**：聊天助理不能每条消息都先给计划等确认，否则交互退化成审批系统。你的替代品是 StopCommand（事后止损）+ 危险命令确认（事前拦截），够了。
- **"分档"值得**：你的架构天然适合分层——router 高频但只做判断与汇报，worker 低频但要干活，compact 摘要是纯机械劳动。现在**三者共用同一个模型**（[config.py:87-100](../config.py#L87-L100)、[agents/base.py:170-192](../agents/base.py#L170-L192)）。按角色配模型是最直接的降本手段，也顺便解决了"worker 用强模型、router 用快模型"的错配。
  注意 `config.py` 是冻结文件，加字段要走 `docs/ENGINEERING_CONTRACT.md` §11 的变更流程。

**顺便纠正一个事实**：当前代码里**没有"多模型降级链"**，只有一个 `LLM_MODEL`。现有的"降级"都是能力级：视觉不支持时降级为文本（[agents/middleware.py:90-130](../agents/middleware.py#L90-L130)）、Postgres 不可用时降级为无 checkpoint（[main_router.py:769-770](../main_router.py#L769-L770)）、摘要失败降级到下一层压缩（[agents/compact.py:20-26](../agents/compact.py#L20-L26)）、Web 工具未配置时不降级（[tools/web.py:417](../tools/web.py#L417)）。
另外，**Freefall 也没有自动的跨模型故障转移**：它只是"可替换"（换字符串）+ 决策层有离线启发式兜底。"可替换"和"自动降级"是两件事，不要混在一起。

### 3.6 F 随时打断：动作执行中能不能立刻停

**它们怎么做**
Skydive：用户输入永远优先，动鼠标就接管；屏幕按钮 / Esc×2 / 同一快捷键随时停。Freefall：Esc 一秒内按两次停一切，碰鼠标或键盘暂停。

**为什么这么做**
agent 的动作速度远高于人，只有"随时可打断"才能把控制权留在人手里。

**你这边有没有对应位置**
有，但是**分级且不够快**：
- `StopCommand` 第 1 级只写 `stop_key=1`，**允许当前工具跑完**；worker 在下一轮模型调用前才注入收尾指令（[tools/sessions.py:516-564](../tools/sessions.py#L516-L564)、[agents/middleware.py:326-354](../agents/middleware.py#L326-L354)）；
- worker 的停止轮询间隔 0.3s，但只在轮次边界生效（[agents/worker/control.py:71-93](../agents/worker/control.py#L71-L93)）；
- worker 的 Shell 单次超时上限 **600 秒**（[config.py:143-144](../config.py#L143-L144)）；
- 第 3 级才是 `taskkill /F /T`（[tools/sessions.py:566-577](../tools/sessions.py#L566-L577)）。

也就是说：一条正在跑的长命令，用户点停止后，最坏要等 **10 分钟**才有反应。这和你"随时可停"的承诺不一致。

**判断：明确缺口，优先级最高。**

**最小形态**：在现有第 1 级和第 3 级之间加一个"立即中断当前工具"档——终止当前 Shell 子进程树（复用已有的 `taskkill /F /T` + Job Object 双保险，[tools/shell.py:154-232](../tools/shell.py#L154-L232)），然后照常注入收尾指令。默认仍走"允许当前工具跑完"，只有用户明确要"立即停"才升级。这样既保留现有语义，又补上响应性。

router 自己的 Shell 上限是 30 秒（[config.py:143](../config.py#L143)），风险小，不必改。

### 3.7 G 分阶段计时与回放：钱和延迟到底花在哪

**它们怎么做**
Freefall 给每个动作记六个时钟（observation / transport / inference / dispatch / app response / feedback），落本地 JSONL，`replay` 打表、`bench` 测延迟。Skydive 只公开端到端指标（17×/26×、2 分钟 vs 11 分钟），没有分阶段数据。

**为什么这么做**
不拆段就无法判断该优化哪一段；"端到端变快了"不能指导工程决策。

**你这边有没有对应位置**
有基础，但不成体系：
- `turns.jsonl` 已经记了唤醒事件、digest、回复、工具调用及耗时、reasoning、usage、上下文折叠信息（[main_router.py:674-690](../main_router.py#L674-L690)）；
- `context-boundaries.jsonl` 记折叠边界（[agents/middleware.py:193-225](../agents/middleware.py#L193-L225)）；
- 日志里对模型产出、工具结果做了截断记录（[agents/base.py:228-273](../agents/base.py#L228-L273)）。

缺的是**端到端分阶段**：事件入队 → router 启动/唤醒 → 首个 token → 派发 → worker 进程启动 → worker 首个 token → 工具执行 → worker_result → outbox 真正发出。也缺跨轮汇总（一个任务可能横跨很多轮 turn）和一键回放。

**判断：值得，纯增量，不改现有逻辑。**

建议字段（只给 schema，不写代码）：`event_enqueued_at`、`router_started_at`、`first_token_at`、`dispatch_at`、`worker_spawned_at`、`worker_first_token_at`、`worker_finished_at`、`outbox_sent_at`，外加 `tokens{in,out,cache_read}` 和 `model_role`（router/worker/summary）。控制台加一列即可。

**为什么优先**：你有"按需拉起 router + 子进程 + Redis 队列"三段固定开销，现在完全无法量化。先量化，再决定要不要优化——否则任何架构改动都是猜。

### 3.8 H 可替换后端：接口化，而不是适配器化

**它们怎么做**
Freefall 用 `vendor:model` 一个字符串切换模型，每个适配器都是薄 HTTP 客户端、不用厂商 SDK；决策后端同样可换（结构化输出 / 专门 API / 离线规则）。

**为什么这么做**
模型迭代快，绑定一家就会被锁死；把"调用协议"和"业务逻辑"分开，换模型是配置问题，不是重构。

**你这边有没有对应位置**
有，而且已经够用：OpenAI 兼容 + `LLM_BASE_URL` / `LLM_MODEL`（[config.py:87-100](../config.py#L87-L100)），换供应商只改 `.env`。你**不需要**再写一层适配器。

真正值得学的是**接口化**：把"判定"做成一个独立接口（输入事件、输出布尔/枚举），未来可以换小模型、换规则、换本地模型，而不改 router。这与 3.3 是同一件事的两个面。

---

## 4. 你已经比它们强、不需要迁移的部分

这一节的作用是防止"看到新东西就想重构"。

| 能力 | 你的实现 | 它们的情况 | 结论 |
|---|---|---|---|
| 上下文预算与折叠 | router：256k/320k 软硬阈值、保留最近 8 条/40k tokens、不拆 tool 对、最后一条 Human 必留（[agents/context_budget.py:101-131](../agents/context_budget.py#L101-L131)）；夜间按时间戳机械折叠 + 记忆注入（[main_router.py:499-590](../main_router.py#L499-L590)） | 两者都不做长上下文；Skydive 靠连续流保持窗口短，Freefall 靠"一行一执行"避免长计划 | 你更强，无借鉴 |
| 长任务压缩 | worker 三级压缩：L1 零成本截断、L2 批量摘要且复用同一前缀命中 KV cache、L3 全量兜底（[agents/compact.py:1-26](../agents/compact.py#L1-L26)） | 无对应机制 | 你更强，无借鉴 |
| 长期记忆 | `index.md`（≤200 行/≤32KB）+ `threads/` 日快照 + `journal/` + `notes/` + `transcript/` + `ledger/`（[memory/layout.py:21-55](../memory/layout.py#L21-L55)）；夜间整理 worker 产出 handoff，次日启动注入（[agents/prompt.py:174-255](../agents/prompt.py#L174-L255)） | Skydive 明确不持久化；Freefall 只有 app notes，没有跨会话记忆 | 你更强，无借鉴 |
| 子任务生命周期 | `create_session` 派发、`send_message_to_session` 同 task_id 从 checkpoint 恢复、`StopCommand` 三级、worker 每轮心跳、gateway 停滞后提醒（[tools/sessions.py:516-596](../tools/sessions.py#L516-L596)、[main_gateway.py:852-889](../main_gateway.py#L852-L889)） | Freefall 有 task 工具与 Esc 停止，但没有跨进程恢复、没有心跳巡检 | 你更强（除 3.6 的即时性） |
| 时间感 | 唤醒摘要带 `<query_time>` 和每条事件时间戳（[agents/prompt.py:33-38](../agents/prompt.py#L33-L38)） | Skydive 用连续视频流让模型"理解时间流逝" | 等价目标，你已用文本方式实现 |
| 先回执再干活 | prompt 明确"第一条先回执"（[agents/prompt.py:41-44](../agents/prompt.py#L41-L44)） | Skydive 用"没说完就开工" | 目标相同，你用了更安全的方式 |
| 结果必回传 | worker 无论成败都写 `worker_result`（[worker_runner.py:1-7](../worker_runner.py#L1-L7)） | Freefall 是单进程内循环，不存在"回传"问题 | 你的约束更强 |

---

## 5. 如果只做三件事

1. **停止立即生效（P0）**：补"立即中断当前工具"档，长命令期间不再等 10 分钟。改动面小，用户可感知。
2. **有界判定层（P1）**：只做"是否唤醒主模型 / 是否转告 / 是否回复"三个是非题，默认沉默，用户消息绕过。先规则兜底，再换小模型。
3. **端到端分阶段计时（P1）**：把入队→首 token→派发→worker 启动→结果→发出打进 `turns.jsonl`，控制台可见。先量化，再优化。

其余（统一动作闸门、按角色分模型、记忆上下文包、transcript 保留期）等前两件落地后再评估，避免一次动太多。

---

## 6. 不建议迁移

| 项 | 原因 |
|---|---|
| 视频流 / 帧 / 坐标 / 光标 / 屏幕叠加 | CUA 范畴，与文本渠道无关（按要求不展开） |
| 逐行命令流式执行 | 执行单元不同：它是"一条命令"，你是"一个 worker 任务"；LangGraph 的工具循环本身已是逐步执行 |
| 全局 dry-run / 多操作模式 | 聊天助理不能每条消息先审批；你有 StopCommand + 危险命令确认 |
| 自动多模型故障转移 | 它们也没有；Freefall 只有决策层的离线启发式兜底 |
| MCP server | 你目前没有外部 agent 消费方，属于为假想需求加基础设施 |
| 把判定层做成"小模型 planner" | 信息不足时会系统性误判；判定只能做有界分类 |

---

## 7. 事实核对表

| 说法 | 级别 | 判定 |
|---|---|---|
| Skydive 是 OpenAI 于 2026-12-14 发布的 ChatGPT macOS 功能 | 官方 | 确认 |
| 快 10×+，响应 17×/26×，OSWorld 2.1 约 2 分钟 vs 11 分钟 | 官方自测 | 确认是官方口径；不是独立复现 |
| 连续视频流 + 音频 token 直入模型 | 官方 | 确认 |
| 不保存屏幕图像/视频/麦克风音频 | 官方 | 确认；但安全标记时可能保留转写、屏幕文本摘要、动作记录 |
| 仅 macOS，Pro 限 EEA/UK/CH 之外，Business Premium 全球 | 官方 | 确认 |
| Windows 版 | 官方 | "soon"，无时间表 |
| Skydive 内部多模型/多智能体 | 无一手材料 | 未知，不可当事实 |
| Freefall 是 GitHub 官方产品 | 误传 | **错误**；个人项目，GitHub 只是托管 |
| Freefall 30 分钟完成、用 Skydive 逆向、Astra 6.3 + Fable 5.2 | 作者自述 | 未独立验证；不影响机制判断 |
| Freefall Star 6.3k/18.3k/23k | 媒体不同时点 | 互矛盾，只作热度参考 |
| Freefall 支持 macOS 26+ | 媒体 | 与 README 的 macOS 14+ 冲突，以 README 为准 |
| Freefall 已有 Windows/Linux 实验版 | 媒体 | 与 README 的 planned 冲突，以 README 为准 |
| Freefall 零遥测 | 媒体 | README 未见明确表述，未验证 |
| Freefall 决策 736ms vs 2619ms | 第三方测评 | 不可复现，仅量级参考 |

---

## 8. 本次调研的边界

- 没有独立复现任何性能数字；官方指标均为厂商自测。
- 没有安装或运行 Freefall，没有登录试用 Skydive；机制描述来自官方页面与 README。
- Freefall 的 Star 数、构建耗时、使用的模型来自作者自述或媒体转述。
- **没有查 SQLite 库**确认"凌晨 04:00 记忆整理"的定时记录是否存在：代码里没有内置这条调度，`schedules` 表支持 `dispatch=worker` 的定时记录（[store/sqlite.py:484-493](../store/sqlite.py#L484-L493)），prompt 里写了 04:00（[agents/prompt.py:97](../agents/prompt.py#L97)），但是否真的存在依赖运行库。若库中没有这条记录，所谓"每夜自动整理"不会发生——这是本次代码核对发现的**待确认项**，不是本次调研结论。
- 没有修改任何代码、配置或运行进程。

---

## 9. 来源

**官方（一手）**
- [Meet Skydive — OpenAI](https://openai.com/index/meet-skydive/)
- [GPT-6.1 Terra System Card（含 Skydive 附录）](https://deploymentsafety.openai.com/gpt-6-1-terra/skydive)
- [OpenAI 发布公告（X）](https://x.com/OpenAI/status/2132557293476823050)
- [Skydive Help Center](https://help.openai.com/articles/20001745)

**项目（一手）**
- [Freefall GitHub 仓库（README）](https://github.com/walidboulanouar/freefall)
- [Freefall 官网](https://freefall.run)

**媒体 / 社区（二手）**
- [TechCrunch：OpenAI's Skydive offers high-speed voice-controlled computer use](https://techcrunch.com/2026/12/14/openais-skydive-offers-high-speed-voice-controlled-computer-use/)
- [Tech Startups：OpenAI launches Skydive...](https://techstartups.com/2026/12/14/openai-launches-skydive-letting-users-control-their-computers-with-voice-commands-via-chatgpt/)
- [DataCamp：What Is OpenAI Skydive?](https://www.datacamp.com/blog/openai-skydive)
- [Notebookcheck：OpenAI's Skydive gets an open-source rival built in just 30 minutes](https://www.notebookcheck.net/OpenAI-s-Skydive-gets-an-open-source-rival-built-in-just-30-minutes.1481751.0.html)
- [36 氪：OpenAI Skydive 刚发就被逆向](https://36kr.com/p/4114212328785665)
- [IT 之家：OpenAI 推出 Skydive](https://next.ithome.com/archiver/1/041/825.htm)
- [腾讯云：OpenAI Skydive 刚推出 3 天，7 大开源平替硬核拆解](https://cloud.tencent.com/developer/article/2813540)

**代码（本仓库）**
- `agents/prompt.py`、`agents/router/graph.py`、`agents/worker/graph.py`
- `agents/context_budget.py`、`agents/compact.py`、`agents/middleware.py`、`agents/transcript.py`
- `main_router.py`、`main_gateway.py`、`worker_runner.py`、`config.py`
- `tools/sessions.py`、`tools/reply.py`、`tools/shell.py`
- `memory/layout.py`、`store/sqlite.py`

---

## 10. 检索方法（可复现）

- 检索时间：2026-12-17
- 检索词：`OpenAI Skydive`、`openai.com Skydive announcement computer use voice`、`GitHub Freefall`、`Freefall GitHub open source Skydive clone repository`、`"GitHub" 官方 发布 Freefall`、`Freefall walidboulanouar GitHub repo MIT macOS agent Dec 2026`
- 抓取页面：`openai.com/index/meet-skydive/`、`deploymentsafety.openai.com/gpt-6-1-terra/skydive`、`raw.githubusercontent.com/.../freefall/main/README.md`、`freefall.run`、TechStartups 全文
- 取不到全文的页面（TechCrunch、GitHub 仓库页）用检索摘要交叉验证，未把摘要之外的细节写进结论。
