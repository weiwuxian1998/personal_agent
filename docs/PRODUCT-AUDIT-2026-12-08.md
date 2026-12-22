# 产品逻辑问题清单（personal_agent，2026-12-08）

> 范围：只列产品层面的行为问题。技术性能、依赖、环境、代码风格不在内；只有当技术缺陷直接变成用户可感知的行为时才记录。
> 证据标记：**[代码]** 来自仓库文件与行号；**[实测]** 来自本机运行数据（`D:\personal_agent-data` 下的 turns/inbox/task.json/memory 文件）；**[推断]** 由前两者推出、未直接观测到。除特别标注外，「影响」与「建议」属于推断和产品判断，不逐条加标记。
> 分工说明：本文件是问题清单，不做「成熟助理会怎么做」的逐层对照；对照部分由另一份报告承担。

---

## 一页：最要紧的 5 个问题

1. **没有会话维度**：所有入口的消息进同一个 router 上下文，模型看到的输入不带 chat_id / chat_type / sender，回复只认「本批最后一个会话」。影响：同时用两个会话时会串上下文、答错会话；私聊规则无法可靠执行；定时消息、以及未指定会话的网页消息会落到「最后说话的那个人」。
2. **回复不保证发出**：`ReplyUser` 是唯一出口，但系统既不强制、也没有「本轮未发送」兜底。实测 3 个真实用户消息轮一次消息都没发出，其中 2 次模型自认为已经回复。影响：用户看到的是沉默，且无法判断是在处理还是被忽略。
3. **主动推送靠「再转一手」**：`dispatch=worker` 的定时任务结果先回 router，再由 router 手动转发；80/206 个任务的 `chat_id` 为空，转发目标只能落到最后会话。影响：到点没推送、推到错误会话、漏转后也不会告知。
4. **权限确认是模型自证**：需要确认的操作只看模型自己传入的 `confirmed=true`，用户侧没有审批环节；默认写根 workspace 内的写删又不需要确认，Shell 删除还不进回收站。影响：模型可以在「以为用户同意」时执行不可逆操作，事后没有审批痕迹。
5. **记忆注入结构失衡**：清晨只注入 `index.md` + 最新一份 threads；按设计事实应在 28 个 wiki 页里，但这些页完全不在注入层。实测 threads 16 天从 6.4KB 涨到 62KB，index 也写着具体事实。影响：新会话容易忘事或答旧事实，注入越滚越大，用户纠正要等到次日凌晨才可能生效。

---

## 1. 入口与多会话

### 1.1 所有消息共用一个 router 上下文
- 现状：router 固定使用单一 `thread_id="router:main"`（[config.py:130](file:///D:/personal_agent/config.py#L130)，[main_router.py:638-646](file:///D:/personal_agent/main_router.py#L638-L646)），飞书两个会话、网页消息都追加到同一份 messages。**[代码]**
- 影响：两个会话的上下文互相污染；用户在一个会话里说的偏好、隐私、任务进展，会被带到另一个会话的回复里。
- 建议：把「会话」提升为一等公民：router 至少按 chat 维护独立上下文或显式携带会话摘要，回复默认回到消息来源会话。

### 1.2 模型输入里没有会话与发送者标签
- 现状：用户消息在 digest 里只渲染成「用户(hh:mm:ss)：正文」（[bus/envelope.py:146-150](file:///D:/personal_agent/bus/envelope.py#L146-L150)），`chat_id`、`chat_type`、`sender_id` 在 gateway 入队时是有的（[main_gateway.py:590-612](file:///D:/personal_agent/main_gateway.py#L590-L612)），渲染时被丢掉。**[代码]**；实测本机同时存在两个飞书会话（[index.md](file:///D:/personal_agent-data/router/memory/index.md) 自己记录了「消息常来自第二个会话」）。**[实测]**
- 影响：模型无法知道「这条是私聊还是群、是谁说的」，却要在回复里表现得很懂；在多人场景下会把 A 的话当成 B 的。
- 建议：digest 每条用户消息带上会话类型、会话别名和发送者显示名；回复目标也由这些字段推导，而不是靠全局「最后会话」。

### 1.3 一次回复只能选一个会话，且默认取「本批最后一个」
- 现状：每批事件只设一个 `current_chat_id`，取自本批最后一条带 `chat_id` 的事件（用户消息或 worker/system 事件都可能覆盖它，[main_router.py:115-127](file:///D:/personal_agent/main_router.py#L115-L127)，[main_router.py:620-632](file:///D:/personal_agent/main_router.py#L620-L632)）；`ReplyUser` 没有 `chat_id` 参数，只能读这个全局值（[tools/reply.py:128-144](file:///D:/personal_agent/tools/reply.py#L128-L144)）。**[代码]**
- 影响：同一批里若出现两个会话的消息，前一个会话的问题会被合并进后一个会话的回复；用户看到的是「答非所问」或「消失」。抽样 5 天未观测到跨会话同批，但结构上一直允许。**[推断]**
- 建议：`ReplyUser` 显式接收目标会话（或由消息 id 反查），一轮内允许按会话分组回复；禁止「整批共用最后一个 chat_id」。

### 1.4 网页入口其实是「发到最后会话」的镜像
- 现状：网页控制台直接取 router state 里的 `last_chat_id` 作为发送目标（[Overview.tsx:123](file:///D:/personal_agent/ui/web/src/Overview.tsx#L123)），服务端在未带 chat_id 时也回退到同一个值（[protocol_adapter.py:662-677](file:///D:/personal_agent/protocol_adapter.py#L662-L677)），随后把用户原文镜像到该飞书会话（[protocol_adapter.py:690-717](file:///D:/personal_agent/protocol_adapter.py#L690-L717)）。**[代码]**
- 影响：网页不是独立入口，而是「替最后说话的人发飞书」；用户以为在网页私聊，内容可能被镜像到另一个会话（含群）。
- 建议：网页端显式选择目标会话，或给网页建立独立会话；至少不要在无选择时静默套用 `last_chat_id`。

### 1.5 群聊与引用没有产品规则
- 现状：飞书解析只删掉 `@` 占位符，清洗后非空就入队（[channel/feishu.py:177-208](file:///D:/personal_agent/channel/feishu.py#L177-L208)），没有「是否 @ 了机器人」「是否该插话」的判断；引用默认指向本批最后一条用户消息（[tools/reply.py:126-128](file:///D:/personal_agent/tools/reply.py#L126-L128)）。**[代码]**
- 影响：群里每一条能被收到的话都可能触发回答；多人同时说话时，引用会指向最后一个人，看起来像答错人。
- 建议：明确群聊触发条件（@、关键词、被回复），并让引用指向「这条回答真正对应的提问」，而不是批次最后一条。

---

## 2. 派活模型

### 2.1 「自己做还是派 worker」只有提示词，没有可执行边界
- 现状：判断标准写在 router 提示词里（[agents/prompt.py:47-51](file:///D:/personal_agent/agents/prompt.py#L47-L51)），代码里没有步数、耗时、工具类型或成本阈值；router 自己也能读写文件、跑 30 秒以内的命令（[agents/router/graph.py:36-56](file:///D:/personal_agent/agents/router/graph.py#L36-L56)）。**[代码]**
- 影响：同一类任务有时自己干、有时派出去；简单任务被派走会变慢，复杂任务自己干会撑爆上下文或超时。
- 建议：把「何时必须派」变成产品规则（需要外部检索、长命令、批量文件、产物生成、预计多步），并在 router 侧给出可自查的信号，而不是只靠语气提醒。

### 2.2 worker 缺信息时被要求「先猜」，提问又是异步不等待
- 现状：worker 只拿到一段任务描述；提示词一处要求「缺信息时按最保守的假设执行，并在结果里说明」（[agents/prompt.py:125](file:///D:/personal_agent/agents/prompt.py#L125)），另一处又要求「缺信息就回报 router、说明缺什么」（[agents/prompt.py:169](file:///D:/personal_agent/agents/prompt.py#L169)），但没有阻塞式澄清；`SendMessage(kind="ask")` 投递后立即返回，不会等 router 回答（[tools/worker_messages.py:35-70](file:///D:/personal_agent/tools/worker_messages.py#L35-L70)，[agents/prompt.py:150-152](file:///D:/personal_agent/agents/prompt.py#L150-L152)）。**[代码]**
- 影响：worker 可能带着错误假设跑完整条任务，用户最后拿到的是一份方向不对的成果；真正需要澄清时，问题也可能悬空。
- 建议：给派发加「最小信息清单」；把 worker 的提问变成可等待的待确认工单（用户回答后继续同一任务），而不是让 worker 猜完再交。

### 2.3 worker 复用边界在工具层不可见
- 现状：复用规则写得很细（[agents/prompt.py:63-65](file:///D:/personal_agent/agents/prompt.py#L63-L65)），但 `list_sessions` 只返回标题、状态、cwd 等，不返回 `chat_id`、任务类型或「属于哪个会话」（[tools/sessions.py:280-292](file:///D:/personal_agent/tools/sessions.py#L280-L292)）；`chat_id` 只存在 `task.json` 里。**[代码]**
- 影响：router 无法判断一个旧 worker 是不是「这个会话的事」；复用到别的会话的 worker，会把别的任务背景带进来，结果也可能回报到原会话。
- 建议：会话列表显式展示归属会话与任务类型，复用前先做归属校验；跨会话默认新建。

### 2.4 并行派活没有目录隔离保障
- 现状：`general` 的默认 cwd 是 `workspace_root`，`create_session` 只 `mkdir` 传入的 cwd，不自动建任务子目录（[agents/task_kinds.py:139-145](file:///D:/personal_agent/agents/task_kinds.py#L139-L145)，[tools/sessions.py:228-234](file:///D:/personal_agent/tools/sessions.py#L228-L234)）；提示词要求 router 自己挑独立目录（[agents/prompt.py:55](file:///D:/personal_agent/agents/prompt.py#L55)，[agents/prompt.py:68-72](file:///D:/personal_agent/agents/prompt.py#L68-L72)）。实测 169/206 个任务的 cwd 都落在同一个 `workspace_root`。**[代码+实测]**
- 影响：并行任务很容易在同一目录里改写、覆盖、删除彼此的文件；用户看到的是「做完的文件变成另一个任务的内容」。
- 建议：派发时默认生成任务级运行目录（或强制显式 cwd），把「同目录串行」从提示词约定升级为产品约束。

### 2.5 派活失败与卡住没有自动降级
- 现状：`create_session` 只返回 accepted（[tools/sessions.py:271-277](file:///D:/personal_agent/tools/sessions.py#L271-L277)）；进程消失或 15 分钟没心跳才由巡检提醒 router「问用户重试还是放弃」，并且明确不自动重派（[main_gateway.py:852-935](file:///D:/personal_agent/main_gateway.py#L852-L935)，[config.py:196-199](file:///D:/personal_agent/config.py#L196-L199)）。**[代码]**
- 影响：一个 worker 崩掉后，用户要等 15 分钟才知道，还得自己做决定；期间任务没有任何进展，也没有「正在重试」的反馈。
- 建议：按失败类型定义产品降级（可重试的自动重试一次、不可重试的立即告知并给选项），把「15 分钟静默」缩短为用户可接受的上限。

---

## 3. 结果呈现

### 3.1 一轮回复没有条数上限，实测出现 21 条连发
- 现状：提示词要求「一轮最多两条」（[agents/prompt.py:42-44](file:///D:/personal_agent/agents/prompt.py#L42-L44)），代码不限制 `ReplyUser` 调用次数；实测 12-02 21:00 的一个「worker 完成」轮次里，发出了 21 条不同正文（21 个不同 message_id，[turns-2026-12-02.jsonl](file:///D:/personal_agent-data/router/ledger/turns-2026-12-02.jsonl)）。**[代码+实测]**
- 影响：用户会被一次性灌一大串消息，主题混杂、顺序难跟；这正是「刷屏」而不是汇报。
- 建议：按轮次做硬上限和合并策略（同一会话一轮最多 N 条，其余合并成一条摘要或留到下一轮），并把「最终结果」与「过程回执」分开。

### 3.2 附件规则只在工具层，产品层没有「何时给文件」
- 现状：`ReplyUser` 只校验 products 必须是绝对路径、存在（[tools/reply.py:82-108](file:///D:/personal_agent/tools/reply.py#L82-L108)），附件发送失败时降级成「把路径当文本发出去」（[main_gateway.py:163-177](file:///D:/personal_agent/main_gateway.py#L163-L177)）；router 提示词没有「什么情况该发文件、什么情况只给文本」的规则（[agents/prompt.py:40-45](file:///D:/personal_agent/agents/prompt.py#L40-L45)）。**[代码]**
- 影响：同一个「给我一份报告」有时给 HTML 附件、有时只贴文本；附件发送失败时用户收到一条「路径 + 未能作为文件发送」，路径不存在时则直接报错，是否补发取决于模型下一轮是否想起来。
- 建议：把交付形态写成产品规则（报告/表格/图片/代码产物的默认载体），失败时给可操作替代（例如上传到可访问位置或转成文本摘要），而不是把路径丢给用户。

### 3.3 长回答切分与引用不连贯
- 现状：飞书单条按 4000 字切分，只有第一段带引用，其余段用普通发送（[channel/feishu.py:75-103](file:///D:/personal_agent/channel/feishu.py#L75-L103)，[channel/feishu.py:339-374](file:///D:/personal_agent/channel/feishu.py#L339-L374)）。**[代码]**
- 影响：长回答被切成多条后，后续段落脱离原提问上下文；用户在消息流里看到的是一串没有引用关系的片段。
- 建议：长回答优先给「一条摘要 + 一个文件/折叠块」，必须分段时在每段开头保留主题行，并让每段都能独立读懂。

### 3.4 空结果与失败结果的文案由执行层决定
- 现状：worker 没有文本结论时写「（worker 没有产出文本结论…）」（[worker_runner.py:108-111](file:///D:/personal_agent/worker_runner.py#L108-L111)），router 收到的是「完成」措辞（[bus/envelope.py:151-159](file:///D:/personal_agent/bus/envelope.py#L151-L159)），失败状态不在摘要里。**[代码]**
- 影响：失败任务在上下文里看起来像「已完成」，router 可能先报喜再补失败，或者把内部占位话原样转给用户。
- 建议：结果事件携带明确的成功/失败/部分完成状态，摘要按状态渲染；空结果不进入用户可见文案，由 router 给出人话解释。

---

## 4. 记忆

### 4.1 注入层只有 index + 最新 threads，事实页不在上下文里
- 现状：清晨折叠只注入 handoff、`index.md` 和一份最新 threads（[main_router.py:499-590](file:///D:/personal_agent/main_router.py#L499-L590)，[agents/context_budget.py:256-279](file:///D:/personal_agent/agents/context_budget.py#L256-L279)），注入块还写着「以上快照即你的长期记忆，直接据此工作」；按设计事实应放在主题页（本机有 28 个 wiki 页），但这些页不在注入层。**[代码+实测]** 提示词又写着注入「最近几天的 threads 快照」（[agents/prompt.py:93](file:///D:/personal_agent/agents/prompt.py#L93)），与实际只注入一份不一致。**[代码]**
- 影响：新一天的第一条消息最容易「忘事」：模型只看得到索引和事项清单，看不到具体事实；用户会觉得「昨天刚说过，今天又不知道了」。
- 建议：把「回答前先查记忆」写成产品动作（按主题/关键词查页），并在注入层保留最常用事实的短摘要和明确入口，而不是只给页面链接。

### 4.2 index 已违反格式约定，注入层也在整体膨胀
- 现状：提示词要求 index 只做索引、不带具体数字（[agents/prompt.py:216-223](file:///D:/personal_agent/agents/prompt.py#L216-L223)）；实测 index 的「用户是谁」写入了年包、住址等可识别信息，并保留「关键事实速览」，已经违反这条规则。threads 单条未必超限，但开放条目持续累积：从 11-22 的 6.4KB 涨到 12-08 的 62KB，index 为 16.6KB，两者合计约 79KB（UTF-8，约 2.6 万汉字）。**[代码+实测]**
- 影响：每天注入的是近 3 万字的「索引 + 清单」，重点被淹没；而且记忆没有「截至日期/失效」标记，过期条目只能靠下一次整理关闭，越整理越贵，也越难保证「最新一份 = 当前状态」。
- 建议：给注入层设硬性体积与条目上限，事实一律下沉主题页；每夜整理必须做「删除/合并/归档」而不是只追加。

### 4.3 用户纠正要等到凌晨才生效，也没有「忘掉」入口
- 现状：约定 router 白天只写 `notes/`，记忆本体由夜间整理 worker 改写（[agents/prompt.py:100-104](file:///D:/personal_agent/agents/prompt.py#L100-L104)）；冲突处理规则写在整理 worker 的提示词里（以 transcript 为准、新覆旧并注日期，[agents/prompt.py:208](file:///D:/personal_agent/agents/prompt.py#L208)，[agents/prompt.py:229](file:///D:/personal_agent/agents/prompt.py#L229)），router 侧没有「立即修正/遗忘」动作。**[代码]**
- 影响：用户当天说「这个不对，改成…」，在次日整理成功前仍可能按旧偏好回答；用户要求「忘掉这件事」也没有可执行的入口。
- 建议：提供即时的「记住/修正/忘掉」产品动作（至少写入当日 notes 并在下一轮生效），并给用户看到「已按你的纠正更新」。

### 4.4 一夜整理失败，记忆与上下文都停在旧版本
- 现状：只有 marker 为 `status=done` 且日期正好是昨天时才折叠（[main_router.py:518-531](file:///D:/personal_agent/main_router.py#L518-L531)），失败只 warning，不阻断启动（[main_router.py:589-590](file:///D:/personal_agent/main_router.py#L589-L590)）；注入的仍是上一次成功的 threads。**[代码]**
- 影响：整理失败后的第二天，模型会把旧快照当最新状态；用户看到的是「记忆没更新」甚至「按旧计划行事」，而系统没有任何提示。
- 建议：把整理结果做成用户可见的状态（成功/失败/补做中）；失败时在注入层明确标注「记忆截至 X 日」，并保留可回查入口。

### 4.5 记忆与当前事实冲突时，router 侧没有优先级规则
- 现状：整理 worker 的提示词写了「笔记与流水冲突时以流水为准、新覆旧并注日期」（[agents/prompt.py:208](file:///D:/personal_agent/agents/prompt.py#L208)，[agents/prompt.py:229](file:///D:/personal_agent/agents/prompt.py#L229)）；router 侧只有「历史细节不要凭记忆、需要时重新读文件」（[agents/prompt.py:91-96](file:///D:/personal_agent/agents/prompt.py#L91-L96)），没有「注入的记忆与刚查到的当前事实冲突时听谁」的规则。**[代码]**
- 影响：用户刚纠正过的事实与旧 threads 冲突时，模型可能引用旧结论，或者把两者混着说；用户会觉得「它明明记着错的」。
- 建议：明确产品优先级（当前可验证事实 > 注入记忆），冲突时在回复里说明已按当前事实更新，并写入当日 notes 供夜间修正。

---

## 5. 权限与确认

### 5.1 确认由模型自己勾选，用户侧没有审批
- 现状：规则命中 `need_confirm` 后，只要调用方传 `confirmed=true` 就放行（[tools/shell.py:500](file:///D:/personal_agent/tools/shell.py#L500)，[tools/shell.py:719-767](file:///D:/personal_agent/tools/shell.py#L719-L767)）；`pending_approvals` / `approval_log` 表与 Store 方法都在（[store/sqlite.py:130-138](file:///D:/personal_agent/store/sqlite.py#L130-L138)，[store/sqlite.py:723-780](file:///D:/personal_agent/store/sqlite.py#L723-L780)），但业务工具从未调用，只有 `scripts/check_store.py` 的测试在用。**[代码]**
- 影响：「要不要问用户」完全取决于模型是否诚实；模型可以在没有真实同意时自行确认，事后也没有可审计的审批记录。确认本身也只是聊天里的一句话，容易和普通对话混在一起被忽略。
- 建议：把确认外部化：不可逆操作生成待确认项，由用户在会话里点确认后才执行；模型不能自己填确认结果。

### 5.2 默认写根内写删不需要确认，Shell 删除不进回收站
- 现状：本机没有配置 `TOOL_ROOT`，`tool_root_path` 退回 `workspace_root`（[config.py:237-242](file:///D:/personal_agent/config.py#L237-L242)），router 与 worker 的写根都是这个目录（[agents/router/graph.py:39-48](file:///D:/personal_agent/agents/router/graph.py#L39-L48)，[agents/task_kinds.py:69-85](file:///D:/personal_agent/agents/task_kinds.py#L69-L85)）；规则只对系统目录/助手源码做硬拒绝，写根之外才需要确认（[tools/rules.py:812-840](file:///D:/personal_agent/tools/rules.py#L812-L840)）。`DeleteFile` 走回收站，但 `Shell Remove-Item` 是永久删除（[tools/fs.py:657-689](file:///D:/personal_agent/tools/fs.py#L657-L689)）。**[代码]**
- 影响：常规项目文件都在写根内，删除/覆盖会在不被询问的情况下发生；回收站只保护走 `DeleteFile` 的那条路径。
- 建议：按「不可逆」分级：删除/覆盖/移动已有文件默认要确认，并统一走可恢复路径；把「哪些目录绝对不许模型碰」做成用户可见设置。

### 5.3 CUA 全桌面操作没有起始确认或逐动作审批
- 现状：CUA 提示词要求遇到删除、提交、支付、发送、授权时停在安全点交回（[agents/prompt.py:304-306](file:///D:/personal_agent/agents/prompt.py#L304-L306)），但运行时没有代码级闸门；任务一旦派出，鼠标键盘就由模型控制。**[代码]**
- 影响：一句「帮我在群里发一下」可能直接触发真实发送；出错时影响发生在模型之外的软件里，难以撤销。
- 建议：CUA 任务开始前列出「将要操作的应用 + 不可逆动作」，先确认再执行；发送/支付/删除这类动作逐步确认或至少二次确认。

---

## 6. 失败与恢复

### 6.1 真实用户消息也可能「没有回复」
- 现状：一轮结束若没有 `ReplyUser`，只记一条 warning（[main_router.py:836-837](file:///D:/personal_agent/main_router.py#L836-L837)）；实测 3 个用户消息轮零发送：12-02「理想不都是增程吗」、12-08「可以的」「金桂旁边的也可以」，其中两次模型已经生成了「好，等结果回来一并给你」这类内部文本。**[代码+实测]**
- 影响：用户当场看到沉默，不知道是在处理、被忽略还是出错；内部文本用户永远看不到。
- 建议：轮末做「用户消息必须有着落」检查：要么发回执，要么发结果，要么明确告知「这次没处理，原因是…」；内部文本不能当作已回复。

### 6.2 router 模型异常时静默重试，用户无感
- 现状：异常导致进程非零退出，未 ACK 的事件留在 PEL 等下次重放（[main_router.py:842-844](file:///D:/personal_agent/main_router.py#L842-L844)），gateway 只在后台退避重拉，连续失败 5 次后冷却 5 分钟（[main_gateway.py:397-424](file:///D:/personal_agent/main_gateway.py#L397-L424)）。**[代码]**
- 影响：模型/网络故障时用户长时间收不到任何消息，也没有「系统正在重试」的提示；重放成功时又可能一次补发多条。
- 建议：对「本批处理失败」给用户一条可感知的状态（稍后重试/已失败），并限制重放后的单轮回复条数。

### 6.3 硬崩溃的 worker 要等巡检才发现
- 现状：进程被强杀或系统崩溃时不会写 `worker_result`；巡检每 5 分钟扫一次，超过 15 分钟无心跳才提醒（[config.py:196-199](file:///D:/personal_agent/config.py#L196-L199)，[main_gateway.py:852-935](file:///D:/personal_agent/main_gateway.py#L852-L935)）。**[代码]**
- 影响：用户以为任务在跑，实际上早就没了；最快也要十几分钟才收到「疑似卡住」的询问。
- 建议：按任务类型定义「多久没动静就该告知」，并给用户一个可见的任务状态（运行中/无响应/已失败），而不是只靠巡检事后发现。

### 6.4 checkpoint 不可用时静默降级
- 现状：router 没有 Postgres 也能启动，只是「上下文不跨轮保留」（[main_router.py:767-770](file:///D:/personal_agent/main_router.py#L767-L770)）；worker 同样可无 checkpoint 运行（[worker_runner.py:241-256](file:///D:/personal_agent/worker_runner.py#L241-L256)）。**[代码]**
- 影响：系统表面正常，实际上一觉醒来上下文全丢、worker 无法续跑；用户只会觉得「怎么又忘了」。
- 建议：把持久化能力做成用户可见的健康状态；降级时在会话里明确告知「本轮不保留上下文/任务不可恢复」。

### 6.5 上下文到顶时静默折叠，用户不知道细节丢了
- 现状：router 白天原则上不裁剪，只有触到很高的安全预算才被动折叠，「早前的细节可能已经不在」（[agents/prompt.py:92](file:///D:/personal_agent/agents/prompt.py#L92)）；折叠由中间件自动完成，没有面向用户的提示。**[代码]**
- 影响：长对话进行到一半，模型可能突然不记得前面确认过的细节，用户只会觉得「怎么又忘了」，不知道是上下文被折掉了。
- 建议：折叠发生时给一条人话提示（「较早的细节已归档，需要的话我重新查」），并保留可回查入口，而不是让记忆静默蒸发。

---

## 7. 主动性

### 7.1 定时结果需要 router「手动转发」
- 现状：`dispatch=worker` 的任务只把结果写回 router（[main_gateway.py:754-791](file:///D:/personal_agent/main_gateway.py#L754-L791)），真正发给用户仍要 router 调 `ReplyUser`；本机记忆把「dispatch=worker ≠ 用户直收，必须手动转发」写成运维规则（[threads-2026-12-08.md](file:///D:/personal_agent-data/router/memory/threads/threads-2026-12-08.md)）。**[代码+实测]**
- 影响：定时任务是否送达，取决于 router 那一轮是否醒着、是否记得转发；漏转时用户完全无感。
- 建议：给定时任务明确的「投递目标」和「直接送达」能力；至少把「已生成但未送达」做成可见状态。

### 7.2 定时任务没有绑定会话
- 现状：`schedules` 表没有 chat_id 字段（[store/sqlite.py:107-118](file:///D:/personal_agent/store/sqlite.py#L107-L118)），`Schedule` 工具也不接收会话参数（[tools/schedule.py:75-103](file:///D:/personal_agent/tools/schedule.py#L75-L103)）；到点后 worker 的 `TaskSpec.chat_id` 为空。**[代码]**；实测 80/206 个任务的 `chat_id` 为空（含记忆整理与定时直派）。**[实测]**
- 影响：提醒会发给「最后说话的人」，而不是创建任务的人/会话；多会话时天然会推错。
- 建议：创建定时任务时绑定目标会话（默认当前会话），投递失败时明确告知创建者。

### 7.3 调整定时只能「作废重建」
- 现状：`Schedule` 只有 create/list/cancel/pause/resume，没有 update（[tools/schedule.py:88-91](file:///D:/personal_agent/tools/schedule.py#L88-L91)，[tools/schedule.py:150-187](file:///D:/personal_agent/tools/schedule.py#L150-L187)）；本机 threads 把它记录成日常痛点（「Schedule 工具没有 update，改 prompt 只能作废 + 重建」）。**[代码+实测]**
- 影响：改一句口径就要换任务 id、重置下一次运行时间，历史上下文和「这个任务是什么」的连续性都断了。
- 建议：提供「修改任务描述/时间/目标会话」的产品动作，保留 id 与历史；至少让重建变成一次原子操作。

### 7.4 主动打扰没有频率与场景规则
- 现状：本机 active 的定时包括 08:00、08:30、09:00（周一两条）、14:30、21:00，以及 04:00 记忆整理（[schedules 表实测]）；代码里没有静默时段、聚合、同类去重的产品规则。**[实测]**
- 影响：用户在忙时被连续打断；同一主题的多条推送（行情、日报、学习）之间没有优先级，内容级去重又只写在个别任务描述里，重复或近似的内容仍可能连续出现。
- 建议：给主动消息分级（必达/可延后/仅摘要），支持静默时段与合并投递，并把「最近发过什么」做成投递层可查的去重依据。

### 7.5 群聊是否该主动搭话没有判断
- 现状：只要能收到群消息，就会进入同一处理链路（[channel/feishu.py:177-208](file:///D:/personal_agent/channel/feishu.py#L177-L208)），没有「这条是否需要我说话」的产品门槛。**[代码]**；实际能否收到全部群消息取决于飞书权限配置。**[推断]**
- 影响：在群里可能对与自己无关的对话插话，或者把私聊内容带到群里。
- 建议：为群聊定义明确的参与规则（被 @ / 被回复 / 明确点名），其余情况只观察不发言。

---

## 8. 成本与可观测

### 8.1 没有按任务/按天的成本视图
- 现状：每轮 usage、工具耗时都写进 turns 记账（[main_router.py:379-399](file:///D:/personal_agent/main_router.py#L379-L399)，[main_router.py:674-693](file:///D:/personal_agent/main_router.py#L674-L693)），但只有逐轮原始记录，没有面向用户的日/任务成本汇总或预算告警；`TokenUsageReminder` 是把用量提示给模型自己（[agents/middleware.py:472-492](file:///D:/personal_agent/agents/middleware.py#L472-L492)）。**[代码]**
- 影响：用户不知道哪类任务贵、是否失控；只能自己去翻控制台或日志。
- 建议：提供按会话/任务/天的成本摘要与超支提醒，至少让「这次任务花了多少」成为回复的一部分（可配置开关）。

### 8.2 成本主要来自「每轮重发完整上下文」
- 现状：抽样 5 天（12-02、12-05～08）共 130 个 router 轮次、55 个用户提问轮，累计输入 5613 万 token（其中 5135 万命中缓存），平均每个用户提问轮约 100 万输入 token。**[实测]**
- 影响：上下文越长，单轮成本按轮数放大；记忆注入膨胀会直接推高每天的开销。
- 建议：按任务/会话做上下文预算与「只带必要背景」的产品规则；定期评估注入层体积对成本的贡献。

### 8.3 异常只能靠人翻日志发现
- 现状：发送失败会回传 router（[main_gateway.py:179-200](file:///D:/personal_agent/main_gateway.py#L179-L200)），死信写 critical 日志并尽力回传 `send_failed`（[main_gateway.py:247-291](file:///D:/personal_agent/main_gateway.py#L247-L291)），router 连续崩溃只在后台重试；README 的排查方式仍是「看 logs/router-*.log」（[README.md:218](file:///D:/personal_agent/README.md#L218)）。**[代码]**
- 影响：系统坏了但看起来还活着；用户不知道要去看日志，问题可能持续数小时。
- 建议：把「最近一次失败/最近一次成功投递」做成用户可见的健康信号，并在持续失败时主动告知。

### 8.4 turns 记账会重复记录同一回复
- 现状：实测同一 `message_id` 的回复在 turns 里重复出现（12-07、12-08 大量轮次都是成对出现）；同一 mid 说明实际只发出一条，重复来自重复记账或流式回放。**[实测+推断]**
- 影响：事后审计「是否重复发送/是否漏发」时容易误判；也会虚增回复条数，让「一轮最多两条」这类约束看起来更糟。
- 建议：记账按 message_id/工具调用 id 去重，保证「一条发送一条记录」。

---

## 9. 身份与多人

### 9.1 记忆是「一个人」的，没有多人归属
- 现状：设计上明确是单会话个人助理（[MEMORY_DESIGN.md:11](file:///D:/personal_agent/docs/MEMORY_DESIGN.md#L11)），记忆只有一份 index/threads/wiki，没有 user_id 维度；而实际会话里出现「双话事人」的描述（[index.md](file:///D:/personal_agent-data/router/memory/index.md)）。**[代码+实测]**
- 影响：一个 bot 服务多个人时，A 的偏好、持仓、隐私会被用于回答 B；用户无法知道「它记住的是谁」。
- 建议：明确产品定位（单人专属 / 小范围共享），共享场景下按人分区记忆、按人做权限与称呼。

### 9.2 分不清「谁在说话」
- 现状：digest 只渲染正文，`sender_id` 没有进入模型输入（[bus/envelope.py:146-150](file:///D:/personal_agent/bus/envelope.py#L146-L150)），尽管入站消息里是有的（[channel/feishu.py:229-249](file:///D:/personal_agent/channel/feishu.py#L229-L249)）。**[代码]**
- 影响：多人会话里无法区分说话人，称呼、隐私边界、记忆归属都无从执行。
- 建议：注入发送者身份（显示名 + 稳定 id），回复与记忆都按发送者归属。

### 9.3 记忆里的隐私规则没有执行条件
- 现状：本机 index 写着「职业/生活话题只私聊」以及「回在消息来的那个会话」的规则（[index.md](file:///D:/personal_agent-data/router/memory/index.md)），但 digest 没有 chat_type，router 无法判断当前是私聊还是群。**[代码+实测]**
- 影响：用户以为「只私聊」的规则生效了，实际可能在群里被回答；这是最容易造成真实隐私事故的一类。
- 建议：把「话题-会话类型」的约束变成产品规则（例如私密主题在群聊里拒答并提示转到私聊），而不是只写在记忆里靠模型自觉。

### 9.4 网页端的身份是固定值
- 现状：网页消息固定 `sender_id="web-ui"`、`chat_type="p2p"`（[protocol_adapter.py:700-715](file:///D:/personal_agent/protocol_adapter.py#L700-L715)），控制台与文件接口没有鉴权、只靠绑定 127.0.0.1（[README.md:148](file:///D:/personal_agent/README.md#L148)）。**[代码]**
- 影响：多人共用一台机器/控制台时，系统无法区分是谁在网页上下指令，记忆与权限也无法按人执行。
- 建议：如果网页是正式入口，至少引入本地身份选择或访问控制；否则明确它是「单机个人控制台」，不承担多人身份。

---

## 如果只改三件事

1. **把会话做成产品对象：输入带会话与发送者，输出显式指定会话。**
   理由：一次修好串台、私聊进群、定时/网页发错人这三类高频且高风险问题；改动集中在 digest 与 `ReplyUser` 的契约上，性价比最高。
2. **给回复加「送达闭环」：用户消息必须有回执或结果，未发送要可见。**
   理由：实测已出现「模型自认为回复了、用户什么也没收到」；这是信任问题，修复成本低（轮末检查 + 兜底提示），收益立刻可见。
3. **收敛记忆注入：index 只做索引、事实下沉页面，并给用户「立即纠正/忘掉」的入口。**
   理由：threads 16 天涨了近 10 倍、index 夹带事实，已经直接推高每天的注入成本并导致答旧事实；这是每天都在发生的慢性损耗，越早收敛越省。

> 权限确认（第 5 节）不在这三件里，但它属于「一次发生就无法补救」的类别：如果近期会放开更多真实写操作或 CUA，建议把它作为紧随其后的第 4 件。