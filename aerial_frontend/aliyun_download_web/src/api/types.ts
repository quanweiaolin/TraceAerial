// 跟后端 app/api/routers/aliyun_dashboard.py 的 GET /aliyun/dashboard
// 真实返回形状一一对应。颜色/文案判断全在后端算好(label/severity/detail)，
// 前端只管渲染，不自己重新判断一遍——跟后端模块docstring说的"颜色/角标
// 判断规则只写一处"是同一个原则，不要在这个文件里加任何业务判断函数。

export type FolderStatus = "invalid_name" | "ignored" | "pending" | "vanished" | "ready";
export type IssueSeverity = "warn" | "crit";

export interface FolderBadge {
  issue_id: number;
  issue_type: string;
  severity: IssueSeverity;
  label: string;
  detail: string;
  created_at: string;
}

export interface InvalidNameFolder {
  status: "invalid_name";
  cloud_folder_id: string;
  cloud_folder_path: string;
  current_name: string | null;
  diagnosis: string[];
  reported_at: string;
  issue_id: number;
  badge: null;
}

// 2026-12-16加：人工手动"忽略"过的命名错误文件夹——跟InvalidNameFolder
// 字段基本一样(还是同一个文件夹，名字还是不合规范)，多了ignore_issue_id
// (给"重新监控"按钮调POST /issues/{id}/reopen用)。
export interface IgnoredFolder {
  status: "ignored";
  cloud_folder_id: string;
  cloud_folder_path: string;
  current_name: string | null;
  diagnosis: string[];
  reported_at: string;
  ignore_issue_id: number;
  ignore_note: string | null;
  badge: null;
}

export interface PendingFolder {
  status: "pending";
  cloud_folder_id: string;
  cloud_folder_path: string;
  stable_hours: number | null;
  stable_scans: number;
  required_scans: number;
  badge: null;
}

// 2026-12-16加：长期扫不到、疑似彻底从云端消失的文件夹——后端一旦发现
// pending_folder_vanished这个issue就不再归到pending，单独给一个状态，
// 因为"紧急下载"这个动作对它完全没有意义(云端已经没有内容可下载了)，
// 只给"忽略"。
export interface VanishedFolder {
  status: "vanished";
  cloud_folder_id: string;
  cloud_folder_path: string;
  stable_hours: number | null;
  stable_scans: number;
  required_scans: number;
  badge: FolderBadge;
}

export interface ReadyFolder {
  status: "ready";
  cloud_folder_id: string;
  cloud_folder_path: string;
  local_path: string | null;
  ready_at: string;
  file_count: number;
  badge: FolderBadge | null;
}

export type DashboardFolder = InvalidNameFolder | IgnoredFolder | PendingFolder | VanishedFolder | ReadyFolder;

// 2026-12-17加：网盘用量，拿不到(阿里云API一次性调用失败)时是null，
// 前端对应不渲染这块，不是报错
export interface StorageUsage {
  used_size: number;
  total_size: number;
  percent: number;
}

export interface DashboardResponse {
  stable_hours_threshold: number;
  required_scans: number;
  folders: DashboardFolder[];
  storage: StorageUsage | null;
}

export interface UrgentDownloadResponse {
  status: string;
  session_name: string;
  drive_id: string;
  log_path: string;
  message: string;
}

export interface FixFolderNameResponse {
  status: string;
  new_name: string;
  message: string;
}

export interface FolderChild {
  file_id: string;
  name: string;
}

export interface FolderFile {
  file_id: string;
  name: string;
  size: number | null;
}

export interface FolderChildrenResponse {
  cloud_folder_id: string;
  children: FolderChild[];
  files: FolderFile[];
}
