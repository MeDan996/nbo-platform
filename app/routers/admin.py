"""Administration: exam integrity review, users, schools and exam finalisation."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy import func, or_, select

from app.db import utcnow
from app.models.attempt import Attempt, AttemptEvent
from app.models.enums import ExamMode, AttemptStatus, ExamStatus, FlagSeverity, FlagStatus, Role
from app.models.exam import Exam
from app.models.security import (
    AuditLog,
    CheatFlag,
    DeviceRecord,
    ExamAccessDenial,
    ExamAccessGrant,
    IpRecord,
    LoginEvent,
)
from app.models.user import School, User
from app.responses import redirect
from app.services import closing, control, exam_engine, reserved, stats
from app.services.anticheat import (
    OLD_SAME_ANSWERS, SAME_ANSWERS, departures, event_ms, recompute_risk, seconds_away,
)
from app.services.auth import is_private_ip, require_admin
from app.templating import PageContext, get_context, templates

router = APIRouter(prefix="/admin", tags=["admin"])


def _audit(ctx: PageContext, actor: User, action: str, entity: str, entity_id: int, **payload):
    ctx.db.add(
        AuditLog(
            actor_id=actor.id,
            action=action,
            entity_type=entity,
            entity_id=entity_id,
            payload=payload,
            ip_address=ctx.ip,
        )
    )


@router.get("")
def admin_home(ctx: PageContext = Depends(get_context), admin: User = Depends(require_admin)):
    db = ctx.db
    open_flags = int(
        db.scalar(select(func.count(CheatFlag.id)).where(CheatFlag.status == FlagStatus.OPEN))
        or 0
    )
    critical = int(
        db.scalar(
            select(func.count(CheatFlag.id)).where(
                CheatFlag.status == FlagStatus.OPEN,
                CheatFlag.severity.in_([FlagSeverity.HIGH, FlagSeverity.CRITICAL]),
            )
        )
        or 0
    )
    return templates.page(
        ctx,
        "admin/home.html",
        nav="admin",
        open_flags=open_flags,
        critical_flags=critical,
        denials=int(db.scalar(select(func.count(ExamAccessDenial.id))) or 0),
        users=int(db.scalar(select(func.count(User.id))) or 0),
        schools=int(db.scalar(select(func.count(School.id))) or 0),
        live_attempts=int(
            db.scalar(
                select(func.count(Attempt.id)).where(
                    Attempt.status == AttemptStatus.IN_PROGRESS
                )
            )
            or 0
        ),
        recent_flags=list(
            db.scalars(
                select(CheatFlag)
                .where(CheatFlag.status == FlagStatus.OPEN)
                .order_by(CheatFlag.id.desc())
                .limit(10)
            )
        ),
        exams=list(db.scalars(select(Exam).order_by(Exam.id.desc()).limit(10))),
    )


# --------------------------------------------------------------------------- #
# Integrity queue
# --------------------------------------------------------------------------- #
@router.get("/integrity")
def integrity(
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
    status: str = FlagStatus.OPEN.value,
    exam_id: int | None = None,
):
    stmt = select(CheatFlag).order_by(CheatFlag.severity.desc(), CheatFlag.id.desc())
    if status and status != "all":
        stmt = stmt.where(CheatFlag.status == status)
    if exam_id:
        stmt = stmt.where(CheatFlag.exam_id == exam_id)
    flags = list(ctx.db.scalars(stmt.limit(300)))

    # Sort by severity weight rather than the enum's alphabetical order.
    # What the old check of matching answers found comes last: it was mostly chance.
    flags.sort(key=lambda f: (f.rule == OLD_SAME_ANSWERS, -FlagSeverity(f.severity).score))
    attempts = {f.attempt_id: ctx.db.get(Attempt, f.attempt_id) for f in flags if f.attempt_id}
    exams = list(ctx.db.scalars(select(Exam).order_by(Exam.id.desc()).limit(50)))
    return templates.page(
        ctx,
        "admin/integrity.html",
        nav="admin",
        flags=flags,
        attempts=attempts,
        exams=exams,
        status=status,
        exam_id=exam_id,
        statuses=list(FlagStatus),
    )


@router.get("/attempt/{attempt_id}")
def attempt_detail(
    attempt_id: int,
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
):
    """Everything known about one sitting, for a human to judge."""
    attempt = ctx.db.get(Attempt, attempt_id)
    if attempt is None:
        raise HTTPException(status_code=404, detail="common.not_found")

    exam_engine.mark_attempt(ctx.db, attempt)
    ctx.db.flush()
    flags = list(ctx.db.scalars(select(CheatFlag).where(CheatFlag.attempt_id == attempt.id)))
    # A pair of sittings with the same answers has one flag, on the later of the two.
    named_in = [
        f for f in ctx.db.scalars(
            select(CheatFlag).where(
                CheatFlag.exam_id == attempt.exam_id, CheatFlag.rule == SAME_ANSWERS,
                CheatFlag.related_user_id == attempt.user_id,
            )
        )
        if (f.details or {}).get("other_attempt_id") == attempt.id
    ]
    events = list(
        ctx.db.scalars(
            select(AttemptEvent)
            .where(AttemptEvent.attempt_id == attempt.id)
            .order_by(AttemptEvent.id.desc())
            .limit(1000)
        )
    )
    gaps = departures(ctx.db, attempt)
    def same(column, value, limit: int = 30) -> tuple[list[Attempt], int]:
        """Other people's sittings of this exam with the same value, and how many."""
        if not value:
            return [], 0
        where = (Attempt.exam_id == attempt.exam_id, column == value,
                 Attempt.user_id != attempt.user_id)
        count = int(ctx.db.scalar(select(func.count(Attempt.id)).where(*where)) or 0)
        query = select(Attempt).where(*where).order_by(Attempt.id).limit(limit)
        return list(ctx.db.scalars(query)), count

    same_browser, _ = same(Attempt.browser_mark, attempt.browser_mark)
    same_ip, same_ip_count = same(Attempt.ip_address, attempt.ip_address)
    _, same_model_count = same(Attempt.device_fingerprint, attempt.device_fingerprint, limit=1)
    logins = list(
        ctx.db.scalars(
            select(LoginEvent)
            .where(LoginEvent.user_id == attempt.user_id)
            .order_by(LoginEvent.at.desc())
            .limit(20)
        )
    )
    return templates.page(
        ctx,
        "admin/attempt.html",
        nav="admin",
        attempt=attempt,
        flags=flags,
        named_in=named_in,
        events=_event_rows(attempt, events),
        away_seconds=seconds_away(gaps),
        same_browser=same_browser,
        same_ip=same_ip,
        same_ip_count=same_ip_count,
        same_model_count=same_model_count,
        logins=logins,
        related_users={
            f.related_user_id: ctx.db.get(User, f.related_user_id)
            for f in flags
            if f.related_user_id
        },
    )


def _event_rows(attempt: Attempt, events: list[AttemptEvent]) -> list[dict]:
    """Events newest first, with the time into the exam and the question on screen,
    numbered and lettered as this participant saw them."""
    papers = {
        entry["eq"]: (number, entry.get("statements", []))
        for number, entry in enumerate(attempt.question_order or [], start=1)
    }
    rows = []
    for event in events:
        ms = event_ms(attempt, event)
        eq = event.exam_question_id or (event.payload or {}).get("exam_question_id")
        number, statements = papers.get(eq, (None, []))
        letters = {str(s): letter for s, letter in zip(statements, "ABCDEFGH")}
        details = []
        for key, value in (event.payload or {}).items():
            if key == "changes":
                details += [f"{letters.get(k, k)}: {old} → {new}" for k, (old, new) in value.items()]
            elif key not in ("exam_question_id", "exam_id"):
                details.append(f"{key}={value}")
        minutes, seconds = divmod(ms // 1000, 60)
        rows.append({
            "event": event, "ms": ms, "time": f"{minutes}:{seconds:02d}",
            "question": number, "statement": letters.get(str(event.statement_id), ""),
            "details": ", ".join(details),
        })
    rows.sort(key=lambda r: (r["ms"], r["event"].id), reverse=True)
    return rows


@router.post("/flags/{flag_id}/resolve")
def resolve_flag(
    flag_id: int,
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
    decision: str = Form(...),
    note: str = Form(""),
):
    flag = ctx.db.get(CheatFlag, flag_id)
    if flag is None:
        raise HTTPException(status_code=404, detail="common.not_found")

    flag.status = FlagStatus(decision)
    flag.reviewed_by_id = admin.id
    flag.reviewed_at = utcnow()
    flag.resolution_note = note.strip() or None

    if flag.attempt_id:
        attempt = ctx.db.get(Attempt, flag.attempt_id)
        if attempt is not None:
            recompute_risk(ctx.db, attempt)
    _audit(ctx, admin, f"flag_{decision}", "cheat_flag", flag.id, rule=flag.rule)
    ctx.db.flush()
    return redirect(ctx, ctx.request.headers.get("referer") or "/admin/integrity")


@router.post("/attempts/{attempt_id}/void")
def void_attempt(
    attempt_id: int,
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
    reason: str = Form(...),
):
    """Invalidate a sitting. Ratings are not recomputed automatically - an
    organiser re-finalises the exam when they are done reviewing, so the field
    is corrected once rather than after every individual decision."""
    attempt = ctx.db.get(Attempt, attempt_id)
    if attempt is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    exam_engine.void_attempt(ctx.db, attempt, reason.strip(), actor=admin)
    closing.figures_changed(ctx.db, attempt.exam_id)
    _audit(ctx, admin, "attempt_voided", "attempt", attempt.id, reason=reason[:300])
    ctx.db.flush()
    return redirect(ctx, f"/admin/attempt/{attempt.id}")


@router.post("/attempts/{attempt_id}/restore")
def restore_attempt(
    attempt_id: int,
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
):
    attempt = ctx.db.get(Attempt, attempt_id)
    if attempt is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    ctx.db.refresh(attempt, with_for_update=True)
    if attempt.status is not AttemptStatus.VOIDED:  # pressed twice, or never voided
        return redirect(ctx, f"/admin/attempt/{attempt.id}")
    attempt.status = AttemptStatus.SUBMITTED
    attempt.void_reason = None
    if attempt.submitted_at is None:  # voided while it was running: now it is marked as it is
        attempt.submitted_at = min(utcnow(), attempt.expires_at or utcnow())
    closing.figures_changed(ctx.db, attempt.exam_id)
    _audit(ctx, admin, "attempt_restored", "attempt", attempt.id)
    ctx.db.flush()
    return redirect(ctx, f"/admin/attempt/{attempt.id}")


# --------------------------------------------------------------------------- #
# Blocked entries and overrides
# --------------------------------------------------------------------------- #
@router.get("/denials")
def denials(ctx: PageContext = Depends(get_context), admin: User = Depends(require_admin)):
    rows = list(
        ctx.db.scalars(
            select(ExamAccessDenial).order_by(ExamAccessDenial.id.desc()).limit(200)
        )
    )
    exams = {r.exam_id: ctx.db.get(Exam, r.exam_id) for r in rows}
    return templates.page(ctx, "admin/denials.html", nav="admin", rows=rows, exams=exams)


@router.post("/grants")
def grant_access(
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
    exam_id: int = Form(...),
    user_id: int = Form(...),
    reason: str = Form(""),
):
    """Let one participant past the automated blocks for one exam."""
    existing = ctx.db.scalars(
        select(ExamAccessGrant).where(
            ExamAccessGrant.exam_id == exam_id, ExamAccessGrant.user_id == user_id
        )
    ).first()
    if existing is None:
        ctx.db.add(
            ExamAccessGrant(
                exam_id=exam_id,
                user_id=user_id,
                granted_by_id=admin.id,
                reason=reason.strip() or None,
                waived_rules=[],
            )
        )
    _audit(ctx, admin, "access_granted", "exam", exam_id, user_id=user_id, reason=reason[:300])
    ctx.db.flush()
    return redirect(ctx, "/admin/denials")


# --------------------------------------------------------------------------- #
# Networks and devices
# --------------------------------------------------------------------------- #
@router.get("/networks")
def networks(ctx: PageContext = Depends(get_context), admin: User = Depends(require_admin)):
    ips = list(
        ctx.db.scalars(
            select(IpRecord).order_by(IpRecord.distinct_user_count.desc()).limit(200)
        )
    )
    devices = list(
        ctx.db.scalars(
            select(DeviceRecord)
            .where(DeviceRecord.distinct_user_count > 1)
            .order_by(DeviceRecord.distinct_user_count.desc())
            .limit(100)
        )
    )
    schools = list(ctx.db.scalars(select(School).order_by(School.name)))
    return templates.page(
        ctx, "admin/networks.html", nav="admin", ips=ips, devices=devices, schools=schools,
        is_private_ip=is_private_ip,
        # What the proxies in front of us added to this very request.
        forwarded=ctx.request.headers.get("x-forwarded-for", ""),
    )


@router.post("/networks/{ip_id}")
def update_ip(
    ip_id: int,
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
    action: str = Form(...),
    school_id: str = Form(""),
):
    record = ctx.db.get(IpRecord, ip_id)
    if record is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    if action == "allowlist":
        record.is_allowlisted = True
        record.is_blocked = False
        record.school_id = int(school_id) if school_id.isdigit() else record.school_id
    elif action == "block":
        if is_private_ip(record.ip_address):
            # Our own proxy, most likely: blocking it would shut everybody out.
            raise HTTPException(status_code=400, detail="bad_request")
        record.is_blocked = True
        record.is_allowlisted = False
    elif action == "clear":
        record.is_blocked = False
        record.is_allowlisted = False
    _audit(ctx, admin, f"ip_{action}", "ip_record", record.id, ip=record.ip_address)
    ctx.db.flush()
    return redirect(ctx, "/admin/networks")


# --------------------------------------------------------------------------- #
# Users and schools
# --------------------------------------------------------------------------- #
@router.get("/users")
def user_list(
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
    q: str = "",
):
    stmt = select(User).order_by(User.id.desc())
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            or_(User.email.ilike(like), User.username.ilike(like), User.full_name.ilike(like))
        )
    users = list(ctx.db.scalars(stmt.limit(200)))
    return templates.page(
        ctx, "admin/users.html", nav="admin", users=users, q=q, roles=list(Role)
    )


@router.post("/users/{user_id}")
def update_user(
    user_id: int,
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
    action: str = Form(...),
    role: str = Form(""),
    reason: str = Form(""),
):
    target = ctx.db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="common.not_found")

    if action == "set_role" and role:
        # Guard against an admin removing the last admin and locking everyone out.
        if Role(target.role) is Role.ADMIN and Role(role) is not Role.ADMIN:
            remaining = int(
                ctx.db.scalar(
                    select(func.count(User.id)).where(
                        User.role == Role.ADMIN, User.id != target.id
                    )
                )
                or 0
            )
            if remaining == 0:
                raise HTTPException(status_code=400, detail="cannot_remove_last_admin")
        target.role = Role(role)
    elif action == "ban":
        target.is_banned = True
        target.ban_reason = reason.strip() or None
    elif action == "unban":
        target.is_banned = False
        target.ban_reason = None

    _audit(ctx, admin, f"user_{action}", "user", target.id, role=role, reason=reason[:300])
    ctx.db.flush()
    return redirect(ctx, "/admin/users")


@router.get("/schools")
def school_list(ctx: PageContext = Depends(get_context), admin: User = Depends(require_admin)):
    schools = list(ctx.db.scalars(select(School).order_by(School.name)))
    counts = dict(
        ctx.db.execute(
            select(User.school_id, func.count(User.id)).group_by(User.school_id)
        ).all()
    )
    return templates.page(
        ctx, "admin/schools.html", nav="admin", schools=schools, counts=counts
    )


@router.post("/schools")
def save_school(
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
    school_id: str = Form(""),
    name: str = Form(...),
    city: str = Form(""),
    region: str = Form(""),
    cidrs: str = Form(""),
    max_from_ip: int = Form(40),
    is_verified: str = Form(""),
):
    """Create or update a school, including the networks it owns.

    Registering a school's public address range is what lets a whole computer
    lab sit an exam without tripping the shared-IP block.
    """
    import ipaddress

    parsed: list[str] = []
    for raw in cidrs.replace(",", "\n").split("\n"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            parsed.append(str(ipaddress.ip_network(raw, strict=False)))
        except ValueError:
            raise HTTPException(status_code=400, detail=f"bad_cidr:{raw}")

    school = ctx.db.get(School, int(school_id)) if school_id.isdigit() else None
    if school is None:
        school = School(name=name.strip()[:200])
        ctx.db.add(school)
    school.name = name.strip()[:200]
    school.city = city.strip()[:100] or None
    school.region = region.strip()[:100] or None
    school.allowlisted_cidrs = parsed
    school.max_concurrent_from_ip = max(1, min(500, int(max_from_ip)))
    school.is_verified = bool(is_verified)
    ctx.db.flush()

    _audit(ctx, admin, "school_saved", "school", school.id, cidrs=parsed)
    return redirect(ctx, "/admin/schools")


# --------------------------------------------------------------------------- #
# Exam lifecycle
# --------------------------------------------------------------------------- #
@router.post("/exams/{exam_id}/finalise")
def finalise(
    exam_id: int,
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
    apply_ratings: str = Form("on"),
    anyway: bool = Form(False),
):
    exam = ctx.db.get(Exam, exam_id)
    if exam is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    if exam.mode is not ExamMode.PRACTICE and not anyway and control.still_writing(ctx.db, exam.id):
        # Closing takes the paper away from everybody. That must not happen by a slip.
        return redirect(ctx, f"/admin/exams/{exam.id}/live?writing=1#close")
    closing.request(ctx.db, exam, bool(apply_ratings), admin.id)
    _audit(ctx, admin, "exam_finalised", "exam", exam.id, apply_ratings=bool(apply_ratings))
    response = redirect(ctx, f"/admin/exams/{exam.id}/closing")  # commits
    closing.wake()
    return response


@router.get("/exams/{exam_id}/closing")
def closing_page(
    exam_id: int,
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
):
    """How far the last closing is. Loads itself again until it has ended."""
    exam = ctx.db.get(Exam, exam_id)
    job = closing.latest(ctx.db, exam_id)
    if exam is None or job is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    return templates.page(ctx, "admin/finalised.html", nav="admin", exam=exam, job=job, report=job.report)


@router.post("/exams/{exam_id}/release-results")
def release_results(
    exam_id: int,
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
):
    exam = ctx.db.get(Exam, exam_id)
    if exam is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    exam.results_visible_at = utcnow()
    if exam.status is ExamStatus.OPEN:
        exam.status = ExamStatus.CLOSED
    _audit(ctx, admin, "results_released", "exam", exam.id)
    ctx.db.flush()
    return redirect(ctx, f"/survival/{exam.slug}/standings")


@router.get("/exams/{exam_id}/reserved")
def reserved_questions(
    exam_id: int,
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
):
    """Whether the questions of an exam are reserved, for whom, and who has opened them."""
    exam = ctx.db.get(Exam, exam_id)
    if exam is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    return templates.page(
        ctx, "admin/reserved.html", nav="admin", exam=exam, holds=reserved.holds(exam),
        over=reserved.is_over(ctx.db, exam), openings=reserved.openings(ctx.db, exam),
        most=reserved.MOST_SHOWN,
        numbers={eq.question_id: n for n, eq in enumerate(exam.questions, start=1)},
    )


@router.post("/exams/{exam_id}/release-questions")
def release_questions(
    exam_id: int,
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
):
    """Give all questions of an exam that is over back to the question bank."""
    exam = ctx.db.get(Exam, exam_id)
    if exam is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    if reserved.holds(exam):
        if not reserved.is_over(ctx.db, exam):
            raise HTTPException(status_code=409, detail="reserved.not_over")
        reserved.release(ctx.db, exam, admin, ctx.ip)
    return redirect(ctx, f"/admin/exams/{exam.id}/reserved")


@router.get("/exams/{exam_id}/analysis")
def item_analysis(
    exam_id: int,
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
):
    """Classical item analysis: which questions worked, and which misbehaved."""
    exam = ctx.db.get(Exam, exam_id)
    if exam is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    exam_stats = stats.stored_statistics(ctx.db, exam)
    if reserved.holds(exam):
        reserved.note(ctx.db, admin, "exam", exam.id, ctx.ip)

    rows = []
    for exam_question in sorted(exam.questions, key=lambda eq: eq.order):
        entry = (exam_stats.question_stats if exam_stats else {}).get(str(exam_question.question_id)) or {}
        rows.append(
            {
                "exam_question": exam_question,
                "question": exam_question.question,
                "p": entry.get("p"),
                "d": entry.get("d"),
                "n": entry.get("n", 0),
            }
        )
    return templates.page(
        ctx, "admin/analysis.html", nav="admin", exam=exam, rows=rows, exam_stats=exam_stats
    )
