CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE source (
 id TEXT PRIMARY KEY, agency TEXT NOT NULL, level TEXT, region TEXT, term TEXT,
 url TEXT, access TEXT, adapter TEXT, policy TEXT, status TEXT DEFAULT 'new',
 checked TEXT, success TEXT, error TEXT, next_check TEXT
);
CREATE TABLE snapshot (
 id TEXT PRIMARY KEY, source_id TEXT REFERENCES source, url TEXT, final_url TEXT,
 title TEXT, doc_no TEXT, published TEXT, accessed TEXT NOT NULL, hash TEXT, path TEXT,
 etag TEXT, modified TEXT, parser TEXT, previous TEXT REFERENCES snapshot, info TEXT
);
CREATE INDEX snap_lookup ON snapshot(source_id,url,accessed);
CREATE TABLE catalog (
 id TEXT PRIMARY KEY, term TEXT, kind TEXT, scope TEXT, snapshot_id TEXT REFERENCES snapshot,
 state TEXT, expected INTEGER, parsed INTEGER, excluded INTEGER, pending INTEGER, issue TEXT
);
CREATE TABLE catalog_row (
 id TEXT PRIMARY KEY, catalog_id TEXT REFERENCES catalog, page INTEGER, sheet TEXT, locator TEXT,
 cells TEXT, normal TEXT, state TEXT, reason TEXT, UNIQUE(catalog_id, locator)
);
CREATE TABLE edition (
 id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, title TEXT NOT NULL, stage TEXT, system TEXT,
 grade TEXT, subject TEXT, volume TEXT, module TEXT, series TEXT, publisher TEXT, author TEXT,
 standard_year TEXT, revision_year TEXT, edition TEXT, printing TEXT, printed_term TEXT,
 isbn TEXT, variant TEXT, language TEXT, course TEXT, medium TEXT, extra TEXT
);
CREATE INDEX by_isbn ON edition(isbn);
CREATE TABLE target (
 id TEXT PRIMARY KEY, edition_id TEXT REFERENCES edition, kind TEXT, scope TEXT, total INTEGER NOT NULL DEFAULT 1 CHECK(total>=1),
 pending TEXT, companion TEXT DEFAULT 'unknown', created TEXT, UNIQUE(edition_id,kind,scope)
);
CREATE TABLE target_evidence (
 target_id TEXT REFERENCES target, row_id TEXT REFERENCES catalog_row, term TEXT,
 region TEXT, layer TEXT, counted INTEGER DEFAULT 0, code TEXT, approval TEXT, basis TEXT,
 PRIMARY KEY(target_id,row_id)
);
CREATE INDEX by_term ON target_evidence(term,region,counted);
CREATE TABLE relation (
 id TEXT PRIMARY KEY, src TEXT REFERENCES target, dst TEXT REFERENCES target, kind TEXT,
 state TEXT, evidence TEXT, UNIQUE(src,dst,kind)
);
CREATE TABLE candidate (
 id TEXT PRIMARY KEY, source_id TEXT REFERENCES source, snapshot_id TEXT REFERENCES snapshot,
 page TEXT, url TEXT, title TEXT, kind TEXT, role TEXT, term TEXT, access TEXT,
 state TEXT, discovered TEXT, checked TEXT, error TEXT, next_check TEXT, detail TEXT,
 UNIQUE(source_id,url,title)
);
CREATE TABLE asset (
 hash TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE, format TEXT NOT NULL, bytes INTEGER NOT NULL,
 pages INTEGER, path TEXT NOT NULL UNIQUE, acquired TEXT, technical TEXT, evidence TEXT,
 checked TEXT, blocking INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE acquisition (
 id TEXT PRIMARY KEY, candidate_id TEXT REFERENCES candidate, hash TEXT REFERENCES asset,
 snapshot_id TEXT REFERENCES snapshot, acquired TEXT, original INTEGER, role TEXT, parent TEXT REFERENCES asset,
 member TEXT, part INTEGER DEFAULT 1, total INTEGER DEFAULT 1, version TEXT, UNIQUE(candidate_id,hash,role,part)
);
CREATE INDEX by_object ON acquisition(hash);
CREATE TABLE asset_link (
 id TEXT PRIMARY KEY, candidate_id TEXT REFERENCES candidate, hash TEXT REFERENCES asset,
 target_id TEXT REFERENCES target, version TEXT NOT NULL, part INTEGER NOT NULL CHECK(part>0),
 total INTEGER NOT NULL CHECK(total>=part), role TEXT, original INTEGER, match TEXT,
 basis TEXT, manual INTEGER DEFAULT 0, changed TEXT
);
CREATE UNIQUE INDEX unique_link ON asset_link(candidate_id,ifnull(hash,''),target_id,part,role);
CREATE INDEX by_target ON asset_link(target_id);
CREATE TABLE run (
 id TEXT PRIMARY KEY, term TEXT, started TEXT, ended TEXT, state TEXT, params TEXT, stats TEXT, exit_code INTEGER
);
CREATE TABLE job (
 id TEXT PRIMARY KEY, key TEXT UNIQUE NOT NULL, kind TEXT, priority INTEGER, source_id TEXT,
 term TEXT, ref TEXT, payload TEXT, state TEXT, run_id TEXT, attempts INTEGER DEFAULT 0, lease TEXT,
 next_check TEXT, checkpoint TEXT, error TEXT, created TEXT, updated TEXT, parent TEXT
);
CREATE INDEX due_jobs ON job(state,term,next_check,priority);
CREATE TABLE discovery_attempt (
 id TEXT PRIMARY KEY, job_id TEXT REFERENCES job, run_id TEXT, source_id TEXT, term TEXT,
 query TEXT, scope TEXT, url TEXT, checked TEXT, outcome TEXT, evidence TEXT, reason TEXT, next_check TEXT
);
CREATE INDEX attempts_by_job ON discovery_attempt(job_id);
CREATE TABLE assessment (
 id TEXT PRIMARY KEY, hash TEXT, checked TEXT, rule TEXT, state TEXT, evidence TEXT, run_id TEXT
);
CREATE TABLE review (
 id TEXT PRIMARY KEY, key TEXT UNIQUE, category TEXT, severity INTEGER, reason TEXT,
 target_id TEXT, candidate_id TEXT, hash TEXT, evidence TEXT, state TEXT, created TEXT, updated TEXT
);
CREATE TABLE decision (
 id TEXT PRIMARY KEY, review_id TEXT REFERENCES review, action TEXT, operator TEXT, decided TEXT, reason TEXT,
 prev TEXT, current TEXT, undo_of TEXT REFERENCES decision
);
CREATE TABLE change_event (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, kind TEXT, ref TEXT, detail TEXT
);
CREATE TABLE backup_set (
 id TEXT PRIMARY KEY, at TEXT, kind TEXT, location TEXT, count INTEGER, manifest TEXT,
 verified TEXT, independent INTEGER DEFAULT 0
);
CREATE TABLE integrity_scan (
 id TEXT PRIMARY KEY, at TEXT, hash TEXT, result TEXT, repair TEXT, evidence TEXT
);
CREATE TABLE survey (
 id TEXT PRIMARY KEY, term TEXT, region TEXT, stage TEXT, layer TEXT, parent TEXT, query TEXT,
 entry TEXT, source_id TEXT, outcome TEXT DEFAULT '尚未执行', checked TEXT, evidence TEXT,
 next_check TEXT, UNIQUE(term,region,stage,layer)
);
CREATE TABLE publisher (
 name TEXT PRIMARY KEY, url TEXT, basis TEXT, source_id TEXT, checked TEXT, outcome TEXT, next_check TEXT
);
CREATE TABLE quarantine (
 id TEXT PRIMARY KEY, at TEXT, candidate_id TEXT, path TEXT, reason TEXT, hash TEXT
);
CREATE TABLE import_log (
 key TEXT PRIMARY KEY, at TEXT, status TEXT, message TEXT
);
CREATE TABLE run_file (
 run_id TEXT, candidate_id TEXT, source_id TEXT, outcome TEXT, requested INTEGER, bytes INTEGER,
 error TEXT, at TEXT, PRIMARY KEY(run_id,candidate_id)
);
