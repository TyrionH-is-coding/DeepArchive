-- 原件仍归入同一内容库。最新书目独立编目，切换时保留上一次索引和全部证据。
CREATE TABLE priority_build (
 id TEXT PRIMARY KEY, term TEXT NOT NULL, built TEXT NOT NULL, stats TEXT NOT NULL CHECK(json_valid(stats))
);
CREATE TABLE priority_item (
 build TEXT NOT NULL REFERENCES priority_build,
 hash TEXT NOT NULL REFERENCES asset,
 tier TEXT NOT NULL CHECK(tier IN ('P0','P1','P2','P3')),
 state TEXT NOT NULL CHECK(state IN ('current','review','older','held','secondary','removed')),
 book_key TEXT NOT NULL, subject TEXT NOT NULL, title TEXT NOT NULL,
 detail TEXT NOT NULL CHECK(json_valid(detail)),
 PRIMARY KEY(build,hash),
 CHECK((tier='P0')=(state='current'))
) WITHOUT ROWID;
CREATE INDEX priority_by_book ON priority_item(build,book_key,tier);
CREATE TABLE priority_goal (
 build TEXT NOT NULL REFERENCES priority_build,
 card_id TEXT NOT NULL REFERENCES reader_card, book_key TEXT NOT NULL,
 state TEXT NOT NULL, detail TEXT NOT NULL CHECK(json_valid(detail)),
 PRIMARY KEY(build,card_id)
) WITHOUT ROWID;
CREATE TABLE priority_proof (
 id TEXT PRIMARY KEY, hash TEXT NOT NULL REFERENCES asset, recorded TEXT NOT NULL,
 operator TEXT NOT NULL, detail TEXT NOT NULL CHECK(json_valid(detail))
);
CREATE INDEX priority_proof_by_asset ON priority_proof(hash,recorded);
CREATE TABLE priority_region (
 id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL REFERENCES snapshot, region TEXT NOT NULL,
 term TEXT NOT NULL, layer TEXT NOT NULL, locator TEXT NOT NULL, stage TEXT NOT NULL,
 subject TEXT NOT NULL, publisher TEXT NOT NULL, detail TEXT NOT NULL CHECK(json_valid(detail)),
 UNIQUE(snapshot_id,locator)
);
CREATE TABLE priority_retired (
 hash TEXT PRIMARY KEY REFERENCES asset, replacement TEXT NOT NULL REFERENCES asset,
 build TEXT NOT NULL REFERENCES priority_build, region TEXT NOT NULL, reason TEXT NOT NULL,
 at TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('planned','removed','blocked')),
 detail TEXT NOT NULL CHECK(json_valid(detail)), CHECK(hash<>replacement)
);
CREATE VIEW priority_active AS SELECT * FROM priority_item
 WHERE build=(SELECT value FROM meta WHERE key='priority.build')
 AND NOT EXISTS (SELECT 1 FROM priority_retired r WHERE r.hash=priority_item.hash AND r.state='removed');
CREATE VIEW priority_books AS SELECT * FROM priority_active WHERE tier='P0'
 AND EXISTS(SELECT 1 FROM asset a WHERE a.hash=priority_active.hash AND technical='passed' AND blocking=0);
