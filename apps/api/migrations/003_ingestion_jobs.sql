-- Durable ingestion job queue in Postgres: supports restart recovery, leases, retries, and progress.
CREATE TABLE ingestion_jobs (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  document_id       uuid NOT NULL UNIQUE REFERENCES documents(id) ON DELETE CASCADE,
  status            text NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'running', 'completed', 'failed')),
  stage             text NOT NULL DEFAULT 'queued'
                    CHECK (stage IN ('queued', 'parsing', 'embedding', 'indexing', 'ready', 'failed')),
  progress_done     int NOT NULL DEFAULT 0,
  progress_total    int NOT NULL DEFAULT 0,
  attempt           int NOT NULL DEFAULT 0,
  max_attempts      int NOT NULL DEFAULT 3,
  next_run_at       timestamptz NOT NULL DEFAULT now(),
  locked_by         text,
  lease_expires_at  timestamptz,
  last_error        text,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX ingestion_jobs_claimable
  ON ingestion_jobs (next_run_at, created_at)
  WHERE status IN ('pending', 'running');

INSERT INTO ingestion_jobs (document_id, status, stage)
SELECT id, 'pending', 'queued'
FROM documents
WHERE status IN ('queued', 'parsing', 'embedding')
ON CONFLICT (document_id) DO NOTHING;
