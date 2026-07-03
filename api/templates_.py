"""FastAPI router for email template management."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core.database import get_db
from services.template import (
    list_templates, create_template, update_template, delete_template, render_template_vars,
)

router = APIRouter()


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class TemplateCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    template_type: str = Field("static", max_length=20)  # static / ai_outreach
    site_id: int | None = Field(None, gt=0)
    # Static fields
    subject_template: str | None = Field(None, max_length=500)
    body_html: str | None = Field(None, max_length=200_000)
    # AI outreach strategy fields
    ai_goal: str | None = Field(None, max_length=2000)
    ai_tone: str | None = Field(None, max_length=500)
    ai_length_target: str | None = Field(None, max_length=200)
    ai_cta_rule: str | None = Field(None, max_length=2000)
    ai_forbidden_phrases: str | None = Field(None, max_length=4000)
    ai_variation_level: str | None = Field(None, max_length=50)
    ai_extra_instructions: str | None = Field(None, max_length=8000)
    notes: str | None = Field(None, max_length=4000)


class TemplateUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=255)
    template_type: str | None = Field(None, max_length=20)
    site_id: int | None = Field(None, gt=0)
    subject_template: str | None = Field(None, max_length=500)
    body_html: str | None = Field(None, max_length=200_000)
    ai_goal: str | None = Field(None, max_length=2000)
    ai_tone: str | None = Field(None, max_length=500)
    ai_length_target: str | None = Field(None, max_length=200)
    ai_cta_rule: str | None = Field(None, max_length=2000)
    ai_forbidden_phrases: str | None = Field(None, max_length=4000)
    ai_variation_level: str | None = Field(None, max_length=50)
    ai_extra_instructions: str | None = Field(None, max_length=8000)
    notes: str | None = Field(None, max_length=4000)


class PreviewRequest(BaseModel):
    subject: str | None = None
    body: str | None = None
    variables: dict | None = None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/")
def api_list_templates(site_id: int | None = None, db: Session = Depends(get_db)):
    templates = list_templates(db, site_id_filter=site_id)
    return [
        {
            "id": t.id,
            "name": t.name,
            "template_type": t.template_type,
            "site_id": t.site_id,
            "site_name": t.site.name if t.site else None,
            "subject_template": t.subject_template,
            "body_html": t.body_html,
            "ai_goal": t.ai_goal,
            "ai_tone": t.ai_tone,
            "ai_length_target": t.ai_length_target,
            "ai_cta_rule": t.ai_cta_rule,
            "ai_forbidden_phrases": t.ai_forbidden_phrases,
            "ai_variation_level": t.ai_variation_level,
            "ai_extra_instructions": t.ai_extra_instructions,
            "notes": t.notes,
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "updated_at": t.updated_at.isoformat() if t.updated_at else None,
        }
        for t in templates
    ]


@router.post("/")
def api_create_template(body: TemplateCreate, db: Session = Depends(get_db)):
    if body.template_type == "static":
        if not body.subject_template or not body.subject_template.strip():
            raise HTTPException(status_code=422, detail="静态模板必须填写邮件主题")
        if not body.body_html or not body.body_html.strip():
            raise HTTPException(status_code=422, detail="静态模板必须填写邮件正文")
    tpl = create_template(
        db,
        name=body.name,
        template_type=body.template_type,
        site_id=body.site_id,
        subject_template=body.subject_template,
        body_html=body.body_html,
        notes=body.notes,
        ai_goal=body.ai_goal,
        ai_tone=body.ai_tone,
        ai_length_target=body.ai_length_target,
        ai_cta_rule=body.ai_cta_rule,
        ai_forbidden_phrases=body.ai_forbidden_phrases,
        ai_variation_level=body.ai_variation_level,
        ai_extra_instructions=body.ai_extra_instructions,
    )
    return {"id": tpl.id, "name": tpl.name, "message": "创建成功"}


@router.put("/{template_id}")
def api_update_template(template_id: int, body: TemplateUpdate, db: Session = Depends(get_db)):
    data = body.model_dump(exclude_unset=True)
    try:
        tpl = update_template(db, template_id, data)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if not tpl:
        raise HTTPException(status_code=404, detail="模板不存在")
    return {"id": tpl.id, "name": tpl.name, "message": "更新成功"}


@router.delete("/{template_id}")
def api_delete_template(template_id: int, db: Session = Depends(get_db)):
    ok = delete_template(db, template_id)
    if not ok:
        raise HTTPException(status_code=404, detail="模板不存在")
    return {"message": "删除成功"}


@router.post("/{template_id}/preview")
def api_preview_template(template_id: int, body: PreviewRequest, db: Session = Depends(get_db)):
    from core.models import Template as TemplateModel
    tpl = db.query(TemplateModel).get(template_id)
    if not tpl:
        raise HTTPException(status_code=404, detail="模板不存在")

    subject = body.subject or tpl.subject_template
    body_html = body.body or tpl.body_html
    variables = body.variables or {
        "site_name": "示例站点",
        "site_url": "https://example.com",
        "sender_name": "张三",
        "contact_email": "contact@example.com",
        "contact_name": "李四",
        "contact_domain": "example.com",
    }

    rendered_subject, rendered_body = render_template_vars(subject, body_html, variables)
    return {"subject": rendered_subject, "body": rendered_body}
