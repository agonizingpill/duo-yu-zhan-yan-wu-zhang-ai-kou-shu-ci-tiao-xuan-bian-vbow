from src.audit import recent_for, record
from src.errors import conflict, missing
from src.services import trials
from src.services.catalogue import term
from src.services.rights import hold_licenses, objection

EDITION_INDEX = """
SELECT e.*, (SELECT count(*) FROM glossary_cues c WHERE c.edition_code=e.code) AS cue_count
FROM glossary_editions e
"""
EDITION_CUES = """
SELECT c.*, o.spoken_text AS origin_text, o.show_cue, o.source_code AS origin_license,
    p.id AS current_pair_id, t.code AS target_code, t.spoken_text AS target_text,
    t.source_code AS target_license
FROM glossary_cues c JOIN cue_terms o ON o.code=c.origin_code
LEFT JOIN approved_pairs p ON (c.pair_id IS NOT NULL AND c.pair_id=p.id)
    OR (c.pair_id IS NULL AND p.origin_code=c.origin_code AND p.target_language=%s AND p.status='active')
LEFT JOIN cue_terms t ON t.code=p.target_code
WHERE c.edition_code=%s ORDER BY c.position
"""


def get_edition(db, code, *, lock=False):
    row = db.execute(
        EDITION_INDEX + " WHERE e.code=%s" + (" FOR UPDATE OF e" if lock else ""),
        (code,),
    ).fetchone()
    if row is None:
        raise missing("词单", code)
    return row


def create(db, form, actor):
    db.execute(
        """INSERT INTO glossary_editions (code,show_title,show_date,target_language,channel)
        VALUES (%(code)s,%(show_title)s,%(show_date)s,%(target_language)s,%(channel)s)""",
        form.model_dump(),
    )
    record(db, actor, "open_edition", form.code, channel=form.channel)
    return get_edition(db, form.code)


def require_draft(edition):
    if edition["status"] != "draft":
        raise conflict("edition_frozen", "已发布词单已冻结，请另建版本")


def arrange(db, code, form, actor):
    edition = get_edition(db, code, lock=True)
    require_draft(edition)
    for origin_code in form.origin_codes:
        origin = term(db, origin_code)
        if not origin["active"] or origin["language"] == edition["target_language"]:
            raise conflict("invalid_origin", f"{origin_code} 不可作为此词单的原词")
    db.execute("DELETE FROM glossary_cues WHERE edition_code=%s", (code,))
    with db.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO glossary_cues (edition_code,position,origin_code) VALUES (%s,%s,%s)",
            ((code, position, item) for position, item in enumerate(form.origin_codes, 1)),
        )
    record(db, actor, "arrange_cues", code, origins=form.origin_codes)
    return detail(db, code)


def alternatives(db, edition, cue, origin_license):
    if objection(origin_license, edition["show_date"], edition["channel"]):
        return []
    options = db.execute(
        """SELECT DISTINCT ON (t.code) t.code,t.spoken_text,p.similarity,p.scan_id,r.expires_on,r.revoked_at,r.allow_recording
        FROM candidate_scans s JOIN proposed_pairs p ON p.scan_id=s.id
        JOIN cue_terms t ON t.code=p.target_code JOIN source_rights r ON r.code=t.source_code
        WHERE s.origin_code=%s AND s.target_language=%s AND s.status='ready' AND t.active
          AND (%s::text IS NULL OR t.code<>%s)
        ORDER BY t.code,s.id DESC""",
        (cue["origin_code"], edition["target_language"], cue["target_code"], cue["target_code"]),
    ).fetchall()
    return [
        {"code": row["code"], "spoken_text": row["spoken_text"], "similarity": row["similarity"],
         "scan_id": row["scan_id"]}
        for row in sorted(options, key=lambda row: -row["similarity"])
        if not objection(row, edition["show_date"], edition["channel"])
    ][:3]


def inspect_cues(db, edition, cues):
    trial_ids = [cue["trial_id"] for cue in cues if cue.get("trial_id")]
    basis_map = trials.basis_license_map(db, trial_ids)
    basis_codes = sorted({code for codes in basis_map.values() for code in codes})
    codes = [cue[key] for cue in cues for key in ("origin_license", "target_license") if cue[key]]
    # 把试选计算语料的全部许可一并 FOR SHARE 锁定：撤销若先提交，这里会读到
    # 撤销结果并拦下发布，哪怕该许可对应的词只参与过相似度计算。
    rights = hold_licenses(db, codes + basis_codes)
    blocked = []
    for cue in cues:
        problems = []
        if cue["current_pair_id"] is None and not cue.get("sheet_pick"):
            problems.append("缺少已审核目标语映射，或在下方发起试选并挑定仅本词单使用的译词")
        for key in ("origin_license", "target_license"):
            if cue[key] is None:
                continue
            if reason := objection(rights[cue[key]], edition["show_date"], edition["channel"]):
                problems.append(f"{cue[key]} · {reason}")
        trial_stale = False
        fixed = {cue.get("origin_license"), cue.get("target_license")}
        for source_code in sorted(basis_map.get(cue.get("trial_id"), set())):
            if source_code in fixed:
                continue  # 原词/被挑译词的许可已在上面报告
            license_row = rights.get(source_code)
            if license_row is None:
                continue
            if reason := objection(license_row, edition["show_date"], edition["channel"]):
                trial_stale = True
                problems.append(
                    f"{source_code} · 参与试选计算的语料许可已变化（{reason}）；请重新试选并改挑译词")
        if problems:
            blocked.append({"origin_code": cue["origin_code"], "target_code": cue["target_code"],
                            "reasons": problems, "trial_id": cue.get("trial_id"),
                            "trial_stale": trial_stale,
                            "alternatives": alternatives(db, edition, cue, rights[cue["origin_license"]])})
    return blocked


def detail(db, code):
    edition = get_edition(db, code)
    cues = db.execute(EDITION_CUES, (edition["target_language"], code)).fetchall()
    trials.attach_picks_to_cues(db, code, cues)
    if edition["status"] == "published":
        for cue in cues:
            cue["origin_text"] = cue["origin_snapshot"]
            cue["target_text"] = cue["target_snapshot"]
    current_trials = trials.list_for_edition(db, code, current_only=True)
    return edition | {
        "cues": cues,
        "blocked": inspect_cues(db, edition, cues) if edition["status"] == "draft" else [],
        "trials": current_trials,
        "trial_selections": current_trials,
        "history": recent_for(db, code),
    }


def publish(db, code, actor):
    edition = get_edition(db, code, lock=True)
    require_draft(edition)
    db.execute(
        """SELECT t.code FROM cue_terms t JOIN glossary_cues c ON c.origin_code=t.code
        WHERE c.edition_code=%s ORDER BY t.code FOR SHARE OF t""", (code,)
    ).fetchall()
    rows = db.execute(EDITION_CUES, (edition["target_language"], code)).fetchall()
    if not rows:
        raise conflict("empty_edition", "请安排至少一个要口述的词条")
    trials.attach_picks_to_cues(db, code, rows)
    if blocked := inspect_cues(db, edition, rows):
        stale_trials = [item["trial_id"] for item in blocked if item.get("trial_stale")]
        raise conflict(
            "glossary_blocked", "词单有待补审或失效许可", blocked=blocked,
            trial_stale=bool(stale_trials), stale_trials=stale_trials)
    with db.cursor() as cursor:
        cursor.executemany(
            """UPDATE glossary_cues SET pair_id=%s,origin_snapshot=%s,target_snapshot=%s,license_snapshot=%s
            WHERE edition_code=%s AND position=%s""",
            ((row["pair_ref"], row["origin_text"], row["target_text"],
              row["origin_license"] + " / " + row["target_license"], code, row["position"])
             for row in rows),
        )
    db.execute(
        """UPDATE glossary_editions SET status='published',published_by=%s,published_at=now()
        WHERE code=%s""", (actor, code)
    )
    used_trials = [row["trial_id"] for row in rows if row.get("trial_id") is not None]
    if used_trials:
        db.execute("UPDATE edition_trials SET status='confirmed' WHERE id = ANY(%s)",
                   (used_trials,))
    record(db, actor, "publish_edition", code, count=len(rows))
    return detail(db, code)
