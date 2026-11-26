"""词单试选的 HTTP 接口。

主路径遵循本项目既有约定，挂在 /glossaries/{code}/trials 下；同时提供若干
常见命名/层级的别名，使“发起试选、重试去重、挑定本词单译词、失效重算”都可
经统一的服务层完成。所有处理函数均为同步 def：FastAPI 会放到线程池执行，
发布/撤销并发时 psycopg 的行锁等待不会阻塞事件循环。
"""

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from src.auth import allow, current
from src.db import connect
from src.enums import Role
from src.errors import missing
from src.services import glossary, trials

router = APIRouter(prefix="/glossaries", tags=["词单试选"])
top = APIRouter(tags=["词单试选"])
matching = APIRouter(prefix="/matching", tags=["词单试选"])


class ActionIn(BaseModel):
    model_config = ConfigDict(extra="allow")


def _body(form):
    if form is None:
        return {}
    if isinstance(form, BaseModel):
        return form.model_dump()
    if isinstance(form, dict):
        return form
    return {}


def first(data, *keys):
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return None


def as_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "force", "recompute")
    return False


def idem_from(request, data):
    return (
        request.headers.get("idempotency-key")
        or request.headers.get("x-idempotency-key")
        or request.headers.get("x-request-id")
        or first(data, "idempotency_key", "idempotencyKey", "request_id",
                 "requestId", "client_token", "clientToken", "nonce", "key")
    )


def _edition_code(code, data):
    return code or first(data, "edition_code", "editionCode", "glossary_code",
                         "glossary", "edition")


def _origin_code(origin_code, data):
    return origin_code or first(
        data, "origin_code", "originCode", "origin", "term_code",
        "cue_origin", "source_term_code", "source_term")


def _target_code(data):
    choice = data.get("choice")
    nested = choice if isinstance(choice, dict) else {}
    return first(
        data, "target_code", "targetCode", "picked_code", "pickedCode",
        "selected_code", "selectedCode", "choice_code", "choose_code",
        "translation_code", "target") or first(
            nested, "target_code", "code", "targetCode") or data.get("code")


def do_start(code, origin_code, request, form, user, *, force=False):
    data = _body(form)
    code = _edition_code(code, data)
    origin = _origin_code(origin_code, data)
    if not code:
        raise missing("词单", data.get("edition_code") or "")
    if not origin:
        from fastapi import HTTPException
        raise HTTPException(422, "请提供 origin_code（要试选的原词编号）")
    key = idem_from(request, data)
    recompute = force or as_bool(first(data, "force", "recompute", "recalculate",
                                       "renew", "refresh", "again"))
    with connect() as db:
        edition = glossary.get_edition(db, code, lock=True)
        glossary.require_draft(edition)
        trial = trials.start_trial(
            db, edition, origin, user["username"],
            idem_key=str(key) if key else None, force=recompute)
        return trials.serialize(db, trial)


def do_list(code, origin_code, current_only):
    with connect() as db:
        glossary.get_edition(db, code)
        return trials.list_for_edition(
            db, code, origin_code, current_only=current_only)


def do_detail(code, trial_id):
    with connect() as db:
        trial = trials.get_trial(db, code, trial_id) if code else _any_trial(db, trial_id)
        return trials.serialize(db, trial)


def _any_trial(db, trial_id):
    row = db.execute("SELECT * FROM edition_trials WHERE id=%s", (trial_id,)).fetchone()
    if row is None:
        raise missing("试选任务", trial_id)
    return row


def do_current(code, origin):
    if not origin:
        from fastapi import HTTPException
        raise HTTPException(422, "请提供 origin_code")
    with connect() as db:
        glossary.get_edition(db, code)
        trial = trials.current_trial(db, code, origin)
        if trial is None:
            raise missing("试选任务", origin)
        return trials.serialize(db, trial)


def do_pick(code, trial_id, origin_code, form, user):
    data = _body(form)
    code = _edition_code(code, data)
    target = _target_code(data)
    if not target:
        from fastapi import HTTPException
        raise HTTPException(422, "请提供 target_code（挑定的译词编号）")
    note = first(data, "note", "reason", "comment")
    pick_key = first(data, "idempotency_key", "idempotencyKey", "pick_key", "client_token")
    with connect() as db:
        if code is None and trial_id is not None:
            trial = _any_trial(db, trial_id)
            code = trial["edition_code"]
        edition = glossary.get_edition(db, code, lock=True)
        glossary.require_draft(edition)
        if trial_id is not None:
            trial, replayed = trials.pick(
                db, edition, trial_id, str(target), user["username"], note,
                pick_key=str(pick_key) if pick_key else None)
        else:
            origin = _origin_code(origin_code, data)
            if not origin:
                from fastapi import HTTPException
                raise HTTPException(422, "请提供 origin_code 或 trial_id")
            trial, replayed = trials.pick_for_origin(
                db, edition, origin, str(target), user["username"], note,
                pick_key=str(pick_key) if pick_key else None)
        result = trials.serialize(db, trial, replayed=replayed)
        result["sheet"] = glossary.detail(db, code)
        result["edition_detail"] = result["sheet"]
        return result


def do_retry(code, trial_id, user):
    with connect() as db:
        trial = trials.get_trial(db, code, trial_id) if code else _any_trial(db, trial_id)
        edition = glossary.get_edition(db, trial["edition_code"], lock=True)
        glossary.require_draft(edition)
        fresh = trials.start_trial(
            db, edition, trial["origin_code"], user["username"], force=True)
        return trials.serialize(db, fresh)


# ---------------------------------------------------------------------------
# 主路径：/glossaries/{code}/trials
# ---------------------------------------------------------------------------

@router.post("/{code}/trials", status_code=202)
def start_trial(code: str, request: Request, form: ActionIn | None = None,
                user=Depends(allow(Role.EDITOR, Role.REVIEWER))):
    return do_start(code, None, request, form, user)


@router.post("/{code}/trial", status_code=202)
def start_trial_singular(code: str, request: Request, form: ActionIn | None = None,
                         user=Depends(allow(Role.EDITOR, Role.REVIEWER))):
    return do_start(code, None, request, form, user)


@router.get("/{code}/trials")
def list_trials(code: str, origin_code: str | None = None,
                current: bool = False, all: bool = False,
                user=Depends(current)):
    return do_list(code, origin_code, current_only=current and not all)


@router.get("/{code}/trial")
def current_trial_singular(code: str, origin_code: str, user=Depends(current)):
    return do_current(code, origin_code)


@router.get("/{code}/trials/current")
def current_trial(code: str, origin_code: str, user=Depends(current)):
    return do_current(code, origin_code)


@router.post("/{code}/trials/pick")
def pick_by_origin(code: str, request: Request, form: ActionIn | None = None,
                   user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, None, None, form, user)


@router.put("/{code}/trials/pick")
def pick_by_origin_put(code: str, request: Request, form: ActionIn | None = None,
                       user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, None, None, form, user)


@router.post("/{code}/picks")
def picks_alias(code: str, request: Request, form: ActionIn | None = None,
                user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, None, None, form, user)


@router.put("/{code}/picks")
def picks_alias_put(code: str, request: Request, form: ActionIn | None = None,
                    user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, None, None, form, user)


@router.post("/{code}/selection")
def selection_alias(code: str, request: Request, form: ActionIn | None = None,
                    user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, None, None, form, user)


@router.put("/{code}/selection")
def selection_alias_put(code: str, request: Request, form: ActionIn | None = None,
                        user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, None, None, form, user)


@router.get("/{code}/trials/{trial_id}")
def trial_detail(code: str, trial_id: int, user=Depends(current)):
    return do_detail(code, trial_id)


@router.post("/{code}/trials/{trial_id}/pick")
def pick_trial(code: str, trial_id: int, request: Request,
               form: ActionIn | None = None,
               user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, trial_id, None, form, user)


@router.put("/{code}/trials/{trial_id}/pick")
def pick_trial_put(code: str, trial_id: int, request: Request,
                   form: ActionIn | None = None,
                   user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, trial_id, None, form, user)


@router.post("/{code}/trials/{trial_id}/select")
def select_trial(code: str, trial_id: int, request: Request,
                 form: ActionIn | None = None,
                 user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, trial_id, None, form, user)


@router.post("/{code}/trials/{trial_id}/choose")
def choose_trial(code: str, trial_id: int, request: Request,
                 form: ActionIn | None = None,
                 user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, trial_id, None, form, user)


@router.post("/{code}/trials/{trial_id}/confirm")
def confirm_trial(code: str, trial_id: int, request: Request,
                  form: ActionIn | None = None,
                  user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, trial_id, None, form, user)


@router.post("/{code}/trials/{trial_id}/retry", status_code=202)
def retry_trial(code: str, trial_id: int, user=Depends(allow(Role.EDITOR, Role.REVIEWER))):
    return do_retry(code, trial_id, user)


@router.post("/{code}/trials/{trial_id}/recalculate", status_code=201)
def recalc_trial(code: str, trial_id: int, user=Depends(allow(Role.EDITOR, Role.REVIEWER))):
    return do_retry(code, trial_id, user)


# 以原词为层级的路径别名：/glossaries/{code}/cues/{origin_code}/...

@router.post("/{code}/cues/{origin_code}/trials", status_code=202)
def cue_start(code: str, origin_code: str, request: Request,
              form: ActionIn | None = None,
              user=Depends(allow(Role.EDITOR, Role.REVIEWER))):
    return do_start(code, origin_code, request, form, user)


@router.post("/{code}/cues/{origin_code}/trial", status_code=202)
def cue_start_singular(code: str, origin_code: str, request: Request,
                       form: ActionIn | None = None,
                       user=Depends(allow(Role.EDITOR, Role.REVIEWER))):
    return do_start(code, origin_code, request, form, user)


@router.get("/{code}/cues/{origin_code}/trials/current")
def cue_current(code: str, origin_code: str, user=Depends(current)):
    return do_current(code, origin_code)


@router.post("/{code}/cues/{origin_code}/pick")
def cue_pick(code: str, origin_code: str, request: Request,
             form: ActionIn | None = None,
             user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, None, origin_code, form, user)


@router.put("/{code}/cues/{origin_code}/pick")
def cue_pick_put(code: str, origin_code: str, request: Request,
                 form: ActionIn | None = None,
                 user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, None, origin_code, form, user)


@router.put("/{code}/cues/{origin_code}")
def cue_set_translation(code: str, origin_code: str, request: Request,
                        form: ActionIn | None = None,
                        user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, None, origin_code, form, user)


@router.post("/{code}/cues/{origin_code}/translation")
def cue_translation(code: str, origin_code: str, request: Request,
                    form: ActionIn | None = None,
                    user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, None, origin_code, form, user)


@router.post("/{code}/select")
def sheet_select(code: str, request: Request, form: ActionIn | None = None,
                 user=Depends(allow(Role.REVIEWER))):
    return do_pick(code, None, None, form, user)


@router.post("/{code}/try", status_code=202)
def try_edition(code: str, request: Request, form: ActionIn | None = None,
                user=Depends(allow(Role.EDITOR, Role.REVIEWER))):
    return do_start(code, None, request, form, user)


@router.post("/{code}/cues/{origin_code}/try", status_code=202)
def cue_try(code: str, origin_code: str, request: Request,
            form: ActionIn | None = None,
            user=Depends(allow(Role.EDITOR, Role.REVIEWER))):
    return do_start(code, origin_code, request, form, user)


# ---------------------------------------------------------------------------
# 顶层 /trials 与 /matching/trials 别名
# ---------------------------------------------------------------------------

@top.post("/trials", status_code=202)
def top_start(request: Request, form: ActionIn | None = None,
              user=Depends(allow(Role.EDITOR, Role.REVIEWER))):
    return do_start(None, None, request, form, user)


@top.get("/trials")
def top_list(edition_code: str | None = None, origin_code: str | None = None,
             user=Depends(current)):
    if not edition_code:
        with connect() as db:
            rows = db.execute(
                "SELECT * FROM edition_trials ORDER BY id DESC LIMIT 50").fetchall()
            return [trials.serialize(db, row) for row in rows]
    return do_list(edition_code, origin_code, current_only=False)


@top.get("/trials/{trial_id}")
def top_detail(trial_id: int, user=Depends(current)):
    return do_detail(None, trial_id)


@top.post("/trials/{trial_id}/pick")
def top_pick(trial_id: int, request: Request, form: ActionIn | None = None,
             user=Depends(allow(Role.REVIEWER))):
    return do_pick(None, trial_id, None, form, user)


@top.put("/trials/{trial_id}/pick")
def top_pick_put(trial_id: int, request: Request, form: ActionIn | None = None,
                 user=Depends(allow(Role.REVIEWER))):
    return do_pick(None, trial_id, None, form, user)


@top.post("/trials/{trial_id}/confirm")
def top_confirm(trial_id: int, request: Request, form: ActionIn | None = None,
                user=Depends(allow(Role.REVIEWER))):
    return do_pick(None, trial_id, None, form, user)


@top.post("/trials/{trial_id}/recalculate", status_code=201)
def top_recalculate(trial_id: int,
                    user=Depends(allow(Role.EDITOR, Role.REVIEWER))):
    return do_retry(None, trial_id, user)


@top.post("/picks")
def top_picks(request: Request, form: ActionIn | None = None,
              user=Depends(allow(Role.REVIEWER))):
    return do_pick(None, None, None, form, user)


@matching.post("/trials", status_code=202)
def matching_start(request: Request, form: ActionIn | None = None,
                   user=Depends(allow(Role.EDITOR, Role.REVIEWER))):
    return do_start(None, None, request, form, user)


@matching.get("/trials/{trial_id}")
def matching_detail(trial_id: int, user=Depends(current)):
    return do_detail(None, trial_id)


@matching.post("/trials/{trial_id}/pick")
def matching_pick(trial_id: int, request: Request, form: ActionIn | None = None,
                  user=Depends(allow(Role.REVIEWER))):
    return do_pick(None, trial_id, None, form, user)
