# Super Muse Skill (`super-muse-skill`)

<p align="center">
  <strong>零依赖、多账号物理隔离的 Muse 图片 & 视频生成 Agent Skill</strong><br/>
  让 <strong>Codex / Antigravity / WorkBuddy</strong> 与本机命令行直接调用 <strong>Muse Image 2</strong> 与 <strong>Muse Video 2</strong>，自动轮换多账号、自动保活、免装插件、零 <code>pip install</code>。
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.9%2B-blue" alt="Python 3.9+" />
  <img src="https://img.shields.io/badge/Dependencies-Zero-brightgreen" alt="Zero Dependencies" />
  <img src="https://img.shields.io/badge/Agent%20Skill-Codex%20%7C%20Antigravity%20%7C%20WorkBuddy-orange" alt="Agent Skill" />
  <img src="https://img.shields.io/badge/License-MIT-lightgrey" alt="MIT License" />
</p>

---

## 为什么做这个项目（解决什么痛点）

1. **免费账号视频额度远远不够，切号极其折腾**  
   目前 Muse 免费账号的 Muse Video 2 滚动额度大约只够生成 100 多秒视频，做稍微完整一点的短片、分镜或口播根本不够用。浏览器默认又不能同时登录多个账号，只能反复退出再登录，或者手动开一堆无痕窗口 / 多开浏览器——既容易串号，也记不住哪个账号还在 24 小时冷却期里。
2. **想在 Muse 网页之外直接调用 Muse 的图片与视频能力**  
   日常写脚本、做分镜、剪辑工作流都在 **Codex、Antigravity、WorkBuddy** 或本机终端里完成。反复切回网页端手动传参考图、等生成、点查看器、再手动保存回项目目录，整个创作链路完全是割裂的。
3. **不想为了本地自用去维护一整套重型 API 网关**  
   服务端反代方案通常需要部署 FastAPI、安装 Chrome 导号扩展、手动导出明文 Cookie、维护服务器保活进程。如果只是本机给 AI Agent 用，其实可以把包袱全部砍掉——复用本机已有的 Chrome 与标准库 Python，装一次、登一次，之后只管说话。

---

## 核心能力

### 1. 多账号物理隔离管理
- **独立浏览器目录**：每个 Profile 独占独立的 Chrome `--user-data-dir`、独立临时上传/下载目录与动态随机 CDP 端口，Cookie / LocalStorage / 云端 VM 会话彻底隔离，**不会串号**。
- **独立代理绑定（可选）**：内置纯标准库本地回环代理中继，支持为不同 Profile 分别绑定 `http://` 或 `socks5[h]://`（含用户名/密码）代理；代理失效直接报错切号，**绝不静默回退直连**。
- **跨进程互斥与并行分流**：每个 Profile 配有独立文件锁。多个终端或子任务同时生图/生视频时，自动避开正在忙的账号并分流到空闲账号**并行出片**。

### 2. Muse Image 2 & Muse Video 2 完整媒体能力
- **Muse Image 2（生图）**：支持文生图、单图编辑、多图/多模态融合（最多 10 个参考素材），自动点开查看器拉取 **高清原图**（如 `1344×1792` / `1152×2048`），不再满足于聊天气泡里的 498px 缩略图。
- **Muse Video 2（生视频）**：支持文生视频、图生视频、音频/视频/图片混合参考（自动生成 `@Image1` / `@Video1` / `@Audio1` 对照说明），支持 6 种画幅（`9:16`、`16:9`、`21:9`、`3:4`、`4:3`、`1:1`）、`4–30` 秒时长，以及 `--mode edit`（视频编辑）和 `--mode extend`（无缝续拍）。自动点开查看器提取真实 MP4 流，绝不拿静帧封面冒充视频；SHA-256 校验防止误把参考素材当成品返回。
- **后台异步防超时**：视频高峰期渲染耗时较长，提供 `--async` 后台任务模式（`job status` / `job wait`），避免触发 Agent 单次工具调用超时。

### 3. 自动切换、冷却隔离与自动保活
- **智能负载均衡与 Failover**：视频任务按滚动 24 小时出片次数均摊负载；某账号触发 24h 视频限额时自动进入阶梯冷却（30 分钟～6 小时）并无缝切到下一个健康账号重试，且**视频冷却不会影响该账号继续生图**。内容安全拒答会立即终止并返回模型原话，避免白白消耗其他账号额度。
- **一次登录，长期无感保活**：首次登录自动弹出可见 Chrome 窗口，登录进工作台后自动关闭并保存状态；日常全程 `--headless=new` 静默后台运行。登录态由 Chrome 原生存储，**不落盘明文 Cookie**；内置同源 48 小时会话续租、云端 VM 唤醒及 90 天原生 One-Tap 免密自愈。
- **零外部依赖（Zero-Install）**：仅使用 Python 3.9+ 标准库手写 RFC 6455 WebSocket / CDP 客户端与本地代理中继，直接调用本机 Chrome / Edge / Chromium。无需 `pip install`、无需 Playwright、无需 Docker、无需装导号插件。

---

## 演示截图

### 1. 在 Agent 中一句话生图（自动轮换选号 + 直出高清原图）

![Agent 一句话调用 Muse 生图演示](docs/assets/demo-agent.png)

### 2. 多账号物理隔离状态、实时额度与双进程并发分流

![多账号隔离状态与并发自动轮换实测](docs/assets/demo-profiles.png)

### 3. Muse Image 2 & Video 2 真机实测成品

<table>
  <tr>
    <td align="center" width="33%">
      <img src="docs/assets/sample-jiangnan.jpg" alt="江南古镇石桥与乌篷船" width="260" /><br/>
      <sub><b>Muse Image 2 · 3:4（1344×1792）</b><br/>自动轮换账号 <code>acc2</code> · 35.7s</sub>
    </td>
    <td align="center" width="33%">
      <img src="docs/assets/sample-coast.jpg" alt="地中海悬崖彩色小镇" width="260" /><br/>
      <sub><b>Muse Image 2 · 3:4（1344×1792）</b><br/>并发分流账号 <code>main</code> · 51.3s</sub>
    </td>
    <td align="center" width="33%">
      <img src="docs/assets/sample-streamer.jpg" alt="9:16 女主播直播首帧图" width="235" /><br/>
      <sub><b>Muse Image 2 · 9:16（1152×2048）</b><br/>直播首帧图 · <code>acc2</code> · 32.3s</sub>
    </td>
  </tr>
</table>

**Muse Video 2 图生视频 6 秒连续运镜实测**（`720×1280` 严格 9:16，24fps H.264 + AAC 音频，原片经加密隧道自动提取）：

![Muse Video 2 图生视频 6 秒运镜四帧连拍](docs/assets/demo-video-strip.jpg)

### 4. 进阶案例：15 秒 9:16 首尾帧闭环《Nobody》卡点舞蹈（含完整带音频视频）

只需上传一张参考图并用自然语言要求「首尾帧锁定 + 15 秒 Nobody 复古卡点舞蹈 + 配乐契合」，Agent 会自动优化分拍提示词并调用 Muse Video 2 一次出片、无缝首尾闭环：

<table>
  <tr>
    <td align="center" width="26%">
      <img src="docs/assets/sample-nobody-ref.jpg" alt="输入参考图（首尾帧锁定）" width="190" /><br/>
      <sub><b>输入参考图</b><br/>同时锁定为首帧与尾帧</sub>
    </td>
    <td width="74%">
      <p><strong>生成规格</strong>：<code>9:16 (720×1280)</code> · <code>15.0s</code> · <code>24fps H.264</code> + <code>AAC 48kHz 立体声配乐</code></p>
      <p><strong>完整视频</strong>：<a href="docs/assets/sample-nobody-15s.mp4">🎬 点击查看 / 下载完整 15 秒带音频成品 MP4（2.6 MB）</a></p>
      <p><strong>一句话调用</strong>：</p>
      <pre><code>用 muse 生成一段视频，使用参考图作为首帧和尾帧，人物跳一段 nobody 舞蹈，音乐为 nobody 音乐片段，舞蹈动作和音乐卡点契合。比例 9:16，时长 15 秒。</code></pre>
      <details>
        <summary>展开查看优化后的 15 秒分拍闭环提示词与 CLI 命令</summary>
        <pre><code>python3 ~/.agents/skills/muse-media/scripts/muse_media.py video \
  --ref docs/assets/sample-nobody-ref.jpg \
  --ratio 9:16 --duration 15 \
  --output ~/.muse-media/outputs/nobody_dance_15s_9x16.mp4 \
  --prompt "固定机位竖屏中全景实拍视频，严格锁定参考图 @Image1 同时作为首帧与尾帧；配乐为经典复古摩城流行舞曲《Nobody》128 BPM 副歌片段，每个拍手、单指/双指点指与摆胯动作精准踩点：0-1.5s 从原图站姿微笑拍手起势 → 1.5-5.5s 招牌左右交替点指镜头与摆胯 → 5.5-9.5s 侧身拍手摇摆律动 → 9.5-13.0s 正面高潮重复卡点 → 13.0-15.0s 流畅收势回归与 @Image1 完全一致的正面微笑站姿。"</code></pre>
      </details>
    </td>
  </tr>
</table>

[![Muse Video 2 15 秒首尾帧闭环 Nobody 卡点舞蹈实拍抽帧](docs/assets/sample-nobody-frames.jpg)](docs/assets/sample-nobody-15s.mp4)

> 点击上方 5 帧实拍图或直达 [docs/assets/sample-nobody-15s.mp4](docs/assets/sample-nobody-15s.mp4) 查看完整 15 秒带音频视频（注意第 `0.0s` 首帧与第 `14.9s` 尾帧完全回归初始站姿，实现无缝闭环循环）。

---

## 如何安装

### 环境要求
- **Python 3.9+**（macOS / Linux / Windows 均可，无需安装任何第三方 pip 包）
- 默认使用 **Google Chrome / Microsoft Edge / Chromium**，macOS 也可显式选择 Safari。
- 本机网络可正常访问 `https://muse.ai`（默认自动继承系统/终端代理，也可按账号单独配置代理）

### macOS：Safari 与配置文件轮换（实验性）

Safari 模式通过系统自带的 `osascript` 和 Apple Events 控制一个新窗口，使用 Safari 当前登录的账号。无需 WebDriver，不导入 Cookie。请先在 Safari 登录 `https://muse.ai/`。此模式需要 macOS 允许终端控制 Safari，并要求 Safari 允许来自 Apple 事件的 JavaScript。后者是浏览器全局权限，请只对可信的本地自动化使用。工具不会自行更改权限。

```bash
python3 scripts/muse_media.py doctor --browser safari
python3 scripts/muse_media.py doctor --browser safari --check-workspace
python3 scripts/muse_media.py image --browser safari --prompt "傍晚的海边" -o coast.png
python3 scripts/muse_media.py video --browser safari --ref coast.png --prompt "海浪漫过沙滩" -o coast.mp4
```

普通 `doctor` 在空白窗口测试 Apple Events；`--check-workspace` 还会检查默认窗口的 Muse 编辑器。两者都不提交生成请求，也不验证账号配额。可设置 `MUSE_MEDIA_BROWSER=safari`。生成期间不要在专用窗口切换页面或增加标签页。同一状态目录一次只执行一个任务。独立代理、`--async` 和后台任务请使用 Chromium 模式。输出依赖页面内可读取的媒体（最大 256 MiB）；跨域限制或仅提供下载按钮的结果可能无法保存。工具不会扫描 Safari 的下载目录。

#### 注册与选择 Safari 配置文件

首次注册前仍使用默认新窗口。多账号请先在 Safari 设置里创建不同的配置文件，每个配置文件只登录一个 Muse 账号。指定 `--safari-profile` 时需要英文的 **File → New [Profile] Window** 菜单、默认起始页和 macOS 辅助功能权限。以下 `Personal` 和 `Work` 是 Safari 配置文件名，`home` 和 `studio` 是本地别名。已有单账号可省略 `--safari-profile` 绑定默认窗口。

```bash
python3 scripts/muse_media.py --browser safari profile login home --safari-profile Personal
python3 scripts/muse_media.py --browser safari profile login studio --safari-profile Work
python3 scripts/muse_media.py --browser safari profile list
python3 scripts/muse_media.py --browser safari profile check --all
python3 scripts/muse_media.py --browser safari image --prompt "城市夜景"
python3 scripts/muse_media.py --browser safari video --profile studio --prompt "镜头缓慢上升"
python3 scripts/muse_media.py --browser safari profile disable studio
python3 scripts/muse_media.py --browser safari profile enable studio
python3 scripts/muse_media.py --browser safari profile remove studio
```

默认优先选择最久未分配任务的已启用配置文件，图片与视频共享顺序。只有在上传与发送前，窗口或编辑器不可用时才尝试下一个；指定 `--profile` 不切换，提交后失败不会换号重发。全部禁用或删除后会停止，需重新启用或注册。`profile check` 不推进顺序。

`safari-profiles.json` 与 Chromium 状态分离。注册会在 Muse 域的 `localStorage` 写入一个随机标识，仅用来核对浏览器存储隔离，不读取登录凭据。标识不能识别同一配置文件内手动更换的 Muse 账号。清空网站数据、改名或切换账号后请移除别名再注册。移除别名不会删除 Safari 配置文件、网站数据或退出登录。

可选集成测试：`MUSE_TEST_SAFARI=1 python3 -m unittest discover -s tests -v`。测试通过本地页面验证参考图、提示词和图片/视频传输，不消耗 Muse 额度。

### 方式一：把 GitHub 链接直接发给你的智能体（最简单）

直接把下面这段话发给 **Codex / Antigravity / WorkBuddy**：

```text
请帮我安装这个 Muse 多账号图片与视频生成 Skill：
https://github.com/towardsyoung/super-muse-skill

克隆到本地后运行仓库里的 ./install.sh 完成安装，并执行 doctor 自检确认环境就绪。
```

### 方式二：命令行一键安装

```bash
git clone https://github.com/towardsyoung/super-muse-skill.git
cd super-muse-skill
./install.sh
```

`install.sh` 会自动将仓库软链至 `~/.agents/skills/muse-media`（Codex / Antigravity / WorkBuddy 通用 Skills 目录）并运行环境自检。

---

## 如何使用

### 第 1 步：登录 1 个或多个 Muse 账号（直接在 Agent 里说话即可）

无需手动敲命令，直接在 **Codex / Antigravity / WorkBuddy** 里说一句就行——Agent 会自动为你弹出一个完全独立的 Chrome 窗口，你在窗口里登录 `muse.ai` 进入工作台后，窗口会自动关闭并保存独立登录态：

- **登录第 1 个账号**：
  > “帮我登录第一个 Muse 账号”
- **继续加第 2 个、第 3 个账号分摊额度**：
  > “再帮我登录第二个 Muse 账号”
- **为某个账号绑定独立代理（可选）**：
  > “帮我新增一个 Muse 账号，绑定代理 `socks5h://user:pass@1.2.3.4:1080`”

<details>
<summary>如果你习惯在终端手动执行，也可以展开查看对应命令</summary>

```bash
# 登录第 1 个账号（不传名称会自动依次命名为 default / acc2 / acc3...）
python3 ~/.agents/skills/muse-media/scripts/muse_media.py profile login main

# 登录第 2 个账号（完全独立的新窗口，自动加入多号轮换池）
python3 ~/.agents/skills/muse-media/scripts/muse_media.py profile login acc2

# 可选：为某个账号绑定独立代理（支持 HTTP / SOCKS5 含账密，代理失效绝不回退直连）
python3 ~/.agents/skills/muse-media/scripts/muse_media.py profile login acc3 \
  --proxy socks5h://user:pass@1.2.3.4:1080
```

> 无桌面 Linux 服务器场景可使用兜底命令无头导入 Cookie：  
> `python3 ~/.agents/skills/muse-media/scripts/muse_media.py profile import-cookie main --cookie "hatch_sess=...; __Host-hatch_one_tap=..."`

</details>

### 第 2 步：在智能体里用自然语言直接使用

安装并登录完成后，在 **Codex / Antigravity / WorkBuddy** 中直接说话即可（无需指定账号，系统会自动轮换与并发分流）：

- **文生图**：
  > “用 Muse 生成一张 9:16 竖版咖啡馆窗边橘猫海报，胶片质感，保存到 `./cat.png`”
- **图生图 / 多图融合**：
  > “用 Muse 让 `./person.png` 里的人物穿上 `./coat.png` 的大衣，背景改为雪夜街头，输出 3:4 到 `./edited.png`”
- **图生视频**：
  > “用 Muse 把 `./cat.png` 作为首帧生成一段 8 秒 9:16 视频，镜头缓慢推进，热气缓缓升起，保存到 `./cat.mp4`”
- **视频编辑 / 续拍**：
  > “用 Muse 编辑 `./cat.mp4`（不要续拍），把画面色调改成赛博朋克霓虹风格，输出到 `./cat-cyber.mp4`”
- **查账号与额度**：
  > “帮我查一下当前所有 Muse 账号的状态和剩余额度”

### 第 3 步：命令行 / 脚本直接调用

所有命令均将进度日志打到 `stderr`，最终结果严格以 JSON 输出到 `stdout`，便于任意自动化脚本集成：

```bash
CLI="python3 ~/.agents/skills/muse-media/scripts/muse_media.py"

# 1. 环境与账号自检
$CLI doctor --pretty

# 2. 生图（Muse Image 2）
$CLI image \
  --prompt "极简北欧书桌上的抹茶拿铁与精装书，午后斜阳" \
  --ratio 3:4 -o ./matcha.png --pretty

# 3. 图生视频（Muse Video 2，4–30 秒）
$CLI video \
  --prompt "镜头缓慢推进，阳光微尘漂浮，电影感" \
  --ref ./matcha.png --ratio 9:16 --duration 6 -o ./matcha.mp4 --pretty

# 4. 视频编辑 / 续拍（多素材可用 @Image1 / @Video1 / @Audio1 指代）
$CLI video \
  --prompt "将 @Video1 整体改为水彩手绘风格，保持动作与节奏一致" \
  --ref ./matcha.mp4 --mode edit --duration 6 -o ./matcha-watercolor.mp4 --pretty

# 5. 长视频后台异步模式（防 Agent 命令超时）
$CLI video --prompt "..." --duration 15 -o ./long.mp4 --async --pretty
$CLI job status <job_id> --pretty
$CLI job wait <job_id> --pretty
```

### 账号池日常维护速查

```bash
CLI="python3 ~/.agents/skills/muse-media/scripts/muse_media.py"

$CLI profile list --pretty                  # 查看所有账号状态、24h 视频次数与冷却倒计时
$CLI profile check --all --pretty           # 无头巡检并触发 48h 续租 / 90 天 One-Tap 自愈 + VM 唤醒
$CLI profile quota main --pretty            # 读取账号最新周限额与额外词元余额
$CLI profile set-proxy acc2 none            # 更换或清除账号独立代理
$CLI profile disable acc2 / enable acc2     # 临时禁用或恢复某个账号
$CLI profile clear-cooldown main            # 手动解除视频冷却
$CLI profile remove acc2                    # 删除账号并清理其独立 Chrome 目录
```

---

## 数据存储与安全说明

所有运行时状态默认保存在 `~/.muse-media/`（可通过环境变量 `MUSE_MEDIA_HOME` 修改），与仓库代码完全分离：

```text
~/.muse-media/
├── state.json            # Profile 元数据、代理配置、24h 视频记录与 Cookie 到期时间戳（不存明文 Cookie）
├── jobs/                 # 后台异步任务状态与日志
├── outputs/              # 未指定 --output 时的默认成品保存目录
└── profiles/
    ├── main/
    │   ├── chrome-data/  # main 账号专属 Chrome 用户数据目录（浏览器原生加密存储登录态）
    │   ├── tmp/          # 专属临时上传与下载目录
    │   └── profile.lock  # 跨进程排他锁
    └── acc2/
        └── ...
```

- **不落盘明文 Cookie**：登录凭据完全托管在各自隔离的 Chrome `chrome-data/` 中，`state.json` 仅记录过期时间戳与调度状态。
- **不上传第三方服务器**：全部浏览器驱动、CDP 通信与代理中继均在 `127.0.0.1` 本机完成。

---

## 常见问题（FAQ）

<details>
<summary><strong>1. Codex 等 Agent 报错无法启动 Chrome 或无法访问网络？</strong></summary>

部分 Agent CLI 默认开启沙箱，会拦截子进程拉起本机 Chrome 或访问外网。首次调用时根据终端提示放行该命令的本机运行与网络权限即可。
</details>

<details>
<summary><strong>2. 国内网络环境怎么配代理？</strong></summary>

- 所有账号共用本机代理：直接开启系统代理或终端 `HTTP_PROXY` / `HTTPS_PROXY` 即可，无需额外配置。
- 需要多账号不同出口 IP：使用 `profile login acc2 --proxy http://user:pass@host:port` 或 `profile set-proxy` 单独绑定。支持 `http://`、`socks5://`、`socks5h://`。
</details>

<details>
<summary><strong>3. 视频生成或提取原图为什么有时需要几分钟？</strong></summary>

- Muse Video 2 高峰期排队渲染通常耗时 2–10 分钟，默认视频总超时已设为 `900s`（可用 `--timeout` 调整），推荐在 Agent 场景配合 `--async` 后台执行。
- Muse 的高清原图（2–5 MB）和真实 MP4 成片（8–40 MB）均通过 `wss://hatch.metaaivm.com` 加密隧道传输，打开查看器后自动等待拉取完成再落盘。
</details>

<details>
<summary><strong>4. 如果 Muse 网页前端改版导致抓不到元素怎么办？</strong></summary>

先运行 `python3 scripts/muse_media.py doctor --pretty` 排查；所有关键网页 DOM 选择器均集中在 [scripts/lib/config.py](scripts/lib/config.py) 的 `SELECTORS` 及 [scripts/lib/driver.py](scripts/lib/driver.py) 中，可快速定位热修。
</details>

---

## 项目结构与开发测试

```text
super-muse-skill/
├── SKILL.md                       # 标准 Agent Skill 定义（Codex / Antigravity / WorkBuddy 通用）
├── README.md                      # 项目说明与演示截图
├── LICENSE                        # MIT 开源协议
├── install.sh                     # 一键软链安装脚本
├── docs/assets/                   # README 演示截图与实测样图
├── references/
│   └── prompting-and-params.md    # 画幅、时长、多素材 @Tag 与 edit/extend 提示词参考
├── scripts/
│   ├── muse_media.py              # 统一零依赖 CLI 入口
│   └── lib/
│       ├── config.py              # 跨平台浏览器探测、路径隔离与选择器集中配置
│       ├── cdp.py                 # 纯标准库 RFC 6455 WebSocket + CDP 客户端
│       ├── proxy_relay.py         # 纯标准库 HTTP / SOCKS5（含账密）本地回环代理中继
│       ├── profiles.py            # 多 Profile 注册表、跨进程文件锁、24h 视频冷却与轮换
│       ├── media_utils.py         # 文件头魔数嗅探、MP4/WebM 时长解析与双模态 Prompt 构造
│       ├── driver.py              # Muse 网页核心驱动（登录/One-Tap 自愈/生图/生视频/额度）
│       └── jobs.py                # 后台异步任务管理
└── tests/                         # 16 项纯标准库自动化单元测试
```

运行全部单元测试：

```bash
python3 -m unittest discover -s tests -v
```

---

## 致谢与免责声明

- 本项目在 Muse 网页逆向交互、查看器媒体提取、24h 滚动视频冷却及 One-Tap 续签思路上深受开源项目 [muse2api](https://github.com/czg86389-hub/muse2api) 启发，特此致谢。
- 本项目与 Muse（muse.ai）官方无任何隶属或合作关系，仅作为个人效率工具与技术学习示例开源。请自觉遵守目标平台的使用条款与当地法律法规，切勿用于滥用或违规内容生成。

## License

[MIT License](LICENSE)
