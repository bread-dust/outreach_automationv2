# Domain Prescreen 实施方案

## 修订历史

- **v1**（旧）：5 层设计（规则 → 批量AI → 轻抓 → 深抓 → 深度AI），单独建 `domain_prescreen` 表。
- **v2**（当前）：压成 3 层，预筛结果写入现有 `AiResearchCache`，加灰度 flag 平滑迁移。核心修订：
  - **AI 不自己抓网页** —— 我们抓，AI 判
  - **不新建表** —— 加列到 `AiResearchCache`
  - **灰度 flag** —— 老 batch 保持老流程，新 batch 走新流程

---

## 目标

把当前 `导入 → 逐域抓取 → 抓完 enqueue AI` 改成：

`导入 → 规则粗筛 → 首页轻抓+批量AI预筛 → 仅对保留域名深抓 → 深度AI研究`

核心目的不是一次判准，而是前置挡掉明显不值得抓的站点，减少：
- 爬虫时间 / HTTP 请求量 / Playwright 调用
- 深度 AI 的 token 消耗
- 未收录池噪音

---

## 为什么要改

当前链路的问题：
1. **AI 触发太晚**：抓完才 `enqueue_research(domain)`，垃圾域名已经烧过爬虫成本
2. **AI 研究粒度太重**：`research_domain()` 带 web search + 完整策略输出，适合终审，不适合首筛
3. **误成本 > 误判成本**：海量导入场景，宁可前置高召回预筛，不要所有域名都重爬

---

## 为什么不让 AI 自己抓

理论上现代 LLM 可以用 `web_search` / `fetch` 工具自己抓页面判断，批量给 30-50 域让 AI fetch + 分类一次搞定。**实践中这个思路反而更贵、更慢、更不可靠：**

1. **工具调用上限**：单轮 API call 软上限 20-30 次。50 域 × 1-3 fetch = 50-150 次，超了会截断或模型开始"省事"（前 15 个判准，后面胡编）
2. **延迟不可接受**：串行 fetch 每个 3-10s，50 域 ≈ 4 分钟一次调用。Sub2API gateway 2-3 分钟就超时
3. **上下文膨胀**：每个 fetched 页面的 HTML 回填 context，几十万 token，成本飙升
4. **抓取行为失控**：
   - 无法复用刚写的**每域 429 cooldown** + `Retry-After`
   - 无法发自定义 header / cookie
   - 对方 WAF 如果 block 了 OpenAI IP 池就没辙
   - Playwright fallback 用不上
   - 抓取行为无法审计 / 回放
5. **准确率反而低**：实测 AI 自抓 60-70% 准确率，我们抓 + AI 判 85-90% —— 因为喂给 AI 的是干净结构化信号，不是噪声 HTML

**结论**：抓取是我们的核心基础设施，不要外包给 AI。AI 只做它擅长的事 —— 对结构化信号做分类判断。

适合 "AI 自抓" 的只有：
- 深度研究单域（我们现有的 `research_domain()` —— 终审阶段）
- 总量极少 (<10 个) 且没有抓取基础设施（不是我们的场景）

---

## 3 层方案

### Layer 1：规则粗筛（0 token）

**输入**：导入的原始域名

**输出**：`pass` / `review` / `reject` + reason

**判定顺序**（前面命中后面不检查）：

1. **自有品牌白名单**：`kgorge.com` / `nicetown.com` / `thehues.com` → `pass`（避免自己被筛掉）
2. **TLD 黑名单**：`.gov` / `.edu` / `.mil` → `reject`
3. **平台黑名单**（现有 `data/platform_blacklist.txt`）：`reject`
4. **历史 AI 判定复用**：`AiResearchCache` 里存在且 `effective_fitness = unfit` + 30 天内 → `reject`
5. **低价值/UGC 关键词**（域名 substring 命中）：
   - UGC/聚合：`reddit/quora/fandom/medium/substack/wikia/stackexchange`
   - 目录/优惠券：`coupon/deal/directory/listing/promo`
   - → `reject`（这些类别判断高置信）
6. **可疑竞品关键词**（域名 substring 命中）：
   - `curtain/curtains/blind/blinds/shade/shades/drapery`
   - → `review`（**不 reject**，因为有些竞品站有 blog/partner 页）
7. **默认** → `pass`（让 Layer 2 AI 细判）

**重要原则**：规则层宁保守不激进。只对高置信类别 reject，其余进 Layer 2。

---

### Layer 2：首页轻抓 + 批量 AI 预筛（低 token）

**分工**：

```
我们做（requests / BeautifulSoup，已有设施）：
  - 并发 fetch 首页（10-20 并发，复用 cooldown 机制）
  - 提取: title / meta[name=description] / nav 文本 / footer 文本 / h1
  - 打包成 ~500 字符的 "domain profile"

AI 做（一次 API call 吃 20-30 域）：
  - 看 profile 判 pass / review / reject + reason
  - 不抓页面、不 web search、不调工具
  - 输出 JSON 数组
```

**AI prompt 结构**（摘要）：

```
You are classifying websites for outreach fitness.
For each of the following sites, decide: pass / review / reject.

Criteria:
- PASS: editorial / blog / media / brand content / industry publication
- REJECT (high confidence only):
    - direct competitor selling curtains/blinds/shades with no content assets
    - marketplace / coupon aggregator / UGC / gov/edu
    - parked / error / cloudflare wall page
- REVIEW: unclear, partial signals, or might have blog/partner page worth exploring

Judge English and non-English sites equally.
Output JSON array: [{"domain": "...", "status": "pass|review|reject",
                     "reason": "...", "site_guess": "editorial|ecommerce|...",
                     "confidence": 0.0-1.0}]
```

**批次策略**：
- 默认 batch size: 30
- 导入后立刻 flush，不等凑数（用户体验优先）
- 跨 batch 去重：同域 30 天内 `prescreened_at` 有值则复用，不再调 AI
- 失败兜底：AI 调用失败 → 标 `review`，让 Layer 3 人工或深抓兜底

**成本估算**（按 GPT-5-mini 粗算）：
- 30 域 × ~500 字符 profile = ~8k input token
- 输出 ~2k token JSON
- **约 $0.01-$0.03 一批**，比 AI 自抓便宜 30-50 倍

---

### Layer 3：深抓 + 终审

**深抓**（`crawl_single_domain` 现有流程，加预算分级）：
- `prescreen = pass` → 完整 budget（`CRAWL_PAGE_LIMIT = 10`，follow = 3）
- `prescreen = review` → 半 budget（page = 5，follow = 1）
- `prescreen = reject` → **不建 CrawlTask**

**深度 AI 终审**（现有 `research_domain()`）：
- 仅对深抓出产 StagedContact 且 prescreen != reject 的域调用
- 产出合作策略 / 邮件 playbook / 详细 fitness
- 最终 `effective_fitness = fitness_override OR domain_fitness`

---

## 数据模型改动

**新增列**到 `AiResearchCache`（不新建表）：

```sql
prescreen_status       VARCHAR(10)   -- pass / review / reject / null
prescreen_reason       TEXT          -- 规则名或 AI 理由
prescreen_stage        VARCHAR(10)   -- rule / ai / manual
prescreen_site_guess   VARCHAR(30)   -- editorial/ecommerce/competitor/marketplace/ugc
prescreen_confidence   REAL          -- 0.0-1.0
prescreened_at         DATETIME
prescreen_needs_refresh BOOLEAN      -- 后续轻抓证据与缓存冲突时置位
```

**新增列**到 `CrawlBatch`（灰度 flag）：

```sql
prescreen_mode  VARCHAR(20) DEFAULT 'legacy'   -- legacy / v2
```

**效果**：
- `legacy`：老流程，不跑预筛
- `v2`：新流程，import 时跑 Layer 1+2，reject 不建 task

---

## 改造步骤（按优先级）

| 序 | 内容 | 工作量 | 价值 | 依赖 |
|---|---|---|---|---|
| 1 | `AiResearchCache` 加预筛列 + migration；`CrawlBatch` 加 `prescreen_mode` | 0.5 天 | 基础 | — |
| 2 | `prescreen_rules()` 扩展现有 `_is_platform_blacklisted` 为三分类，结果写入 `AiResearchCache` | 0.5 天 | 立即生效，0 token | 1 |
| 3 | `import_domains` 改造：走 Layer 1，按 `prescreen_mode` 决定是否建 CrawlTask | 0.5 天 | 阻止垃圾进抓取 | 1, 2 |
| 4 | `light_fetch_profile(domain)` + `prescreen_batch(domains)`（新 service `prescreen.py`） | 1.5 天 | 核心节省 | 1 |
| 5 | 抓取器按 `prescreen_status` 调 page/follow limit | 0.3 天 | 尾部节省 | 1, 2 |
| 6 | UI（staged.html / ai_research.html）加预筛状态列 + 筛选 | 0.5 天 | 可观察性 | 1 |
| 7 | TTL（30 天）+ `needs_refresh` 触发（轻抓证据矛盾时置位） | 0.5 天 | 长期正确性 | 4 |

**总计**：约 **4 天**。

**关键路径**：1 → 2 → 3（MVP，立即减少垃圾进 task）→ 4（最大节省）→ 5/6/7。

---

## 误杀控制

两个关键护栏：

1. **规则层只对高置信类别 reject**，其余 review（交给 Layer 2 或人工）
2. **审计影子表**：上线第一周把"被 Layer 1/2 reject 的域"**照常写入 AiResearchCache 但不建 CrawlTask** + 写 EventLog。发现误杀可以手动翻回 review 触发重新走流程。

---

## 缓存 / TTL

- `prescreened_at` + 30 天 TTL：同域再次导入，30 天内直接复用
- `prescreen_needs_refresh` 触发场景：
  - Layer 3 深抓时发现证据与 prescreen verdict 矛盾（例：prescreen = reject，但实抓发现 `/blog` 路径 + 活跃文章）
  - 手动清除缓存（admin endpoint）
  - TTL 过期自动触发

---

## 风险 + 回滚

| 风险 | 缓解 |
|---|---|
| 新流程误杀好域 | 灰度 flag + 影子审计，发现后手动重跑 |
| AI prescreen API 故障 | 失败标 `review`，不阻断 pipeline |
| 成本估算偏高 | 批次大小可调；失败一次不重试（成本可控） |
| 老 batch 受影响 | `prescreen_mode = legacy` 保持原样 |

**回滚**：所有新列 nullable，`prescreen_mode = legacy` 即回退老流程，无需删除数据。

---

## 下一步

按优先级 1→2→3 先做 MVP，合并后再决定 4-7 的节奏。
