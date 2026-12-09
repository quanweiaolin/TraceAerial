-- ============================================================
-- 2026-12-09加：视觉稳定性标记(visual_stable)。
--
-- 背景：跟已有的is_stable(SRT轨迹位移判定的"GPS/飞行稳不稳")是同一类
-- 概念，但维度不同——这个字段判定的是"同一条视频自己的首/中/尾三帧
-- 互相比对(SIFT+RANSAC)能不能对上"，对不上说明这条视频拍摄内容本身
-- 不连贯(比如中途大幅转向/变焦/飞去了别的地方拍别的东西)，这条视频
-- 不该被当成"代表一个单一地点"的可靠样本，不管GPS/高度多稳定，都不
-- 该参与视觉聚类(见scripts/visual_filter_ads_locations.py)。
--
-- 只有被当作候选锚点实际测过的视频才会有值(True/False)，大多数视频
-- 还没被测过，是NULL(未知，不代表稳定)——跟is_stable的"NULL=未知不是
-- False"同一个原则。
-- ============================================================

SET search_path TO aerial, public;

ALTER TABLE videos ADD COLUMN IF NOT EXISTS visual_stable BOOLEAN;

COMMENT ON COLUMN videos.visual_stable IS '首/中/尾三帧互相SIFT+RANSAC比对是否一致；NULL=还没测过(未知)，不是True；False=这条视频拍摄内容本身不连贯，不参与视觉聚类';
