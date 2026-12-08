-- ============================================================
-- 2026-12-07加：回退"命名审核"功能(add_location_review_schema.sql里
-- 2026-11-27那段新加的location_naming_alerts表)。
--
-- 背景：location name/location_id的人工合并这项工作，由同事直接在
-- Groups页面手动完成(location_groups表+Groups页面保留，不受这次回退
-- 影响)，不再需要自动检测命名漂移/合并候选来辅助这件事——命名审核这套
-- 机制整个下线。
--
-- 跑这个文件之前，如果想保留这16条(截至2026-12-07)待处理提示的记录，
-- 先导出一份：
--   \copy (SELECT * FROM location_naming_alerts) TO '/tmp/location_naming_alerts_backup.csv' CSV HEADER
-- 导不导都不影响这张表能不能删——这张表跟其它任何表都没有被引用的外键
-- (没有别的表指向它)，删除它不会级联影响location_groups/locations/videos
-- 任何数据。
-- ============================================================

SET search_path TO aerial, public;

DROP TABLE IF EXISTS location_naming_alerts;
