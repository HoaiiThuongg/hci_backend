import csv
import io
import logging
from collections import defaultdict
from secrets import token_urlsafe
from statistics import mean, median
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.study import access_digest
from app.core.config import settings
from app.core.database import get_db
from app.core.study_admin_auth import (
    COOKIE, SESSION_SECONDS, accepts_password, new_session, require_admin,
    require_admin_header, reserve_login, sessions,
)
from app.models.lesson_item import LessonItem
from app.models.study import StudyAttempt, StudyParticipant, StudyRun
from app.study_admin import ASSIGNMENTS, ProvisionError, create_participant, detailed_csv

router = APIRouter(prefix="/study-admin", tags=["study-admin"])
audit = logging.getLogger("uvicorn.error")
COOKIE_PATH = f"{settings.API_V1_PREFIX}/study-admin"


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)


class Provision(BaseModel):
    participant: str = Field(min_length=1, max_length=32)
    assignment: Literal[1, 2, 3, 4]
    set_a: list[int] = Field(min_length=1, max_length=26)
    set_b: list[int] = Field(min_length=1, max_length=26)


@router.post("/login", dependencies=[Depends(require_admin_header)])
async def login(payload: Login, request: Request, response: Response):
    if not settings.STUDY_ADMIN_ACCOUNTS:
        raise HTTPException(503, "Chưa cấu hình tài khoản điều phối trên backend.")
    reserve_login(request)
    username = payload.username.strip()
    if not await run_in_threadpool(accepts_password, username, payload.password):
        raise HTTPException(401, "Tên đăng nhập hoặc mật khẩu chưa đúng.")

    sessions.pop(request.cookies.get(COOKIE, ""), None)
    response.set_cookie(
        COOKIE, new_session(username), max_age=SESSION_SECONDS,
        secure=settings.STUDY_ADMIN_SECURE_COOKIE, httponly=True, samesite="strict",
        path=COOKIE_PATH,
    )
    response.headers["Cache-Control"] = "no-store"
    return {"username": username}


@router.post("/logout", dependencies=[Depends(require_admin_header)])
async def logout(request: Request, response: Response):
    sessions.pop(request.cookies.get(COOKIE, ""), None)
    response.delete_cookie(COOKIE, path=COOKIE_PATH)
    return {"ok": True}


@router.get("/session")
async def session(response: Response, username: str = Depends(require_admin)):
    response.headers["Cache-Control"] = "no-store"
    return {"username": username}


@router.get("/catalog")
async def catalog(response: Response, _admin: str = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    items = await db.scalars(
        select(LessonItem).where(LessonItem.is_active == True, LessonItem.item_type == "static")
        .order_by(LessonItem.sign_label, LessonItem.id)
    )
    response.headers["Cache-Control"] = "no-store"
    return [
        {"id": item.id, "label": item.sign_label, "difficulty": item.difficulty,
         "video": (item.media or {}).get("demo_video")}
        for item in items
    ]


async def run_summaries(db):
    runs = list(await db.scalars(select(StudyRun).order_by(StudyRun.participant_code, StudyRun.run_order)))
    attempts = await db.scalars(select(StudyAttempt).order_by(StudyAttempt.run_id, StudyAttempt.sequence))
    attempts_by_run = defaultdict(list)
    for attempt in attempts:
        attempts_by_run[attempt.run_id].append(attempt)

    summaries = []
    for run in runs:
        first_correct = {}
        valid = 0
        samples = attempts_by_run[run.id]
        for attempt in samples:
            if attempt.valid_number is not None:
                valid += 1
                if attempt.result["observation"].get("is_correct") is True:
                    first_correct.setdefault(attempt.item_id, attempt.valid_number)
        first_wrong = {
            attempt.item_id for attempt in samples
            if attempt.valid_number == 1 and attempt.result["observation"].get("is_correct") is False
        }
        summaries.append({
            "participant": run.participant_code, "run_id": run.id, "run_order": run.run_order,
            "condition": run.condition, "sign_set": run.sign_set, "item_ids": run.item_ids,
            "status": "done" if run.helpfulness is not None else "survey" if run.ended_at else
                      "active" if run.started_at else "pending",
            "items_finished": run.item_index, "helpfulness": run.helpfulness,
            "valid_attempts": valid, "ungraded_attempts": len(samples) - valid,
            "first_correct": list(first_correct.values()),
            "practice_done": run.ended_at is not None,
            "duration_seconds": (run.ended_at - run.started_at).total_seconds() if run.ended_at and run.started_at else None,
            "initial_errors": len(first_wrong),
            "corrected": sum(item_id in first_correct for item_id in first_wrong),
            "correction_attempts": [first_correct[item_id] - 1 for item_id in first_wrong if item_id in first_correct],
        })
    return summaries


@router.get("/overview")
async def overview(response: Response, _admin: str = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    summaries = await run_summaries(db)
    grouped = defaultdict(list)
    for run in summaries:
        grouped[run["participant"]].append(run)

    paired = [runs for runs in grouped.values() if len(runs) == 2 and all(r["practice_done"] for r in runs)]
    analysis = {}
    for condition in ("fixed", "adaptive"):
        rows = [run for runs in paired for run in runs if run["condition"] == condition]
        successful = [attempt for run in rows for attempt in run["first_correct"]]
        total = sum(run["valid_attempts"] + run["ungraded_attempts"] for run in rows)
        ratings = [run["helpfulness"] for run in rows if run["helpfulness"]]
        errors = sum(run["initial_errors"] for run in rows)
        corrected = sum(run["corrected"] for run in rows)
        correction_attempts = [count for run in rows for count in run["correction_attempts"]]
        durations = [run["duration_seconds"] for run in rows if run["duration_seconds"] is not None]
        analysis[condition] = {
            "initial_errors": errors,
            "corrected": corrected,
            "median_correction_attempts": median(correction_attempts) if correction_attempts else None,
            "median_duration_seconds": median(durations) if durations else None,
            "survey_count": len(ratings),
            "signs_correct": len(successful), "signs_assigned": sum(len(r["item_ids"]) for r in rows),
            "median_attempts": median(successful) if successful else None,
            "ungraded_rate": sum(r["ungraded_attempts"] for r in rows) / total if total else None,
            "helpfulness": mean(ratings) if ratings else None,
        }
    counts = dict.fromkeys(ASSIGNMENTS, 0)
    for runs in grouped.values():
        pattern = tuple((r["condition"], r["sign_set"]) for r in runs)
        for assignment, expected in ASSIGNMENTS.items():
            if pattern == expected:
                counts[assignment] += 1
    participant_rows = list(await db.scalars(select(StudyParticipant)))
    profiles = {participant.code: participant for participant in participant_rows}
    questionnaire_stats = {}
    for key in ("learnability", "efficiency", "effectiveness", "recovery", "satisfaction", "clarity"):
        scores = [p.questionnaire[key] for p in participant_rows if p.questionnaire and key in p.questionnaire]
        questionnaire_stats[key] = {"count": len(scores), "mean": mean(scores) if scores else None}
    used = set(grouped)
    next_id = next(f"P{i:02}" for i in range(1, len(used) + 2) if f"P{i:02}" not in used)
    response.headers["Cache-Control"] = "no-store"
    return {
        "participants": [
            {"code": code, "runs": runs, "profile": profiles[code].profile, "questionnaire": profiles[code].questionnaire}
            for code, runs in grouped.items()
        ],
        "questionnaire_stats": questionnaire_stats,
        "paired_count": len(paired), "analysis": analysis,
        "suggested_id": next_id, "suggested_assignment": min(counts, key=counts.get),
    }


@router.post("/participants", dependencies=[Depends(require_admin_header)])
async def provision(payload: Provision, response: Response, admin: str = Depends(require_admin),
                    db: AsyncSession = Depends(get_db)):
    try:
        code, token = await create_participant(db, payload.participant, payload.assignment, payload.set_a, payload.set_b)
    except ProvisionError as exc:
        raise HTTPException(422, str(exc)) from exc
    audit.info("Study admin %s created participant %s", admin, code)
    response.headers["Cache-Control"] = "no-store"
    return {"code": code, "access_code": token}


@router.post("/participants/{code}/rotate", dependencies=[Depends(require_admin_header)])
async def rotate(code: str, response: Response, admin: str = Depends(require_admin),
                 db: AsyncSession = Depends(get_db)):
    participant = await db.get(StudyParticipant, code)
    if participant is None:
        raise HTTPException(404, "Không tìm thấy người tham gia.")
    token = token_urlsafe(18)
    participant.access_digest = access_digest(token)
    await db.commit()
    audit.info("Study admin %s rotated access for %s", admin, code)
    response.headers["Cache-Control"] = "no-store"
    return {"code": code, "access_code": token}


@router.get("/export/{kind}")
async def export(kind: Literal["summary", "detail", "paired"], admin: str = Depends(require_admin),
                 db: AsyncSession = Depends(get_db)):
    if kind == "detail":
        content = await detailed_csv(db)
    elif kind == "paired":
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        fields = ["sign_set", "initial_errors", "corrected", "median_correction_attempts", "duration_seconds", "helpfulness"]
        writer.writerow(["participant", *[f"{condition}_{field}" for condition in ("fixed", "adaptive") for field in fields]])
        grouped = defaultdict(dict)
        for run in await run_summaries(db):
            grouped[run["participant"]][run["condition"]] = run
        for code, matches in grouped.items():
            if len(matches) != 2 or not all(run["practice_done"] for run in matches.values()):
                continue
            values = [code]
            for condition in ("fixed", "adaptive"):
                run = matches[condition]
                attempts = run["correction_attempts"]
                values.extend([run["sign_set"], run["initial_errors"], run["corrected"],
                               median(attempts) if attempts else None, run["duration_seconds"],
                               run["helpfulness"] or None])
            writer.writerow(values)
        content = output.getvalue()
    else:
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["participant", "condition", "sign_set", "status", "items_assigned", "items_correct",
                         "valid_attempts", "ungraded_attempts", "median_attempts_on_success", "helpfulness"])
        for run in await run_summaries(db):
            successful = run["first_correct"]
            writer.writerow([
                run["participant"], run["condition"], run["sign_set"], run["status"], len(run["item_ids"]),
                len(successful), run["valid_attempts"], run["ungraded_attempts"],
                median(successful) if successful else "", run["helpfulness"],
            ])
        content = output.getvalue()
    audit.info("Study admin %s exported %s CSV", admin, kind)
    return Response("\ufeff" + content, media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="signora-study-{kind}.csv"',
        "Cache-Control": "no-store",
    })
