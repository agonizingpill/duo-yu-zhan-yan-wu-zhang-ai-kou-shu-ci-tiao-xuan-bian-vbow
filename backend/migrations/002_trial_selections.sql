-- 词单范围内的“试选”任务：按演出日与用途预筛许可后语料再计算相似度，
-- 审核员的挑定只作用于本词单，不写入全局生效映射。
CREATE TABLE IF NOT EXISTS edition_trials (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    edition_code text NOT NULL REFERENCES glossary_editions(code) ON DELETE CASCADE,
    origin_code text NOT NULL REFERENCES cue_terms(code),
    target_language text NOT NULL CHECK (target_language IN ('zh','en','ja')),
    show_date date NOT NULL,
    channel text NOT NULL CHECK (channel IN ('headset','recording')),
    idem_key text UNIQUE,
    pick_key text UNIQUE,
    current boolean NOT NULL DEFAULT true,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','ready','failed','picked','confirmed','superseded','invalidated')),
    dimensions integer,
    vocabulary_size integer,
    explained_variance numeric(9,6),
    fingerprint text,
    error text,
    picked_code text REFERENCES cue_terms(code),
    picked_by text,
    picked_at timestamptz,
    pick_note text,
    requested_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    completed_at timestamptz
);
-- 每份词单的每个原词至多有一个“当前试选”；旧试选在失效重算后置为非当前。
CREATE UNIQUE INDEX IF NOT EXISTS one_current_trial
    ON edition_trials(edition_code, origin_code) WHERE current;
CREATE INDEX IF NOT EXISTS edition_trials_edition_idx
    ON edition_trials(edition_code, id DESC);

-- 参与过该试选相似度计算的全部目标语料（许可预筛后的剩余语料）。
-- rank/similarity 仅给前五名，其余语料行也保留，作为发布时的许可复核依据。
CREATE TABLE IF NOT EXISTS edition_trial_candidates (
    trial_id bigint NOT NULL REFERENCES edition_trials(id) ON DELETE CASCADE,
    target_code text NOT NULL REFERENCES cue_terms(code),
    source_code text NOT NULL REFERENCES source_rights(code),
    rank smallint CHECK (rank IS NULL OR rank BETWEEN 1 AND 5),
    similarity numeric(9,6),
    PRIMARY KEY (trial_id, target_code)
);
CREATE INDEX IF NOT EXISTS edition_trial_candidates_source_idx
    ON edition_trial_candidates(trial_id, source_code);
