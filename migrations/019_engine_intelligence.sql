-- Playbook Intelligence Upgrade v2 (D-054, docs/prd-amendment-playbooks-v2.md).
-- Opportunities carry their intelligence mapping; mapping is not execution. Rows stored before this migration keep
-- empty mappings and are still valid.
ALTER TABLE engine_opportunities
    ADD COLUMN outcomes      jsonb NOT NULL DEFAULT '[]',   -- 1-3 commercial outcomes (amendment §4); `category` kept for history
    ADD COLUMN discovery     jsonb NOT NULL DEFAULT '[]',   -- [{playbook: PB-01|PB-02|PB-03, claims: [claim ids], reason}]
    ADD COLUMN mappings      jsonb NOT NULL DEFAULT '[]',   -- [{module: DP-xx|EM-xx|UM-xx, kind, basis: evidence|industry_prior, claims, reason}]
    ADD COLUMN intervention  jsonb;                          -- {type, note, status: 'proposed'}: a value-first intervention

-- New runnable modules PB-08 to PB-11 (EM-02, EM-03, EM-04, UM-01). PB-01 to PB-07 keep their IDs and history.
ALTER TABLE engine_opportunities DROP CONSTRAINT engine_opportunities_recommended_playbook_check,
    ADD CONSTRAINT engine_opportunities_recommended_playbook_check CHECK (recommended_playbook ~ '^PB-(0[1-9]|1[01])$');
ALTER TABLE engine_playbook_runs DROP CONSTRAINT engine_playbook_runs_playbook_id_check,
    ADD CONSTRAINT engine_playbook_runs_playbook_id_check CHECK (playbook_id ~ '^PB-(0[1-9]|1[01])$');

-- Four new gap kinds, routed to PB-08 to PB-11.
ALTER TABLE engine_intelligence_gaps DROP CONSTRAINT engine_intelligence_gaps_kind_check,
    ADD CONSTRAINT engine_intelligence_gaps_kind_check CHECK (kind IN ('problem_awareness','recent_change','deadline',
        'root_cause','proof_of_capability','revenue_impact','economic_justification','current_process','company_evidence',
        'existing_solutions','feasibility','buyer_role','economic_bottleneck','existing_expenditure',
        'underutilized_resources','purchasing_window'));
