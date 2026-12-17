import { useCallback, useEffect, useMemo, useState } from "react";
import { apiFetch, ApiError } from "./api/client";
import type {
  DashboardFolder,
  DashboardResponse,
  FixFolderNameResponse,
  FolderChildrenResponse,
  IgnoredFolder,
  InvalidNameFolder,
  PendingFolder,
  ReadyFolder,
  StorageUsage,
  UrgentDownloadResponse,
  VanishedFolder,
} from "./api/types";

// 跟后端 app/services/session_naming.py 的 SESSION_FOLDER_RE 完全对应，
// 只用来在提交前给操作的人一个"格式对不对"的即时反馈——真正的校验在
// 后端，这里校验失败也不会拦住请求本身(后端422会原样报出来)，只是让
// 人不用等一次网络往返才知道自己打错字了。
const DEVICE_WHITELIST = ["m3e", "air2s", "air3s", "mini4pro", "mini3pro", "mavic4pro", "mini5pro"];
const NAME_RE = new RegExp(
  `^[a-z]+_[a-z0-9]+_(${DEVICE_WHITELIST.join("|")})_\\d+m_[a-z]+_\\d{8}$`,
);

type Filter = "all" | "invalid_name" | "ignored" | "pending" | "vanished" | "ready";

const STATUS_LABEL: Record<Exclude<Filter, "all">, string> = {
  invalid_name: "命名错误",
  ignored: "已忽略",
  pending: "监控中",
  vanished: "云端文件丢失",
  ready: "已下载",
};

const STATUS_TIP: Record<"invalid_name" | "ignored" | "pending" | "vanished" | "ready", string> = {
  invalid_name:
    "文件夹名不符合 city_site_drone_height_person_date 规范，系统拒绝下载，需要改对云端文件夹名才会被重新识别",
  ignored:
    "人工标记为不需要处理(比如网盘上本来就不打算下载的内容)——随时可以重新监控或改名，不是永久的",
  pending: "云端内容连续若干次心跳都没变化，正在累计稳定期；满设定天数自动下载，也可以在这之前手动紧急下载",
  vanished:
    "这个文件夹还没走完稳定期、从没下载成功过，长期(多次心跳)扫不到了，云端大概率已经没有这个文件夹——内容疑似彻底丢失，紧急下载对它没有意义，只能确认情况后忽略",
  ready: "已经下载完成并扫描入库；如果角标亮起，说明入库之后这个文件夹又发生了别的情况",
};

interface Toast {
  id: number;
  text: string;
  kind: "ok" | "err";
}

let toastSeq = 0;

function sessionNameOf(cloudFolderPath: string): string {
  const parts = cloudFolderPath.split("/").filter(Boolean);
  return parts[parts.length - 1] ?? cloudFolderPath;
}

export default function App() {
  const [data, setData] = useState<DashboardResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState<Filter>("all");
  const [openId, setOpenId] = useState<string | null>(null);
  const [drawerMode, setDrawerMode] = useState<"view" | "rename" | "urgent" | null>(null);
  const [toasts, setToasts] = useState<Toast[]>([]);
  const [quickInput, setQuickInput] = useState("");
  const [busy, setBusy] = useState(false);

  const pushToast = useCallback((text: string, kind: Toast["kind"] = "ok") => {
    const id = ++toastSeq;
    setToasts((prev) => [...prev, { id, text, kind }]);
    setTimeout(() => setToasts((prev) => prev.filter((t) => t.id !== id)), 4200);
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiFetch<DashboardResponse>("/aliyun/dashboard");
      setData(res);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "加载看板失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
    // 60秒轮询一次——这个看板是"大家都在看的运营面板"，不是单人操作页，
    // 轮询比手动刷新更贴合使用场景；心跳本身6小时一次，60秒远不会给后端
    // 造成压力
    const timer = setInterval(load, 60_000);
    return () => clearInterval(timer);
  }, [load]);

  const rowKey = (f: DashboardFolder) => f.cloud_folder_id || f.cloud_folder_path;

  const folders = data?.folders ?? [];
  const counts = useMemo(
    () => ({
      all: folders.length,
      invalid_name: folders.filter((f) => f.status === "invalid_name").length,
      ignored: folders.filter((f) => f.status === "ignored").length,
      pending: folders.filter((f) => f.status === "pending").length,
      vanished: folders.filter((f) => f.status === "vanished").length,
      ready: folders.filter((f) => f.status === "ready").length,
      readyWithBadge: folders.filter((f) => f.status === "ready" && (f as ReadyFolder).badge).length,
    }),
    [folders],
  );

  const visible = filter === "all" ? folders : folders.filter((f) => f.status === filter);
  const open = openId ? folders.find((f) => rowKey(f) === openId) ?? null : null;

  function closeDrawer() {
    setOpenId(null);
    setDrawerMode(null);
  }

  async function doUrgentDownload(sessionName: string) {
    setBusy(true);
    try {
      const res = await apiFetch<UrgentDownloadResponse>(
        `/aliyun/urgent-download?session_name=${encodeURIComponent(sessionName)}`,
        { method: "POST" },
      );
      pushToast(`已触发紧急下载：${res.session_name}，飞书通知已发送`);
      closeDrawer();
      load();
    } catch (err) {
      pushToast(err instanceof ApiError ? err.message : "紧急下载触发失败", "err");
    } finally {
      setBusy(false);
    }
  }

  async function doAcknowledge(issueId: number, note: string | undefined, successMsg: string) {
    setBusy(true);
    try {
      await apiFetch(`/aliyun/issues/${issueId}/acknowledge`, {
        method: "POST",
        body: JSON.stringify({ note: note || null }),
      });
      pushToast(successMsg);
      closeDrawer();
      load();
    } catch (err) {
      pushToast(err instanceof ApiError ? err.message : "操作失败", "err");
    } finally {
      setBusy(false);
    }
  }

  async function doReopen(issueId: number) {
    setBusy(true);
    try {
      await apiFetch(`/aliyun/issues/${issueId}/reopen`, { method: "POST" });
      pushToast("已重新放回监控列表");
      closeDrawer();
      load();
    } catch (err) {
      pushToast(err instanceof ApiError ? err.message : "操作失败", "err");
    } finally {
      setBusy(false);
    }
  }

  async function doRename(cloudFolderId: string, newName: string) {
    setBusy(true);
    try {
      const res = await apiFetch<FixFolderNameResponse>("/aliyun/fix-folder-name", {
        method: "POST",
        body: JSON.stringify({ cloud_folder_id: cloudFolderId, new_name: newName }),
      });
      pushToast(res.message);
      closeDrawer();
      load();
    } catch (err) {
      pushToast(err instanceof ApiError ? err.message : "改名失败", "err");
    } finally {
      setBusy(false);
    }
  }

  async function handleQuickTrigger() {
    const val = quickInput.trim();
    if (!val) {
      pushToast("请输入会话文件夹名", "err");
      return;
    }
    if (!NAME_RE.test(val)) {
      pushToast("格式不对：应为 city_site_drone_height_person_date", "err");
      return;
    }
    await doUrgentDownload(val);
    setQuickInput("");
  }

  const stableHoursThreshold = data?.stable_hours_threshold ?? null;

  return (
    <div className="shell">
      <header className="topbar">
        <div className="brand">
          <span className="eyebrow">Aliyun PDS · 飞行数据同步</span>
          <h1>阿里云下载看板</h1>
          <div className="threshold-note">
            稳定期阈值{" "}
            <span className="val">
              {stableHoursThreshold !== null ? `${(stableHoursThreshold / 24).toFixed(1)} 天` : "—"}
            </span>
            {stableHoursThreshold !== null && (
              <span>
                （{data?.required_scans} 次心跳 × 6 小时无变化 → 判定上传完成，实时读生产配置）
              </span>
            )}
          </div>
        </div>
        <div className="topbar-actions">
          {loading && <span className="refresh-note">刷新中…</span>}
          <button className="btn" onClick={load} disabled={loading}>
            刷新
          </button>
        </div>
      </header>

      {error && <div className="error-state">{error}（60秒后会自动重试，也可以点"刷新"）</div>}

      {data?.storage && <StorageBar storage={data.storage} />}

      <section className="summary">
        <button
          className="stat all"
          aria-pressed={filter === "all"}
          onClick={() => setFilter("all")}
        >
          <span className="stat-top">
            <span className="dot" />
            <span className="label">全部监控中</span>
          </span>
          <span className="num">{counts.all}</span>
          <span className="sub">个会话文件夹</span>
        </button>
        <button
          className="stat crit"
          aria-pressed={filter === "invalid_name"}
          onClick={() => setFilter("invalid_name")}
        >
          <span className="stat-top">
            <span className="dot" />
            <span className="label">命名错误</span>
          </span>
          <span className="num">{counts.invalid_name}</span>
          <span className="sub">需要改云端文件夹名</span>
        </button>
        <button
          className="stat muted"
          aria-pressed={filter === "ignored"}
          onClick={() => setFilter("ignored")}
        >
          <span className="stat-top">
            <span className="dot" />
            <span className="label">已忽略</span>
          </span>
          <span className="num">{counts.ignored}</span>
          <span className="sub">随时可重新监控</span>
        </button>
        <button
          className="stat warn"
          aria-pressed={filter === "pending"}
          onClick={() => setFilter("pending")}
        >
          <span className="stat-top">
            <span className="dot" />
            <span className="label">监控中</span>
          </span>
          <span className="num">{counts.pending}</span>
          <span className="sub">累计稳定心跳中</span>
        </button>
        <button
          className="stat crit"
          aria-pressed={filter === "vanished"}
          onClick={() => setFilter("vanished")}
        >
          <span className="stat-top">
            <span className="dot" />
            <span className="label">云端文件丢失</span>
          </span>
          <span className="num">{counts.vanished}</span>
          <span className="sub">长期扫不到，疑似彻底丢失</span>
        </button>
        <button
          className="stat ok"
          aria-pressed={filter === "ready"}
          onClick={() => setFilter("ready")}
        >
          <span className="stat-top">
            <span className="dot" />
            <span className="label">已下载</span>
          </span>
          <span className="num">{counts.ready}</span>
          <span className="sub">含 {counts.readyWithBadge} 个带提醒角标</span>
        </button>
      </section>

      <div className="quickbar">
        <span className="ql-label">紧急下载</span>
        <input
          type="text"
          value={quickInput}
          onChange={(e) => setQuickInput(e.target.value)}
          placeholder="输入完整会话文件夹名，如 changchun_panshiroad_m3e_200m_wangziyu_20261212"
        />
        <button className="btn btn-primary" onClick={handleQuickTrigger} disabled={busy}>
          立即下载
        </button>
        <span className="ql-hint">
          格式：city_site_drone_height_person_date，机型只认 {DEVICE_WHITELIST.join(" / ")}。
          跳过剩余稳定期，可能抓到还没传完的数据；飞书会收到触发通知。
        </span>
      </div>

      <section className="panel">
        <div className="panel-head">
          <h2>会话文件夹</h2>
          <span className="count">{visible.length} 条</span>
        </div>
        {!loading && visible.length === 0 ? (
          <div className="empty-state">
            {folders.length === 0 ? "暂无数据" : "这个筛选条件下没有文件夹"}
          </div>
        ) : (
          <div className="tablewrap">
            <table>
              <thead>
                <tr>
                  <th>状态</th>
                  <th>文件夹</th>
                  <th>进度 / 下载时间</th>
                  <th style={{ textAlign: "right" }}>操作</th>
                </tr>
              </thead>
              <tbody>
                {visible.map((f) => (
                  <Row
                    key={rowKey(f)}
                    folder={f}
                    isOpen={openId === rowKey(f)}
                    onOpen={(mode) => {
                      setOpenId(rowKey(f));
                      setDrawerMode(mode);
                    }}
                    onQuickAck={(issueId, msg) => doAcknowledge(issueId, msg, msg)}
                    onQuickReopen={(issueId) => doReopen(issueId)}
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <div className={`scrim ${open ? "show" : ""}`} onClick={closeDrawer} />
      {open && (
        <DrawerPanel
          // 2026-12-16修：没有key时，从一个invalid_name文件夹直接点开
          // 另一个(不经过关闭)，React会复用同一个组件实例，DrawerPanel
          // 内部用useState做初始值的newName不会重置——会把上一个文件夹
          // 打的/带出来的名字，当成新文件夹的新名字提交，静默改错文件夹。
          // 用cloud_folder_id当key，换文件夹时强制重新挂载，状态自然重置。
          key={open.cloud_folder_id}
          folder={open}
          mode={drawerMode}
          busy={busy}
          requiredScans={data?.required_scans ?? 20}
          onClose={closeDrawer}
          onUrgentDownload={() => doUrgentDownload(sessionNameOf(open.cloud_folder_path))}
          onAcknowledge={(issueId, note, msg) => doAcknowledge(issueId, note, msg)}
          onRename={(newName) => doRename(open.cloud_folder_id, newName)}
          onReopen={(issueId) => doReopen(issueId)}
        />
      )}

      <div className="toast-stack">
        {toasts.map((t) => (
          <div key={t.id} className={`toast ${t.kind === "err" ? "err" : ""}`}>
            <span>{t.text}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

// 2026-12-17加：网盘用量进度条，放在所有状态统计之前——60%以下绿色，
// 80%以下黄色，90%以下/以上红色(根用户确认的三档阈值)。storage为null
// (阿里云API一次性调用失败)时App.tsx那边已经不渲染这个组件，这里不用
// 再处理null。
function StorageBar({ storage }: { storage: StorageUsage }) {
  const level = storage.percent < 60 ? "ok" : storage.percent < 80 ? "warn" : "crit";
  return (
    <div className="storage-bar-wrap">
      <div className="storage-bar-head">
        <span className="storage-bar-label">阿里云存储占比</span>
        <span className={`storage-bar-pct ${level}`}>
          {storage.percent}%（{formatSize(storage.used_size)} / {formatSize(storage.total_size)}）
        </span>
      </div>
      <div className="storage-bar-track">
        <span className={`storage-bar-fill ${level}`} style={{ width: `${Math.min(100, storage.percent)}%` }} />
      </div>
    </div>
  );
}

function Pill({ status }: { status: "invalid_name" | "ignored" | "pending" | "vanished" | "ready" }) {
  const cls =
    status === "invalid_name" || status === "vanished"
      ? "crit"
      : status === "ignored"
        ? "muted"
        : status === "pending"
          ? "warn"
          : "ok";
  return (
    <span className={`pill ${cls} tip`} data-tip={STATUS_TIP[status]}>
      <span className="dot" />
      {STATUS_LABEL[status]}
    </span>
  );
}

function BadgeFlag({ badge }: { badge: NonNullable<ReadyFolder["badge"]> }) {
  const icon = badge.severity === "crit" ? "!!" : "!";
  return (
    <span className={`badge-flag sev-${badge.severity} tip`} data-tip={badge.detail}>
      {icon} {badge.label}
    </span>
  );
}

function Row({
  folder,
  isOpen,
  onOpen,
  onQuickAck,
  onQuickReopen,
}: {
  folder: DashboardFolder;
  isOpen: boolean;
  onOpen: (mode: "view" | "rename" | "urgent") => void;
  onQuickAck: (issueId: number, msg: string) => void;
  onQuickReopen: (issueId: number) => void;
}) {
  return (
    <tr
      className={isOpen ? "is-open" : ""}
      onClick={() =>
        onOpen(
          folder.status === "invalid_name" || folder.status === "ignored"
            ? "rename"
            : folder.status === "pending"
              ? "urgent"
              : "view",
        )
      }
    >
      <td>
        <Pill status={folder.status} />
      </td>
      <td>
        <div className="path-cell">
          <span className="path">
            {folder.cloud_folder_path}
            {(folder.status === "ready" || folder.status === "vanished") && folder.badge && (
              <BadgeFlag badge={folder.badge} />
            )}
          </span>
          <span className="meta">{metaLine(folder)}</span>
        </div>
      </td>
      <td>{progressCell(folder)}</td>
      <td>
        <div className="row-actions" onClick={(e) => e.stopPropagation()}>
          {actionButtons(folder, onOpen, onQuickAck, onQuickReopen)}
        </div>
      </td>
    </tr>
  );
}

function metaLine(folder: DashboardFolder): string {
  if (folder.status === "invalid_name") return "点击查看逐字段诊断和改名表单";
  if (folder.status === "ignored") return "点击查看详情，可重新监控或改名";
  if (folder.status === "pending") {
    return folder.stable_hours !== null ? `已稳定 ${folder.stable_hours} 小时` : "刚开始监控";
  }
  if (folder.status === "vanished") return "点击查看详情，可以忽略";
  return "点击查看入库明细";
}

function progressCell(folder: DashboardFolder) {
  if (folder.status === "pending" || folder.status === "vanished") {
    const p = folder as PendingFolder;
    const pct = Math.min(100, Math.round((p.stable_scans / p.required_scans) * 100));
    return (
      <div className="stab-wrap">
        <span className="stab-label">
          {p.stable_scans} / {p.required_scans} 次心跳稳定
        </span>
        <div className="stab-bar">
          <span style={{ width: `${pct}%` }} />
        </div>
      </div>
    );
  }
  if (folder.status === "ready") {
    const r = folder as ReadyFolder;
    return (
      <div className="stab-wrap">
        <span className="stab-label">{new Date(r.ready_at).toLocaleString("zh-CN")}</span>
        <span className="stab-label" style={{ color: "var(--text-faint)" }}>
          {r.file_count} 个文件已入库
        </span>
      </div>
    );
  }
  if (folder.status === "ignored") {
    return (
      <span className="stab-label" style={{ color: "var(--text-faint)" }}>
        忽略于 {new Date(folder.reported_at).toLocaleString("zh-CN")}
      </span>
    );
  }
  const n = folder as InvalidNameFolder;
  return (
    <span className="stab-label" style={{ color: "var(--crit-ink)" }}>
      报告于 {new Date(n.reported_at).toLocaleString("zh-CN")}
    </span>
  );
}

function actionButtons(
  folder: DashboardFolder,
  onOpen: (mode: "view" | "rename" | "urgent") => void,
  onQuickAck: (issueId: number, msg: string) => void,
  onQuickReopen: (issueId: number) => void,
) {
  if (folder.status === "invalid_name") {
    return (
      <>
        <button
          className="btn btn-sm"
          onClick={() =>
            onQuickAck((folder as InvalidNameFolder).issue_id, "已忽略：网盘上这个文件夹不需要下载，随时可以重新监控或改名")
          }
        >
          忽略
        </button>
        <button className="btn btn-sm btn-primary" onClick={() => onOpen("rename")}>
          改名
        </button>
      </>
    );
  }
  if (folder.status === "ignored") {
    return (
      <>
        <button className="btn btn-sm" onClick={() => onQuickReopen((folder as IgnoredFolder).ignore_issue_id)}>
          重新监控
        </button>
        <button className="btn btn-sm btn-primary" onClick={() => onOpen("rename")}>
          改名
        </button>
      </>
    );
  }
  if (folder.status === "pending") {
    return (
      <button className="btn btn-sm btn-primary" onClick={() => onOpen("urgent")}>
        紧急下载
      </button>
    );
  }
  if (folder.status === "vanished") {
    return (
      <button className="btn btn-sm" onClick={() => onQuickAck(folder.badge.issue_id, "已忽略：确认这个情况不需要处理")}>
        忽略
      </button>
    );
  }
  const badge = (folder as ReadyFolder).badge;
  if (badge && badge.severity === "crit") {
    return (
      <>
        <button className="btn btn-sm" onClick={() => onQuickAck(badge.issue_id, "已忽略：标记这次缺失是预期内的，之后同一批文件不会再重复报警")}>
          忽略
        </button>
        <button className="btn btn-sm btn-primary" onClick={() => onOpen("view")}>
          再次下载
        </button>
      </>
    );
  }
  if (badge) {
    return (
      <button className="btn btn-sm" onClick={() => onQuickAck(badge.issue_id, "已标记为处理完成")}>
        标记已处理
      </button>
    );
  }
  return <span className="stab-label" style={{ color: "var(--text-faint)" }}>—</span>;
}

// 2026-12-16加：文件夹树形展开，跟代码编辑器的文件树一个用法——点一下
// 展开子文件夹，再点一下收起；懒加载(点开才调接口拿这一层的子文件夹，
// 不会一次性把整棵树拉下来)，缓存在自己的state里(expanded state展开
// 后再收起不会丢缓存，重新点开不用再请求一次)。只展开到子文件夹层级，
// 不列具体文件(2026-12-16跟用户确认过，够用且后端/前端改动都小)。
function FolderTree({
  cloudFolderId,
  name,
  depth,
  autoExpand,
}: {
  cloudFolderId: string;
  name: string;
  depth: number;
  autoExpand?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const [children, setChildren] = useState<FolderChildrenResponse["children"] | null>(null);
  const [files, setFiles] = useState<FolderChildrenResponse["files"] | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const fetchChildren = useCallback(async () => {
    setLoading(true);
    setErr(null);
    try {
      const res = await apiFetch<FolderChildrenResponse>(
        `/aliyun/folders/children?cloud_folder_id=${encodeURIComponent(cloudFolderId)}`,
      );
      setChildren(res.children);
      setFiles(res.files);
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : "列目录失败");
    } finally {
      setLoading(false);
    }
  }, [cloudFolderId]);

  // 2026-12-16加：根节点(抽屉刚打开那个文件夹本身)一开始就自动展开一次，
  // 不用先点一下才看到第一层子文件夹——用户反馈"展开时候最好在界面一
  // 开始就能展开"。子节点保持懒加载(点了才展开)，不跟着一起自动展开，
  // 不然深层级会一次性把一堆层级全展开、变相失去了懒加载的意义。
  useEffect(() => {
    if (autoExpand) {
      setExpanded(true);
      fetchChildren();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoExpand]);

  async function toggle() {
    if (!expanded && children === null && !loading) {
      await fetchChildren();
    }
    setExpanded((v) => !v);
  }

  return (
    <div className="tree-node">
      <div className="tree-row" style={{ paddingLeft: depth * 16 }} onClick={toggle}>
        <span className={`tree-chevron ${expanded ? "open" : ""}`}>▶</span>
        <span className="tree-name" title={name}>{name}</span>
        {loading && <span className="tree-hint">加载中…</span>}
        {err && <span className="tree-hint err">{err}</span>}
      </div>
      {expanded && children && (
        <div className="tree-children">
          {children.length === 0 && (files === null || files.length === 0) ? (
            <div className="tree-row tree-empty" style={{ paddingLeft: (depth + 1) * 16 }}>
              (空文件夹)
            </div>
          ) : (
            <>
              {children.map((c) => (
                <FolderTree key={c.file_id} cloudFolderId={c.file_id} name={c.name} depth={depth + 1} />
              ))}
              {files &&
                files.map((f) => (
                  <div
                    key={f.file_id}
                    className="tree-row tree-file"
                    style={{ paddingLeft: (depth + 1) * 16 + 14 }}
                  >
                    <span className="tree-name" title={f.name}>{f.name}</span>
                    <span className="tree-hint">{formatSize(f.size)}</span>
                  </div>
                ))}
            </>
          )}
        </div>
      )}
    </div>
  );
}

function formatSize(bytes: number | null): string {
  if (bytes === null) return "";
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let value = bytes / 1024;
  let i = 0;
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024;
    i += 1;
  }
  return `${value.toFixed(1)} ${units[i]}`;
}

function DrawerPanel({
  folder,
  mode,
  busy,
  requiredScans,
  onClose,
  onUrgentDownload,
  onAcknowledge,
  onRename,
  onReopen,
}: {
  folder: DashboardFolder;
  mode: "view" | "rename" | "urgent" | null;
  busy: boolean;
  requiredScans: number;
  onClose: () => void;
  onUrgentDownload: () => void;
  onAcknowledge: (issueId: number, note: string | undefined, msg: string) => void;
  onRename: (newName: string) => void;
  onReopen: (issueId: number) => void;
}) {
  const [newName, setNewName] = useState(
    folder.status === "invalid_name" || folder.status === "ignored" ? folder.current_name ?? "" : "",
  );
  const nameValid = NAME_RE.test(newName.trim());

  const show = Boolean(mode);

  return (
    <aside className={`drawer ${show ? "show" : ""}`} role="dialog" aria-modal="true" aria-label="文件夹详情">
      <div className="drawer-head">
        <div>
          <div className="section-title">
            {STATUS_LABEL[folder.status]}
            {mode === "rename" ? " · 修正命名" : mode === "urgent" ? " · 紧急下载" : ""}
          </div>
          <div className="path">{folder.cloud_folder_path}</div>
        </div>
        <button className="drawer-close" onClick={onClose} aria-label="关闭">
          &times;
        </button>
      </div>

      <div className="drawer-body">
        <div>
          <div className="section-title">文件夹结构</div>
          <div className="tree-root">
            <FolderTree
              key={folder.cloud_folder_id}
              cloudFolderId={folder.cloud_folder_id}
              name={sessionNameOf(folder.cloud_folder_path)}
              depth={0}
              autoExpand
            />
          </div>
        </div>

        {(folder.status === "invalid_name" || folder.status === "ignored") && (
          <>
            {folder.status === "ignored" && folder.ignore_note && (
              <div className="diag-item" style={{ background: "var(--warn-soft)", color: "var(--warn-ink)" }}>
                忽略备注：{folder.ignore_note}
              </div>
            )}
            <div>
              <div className="section-title">诊断</div>
              <div className="diag-list">
                {folder.diagnosis.length === 0 ? (
                  <div className="diag-item">没有逐字段诊断信息</div>
                ) : (
                  folder.diagnosis.map((d, i) => (
                    <div className="diag-item" key={i}>
                      {d}
                    </div>
                  ))
                )}
              </div>
            </div>
            <div>
              <div className="section-title">修正后的文件夹名</div>
              <div className="rename-form">
                <div className="rename-field">
                  <label>
                    新名字
                    <span className={`hint ${nameValid ? "" : "bad"}`}>
                      {nameValid ? "格式正确" : "格式不对，需为 city_site_drone_height_person_date"}
                    </span>
                  </label>
                  <input
                    type="text"
                    className={newName ? (nameValid ? "valid" : "invalid") : ""}
                    value={newName}
                    onChange={(e) => setNewName(e.target.value)}
                    spellCheck={false}
                  />
                </div>
                <div className="rename-preview">
                  {folder.cloud_folder_path}
                  <br />→ 调用 aliyun pds update-file 改成 /{newName || "..."}
                </div>
              </div>
            </div>
          </>
        )}

        {folder.status === "pending" && (
          <>
            <dl className="kv">
              <dt>稳定心跳</dt>
              <dd>
                {folder.stable_scans} / {folder.required_scans ?? requiredScans}
              </dd>
              <dt>已稳定</dt>
              <dd>{folder.stable_hours !== null ? `${folder.stable_hours} 小时` : "—"}</dd>
            </dl>
            <div>
              <div className="section-title">紧急下载的风险</div>
              <div className="diag-item" style={{ background: "var(--warn-soft)", color: "var(--warn-ink)" }}>
                会跳过剩余稳定期，直接判定"可以下载"。如果飞手还在传文件，可能只抓到一部分内容。
                触发后飞书会收到"🚨 紧急下载开始"的通知，完成/失败也会再发一条。
              </div>
            </div>
          </>
        )}

        {folder.status === "vanished" && (
          <>
            <div className="diag-item" style={{ background: "var(--crit-soft)", color: "var(--crit-ink)" }}>
              {folder.badge.label}：{folder.badge.detail}
            </div>
            <dl className="kv">
              <dt>曾经稳定心跳</dt>
              <dd>
                {folder.stable_scans} / {folder.required_scans ?? requiredScans}
              </dd>
              <dt>距上次变化</dt>
              <dd>{folder.stable_hours !== null ? `${folder.stable_hours} 小时` : "—"}</dd>
            </dl>
          </>
        )}

        {folder.status === "ready" && (
          <>
            <dl className="kv">
              <dt>入库时间</dt>
              <dd>{new Date(folder.ready_at).toLocaleString("zh-CN")}</dd>
              <dt>文件数</dt>
              <dd>{folder.file_count} 个</dd>
              {folder.local_path && (
                <>
                  <dt>本地路径</dt>
                  <dd>{folder.local_path}</dd>
                </>
              )}
            </dl>
            <div>
              <div className="section-title">时间线</div>
              <div className="timeline">
                <div className="tl-item">
                  <span className="tl-dot ok" />
                  <div className="tl-text">
                    文件夹下载完成并入库
                    <span className="when">{new Date(folder.ready_at).toLocaleString("zh-CN")}</span>
                  </div>
                </div>
                {folder.badge && (
                  <div className="tl-item">
                    <span className={`tl-dot ${folder.badge.severity}`} />
                    <div className="tl-text">
                      {folder.badge.detail}
                      <span className="when">
                        {folder.badge.label} · {new Date(folder.badge.created_at).toLocaleString("zh-CN")}
                      </span>
                    </div>
                  </div>
                )}
              </div>
            </div>
          </>
        )}
      </div>

      <div className="drawer-footer">
        {folder.status === "invalid_name" && (
          <>
            <button className="btn" onClick={onClose}>
              取消
            </button>
            <button
              className="btn"
              disabled={busy}
              onClick={() => onAcknowledge(folder.issue_id, undefined, "已忽略：网盘上这个文件夹不需要下载，随时可以重新监控或改名")}
            >
              忽略
            </button>
            <button
              className="btn btn-primary"
              disabled={!nameValid || busy}
              onClick={() => onRename(newName.trim())}
            >
              提交改名
            </button>
          </>
        )}
        {folder.status === "ignored" && (
          <>
            <button className="btn" onClick={onClose}>
              取消
            </button>
            <button className="btn" disabled={busy} onClick={() => onReopen(folder.ignore_issue_id)}>
              重新监控
            </button>
            <button
              className="btn btn-primary"
              disabled={!nameValid || busy}
              onClick={() => onRename(newName.trim())}
            >
              提交改名
            </button>
          </>
        )}
        {folder.status === "pending" && (
          <>
            <button className="btn" onClick={onClose}>
              取消
            </button>
            <button className="btn btn-danger" disabled={busy} onClick={onUrgentDownload}>
              确认紧急下载
            </button>
          </>
        )}
        {folder.status === "vanished" && (
          <>
            <button className="btn" onClick={onClose}>
              关闭
            </button>
            <button
              className="btn btn-primary"
              disabled={busy}
              onClick={() => onAcknowledge(folder.badge.issue_id, undefined, "已忽略：确认这个情况不需要处理")}
            >
              忽略
            </button>
          </>
        )}
        {folder.status === "ready" && folder.badge && folder.badge.severity === "crit" && (
          <>
            <button className="btn" onClick={onClose}>
              关闭
            </button>
            <button
              className="btn"
              disabled={busy}
              onClick={() =>
                onAcknowledge(
                  folder.badge!.issue_id,
                  undefined,
                  "已忽略：标记这次缺失是预期内的，之后同一批文件不会再重复报警",
                )
              }
            >
              忽略
            </button>
            <button className="btn btn-primary" disabled={busy} onClick={onUrgentDownload}>
              再次下载
            </button>
          </>
        )}
        {folder.status === "ready" && folder.badge && folder.badge.severity !== "crit" && (
          <>
            <button className="btn" onClick={onClose}>
              关闭
            </button>
            <button
              className="btn btn-primary"
              disabled={busy}
              onClick={() => onAcknowledge(folder.badge!.issue_id, undefined, "已标记为处理完成")}
            >
              标记已处理
            </button>
          </>
        )}
        {folder.status === "ready" && !folder.badge && (
          <button className="btn" onClick={onClose}>
            关闭
          </button>
        )}
      </div>
    </aside>
  );
}
