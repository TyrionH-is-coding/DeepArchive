-- 逐册正文对照只写入组号、页码、计数和来源，不把教材正文写进索引。
CREATE TABLE priority_collation (
 id TEXT PRIMARY KEY,
 hash TEXT NOT NULL REFERENCES asset,
 snapshot_id TEXT NOT NULL REFERENCES snapshot,
 checked TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('earlier','later','unknown','mixed')),
 detail TEXT NOT NULL CHECK(json_valid(detail))
);
CREATE INDEX priority_collation_hash ON priority_collation(hash,checked);
