-- ============================================================
-- 2026-12-15加：阿里云下载看板(前端可视化)需要的两个新列，都加在
-- aliyun_sync_events上，不新建表(这张表本来就是"一张表按event_type/
-- issue_type区分不同事件"的设计，见add_aliyun_sync_events.sql顶部注释)。
--
-- triggered_by：这个folder_ready事件是走哪条路径判定完成的——
--   'auto'  = 常规流程，等够settings.aliyun_stability_scans_required次
--            心跳无变化才判定完成(services/aliyun_sync.py的_trigger_download)
--   'urgent'= 紧急下载，跳过稳定期直接下载(services/urgent_download.py的
--            run_worker)
--   只给folder_ready事件填，issue事件留空没有意义。
--   用途：_handle_reupload要用这个区分两种"文件夹判定完成之后又有新上传"——
--   auto完成的早就稳定了一段时间，重新冒出来说明飞手复飞/补传习惯有问题
--   (issue_type仍用reupload_after_complete)；urgent完成的本来就没等稳定期，
--   又有新上传直接说明当初"紧急"抓到的很可能是不完整数据(issue_type改用
--   新增的reupload_after_urgent_download，提示级别不一样，不该跟前者混在
--   一起报)。历史数据(这列加之前写入的行)为NULL，前端/Python按"NULL当成
--   auto处理"兜底，不强制回填。
--
-- acknowledged_at / acknowledged_note：人工"忽略"一条issue用的标记，只给
--   issue事件填。目前唯一会用到的场景是local_files_missing(本地磁盘文件
--   丢失但云端完好)——这条检测(_handle_local_files_missing)每次心跳只要
--   云端没变、本地还是缺那些文件，就无条件再插一条issue+发一条飞书，没有
--   任何去重(不像invalid_session_name那边会比对"是不是跟上次报的同一个
--   问题")。人工确认"这次缺失是预期内的"(比如同一批内容传了两次，本地
--   手动清理了重复的那份)之后，要在这里打上确认标记，Python那边据此跳过
--   "缺的文件集合跟上次被忽略时完全一样"的情况，不再重复报警+发飞书；
--   缺的文件集合变了(比如又多丢了别的文件)要重新报，不受历史忽略记录
--   影响。
--
-- 不新建一张"忽略记录"关联表：忽略动作天然挂在某一条具体的issue行上，
-- 不需要额外查询能力，加两列够用，不用为了这么小的功能多建一张表。
-- ============================================================

SET search_path TO aerial, public;

ALTER TABLE aliyun_sync_events ADD COLUMN IF NOT EXISTS triggered_by VARCHAR(16);
ALTER TABLE aliyun_sync_events ADD COLUMN IF NOT EXISTS acknowledged_at TIMESTAMPTZ;
ALTER TABLE aliyun_sync_events ADD COLUMN IF NOT EXISTS acknowledged_note TEXT;

COMMENT ON COLUMN aliyun_sync_events.triggered_by IS
    '只给folder_ready事件填：''auto''=常规稳定期流程判定完成，''urgent''=紧急下载直接完成；NULL(历史数据)按auto兜底';
COMMENT ON COLUMN aliyun_sync_events.acknowledged_at IS
    '人工确认"这条issue不用管/已处理"的时间，目前只给local_files_missing用，见本文件顶部注释';
COMMENT ON COLUMN aliyun_sync_events.acknowledged_note IS
    '忽略时人工填的说明(比如"重复上传，已手动清理"），纯展示用，不参与任何判断逻辑';
