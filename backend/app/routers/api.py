from __future__ import annotations

import json
import secrets
import hashlib
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import insert, or_, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.models import SendLog, Subscriber, SubscriberStatus, WeeklyIssue, IssueStatus
from app.schemas import SubscribeIn, SubscribeOut, ManageUpdateIn
from app.services.analytics import capture_event
from app.services.posthog_logs import ph_logger
from app.services.digest_builder import append_subscription_footer
from app.services.email_notification import try_render_stored_notification
from app.services.email_service import send_email
from app.services.site_identity import enforce_sliding_ip_limit, enforce_sliding_limit, hash_email

router = APIRouter(prefix="/api", tags=["api"])
logger = logging.getLogger("uvicorn.error")


def _mask_email(email: str) -> str:
    e = email.strip()
    if "@" not in e:
        return "***"
    local, domain = e.split("@", 1)
    if len(local) <= 1:
        return f"*@{domain}"
    return f"{local[0]}***@{domain}"


def _tokens() -> tuple[str, str, str]:
    return secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(32)

def _fresh_tokens(db: Session, *, max_tries: int = 20) -> tuple[str, str, str]:
    """
    DuckDB-backed variants may not enforce UNIQUE constraints reliably.
    We proactively avoid token collisions by checking existing rows.
    """
    for _ in range(max_tries):
        confirm_t, unsub_t, manage_t = _tokens()
        hit = db.execute(
            select(Subscriber.id).where(
                or_(
                    Subscriber.confirm_token == confirm_t,
                    Subscriber.unsubscribe_token == unsub_t,
                    Subscriber.manage_token == manage_t,
                )
            )
        ).first()
        if hit is None:
            return confirm_t, unsub_t, manage_t
    raise HTTPException(status_code=503, detail="Token generation failed. Please retry.")

def _kind(base: str, email: str) -> str:
    h = hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:16]
    return f"{base}:{h}"

def _issue_key(issue: WeeklyIssue) -> str:
    # DuckDB-backed MySQL variants may not provide reliable auto-increment ids.
    # Use period_start (stable) as the issue identifier for dedupe.
    ps = getattr(issue, "period_start", None)
    if ps is not None:
        try:
            return ps.isoformat()
        except Exception:
            return str(ps)
    ra = getattr(issue, "ready_at", None)
    if ra is not None:
        try:
            return ra.isoformat()
        except Exception:
            return str(ra)
    return "unknown"


@router.post("/subscribe", response_model=SubscribeOut)
def subscribe(body: SubscribeIn, request: Request, db: Session = Depends(get_db)) -> SubscribeOut:
    enforce_sliding_ip_limit(
        request,
        bucket="sub",
        max_events=6,
        window_sec=600.0,
        detail="提交过于频繁，请稍后再试。",
    )
    enforce_sliding_limit(
        f"em:{hash_email(str(body.email))}",
        bucket="sub_em",
        max_events=3,
        window_sec=3600.0,
        detail="该邮箱提交过于频繁，请稍后再试。",
    )

    settings = get_settings()
    kws = [k.strip() for k in body.keywords if k.strip()][:3]
    keywords_json = json.dumps(kws, ensure_ascii=False)

    # DuckDB-backed MySQL variants may not enforce PK/auto-increment reliably.
    # Always treat email as the stable identity and avoid updating by id.
    existing = (
        db.execute(select(Subscriber).where(Subscriber.email == body.email).order_by(Subscriber.created_at.desc()))
        .scalars()
        .first()
    )
    if existing:
        if existing.status == SubscriberStatus.active.value:
            raise HTTPException(status_code=400, detail="This email is already subscribed.")
        if existing.status == SubscriberStatus.pending.value:
            # Pending but user may not receive the email; allow re-send with a fresh token.
            confirm_t, unsub_t, manage_t = _fresh_tokens(db)
            db.execute(
                update(Subscriber)
                .where(Subscriber.email == str(body.email))
                .where(Subscriber.status == SubscriberStatus.pending.value)
                .values(
                    mode=body.mode,
                    keywords_json=keywords_json,
                    confirm_token=confirm_t,
                    unsubscribe_token=unsub_t,
                    manage_token=manage_t,
                )
            )
            db.commit()

            confirm_link = f"{settings.public_app_url.rstrip('/')}/api/confirm?token={confirm_t}&email={str(body.email)}"
            unsub_link = f"{settings.public_app_url.rstrip('/')}/api/unsubscribe?token={unsub_t}"
            subject = "请确认订阅 AI Pulse"
            html = f"""<html><body style="font-family:system-ui,sans-serif">
<p>你好，</p>
<p style="color:#666;font-size:13px">此确认邮件发送至：<b>{str(body.email)}</b></p>
<p>请点击下方链接确认订阅 <b>AI Pulse</b>（无需注册）。</p>
<p><a href="{confirm_link}">确认订阅</a></p>
<p>若按钮无效，请复制链接到浏览器打开：<br/>{confirm_link}</p>
<hr style="border:none;border-top:1px solid #eee;margin:24px 0"/>
<p style="font-size:13px;color:#666">不想订阅了？点击这里：<a href="{unsub_link}">取消订阅</a></p>
<p style="font-size:12px;color:#999">（若在 QQ 邮箱被拦截，请复制此链接到浏览器打开：<br/>{unsub_link}）</p>
</body></html>"""
            text = f"此确认邮件发送至：{str(body.email)}\n\n请打开链接确认订阅：{confirm_link}\n\n取消订阅：{unsub_link}"
            try:
                send_email(
                    str(body.email), subject, html, text, list_unsubscribe_url=unsub_link
                )
            except Exception:
                raise HTTPException(status_code=503, detail="Mail service unavailable. Check SMTP configuration.")

            capture_event(
                request,
                "subscription_requested",
                {"mode": body.mode, "keyword_count": len(kws), "signup_state": "pending_resend"},
            )
            return SubscribeOut()
        # unsubscribed -> allow resubscribe (update in place to avoid FK/history issues)
        confirm_t, unsub_t, manage_t = _fresh_tokens(db)
        db.execute(
            update(Subscriber)
            .where(Subscriber.email == str(body.email))
            .where(Subscriber.status == SubscriberStatus.unsubscribed.value)
            .values(
                mode=body.mode,
                keywords_json=keywords_json,
                status=SubscriberStatus.pending.value,
                confirm_token=confirm_t,
                unsubscribe_token=unsub_t,
                manage_token=manage_t,
                confirmed_at=None,
            )
        )
        db.commit()

        confirm_link = f"{settings.public_app_url.rstrip('/')}/api/confirm?token={confirm_t}&email={str(body.email)}"
        unsub_link = f"{settings.public_app_url.rstrip('/')}/api/unsubscribe?token={unsub_t}"
        subject = "请确认订阅 AI Pulse"
        html = f"""<html><body style="font-family:system-ui,sans-serif">
<p>你好，</p>
<p style="color:#666;font-size:13px">此确认邮件发送至：<b>{str(body.email)}</b></p>
<p>请点击下方链接确认订阅 <b>AI Pulse</b>（无需注册）。</p>
<p><a href="{confirm_link}">确认订阅</a></p>
<p>若按钮无效，请复制链接到浏览器打开：<br/>{confirm_link}</p>
<hr style="border:none;border-top:1px solid #eee;margin:24px 0"/>
<p style="font-size:13px;color:#666">不想订阅了？点击这里：<a href="{unsub_link}">取消订阅</a></p>
<p style="font-size:12px;color:#999">（若在 QQ 邮箱被拦截，请复制此链接到浏览器打开：<br/>{unsub_link}）</p>
</body></html>"""
        text = f"此确认邮件发送至：{str(body.email)}\n\n请打开链接确认订阅：{confirm_link}\n\n取消订阅：{unsub_link}"
        try:
            send_email(
                str(body.email), subject, html, text, list_unsubscribe_url=unsub_link
            )
        except Exception:
            raise HTTPException(status_code=503, detail="Mail service unavailable. Check SMTP configuration.")

        capture_event(
            request,
            "subscription_requested",
            {"mode": body.mode, "keyword_count": len(kws), "signup_state": "resubscribe"},
        )
        return SubscribeOut()

    confirm_t, unsub_t, manage_t = _fresh_tokens(db)
    sub = Subscriber(
        email=str(body.email),
        mode=body.mode,
        keywords_json=keywords_json,
        status=SubscriberStatus.pending.value,
        confirm_token=confirm_t,
        unsubscribe_token=unsub_t,
        manage_token=manage_t,
    )
    db.add(sub)
    db.commit()

    confirm_link = f"{settings.public_app_url.rstrip('/')}/api/confirm?token={confirm_t}&email={str(body.email)}"
    unsub_link = f"{settings.public_app_url.rstrip('/')}/api/unsubscribe?token={unsub_t}"
    subject = "请确认订阅 AI Pulse"
    html = f"""<html><body style="font-family:system-ui,sans-serif">
<p>你好，</p>
<p style="color:#666;font-size:13px">此确认邮件发送至：<b>{str(body.email)}</b></p>
<p>请点击下方链接确认订阅 <b>AI Pulse</b>（无需注册）。</p>
<p><a href="{confirm_link}">确认订阅</a></p>
<p>若按钮无效，请复制链接到浏览器打开：<br/>{confirm_link}</p>
<hr style="border:none;border-top:1px solid #eee;margin:24px 0"/>
<p style="font-size:13px;color:#666">不想订阅了？点击这里：<a href="{unsub_link}">取消订阅</a></p>
<p style="font-size:12px;color:#999">（若在 QQ 邮箱被拦截，请复制此链接到浏览器打开：<br/>{unsub_link}）</p>
</body></html>"""
    text = f"此确认邮件发送至：{str(body.email)}\n\n请打开链接确认订阅：{confirm_link}\n\n取消订阅：{unsub_link}"
    try:
        send_email(
            str(body.email), subject, html, text, list_unsubscribe_url=unsub_link
        )
    except Exception:
        db.delete(sub)
        db.commit()
        raise HTTPException(status_code=503, detail="Mail service unavailable. Check SMTP configuration.")

    capture_event(
        request,
        "subscription_requested",
        {"mode": body.mode, "keyword_count": len(kws), "signup_state": "new"},
    )
    return SubscribeOut()


@router.get("/confirm")
def confirm(
    request: Request,
    token: str,
    email: str = Query(min_length=3),
    db: Session = Depends(get_db),
):
    settings = get_settings()
    email = email.strip()
    logger.info("confirm hit: email=%s", _mask_email(email))
    q = select(Subscriber).where(Subscriber.confirm_token == token)
    q = q.where(Subscriber.email == email)
    subs = db.execute(q.order_by(Subscriber.created_at.desc())).scalars().all()
    if not subs:
        # Strong safety: do not confirm if token/email mismatches.
        return RedirectResponse(url=f"{settings.frontend_url.rstrip('/')}/?error=invalid_token", status_code=302)
    sub = subs[0]
    logger.warning("confirm resolved: email=%s status=%s created_at=%s", sub.email, sub.status, getattr(sub, "created_at", None))
    # IMPORTANT:
    # DuckDB-backed MySQL variants may produce non-unique/unstable primary keys (e.g. many rows with id=0).
    # SQLAlchemy expires ORM instances on commit and may refresh by primary key, which can "swap" `sub`
    # to a different row sharing the same PK. Snapshot fields we must trust BEFORE committing.
    confirmed_email = (sub.email or "").strip()
    confirmed_mode = sub.mode
    confirmed_keywords_json = sub.keywords_json
    confirmed_unsub_token = sub.unsubscribe_token
    confirmed_manage_token = sub.manage_token
    # Defensive: if duplicated tokens exist (bad data), rotate tokens for the rest so future confirms don't crash.
    if len(subs) > 1:
        for dup in subs[1:]:
            new_confirm, new_unsub, new_manage = _fresh_tokens(db)
            db.execute(
                update(Subscriber)
                .where(Subscriber.email == dup.email)
                .where(Subscriber.confirm_token == token)
                .values(confirm_token=new_confirm, unsubscribe_token=new_unsub, manage_token=new_manage)
            )
        db.commit()
    if sub.status != SubscriberStatus.pending.value:
        return RedirectResponse(url=f"{settings.frontend_url.rstrip('/')}/?already_confirmed=1", status_code=302)

    # Avoid ORM rowcount checks (can trigger StaleDataError on some MySQL variants).
    now = datetime.now(timezone.utc)
    subscriber_id = sub.id
    if subscriber_id is None:
        raise HTTPException(status_code=500, detail="Subscriber id is missing.")
    db.execute(
        update(Subscriber)
        .where(Subscriber.email == confirmed_email)
        .where(Subscriber.confirm_token == token)
        .values(status=SubscriberStatus.active.value, confirmed_at=now)
    )
    db.commit()
    try:
        confirmed_kw_count = len(json.loads(confirmed_keywords_json or "[]"))
    except Exception:
        confirmed_kw_count = 0
    capture_event(
        request,
        "subscription_confirmed",
        {"mode": confirmed_mode, "keyword_count": confirmed_kw_count},
    )
    ph_logger.info(
        "subscription_confirmed",
        extra={"mode": confirmed_mode, "keyword_count": confirmed_kw_count},
    )

    # Send latest ready digest to THIS confirmed email only (deduped per issue+email).
    issue = (
        db.execute(
            select(WeeklyIssue)
            .where(WeeklyIssue.status == IssueStatus.ready.value)
            .order_by(WeeklyIssue.ready_at.desc())
        )
        .scalars()
        .first()
    )
    if not issue:
        logger.warning("confirm_digest skip: no ready issue (token=%s email=%s)", token, confirmed_email)
    else:
        # IMPORTANT: confirm only happens once per subscription cycle (pending -> active),
        # so dedupe is unnecessary here and can mask delivery issues on DuckDB-backed variants.
        issue_key = _issue_key(issue)
        k = _kind(f"confirm_digest:{issue_key}", confirmed_email)
        logger.warning("confirm_digest send: token=%s email=%s issue_key=%s", token, confirmed_email, issue_key)
        try:
            notification = try_render_stored_notification(
                issue.payload_json or "{}",
                recipient_email=confirmed_email,
                settings=settings,
            )
            if notification:
                subj, html_body, text_body = notification
                html_body = append_subscription_footer(
                    html_body, settings.public_app_url, confirmed_unsub_token, confirmed_manage_token
                )
                unsub_u = f"{settings.public_app_url.rstrip('/')}/api/unsubscribe?token={confirmed_unsub_token}"
                text_body += f"\n\n退订: {unsub_u}"
                send_email(
                    confirmed_email,
                    subj,
                    html_body,
                    text_body,
                    list_unsubscribe_url=unsub_u,
                )
                try:
                    db.execute(
                        insert(SendLog).values(
                            subscriber_id=subscriber_id,
                            issue_id=issue.id,
                            kind=k,
                        )
                    )
                    db.commit()
                except Exception:
                    db.rollback()
                    logger.exception(
                        "confirm_digest send_log failed: token=%s email=%s issue_id=%s",
                        token,
                        confirmed_email,
                        getattr(issue, "id", None),
                    )
            else:
                logger.warning(
                    "confirm_digest skip send: no valid email_payload (email=%s issue_id=%s)",
                    confirmed_email,
                    getattr(issue, "id", None),
                )
        except Exception:
            logger.exception(
                "confirm_digest failed: token=%s email=%s issue_id=%s",
                token,
                confirmed_email,
                getattr(issue, "id", None),
            )

    target = f"{settings.frontend_url.rstrip('/')}/?confirmed=1"
    html = f"""<!doctype html>
<html>
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <meta http-equiv="refresh" content="3;url={target}" />
    <title>AI Pulse</title>
  </head>
  <body style="font-family:system-ui,sans-serif;max-width:680px;margin:40px auto;padding:0 16px;">
    <h2>订阅已确认</h2>
    <p style="color:#666;font-size:13px">本次确认邮箱：<b>{confirmed_email}</b></p>
    <p>你现在可以关闭此页面，或点击按钮返回官网。</p>
    <p><a href="{target}" style="display:inline-block;padding:12px 16px;background:#0b5bff;color:#fff;border-radius:12px;text-decoration:none">返回 AI Pulse 官网</a></p>
    <p style="color:#666;font-size:13px">（将于 3 秒后自动跳转）</p>
  </body>
</html>"""
    return HTMLResponse(content=html, status_code=200)


@router.get("/resend_latest")
def resend_latest(request: Request, token: str, db: Session = Depends(get_db)):
    """
    Explicitly re-send the latest ready digest to the subscriber identified by manage_token.
    This avoids "sending to the wrong person" by binding the action to a per-subscriber token.
    """
    settings = get_settings()
    subs = (
        db.execute(select(Subscriber).where(Subscriber.manage_token == token).order_by(Subscriber.created_at.desc()))
        .scalars()
        .all()
    )
    if not subs:
        return RedirectResponse(url=f"{settings.frontend_url.rstrip('/')}/?error=invalid_token", status_code=302)
    sub = subs[0]
    # Snapshot fields before any commit/refresh. See note in confirm().
    target_email = (sub.email or "").strip()
    target_mode = sub.mode
    target_keywords_json = sub.keywords_json
    target_unsub_token = sub.unsubscribe_token
    target_manage_token = sub.manage_token
    if sub.status != SubscriberStatus.active.value or sub.confirmed_at is None:
        return RedirectResponse(url=f"{settings.frontend_url.rstrip('/')}/?error=not_active", status_code=302)

    issue = (
        db.execute(select(WeeklyIssue).where(WeeklyIssue.status == IssueStatus.ready.value).order_by(WeeklyIssue.ready_at.desc()))
        .scalars()
        .first()
    )
    if not issue:
        return RedirectResponse(url=f"{settings.frontend_url.rstrip('/')}/?error=no_issue", status_code=302)

    # Dedupe: only allow one resend per issue per email.
    issue_key = _issue_key(issue)
    k = _kind(f"resend_latest:{issue_key}", target_email)
    already = db.execute(select(SendLog).where(SendLog.kind == k)).scalar_one_or_none()
    if already:
        logger.warning("resend_latest skip: deduped (email=%s issue_key=%s)", target_email, issue_key)
    else:
        logger.warning("resend_latest send: email=%s issue_key=%s", target_email, issue_key)
        try:
            notification = try_render_stored_notification(
                issue.payload_json or "{}",
                recipient_email=target_email,
                settings=settings,
            )
            if notification:
                subj, html_body, text_body = notification
                subj = subj + "（补发）"
                html_body = append_subscription_footer(
                    html_body, settings.public_app_url, target_unsub_token, target_manage_token
                )
                unsub_u = f"{settings.public_app_url.rstrip('/')}/api/unsubscribe?token={target_unsub_token}"
                text_body += f"\n\n退订: {unsub_u}"
                send_email(
                    target_email, subj, html_body, text_body, list_unsubscribe_url=unsub_u
                )
                db.execute(insert(SendLog).values(subscriber_id=sub.id, issue_id=issue.id, kind=k))
                db.commit()
                capture_event(request, "latest_digest_resent", {"issue_key": issue_key, "mode": target_mode})
            else:
                logger.warning(
                    "resend_latest skip: no valid email_payload (email=%s issue_id=%s)",
                    target_email,
                    getattr(issue, "id", None),
                )
        except Exception:
            logger.exception("resend_latest failed: email=%s issue_id=%s", target_email, getattr(issue, "id", None))

    return RedirectResponse(url=f"{settings.frontend_url.rstrip('/')}/?resent=1", status_code=302)


def _perform_unsubscribe(db: Session, token: str) -> bool:
    """
    将匹配 token 的订阅者标为退订。返回是否找到匹配行。
    Gmail 等客户端的一键退订会对 List-Unsubscribe URL 发 POST（RFC 8058），须与 GET 共用此逻辑。
    """
    token = (token or "").strip()
    if not token:
        return False
    subs = (
        db.execute(select(Subscriber).where(Subscriber.unsubscribe_token == token).order_by(Subscriber.created_at.desc()))
        .scalars()
        .all()
    )
    if not subs:
        return False
    sub = subs[0]
    # Defensive: if duplicated tokens exist (bad data), rotate tokens for the rest.
    if len(subs) > 1:
        for dup in subs[1:]:
            new_confirm, new_unsub, new_manage = _fresh_tokens(db)
            db.execute(
                update(Subscriber)
                .where(Subscriber.email == dup.email)
                .where(Subscriber.unsubscribe_token == token)
                .values(confirm_token=new_confirm, unsubscribe_token=new_unsub, manage_token=new_manage)
            )
    db.execute(
        update(Subscriber)
        .where(Subscriber.email == sub.email)
        .where(Subscriber.unsubscribe_token == token)
        .values(status=SubscriberStatus.unsubscribed.value)
    )
    db.commit()
    return True


def _unsubscribe_redirect(ok: bool) -> RedirectResponse:
    settings = get_settings()
    base = settings.frontend_url.rstrip("/")
    if ok:
        return RedirectResponse(url=f"{base}/subscribe/unsubscribed", status_code=302)
    return RedirectResponse(url=f"{base}/?error=invalid_token", status_code=302)


@router.get("/unsubscribe")
def unsubscribe_get(request: Request, token: str, db: Session = Depends(get_db)):
    ok = _perform_unsubscribe(db, token)
    if ok:
        capture_event(request, "subscription_unsubscribed", {"method": "link"})
    return _unsubscribe_redirect(ok)


@router.post("/unsubscribe")
def unsubscribe_post(
    request: Request,
    token: str = Query(..., min_length=1),
    db: Session = Depends(get_db),
    list_unsubscribe: str | None = Form(default=None),
):
    # RFC 8058：正文常为 List-Unsubscribe=One-Click；退订凭 URL 中的 token 即可。
    _ = list_unsubscribe
    ok = _perform_unsubscribe(db, token)
    if ok:
        capture_event(request, "subscription_unsubscribed", {"method": "one_click"})
    return _unsubscribe_redirect(ok)
