-- Postings DB: single source of truth. Idempotent; runs on every service start,
-- so new columns are added with ADD COLUMN IF NOT EXISTS and checks are re-created.
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS postings (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source          text NOT NULL,                -- workday, greenhouse, lever, ashby, simplify, hackernews
    company         text NOT NULL,                -- normalized; used for the applied filter
    company_display text NOT NULL,
    title           text NOT NULL,
    location        text,
    url             text NOT NULL UNIQUE,         -- normalized; dedupe key
    full_text       text,
    fit_score       numeric,
    first_seen_at   timestamptz NOT NULL DEFAULT now(),
    status          text NOT NULL DEFAULT 'new'
);
ALTER TABLE postings ADD COLUMN IF NOT EXISTS dedupe_key text;           -- company|title, cross-source dedupe
ALTER TABLE postings ADD COLUMN IF NOT EXISTS fit_reasons text;          -- from the resume service
ALTER TABLE postings ADD COLUMN IF NOT EXISTS scored_at timestamptz;
ALTER TABLE postings ADD COLUMN IF NOT EXISTS fulltext_attempts integer NOT NULL DEFAULT 0;
ALTER TABLE postings ADD COLUMN IF NOT EXISTS tailor_requested_at timestamptz;
ALTER TABLE postings ADD COLUMN IF NOT EXISTS resume_path text;          -- tailored resume
ALTER TABLE postings ADD COLUMN IF NOT EXISTS tailor_summary text;       -- what changed and why
ALTER TABLE postings ADD COLUMN IF NOT EXISTS tailor_error text;

ALTER TABLE postings DROP CONSTRAINT IF EXISTS postings_fit_score_check;
ALTER TABLE postings ADD CONSTRAINT postings_fit_score_check CHECK (fit_score BETWEEN 0 AND 100);
ALTER TABLE postings DROP CONSTRAINT IF EXISTS postings_status_check;
ALTER TABLE postings ADD CONSTRAINT postings_status_check CHECK (status IN (
    'new',             -- just crawled
    'skipped_applied', -- company already in applications
    'filtered_out',    -- failed keyword pre-filter
    'pending_score',   -- passed pre-filter; waiting for full text and a fit score
    'screened',        -- scored below the match threshold
    'tailoring',       -- match; tailoring requested from the resume service
    'tailored',        -- tailored resume ready (resume_path)
    'tailor_failed'));  -- resume service reported failure (tailor_error)

CREATE INDEX IF NOT EXISTS postings_status_idx  ON postings (status);
CREATE INDEX IF NOT EXISTS postings_company_idx ON postings (company);
CREATE INDEX IF NOT EXISTS postings_seen_idx    ON postings (first_seen_at DESC);
CREATE INDEX IF NOT EXISTS postings_dedupe_idx  ON postings (dedupe_key);

CREATE TABLE IF NOT EXISTS applications (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    posting_id         uuid NOT NULL UNIQUE REFERENCES postings(id),
    company            text NOT NULL,             -- normalized; Screening skips matches
    resume_path        text,
    status             text NOT NULL DEFAULT 'in_progress' CHECK (status IN (
                         'in_progress', 'captcha_wait', 'submitted', 'needs_manual', 'failed')),
    captcha_started_at timestamptz,
    submitted_at       timestamptz,
    outcome            text CHECK (outcome IN ('no_response', 'rejected', 'interview', 'offer')),
    notes              text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS applications_company_idx ON applications (company);

-- One row per board per crawl; drives "alert on zero results, don't fail silently".
CREATE TABLE IF NOT EXISTS source_runs (
    id        bigserial PRIMARY KEY,
    source    text NOT NULL,
    board     text NOT NULL,
    ran_at    timestamptz NOT NULL DEFAULT now(),
    fetched   integer NOT NULL,
    inserted  integer NOT NULL,
    error     text
);
CREATE INDEX IF NOT EXISTS source_runs_board_idx ON source_runs (source, board, ran_at DESC);

-- Calls to the resume service's /score, for the daily cap.
CREATE TABLE IF NOT EXISTS score_calls (
    id        bigserial PRIMARY KEY,
    called_at timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------------------------
-- Resume service (jobpipeline/resume). Its own tables; the pipeline only talks to it over HTTP.

-- One row per /tailor request. job_id is Screening's posting id: the idempotency key.
CREATE TABLE IF NOT EXISTS tailor_jobs (
    job_id       text PRIMARY KEY,
    job          jsonb NOT NULL,                  -- the Job object as received
    status       text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
    attempts     integer NOT NULL DEFAULT 0,      -- unexpected errors only; usage-limit waits don't count
    not_before   timestamptz NOT NULL DEFAULT now(),
    resume_path  text,
    summary      text,
    error        text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS tailor_jobs_queue_idx ON tailor_jobs (status, not_before);

-- Every model call, for the daily spend cap and for knowing what this costs.
CREATE TABLE IF NOT EXISTS llm_calls (
    id             bigserial PRIMARY KEY,
    called_at      timestamptz NOT NULL DEFAULT now(),
    purpose        text NOT NULL,                 -- score | tailor | repair
    model          text NOT NULL,
    input_tokens   integer NOT NULL,
    output_tokens  integer NOT NULL,
    usd            numeric NOT NULL
);
CREATE INDEX IF NOT EXISTS llm_calls_time_idx ON llm_calls (called_at DESC);
