# 高质量邮件策略

本文档定义 outreach_automation 在“高质量首封邮件”上的目标、站点分型、字段设计与决策逻辑。

## 目标

系统生成的首封邮件，不追求“写得好看”，而追求以下结果：

- 让站长/编辑在 3-5 秒内看明白来意
- 让对方感到这不是 SEO 群发或外包写手模板
- 让邮件的合作路径符合目标站已有流程
- 以回复率为优先指标，而不是打开率或文采

## 核心原则

- 先分型，再写邮件。不同站点不能共用同一套邮件逻辑。
- 邮件必须单一意图，不混问。
- 首段必须有具体观察点，禁止泛泛夸赞。
- 邮件长度必须克制。
- 商务页站点可以更直接，普通内容站要更轻、更像真人试探。
- 投稿站点应进入直投流程，而不是再发询问邮件。

## 站点分型

### `direct_submit`

适用信号：

- `write for us`
- `contribute`
- `submission guidelines`
- `guest post guidelines`
- 明确的投稿邮箱或投稿表单

处理：

- 不生成询问型首封邮件
- 进入直投任务流

### `business_collab`

适用信号：

- `advertise`
- `media kit`
- `sponsor`
- `partner with us`
- `paid collaboration`
- `pricing` / `rates`

处理：

- 首封邮件直接询问合作形式与报价

### `exploratory`

适用信号：

- 没有明确合作页
- 没有明确投稿页
- 站点主题相关，且可投

处理：

- 首封邮件目标是拿到回复，确认是否接受合作

### `reject`

适用信号：

- 明确拒绝 unsolicited pitches
- 明确只走固定流程，且系统不适合跟进
- 语言不匹配且无英文入口
- 站点不适合外链合作

处理：

- 不发

### `manual_review`

适用信号：

- 商务/投稿/普通合作信号冲突
- 联系人角色和站点流程不一致
- 页面证据不足

处理：

- 人工判断

## 邮件策略

### 商务合作型

目标：

- 直接问清合作形式和报价

要求：

- 80-120 词
- 不给选题
- 可直接提 `paid collaboration` / `sponsored content` / `brand partnership`
- 可引用合作页或广告页
- 只保留一个 CTA

默认 CTA：

- `If you have a media kit, rate card, or preferred collaboration formats, happy to take a look.`

### 普通试探型

目标：

- 拿到回复
- 确认是否接受合作

要求：

- 100-150 词
- 首段必须有 1 个具体观察点
- 默认不直接强调 guest post
- 默认不直接说 backlink
- 可以轻量表达“可接受付费合作”
- 可带 1-2 个轻方向

默认 CTA：

- `If you do work with brands on content or sponsored collaborations, happy to send over a couple of ideas.`

### 直投型

目标：

- 遵循对方投稿要求，直接完成提交

要求：

- 不生成询问型邮件
- 输出投稿任务卡

## 联系人选择

### `business_collab`

优先级：

1. 合作/广告/商务邮箱
2. 编辑
3. 通用邮箱

### `exploratory`

优先级：

1. 编辑/内容负责人
2. 站长/品牌负责人
3. 通用邮箱

### `direct_submit`

- 不按发信逻辑选联系人
- 按投稿流程处理

## 新增字段建议

### 域名研究层

- `site_intent_type`
- `site_intent_confidence`
- `site_intent_evidence_url`
- `has_business_page`
- `has_submission_page`
- `has_pricing_signal`
- `email_playbook_type`
- `money_explicit`
- `guest_post_explicit`
- `backlink_explicit`
- `observation_anchor`
- `recommended_cta`
- `suggested_soft_angles`
- `tone_profile`

### 联系人层

- `contact_role_fit`
- `why_this_contact`

### 草稿层

- `draft_strategy_reason`
- `observation_used`
- `why_money_is_or_is_not_mentioned`
- `why_guest_post_is_or_is_not_mentioned`
- `cta_used`
- `email_quality_score`
- `email_quality_flags`

## 决策逻辑

### 是否提钱

- `business_collab`: 是
- `exploratory`: 视站点类型自动判断
- `direct_submit`: 否

### 是否提 guest post

- 仅在投稿/编辑导向站点明确适配时才提
- 商务合作型默认不提

### 是否提 backlink

- 默认不提
- 系统目标是外链，但对外表达应优先使用：
  - `collaboration`
  - `paid collaboration`
  - `brand partnership`
  - `sponsored content`
  - `content collaboration`

## 审核页必须展示的信息

- 站点分型
- 分型证据页面
- 联系人角色匹配原因
- 是否应提钱
- 是否应提 guest post
- 使用的首段观察点
- 推荐 CTA
- 邮件质量分

## 参考

- https://www.seoactionblog.com/dietrick-cyrus-interview/
- https://www.seoactionblog.com/ecommerce-outreach-emails/
- https://www.youtube.com/watch?v=KxSnwLJ71Ks
- https://en.wikipedia.org/wiki/Wikipedia:Signs_of_AI_writing
