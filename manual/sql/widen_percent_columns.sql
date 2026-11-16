-- Widens the two percentage columns from numeric(6,5) (max 9.99999) to
-- numeric(8,5) (max 999.99999). Needed since the November 2026 refresh:
-- Norges Bank reports stakes above 10 % (e.g. 23.45 % of Shaftesbury Capital).
--
-- Raising precision at the same scale does not rewrite the table, but the
-- ALTER takes an ACCESS EXCLUSIVE lock and will queue behind any long-running
-- site query; the lock_timeout makes it fail fast instead of blocking the
-- site. Re-run if it times out. Effectively forward-only once rows >= 10 %
-- exist. Applied to prod on 2026-11-10 (PENSION_FUND_REFRESH.md § 8.3).
SET lock_timeout = '5s';
ALTER TABLE investment
  ALTER COLUMN stock_percent_ownership   TYPE numeric(8,5),
  ALTER COLUMN stock_percent_voting_power TYPE numeric(8,5);
SELECT column_name, numeric_precision, numeric_scale
  FROM information_schema.columns
 WHERE table_name = 'investment' AND column_name LIKE 'stock_percent_%';
