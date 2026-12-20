---
name: muse-media
description: >
  通过本机零依赖多 Profile 浏览器驱动调用 muse.ai，生成图片（Muse Image 2：文生图/图生图/多图融合）
  与视频（Muse Video 2：文生视频/图生视频/视频编辑/视频续拍）。支持多个独立隔离的浏览器 Profile
  自动轮换、24h 视频额度冷却隔离、独立代理绑定及后台异步任务。
  当用户要求用 Muse 生成或编辑图片/视频、管理 Muse 多账号 Profile、查询 Muse 额度时使用。
---

# Muse Multi-Profile Media Skill

零外部依赖（Python 3.9+）。默认 Chrome/Edge/Chromium 支持**物理级多账号隔离**与**自动轮换故障转移**。macOS 可使用 Safari 配置文件轮换。

**Safari 分支**：用户指定 Safari 或 Mac 上仅有 Safari 时，命令均加 `--browser safari`。先用 `profile list` 查看注册情况。已注册时用 `profile check --all`，未注册时用 `doctor --check-workspace` 检查默认窗口。首次绑定示例：`python3 scripts/muse_media.py --browser safari profile login studio --safari-profile Work`。每个 Safari 配置文件只登录一个账号。命名窗口需要英文 File 菜单和辅助功能权限；所有窗口需要允许来自 Apple 事件的 JavaScript 和 macOS 自动化权限，不自行更改。请用户在 Safari 完成登录。`image` 和 `video` 自动轮换已启用配置文件，`--profile studio` 固定别名。只在提交前跳过不可用配置文件，不重发已提交任务。跳过 Chrome 的 Cookie、代理、`--async` 和后台任务步骤。详情见 README。

- **脚本路径**：优先使用当前 Skill 目录下的 `scripts/muse_media.py`（默认安装路径：`~/.agents/skills/muse-media/scripts/muse_media.py`）。
- **参数与提示词指南**：需要多素材引用（`@Image1` / `@Video1` / `@Audio1`）、画幅或视频 `edit` / `extend` 写法时，查阅 `references/prompting-and-params.md`。
- **输出约定**：所有进度日志走 `stderr`，`stdout` 严格输出单条 JSON（含 `ok`、`path`、`profile` 或 `error_code`）。

> **沙箱权限说明**：本工具需启动本机 Chrome 并访问 `https://muse.ai`。在 Codex / 受限沙箱环境中首次执行时，请申请放行本机进程与网络权限。

---

## 标准执行流程

### 第 1 步：环境与账号自检（首次或异常时）

```bash
python3 scripts/muse_media.py doctor
```

- 检查 `browser_path` 与 `profiles_summary`。
- 若 `profiles_summary.total == 0`、无健康账号，或用户直接要求「登录第一个 / 新增一个 / 再登录一个 Muse 账号」时，**由 Agent 直接执行 `profile login` 命令**（不要只把命令发给用户手动敲）。命令会自动弹出一个独立的可见 Chrome 窗口，随后提示用户在弹出的窗口里完成 muse.ai 登录即可——登录进入工作台后窗口会自动关闭并保存状态（不传名称时会自动按 `default`、`acc2`、`acc3`... 顺序命名；默认等待 300 秒，建议放宽命令等待时间或后台等待完成）：

```bash
# 登录第 1 个账号（可省略名称自动命名，或指定 main / acc2 等）
python3 scripts/muse_media.py profile login

# 继续新增更多物理隔离账号分摊 24 小时视频额度
python3 scripts/muse_media.py profile login acc2

# 为某个账号绑定独立代理（支持 http:// / socks5:// / socks5h:// 含账密，代理失效绝不回退直连）
python3 scripts/muse_media.py profile login acc3 --proxy http://user:pass@1.2.3.4:8080
```

- 无桌面 Linux SSH 环境兜底（无头写入 Cookie 到指定 Profile）：

```bash
python3 scripts/muse_media.py profile import-cookie main --cookie "hatch_sess=...; __Host-hatch_one_tap=..."
```

---

### 第 2 步：生图（Muse Image 2）

不传 `--profile` 时自动在所有健康 Profile 中均摊轮换（视频冷却不会阻塞生图）：

```bash
# 文生图
python3 scripts/muse_media.py image \
  --prompt "清晨落地窗边的手冲咖啡，柔和逆光，中画幅胶片质感" \
  --ratio 3:4 \
  --output ./out/coffee.png

# 图生图 / 多图融合（--ref 可重复传入最多 10 个本地文件或 URL）
python3 scripts/muse_media.py image \
  --prompt "让 @Image1 中的人物穿上 @Image2 的红色大衣，背景改为雪夜东京街头" \
  --ref ./person.png \
  --ref ./coat.png \
  --ratio 9:16 \
  --output ./out/edited.png
```

- 默认对参考图编辑注入去水印指令；若需保留原图中的文字/排版，加 `--no-clean`。
- 提示词很长或含特殊引号时，改用 `--prompt-file ./prompt.txt`。

---

### 第 3 步：生视频（Muse Video 2）

支持 6 种画幅（`21:9` / `16:9` / `4:3` / `1:1` / `3:4` / `9:16`）、`4–30` 秒时长，以及图片/视频/音频多模态参考：

```bash
# 同步图生视频（适合执行超时 >= 5 分钟的环境）
python3 scripts/muse_media.py video \
  --prompt "镜头缓慢推进，雨滴顺着玻璃滑落，人物回头微笑，电影感" \
  --ref ./out/coffee.png \
  --ratio 9:16 \
  --duration 8 \
  --output ./out/clip.mp4

# 视频编辑（自动将参考视频置顶，强制就地编辑而非续拍）
python3 scripts/muse_media.py video \
  --prompt "把画面改为赛博朋克蓝紫霓虹夜景，保持运镜与动作不变" \
  --ref ./out/clip.mp4 \
  --mode edit \
  --duration 8 \
  --output ./out/clip-cyber.mp4

# 视频续拍（无缝衔接 @Video1 最后一帧）
python3 scripts/muse_media.py video \
  --prompt "人物推开玻璃门走入雨夜街道，镜头跟拍背影" \
  --ref ./out/clip.mp4 \
  --mode extend \
  --duration 8 \
  --output ./out/clip-next.mp4
```

#### 防工具超时：后台异步模式（推荐用于长视频）

视频生成通常耗时 1–4 分钟。若当前 Agent 工具调用有较短超时限制，添加 `--async` 立即拿回 `job_id`，再按需轮询：

```bash
python3 scripts/muse_media.py video --prompt "..." --duration 12 --output ./out.mp4 --async
python3 scripts/muse_media.py job status <job_id>
python3 scripts/muse_media.py job wait <job_id> --timeout 600
```

---

### 第 4 步：多账号巡检与维护

```bash
python3 scripts/muse_media.py profile list                  # 查看各账号状态、24h 视频数、冷却倒计时
python3 scripts/muse_media.py profile check --all           # 无头巡检并触发 48h 续租 / 90 天 One-Tap 自愈 + VM 唤醒
python3 scripts/muse_media.py profile quota main            # 查询指定账号剩余额度
python3 scripts/muse_media.py profile set-proxy acc2 none   # 修改或清除独立代理
python3 scripts/muse_media.py profile clear-cooldown main   # 手动解除视频冷却
python3 scripts/muse_media.py profile remove acc2           # 删除账号并清理独立 Chrome 目录
```

---

## 错误码与自动恢复策略

当命令返回 `"ok": false` 时，按 `error_code` 采取对应动作：

| `error_code` | 含义 | Agent 推荐动作 |
| :--- | :--- | :--- |
| `BROWSER_NOT_FOUND` | 未检测到 Chrome/Edge/Chromium | 提示用户安装浏览器或传入 `--browser <路径>` |
| `NOT_LOGGED_IN` | 所有可用 Profile 均未登录或失效 | 直接执行 `profile login [name]` 弹出 Chrome 窗口让用户登录，登录完立即重试 |
| `QUOTA_EXHAUSTED` | 全部健康 Profile 均已触发 24h 视频上限并冷却 | 告知用户最早解禁时间（见 `details.earliest_cooldown_until`），询问是否直接执行 `profile login` 新增账号或稍后再试（生图仍可正常使用） |
| `CONTENT_REFUSED` | 模型因内容安全或规则拒答（**不会浪费其他账号额度**） | 读取 `error` 中的模型原话，向用户说明或润色提示词后重试 |
| `REGION_UNSUPPORTED` | 当前出口地区不支持该能力 | 建议为 Profile 绑定支持地区的独立代理（`profile set-proxy`） |
| `PROXY_ERROR` | 绑定了独立代理但连接/认证失败（未回退直连） | 提醒用户核对代理地址和账密 |
| `SERVICE_BUSY` | Muse 上游临时过载 / 503 | 已自动退避重试后仍过载，稍等 1 分钟再试 |
