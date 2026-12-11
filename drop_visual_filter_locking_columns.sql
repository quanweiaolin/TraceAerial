-- 2026-12-11：清理视觉过滤"锚点锁定"旧设计留下的死列。
--
-- 背景：location_id现在只按GPS+高度聚类决定(scanner.py的_assign_city_site)，
-- 视觉比对降级成per-video自检(Video.visual_stable)，不再做跨视频SIFT分组/
-- 新建location，所以"锚点已选定、location_id锁死不让再拆"这整套机制(anchor
-- locking)没有存在意义了。下面4列目前代码里没有任何读写(scripts/
-- visual_filter_ads_locations.py和scripts/apply_visual_filter_results.py
-- 是唯一用过它们的地方，这套递归跨视频比对脚本本身已经废弃)。
--
-- 执行顺序要求：先部署去掉这4个字段的app/models.py(同一个commit)，确认
-- 新代码跑起来没问题之后，再执行这份SQL——反过来(先删列再部署)的话，
-- 还在跑的旧代码会因为ORM映射了一个不存在的列而报错。

ALTER TABLE videos DROP COLUMN IF EXISTS location_id_definite;
ALTER TABLE locations DROP COLUMN IF EXISTS representative_frame_path;
ALTER TABLE locations DROP COLUMN IF EXISTS representative_video_sha256;
ALTER TABLE locations DROP COLUMN IF EXISTS representative_frames;
