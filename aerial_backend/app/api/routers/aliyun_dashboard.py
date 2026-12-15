"""阿里云下载看板用的接口：把/folders-ready、/folders-pending、issue事件这
三份数据在后端拼成一份"每个文件夹该显示红/黄/绿哪个状态+要不要带问题角标"
的现成结构，前端只管渲染，不自己判断颜色/严重程度——跟/folders-ready那边
"稳定期阈值不能在两个地方各算一份"是同一个原则(见aliyun_status.py模块
docstring)，颜色/角标判断规则也只写这一处。

2026-12-15跟用户brainstorm出来的设计：
  - 红(invalid_name)：文件夹名不符合规范，从没被成功下载过，需要改云端
    文件夹名(见/fix-folder-name)
  - 黄(pending)：云端内容还在累计稳定心跳，没到AERIAL_ALIYUN_STABILITY_
    SCANS_REQUIRED次，可以用现成的/aliyun/urgent-download跳过等待
  - 绿(ready)：已下载入库；如果入库之后又出过问题(重复上传/文件被删/
    本地文件丢失)，整行还是绿色，只在路径旁边加一个角标——命名错误(从没
    下载成功过)和"已经下载过、后来出了点状况"是性质完全不同的两件事，
    不该共用同一个"红色=出事了"语义，角标的颜色单独按issue_type的严重
    程度决定（方案B，见跟用户的讨论）
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routers.aliyun_status import (
    _FOLDERS_PENDING_QUERY,
    _FOLDERS_READY_QUERY,
    _local_path_for,
)
from app.config import settings
from app.db import get_session
from app.models import AliyunSyncEvent
from app.services.aliyun_sync import ALIYUN_SCAN_INTERVAL_HOURS, _build_cli
from app.services.session_naming import SESSION_FOLDER_RE, diagnose_session_folder_name

from pds_sync.core import PdsError, list_drives

router = APIRouter(prefix="/aliyun", tags=["aliyun"])


# 只给没被忽略过的issue配一条展示用的文案，忽略过的(acknowledged_at不为
# NULL)不会被_BADGE_QUERY选中，不会走到这里。label/detail只写这一份，
# 前端不自己拼中文——避免跟后端判断逻辑长成两份、后续改一处忘改另一处
# (这个代码库里反复踩过这个坑，见session_naming.py/aliyun_status.py的
# 模块docstring)。
def _issue_label_and_detail(issue_type: str, videos: list[dict[str, Any]] | None) -> tuple[str, str, str]:
    """返回(label, severity, detail)。severity给前端决定角标颜色用：
    'warn'=告警(不阻塞，知会一下)，'crit'=需要人判断要不要处理。"""
    videos = videos or []
    if issue_type == "reupload_after_complete":
        return (
            "宣贯提醒",
            "warn",
            f"文件夹早就判定完成很久之后又有新上传(本次涉及{len(videos)}个文件)，"
            "不是刚传完接着补传，更可能是上传习惯问题，建议找上传者确认",
        )
    if issue_type == "reupload_after_urgent_download":
        return (
            "紧急下载后又传了",
            "warn",
            f"这个文件夹是靠紧急下载直接入库的，没走满稳定期；入库后又有新文件上传"
            f"(本次涉及{len(videos)}个文件)，很可能当时抓到的是一份不完整的数据，建议核实",
        )
    if issue_type == "file_deleted":
        names = "、".join(str(v.get("name")) for v in videos[:10]) or "(文件名对比不出来)"
        return ("云端文件被删", "warn", f"云端检测到文件被删除：{names}，需要确认是否为预期操作")
    if issue_type == "local_files_missing":
        names = "、".join(str(v.get("name")) for v in videos[:10]) or "(文件名对比不出来)"
        return (
            "本地文件丢失",
            "crit",
            f"云端完好，但本地磁盘上检测不到：{names}，可能是误删，也可能是重复上传后主动清理，"
            "需要人工决定重新下载还是忽略",
        )
    return (issue_type, "warn", "未知问题类型")


_INVALID_NAME_QUERY = text("""
    SELECT DISTINCT ON (cloud_folder_id)
        id, cloud_folder_id, cloud_folder_path, videos, created_at
    FROM aliyun_sync_events
    WHERE event_type = 'issue' AND issue_type = 'invalid_session_name'
        AND acknowledged_at IS NULL
        -- 一旦这个cloud_folder_id在aliyun_folder_scans里出现过，说明改名
        -- 已经生效、心跳已经把它当成合法会话文件夹收进来了，不该再显示成红色
        AND cloud_folder_id NOT IN (SELECT DISTINCT cloud_folder_id FROM aliyun_folder_scans)
    ORDER BY cloud_folder_id, created_at DESC
""")

_READY_BADGE_QUERY = text("""
    SELECT DISTINCT ON (cloud_folder_id)
        cloud_folder_id, id, issue_type, videos, created_at
    FROM aliyun_sync_events
    WHERE event_type = 'issue'
        AND issue_type IN (
            'reupload_after_complete', 'reupload_after_urgent_download',
            'file_deleted', 'local_files_missing'
        )
        AND acknowledged_at IS NULL
    ORDER BY cloud_folder_id, created_at DESC
""")


@router.get("/dashboard")
async def get_dashboard(session: AsyncSession = Depends(get_session)):
    stable_hours_threshold = settings.aliyun_stability_scans_required * ALIYUN_SCAN_INTERVAL_HOURS
    required_scans = settings.aliyun_stability_scans_required

    folders: list[dict[str, Any]] = []

    invalid_rows = (await session.execute(_INVALID_NAME_QUERY)).mappings().all()
    for r in invalid_rows:
        videos = r["videos"] or []
        current_name = videos[0].get("name") if videos else None
        folders.append({
            "status": "invalid_name",
            "cloud_folder_id": r["cloud_folder_id"],
            "cloud_folder_path": r["cloud_folder_path"],
            "current_name": current_name,
            # 诊断直接复用diagnose_session_folder_name，跟实际拦截下载时
            # 用的是同一个函数，不会出现"诊断说没问题但其实还是被拒绝"
            "diagnosis": diagnose_session_folder_name(current_name) if current_name else [],
            "reported_at": r["created_at"],
            "badge": None,
        })

    pending_rows = (await session.execute(_FOLDERS_PENDING_QUERY)).mappings().all()
    for r in pending_rows:
        stable_hours = r["stable_hours"]
        stable_scans = (
            min(required_scans, int(stable_hours // ALIYUN_SCAN_INTERVAL_HOURS))
            if stable_hours is not None else 0
        )
        folders.append({
            "status": "pending",
            "cloud_folder_id": r["cloud_folder_id"],
            "cloud_folder_path": r["cloud_folder_path"],
            "stable_hours": round(stable_hours, 1) if stable_hours is not None else None,
            "stable_scans": stable_scans,
            "required_scans": required_scans,
            "badge": None,
        })

    badge_rows = (await session.execute(_READY_BADGE_QUERY)).mappings().all()
    badges_by_folder = {r["cloud_folder_id"]: r for r in badge_rows}

    ready_rows = (await session.execute(_FOLDERS_READY_QUERY, {"stable_hours": stable_hours_threshold})).mappings().all()
    for r in ready_rows:
        badge_row = badges_by_folder.get(r["cloud_folder_id"])
        badge = None
        if badge_row is not None:
            label, severity, detail = _issue_label_and_detail(badge_row["issue_type"], badge_row["videos"])
            badge = {
                "issue_id": badge_row["id"],
                "issue_type": badge_row["issue_type"],
                "severity": severity,
                "label": label,
                "detail": detail,
                "created_at": badge_row["created_at"],
            }
        folders.append({
            "status": "ready",
            "cloud_folder_id": r["cloud_folder_id"],
            "cloud_folder_path": r["cloud_folder_path"],
            "local_path": _local_path_for(r["cloud_folder_path"]),
            "ready_at": r["ready_at"],
            "file_count": r["file_count"],
            "badge": badge,
        })

    return {"stable_hours_threshold": stable_hours_threshold, "required_scans": required_scans, "folders": folders}


class FixFolderNameRequest(BaseModel):
    cloud_folder_id: str
    new_name: str


def _resolve_drive_id(cli: Any, cloud_folder_id: str) -> str:
    """给cloud_folder_id配对出它所在的drive_id——这张表目前没存issue事件
    对应的drive_id(2026-12-15最初打算让人工填，后来实测生产配置
    AERIAL_ALIYUN_SPACES=["personal","team","enterprise"]虽然列了3个空间，
    但2026-12-16查生产日志`[aliyun] 扫描完成: drive_count=1`——实际只有1个
    drive在用，3选1的穷举成本低到可以直接自动做，不用再让人去阿里云控制台
    确认这个值)。

    跟urgent_download.py的resolve_at_root同一个思路，但那边是按名字在根
    目录下resolve-path(找不到新文件夹)，这里反过来：已经知道file_id，
    只是不知道它属于哪个drive，所以用get-file逐个drive去试，能查到
    (不报错)的那个就是对的。是同步阻塞调用，调用方要丢进线程池。"""
    drives = list_drives(cli, settings.aliyun_spaces)
    for drive in drives:
        drive_id = str(drive.get("drive_id") or "")
        if not drive_id:
            continue
        try:
            cli.pds(["get-file", "--drive-id", drive_id, "--file-id", cloud_folder_id])
        except PdsError:
            continue
        return drive_id
    raise PdsError(f"在配置的{len(drives)}个drive里都找不到file_id={cloud_folder_id}")


@router.post("/fix-folder-name")
async def fix_folder_name(payload: FixFolderNameRequest, session: AsyncSession = Depends(get_session)):
    """把云端文件夹改名改成符合SESSION_FOLDER_RE规范的名字。drive_id不用
    人工填，后端自动在配置的几个空间里probe出来，见_resolve_drive_id。

    改名调用的是aliyun pds update-file(跟pds-drive-sync里其余下载逻辑一样，
    走同一个CLI二进制)，不是pds_sync.core里现成的函数——那边没有包装这个
    操作。校验new_name跟urgent_download那边完全一样的正则，防止往CLI参数
    里塞进奇怪的东西。

    改名生效后云端这边的名字已经对了，但这张表里对应的invalid_session_name
    issue要等下一次心跳(最长6小时)扫到新名字才会真的从"红色"列表里消失——
    这里先把这条issue标记为已忽略，让看板立刻不再显示它，避免用户以为
    改名没生效。如果改名其实失败了(比如file_id不存在)，不会误标记——只有
    CLI调用成功返回才会走到这一步。"""
    if SESSION_FOLDER_RE.match(payload.new_name) is None:
        raise HTTPException(
            status_code=422,
            detail=f"新名字格式不对: {payload.new_name}，应为 city_site_drone_height_person_date",
        )

    cli = _build_cli()
    try:
        drive_id = await asyncio.to_thread(_resolve_drive_id, cli, payload.cloud_folder_id)
        await asyncio.to_thread(
            cli.pds,
            [
                "update-file",
                "--drive-id", drive_id,
                "--file-id", payload.cloud_folder_id,
                "--name", payload.new_name,
            ],
        )
    except Exception as exc:  # noqa: BLE001  CLI失败原因多种多样(file_id不存在/网络)，原样透出给前端展示
        raise HTTPException(status_code=502, detail=f"调用阿里云CLI改名失败：{exc}") from exc

    result = await session.execute(
        select(AliyunSyncEvent)
        .where(AliyunSyncEvent.cloud_folder_id == payload.cloud_folder_id)
        .where(AliyunSyncEvent.event_type == "issue")
        .where(AliyunSyncEvent.issue_type == "invalid_session_name")
        .where(AliyunSyncEvent.acknowledged_at.is_(None))
        .order_by(AliyunSyncEvent.created_at.desc())
        .limit(1)
    )
    issue = result.scalar_one_or_none()
    if issue is not None:
        issue.acknowledged_at = datetime.now(timezone.utc)
        issue.acknowledged_note = f"已改名为 {payload.new_name}，等待下次心跳重新识别"
        await session.commit()

    return {
        "status": "renamed",
        "new_name": payload.new_name,
        "message": "云端文件夹名已改好，下次心跳(最长6小时)会重新识别为合法会话文件夹",
    }


class AcknowledgeIssueRequest(BaseModel):
    note: str | None = None


@router.post("/issues/{issue_id}/acknowledge")
async def acknowledge_issue(issue_id: int, payload: AcknowledgeIssueRequest, session: AsyncSession = Depends(get_session)):
    """人工确认一条issue不用再管了——"标记已处理"(重复上传/云端文件被删)
    和"忽略"(本地文件丢失)在前端是两个文案，但都是这同一个动作：把
    acknowledged_at打上。local_files_missing那条额外有去重效果，见
    services/aliyun_sync.py的_handle_local_files_missing："这批具体缺的
    文件"被忽略过之后，只要缺的还是同一批，不会再重复报警+发飞书；文件
    集合变了会重新报，不受这次忽略影响。"""
    issue = await session.get(AliyunSyncEvent, issue_id)
    if issue is None or issue.event_type != "issue":
        raise HTTPException(status_code=404, detail=f"issue不存在: {issue_id}")
    issue.acknowledged_at = datetime.now(timezone.utc)
    issue.acknowledged_note = payload.note
    await session.commit()
    return {"status": "acknowledged", "issue_id": issue_id}
