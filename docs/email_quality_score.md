# 邮件质量评分规则

用于 AI 草稿的自动质检。目标不是检查“能不能发”，而是检查“值不值得发”。

## 总分

- 满分：100
- 推荐阈值：75
- 低于 75：不允许批量批准
- 低于 60：建议直接重生成

## 评分维度

### 1. Observation Specificity - 20 分

检查：

- 首段是否包含具体观察点
- 是否引用了栏目、页面、合作页或具体内容

扣分：

- 无具体观察点：0
- 只有泛泛夸赞：5
- 观察点模糊但可辨识：10-15

### 2. Intent Clarity - 20 分

检查：

- 前 2 段内是否清楚表达来意
- 是否让对方快速知道你想要什么

扣分：

- 来意不清：0
- 多意图混问：5-10
- 意图清楚：15-20

### 3. Fit to Site Type - 20 分

检查：

- 商务型是否直接询价
- 普通型是否避免过重交易感
- 投稿型是否误发询问信

扣分：

- 与站点类型冲突：0
- 轻微冲突：5-10
- 完全匹配：15-20

### 4. Human Tone - 15 分

检查：

- 是否像真人
- 是否避免 AI 腔、SEO 腔、广告投放腔

扣分：

- 明显 AI 套话：0-5
- 语气一般：8-12
- 自然克制：13-15

### 5. CTA Quality - 10 分

检查：

- 是否只有一个主 CTA
- CTA 是否低摩擦、清晰

### 6. Length Discipline - 5 分

检查：

- 商务型是否在 80-120 词
- 普通型是否在 100-150 词

### 7. Brand Positioning - 5 分

检查：

- 品牌介绍是否克制
- 是否一两句内讲清身份

### 8. Anti-AI Pattern - 5 分

检查：

- 是否命中禁用套路

## 自动拒绝条件

命中以下任一项，直接判失败：

- 开头使用 `Hi there`
- 无具体观察点
- 无明确 CTA
- 纯泛夸
- 商务型却给了长篇选题
- 投稿站生成了询问型邮件
- 出现明显 AI 套话

## 建议输出

评分模块应返回：

```json
{
  "email_quality_score": 82,
  "pass": true,
  "flags": [
    "has_specific_observation",
    "cta_clear",
    "slightly_generic_brand_intro"
  ],
  "reasons": [
    "Observation references the site's advertising page",
    "Intent is clear within the first paragraph",
    "CTA asks for pricing only"
  ]
}
```

## 建议人工审核要点

审核页中至少展示：

- 站点类型
- 观察点
- 是否该提钱
- 是否该提 guest post
- CTA
- 质量分
- 命中风险标签
