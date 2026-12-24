# 提案：给 BOSS 直聘与小红书采集补上节奏控制与风控预防

> 这是一份基于代码审查的改进提案，只讨论方向，不改采集代码。是否采纳、做到哪一步由维护者决定。

## 观察

使用 Ego 浏览器采集时，直观感受是「页面打开得很快、点击也很快」：BOSS 直聘的列表、详情页连续翻动，小红书的笔记详情一页接一页，中间几乎看不到停顿。截图里同时存在 `jobflow-auth`、`jobflow-auth-check-…`、`jobflow-xhs-collect` 三个任务空间，其中两个标为「运行中」。

![Ego 浏览器任务空间](assets/risk-ego-spaces.png)

项目已有明确边界（`README.md`「合规边界与免责声明」）：不逆向接口签名、不绕过验证码，遇风控自动暂停并交还本人处理，并提示用户自行控制频率。本提案不讨论「绕过」，只讨论**在不触发风控的前提下把节奏做得更像人、更有节制**。

## 现有防护盘点（已经有的）

审查了 `jobflow/safety.py`、`jobflow/collectors/ego_collect.py`、`jobflow/scripts/_shared.mjs`、`boss_collect.mjs`、`xhs_collect.mjs`、`boss_send.mjs` 后，确认现有防护包括：

| 防护 | 位置 | 具体值 |
| --- | --- | --- |
| 每日配额 | `safety.py:12-13` | 页面：BOSS 80 / 小红书 90 / 实习僧 80 / 官网 40；详情：BOSS 45 / 小红书 45 / 实习僧 45 / 官网 30；按 `Asia/Shanghai` 跨日重置 |
| 冷却 | `safety.py:14`、`ego_collect.py:54-58,109-110` | `paused_risk` 120 分钟、`auth_expired` 30 分钟；冷却期内直接跳过该渠道 |
| 风控 / 登录墙检测 | `_shared.mjs:56-92` | 识别「安全验证 / 人机验证 / 滑动验证 / 访问过于频繁 / 操作过于频繁 / captcha / too many requests」等文本、验证码 iframe 与滑块选择器、风险 URL；每次 `navigate` / `clickObserved` 后都检查，命中即抛 `BrowserPause` 并整轮停止 |
| 单轮上限 | `ego_collect.py:91-100`、脚本内 `takeBudget()` | 全量超时 600s、轻扫 90s；轻扫页面 `1 + min(查询数, 4)`、详情 ≤ 10；整轮按 `max_pages_budget` / `max_details_budget` 计数 |
| 查询轮转 | `_shared.mjs:249-258`、`safety.cursor` | 记录 `next_query_idx`，每轮从不同城市 / 关键词起跑 |
| 发送侧节奏 | `boss_send.mjs:153-154` | `delay_seconds` 夹在 45–120s、`dwell_seconds` 夹在 8–15s，`pacedWait()` 分段等待，`daily_limit` 默认 20 |

结论：**「触发后停机」和「总量封顶」是有的，而且做得比较完整**；缺的是「触发前的节奏控制」和「触发后的升级退避」。

## 差距与风险点

### 1. 页面与点击间隔是固定短抖动，偏快

- BOSS（`boss_collect.mjs`）：列表加载后 `sleep(700, 1300)`；进详情前 `sleep(750, 1400)`、打开后 `sleep(350, 650)` 就读取。连续两个详情之间的间隔平均只有 **1.1–2.0 秒**。
- 小红书（`xhs_collect.mjs`）：进笔记前 `sleep(1000, 1800)`、打开后 `sleep(450, 850)`，约 **1.5–2.6 秒**一个笔记。
- 点击更密：小红书 `sortLatest()` 里第一次点击后只 `sleep(300, 550)` 就点第二次（`xhs_collect.mjs:131-139`）；`clickPage` 是 DOM 级点击，没有鼠标移动轨迹或悬停停顿。
- 等待时长是**固定随机区间**，与页面真实加载耗时、响应快慢无关；响应越慢不会自动等更久。

### 2. 只有「事后停机」，没有「事前降速」

- 检测依赖页面已经出现验证码或风控文案；对**软信号**没有感知：HTTP 429 / 403 / 503、页面响应耗时突然变长、列表连续为空或出现风控页变体、登录态被降级，都不会触发降速或提前收手。`takeBudget()` 只按配置数字计数，不看结果质量。
- 风控后的重试策略是「整轮结束 + 固定冷却」；冷却到期后下一次定时任务直接按原节奏全速恢复，没有「先轻探一页再恢复」的缓冲。
- 冷却时长不升级：第二次、第三次 `paused_risk` 仍是 120 分钟，也没有「同一天多次触发就停到次日」的机制。

### 3. 配置上限偏大，实际节流靠的是预算数字而非节奏

- 小红书：脚本默认 `max_pages_per_keyword ?? 18`、`max_new_posts_per_keyword ?? 15`、`max_feed_pages ?? 8`（`xhs_collect.mjs:228-231`），而 `m0-intent.example.yaml` 没有覆盖 `max_pages_per_keyword`；每篇笔记最多还会下载 4 张海报图（`capturePosters` 走 `page.fetch`，`xhs_collect.mjs:179-180`）。
- BOSS：`max_feed_pages ?? 8`、`max_pages_per_keyword ?? 4`、`max_feed_jobs ?? 25`。
- 每日配额 90 页 / 45 详情，单轮超时 600s；按上面的间隔，45 个详情约 90–120 秒就能跑完，**离 600s 上限还有大量余量**——说明当前的实际瓶颈只是数字预算，不是节奏。
- 轻扫更密：`ego_collect.py:97` 把轻扫详情压到 ≤ 10、超时 90s，10 个详情在 90 秒内约 **6.7 次 / 分钟**，比全量还快；而定时模板（`docs/prompts-and-schedule.md`）一天跑 3 次轻扫 + 1 次全量。

### 4. 没有时段约束与并发闸门

- 无人值守定时可在任意时段运行，没有 quiet hours（例如深夜）或起始时间抖动；cron 模板是固定整点（08:30、12:30、17:30、21:30）。
- `m2.lock` 只保证 m2 命令互斥；授权检查等其他任务仍可能与采集同时操作同一平台的浏览器会话。截图里同时出现多个任务空间，是否属于正常回收延迟需要作者确认。

### 5. 可观测与可配置不足

- 间隔是脚本里的硬编码魔数；发送侧有 `delay_seconds` / `dwell_seconds` 可配并夹紧，采集侧没有任何配置项。
- `crawl_runs` 只记最终状态；没有「风控事件」记录（何时、哪个平台、什么信号、触发前节奏），工作台「更新与定时」也只显示当日用量与冷却。
- `tests/test_safety_and_perf.py` 覆盖了每日配额、冷却与跨日重置，但没有节奏夹紧、退避升级相关用例（因为功能还不存在）。

## 建议

### P1 · 统一节奏层（低成本、立刻降低风险）

- 把脚本里的 `sleep(...)` 魔数收敛成 `_shared.mjs` 的 `pace(kind)`：`page`（列表页）、`detail`（详情页）、`query`（查询之间）、`rest`（长停顿），参数可按平台覆盖。建议保守默认：
  - BOSS：页面 1.5–3.0s、详情前 2.0–4.0s、详情后 0.8–1.5s、每 8–10 个详情插入 20–45s 长停顿、查询之间 5–10s。
  - 小红书：比 BOSS 再慢一档（例如详情 2.5–5.0s、每 6–8 个详情长停顿、海报下载之间 0.8–1.5s）。
  - 保留随机抖动；加一个简单自适应：以 `page.goto` 耗时或 `domcontentloaded` 耗时为基线，响应越慢等待越长（例如取 `max(基础间隔, 基线 × 1.5)`）。
- 硬夹紧：仿照 `boss_send.mjs:153-154` 的 `seconds(config.delay_seconds, 45, 120)` 做法，在脚本入口对配置值做上下界夹紧，避免用户把间隔配成 0。
- 轻扫降密：轻扫详情从 ≤ 10 收到 5–6，或超时从 90s 放宽到 150s，并拉长详情间隔；轻扫只扫自然流 + 2 组关键词。
- 默认配置收敛：`config/m0-intent.example.yaml` 给小红书补 `max_pages_per_keyword: 6`（覆盖脚本默认 18）、`max_new_posts_per_keyword: 10`；BOSS `max_feed_jobs: 15`；`m0 validate` 对超过建议值的配置给 warning。

### P2 · 触发前预防与触发后升级

- 软信号识别：在 `navigate` 的回执里检查 HTTP 状态（429 / 403 / 503）、响应耗时异常、列表连续为空、登录态疑似失效；命中时不等到验证码出现，直接整轮收手并按 `paused_risk` 记冷却。需要先确认 Ego 的 `page.goto` 回执是否暴露状态码；若不暴露，至少用耗时与空结果做代理信号。
- 冷却升级：同一平台当天第 n 次 `paused_risk` → 冷却 `120min × 2^(n-1)`，封顶到当日结束；记录 `safety.risk_events:<platform>`（时间、原因、触发前节奏、页面 URL），连续多次或一天 ≥ 2 次自动暂停该渠道到次日，并在简报中明示。
- 恢复缓冲：冷却结束后的第一轮只做「轻探」（1 页自然流、0–2 个详情），成功后再恢复常规节奏。
- 时段约束：无人值守默认只在 08:00–23:00 运行，可配置；命令入口加 0–15 分钟随机起始抖动（cron 不好表达，放在 CLI 侧做）。

### P3 · 可观测与配置化

- 配置项建议放在**不参与 `m0_search_hash` 的键**（例如新增顶级 `pacing:`，或挂在 `workflow:` 下）——`m0_search_hash` 覆盖 `collect + rules + semantic + target_tracks`，节奏不是搜索条件，放错位置会导致每次改间隔都提示「需要重跑寻岗」。
- 工作台「更新与定时」展示：各渠道今日用量 / 上限、当前冷却、最近风控事件与最近一次验证出现时间。
- 落库方式建议用 `meta` 键值（如 `safety.risk_events:<platform>`），不动六表模型、不做 schema 迁移。
- 补测试：节奏参数夹紧、冷却指数升级、软信号识别（可把判断逻辑抽成纯函数便于测试）。

## 需要作者拍板的问题

1. **默认降速会拉长单轮时间**：是否接受更保守的默认值（可能影响每天 4 轮覆盖量），还是只做「可配置 + 夹紧」、默认保持现状？
2. **节奏参数放哪**：新增顶级 `pacing:` 还是挂在 `workflow:` 下？核心是不能进 `m0_search_hash`。
3. **软信号能做到哪一层**：取决于 Ego 的 `page.goto` 回执是否给出状态码与耗时；若拿不到，是否接受用耗时 / 空结果做代理信号？
4. **风控后的强策略**：是否要「验证码出现即整轮停止 + 当日该渠道降为只轻探」？这可能让某些天几乎没有采集量。
5. **多任务空间并发**：是否需要平台级的串行闸门（同一平台同一时刻只允许一个任务空间操作）？

## 实现涉及位置

- `jobflow/scripts/_shared.mjs`：新增 `pace()` 与自适应等待；`navigate` / `clickObserved` 回执检查（HTTP 状态、耗时）。
- `jobflow/scripts/boss_collect.mjs`、`xhs_collect.mjs`：替换硬编码 `sleep(...)`；长停顿插入点；`xhs` 海报下载间隔；`sortLatest` 的两次点击间隔。
- `jobflow/safety.py`：冷却升级（`set_cooldown` 支持 `multiplier` / `until_next_day`）、`risk_events` 读写、时段判断；`DEFAULT_COOLDOWN_MINUTES` 保留兼容。
- `jobflow/collectors/ego_collect.py`：把 pacing / risk 配置透传给脚本；轻扫预算与超时；冷却后轻探标记。
- `jobflow/m0.py`：`pacing` / `risk` 配置解析与校验（不影响 `m0_search_hash`）；`m0 validate` 的建议值 warning。
- `jobflow/web/static/app.js` 与 `server.py`：工作台展示风控事件（可选，P3）。
- 文档：`docs/system-plan.md` 第 4 节 M2 段落、`docs/prompts-and-schedule.md` 定时说明、`README.md` 合规边界补充「节奏控制」一句。
- 测试：`tests/test_safety_and_perf.py` 补冷却升级与配置夹紧用例。

## 验证建议

1. 用合成演示库跑一次 `m2 refresh --authorized-only`，在日志里核对实际间隔分布（应落在新的区间内）与长停顿是否出现。
2. 模拟软信号（例如拦截返回 429 / 空列表）验证提前收手与冷却升级。
3. 验证配置夹紧：把间隔配成 0 / 极大值，确认被夹到上下界。
4. 验证改 pacing 不改变 `m0_search_hash`、不触发「需要重跑寻岗」提示；改 `collect` 才触发。
5. 运行 `tests/` 与 `tests/test_docs_hygiene.py`。

---

本提案只新增文档与截图，未改动任何采集或风控代码。
