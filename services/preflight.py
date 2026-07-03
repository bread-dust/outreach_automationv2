"""Preflight checks for delivery plans."""

from __future__ import annotations

import json
import re
import smtplib
import imaplib
from datetime import datetime

import dns.resolver
from sqlalchemy.orm import Session

from core.models import Contact, Plan, PlanRecipient, SenderAccount, Site
from services.microsoft_graph import check_graph_inbox_connectivity, check_graph_send_connectivity
from services.sender import AUTH_MICROSOFT_GRAPH, get_password


def check_smtp_connectivity(sender: SenderAccount) -> dict:
    if sender.auth_method == AUTH_MICROSOFT_GRAPH:
        return {"ok": True, "message": "SMTP skipped: sender uses Microsoft Graph"}
    password = get_password(sender)
    if not password:
        return {"ok": False, "message": "Stored sender password not found"}
    try:
        with smtplib.SMTP(sender.smtp_host, sender.smtp_port, timeout=15) as server:
            server.starttls()
            server.login(sender.email, password)
        return {"ok": True, "message": "SMTP connectivity OK"}
    except Exception as exc:
        return {"ok": False, "message": f"SMTP connectivity failed: {exc}"}


def check_imap_connectivity(sender: SenderAccount) -> dict:
    if sender.auth_method == AUTH_MICROSOFT_GRAPH:
        return {"ok": True, "message": "IMAP skipped: sender uses Microsoft Graph"}
    password = get_password(sender)
    if not password:
        return {"ok": False, "message": "Stored sender password not found"}
    try:
        with imaplib.IMAP4_SSL(sender.imap_host, sender.imap_port, timeout=15) as mail:
            mail.login(sender.email, password)
        return {"ok": True, "message": "IMAP connectivity OK"}
    except Exception as exc:
        return {"ok": False, "message": f"IMAP connectivity failed: {exc}"}


def check_spf(domain: str) -> dict:
    try:
        answers = dns.resolver.resolve(domain, "TXT")
        for rdata in answers:
            txt = rdata.to_text().strip('"')
            if txt.startswith("v=spf1"):
                return {"ok": True, "record": txt, "message": f"SPF record found: {txt[:80]}"}
        return {"ok": False, "record": None, "message": "SPF record not found"}
    except Exception as exc:
        return {"ok": False, "record": None, "message": f"SPF lookup failed: {exc}"}


def check_dkim(domain: str, selector: str = "google") -> dict:
    selectors_to_try = [selector, "google", "default", "s1", "s2", "k1"]
    for sel in selectors_to_try:
        try:
            answers = dns.resolver.resolve(f"{sel}._domainkey.{domain}", "TXT")
            for rdata in answers:
                txt = rdata.to_text().strip('"')
                if "p=" in txt:
                    return {"ok": True, "message": f"DKIM record found (selector: {sel})"}
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers):
            continue
        except Exception:
            continue
    return {"ok": False, "message": "DKIM record not found on common selectors"}


def check_dmarc(domain: str) -> dict:
    try:
        answers = dns.resolver.resolve(f"_dmarc.{domain}", "TXT")
        for rdata in answers:
            txt = rdata.to_text().strip('"')
            if txt.startswith("v=DMARC1"):
                policy = "none"
                for part in txt.split(";"):
                    part = part.strip()
                    if part.startswith("p="):
                        policy = part[2:]
                return {"ok": True, "policy": policy, "message": f"DMARC record found, policy={policy}"}
        return {"ok": False, "policy": None, "message": "DMARC record not found"}
    except Exception as exc:
        return {"ok": False, "policy": None, "message": f"DMARC lookup failed: {exc}"}


def check_recipient_mx(domains: list[str]) -> list[dict]:
    results = []
    checked = set()
    for domain in domains:
        if not domain or domain in checked:
            continue
        checked.add(domain)
        try:
            mx_records = dns.resolver.resolve(domain, "MX")
            hosts = [str(r.exchange).rstrip(".") for r in mx_records]
            results.append({"domain": domain, "has_mx": True, "mx_hosts": hosts})
        except Exception:
            results.append({"domain": domain, "has_mx": False, "mx_hosts": []})
    return results


def scan_template_risk(subject: str, body: str) -> list[dict]:
    risks: list[dict] = []
    if not subject or not subject.strip():
        risks.append({"risk": "missing_subject", "severity": "error", "detail": "Email subject is missing"})

    if not body or not body.strip():
        risks.append({"risk": "missing_body", "severity": "error", "detail": "Email body is missing"})
        return risks

    link_count = len(re.findall(r"https?://", body))
    if link_count > 5:
        risks.append(
            {"risk": "too_many_links", "severity": "warning", "detail": f"Body contains {link_count} links"}
        )

    text_only = re.sub(r"<[^>]+>", "", body)
    if text_only:
        upper_chars = sum(1 for c in text_only if c.isupper())
        total_alpha = sum(1 for c in text_only if c.isalpha())
        if total_alpha > 20 and upper_chars / total_alpha > 0.5:
            risks.append(
                {
                    "risk": "all_caps",
                    "severity": "warning",
                    "detail": f"Uppercase ratio is high ({upper_chars}/{total_alpha})",
                }
            )

    suspicious = [
        "free",
        "winner",
        "congratulations",
        "click here",
        "act now",
        "limited time",
        "urgent",
        "buy now",
        "discount",
    ]
    body_lower = text_only.lower()
    found_suspicious = [word for word in suspicious if word in body_lower]
    if found_suspicious:
        risks.append(
            {
                "risk": "suspicious_words",
                "severity": "warning",
                "detail": f"Suspicious words found: {', '.join(found_suspicious[:5])}",
            }
        )

    text_length = len(text_only.strip())
    if text_length < 50:
        risks.append({"risk": "too_short", "severity": "warning", "detail": f"Body is very short ({text_length})"})
    elif text_length > 3000:
        risks.append({"risk": "too_long", "severity": "warning", "detail": f"Body is very long ({text_length})"})

    open_tags = len(re.findall(r"<[a-zA-Z]", body))
    close_tags = len(re.findall(r"</[a-zA-Z]", body))
    if open_tags > 0 and abs(open_tags - close_tags) > open_tags * 0.3:
        risks.append(
            {
                "risk": "html_imbalance",
                "severity": "warning",
                "detail": f"HTML tags look imbalanced ({open_tags}/{close_tags})",
            }
        )

    img_count = len(re.findall(r"<img\\s", body, re.I))
    if img_count > 0 and text_length < 30:
        risks.append({"risk": "image_only", "severity": "warning", "detail": "Email appears image-heavy"})

    return risks


def run_preflight(db: Session, plan_id: int) -> dict:
    plan = db.query(Plan).get(plan_id)
    if not plan:
        raise ValueError("Plan not found")

    sender = db.query(SenderAccount).get(plan.sender_id)
    if not sender:
        raise ValueError("Sender not found")

    db.query(Site).get(plan.site_id)
    sender_domain = sender.email.split("@")[1]
    checks: list[dict] = []

    if sender.auth_method == AUTH_MICROSOFT_GRAPH:
        checks.append({"name": "Graph send", "category": "connectivity", **check_graph_send_connectivity(db, sender)})
        checks.append({"name": "Graph inbox", "category": "connectivity", **check_graph_inbox_connectivity(db, sender)})
    else:
        checks.append({"name": "SMTP", "category": "connectivity", **check_smtp_connectivity(sender)})
        checks.append({"name": "IMAP", "category": "connectivity", **check_imap_connectivity(sender)})

    checks.append({"name": "SPF", "category": "dns", **check_spf(sender_domain)})
    checks.append({"name": "DKIM", "category": "dns", **check_dkim(sender_domain)})
    checks.append({"name": "DMARC", "category": "dns", **check_dmarc(sender_domain)})

    recipient_domains = (
        db.query(Contact.domain)
        .join(PlanRecipient, PlanRecipient.contact_id == Contact.id)
        .filter(PlanRecipient.plan_id == plan_id)
        .distinct()
        .limit(20)
        .all()
    )
    domains = [row[0] for row in recipient_domains if row[0]]
    mx_results = check_recipient_mx(domains)
    unreachable = [item["domain"] for item in mx_results if not item["has_mx"]]
    checks.append(
        {
            "name": "Recipient MX",
            "category": "mx",
            "ok": not unreachable,
            "message": (
                f"{len(domains)} domains checked, all have MX"
                if not unreachable
                else f"{len(unreachable)} domains missing MX: {', '.join(unreachable[:5])}"
            ),
        }
    )

    subject = plan.template_snapshot_subject or ""
    body = plan.template_snapshot_body or ""
    if not subject and not body:
        sample = (
            db.query(PlanRecipient)
            .filter(PlanRecipient.plan_id == plan_id, PlanRecipient.snapshot_subject.isnot(None))
            .first()
        )
        if sample:
            subject = sample.snapshot_subject or ""
            body = sample.snapshot_body or ""

    content_risks = scan_template_risk(subject, body)
    checks.append(
        {
            "name": "Content risk",
            "category": "content",
            "ok": not any(item["severity"] == "error" for item in content_risks),
            "message": (
                "No major content risk found"
                if not content_risks
                else "; ".join(item["detail"] for item in content_risks[:5])
            ),
        }
    )

    critical_failures = [c for c in checks if not c["ok"] and c["category"] in {"connectivity", "content"}]
    overall = "failed" if critical_failures else "passed"

    report = {
        "status": overall,
        "checks": checks,
        "timestamp": datetime.utcnow().isoformat(),
    }

    plan.preflight_status = overall
    plan.preflight_report = json.dumps(report, ensure_ascii=False)
    db.commit()
    return report
