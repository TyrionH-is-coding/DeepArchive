-- 可回溯的原表核读。保留原始单元格与自动解析的可复算结果。
CREATE TABLE tariff_readback (
 tariff_id TEXT PRIMARY KEY REFERENCES tariff,
 object_hash TEXT NOT NULL REFERENCES asset(hash),
 checked TEXT NOT NULL, operator TEXT NOT NULL, basis TEXT NOT NULL,
 fields TEXT NOT NULL CHECK(json_valid(fields)),
 original TEXT NOT NULL CHECK(json_valid(original))
);
