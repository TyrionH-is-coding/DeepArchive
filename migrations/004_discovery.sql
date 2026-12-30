-- 阅读器、核价、按册的原件检索与版本证据均独立于计数证据和原件。
CREATE TABLE discovery_batch (
 id TEXT PRIMARY KEY, term TEXT NOT NULL, source_id TEXT NOT NULL REFERENCES source,
 mode TEXT NOT NULL CHECK(mode IN ('seed','focus','all','probe')),
 snapshot_id TEXT NOT NULL REFERENCES snapshot, sha TEXT NOT NULL,
 checked TEXT NOT NULL, summary TEXT NOT NULL CHECK(json_valid(summary)),
 UNIQUE(term,source_id,mode,sha)
);
CREATE TABLE reader_card (
 id TEXT PRIMARY KEY, term TEXT NOT NULL, source_id TEXT NOT NULL REFERENCES source,
 entry_key TEXT NOT NULL, platform_id TEXT, candidate_id TEXT NOT NULL REFERENCES candidate,
 source_ref TEXT NOT NULL, reader_url TEXT, title TEXT NOT NULL, publisher TEXT,
 stage TEXT, subject TEXT, volume TEXT, system TEXT, fields TEXT NOT NULL CHECK(json_valid(fields)),
 viewer_available INTEGER CHECK(viewer_available IN (0,1)),
 pdf_available INTEGER CHECK(pdf_available IN (0,1)), pdf_candidate TEXT REFERENCES candidate,
 affects_denominator INTEGER NOT NULL DEFAULT 0 CHECK(affects_denominator=0),
 UNIQUE(term,source_id,entry_key)
);
CREATE INDEX reader_lookup ON reader_card(term,publisher,subject);
CREATE TABLE reader_evidence (
 batch_id TEXT REFERENCES discovery_batch, line INTEGER NOT NULL, position INTEGER NOT NULL,
 card_id TEXT NOT NULL REFERENCES reader_card, observed TEXT NOT NULL CHECK(json_valid(observed)),
 PRIMARY KEY(batch_id,line,position)
) WITHOUT ROWID;
CREATE INDEX reader_obs ON reader_evidence(card_id,batch_id);
CREATE TABLE reader_target (
 card_id TEXT NOT NULL REFERENCES reader_card, target_id TEXT NOT NULL REFERENCES target,
 basis TEXT NOT NULL, PRIMARY KEY(card_id,target_id)
) WITHOUT ROWID;
CREATE INDEX reader_by_target ON reader_target(target_id);
CREATE TABLE reader_search (
 card_id TEXT PRIMARY KEY REFERENCES reader_card, state TEXT NOT NULL DEFAULT 'queued',
 checked TEXT, next_check TEXT, evidence TEXT CHECK(json_valid(evidence)), reason TEXT
);
CREATE TABLE search_record (
 id TEXT PRIMARY KEY, term TEXT NOT NULL, subject_type TEXT NOT NULL,
 ref TEXT NOT NULL, checked TEXT NOT NULL, query TEXT NOT NULL,
 scope TEXT NOT NULL, result TEXT NOT NULL, evidence TEXT NOT NULL CHECK(json_valid(evidence)),
 reason TEXT, next_check TEXT
);
CREATE INDEX search_by_ref ON search_record(term,subject_type,ref,checked);
CREATE TABLE tariff (
 id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL REFERENCES snapshot, region TEXT NOT NULL,
 term TEXT NOT NULL, sheet TEXT NOT NULL, page INTEGER, serial TEXT, locator TEXT NOT NULL,
 title TEXT, publisher TEXT, volume TEXT, grade TEXT, price TEXT, isbn TEXT,
 cells TEXT NOT NULL CHECK(json_valid(cells)), state TEXT NOT NULL,
 UNIQUE(snapshot_id,locator)
);
CREATE INDEX tariff_ref ON tariff(snapshot_id,page,serial);
CREATE TABLE tariff_link (
 card_id TEXT REFERENCES reader_card, tariff_id TEXT REFERENCES tariff, reviewed TEXT,
 verdict TEXT NOT NULL, basis TEXT NOT NULL, corrected TEXT CHECK(json_valid(corrected)),
 PRIMARY KEY(card_id,tariff_id)
) WITHOUT ROWID;
CREATE TABLE usage_proof (
 id TEXT PRIMARY KEY, region TEXT NOT NULL, term TEXT NOT NULL, stage TEXT NOT NULL,
 subject TEXT NOT NULL, publisher TEXT NOT NULL, layer TEXT NOT NULL, locator TEXT NOT NULL,
 snapshot_id TEXT NOT NULL REFERENCES snapshot, basis TEXT NOT NULL
);
CREATE TABLE tariff_survey (
 term TEXT NOT NULL, region TEXT NOT NULL, query TEXT, checked TEXT, status TEXT NOT NULL,
 evidence TEXT NOT NULL CHECK(json_valid(evidence)), next_check TEXT, PRIMARY KEY(term,region)
) WITHOUT ROWID;
CREATE TABLE asset_audit (
 hash TEXT NOT NULL REFERENCES asset, checked TEXT NOT NULL, ok INTEGER NOT NULL CHECK(ok IN (0,1)),
 evidence TEXT NOT NULL CHECK(json_valid(evidence)), PRIMARY KEY(hash,checked)
) WITHOUT ROWID;
CREATE TABLE edition_note (
 id TEXT PRIMARY KEY, hash TEXT REFERENCES asset, target_id TEXT REFERENCES target,
 checked TEXT NOT NULL, operator TEXT NOT NULL, evidence TEXT NOT NULL CHECK(json_valid(evidence))
);
