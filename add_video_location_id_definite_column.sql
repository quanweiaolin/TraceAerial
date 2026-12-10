-- ============================================================
-- 2026-12-10加：location_id是否已经视觉确认定案(location_id_definite)。
--
-- 背景：scripts/apply_visual_filter_results.py确认一批视频归属某个
-- location之后，这条视频在这个location_id下的身份就该"锁死"——以后
-- 任何批量重跑(scripts/visual_filter_ads_locations.py)或者补漏扫描，
-- 都不该再重新判定/挪动已经定案的视频，只应该处理还没定案的(False，
-- 默认值)。残留(游离但没法分组)、排除出聚类(visual_stable=False)的
-- 视频不会被标True，因为归属还没有定论。
-- ============================================================

SET search_path TO aerial, public;

ALTER TABLE videos ADD COLUMN IF NOT EXISTS location_id_definite BOOLEAN NOT NULL DEFAULT false;

COMMENT ON COLUMN videos.location_id_definite IS '这条视频在当前location_id下的归属是否已经被apply_visual_filter_results.py视觉确认定案；True后不该再被批量重跑/补漏扫描重新判定或挪走';
