-- 按原顺序保留每轮实际检查的来源。检索命中及判断仍分目标、分周期记录。
CREATE TABLE search_scope (
  id TEXT PRIMARY KEY,
  sources TEXT NOT NULL CHECK(json_valid(sources) AND json_type(sources) = 'array')
) WITHOUT ROWID;
