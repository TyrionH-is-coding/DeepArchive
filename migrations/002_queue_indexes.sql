-- Keep sustained multi-term scans indexed as the archive grows.
CREATE INDEX attempts_by_url ON discovery_attempt(url,checked DESC);
CREATE INDEX jobs_by_ref ON job(ref,kind,term);
CREATE INDEX jobs_by_queue ON job(state,kind,priority,created);
CREATE INDEX targets_by_row ON target_evidence(row_id,target_id);
CREATE INDEX events_by_kind ON change_event(kind,at);
CREATE INDEX publisher_editions ON edition(publisher);
CREATE INDEX open_reviews_by_candidate ON review(candidate_id,state);
CREATE INDEX snapshots_by_content ON snapshot(hash,source_id);
