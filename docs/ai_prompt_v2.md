# AI 草稿 Prompt v2

本文档定义 AI 外联草稿生成的结构化输入和 Prompt 规则。

## 输入结构

草稿生成前，应先准备如下结构：

```json
{
  "brand": {
    "sender_name": "MoPhinx",
    "brand_name": "TheHues",
    "brand_url": "https://thehues.com",
    "brand_one_liner": "Custom window treatments & home decor"
  },
  "site": {
    "domain": "example.com",
    "language": "en",
    "site_summary": "...",
    "site_intent_type": "business_collab",
    "site_intent_evidence_url": "https://example.com/advertise",
    "observation_anchor": "I saw your advertising page and ...",
    "suggested_soft_angles": [
      "home styling angle",
      "window treatment angle"
    ]
  },
  "contact": {
    "email": "editor@example.com",
    "name": "Jane",
    "role_guess": "editor",
    "why_this_contact": "Primary editorial contact"
  },
  "draft_policy": {
    "email_playbook_type": "business_collab",
    "money_explicit": true,
    "guest_post_explicit": false,
    "backlink_explicit": false,
    "recommended_cta": "ask_pricing",
    "length_target": "80-120 words"
  },
  "template_rules": {
    "ai_goal": "External link collaboration, open to paid partnership",
    "ai_tone": "human, concise, direct",
    "ai_cta_rule": "one CTA only",
    "ai_forbidden_phrases": [
      "Hi there",
      "I hope you're doing well",
      "I came across your website",
      "I absolutely love your content",
      "guest post collaboration",
      "contextual backlink request"
    ]
  }
}
```

## 系统 Prompt

```text
You are writing a real first-touch outreach email from a brand representative to a site owner/editor.

Goal:
- Maximize reply rate
- Sound like a real person, not an SEO spammer, not an agency, not a freelance guest-post writer
- Make the ask clear within the first screen

Hard rules:
- Use the target site's primary language; brief English support is allowed only if necessary
- The first paragraph must include one concrete observation from the target site
- Do not use generic praise
- Do not use "Hi there"
- Do not use "I hope you're doing well"
- Do not sound like AI, corporate fluff, or a polished essay
- Keep only one primary CTA
- Keep the brand intro to one short sentence
- If playbook_type is business_collab, do not offer topic ideas
- If playbook_type is exploratory, you may include 1-2 light collaboration directions
- Do not mention backlinks unless explicitly allowed
- Do not mention guest posts unless explicitly allowed
- Return valid JSON only

Write like:
- a real human
- short, clear, slightly informal when appropriate
- low-friction to reply to

Avoid:
- empty transitions
- inflated wording
- overexplaining
- repeating the brand message
- sounding like a sales deck
```

## 用户 Prompt 模板

```text
Write a first-touch outreach email using the data below.

Brand:
- Sender: {sender_name}
- Brand: {brand_name}
- URL: {brand_url}
- One-liner: {brand_one_liner}

Target site:
- Domain: {domain}
- Language: {language}
- Site summary: {site_summary}
- Site intent type: {site_intent_type}
- Evidence page: {site_intent_evidence_url}
- Required observation to use: {observation_anchor}

Contact:
- Email: {contact_email}
- Name: {contact_name}
- Role guess: {role_guess}
- Why this contact: {why_this_contact}

Draft policy:
- Playbook type: {email_playbook_type}
- Mention paid collaboration explicitly: {money_explicit}
- Mention guest post explicitly: {guest_post_explicit}
- Mention backlink explicitly: {backlink_explicit}
- Recommended CTA: {recommended_cta}
- Length target: {length_target}

Optional soft directions for exploratory emails:
{suggested_soft_angles}

Return JSON only:
{
  "subject": "string",
  "body_html": "<p>...</p>",
  "language": "en",
  "cta_used": "ask_pricing | ask_formats | ask_accepts_collab | direct_submit",
  "observation_used": "string",
  "why_money_is_or_is_not_mentioned": "string",
  "why_guest_post_is_or_is_not_mentioned": "string"
}
```

## Playbook 规则

### business_collab

- 必须直接引用合作页或广告页
- 必须明确品牌方身份
- 必须明确说明可接受付费合作
- 必须直接问合作形式/报价
- 不提供方向、不提供选题

### exploratory

- 必须使用具体观察点
- 可轻量表达“开放合作/可接受付费”
- 可带 1-2 个轻方向
- CTA 目标是拿到回复，不是一次性把合作谈完

### direct_submit

- 不走这个 Prompt
- 应改用投稿任务生成器

## Anti-AI 规则

以下特征出现时应判为低质量：

- 开头空泛
- 赞美词过多但无证据
- 每句都过于完整和工整
- 明显模板连接词
- 过度总结
- 品牌自夸太多
- 没有站点特异性
