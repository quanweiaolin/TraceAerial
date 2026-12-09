-- ============================================================
-- 2026-12-09加：location锚点视频首/中/尾三帧缓存(representative_frames)。
--
-- 背景：scripts/visual_filter_ads_locations.py给每个location的视觉一致性
-- 检查都要重新抽一遍锚点视频的三帧——以后这套检查如果要接入实时入库流程
-- (每条新视频都要跟所在location的锚点比一次)，每次都重新抽帧成本太高。
-- 这个字段把锚点的三帧路径缓存住，形状{"first": path, "middle": path,
-- "last": path}，跟已有的representative_frame_path(人工复核页面展示用的
-- 单张图，语义不同)分开，不复用。
-- ============================================================

SET search_path TO aerial, public;

ALTER TABLE locations ADD COLUMN IF NOT EXISTS representative_frames jsonb;

COMMENT ON COLUMN locations.representative_frames IS '锚点视频首/中/尾三帧缓存路径，{"first":path,"middle":path,"last":path}；给视觉一致性检查复用，不用每次重新抽帧';
