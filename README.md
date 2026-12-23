# InfoPusher

按 v8 方案实现的个人资讯分级推送工具：**政策 / 科技大厂 / AI 前沿** → 即时微信（PushPlus）、P0 双通道（PushPlus + ntfy）、每日 08:00 / 20:00 微信 + 邮箱完整 18 条简报。

所有运行逻辑以 `资讯推送可行方案.md`（工作区根目录，v8）为准；本 README 说明配置、部署与维护。测试步骤见 `docs/部署与测试操作步骤.md`。

---

## 1. 功能范围（本期已实现）

| 通路 / 能力 | 状态 |
|---|---|
| 政策：中国政府网·最新政策 / 要闻（官方静态 JSON） | 已实现 |
| 政策/财经快讯：中新网 RSS（分钟级，按关键词筛选即时） | 已实现 |
| 海外大厂与 AI：Apple / NVIDIA / Microsoft AI / Google / OpenAI / DeepMind / Hugging Face / arXiv（默认关） | 已实现（HF 需在 Actions 环境复核连通性） |
| 国内聚合：IT之家、量子位、InfoQ 中文（含“公司 + 动作”关键词） | 已实现 |
| 分级：P0（PushPlus + ntfy）/ P1（PushPlus）/ normal（进简报） | 已实现 |
| 每日简报：08:00 / 20:00（补发窗口 4 小时）；微信 18 条 Markdown + 邮箱 18 条 HTML（同一批条目、同一顺序） | 已实现 |
| 免打扰 | **无**（按 v8 确认） |
| **硬性规则：每条资讯必须附原文地址** | 已实现：采集层丢弃无有效链接条目；所有渲染带标题链接 + 明文 `原文：URL`；发送前逐条校验，条目数 ≠ `原文：` 行数即中止发送（fail-closed） |
| 去重：URL 规范化哈希 + 标题规范化 + 近似标题合并；近期即时提醒标题去重 | 已实现 |
| 重试：PushPlus 失败 → 邮件兜底；P0 部分通道失败仅重试失败通道；简报按通道/分条续传不重复发 | 已实现 |
| 首次运行只建基线并发送【系统】推送已启动回执 | 已实现 |
| 通知通道：PushPlus（微信）、SMTP 邮箱、ntfy（P0 第二通道） | 已实现 |
| 可选 AI 总览（默认关闭） | 已实现（需 OpenAI 兼容 key） |
| TrendRadar 热榜旁路（并行） | **独立开源项目**，本仓库不含其代码；部署与接入清单见 `docs/trendradar.md` |
| 二期：无 RSS 部委/地方页面 diff、大厂公告源、自研面板 | 未做（按方案留待二期） |

---

## 2. 目录结构

```
info-pusher/
├─ main.py                     # 入口：正式运行 / --demo / --dry-run / --test-notify
├─ config.yaml                 # 信息源、关键词、时段、通道开关
├─ requirements.txt            # requests feedparser PyYAML tzdata
├─ pusher/
│  ├─ config.py                # 配置加载与默认值
│  ├─ fetchers.py              # RSS/Atom、gov.cn JSON；链接准入；去重 id
│  ├─ classifier.py            # P0 / P1 / normal 分级
│  ├─ dedupe.py                # 标题规范化与近似去重
│  ├─ render.py                # 微信即时/P0、微信 18 条、邮箱 HTML/纯文本、系统通知；链接硬校验
│  ├─ engine.py                # 新条目处理、即时投递、重试/兜底、简报批次
│  ├─ notify.py                # PushPlus / SMTP / ntfy
│  ├─ state.py                 # 状态读写与清理
│  └─ summarize.py             # 可选 AI 一句话总览
├─ tests/test_core.py          # 18 个单元测试（仅标准库 unittest）
├─ .github/workflows/push.yml  # GitHub Actions：cron 每 5 分钟 + 手动 test-notify；自动提交 state
├─ docs/
│  ├─ 部署与测试操作步骤.md     # 配置、测试、上线、验收、排障
│  └─ trendradar.md            # TrendRadar 并行部署与接入清单
├─ samples/                    # `--demo` 生成的真实数据样张（含 HTML 邮件预览）
└─ state/                      # 运行时状态（首跑生成 state/state.json，由工作流提交回仓库）
```

---

## 3. 推送行为速查

| 类型 | 触发 | 通道与格式 |
|---|---|---|
| P0 最高优先级 | 标题命中 `p0_keywords`（关税 / 出口管制 / 制裁 / 反制 / 降准 / 降息 / 中央经济工作会议 / 全国两会 / `GPT-5+`、`Gemini 3+`、`Claude 4+` 大版本正则） | PushPlus `【重要·分类】` Markdown + ntfy（Priority 5、Click 原文、纯文本）；失败处理见 §6 |
| P1 即时 | 命中 `high_keywords`（全局+来源）+ 来源 `default_level: high` | PushPlus `【即时·分类】` 标准卡片（来源/时间/触发词/≤60 字摘要（无则省）/查看原文 + 明文 `原文：URL`） |
| 同轮 >5 条即时 | 批量突发 | 当前实现为逐条发送（按 P0 优先、时间新在前）；`【速览】` 为文档预留格式，本期未启用合并 |
| 早晚报 | 08:00–12:00 / 20:00–23:59 内首次成功运行（北京时间） | 微信 PushPlus：完整最多 18 条 Markdown，每条 3 行块（标题链接 / 来源·时间 / `原文：URL`）；超长约 5000 字符按条拆多条；邮箱：同一批条目同顺序的 HTML 单列分类版 + 纯文本备选 |
| 系统通知 | 首跑回执、`--test-notify`、异常提示 | 不做原文地址要求（控制类消息） |
| 未命中任何关键词的普通条目 | — | 进待汇总队列，下一期简报；`normal_to_digest: false` 的来源普通条目不进简报（如中新网滚动/财经） |

**原文地址双呈现**：所有资讯消息同时给出可点击标题/链接与明文 `原文：https://...`，复制即可打开；渲染后由 `validate_rendered()` 强制检查“条目数 == `原文：` 行数”且每条链接出现在正文/HTML 中，失败则抛错并中止发送。

---

## 4. 配置说明（config.yaml）

| 字段 | 说明 |
|---|---|
| `timezone` | 时区，默认 `Asia/Shanghai` |
| `state_file` | 状态文件路径（相对 config 所在目录），默认 `state/state.json` |
| `retention_days` / `recent_title_days` | `seen` 保留 30 天；近期即时提醒标题保留 3 天（抑制跨来源重复提醒） |
| `fetch_timeout` | 单源超时秒数（15） |
| `channels.email / pushplus / ntfy_p0` | 通道开关；凭据放环境变量，不写入配置 |
| `digest.morning / evening` | 早报 08:00 / 晚报 20:00 起点 |
| `digest.window_hours` | 补发窗口 4 小时（运行延迟也能补发） |
| `digest.max_items` / `per_category` | 每期 18 条 / 每分类最多 7 条（微信与邮箱共用同一份入选与顺序） |
| `digest.max_wechat_chars` | 微信单条正文字符上限 5000；超出按条拆成 `（1/N）` 多条，不删条、不省链接 |
| `categories` | 分类显示名及简报分组顺序：policy / tech / ai |
| `p0_keywords` | P0 关键词：纯文本子串（不区分大小写）或 `'re:正则'`（忽略大小写）。命中顺序优先于 P1 |
| `high_keywords` | P1 全局关键词，语法同上；与来源的 `high_keywords` 合并匹配 |
| `sources[]` | 见下表 |
| `llm.enabled / base_url / model / max_tokens` | 可选简报总览；`enabled: true` 且设置 `LLM_API_KEY` 才生效，失败自动降级 |

`sources[]` 字段：

| 字段 | 说明 |
|---|---|
| `name` | 唯一显示名，用于来源行与状态统计 |
| `category` | `policy` / `tech` / `ai` |
| `type` | `rss`（RSS/Atom）或 `gov_json`（中国政府网静态 JSON：TITLE/URL/DOCRELPUBTIME） |
| `url` | 源地址 |
| `default_level` | `high` → 该源新条目默认走 P1 即时（如中国政府网·最新政策）；`normal` → 进简报 |
| `max_items` | 每轮最多取多少条 |
| `high_keywords` | 仅对该源生效的 P1 关键词（支持 `re:` 正则） |
| `normal_to_digest` | 默认 `true`；设为 `false` 时该源普通条目不进简报，仅关键词命中才即时（已用于中新网滚动/财经降噪） |
| `enabled` | 是否启用 |

YAML 正则建议用**单引号**字符串，如 `'re:(华为|鸿蒙).*(发布|开源)'`，避免反斜杠转义问题。关键词只匹配标题；纯文本匹配为子串（中文无分词）。

---

## 5. 环境变量（GitHub Secrets / 本地环境变量）

| 变量 | 必填性 | 说明 |
|---|---|---|
| `PUSHPLUS_TOKEN` | 主通道必填 | PushPlus 用户 token；`PUSHPLUS_TOPIC` 可选（群组编码） |
| `SMTP_HOST` | 邮箱必填 | 如 `smtp.qq.com` |
| `SMTP_PORT` | 否（默认 465） | 465→SSL，587→STARTTLS，其它→无加密 |
| `SMTP_USER` | 邮箱必填 | 发件邮箱完整地址 |
| `SMTP_PASS` | 邮箱必填 | QQ/163 为**授权码**；Gmail 为应用专用密码（非登录密码） |
| `SMTP_TO` | 否 | 收件人，逗号分隔；默认同 `SMTP_USER`（建议发件=收件，减少进垃圾箱） |
| `SMTP_FROM` | 否 | 发件地址，默认同 `SMTP_USER` |
| `SMTP_TLS` | 否 | `ssl` / `starttls` / `none`，默认按端口推断 |
| `NTFY_P0_TOPIC` | P0 第二通道 | ntfy 随机长主题（如 `ip-<24位随机串>-p0`），手机 ntfy App 订阅同一主题 |
| `NTFY_BASE_URL` | 否（默认 `https://ntfy.sh`） | 以后迁自建 ntfy 时改为 `https://你的域名`（GitHub Variable） |
| `NTFY_TOKEN` | 否 | 自建 ntfy 开启鉴权后的 Bearer token |
| `LLM_API_KEY` | 否 | AI 总览 key；`LLM_BASE_URL` / `LLM_MODEL` 可覆盖配置 |
| `DRY_RUN` | 否 | 设为 `1` 强制不真实发送、不写状态 |

**QQ 邮箱示例**：`SMTP_HOST=smtp.qq.com`，`SMTP_PORT=465`，`SMTP_USER=123456@qq.com`，`SMTP_PASS=16位授权码`，`SMTP_TO=123456@qq.com`。
**ntfy.sh 主题生成**（本地执行一次，PowerShell / bash 均可）：
`python -c "import secrets; print('ip-' + secrets.token_hex(12) + '-p0')"`。
公共 `ntfy.sh` 上任何知道主题名的人都能读取，**只发公开资讯，不放隐私**；随机长主题不要复用。

---

## 6. 核心行为与可靠性

1. **首次运行**：把当轮抓到的全部条目写入 `seen` 作为基线，发一条 `【系统】推送已启动` 到可用通道（PushPlus / 邮箱 / ntfy），不推历史内容。
2. **链接准入**：抓取层校验 `http(s)`、补全相对地址、拒绝 `javascript:`/`mailto:`/仅首页/无链接条目，丢弃计数写日志与运行摘要。
3. **去重**：`seen` 按 URL 规范化哈希（去 utm 等跟踪参数）保留 30 天；待汇总队列按标题规范化+近似合并去重；即时提醒记录 3 天内已提醒标题，同事件跨来源不再重复弹窗。
4. **即时投递**：
   - P0 目标 = PushPlus + ntfy（各自在 `channels` 开启且已配置才纳入）；
   - P0 两个通道都成功 → 完成；只成功一个 → 失败通道进 `retry_alerts`（最多重试 2 次，每次运行开头重试），不重复打扰成功通道；
   - 所有目标通道失败（或没有任何可用目标）→ 立刻尝试邮件兜底；兜底成功则结束；邮件也失败则进 `retry_alerts` 重试原目标；
   - P1 只有 PushPlus；失败即邮件兜底。
5. **简报**：进入 08:00 或 20:00 窗口且该期未发过、待汇总池非空时创建“简报批次”：
   - 选条：per_category 上限 7、总数 18，重要优先、时间新在前，按分类轮转；选中的进入批次，其余待汇总条目按已归档略过（清空 pending）；
   - 同一批次同时渲染邮箱 HTML/纯文本与微信 Markdown（可能多条 parts），全部通过链接校验后才发送；
   - 每通道独立记录完成状态：微信按 part 记录已发送进度，邮箱独立；某通道失败后，下一次运行只补发失败通道/剩余分条，不重复发已成功部分；
   - 每批最多尝试 8 次，仍失败则放弃并标记该期已处理（日志 + 运行摘要告警）；
   - 窗口内如果没有待汇总内容，则把该期标记为已处理且不发空简报。
6. **状态提交**：`state/state.json` 由工作流在每次运行后自动 commit/push，使去重与重试跨运行生效；仓库有自动提交不会触发 60 天无活动停用 schedule。
7. **通道不可用**：`--test-notify` 或首次运行时若未配置任何通道，生产模式直接退出码 2 并提示。

---

## 7. GitHub Actions 部署（0 元档）

1. 新建一个 **public** 仓库（公开仓库标准 runner 分钟数不限；私有仓库 5 分钟 cron 会超出每月免费额度）。
2. 把本目录（不含 `.venv/`、日志）推送到仓库默认分支。
3. 仓库 **Settings → Secrets and variables → Actions → New repository secret** 添加：
   - `PUSHPLUS_TOKEN`（主通道必填）
   - `SMTP_HOST`、`SMTP_PORT`、`SMTP_USER`、`SMTP_PASS`、`SMTP_TO`（邮箱必填）
   - `NTFY_P0_TOPIC`（P0 第二通道）
   - 可选：`PUSHPLUS_TOPIC`、`SMTP_FROM`、`SMTP_TLS`、`NTFY_TOKEN`、`LLM_API_KEY`
4. 添加 Variables（可选）：`NTFY_BASE_URL`、`LLM_BASE_URL`、`LLM_MODEL`。
5. **Settings → Actions → General → Workflow permissions** 选 **Read and write permissions**（否则状态无法提交）。
6. 打开 **Actions** 页，确认 `InfoPusher` 工作流已启用；点 **Run workflow**，mode 选 `test-notify`，先验证三个通道能收到测试消息。
7. 再点 **Run workflow**，mode 选 `run`（或等 cron）：首次运行为“建立基线 + 启动回执”。之后每 5 分钟自动运行，实际触发通常有 5–20 分钟延迟。

工作流文件：`.github/workflows/push.yml`（cron `*/5 * * * *`，`concurrency` 串行，`timeout-minutes: 10`，运行后自动提交 `state/state.json`）。

**上线验收**：见 `docs/部署与测试操作步骤.md` §6 清单（每条消息含明文原文地址、18 条两端口径一致、P0 双通道、无历史刷屏、失败兜底与不重复发送等）。

---

## 8. 运维手册

- **改关键词/来源**：编辑 `config.yaml` 提交即可，下次运行生效；每次大改前建议先本地 `--demo` 看样张。
- **重新建基线**：删除仓库 `state/state.json` 并推送（或 Actions 里清空状态提交）；下次运行会把当前所有内容当基线，不推送旧闻。
- **看运行结果**：Actions → InfoPusher → 对应运行日志，最末行 `SUMMARY ...`；运行页 Summary 有中文摘要（抓取成功数、新内容数、即时/兜底/重试、简报状态、失败源）。
- **迁自建 ntfy**：在自己的服务器/NAS Docker 部署 ntfy + HTTPS（Caddy/Nginx）→ 手机 ntfy App 添加自建服务器并订阅同名/新主题 → Actions Variables 设 `NTFY_BASE_URL=https://你的域名`、Secrets 更新 `NTFY_P0_TOPIC`（需要鉴权再加 `NTFY_TOKEN`）。
- **启用 AI 总览**：`config.yaml` 里 `llm.enabled: true`，设置 `LLM_API_KEY`（可选 `LLM_BASE_URL`/`LLM_MODEL`）；失败自动降级为无总览简报。
- **换档提速**：当前为 0 元档（Actions 5 分钟）。要稳定 1–2 分钟：把同一份代码部署到腾讯云函数/轻量服务器/常开主机，用 cron/systemd 每 1–2 分钟执行 `python main.py`；状态文件改放该主机/对象存储并避免与 Actions 双写。代码无需改动。
- **恢复草稿/回滚**：所有状态与代码在 git 中，可回退提交；若状态文件损坏，程序会自动退回初始状态并重新建基线，不会用历史刷屏。

---

## 9. 已知限制与说明

- GitHub Actions cron 存在 5–20 分钟甚至更久的触发延迟，这是 0 元档的固有代价；本实现用 4 小时补发窗口保证早晚报不漏。
- `ntfy.sh` 公共服务的国内连通性、限流与其自身可用性不受控制；上线前必须实测（见测试文档）。若不稳定，P0 会由 PushPlus + 邮件兜底继续工作，但双通道/雷达需迁移自建或更换通道。
- `Hugging Face Blog` 在本次开发环境因代理失败未能验证解析，已保留在源清单中；Actions 运行后若仍失败，日志与 Summary 会列出该源，不影响其他源。
- 微信服务号消息折叠、系统勿扰/省电策略可能弱化提醒；P0 已加推 ntfy，PushPlus 公众号建议星标并允许微信后台。
- 热点雷达 TrendRadar 是独立开源项目（GPL-3.0），不在本仓库内且本次未做端到端测试；接入步骤与硬性链接规则注意事项见 `docs/trendradar.md`。
- 公共 `ntfy.sh` 主题无鉴权，任何知道主题名即可读取，切勿发送隐私/凭据信息（本程序只发公开资讯标题与链接）。
- 推送消息的原文地址来自源站 RSS/JSON；若源站链接后期失效，本程序不做存档代理。

---

## 10. 本地命令速查

```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\python.exe    macOS/Linux: ./.venv/bin/python
pip install -r requirements.txt

python -m unittest discover -s tests -v     # 18 个单元测试
python main.py --demo                        # 抓取真实源生成样张到 samples/（不发送、不写状态）
python main.py --test-notify                 # 发【系统】测试消息到已配置通道
python main.py --dry-run                     # 演练：不发送、不写状态
python main.py                               # 正式运行一次（首次建基线）
```

更详细的逐项测试与排查见 `docs/部署与测试操作步骤.md`。
