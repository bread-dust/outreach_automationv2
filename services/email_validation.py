"""Email validation service.

Validates candidate emails before they enter the staged contact pool.
Pipeline: syntax normalization → domain DNS → MX check → disposable detection
→ role classification → business risk scoring → tier assignment.

Results: 可发 (sendable) / 谨慎 (caution) / 不建议 (not recommended) / 无效 (invalid)
"""

import json
import logging
import re
from functools import lru_cache
from pathlib import Path

import dns.resolver
from email_validator import validate_email, EmailNotValidError

from core.config import DISPOSABLE_DOMAINS_PATH, FREE_EMAIL_PROVIDERS, EMAIL_ROLE_KEYWORDS, EMAIL_EXCLUDE_PREFIXES

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Disposable domain list (loaded once, cached)
# ---------------------------------------------------------------------------

_disposable_domains: set[str] | None = None


def _load_disposable_domains() -> set[str]:
    global _disposable_domains
    if _disposable_domains is not None:
        return _disposable_domains

    path = Path(DISPOSABLE_DOMAINS_PATH)
    if not path.exists():
        logger.warning("Disposable domains file not found: %s", path)
        _disposable_domains = set()
        return _disposable_domains

    domains = set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip().lower()
            if line and not line.startswith("#"):
                domains.add(line)
    _disposable_domains = domains
    logger.info("Loaded %d disposable email domains", len(domains))
    return _disposable_domains


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------

def normalize_email(raw: str) -> str | None:
    """Normalize and validate email syntax. Returns normalized email or None."""
    raw = raw.strip().lower()
    # Strip mailto: prefix
    if raw.startswith("mailto:"):
        raw = raw[7:]
    # Strip query params after ?
    if "?" in raw:
        raw = raw.split("?")[0]
    raw = raw.strip()

    try:
        result = validate_email(raw, check_deliverability=False)
        return result.normalized
    except EmailNotValidError:
        return None


def check_domain_dns(domain: str) -> dict:
    """Check domain DNS: existence, MX records, fallback A/AAAA.

    Returns: {exists: bool, has_mx: bool, mx_hosts: list, has_mail_dns: bool, is_null_mx: bool}
    """
    result = {
        "exists": False,
        "has_mx": False,
        "mx_hosts": [],
        "has_mail_dns": False,
        "is_null_mx": False,
    }

    # Check domain existence via A/AAAA
    try:
        dns.resolver.resolve(domain, "A")
        result["exists"] = True
    except dns.resolver.NXDOMAIN:
        return result  # Domain doesn't exist at all
    except (dns.resolver.NoAnswer, dns.resolver.NoNameservers):
        pass
    except Exception:
        pass

    if not result["exists"]:
        try:
            dns.resolver.resolve(domain, "AAAA")
            result["exists"] = True
        except Exception:
            pass

    if not result["exists"]:
        # Last check: even if no A/AAAA, MX might exist
        try:
            dns.resolver.resolve(domain, "MX")
            result["exists"] = True
        except Exception:
            return result

    # Check MX records
    try:
        mx_records = dns.resolver.resolve(domain, "MX")
        hosts = []
        for rdata in mx_records:
            host = str(rdata.exchange).rstrip(".")
            preference = rdata.preference
            # Null MX: single record with "." as exchange (RFC 7505)
            if host == "" or host == ".":
                result["is_null_mx"] = True
                return result
            hosts.append(host)
        if hosts:
            result["has_mx"] = True
            result["mx_hosts"] = hosts
            result["has_mail_dns"] = True
    except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
        pass
    except Exception as e:
        logger.debug("MX lookup failed for %s: %s", domain, e)

    # If no MX, check A/AAAA as fallback per RFC 5321
    if not result["has_mx"] and not result["is_null_mx"]:
        try:
            dns.resolver.resolve(domain, "A")
            result["has_mail_dns"] = True
        except Exception:
            try:
                dns.resolver.resolve(domain, "AAAA")
                result["has_mail_dns"] = True
            except Exception:
                pass

    return result


def is_disposable_domain(domain: str) -> bool:
    """Check if domain is a known disposable email provider."""
    domains = _load_disposable_domains()
    return domain.lower() in domains


def is_free_provider(domain: str) -> bool:
    """Check if domain is a well-known free email provider."""
    return domain.lower() in FREE_EMAIL_PROVIDERS


def classify_email_role(local_part: str) -> str:
    """Classify email role by local part. Returns P1/P2/P3/P4."""
    lp = local_part.lower().replace(".", "").replace("-", "").replace("_", "")
    for tier, keywords in EMAIL_ROLE_KEYWORDS.items():
        for kw in keywords:
            normalized_kw = kw.replace("-", "").replace("_", "")
            if lp == normalized_kw or lp.startswith(normalized_kw):
                return tier
    return "P4"


def is_excluded_email(local_part: str) -> bool:
    """Check if email local part is in the exclusion list."""
    lp = local_part.lower().replace(".", "").replace("-", "").replace("_", "")
    for prefix in EMAIL_EXCLUDE_PREFIXES:
        normalized = prefix.replace("-", "").replace("_", "")
        if lp == normalized or lp.startswith(normalized):
            return True
    return False


# ---------------------------------------------------------------------------
# Full validation pipeline
# ---------------------------------------------------------------------------

def validate_email_full(email: str, target_domain: str) -> dict:
    """Run the full validation pipeline on a single email.

    Args:
        email: Raw email address
        target_domain: The domain being crawled (for mismatch detection)

    Returns dict with keys:
        normalized_email, status, score, reasons, is_disposable, is_free,
        is_role_based, has_mx, domain_mismatch, role_tier
    """
    reasons = []
    score = 100  # Start at 100, deduct for issues
    result = {
        "normalized_email": None,
        "status": "无效",
        "score": 0,
        "reasons": [],
        "is_disposable": False,
        "is_free_provider": False,
        "is_role_based": False,
        "has_mx_or_mail_dns": None,
        "domain_mismatch": False,
        "role_tier": "P4",
    }

    # Step 1: Syntax normalization
    normalized = normalize_email(email)
    if not normalized:
        reasons.append({"check": "syntax", "severity": "hard", "detail": "邮箱格式无效"})
        result["reasons"] = reasons
        return result

    result["normalized_email"] = normalized
    local_part = normalized.split("@")[0]
    email_domain = normalized.split("@")[1]

    # Step 1b: Check exclusion list
    if is_excluded_email(local_part):
        reasons.append({"check": "excluded", "severity": "hard", "detail": f"系统邮箱 ({local_part})"})
        result["reasons"] = reasons
        return result

    # Step 2: Domain DNS check
    dns_info = check_domain_dns(email_domain)
    if not dns_info["exists"]:
        reasons.append({"check": "dns", "severity": "hard", "detail": f"域名 {email_domain} 不存在"})
        result["reasons"] = reasons
        return result

    if dns_info["is_null_mx"]:
        reasons.append({"check": "null_mx", "severity": "hard", "detail": f"域名 {email_domain} 明确声明不接收邮件 (Null MX)"})
        result["reasons"] = reasons
        return result

    # Step 3: MX / mail DNS check
    result["has_mx_or_mail_dns"] = dns_info["has_mail_dns"]
    if not dns_info["has_mail_dns"]:
        reasons.append({"check": "mx", "severity": "hard", "detail": f"域名 {email_domain} 无 MX 或 A/AAAA 记录，无法接收邮件"})
        result["reasons"] = reasons
        return result

    if dns_info["has_mx"]:
        reasons.append({"check": "mx", "severity": "info", "detail": f"MX 正常: {', '.join(dns_info['mx_hosts'][:3])}"})
    else:
        reasons.append({"check": "mx", "severity": "warn", "detail": "无 MX 记录，使用 A/AAAA 兜底"})
        score -= 10

    # Step 4: Disposable email domain
    if is_disposable_domain(email_domain):
        result["is_disposable"] = True
        reasons.append({"check": "disposable", "severity": "hard", "detail": f"{email_domain} 是已知一次性邮箱域名"})
        result["reasons"] = reasons
        return result

    # Step 5: Free email provider
    if is_free_provider(email_domain):
        result["is_free_provider"] = True
        reasons.append({"check": "free_provider", "severity": "warn", "detail": f"{email_domain} 是免费邮箱提供商"})
        score -= 20

    # Step 6: Domain mismatch
    target_clean = target_domain.lower().strip()
    if email_domain != target_clean and not email_domain.endswith("." + target_clean):
        result["domain_mismatch"] = True
        reasons.append({"check": "domain_mismatch", "severity": "warn", "detail": f"邮箱域名 {email_domain} 与目标站 {target_clean} 不一致"})
        score -= 15

    # Step 7: Role classification
    role_tier = classify_email_role(local_part)
    result["role_tier"] = role_tier
    result["is_role_based"] = role_tier in ("P1", "P2", "P3")
    if role_tier == "P3":
        reasons.append({"check": "role", "severity": "warn", "detail": f"客服/支持类邮箱 ({local_part})"})
        score -= 10
    elif role_tier in ("P1", "P2"):
        reasons.append({"check": "role", "severity": "info", "detail": f"业务相关邮箱 ({local_part}), 优先级 {role_tier}"})

    # Step 8: Assign tier based on score
    result["score"] = max(0, score)
    if score >= 80:
        result["status"] = "可发"
    elif score >= 55:
        result["status"] = "谨慎"
    else:
        result["status"] = "不建议"

    result["reasons"] = reasons
    return result


def validate_batch(emails_with_domains: list[tuple[str, str]]) -> list[dict]:
    """Validate a batch of (email, target_domain) pairs."""
    results = []
    for email, target_domain in emails_with_domains:
        try:
            result = validate_email_full(email, target_domain)
            results.append(result)
        except Exception as e:
            logger.warning("Validation failed for %s: %s", email, e)
            results.append({
                "normalized_email": email,
                "status": "无效",
                "score": 0,
                "reasons": [{"check": "error", "severity": "hard", "detail": str(e)}],
                "is_disposable": False,
                "is_free_provider": False,
                "is_role_based": False,
                "has_mx_or_mail_dns": None,
                "domain_mismatch": False,
                "role_tier": "P4",
            })
    return results


def revalidate_staged(db, staged_id: int):
    """Re-run validation for a single staged contact and update fields."""
    from core.models import StagedContact
    staged = db.query(StagedContact).get(staged_id)
    if not staged:
        raise ValueError(f"未收录联系人不存在: {staged_id}")

    result = validate_email_full(staged.email, staged.domain)
    _apply_validation_result(staged, result)
    db.commit()
    db.refresh(staged)
    return staged


def apply_validation_to_staged(staged, result: dict):
    """Apply validation result dict to a StagedContact ORM object."""
    _apply_validation_result(staged, result)


def _apply_validation_result(staged, result: dict):
    """Internal: write validation result fields onto a StagedContact."""
    staged.normalized_email = result.get("normalized_email")
    staged.validation_status = result.get("status")
    staged.validation_score = result.get("score")
    staged.validation_reasons = json.dumps(result.get("reasons", []), ensure_ascii=False)
    staged.is_disposable = result.get("is_disposable", False)
    staged.is_free_provider = result.get("is_free_provider", False)
    staged.is_role_based = result.get("is_role_based", False)
    staged.has_mx_or_mail_dns = result.get("has_mx_or_mail_dns")
    staged.domain_mismatch_flag = result.get("domain_mismatch", False)
    if result.get("role_tier"):
        staged.email_role_tier = result["role_tier"]
