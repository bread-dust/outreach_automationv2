"""AI draft generation service.

This layer turns domain research + contact selection into first-touch outreach
emails that follow the playbook chosen during AI research.
"""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, TimeoutError, as_completed
from datetime import datetime
from html import unescape

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.ai_client import chat_completion, parse_ai_json
from core.config import AI_DRAFT_TIMEOUT, get_ai_model
from core.models import (
    AiDraft,
    AiResearchCache,
    Contact,
    Plan,
    PlanRecipient,
    SenderAccount,
    Site,
    Template,
)
from services.events import log_event

logger = logging.getLogger(__name__)


DRAFT_STATUS_PENDING = "\u5f85\u751f\u6210"
DRAFT_STATUS_GENERATED = "\u5df2\u751f\u6210\u5f85\u5ba1\u6838"
DRAFT_STATUS_EDITED = "\u5df2\u4eba\u5de5\u4fee\u6539"
DRAFT_STATUS_APPROVED = "\u5df2\u6279\u51c6\u5f85\u53d1\u9001"
DRAFT_STATUS_SENT = "\u5df2\u53d1\u9001"
DRAFT_STATUS_DISCARDED = "\u5df2\u5e9f\u5f03"

PLAN_STATUS_GENERATING = "\u751f\u6210\u4e2d"
PLAN_STATUS_REVIEW = "\u5f85\u5ba1\u6838"
PLAN_STATUS_ERROR = "\u5f02\u5e38"
PLAN_GENERATION_TIMEOUT_BASE = 180
PLAN_GENERATION_TIMEOUT_PER_RECIPIENT = 75
PLAN_GENERATION_TIMEOUT_MAX = 900


class GenerationCancelled(Exception):
    """Raised by a worker when the plan's generation_token no longer matches.

    Triggered by user-initiated cancel-generate, by a timeout in the driver,
    or by a fresh /generate that started before stragglers from the previous
    run finished. Workers raise this to roll back rather than write into a
    plan they no longer own.
    """

QUALITY_APPROVAL_THRESHOLD = 75
QUALITY_REGENERATE_THRESHOLD = 60
DRAFTABLE_PLAYBOOKS = {"business_collab", "exploratory"}
UNSENT_ACTIVE_DRAFT_STATUSES = (
    DRAFT_STATUS_GENERATED,
    DRAFT_STATUS_EDITED,
    DRAFT_STATUS_APPROVED,
)

DEFAULT_FORBIDDEN_PHRASES = [
    "Hi there",
    "I hope you're doing well",
    "I came across your website",
    "I absolutely love your content",
    "guest post collaboration",
    "contextual backlink request",
]
GENERIC_PRAISE_PHRASES = [
    "love your content",
    "great website",
    "amazing content",
    "really enjoyed your site",
    "big fan of your blog",
]
AIISH_PHRASES = [
    "I hope you're doing well",
    "I came across your website",
    "I would love to",
    "I wanted to reach out",
    "I am reaching out because",
    "thrilled",
    "delighted",
    "synergy",
    "meaningful collaboration",
]

# Words too common to serve as evidence that an observation was used in body text
_OBSERVATION_STOPWORDS = frozenset({
    "about", "after", "being", "could", "doing", "every", "found",
    "going", "looking", "might", "never", "other", "really", "right",
    "should", "since", "spent", "still", "their", "there", "these",
    "thing", "those", "through", "under", "where", "which", "while",
    "would", "yours",
})

# Unicode-aware word extraction for observation matching.
# \w with re.UNICODE matches letters from any script (CJK, Cyrillic, etc.).
# Minimum 4 chars filters ultra-common function words across languages
# (en: "the/and", de: "ich/der/die", fr: "les/des", etc.).
_OBS_WORD_PATTERN = re.compile(r'\b\w{4,}\b', re.UNICODE)

# CJK character ranges — used to detect non-Latin observation text and
# switch from word-based to substring-based matching.
_CJK_RANGE = re.compile(r'[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]')


def _observation_in_body(observation: str, body_lower: str) -> bool:
    """Check whether observation content is reflected in the body text.

    For Latin-script observations: extract distinctive words (4+ chars,
    Unicode-aware) and check at least 1 appears in the body.
    For CJK / non-Latin observations: build 4-char sliding-window n-grams
    from each CJK character run and check if any appear in the body.
    """
    if not observation:
        return False

    obs_lower = observation.lower()

    # CJK path: sliding-window n-grams (4 CJK chars ≈ a meaningful phrase)
    if _CJK_RANGE.search(obs_lower):
        cjk_runs = re.findall(r'[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+', obs_lower)
        ngram_len = 4
        tokens: set[str] = set()
        for run in cjk_runs:
            if len(run) < ngram_len:
                continue
            for i in range(len(run) - ngram_len + 1):
                tokens.add(run[i:i + ngram_len])
        if tokens:
            return any(tok in body_lower for tok in tokens)
        # Mixed CJK + Latin with no usable CJK runs: fall through to word path

    # Latin / general path
    obs_words = {w.lower() for w in _OBS_WORD_PATTERN.findall(observation)}
    obs_words -= _OBSERVATION_STOPWORDS
    if not obs_words:
        return False  # nothing to verify
    return any(w in body_lower for w in obs_words)

# Body signals for each CTA type — at least one must appear in the body
# for the CTA to count as "actually present in the email".
_CTA_BODY_SIGNALS = {
    "ask_pricing": ["pricing", "rates", "rate card", "cost", "budget", "investment", "fee"],
    "ask_formats": ["formats", "options", "types of", "what kind", "how do you", "opportunities"],
    "ask_accepts_collab": ["collaborate", "collaboration", "partnership", "work with",
                           "open to", "interested in", "brands"],
    "direct_submit": ["submit", "submission", "guidelines", "contribute", "pitch"],
}

# Generic CTA phrases that indicate the body asks the recipient to respond.
# Bare "?" is intentionally excluded — a question mark alone (e.g. "Is this
# the right address?") is not evidence of an actionable CTA.  We require
# phrases that carry request intent.
_GENERIC_CTA_SIGNALS = [
    "let me know", "would you be", "could you", "could we",
    "interested in", "open to", "like to discuss", "love to discuss",
    "love to explore", "happy to", "would that work", "does that sound",
    "shall we", "can we", "want to chat",
]

_PLAYBOOK_INTENT_SIGNALS = {
    "business_collab": ["pricing", "rate", "rates", "media kit", "collaboration", "partnership", "sponsored"],
    "exploratory": ["collaboration", "partner", "brand", "sponsored", "work with brands"],
}

_LOCALIZED_CTA_BODY_SIGNALS = {
    "de": {
        "ask_pricing": ["preise", "preis", "preisliste", "mediadaten", "konditionen", "werbung"],
        "ask_formats": ["formate", "möglichkeiten", "optionen", "werbeformate", "kooperationsmöglichkeiten"],
        "ask_accepts_collab": ["zusammenarbeit", "kooperation", "partnerschaft", "marken", "offen für"],
        "direct_submit": ["einreichen", "beitrag", "richtlinien", "gastbeitrag", "einsenden"],
    },
    "ja": {
        "ask_pricing": ["料金", "価格", "媒体資料", "広告料金", "ご料金", "費用"],
        "ask_formats": ["形式", "プラン", "掲載方法", "広告メニュー", "メニュー"],
        "ask_accepts_collab": ["コラボ", "コラボレーション", "提携", "タイアップ", "ブランド"],
        "direct_submit": ["投稿", "寄稿", "応募", "ガイドライン", "提出"],
    },
    "sv": {
        "ask_pricing": ["priser", "pris", "prislista", "mediekit", "annonsering"],
        "ask_formats": ["format", "möjligheter", "alternativ", "samarbetsformer"],
        "ask_accepts_collab": ["samarbete", "partnerskap", "varumärke", "öppna för"],
        "direct_submit": ["skicka in", "bidrag", "riktlinjer", "gästinlägg"],
    },
    "sk": {
        "ask_pricing": ["cenník", "cena", "ceny", "reklama", "mediakit"],
        "ask_formats": ["formáty", "možnosti", "varianty", "spolupráce"],
        "ask_accepts_collab": ["spolupráca", "partnerstvo", "značka", "otvorení"],
        "direct_submit": ["zaslať", "príspevok", "pokyny", "hosťovský"],
    },
    "ru": {
        "ask_pricing": [
            "цена", "цены", "стоимость", "тарифы", "расценки", "прайс",
            "прайс-лист", "медиакит", "медиа кит", "реклама",
            "стоимость размещения", "коммерческое предложение",
        ],
        "ask_formats": [
            "форматы", "варианты", "возможности", "условия",
            "форматы сотрудничества", "виды сотрудничества", "размещение",
            "публикация", "спонсорство",
        ],
        "ask_accepts_collab": [
            "сотрудничество", "сотрудничества", "партнерство", "партнёрство",
            "коллаборация", "бренд", "бренды", "работаете с брендами",
            "готовы к сотрудничеству", "открыты к сотрудничеству",
        ],
        "direct_submit": [
            "отправить", "предложить материал", "публикация", "статья",
            "гостевой пост", "правила публикации", "редакция",
            "авторская колонка", "разместить статью",
        ],
    },
}

_LOCALIZED_GENERIC_CTA_SIGNALS = {
    "de": ["lassen sie mich wissen", "wären sie offen", "hätten sie interesse", "könnten sie", "wäre das interessant"],
    "ja": ["ご興味", "可能でしょうか", "ご相談", "ご共有いただけますか", "ご案内いただけますか", "受け付けていますか"],
    "sv": ["är ni öppna för", "berätta gärna", "skicka gärna", "vore ni öppna för"],
    "sk": ["dajte mi vedieť", "boli by ste otvorení", "máte záujem", "vedeli by ste"],
    "ru": [
        "напишите", "сообщите", "подскажите", "пришлите",
        "можете отправить", "можно узнать", "буду благодарен",
        "буду благодарна", "расскажите", "если вам интересно",
        "открыты ли вы", "работаете ли вы", "можем обсудить",
        "интересно ли вам",
    ],
}

_QUESTION_CTA_MARKERS = ("?", "？")


def _json_loads(raw, default):
    if not raw:
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default


def _normalize_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", (value or "")).strip()


def _strip_html(html: str | None) -> str:
    text = re.sub(r"<br\s*/?>", "\n", html or "", flags=re.I)
    text = re.sub(r"</p>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    return _normalize_text(text)


def _word_count(text: str) -> int:
    return len(re.findall(r"\b[\w'-]+\b", text))


def _contains_phrase(text: str, phrases: list[str]) -> list[str]:
    lowered = text.lower()
    return [phrase for phrase in phrases if phrase.lower() in lowered]


def _language_code(language: str | None) -> str:
    if not language:
        return ""
    return language.strip().lower().replace("_", "-").split("-", 1)[0]


def _merge_signals(*groups: list[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            key = item.lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    return merged


def _cta_signals_for_language(cta: str | None, language: str | None) -> list[str]:
    if not cta:
        return []
    lang = _language_code(language)
    return _merge_signals(
        _CTA_BODY_SIGNALS.get(cta, []),
        _LOCALIZED_CTA_BODY_SIGNALS.get(lang, {}).get(cta, []),
    )


def _generic_cta_signals_for_language(language: str | None) -> list[str]:
    lang = _language_code(language)
    return _merge_signals(
        _GENERIC_CTA_SIGNALS,
        _LOCALIZED_GENERIC_CTA_SIGNALS.get(lang, []),
    )


def _intent_signals_for_playbook(playbook: str, language: str | None) -> list[str]:
    lang = _language_code(language)
    return _merge_signals(
        _PLAYBOOK_INTENT_SIGNALS.get(playbook, []),
        _LOCALIZED_CTA_BODY_SIGNALS.get(lang, {}).get("ask_accepts_collab", []),
        _LOCALIZED_CTA_BODY_SIGNALS.get(lang, {}).get("ask_pricing", []) if playbook == "business_collab" else [],
        _LOCALIZED_CTA_BODY_SIGNALS.get(lang, {}).get("ask_formats", []) if playbook == "business_collab" else [],
    )


def _body_has_signal(body_lower: str, signals: list[str]) -> bool:
    return any(signal.lower() in body_lower for signal in signals if signal)


def _has_question_like_cta(body_text: str) -> bool:
    return any(marker in body_text for marker in _QUESTION_CTA_MARKERS)


def _brand_one_liner(site: Site) -> str:
    if site.brand_description:
        cleaned = _normalize_text(site.brand_description)
        if cleaned:
            return cleaned[:180]
    return "Custom window treatments & home decor"


def _resolve_playbook(research: AiResearchCache) -> str:
    if research.email_playbook_type:
        return research.email_playbook_type
    if research.accepts_guest_post or research.guest_post_url:
        return "direct_submit"
    if research.has_business_page:
        return "business_collab"
    if research.effective_fitness == "unfit":
        return "reject"
    return "exploratory"


def _research_needs_refresh_for_draft(research: AiResearchCache | None) -> bool:
    if research is None:
        return True
    return not bool(
        research.email_playbook_type
        and research.recommended_cta
        and research.observation_anchor
        and research.tone_profile
    )


def _load_recipient_context(db: Session, recipient_id: int) -> dict:
    """Load all context needed for draft generation from a recipient ID."""
    recipient = db.query(PlanRecipient).get(recipient_id)
    if not recipient:
        raise ValueError(f"\u6536\u4ef6\u4eba\u4e0d\u5b58\u5728: {recipient_id}")

    plan = db.query(Plan).get(recipient.plan_id)
    if not plan:
        raise ValueError(f"\u8ba1\u5212\u4e0d\u5b58\u5728: {recipient.plan_id}")

    template = db.query(Template).get(plan.template_id)
    if not template:
        raise ValueError(f"\u6a21\u677f\u4e0d\u5b58\u5728: {plan.template_id}")

    site = db.query(Site).get(plan.site_id)
    if not site:
        raise ValueError(f"\u7ad9\u70b9\u4e0d\u5b58\u5728: {plan.site_id}")

    sender = db.query(SenderAccount).get(plan.sender_id)
    if not sender:
        raise ValueError(f"\u53d1\u4ef6\u8d26\u53f7\u4e0d\u5b58\u5728: {plan.sender_id}")

    contact = db.query(Contact).get(recipient.contact_id)
    if not contact:
        raise ValueError(f"\u8054\u7cfb\u4eba\u4e0d\u5b58\u5728: {recipient.contact_id}")

    research = (
        db.query(AiResearchCache)
        .filter(AiResearchCache.domain == contact.domain)
        .first()
    )
    if _research_needs_refresh_for_draft(research):
        from services.ai_research import research_domain

        try:
            refreshed = research_domain(db, contact.domain, force_refresh=False)
            if refreshed:
                research = refreshed
        except Exception as exc:
            logger.warning(
                "Research refresh before draft generation failed for %s: %s",
                contact.domain,
                exc,
            )

    if not research:
        raise ValueError(
            f"\u8054\u7cfb\u4eba\u57df\u540d {contact.domain} \u5c1a\u65e0 AI \u8c03\u7814\u7f13\u5b58\uff0c\u8bf7\u5148\u6267\u884c\u57df\u540d\u8c03\u7814"
        )

    return {
        "recipient": recipient,
        "plan": plan,
        "template": template,
        "site": site,
        "sender": sender,
        "contact": contact,
        "research": research,
    }


def _build_policy(ctx: dict) -> dict:
    template: Template = ctx["template"]
    research: AiResearchCache = ctx["research"]

    playbook = _resolve_playbook(research)
    if playbook == "business_collab":
        length_target = "80-120 words"
        default_cta_rule = (
            "Ask for collaboration formats and pricing only. Use one CTA. "
            "Do not offer topic ideas."
        )
    elif playbook == "exploratory":
        length_target = "100-150 words"
        default_cta_rule = (
            "Use one CTA focused on whether the site works with brands or sponsored collaborations. "
            "You may include 1-2 light direction ideas."
        )
    else:
        length_target = template.ai_length_target or "n/a"
        default_cta_rule = template.ai_cta_rule or "Do not generate an inquiry email."

    forbidden_phrases = list(DEFAULT_FORBIDDEN_PHRASES)
    if template.ai_forbidden_phrases:
        extra = re.split(r"[\n,]+", template.ai_forbidden_phrases)
        forbidden_phrases.extend([item.strip() for item in extra if item.strip()])

    return {
        "playbook_type": playbook,
        "money_explicit": bool(research.money_explicit),
        "guest_post_explicit": bool(research.guest_post_explicit),
        "backlink_explicit": bool(research.backlink_explicit),
        "recommended_cta": research.recommended_cta or "ask_accepts_collab",
        "length_target": template.ai_length_target or length_target,
        "ai_goal": template.ai_goal or "External link collaboration, open to paid partnership",
        "ai_tone": template.ai_tone or "human, concise, direct",
        "ai_cta_rule": template.ai_cta_rule or default_cta_rule,
        "forbidden_phrases": forbidden_phrases,
        "variation_level": template.ai_variation_level or "medium",
        "extra_instructions": template.ai_extra_instructions or "",
    }


def _build_prompt(ctx: dict) -> list[dict]:
    """Build the chat messages for the AI model."""
    site: Site = ctx["site"]
    sender: SenderAccount = ctx["sender"]
    contact: Contact = ctx["contact"]
    research: AiResearchCache = ctx["research"]
    policy = _build_policy(ctx)

    if policy["playbook_type"] not in DRAFTABLE_PLAYBOOKS:
        raise ValueError(
            f"\u57df\u540d {contact.domain} \u5f53\u524d\u90ae\u4ef6\u7b56\u7565\u4e3a {policy['playbook_type']}\uff0c"
            "\u4e0d\u5e94\u751f\u6210\u9996\u5c01\u8be2\u95ee\u90ae\u4ef6"
        )

    sender_name = site.sender_name_override or sender.display_name or sender.email
    sender_signature = site.sender_signature_override or sender.default_signature or ""
    cooperation_angles = _json_loads(research.cooperation_angles, [])
    key_pages = _json_loads(research.key_pages, [])
    source_urls = _json_loads(research.source_urls, [])
    suggested_soft_angles = _json_loads(research.suggested_soft_angles, [])
    role_guess = contact.outreach_role_guess or contact.position or "unknown"
    why_this_contact = contact.outreach_reasoning or "Selected as the best available contact for this domain."

    system_prompt = f"""You are writing a real first-touch outreach email from a brand representative to a site owner/editor.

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

Forbidden phrases:
{json.dumps(policy["forbidden_phrases"], ensure_ascii=False)}
"""

    user_prompt = f"""Write a first-touch outreach email using the data below.

Brand:
- Sender: {sender_name}
- Brand: {site.name}
- URL: {site.url}
- One-liner: {_brand_one_liner(site)}
- Signature: {sender_signature or sender_name}

Target site:
- Domain: {contact.domain}
- Language: {research.language or "en"}
- Site summary: {research.site_summary or ""}
- Site intent type: {research.site_intent_type or policy["playbook_type"]}
- Evidence page: {research.site_intent_evidence_url or ""}
- Required observation to use: {research.observation_anchor or ""}
- Key pages: {json.dumps(key_pages, ensure_ascii=False)}
- Source URLs: {json.dumps(source_urls, ensure_ascii=False)}

Contact:
- Email: {contact.email}
- Name: {contact.name or ""}
- Role guess: {role_guess}
- Why this contact: {why_this_contact}

Draft policy:
- Playbook type: {policy["playbook_type"]}
- Mention paid collaboration explicitly: {policy["money_explicit"]}
- Mention guest post explicitly: {policy["guest_post_explicit"]}
- Mention backlink explicitly: {policy["backlink_explicit"]}
- Recommended CTA: {policy["recommended_cta"]}
- Length target: {policy["length_target"]}
- Tone profile: {research.tone_profile or "neutral"}
- Template goal: {policy["ai_goal"]}
- CTA rule: {policy["ai_cta_rule"]}
- Extra instructions: {policy["extra_instructions"]}

Optional soft directions for exploratory emails:
{json.dumps(suggested_soft_angles or cooperation_angles[:2], ensure_ascii=False)}

Return JSON only:
{{
  "subject": "string",
  "body_html": "<p>...</p>",
  "research_summary": "short rationale",
  "language": "en",
  "angle_label": "string",
  "source_urls": ["https://..."],
  "draft_strategy_reason": "why this playbook fits",
  "observation_used": "string",
  "why_money_is_or_is_not_mentioned": "string",
  "why_guest_post_is_or_is_not_mentioned": "string",
  "cta_used": "ask_pricing | ask_formats | ask_accepts_collab | direct_submit"
}}"""

    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def _call_ai(messages: list[dict]) -> dict:
    """Call AI and parse the JSON response."""
    system = None
    user_messages = []
    for message in messages:
        if message["role"] == "system":
            system = message["content"]
        else:
            user_messages.append(message)

    content = chat_completion(
        messages=user_messages,
        system=system,
        temperature=0.7,
        json_mode=True,
        timeout=AI_DRAFT_TIMEOUT,
        max_retries=3,
    )
    return parse_ai_json(content)


def _evaluate_quality(
    ctx: dict,
    *,
    subject: str,
    body_html: str,
    observation_used: str | None,
    cta_used: str | None,
) -> tuple[int, list[str]]:
    """Score a draft and return (score, flags)."""
    research: AiResearchCache = ctx["research"]
    site: Site = ctx["site"]
    policy = _build_policy(ctx)

    body_text = _strip_html(body_html)
    subject_text = _normalize_text(subject)
    lowered = body_text.lower()
    draft_language = _normalize_text(ctx["research"].language or "").lower()
    language_code = _language_code(draft_language)
    non_english = bool(language_code and language_code != "en")
    flags: list[str] = []
    score = 0
    hard_fail = False

    if not subject_text or not body_text:
        flags.append("missing_subject_or_body")
        hard_fail = True

    observation_text = _normalize_text(observation_used or research.observation_anchor)
    if observation_text and observation_text.lower() not in {"generic", "none"}:
        # Verify the observation is actually reflected in body text.
        # Uses Unicode-aware word matching + CJK substring fallback.
        if _observation_in_body(observation_text, lowered):
            score += 20
            flags.append("has_specific_observation")
        else:
            score += 5  # metadata exists but body doesn't reflect it
            flags.append("observation_metadata_only")
    else:
        flags.append("missing_specific_observation")
        hard_fail = True

    intent_hits = 0
    if policy["playbook_type"] == "business_collab":
        if _body_has_signal(lowered, _intent_signals_for_playbook("business_collab", draft_language)):
            intent_hits += 1
        # CTA contributes to intent only if body also contains type-specific signals
        if cta_used in {"ask_pricing", "ask_formats"}:
            cta_signals = _cta_signals_for_language(cta_used, draft_language)
            if _body_has_signal(lowered, cta_signals):
                intent_hits += 1
    elif policy["playbook_type"] == "exploratory":
        if _body_has_signal(lowered, _intent_signals_for_playbook("exploratory", draft_language)):
            intent_hits += 1
        if cta_used == "ask_accepts_collab":
            cta_signals = _cta_signals_for_language(cta_used, draft_language)
            if _body_has_signal(lowered, cta_signals):
                intent_hits += 1

    if non_english and intent_hits == 0 and cta_used and _has_question_like_cta(body_text):
        intent_hits = 1
        flags.append("intent_inferred_multilingual")

    if intent_hits >= 2:
        score += 20
        flags.append("intent_clear")
    elif intent_hits == 1:
        score += 10
        flags.append("intent_partially_clear")
    else:
        flags.append("intent_unclear")

    fit_score = 20
    if policy["playbook_type"] == "business_collab":
        if any(word in lowered for word in ["topic idea", "topic ideas", "angle", "angles", "headline", "headlines"]):
            fit_score -= 15
            flags.append("business_email_too_proposal_like")
    elif policy["playbook_type"] == "exploratory":
        if _body_has_signal(lowered, _cta_signals_for_language("ask_pricing", draft_language)) and not policy["money_explicit"]:
            fit_score -= 8
            flags.append("exploratory_too_transactional")
    score += max(fit_score, 0)

    aiish_hits = _contains_phrase(body_text, AIISH_PHRASES)
    generic_hits = _contains_phrase(body_text, GENERIC_PRAISE_PHRASES)
    forbidden_hits = _contains_phrase(body_text, policy["forbidden_phrases"])
    if forbidden_hits:
        flags.extend([f"forbidden_phrase:{item}" for item in forbidden_hits])
    if generic_hits:
        flags.extend([f"generic_praise:{item}" for item in generic_hits])

    human_tone_score = 15
    human_tone_score -= min(len(aiish_hits) * 4, 10)
    human_tone_score -= min(len(generic_hits) * 3, 6)
    if body_text.startswith("Hi there"):
        human_tone_score = 0
        flags.append("opens_with_hi_there")
        hard_fail = True
    score += max(human_tone_score, 0)

    if cta_used:
        # Verify body actually contains call-to-action language, not just metadata.
        # Check type-specific signals first, then fall back to generic CTA signals.
        type_signals = _cta_signals_for_language(cta_used, draft_language)
        has_type_cta = _body_has_signal(lowered, type_signals)
        has_generic_cta = _body_has_signal(lowered, _generic_cta_signals_for_language(draft_language))
        if has_type_cta:
            score += 10
            flags.append(f"cta:{cta_used}")
        elif has_generic_cta or (non_english and _has_question_like_cta(body_text)):
            score += 7  # has a CTA, but not the declared type
            flags.append(f"{'cta_inferred_multilingual' if non_english and not has_generic_cta else 'cta_generic'}:{cta_used}")
        else:
            score += 3  # metadata only, body has no actionable ask
            flags.append(f"cta_metadata_only:{cta_used}")
    else:
        flags.append("missing_cta")
        hard_fail = True

    word_count = _word_count(body_text)
    if policy["playbook_type"] == "business_collab":
        if 80 <= word_count <= 120:
            score += 5
        elif 65 <= word_count <= 140:
            score += 3
            flags.append("length_near_target")
        else:
            flags.append("length_out_of_range")
    elif policy["playbook_type"] == "exploratory":
        if 100 <= word_count <= 150:
            score += 5
        elif 85 <= word_count <= 170:
            score += 3
            flags.append("length_near_target")
        else:
            flags.append("length_out_of_range")

    brand_mentions = lowered.count(site.name.lower())
    if brand_mentions <= 2:
        score += 5
    else:
        flags.append("brand_intro_too_repetitive")

    if not aiish_hits and not generic_hits and not forbidden_hits:
        score += 5
    else:
        flags.append("anti_ai_risk")

    if generic_hits and not observation_text:
        hard_fail = True

    if hard_fail:
        flags.append("hard_fail")
        score = min(score, QUALITY_REGENERATE_THRESHOLD - 1)

    return max(0, min(100, score)), sorted(set(flags))


def _snapshot_generation_params(ctx: dict) -> dict:
    template: Template = ctx["template"]
    research: AiResearchCache = ctx["research"]
    policy = _build_policy(ctx)
    return {
        "ai_goal": template.ai_goal,
        "ai_tone": template.ai_tone,
        "ai_length_target": template.ai_length_target,
        "ai_cta_rule": template.ai_cta_rule,
        "ai_forbidden_phrases": template.ai_forbidden_phrases,
        "ai_variation_level": template.ai_variation_level,
        "ai_extra_instructions": template.ai_extra_instructions,
        "playbook_type": policy["playbook_type"],
        "recommended_cta": policy["recommended_cta"],
        "money_explicit": policy["money_explicit"],
        "guest_post_explicit": policy["guest_post_explicit"],
        "backlink_explicit": policy["backlink_explicit"],
        "tone_profile": research.tone_profile,
        "observation_anchor": research.observation_anchor,
    }


def _quality_is_approvable(draft: AiDraft) -> bool:
    if draft.quality_score is None:
        return False
    flags = _json_loads(draft.quality_flags, [])
    return draft.quality_score >= QUALITY_APPROVAL_THRESHOLD and "hard_fail" not in flags


def _ensure_draft_quality(db: Session, draft: AiDraft) -> None:
    """Backfill quality metadata for drafts created before quality scoring existed."""
    if draft.quality_score is not None:
        return

    ctx = _load_recipient_context(db, draft.recipient_id)
    quality_score, quality_flags = _evaluate_quality(
        ctx,
        subject=draft.subject or "",
        body_html=draft.body_html or "",
        observation_used=draft.observation_used or ctx["research"].observation_anchor,
        cta_used=draft.cta_used or ctx["research"].recommended_cta,
    )
    draft.quality_score = quality_score
    draft.quality_flags = json.dumps(quality_flags, ensure_ascii=False)
    if not draft.cta_used:
        draft.cta_used = ctx["research"].recommended_cta
    if not draft.observation_used:
        draft.observation_used = ctx["research"].observation_anchor


def _discard_other_unsent_active_drafts(
    db: Session,
    recipient_id: int,
    keep_draft_id: int,
) -> int:
    """Keep one unsent active draft per recipient.

    SENT drafts are historical evidence of what actually went out and must
    never be discarded here. For pre-send states, the latest approved draft
    is the canonical source copied into PlanRecipient.snapshot_*.
    """
    return (
        db.query(AiDraft)
        .filter(
            AiDraft.recipient_id == recipient_id,
            AiDraft.id != keep_draft_id,
            AiDraft.status.in_(UNSENT_ACTIVE_DRAFT_STATUSES),
        )
        .update(
            {"status": DRAFT_STATUS_DISCARDED, "updated_at": datetime.utcnow()},
            synchronize_session=False,
        )
    ) or 0


def generate_draft_for_recipient(
    db: Session,
    recipient_id: int,
    *,
    generation_token: int | None = None,
) -> AiDraft:
    """Generate a single AI draft for one recipient.

    If ``generation_token`` is provided, the worker re-fetches the plan
    just before discarding old drafts and committing the new one. If the
    plan's ``generation_token`` has changed (cancel / timeout / restart),
    the worker raises :class:`GenerationCancelled` and writes nothing —
    we'd rather lose the AI tokens we just spent than corrupt the plan
    with a stale draft. Passing ``None`` (the default) preserves the
    historical behavior for callers like the single-draft regenerate flow.
    """
    ctx = _load_recipient_context(db, recipient_id)
    messages = _build_prompt(ctx)
    ai_result = _call_ai(messages)

    subject = _normalize_text(ai_result.get("subject"))
    body_html = ai_result.get("body_html") or ""
    if not subject or not body_html:
        raise ValueError("AI draft response missing subject or body_html")

    if generation_token is not None:
        recipient_row = db.query(PlanRecipient).get(recipient_id)
        plan_row = (
            db.query(Plan).get(recipient_row.plan_id)
            if recipient_row else None
        )
        if plan_row is None or plan_row.generation_token != generation_token:
            raise GenerationCancelled(
                f"Plan {plan_row.id if plan_row else '?'} generation_token changed "
                f"(expected={generation_token}, got={plan_row.generation_token if plan_row else None})"
            )

    max_ver = (
        db.query(func.max(AiDraft.version))
        .filter(AiDraft.recipient_id == recipient_id)
        .scalar()
    ) or 0

    (
        db.query(AiDraft)
        .filter(
            AiDraft.recipient_id == recipient_id,
            AiDraft.status == DRAFT_STATUS_GENERATED,
        )
        .update({"status": DRAFT_STATUS_DISCARDED, "updated_at": datetime.utcnow()})
    )

    quality_score, quality_flags = _evaluate_quality(
        ctx,
        subject=subject,
        body_html=body_html,
        observation_used=ai_result.get("observation_used"),
        cta_used=ai_result.get("cta_used"),
    )

    draft = AiDraft(
        recipient_id=recipient_id,
        version=max_ver + 1,
        subject=subject,
        body_html=body_html,
        research_summary=_normalize_text(ai_result.get("research_summary")),
        language=_normalize_text(ai_result.get("language")),
        angle_label=_normalize_text(ai_result.get("angle_label")),
        source_urls=json.dumps(ai_result.get("source_urls", []), ensure_ascii=False),
        model_used=get_ai_model(),
        generation_params=json.dumps(_snapshot_generation_params(ctx), ensure_ascii=False),
        quality_score=quality_score,
        quality_flags=json.dumps(quality_flags, ensure_ascii=False),
        draft_strategy_reason=_normalize_text(ai_result.get("draft_strategy_reason")),
        observation_used=_normalize_text(ai_result.get("observation_used")),
        why_money_is_or_is_not_mentioned=_normalize_text(
            ai_result.get("why_money_is_or_is_not_mentioned")
        ),
        why_guest_post_is_or_is_not_mentioned=_normalize_text(
            ai_result.get("why_guest_post_is_or_is_not_mentioned")
        ),
        cta_used=_normalize_text(ai_result.get("cta_used")),
        status=DRAFT_STATUS_GENERATED,
        edited_by_human=False,
    )
    db.add(draft)
    db.commit()
    db.refresh(draft)

    log_event(
        db,
        event_type="ai_draft",
        entity_type="ai_draft",
        entity_id=draft.id,
        message=f"\u4e3a\u6536\u4ef6\u4eba {recipient_id} \u751f\u6210\u8349\u7a3f v{draft.version} (score={quality_score})",
    )
    return draft


def generate_drafts_for_plan(db: Session, plan_id: int) -> None:
    """Generate AI drafts for all eligible recipients in a plan.

    "\u7ee7\u7eed\u751f\u6210" semantics: rerun this and we only fill in the gaps. A
    recipient is skipped when it already has *any* active draft \u2014
    GENERATED (\u5f85\u5ba1\u6838), EDITED (\u5df2\u4eba\u5de5\u4fee\u6539), APPROVED, or SENT. The previous
    behavior only skipped APPROVED+SENT, which meant clicking \u7ee7\u7eed\u751f\u6210
    would re-spend AI tokens on every pending-review recipient and
    create version chaos for any draft the human had already edited.
    """
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise ValueError(f"\u8ba1\u5212\u4e0d\u5b58\u5728: {plan_id}")
    if plan.status != PLAN_STATUS_GENERATING:
        raise ValueError(f"\u8ba1\u5212\u72b6\u6001\u4e0d\u662f\u751f\u6210\u4e2d: {plan.status}")

    template = db.query(Template).get(plan.template_id)
    if not template or template.template_type != "ai_outreach":
        raise ValueError("\u4ec5 AI \u5916\u8054\u6a21\u677f\u652f\u6301\u8349\u7a3f\u751f\u6210")

    # Capture generation token so workers can detect cancel/restart.
    my_token = int(plan.generation_token or 0)

    recipients = db.query(PlanRecipient).filter(PlanRecipient.plan_id == plan_id).all()

    errors: list[str] = []
    skipped: list[str] = []
    generated = 0
    eligible_ids: list[int] = []
    timed_out = False

    # Active draft = anything not DISCARDED. Counts EDITED so a human
    # who's already touched the draft never has it overwritten by a
    # subsequent \u7ee7\u7eed\u751f\u6210.
    _ACTIVE_DRAFT_STATUSES = UNSENT_ACTIVE_DRAFT_STATUSES + (DRAFT_STATUS_SENT,)
    for recipient in recipients:
        has_active = (
            db.query(AiDraft)
            .filter(
                AiDraft.recipient_id == recipient.id,
                AiDraft.status.in_(_ACTIVE_DRAFT_STATUSES),
            )
            .first()
        )
        if has_active:
            continue

        contact = db.query(Contact).get(recipient.contact_id)
        research = (
            db.query(AiResearchCache)
            .filter(AiResearchCache.domain == contact.domain)
            .first()
            if contact
            else None
        )
        playbook = _resolve_playbook(research) if research else None
        if playbook not in DRAFTABLE_PLAYBOOKS:
            reason = (
                f"AI first-touch draft skipped: playbook={playbook or 'no_research'}"
            )
            recipient.status = "failed"
            recipient.error_message = reason
            recipient.delivery_reason = reason
            recipient.scheduled_at = None
            skipped.append(f"{contact.email if contact else recipient.id}: {playbook or 'no_research'}")
            continue
        eligible_ids.append(recipient.id)

    def _generate_one(rid: int) -> tuple[int, str | None, bool]:
        from core.database import SessionLocal

        worker_db = SessionLocal()
        try:
            generate_draft_for_recipient(worker_db, rid, generation_token=my_token)
            return rid, None, False
        except GenerationCancelled as exc:
            try:
                worker_db.rollback()
            except Exception:
                pass
            logger.info("Worker for recipient %d aborted: %s", rid, exc)
            return rid, None, True
        except Exception as exc:
            try:
                worker_db.rollback()
            except Exception:
                pass
            return rid, str(exc), False
        finally:
            worker_db.close()

    batch_timeout = min(
        PLAN_GENERATION_TIMEOUT_MAX,
        PLAN_GENERATION_TIMEOUT_BASE + len(eligible_ids) * PLAN_GENERATION_TIMEOUT_PER_RECIPIENT,
    )
    pool = ThreadPoolExecutor(max_workers=3)
    futures = {pool.submit(_generate_one, rid): rid for rid in eligible_ids}
    try:
        for future in as_completed(futures, timeout=batch_timeout):
            rid = futures[future]
            try:
                _, error, cancelled = future.result()
                if cancelled:
                    # Plan was cancelled or restarted while this worker
                    # was running its AI call. Don't count it as either
                    # success or failure — let the cancel/restart owner
                    # drive the recipient state.
                    continue
                if error:
                    recipient = db.query(PlanRecipient).get(rid)
                    email = recipient.contact.email if recipient and recipient.contact else "?"
                    errors.append(f"{email}: {error}")
                else:
                    generated += 1
            except Exception as exc:
                errors.append(f"recipient {rid}: {exc}")
    except TimeoutError:
        timed_out = True
        # Invalidate the generation token so any worker still mid-AI-call
        # will see the mismatch in its pre-commit check and roll back
        # instead of writing into a plan we've already given up on. This
        # closes the "failed + 已生成待审核" race. After the bump, *we*
        # own the new token (my_token + 1) for the final status update.
        try:
            db.query(Plan).filter(Plan.id == plan_id).update(
                {"generation_token": Plan.generation_token + 1},
                synchronize_session=False,
            )
            db.commit()
            my_token = my_token + 1
        except Exception as exc:
            logger.warning("Plan %d token bump on timeout failed: %s", plan_id, exc)
            try:
                db.rollback()
            except Exception:
                pass

        for future, rid in futures.items():
            if future.done():
                continue
            future.cancel()
            recipient = db.query(PlanRecipient).get(rid)
            if recipient:
                recipient.status = "failed"
                recipient.error_message = "AI draft generation timeout"
                recipient.delivery_reason = "AI draft generation timeout"
                recipient.scheduled_at = None
                email = recipient.contact.email if recipient.contact else "?"
                errors.append(f"{email}: AI draft generation timeout")
        logger.error(
            "AI draft generation timed out for plan %d after %ss",
            plan_id,
            batch_timeout,
        )
    finally:
        # Cancel pending futures; running workers will finish on their own.
        # We don't wait=True here because a stuck AI call could block
        # indefinitely.  The commit-retry logic below handles the case
        # where an orphan worker's commit briefly holds the SQLite lock.
        pool.shutdown(wait=False, cancel_futures=True)

    # If the plan's generation_token has changed since we last updated
    # it, we were cancelled, restarted, or another /generate took over —
    # skip the final status update so we don't clobber the new owner.
    # (The timeout path above bumped my_token itself, so a clean-timeout
    # run still passes this check.)
    db.refresh(plan)
    if int(plan.generation_token or 0) != my_token:
        logger.info(
            "Plan %d generation_token changed (%s → %s) — skipping final status update",
            plan_id, my_token, plan.generation_token,
        )
        return

    if generated == 0 and (errors or skipped):
        # Total failure: nothing generated and errors occurred
        plan.status = PLAN_STATUS_ERROR
    else:
        # Success (all generated), partial success (some errors but drafts
        # exist for review), or all-skipped (non-draftable playbooks) —
        # all go to review so the operator can inspect and proceed.
        plan.status = PLAN_STATUS_REVIEW

    # Use commit=False for log_event calls so we control the transaction
    # boundary ourselves.  This avoids log_event doing an implicit commit
    # that, if it fails (e.g. SQLite busy), leaves the session in a
    # broken state and prevents the plan status from ever being persisted.
    if skipped:
        log_event(
            db,
            event_type="ai_draft",
            entity_type="plan",
            entity_id=plan_id,
            message=f"Skipped non-email playbooks: {', '.join(skipped[:10])}",
            commit=False,
        )

    if errors:
        log_event(
            db,
            event_type="error",
            entity_type="plan",
            entity_id=plan_id,
            message=(
                f"Generated {generated}, failed {len(errors)}"
                + (" (timeout)" if timed_out else "")
                + f". {'; '.join(errors[:5])}"
            ),
            commit=False,
        )
    else:
        log_event(
            db,
            event_type="ai_draft",
            entity_type="plan",
            entity_id=plan_id,
            message=f"Draft generation finished. Generated {generated}. Skipped {len(skipped)}.",
            commit=False,
        )

    # Single atomic commit for plan status + event logs.
    # Retry once after rollback to handle transient SQLite busy errors
    # (e.g. orphan worker threads still finishing their commits).
    for attempt in range(2):
        try:
            db.commit()
            break
        except Exception:
            db.rollback()
            if attempt == 0:
                logger.warning("Plan %d status commit failed, retrying after rollback", plan_id)
            else:
                raise


def regenerate_draft(db: Session, draft_id: int) -> AiDraft:
    """Discard the current draft and generate a new one for the same recipient."""
    draft = db.query(AiDraft).get(draft_id)
    if not draft:
        raise ValueError(f"\u8349\u7a3f\u4e0d\u5b58\u5728: {draft_id}")

    # Block regeneration for drafts whose recipient has already been sent/terminal
    recipient = db.query(PlanRecipient).get(draft.recipient_id)
    if recipient and recipient.status in ("sent", "replied", "bounced", "failed", "withdrawn"):
        raise ValueError(f"收件人状态为「{recipient.status}」，不允许重新生成草稿")

    draft.status = DRAFT_STATUS_DISCARDED
    draft.updated_at = datetime.utcnow()

    if recipient:
        recipient.snapshot_subject = None
        recipient.snapshot_body = None
        if recipient.status == "approved":
            recipient.status = "pending"

    db.commit()
    return generate_draft_for_recipient(db, draft.recipient_id)


def edit_draft(db: Session, draft_id: int, subject: str, body_html: str) -> AiDraft:
    """Update draft content after human editing and recompute quality."""
    draft = db.query(AiDraft).get(draft_id)
    if not draft:
        raise ValueError(f"\u8349\u7a3f\u4e0d\u5b58\u5728: {draft_id}")

    ctx = _load_recipient_context(db, draft.recipient_id)
    draft.subject = subject
    draft.body_html = body_html
    draft.edited_by_human = True
    draft.status = DRAFT_STATUS_EDITED
    draft.updated_at = datetime.utcnow()
    draft.quality_score, quality_flags = _evaluate_quality(
        ctx,
        subject=subject,
        body_html=body_html,
        observation_used=draft.observation_used,
        cta_used=draft.cta_used or ctx["research"].recommended_cta,
    )
    draft.quality_flags = json.dumps(quality_flags, ensure_ascii=False)
    db.commit()
    db.refresh(draft)
    return draft


def approve_draft(db: Session, draft_id: int) -> AiDraft:
    """Approve a draft and copy content to the recipient snapshot."""
    draft = db.query(AiDraft).get(draft_id)
    if not draft:
        raise ValueError(f"\u8349\u7a3f\u4e0d\u5b58\u5728: {draft_id}")
    _ensure_draft_quality(db, draft)

    recipient = db.query(PlanRecipient).get(draft.recipient_id)
    if recipient:
        # Block approval while generation is in flight \u2014 otherwise the
        # background worker may still write a fresher draft after the
        # snapshot copy below, leaving the recipient with a stale
        # snapshot_body but a newer GENERATED draft.
        plan_for_recipient = db.query(Plan).get(recipient.plan_id)
        if plan_for_recipient and plan_for_recipient.status == PLAN_STATUS_GENERATING:
            raise ValueError("\u8ba1\u5212\u6b63\u5728\u751f\u6210\u8349\u7a3f\u4e2d\uff0c\u8bf7\u7b49\u5f85\u751f\u6210\u5b8c\u6210\u6216\u5148\u53d6\u6d88\u751f\u6210")

        contact = db.query(Contact).get(recipient.contact_id)
        if contact and contact.is_deleted:
            raise ValueError("\u8054\u7cfb\u4eba\u5df2\u5220\u9664\uff0c\u65e0\u6cd5\u6279\u51c6\u8be5\u8349\u7a3f")

    if not _quality_is_approvable(draft):
        raise ValueError(
            f"\u8349\u7a3f\u8d28\u91cf\u5206\u4e0d\u8db3 ({draft.quality_score or 0}/{QUALITY_APPROVAL_THRESHOLD})\uff0c"
            "\u8bf7\u5148\u4fee\u6539\u6216\u91cd\u65b0\u751f\u6210"
        )

    draft.status = DRAFT_STATUS_APPROVED
    draft.updated_at = datetime.utcnow()
    _discard_other_unsent_active_drafts(db, draft.recipient_id, draft.id)

    if recipient:
        from services.delivery import apply_signature_to_html, resolve_signature_for_plan
        plan = db.query(Plan).get(recipient.plan_id)
        signature_html = resolve_signature_for_plan(db, plan)
        recipient.snapshot_subject = draft.subject
        recipient.snapshot_body = apply_signature_to_html(draft.body_html, signature_html)
        recipient.status = "approved"

    db.commit()
    db.refresh(draft)

    if recipient:
        try:
            from services.outbox import build_outbox_for_plan

            build_outbox_for_plan(db, recipient.plan_id)
        except Exception as exc:
            logger.warning("Could not build outbox after draft approval: %s", exc)

    log_event(
        db,
        event_type="approve",
        entity_type="ai_draft",
        entity_id=draft.id,
        message=f"\u8349\u7a3f\u5df2\u6279\u51c6 (\u6536\u4ef6\u4eba {draft.recipient_id})",
    )
    return draft


def approve_all_drafts(db: Session, plan_id: int) -> int:
    """Approve all reviewable, quality-passing drafts for a plan.

    Concurrency: rejects when the plan is still generating \u2014 otherwise
    the background worker can write a newer GENERATED row right after
    we approve, leaving recipient.snapshot_body out of sync with the
    actual latest draft.

    Multi-version safety: if a recipient ended up with several active
    drafts (e.g. an EDITED v1 and a GENERATED v2 from a prior pre-fix
    "\u7ee7\u7eed\u751f\u6210"), we approve only the highest-version one and discard
    the older ones. This prevents the historical bug of approving two
    versions for the same recipient and ending with non-deterministic
    snapshot content.
    """
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise ValueError(f"\u8ba1\u5212\u4e0d\u5b58\u5728: {plan_id}")
    if plan.status == PLAN_STATUS_GENERATING:
        raise ValueError("\u8ba1\u5212\u6b63\u5728\u751f\u6210\u8349\u7a3f\u4e2d\uff0c\u8bf7\u7b49\u5f85\u751f\u6210\u5b8c\u6210\u6216\u5148\u53d6\u6d88\u751f\u6210")

    # Pick MAX(version) per recipient among active (GENERATED/EDITED) drafts.
    latest_subq = (
        db.query(
            AiDraft.recipient_id.label("rid"),
            func.max(AiDraft.version).label("max_v"),
        )
        .join(PlanRecipient, AiDraft.recipient_id == PlanRecipient.id)
        .filter(
            PlanRecipient.plan_id == plan_id,
            AiDraft.status.in_([DRAFT_STATUS_GENERATED, DRAFT_STATUS_EDITED]),
        )
        .group_by(AiDraft.recipient_id)
        .subquery()
    )

    drafts = (
        db.query(AiDraft)
        .join(latest_subq, AiDraft.recipient_id == latest_subq.c.rid)
        .filter(
            AiDraft.version == latest_subq.c.max_v,
            AiDraft.status.in_([DRAFT_STATUS_GENERATED, DRAFT_STATUS_EDITED]),
        )
        .all()
    )

    # Discard any older active versions for these recipients up-front, so
    # the workbench never shows stale alternatives next to the newly
    # approved one.
    if drafts:
        keep_ids = {d.id for d in drafts}
        recipient_ids = {d.recipient_id for d in drafts}
        (
            db.query(AiDraft)
            .filter(
                AiDraft.recipient_id.in_(recipient_ids),
                AiDraft.status.in_([DRAFT_STATUS_GENERATED, DRAFT_STATUS_EDITED]),
                ~AiDraft.id.in_(keep_ids),
            )
            .update(
                {"status": DRAFT_STATUS_DISCARDED, "updated_at": datetime.utcnow()},
                synchronize_session=False,
            )
        )

    approved_count = 0
    skipped_deleted = 0
    skipped_quality = 0

    # Resolve signature once — all recipients in this plan share the same one.
    from services.delivery import apply_signature_to_html, resolve_signature_for_plan
    signature_html = resolve_signature_for_plan(db, plan)

    for draft in drafts:
        _ensure_draft_quality(db, draft)
        recipient = db.query(PlanRecipient).get(draft.recipient_id)
        if recipient:
            contact = db.query(Contact).get(recipient.contact_id)
            if contact and contact.is_deleted:
                skipped_deleted += 1
                continue

        if not _quality_is_approvable(draft):
            skipped_quality += 1
            continue

        draft.status = DRAFT_STATUS_APPROVED
        draft.updated_at = datetime.utcnow()
        _discard_other_unsent_active_drafts(db, draft.recipient_id, draft.id)
        if recipient:
            recipient.snapshot_subject = draft.subject
            recipient.snapshot_body = apply_signature_to_html(draft.body_html, signature_html)
            recipient.status = "approved"
        approved_count += 1

    db.commit()

    if approved_count > 0:
        try:
            from services.outbox import build_outbox_for_plan

            build_outbox_for_plan(db, plan_id)
        except Exception as exc:
            logger.warning("Could not build outbox after batch approval: %s", exc)

        log_event(
            db,
            event_type="approve",
            entity_type="plan",
            entity_id=plan_id,
            message=(
                f"\u6279\u91cf\u6279\u51c6 {approved_count} \u5c01\u8349\u7a3f; "
                f"\u8df3\u8fc7\u8d28\u91cf\u4e0d\u8db3 {skipped_quality}; "
                f"\u8df3\u8fc7\u5df2\u5220\u9664\u8054\u7cfb\u4eba {skipped_deleted}"
            ),
        )

    return approved_count


def _domain_contacts_for_draft(db: Session, draft: AiDraft) -> tuple[str, list[int]]:
    recipient = db.query(PlanRecipient).get(draft.recipient_id)
    contact = db.query(Contact).get(recipient.contact_id) if recipient else None
    if not contact or contact.is_deleted:
        raise ValueError("草稿对应联系人不存在或已删除")
    domain = (contact.domain or "").strip().lower()
    if not domain:
        raise ValueError("草稿对应联系人没有域名")

    contact_ids = [
        row[0]
        for row in (
            db.query(Contact.id)
            .filter(
                func.lower(Contact.domain) == domain,
                Contact.is_deleted == False,  # noqa: E712
            )
            .all()
        )
    ]
    return domain, contact_ids


def delete_domain_for_unapprovable_draft(db: Session, draft_id: int) -> dict:
    """Soft-delete the domain's active contacts when a draft cannot be approved."""
    draft = db.query(AiDraft).get(draft_id)
    if not draft:
        raise ValueError("草稿不存在")
    if draft.status not in (DRAFT_STATUS_GENERATED, DRAFT_STATUS_EDITED):
        raise ValueError("只有待审核/已编辑草稿可以执行域名删除")

    _ensure_draft_quality(db, draft)
    if _quality_is_approvable(draft):
        raise ValueError("该草稿可以批准，不能通过此操作删除域名")

    domain, contact_ids = _domain_contacts_for_draft(db, draft)
    if not contact_ids:
        return {"domains": [domain], "deleted_contacts": 0, "drafts": 1}

    from services.contacts import bulk_soft_delete

    deleted = bulk_soft_delete(db, contact_ids)
    log_event(
        db,
        event_type="delete",
        entity_type="ai_draft",
        entity_id=draft.id,
        message=f"删除不可批准草稿对应域名 {domain}，软删除 {deleted} 个联系人",
    )
    return {"domains": [domain], "deleted_contacts": deleted, "drafts": 1}


def bulk_delete_domains_for_unapprovable_drafts(
    db: Session,
    plan_id: int,
    draft_ids: list[int],
) -> dict:
    """Bulk soft-delete domains for selected unapprovable drafts in a plan."""
    if not draft_ids:
        raise ValueError("请选择要删除的草稿")

    rows = (
        db.query(AiDraft)
        .join(PlanRecipient, AiDraft.recipient_id == PlanRecipient.id)
        .filter(
            PlanRecipient.plan_id == plan_id,
            AiDraft.id.in_(draft_ids),
            AiDraft.status.in_([DRAFT_STATUS_GENERATED, DRAFT_STATUS_EDITED]),
        )
        .all()
    )
    if not rows:
        raise ValueError("没有可删除的不可批准草稿")

    domains: set[str] = set()
    contact_ids: set[int] = set()
    skipped = 0
    for draft in rows:
        _ensure_draft_quality(db, draft)
        if _quality_is_approvable(draft):
            skipped += 1
            continue
        domain, ids = _domain_contacts_for_draft(db, draft)
        domains.add(domain)
        contact_ids.update(ids)

    if not domains:
        raise ValueError("所选草稿都可以批准，没有删除任何域名")

    from services.contacts import bulk_soft_delete

    deleted = bulk_soft_delete(db, list(contact_ids)) if contact_ids else 0
    log_event(
        db,
        event_type="delete",
        entity_type="plan",
        entity_id=plan_id,
        message=(
            f"批量删除不可批准 AI 草稿域名 {len(domains)} 个，"
            f"软删除联系人 {deleted} 个，跳过可批准草稿 {skipped} 个"
        ),
    )
    return {
        "domains": sorted(domains),
        "deleted_contacts": deleted,
        "drafts": len(rows) - skipped,
        "skipped": skipped,
    }


def get_drafts_for_plan(db: Session, plan_id: int, status_filter: str | None = None) -> list[dict]:
    """Return drafts for a plan with joined contact info."""
    query = (
        db.query(AiDraft, PlanRecipient, Contact)
        .join(PlanRecipient, AiDraft.recipient_id == PlanRecipient.id)
        .join(Contact, PlanRecipient.contact_id == Contact.id)
        .filter(
            PlanRecipient.plan_id == plan_id,
            Contact.is_deleted == False,  # noqa: E712
        )
    )

    if status_filter:
        query = query.filter(AiDraft.status == status_filter)

    rows = query.order_by(AiDraft.version.desc()).all()

    seen_recipients = set()
    needs_commit = False
    results = []
    for draft, recipient, contact in rows:
        if recipient.id in seen_recipients:
            continue
        seen_recipients.add(recipient.id)
        if draft.quality_score is None:
            _ensure_draft_quality(db, draft)
            needs_commit = True

        version_count = (
            db.query(func.count(AiDraft.id))
            .filter(AiDraft.recipient_id == recipient.id)
            .scalar()
        ) or 0
        generation_params = _json_loads(draft.generation_params, {})
        quality_flags = _json_loads(draft.quality_flags, [])

        results.append({
            "id": draft.id,
            "recipient_id": recipient.id,
            "contact_email": contact.email,
            "contact_domain": contact.domain,
            "contact_name": contact.name,
            "version": draft.version,
            "subject": draft.subject,
            "angle_label": draft.angle_label,
            "language": draft.language,
            "status": draft.status,
            "edited_by_human": draft.edited_by_human,
            "version_count": version_count,
            "quality_score": draft.quality_score,
            "quality_flags": quality_flags,
            "quality_pass": _quality_is_approvable(draft),
            "playbook_type": generation_params.get("playbook_type"),
            "recommended_cta": generation_params.get("recommended_cta"),
            "observation_used": draft.observation_used,
            "cta_used": draft.cta_used,
            "created_at": draft.created_at.isoformat() if draft.created_at else None,
            "updated_at": draft.updated_at.isoformat() if draft.updated_at else None,
        })

    if needs_commit:
        db.commit()
    return results


def get_draft_detail(db: Session, draft_id: int) -> dict | None:
    """Return full detail for a single draft."""
    draft = db.query(AiDraft).get(draft_id)
    if not draft:
        return None
    if draft.quality_score is None:
        _ensure_draft_quality(db, draft)
        db.commit()

    recipient = db.query(PlanRecipient).get(draft.recipient_id)
    contact = db.query(Contact).get(recipient.contact_id) if recipient else None

    generation_params = _json_loads(draft.generation_params, {})
    quality_flags = _json_loads(draft.quality_flags, [])

    return {
        "id": draft.id,
        "recipient_id": draft.recipient_id,
        "contact_email": contact.email if contact else None,
        "contact_domain": contact.domain if contact else None,
        "contact_name": contact.name if contact else None,
        "version": draft.version,
        "subject": draft.subject,
        "body_html": draft.body_html,
        "research_summary": draft.research_summary,
        "language": draft.language,
        "angle_label": draft.angle_label,
        "source_urls": _json_loads(draft.source_urls, []),
        "model_used": draft.model_used,
        "generation_params": generation_params,
        "quality_score": draft.quality_score,
        "quality_flags": quality_flags,
        "quality_pass": _quality_is_approvable(draft),
        "draft_strategy_reason": draft.draft_strategy_reason,
        "observation_used": draft.observation_used,
        "why_money_is_or_is_not_mentioned": draft.why_money_is_or_is_not_mentioned,
        "why_guest_post_is_or_is_not_mentioned": draft.why_guest_post_is_or_is_not_mentioned,
        "cta_used": draft.cta_used,
        "status": draft.status,
        "edited_by_human": draft.edited_by_human,
        "created_at": draft.created_at.isoformat() if draft.created_at else None,
        "updated_at": draft.updated_at.isoformat() if draft.updated_at else None,
    }


def get_draft_versions(db: Session, recipient_id: int) -> list[dict]:
    """Return all draft versions for a recipient, newest first."""
    drafts = (
        db.query(AiDraft)
        .filter(AiDraft.recipient_id == recipient_id)
        .order_by(AiDraft.version.desc())
        .all()
    )
    return [
        {
            "id": draft.id,
            "version": draft.version,
            "subject": draft.subject,
            "angle_label": draft.angle_label,
            "language": draft.language,
            "status": draft.status,
            "edited_by_human": draft.edited_by_human,
            "model_used": draft.model_used,
            "quality_score": draft.quality_score,
            "created_at": draft.created_at.isoformat() if draft.created_at else None,
        }
        for draft in drafts
    ]
