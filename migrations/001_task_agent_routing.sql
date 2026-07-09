-- Migration 001: axel_task tábla bővítése multi-agent routing támogatással
-- Futtasd: psql -h zagyva.local -U axel -d axel_tradeanalyzer -f 001_task_agent_routing.sql

ALTER TABLE axel_task
    ADD COLUMN IF NOT EXISTS assigned_agent VARCHAR(50),
    ADD COLUMN IF NOT EXISTS created_by VARCHAR(50) DEFAULT 'axel';

-- Index a gyors pollozáshoz: agent name + status + scheduled_for
CREATE INDEX IF NOT EXISTS idx_axel_task_agent_poll
    ON axel_task (assigned_agent, status, scheduled_for)
    WHERE status = 'PENDING';

-- Meglévő task-ok: axel hozta létre, nincs hozzárendelve (bárki veheti fel)
UPDATE axel_task SET created_by = 'axel' WHERE created_by IS NULL;
