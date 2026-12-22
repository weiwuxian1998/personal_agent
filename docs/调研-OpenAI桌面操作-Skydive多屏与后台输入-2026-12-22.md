# OpenAI 桌面操作产品调研：多屏处理与「后台操作」的真实边界

> 调研日期：2026-12-22｜只读调研，未修改任何代码、配置或现有文档
>
> 证据分级：
> - **【官方】** OpenAI / Anthropic / Apple / Microsoft 的一手页面、发布说明、帮助中心
> - **【官方文档镜像】** 官方文档的中文镜像（原站在本次网络环境下返回 403，正文按镜像读取，已在条目中标注）
> - **【逆向】** 第三方对安装包的静态逆向（字符串、符号、框架导入），不是官方披露，也不等于功能已启用
> - **【评测】** 媒体或创作者的实际使用记录
> - **【未验证】** 没有找到公开依据，或只找到单一二手来源
>
> 范围：只回答「多屏怎么处理」「后台操作/不抢键鼠怎么实现」，以及与其他 CUA 产品的路线对比。**不讨论本仓库实现，也不给迁移建议。**

---

## 0. 一页结论

| 问题 | 结论 | 依据级别 |
|---|---|---|
| 产品到底叫什么 | **Skydive**，不是 "Skyo"；2026-12-14 发布于 ChatGPT macOS 桌面端，2026-12-18 扩展到 Windows | 【官方】 |
| 用户说的「后台、不抢键鼠」是不是 Skydive | **不是。** 这句话对应的是 OpenAI **Codex 的 background computer use**（2026-04-16），以及 Anthropic Claude 桌面端的「background windows」 | 【官方】 |
| Skydive 能跨屏操作吗 | 官方没有专门说明；第三方逆向显示它有 `MultiDisplayComposition`，把多块屏幕合成一帧并支持切屏 | 【逆向】 |
| 多屏时怎么定位元素 | 鼠标所在屏为高清主视图，其余屏为缩略图；模型点缩略图把该屏切为主视图后再精细操作；切屏后有 `DisplayFrameFence` 代际校验，旧坐标的点击会被本地拦截 | 【逆向】 |
| 分辨率和缩放不同怎么对齐 | **未验证。** 官方、逆向材料都没有给出坐标系、缩放或 Retina 对齐的说明 | 【未验证】 |
| 截图走什么通道 | 官方明确是「整个桌面的实时视频流」，即**全桌面连续抓取**，不是按窗口抓图；编码与传输为 H.264 + WebRTC（逆向） | 【官方】+【逆向】 |
| 输入注入用什么机制 | 不是虚拟 HID 设备；逆向显示是 `CGEvent` / `CGEventPointerLock` / `IOHIDPostEvent` 等系统级事件，加上 Accessibility 动作；官方只披露需要「辅助功能 / Device Control and Data Access」权限 | 【逆向】+【官方】 |
| 用户同时用键鼠会怎样 | **抢占式让位**：用户输入优先，移动鼠标即暂停，部分动作可能继续；停止移动后 Skydive 可能重新接管指针。不是排队，也不是无条件直接接管 | 【官方】 |
| 哪些产品真的能后台不抢焦点 | Codex（macOS）、Claude 桌面端（macOS 15+）、Freefall 的 Background 模式、cua-driver；Windows 上 Codex 明确不能后台 | 【官方】/【自述】 |

**一句话**：Skydive 的设计前提是「你和它共用同一块屏幕、同一个焦点」，它优化的是**共处时的响应速度与让位速度**；真正「不抢键鼠」的是另一条产品线（Codex background computer use）和 Anthropic 的桌面端方案。

---

## 1. 先把名字和时间线摆正

### 1.1 Skydive

| 项 | 内容 | 来源 |
|---|---|---|
| 名称 | **Skydive** | [Meet Skydive](https://openai.com/index/meet-skydive/) |
| 发布 | **2026-12-14**（官方 blog 日期） | 同上 |
| 形态 | ChatGPT 桌面 App 内的功能，不是独立 App、不是新模型 | 同上 |
| 模型 | GPT-6.1 Terra（官方在速度对比中点名） | 同上 |
| 平台 | 首发 macOS；**2026-12-18** 官方页面更新「now available in the ChatGPT desktop app for Windows」 | 同上（页面顶部 Update） |
| 系统要求 | macOS 26 或更高 | [Help Center](https://help.openai.com/articles/20001745) |
| 入口 | ChatGPT 侧栏左下角图标；默认快捷键 `Control + Space` | 【官方】 |

官方原话（用于后面所有判断的基准）：

> "Skydive instead sends a live video feed of the **entire desktop** so the model can see the screen continuously, including while actions are running."

> "Skydive will always **prioritize user inputs over agent inputs**, so you can take control at any time by moving your mouse."

> "You can stop and exit Skydive immediately at any time by clicking the on-screen stop button, hitting the **escape key twice**, or using the same keyboard shortcut for starting a session."

### 1.2 为什么会出现 "Skyo" 这个叫法

- 本次检索**没有找到**任何名为 "Skyo" 的 OpenAI 产品页面或发布说明。
- 名字最接近的是 **Sky**：macOS 上的自然语言界面，由 Software Applications Incorporated 开发，**2025-10-23 被 OpenAI 收购**，团队并入 ChatGPT。公告中联合创始人 Ari Weinstein 把它描述为 "an AI experience that **floats over your desktop**"（[收购公告](https://openai.com/index/openai-acquires-software-applications-incorporated/)）。
- 另一条容易被混进来的线：OpenAI **Codex** 在 **2026-04-16** 的更新里推出了 **background computer use**，官方原话是 "seeing, clicking, and typing with its **own cursor**"，"Multiple agents can work on your Mac in parallel, **without interfering with your own work in other apps**"（[Codex for (almost) everything](https://openai.com/index/codex-for-almost-everything/)）。Cua 的逆向文章明确把这项能力归功于「OpenAI 和刚被收购的 former Sky team」（[Cua Blog](https://cua.ai/blog/inside-macos-window-internals)）。

**所以**：用户口中的「Skyo + 后台操作、不抢键鼠」，从能力描述上更接近 **Codex 的 background computer use**（Sky 团队做的），而不是 12 月发布的 Skydive。两个产品同属 OpenAI 桌面端，但设计目标相反：

- Codex background computer use：**多一个光标，在你的后台干活**。
- Skydive：**和你共用同一个光标，边看边干，你一动它就停**。

后文会把这个区别贯穿到底。

---

## 2. Skydive 的多屏 / 多显示器处理

### 2.1 官方口径：只有「整个桌面」，没有多屏细节

能查到的官方表述只有三处，且都不构成多屏规格：

1. 发布页：**"a live video feed of the entire desktop"**（整块桌面）。
2. 帮助中心：**"The Skydive app can only see what you can see on your computer screen at any given moment"**（单数 "screen"）。
3. 帮助中心：**"Skydive opens at the top center of your screen. You can drag it to either top corner."**（悬浮条的位置，与多屏无关）。

**官方没有任何一句说明**：是否支持多显示器、如何选择目标屏、多屏如何缩放、切换虚拟桌面（Spaces）后上下文是否保留。OpenAI 的帮助中心 Skydive 条目里也没有「多显示器」关键词。

这不是我漏查：中文侧的 Windows 版评测也把这点列为「官方没写」的未知项——「『整块桌面的实时视频流』在多屏环境下怎么裁、虚拟桌面切换后上下文是否保留，官方没写」（[Bilibili：Skydive 登陆 Windows](https://www.bilibili.com/opus/1283772652610125825)，【评测】）。

### 2.2 第三方静态逆向：`MultiDisplayComposition`

两份独立的第三方静态分析给出了同一组模块名与行为描述（一份中文、一份日文，均声明基于 `Skydive.app` / `SkydiveHelper.app` / `app.asar` 的静态分析）：

| 机制 | 逆向描述 | 来源 |
|---|---|---|
| `MultiDisplayComposition` | **鼠标所在的屏幕作为高清主视图，其余屏幕缩成侧边缩略图，共同合成一帧。** 模型若判断目标在副屏，可以先点击对应缩略图，把该屏切换成主视图，再执行精细操作 | [51CTO 逆向解析](https://www.51cto.com/article/864148.html)；[Folkbench](https://qiita.com/folkbench/items/81e6852c009d68d6bf92) |
| `DisplayFrameFence` | 切屏时递增「代际」，凡是基于旧代际坐标生成的动作会被判为 `StaleDisplayInput` 并在本地拦截 | 同上 |
| `ComputerUseCore`（AX diff） | 维护结构化无障碍树，对 Electron/Chromium 启用 AX，做标题关联、容器拍平、不可见子树裁剪等精简，只把相对上一版的 diff 给模型 | 同上 |

用工程语言翻译这套做法：

- **跨屏**：支持，但不是「每块屏都全高清」。它把「多屏」降维成「一张拼图」，用分辨率换带宽和视觉 token。
- **定位元素**：主视图负责像素级定位，AX diff 负责控件语义；两者互补。目标在副屏时，先做一次「切主视图」的低成本导航，再定位。
- **时序安全**：切屏会让上一屏的坐标瞬间失效，所以用代际号把「坐标合法但上下文已过期」的动作挡掉。这和「用户介入后丢弃旧计划」是同一类思路。

> 证据边界：以上来自**字符串/符号/框架导入**级别的静态逆向。原报告自己也声明「Findings from strings are evidence that code exists, not proof that a feature is on」（[AY Automate](https://www.ayautomate.com/blog/openai-skydive)）。因此应读作「代码里存在这套机制」，而不是「每个用户都能用上」。

### 2.3 分辨率与缩放不同时怎么对齐

**未验证。** 没有找到任何官方或逆向材料说明：

- 坐标是屏幕点（points）还是像素（pixels）；
- Retina 2x 与普通屏混用时，缩略图与主视图之间如何换算；
- 不同缩放比例（如 1.0 / 1.25 / 1.5）的显示器上，点击坐标如何回投；
- 显示器热插拔、排列变化后是否重建合成帧。

可以确定的只有一点：**它一定做了某种归一化/缩放**，否则无法把多块不同分辨率的屏塞进一帧。但具体算法、误差范围、是否会在缩放屏上点偏，均无公开依据，**不能用推测补齐**。

### 2.4 虚拟桌面（Spaces）与「副屏上的窗口」

**未验证。** 官方帮助中心只描述了单屏上的悬浮条；逆向材料只讲物理显示器的合成，没有讲 macOS Spaces 的切换语义。以下问题都没有答案：

- 目标窗口在另一个 Space 时，Skydive 会不会自动切 Space；
- 切 Space 后，之前的屏幕代际是否整体失效；
- 全屏应用（独立 Space）里如何定位。

中文评测把这条同样列为未知项（见 2.1 的 Bilibili 引用）。

### 2.5 这一节的判断

- **能跨屏**：有较强的第三方逆向证据，但官方未承诺。
- **多屏定位**：主视图 + 缩略图 + 切屏 + 代际校验，是一套能自洽的工程方案。
- **分辨率/缩放对齐**：**未验证**，这是本次调研最大的信息缺口。
- **风险**：如果用户的实际场景是「主屏 4K + 副屏 1080p + 不同缩放」，目前没有任何公开材料能保证点击不偏。

---

## 3. 「后台操作、不和用户抢键盘鼠标」是怎么实现的

### 3.1 先给结论：Skydive 不是后台产品

官方文档里没有任何「后台运行」「不抢焦点」「不移动你的指针」的表述。相反，官方反复强调三件事：

1. **用户输入优先**："Skydive will always prioritize user inputs over agent inputs, so you can take control at any time by moving your mouse."（发布页）
2. **会暂停，但不是全停**："Moving your mouse or typing can pause Skydive, **but some actions may continue**. When you stop moving your mouse, **Skydive may take control of the pointer again**."（帮助中心）
3. **它有自己的光标，但仍在你的屏幕上操作**："Skydive can use **its own cursor** to make the change."（帮助中心）

第 3 句的 "its own cursor" 容易让人误读成「后台虚拟光标」。结合第 2 句看，更准确的解释是：**它会画一个属于自己的光标指示当前操作位置，但指针控制权仍是共享的**——你停下，它可能重新接管系统指针。

### 3.2 截图通道：全桌面连续视频，不是按窗口抓图

| 维度 | 结论 | 依据 |
|---|---|---|
| 抓取范围 | **整个桌面**（entire desktop），不是目标窗口 | 【官方】发布页 |
| 抓取形态 | 连续视频流，而不是「截一张、发一张」的回合制 | 【官方】发布页 |
| 编码/传输 | H.264 视频 + Opus 音频，WebRTC（内嵌 `LiveKitWebRTC.framework`） | 【逆向】51CTO |
| 帧时间戳 | 每帧 H.264 的 SEI 写入采集时刻的 NTP 毫秒时间戳，用于分阶段计时 | 【逆向】51CTO |
| 多屏处理 | 合成为一帧（见第 2 节） | 【逆向】 |
| 是否按窗口抓取 | **没有证据**；官方与逆向都指向整桌面/整显示器合成 | — |

这一点和 Anthropic API 的 computer use 形成鲜明对比：后者是「你的程序返回截图」，可以是整屏、也可以是窗口，完全由实现方决定（见 4.2）。

### 3.3 输入注入：系统级合成事件 + 辅助功能动作

官方只披露了权限，没有披露 API：

- **Screen Recording**：看屏幕、找控件。
- **Accessibility**，在新系统上显示为 **Device Control and Data Access**：点击和输入。
- **Microphone**：可选。

> 帮助中心原文："Your Mac asks for separate permission before Skydive can click and type for you." / "open **Accessibility** or **Device Control and Data Access**"。

在 macOS 上，这组权限是「合成输入事件」和「操作其他 App 的 UI」的前置条件（这是基于权限名称的推断，Apple 未针对 Skydive 说明具体用途）。第三方逆向进一步给出了具体后端：

| 机制 | 用途 | 来源 |
|---|---|---|
| `CGEvent` | 常规窗口的鼠标/键盘事件 | 【逆向】51CTO |
| `CGEventPointerLock` | 指针锁定场景（游戏、全屏应用） | 【逆向】51CTO |
| `IOHIDPostEvent` / `IOHIDManager` | HID 层事件注入与设备状态 | 【逆向】51CTO |
| Accessibility 动作 | 直接对控件执行 AX action（不是坐标点击） | 【逆向】AY Automate / AY Claude |
| `TimedPointerMove` | 按系统 IOHID 指针加速曲线插值相对位移 | 【逆向】51CTO |
| `PeriodSubstitutionGuard` | 自动输入期间临时关闭「连按两下空格变句号」的系统行为 | 【逆向】51CTO |

另一份逆向把输入路径归纳为三条，并提到一个**光标模式设置**：

> "Three input paths: **Quartz events** (including events sent to one app only), **IOKit HID events** and **Accessibility actions**. A setting lets it **take over the system cursor or keep yours parked**."
> —— [AY Claude](https://www.ayclaude.com/guides/skydive-vs-claude-computer-use)，方法标注为 imported symbols and settings strings

同一系列的另一篇文章里还有一句：

> "**System Cursor** lets Skydive take over the Mac pointer. **The other styles keep your pointer parked** while Skydive works."
> —— [AY Automate](https://www.ayautomate.com/blog/openai-skydive)，binary strings

**这几条要谨慎读**：

- 它们说明代码里存在「接管系统光标」和「把你的指针停住、用另一个光标工作」两种模式；
- 但**官方帮助中心只公开了 Action speed（Deliberate / Balanced / Fast）**，没有公开「光标模式」这个设置；
- 因此不能据此断言「Skydive 默认后台、不抢键鼠」。更合理的表述是：**它具备双光标与按应用投递事件的能力，但公开产品口径仍是共享桌面、用户优先**。

### 3.4 用户同时用键鼠时：抢占式让位，不是排队

官方与逆向拼起来，冲突处理是三层：

1. **检测**：`EventTap` 持续监听本地键盘/鼠标（【逆向】51CTO）。
2. **让位**：一旦检测到用户介入，客户端立即释放此前按住的修饰键和鼠标按键，进入短暂静止等待；同时通过 DataChannel 发 `computer.input.nack`（【逆向】51CTO）。
3. **重规划**：云端收到 nack 后丢弃尚未执行的旧指令，等用户操作后的新画面到达再重新规划（【逆向】51CTO）。

对应到官方话术：

- "prioritize user inputs over agent inputs" → 让位；
- "some actions may continue" → 不是硬实时中断，正在执行的动作可能跑完；
- "When you stop moving your mouse, Skydive may take control of the pointer again" → 让位是暂时的，之后会尝试恢复。

**所以不是「排队」**：没有证据显示它会把用户输入和 agent 输入排进同一个队列顺序执行。**也不是「无条件直接接管」**：用户一动就停。准确说法是**抢占式共享**——人优先，机器让位，人停机器续。

### 3.5 用户体验描述（与官方事实分开）

以下来自实际使用者的描述，只作为「体验层」参考，不作为机制证据：

- 有评测观察到 Skydive 在输入框旁显示的是**独立于系统指针的指针形状**，并据此判断那是 Skydive 自己的光标（[AY Automate](https://www.ayautomate.com/blog/openai-skydive)，方法为录制截图对比）。
- 操作手感被描述为「碰一下鼠标它就松手」「点停止或连按两下 Esc 退出」「鼠标速度分慢/均衡/快三档，模型档和光标档拆开」（[腾讯云开发者社区](https://cloud.tencent.cn/developer/article/2810859)，【评测】）。
- 有评测明确指出「光标确实跟得上人说话」，但同时质疑「把鼠标交给它」的信任问题（同上）。

这些描述与官方口径一致：**它是「陪跑型」而不是「交办型」**。中文评测把 Skydive 与旧版 Computer Use 的差别概括为「旧方案是『你去忙，我来做』；Skydive 是『你看着我，我们一起做』」（[Bilibili](https://www.bilibili.com/opus/1283772652610125825)）。

### 3.6 这一节的判断

- **Skydive 没有「后台不抢键鼠」的产品承诺**，它的承诺是「你随时能抢回去」。
- 截图是**全桌面连续视频**，不是按窗口抓取。
- 输入是**系统级合成事件 + AX 动作**，不是虚拟设备驱动；是否需要前台焦点，官方未说明，逆向也未给出结论。
- 冲突处理是**抢占 + 暂停 + 丢弃旧计划**，介于「排队」和「完全接管」之间。
- 「不抢键鼠」的能力确实存在于 OpenAI 体系内，但在 **Codex background computer use**，不在 Skydive。

---

## 4. 横向对比：谁真的有「后台 / 不抢焦点」

### 4.1 总表

| 产品 | 是否后台/不抢焦点 | 感知通道 | 输入通道 | 用户干预时 | 依据级别 |
|---|---|---|---|---|---|
| **OpenAI Skydive** | 否。共享桌面与指针，用户优先 | 整桌面连续视频（H.264/WebRTC） | CGEvent / IOHIDPostEvent / AX 动作（逆向） | 移动鼠标即暂停，部分动作可能继续，之后可能重新接管指针 | 【官方】+【逆向】 |
| **OpenAI Codex background computer use** | **是**，但仅 macOS 支持后台；多个 agent 可并行 | 官方只说「seeing」；具体通道未披露 | 官方只说「its own cursor」；具体 API 未披露 | 官方称不干扰你在其他 App 的工作；Windows 上则接管前台 | 【官方】 |
| **Anthropic Claude 桌面端 computer use（Cowork / Claude Code）** | **是**，macOS 15+ 默认「background windows」 | 截图；按应用授权 | 未披露 | 不接管指针/键盘；你在打字时它通常会等；首次需要全屏时会请求许可 | 【官方】 |
| **Anthropic API computer use** | 不适用（隔离环境） | 你返回的截图（虚拟 X11 显示） | 你的应用实现（VM 内） | 无冲突（不在你的桌面） | 【官方】 |
| **Freefall（开源）** | 有 Background 模式，且为 App 默认模式（自述） | ScreenCaptureKit，只发变化帧，Retina/多屏感知（自述） | 未在 README 展开 | 碰键鼠暂停；Esc×2 停止（自述） | 【自述】 |
| **cua-driver（开源驱动）** | **是**，后台驱动任意 Mac App | AX 树 / 窗口 PNG / 两者（三模式） | AX action + SkyLight `SLEventPostToPid` | 不移动系统光标、不改焦点、不切 Space | 【官方博客】+【代码】 |
| **Windows 通用自动化** | 取决于实现；系统级注入会抢焦点 | 窗口/屏幕截图 | `SendInput`（全局输入流）/ UIA / 窗口消息 | 无统一语义 | 【官方】Microsoft |

### 4.2 四条技术路线

#### 路线 A：共享桌面 + 连续视频（Skydive）

- **感知**：整桌面视频流，模型持续看到变化。
- **执行**：系统级合成事件，作用在真实光标/焦点上。
- **冲突**：用户优先，机器让位。
- **代价**：必须占用你的屏幕和注意力；速度再快，也不能在你做别的事时并行。
- **适合**：你在旁边看着、随时纠偏的任务。

#### 路线 B：按应用后台注入（Codex macOS / Claude 桌面端 / Freefall Background / cua-driver）

- **感知**：按目标应用/窗口取图，或直接读 AX 树。
- **执行**：把事件投递给**特定进程**，或直接调用 AX action；不移动系统光标。
- **冲突**：天然不与用户争抢，因为根本不走全局输入流。
- **代价**：依赖平台私有/半私有能力；对 Chromium、Canvas、游戏等会失效或退化。
- **证据**：
  - Codex 官方："its own cursor" + "Multiple agents can work on your Mac in parallel, without interfering with your own work in other apps"。
  - Claude 官方："Claude works in background windows... Claude doesn't take over your pointer or keyboard, and it generally waits if you're in the middle of typing."
  - Freefall README："Background (works inside another app while your pointer stays put)"。
  - cua-driver：`SLEventPostToPid` + focus-without-raise + AX element-indexed click，明确承诺「cursor doesn't move, focus doesn't change」。

#### 路线 C：隔离环境（Claude API / 各家云 VM）

- **感知**：虚拟显示器截图（Xvfb）。
- **执行**：VM 内注入。
- **冲突**：不存在，因为不在你的桌面。
- **代价**：只能操作 VM 里装好的应用，碰不到你本机的登录态和数据。
- **证据**：Anthropic 文档明确 "A virtual X11 display server (using Xvfb)"（[Computer use tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool)）。

#### 路线 D：Windows 前台注入

- **感知**：屏幕/窗口截图。
- **执行**：`SendInput` 把事件插入系统键盘/鼠标输入流（[Microsoft Learn](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-sendinput)），因此会移动真实光标、作用于前台窗口。
- **冲突**：没有 macOS 那样的按进程投递通道；要么抢前台，要么依赖 UIA/窗口消息（对应用支持度不一，且不保证等效于真实用户操作）。
- **证据**：Codex 官方文档（中文镜像）明确写「在 Windows 上，Computer Use 无法在后台运行……Codex 会接管鼠标指针和键盘输入」，并建议用虚拟机或第二台设备（[菜鸟教程镜像](https://m.runoob.com/codex/codex-computer-use.html)，【官方文档镜像】）。

### 4.3 为什么 macOS 能后台、Windows 难

这不是产品偏好，而是平台输入模型的差异：

- macOS 的 `CGEvent.postToPid` 可以把事件投递给**指定进程**，不经过全局 HID 流，所以光标不动；但 Chrome 的渲染进程会过滤这类事件，需要用私有 `SkyLight.framework` 的 `SLEventPostToPid` 才能穿过（[Cua Blog](https://cua.ai/blog/inside-macos-window-internals)，第三方实测 + 逆向）。
- 还需要「激活窗口但不抬升」：两个 `SLPSPostEventRecordTo` 翻转 AppKit active 状态，不调用 `SLPSSetFrontProcessWithOptions`，从而不触发切 Space（同上，参考 yabai 的 `window_manager_focus_window_without_raise`）。
- Electron 应用的 AX 树在窗口被遮挡时会停更，需要私有 `_AXObserverAddNotificationAndCheckRemote` 才能保持存活（同上）。
- Windows 的 `SendInput` 写入的是系统输入流，天然与用户共享光标；想后台只能走 UIA/窗口消息或独立会话/VM，前者对应用有要求，后者不是你自己的桌面。

**注意**：以上解释的是「后台路线在 macOS 上可行」的一般技术条件，**不等于** Codex 或 Claude 一定用了这些具体 API。两家的实现细节都未公开，标为【未验证】。

---

## 5. 事实核对表

| 说法 | 级别 | 判定 |
|---|---|---|
| 产品名是 Skydive，2026-12-14 发布 | 【官方】 | 确认 |
| 2026-12-18 扩展到 Windows | 【官方】 | 确认（发布页顶部 Update） |
| 存在名为 "Skyo" 的 OpenAI 产品 | 检索无结果 | **未找到**；最接近的是 Sky（2025-10 被收购） |
| Skydive 用整桌面实时视频替代截图回合 | 【官方】 | 确认 |
| Skydive 用户输入优先，移动鼠标可接管 | 【官方】 | 确认 |
| Skydive 移动鼠标后「部分动作可能继续」 | 【官方】 | 确认 |
| Skydive 会在你停止移动后重新接管指针 | 【官方】 | 确认 |
| Skydive 支持多显示器 | 官方未说明；逆向有 `MultiDisplayComposition` | **官方未验证**；能力有第三方证据 |
| 多屏用「主视图 + 缩略图 + 点击缩略图切屏」 | 【逆向】 | 第三方静态分析，两份来源一致 |
| 切屏后用 `DisplayFrameFence` 拦截旧坐标 | 【逆向】 | 同上 |
| 不同分辨率/缩放如何对齐 | 无公开材料 | **未验证** |
| 虚拟桌面（Spaces）如何处理 | 无公开材料 | **未验证** |
| 截图是「全桌面」而非「按窗口」 | 【官方】 | 确认 |
| 输入注入是 CGEvent/IOHID + AX | 【逆向】 | 第三方字符串/符号证据，非官方 |
| Skydive 存在「接管系统光标 / 停住你的指针」两种光标模式 | 【逆向】 | 字符串证据；官方未公开该设置 |
| Skydive 默认后台、不抢键鼠 | 无官方依据 | **不成立**（官方口径相反） |
| Codex 有 background computer use，多个 agent 可并行 | 【官方】 | 确认 |
| Codex 在 Windows 不能后台，会接管前台 | 【官方文档镜像】 | 确认（原站 403，按镜像读取） |
| Claude 桌面端在 macOS 15+ 后台窗口运行，不接管指针键盘 | 【官方】 | 确认 |
| Claude 首次需要全屏时会请求许可 | 【官方】 | 确认 |
| Anthropic API 的 computer use 用 Xvfb 虚拟显示 | 【官方】 | 确认 |
| Freefall 有 Background 模式、Retina/多屏感知 | 【自述】 | README 自述，未独立验证 |
| cua-driver 用 SkyLight 实现后台点击 | 【官方博客】 | 项目方自述 + 开源代码 |
| Windows 的 SendInput 会进入系统输入流 | 【官方】Microsoft | 确认 |

---

## 6. 未验证清单（明确不填推测）

1. **Skydive 的坐标系与缩放对齐**：点/像素、Retina、混合缩放、热插拔后的行为，全部未知。
2. **Skydive 的多屏上限**：支持几块屏、是否要求同分辨率、是否支持镜像模式，未知。
3. **Skydive 与 macOS Spaces 的交互**：是否自动切 Space、切后上下文是否保留，未知。
4. **Skydive 是否能在目标窗口不前台时操作**：官方口径是共享桌面；逆向有按应用投递事件的能力，但没有「后台操作成功」的实证。
5. **Skydive 的输入是否始终需要前台焦点**：未知。`CGEvent`/`IOHIDPostEvent` 通常会作用于前台；`AX action` 与按进程投递可能不需要，但无公开结论。
6. **Codex background computer use 的截图与注入通道**：官方只说「seeing / its own cursor」，具体 API 未披露。
7. **Codex 的多屏行为**：只找到「Locked Use 覆盖所有显示器」这一句（镜像），常规任务如何选屏未知。
8. **Claude 桌面端的后台实现**：官方只说「background windows」，没有说用 AX 还是按进程事件。
9. **各产品在「用户同时操作」时的精确语义**：Skydive 官方承认「部分动作可能继续」，但哪些动作、持续多久，未披露。
10. **系统卡 Skydive 附录正文**：本次直接抓取 `deploymentsafety.openai.com/gpt-6-1-terra/skydive` 两次，返回的都是 addendum 主文而非附录正文；文中涉及安全栈的细节来自第三方转述（[lleg.dev](https://lleg.dev/guides/openai-skydive-explained/)），未作为本报告的核心结论。

---

## 7. 来源

**官方（一手）**
- [Meet Skydive — OpenAI](https://openai.com/index/meet-skydive/)（2026-12-14；含 2026-12-18 Windows 更新说明）
- [Using Skydive on your Mac — OpenAI Help Center](https://help.openai.com/articles/20001745)
- [Codex for (almost) everything — OpenAI](https://openai.com/index/codex-for-almost-everything/)（2026-04-16，background computer use）
- [OpenAI acquires Software Applications Incorporated, maker of Sky](https://openai.com/index/openai-acquires-software-applications-incorporated/)（2025-10-23）
- [GPT-6.1 Terra System Card（Skydive 附录入口）](https://deploymentsafety.openai.com/gpt-6-1-terra/skydive)（正文抓取受限，见第 6 节第 10 条）
- [Let Claude use your computer in Cowork — Claude Help Center](https://support.claude.com/en/articles/14128542-let-claude-use-your-computer-in-cowork)
- [Computer use tool — Claude Platform Docs](https://platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool)
- [SendInput function — Microsoft Learn](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-sendinput)

**官方文档镜像（原站 403）**
- [Codex Computer Use（中文镜像）](https://m.runoob.com/codex/codex-computer-use.html)（含 macOS 后台、Windows 前台、Locked Use 覆盖所有显示器）

**第三方逆向 / 技术分析**
- [OpenAI Skydive 逆向工程解析 — 51CTO](https://www.51cto.com/article/864148.html)
- [OpenAI Skydive アーキテクチャ解説 — Qiita / Folkbench](https://qiita.com/folkbench/items/81e6852c009d68d6bf92)
- [OpenAI Skydive Explained — AY Automate](https://www.ayautomate.com/blog/openai-skydive)
- [Skydive vs Claude computer use — AY Claude](https://www.ayclaude.com/guides/skydive-vs-claude-computer-use)
- [Inside macOS window internals: how SkyLight enables multi-cursor background agents — Cua](https://cua.ai/blog/inside-macos-window-internals)

**开源项目（自述）**
- [Freefall README](https://github.com/walidboulanouar/freefall)

**评测 / 二手**
- [Skydive 登陆 Windows — Bilibili](https://www.bilibili.com/opus/1283772652610125825)
- [Skydive 真快，可我还不敢把鼠标交给它 — 腾讯云开发者社区](https://cloud.tencent.cn/developer/article/2810859)
- [OpenAI Skydive Explained — lleg.dev](https://lleg.dev/guides/openai-skydive-explained/)（系统卡附录的第三方转述）

---

## 8. 检索方法（可复现）

- 检索时间：2026-12-22
- 检索词：`OpenAI Skydive ChatGPT macOS computer use`、`Skydive multiple monitors second display`、`Skydive OpenAI system card appendix screen capture accessibility`、`macOS 26 "Device Control and Data Access" permission`、`OpenAI Codex "background computer use" Mac announcement`、`Anthropic Claude Duet computer use background desktop`、`Codex computer use documentation macOS background cursor`、`"Skydive" "CGEventPointerLock" OR "VirtualInputRouter" OR "MultiDisplayComposition"`、`Skydive 多显示器 副屏`、`Skydive app cursor styles "System Cursor"`
- 直接抓取：`openai.com/index/meet-skydive/`、`help.openai.com/articles/20001745`、`openai.com/index/codex-for-almost-everything/`、`openai.com/index/openai-acquires-software-applications-incorporated/`、`support.claude.com/.../14128542`、`platform.claude.com/.../computer-use-tool`、`cua.ai/blog/inside-macos-window-internals`、`51cto.com/article/864148.html`、`qiita.com/folkbench/...`、`ayautomate.com/blog/openai-skydive`、`bilibili.com/opus/1283772652610125825`、`m.runoob.com/codex/codex-computer-use.html`、`freefall` README、Microsoft `SendInput` 文档
- 取不到全文的页面：`developers.openai.com`（403）、`learn.chatgpt.com`（空内容）、`techradar.com`（抓取为空）、`deploymentsafety.openai.com/gpt-6-1-terra/skydive`（返回 addendum 主文，非附录）
