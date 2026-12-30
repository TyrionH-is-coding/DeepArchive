-- 保存核价列名、跨页出版单位出处和逐行复核的来源。切换解析器时保留旧定位。
ALTER TABLE tariff ADD COLUMN context TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(context));
ALTER TABLE tariff ADD COLUMN active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1));
CREATE INDEX tariff_active ON tariff(term,region,active);
