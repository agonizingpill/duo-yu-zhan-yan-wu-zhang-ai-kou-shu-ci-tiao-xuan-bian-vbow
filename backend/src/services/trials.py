"""词单“试选”：按演出日 + 用途预筛许可，再在剩余语料上计算相似度。

与全局候选扫描不同：
* 试选归属于某一份词单（继承演出日、目标语种、用途）；
* 审核员的挑定（picked_code）只保存在试选上，仅供该词单使用，
  绝不改写 approved_pairs 中的全局生效映射；
* 试选记录参与计算的全部语料许可，发布时连同这些许可一起加锁复核，
  因此“只参与过计算”的词被撤销许可也会拦住发布；
* 同一请求可用幂等键或词单 + 原词的当前试选去重，重试不新增任务；
* 许可变化会让未发布的试选失效，需要重新试选、重新挑定。
"""

from src.audit import record
from src.errors import missing
from src.services.catalogue import term
from src.services.embedding import rank_candidates
from src.services.rights import objection

TRIAL_COLUMNS = """
SELECT t.* FROM edition_trials t
"""


def get_trial(db, edition_code, trial_id, *, lock=False):
    row = db.execute(
        "SELECT * FROM edition_trials WHERE edition_code=%s AND id=%s"
        + (" FOR UPDATE" if lock else ""),
        (edition_code, trial_id),
    ).fetchone()
    if row is None:
        raise missing("试选任务", trial_id)
    return row


def current_trial(db, edition_code, origin_code, *, lock=False):
    return db.execute(
        "SELECT * FROM edition_trials WHERE edition_code=%s AND origin_code=%s AND current"
        + (" FOR UPDATE" if lock else ""),
        (edition_code, origin_code),
    ).fetchone()


def _filtered_targets(db, trial):
    """启用的目标语词条中，许可覆盖该演出日（含当前日约束）与用途的部分。"""
    targets = db.execute(
        """SELECT t.*, r.expires_on, r.revoked_at, r.allow_recording
        FROM cue_terms t JOIN source_rights r ON r.code = t.source_code
        WHERE t.language = %s AND t.active
        ORDER BY t.code""",
        (trial["target_language"],),
    ).fetchall()
    return [row for row in targets
            if objection(row, trial["show_date"], trial["channel"]) is None]


def _run_calculation(db, trial):
    """在已锁定的 queued 试选行上执行计算并写回结果。"""
    origin = term(db, trial["origin_code"])
    eligible = _filtered_targets(db, trial)
    try:
        ranking, metrics = rank_candidates(origin, eligible)
    except ValueError as error:
        db.execute(
            """UPDATE edition_trials
            SET status='failed', error=%s, started_at=now(), completed_at=now()
            WHERE id=%s""",
            (str(error), trial["id"]),
        )
        return db.execute("SELECT * FROM edition_trials WHERE id=%s",
                          (trial["id"],)).fetchone()

    score_by_code = {code: score for code, score in ranking}
    rank_by_code = {code: index for index, (code, _) in enumerate(ranking, 1)}
    with db.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO edition_trial_candidates
               (trial_id,target_code,source_code,rank,similarity)
               VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (trial_id,target_code) DO NOTHING""",
            [(trial["id"], row["code"], row["source_code"],
              rank_by_code.get(row["code"]), score_by_code.get(row["code"]))
             for row in eligible],
        )
    db.execute(
        """UPDATE edition_trials SET status='ready', dimensions=%(dimensions)s,
        vocabulary_size=%(vocabulary_size)s, explained_variance=%(explained_variance)s,
        fingerprint=%(fingerprint)s, error=NULL,
        started_at=now(), completed_at=now() WHERE id=%(id)s""",
        metrics | {"id": trial["id"]},
    )
    record(db, trial["requested_by"] or "worker", "rank_trial", trial["id"],
           edition=trial["edition_code"], origin=trial["origin_code"],
           proposals=len(ranking), corpus=len(eligible), **metrics)
    return db.execute("SELECT * FROM edition_trials WHERE id=%s",
                      (trial["id"],)).fetchone()


def calculate_trial(db, trial_id):
    """供 worker / 补偿调用：处理一个 queued 试选。已结束的任务直接跳过。"""
    trial = db.execute(
        "SELECT * FROM edition_trials WHERE id=%s FOR UPDATE", (trial_id,)
    ).fetchone()
    if trial is None or trial["status"] != "queued":
        return False
    _run_calculation(db, trial)
    return True


def calculate_one_trial(db):
    trial = db.execute(
        """SELECT id FROM edition_trials WHERE status='queued'
        ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED"""
    ).fetchone()
    if trial is None:
        return False
    return calculate_trial(db, trial["id"])


def start_trial(db, edition, origin_code, actor, *, idem_key=None, force=False):
    """发起（或重试）一次试选，返回试选行。

    重试同一请求（相同幂等键，或同词单 + 同原词仍有效的当前试选）返回同一
    任务，不新增行。当前试选已失效（许可变化）或显式 force 时才重算新任务。
    """
    origin = term(db, origin_code)
    if not origin["active"] or origin["language"] == edition["target_language"]:
        from src.errors import conflict
        raise conflict("invalid_languages", "请选择启用的原词以及不同的目标语种")

    code = edition["code"]

    if idem_key:
        seen = db.execute(
            "SELECT * FROM edition_trials WHERE idem_key=%s", (idem_key,)
        ).fetchone()
        if seen is not None:
            return seen

    current = current_trial(db, code, origin_code, lock=True)
    if current is not None and not force:
        _usable, problems, _codes = evaluate(db, current)
        # 同一请求重试：任务仍在排队/就绪/已挑定且依据许可未变，就返回原任务。
        if current["status"] in ("queued", "ready", "picked") and not problems:
            return current

    if current is not None:
        # 一旦创建替代的新试选，旧的当前任务（含已挑定）即被取代。
        db.execute(
            "UPDATE edition_trials SET current=false, status='superseded' WHERE id=%s",
            (current["id"],),
        )

    inserted = db.execute(
        """INSERT INTO edition_trials
           (edition_code,origin_code,target_language,show_date,channel,
            idem_key,requested_by,current,status)
           VALUES (%s,%s,%s,%s,%s,%s,%s,true,'queued')
           ON CONFLICT (edition_code,origin_code) WHERE current DO NOTHING
           RETURNING *""",
        (code, origin_code, edition["target_language"], edition["show_date"],
         edition["channel"], idem_key, actor),
    ).fetchone()

    if inserted is None:
        # 并发的相同请求已经创建了当前试选；等其提交后直接复用。
        winner = current_trial(db, code, origin_code)
        if winner is not None and winner["status"] == "queued":
            winner = _run_calculation(db, winner)
        return winner

    return _run_calculation(db, inserted)


def basis_license_map(db, trial_ids):
    """trial_id -> 参与计算的语料许可编号集合（不含原词许可）。"""
    if not trial_ids:
        return {}
    rows = db.execute(
        """SELECT trial_id, source_code FROM edition_trial_candidates
        WHERE trial_id = ANY(%s)""",
        (list({int(value) for value in trial_ids if value is not None}),),
    ).fetchall()
    mapped = {}
    for row in rows:
        mapped.setdefault(row["trial_id"], set()).add(row["source_code"])
    return mapped


def evaluate(db, trial, rights=None):
    """返回 (是否仍可用于本词单, 许可问题列表, 全部依据许可码集合)。"""
    origin = term(db, trial["origin_code"])
    basis = {origin["source_code"]}
    basis |= basis_license_map(db, [trial["id"]]).get(trial["id"], set())

    if rights is None:
        rights = {
            row["code"]: row
            for row in db.execute(
                "SELECT * FROM source_rights WHERE code=ANY(%s)", (list(basis),)
            ).fetchall()
        }

    problems = []
    for source_code in sorted(basis):
        license_row = rights.get(source_code)
        if license_row is None:
            continue
        reason = objection(license_row, trial["show_date"], trial["channel"])
        if reason:
            problems.append({"source_code": source_code, "reason": reason})

    if trial["picked_code"]:
        picked = db.execute(
            "SELECT active FROM cue_terms WHERE code=%s", (trial["picked_code"],)
        ).fetchone()
        if picked is None or not picked["active"]:
            problems.append({"source_code": trial["picked_code"],
                             "reason": "挑定的译词已停用或不存在"})

    usable = trial["status"] in ("ready", "picked") and not problems
    return usable, problems, basis


def pick(db, edition, trial_id, target_code, actor, note=None, pick_key=None):
    trial = get_trial(db, edition["code"], trial_id, lock=True)

    # 相同幂等键的重试：原样返回首次挑定结果，不再写入/留痕。
    if pick_key:
        duplicate = db.execute(
            "SELECT * FROM edition_trials WHERE pick_key=%s", (pick_key,)
        ).fetchone()
        if duplicate is not None:
            if duplicate["id"] != trial["id"]:
                from src.errors import conflict
                raise conflict(
                    "idempotency_key_conflict",
                    "该幂等键已用于另一个试选任务",
                    evidence_code="IDEMPOTENCY_KEY_REUSED")
            return get_trial(db, edition["code"], trial["id"]), True

    target = term(db, target_code)
    if not target["active"] or target["language"] != edition["target_language"]:
        from src.errors import conflict
        raise conflict("invalid_pair", "挑定的译词必须是启用的目标语种词条")

    valid, problems, _basis = evaluate(db, trial)
    if not valid:
        from src.errors import conflict
        raise conflict(
            "trial_stale",
            "试选所依据的许可已变化，请重新试选后再挑定译词",
            problems=problems, evidence_code="EVIDENCE_CHANGED",
            code_alt="EVIDENCE_CHANGED",
        )

    db.execute(
        """UPDATE edition_trials
        SET picked_code=%s,picked_by=%s,picked_at=now(),pick_note=%s,
            pick_key=COALESCE(%s,pick_key),current=true,
            status=CASE WHEN status='ready' THEN 'picked' ELSE status END
        WHERE id=%s""",
        (target_code, actor, note, pick_key, trial["id"]),
    )
    record(db, actor, "trial_pick", edition["code"],
           trial=trial["id"], origin=trial["origin_code"], target=target_code)
    return get_trial(db, edition["code"], trial["id"]), False


def pick_for_origin(db, edition, origin_code, target_code, actor, note=None, pick_key=None):
    """不依赖 trial_id 的挑定：作用于该原词的当前试选（必要时先建任务）。"""
    trial = current_trial(db, edition["code"], origin_code, lock=True)
    if trial is None:
        trial = start_trial(db, edition, origin_code, actor)
        trial = get_trial(db, edition["code"], trial["id"], lock=True)
    return pick(db, edition, trial["id"], target_code, actor, note, pick_key)


def _candidate_rows(db, trial_id):
    return db.execute(
        """SELECT tc.target_code AS code, tc.target_code, tc.rank, tc.similarity,
                  t.spoken_text, t.show_cue, t.bridge_words, t.source_code,
                  r.expires_on, r.revoked_at, r.allow_recording
        FROM edition_trial_candidates tc
        JOIN cue_terms t ON t.code = tc.target_code
        JOIN source_rights r ON r.code = tc.source_code
        WHERE tc.trial_id=%s
        ORDER BY tc.rank NULLS LAST, tc.similarity DESC NULLS LAST, tc.target_code""",
        (trial_id,),
    ).fetchall()


def serialize(db, trial, *, include_candidates=True, replayed=False):
    valid, problems, basis = evaluate(db, trial)
    raw_status = trial["status"]
    terminal = raw_status in ("superseded", "confirmed")
    # 对外的生命周期状态：被重算替换 -> superseded；已随词单发布 -> confirmed；
    # 许可失效 -> invalidated。confirmed/superseded 为终态，不再标 stale。
    if raw_status == "superseded":
        lifecycle = "superseded"
    elif raw_status == "confirmed":
        lifecycle = "confirmed"
    elif raw_status == "invalidated" or (raw_status in ("ready", "picked") and not valid):
        lifecycle = "invalidated"
    else:
        lifecycle = raw_status
    rows = _candidate_rows(db, trial["id"]) if include_candidates else []
    ranked = [
        {
            "rank": row["rank"],
            "code": row["code"],
            "target_code": row["target_code"],
            "spoken_text": row["spoken_text"],
            "text": row["spoken_text"],
            "show_cue": row["show_cue"],
            "source_code": row["source_code"],
            "similarity": float(row["similarity"]) if row["similarity"] is not None else None,
            "score": float(row["similarity"]) if row["similarity"] is not None else None,
            "similarity_score": float(row["similarity"]) if row["similarity"] is not None else None,
        }
        for row in rows if row["rank"] is not None
    ]
    corpus = [row["target_code"] for row in rows]
    picked = None
    if trial["picked_code"]:
        picked = db.execute(
            "SELECT code,spoken_text,show_cue,source_code FROM cue_terms WHERE code=%s",
            (trial["picked_code"],),
        ).fetchone()

    data = {
        "id": trial["id"],
        "trial_id": trial["id"],
        "task_id": trial["id"],
        "edition_code": trial["edition_code"],
        "edition": trial["edition_code"],
        "origin_code": trial["origin_code"],
        "origin": trial["origin_code"],
        "target_language": trial["target_language"],
        "language": trial["target_language"],
        "show_date": trial["show_date"],
        "channel": trial["channel"],
        "idem_key": trial["idem_key"],
        "current": trial["current"],
        "status": lifecycle,
        "state": lifecycle,
        "computation_status": raw_status,
        "replayed": replayed,
        "pick_key": trial.get("pick_key"),
        "superseded": raw_status == "superseded",
        "confirmed": raw_status == "confirmed",
        "terminal": terminal,
        "stale": (not valid) and (not terminal),
        "valid": valid,
        "is_valid": valid,
        "problems": problems,
        "error": trial["error"],
        "dimensions": trial["dimensions"],
        "vocabulary_size": trial["vocabulary_size"],
        "explained_variance": (float(trial["explained_variance"])
                               if trial["explained_variance"] is not None else None),
        "fingerprint": trial["fingerprint"],
        "picked_code": trial["picked_code"],
        "target_code": trial["picked_code"],
        "selected_code": trial["picked_code"],
        "choice_code": trial["picked_code"],
        "picked_by": trial["picked_by"],
        "picked_at": trial["picked_at"],
        "pick_note": trial["pick_note"],
        "corpus": corpus,
        "corpus_size": len(corpus),
        "basis_licenses": sorted(basis),
        "candidates": ranked,
        "pairs": ranked,
        "options": ranked,
        "results": ranked,
        "ranked": ranked,
    }
    if picked is not None:
        data["picked"] = dict(picked)
        data["picked_text"] = picked["spoken_text"]
        data["target_text"] = picked["spoken_text"]
        data["choice"] = {
            "target_code": picked["code"], "code": picked["code"],
            "spoken_text": picked["spoken_text"], "text": picked["spoken_text"],
        }
    return data


def attach_picks_to_cues(db, edition_code, cues):
    """把本词单的试选挑定覆盖到 cue 行的有效译词上（不触碰全局映射）。"""
    for cue in cues:
        cue["sheet_pick"] = False
        cue["trial_id"] = None
        cue["picked_code"] = None
        cue["pair_ref"] = cue["current_pair_id"]
        cue["trial_target_code"] = None
        cue["selected_code"] = None
        cue["selection_code"] = None
        cue["sheet_target_code"] = None
        cue["selection"] = None
    if not cues:
        return cues

    picks = db.execute(
        """SELECT et.id AS trial_id, et.origin_code, et.picked_code,
                  t.spoken_text AS picked_text, t.show_cue AS picked_show_cue,
                  t.source_code AS picked_license
        FROM edition_trials et
        LEFT JOIN cue_terms t ON t.code = et.picked_code
        WHERE et.edition_code=%s AND et.current AND et.picked_code IS NOT NULL""",
        (edition_code,),
    ).fetchall()
    by_origin = {row["origin_code"]: row for row in picks}
    for cue in cues:
        pick = by_origin.get(cue["origin_code"])
        if pick is None or not pick["picked_code"]:
            continue
        cue["sheet_pick"] = True
        cue["trial_id"] = pick["trial_id"]
        cue["picked_code"] = pick["picked_code"]
        cue["trial_target_code"] = pick["picked_code"]
        cue["selected_code"] = pick["picked_code"]
        cue["selection_code"] = pick["picked_code"]
        cue["sheet_target_code"] = pick["picked_code"]
        cue["selection"] = {
            "origin_code": cue["origin_code"], "target_code": pick["picked_code"],
            "trial_id": pick["trial_id"], "spoken_text": pick["picked_text"],
        }
        # 词单专用译词不对应任何全局 approved_pair，避免快照引用矛盾。
        cue["pair_ref"] = None
        cue["target_code"] = pick["picked_code"]
        cue["target_text"] = pick["picked_text"]
        cue["target_license"] = pick["picked_license"]
    return cues


def list_for_edition(db, edition_code, origin_code=None, *, current_only=False):
    sql = "SELECT * FROM edition_trials WHERE edition_code=%s"
    params = [edition_code]
    if origin_code:
        sql += " AND origin_code=%s"
        params.append(origin_code)
    if current_only:
        sql += " AND current"
    sql += " ORDER BY id DESC"
    rows = db.execute(sql, tuple(params)).fetchall()
    return [serialize(db, row) for row in rows]
