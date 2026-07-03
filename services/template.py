"""Template service - CRUD and variable rendering for email templates."""

import re
from sqlalchemy.orm import Session

from core.models import Template, EventLog


def list_templates(db: Session, site_id_filter: int | None = None) -> list[Template]:
    """List all templates, optionally filtered by site_id."""
    query = db.query(Template)
    if site_id_filter is not None:
        query = query.filter(
            (Template.site_id == site_id_filter) | (Template.site_id.is_(None))
        )
    return query.order_by(Template.updated_at.desc()).all()


def create_template(
    db: Session,
    name: str,
    template_type: str = "static",
    site_id: int | None = None,
    subject_template: str | None = None,
    body_html: str | None = None,
    notes: str | None = None,
    # AI outreach strategy fields
    ai_goal: str | None = None,
    ai_tone: str | None = None,
    ai_length_target: str | None = None,
    ai_cta_rule: str | None = None,
    ai_forbidden_phrases: str | None = None,
    ai_variation_level: str | None = None,
    ai_extra_instructions: str | None = None,
) -> Template:
    """Create a new email template (static or ai_outreach)."""
    tpl = Template(
        name=name,
        template_type=template_type,
        site_id=site_id if site_id else None,
        subject_template=subject_template,
        body_html=body_html,
        notes=notes,
        ai_goal=ai_goal,
        ai_tone=ai_tone,
        ai_length_target=ai_length_target,
        ai_cta_rule=ai_cta_rule,
        ai_forbidden_phrases=ai_forbidden_phrases,
        ai_variation_level=ai_variation_level or "medium",
        ai_extra_instructions=ai_extra_instructions,
    )
    db.add(tpl)
    db.flush()

    db.add(EventLog(
        event_type="create",
        entity_type="template",
        entity_id=tpl.id,
        message=f"创建邮件模板「{name}」",
    ))
    db.commit()
    db.refresh(tpl)
    return tpl


def update_template(db: Session, template_id: int, data: dict) -> Template | None:
    """Update template fields. Returns None if not found.

    Raises ValueError if the update would leave a static template without
    subject or body.
    """
    tpl = db.query(Template).get(template_id)
    if not tpl:
        return None

    allowed = {
        "name", "template_type", "site_id", "subject_template", "body_html", "notes",
        "ai_goal", "ai_tone", "ai_length_target", "ai_cta_rule",
        "ai_forbidden_phrases", "ai_variation_level", "ai_extra_instructions",
    }
    for key, value in data.items():
        if key in allowed:
            # Allow clearing site_id by passing None / 0
            if key == "site_id" and not value:
                value = None
            setattr(tpl, key, value)

    # Validate: static templates must retain subject and body
    effective_type = tpl.template_type
    if effective_type == "static":
        if not tpl.subject_template or not tpl.subject_template.strip():
            raise ValueError("静态模板必须保留邮件主题")
        if not tpl.body_html or not tpl.body_html.strip():
            raise ValueError("静态模板必须保留邮件正文")

    db.commit()
    db.refresh(tpl)
    return tpl


def delete_template(db: Session, template_id: int) -> bool:
    """Delete a template. Returns False if not found."""
    tpl = db.query(Template).get(template_id)
    if not tpl:
        return False

    db.add(EventLog(
        event_type="delete",
        entity_type="template",
        entity_id=tpl.id,
        message=f"删除邮件模板「{tpl.name}」",
    ))
    db.delete(tpl)
    db.commit()
    return True


def render_template_vars(subject: str | None, body: str | None, variables: dict) -> tuple[str, str]:
    """Replace {{var_name}} patterns with values from the variables dict.

    Supported variables:
        site_name, site_url, sender_name,
        contact_email, contact_name, contact_domain
    """
    def _replace(text: str | None) -> str:
        if not text:
            return ""
        def replacer(m):
            var_name = m.group(1).strip()
            return variables.get(var_name, m.group(0))
        return re.sub(r"\{\{(\s*\w+\s*)\}\}", replacer, text)

    return _replace(subject), _replace(body)
