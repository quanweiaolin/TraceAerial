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

from pds_sync.core import ITEM_PROJECTION, PdsError, _paginate, list_drives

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
    if issue_type == "pending_folder_vanished":
        return (
            "疑似彻底丢失",
            "crit",
            "这个文件夹还没走完稳定期、从没下载成功过，现在整个从云端消失了——"
            "这份内容从来没有被保存下来过，需要人工确认是不是真的丢了",
        )
    if issue_type == "local_files_missing":
        names = "、".join(str(v.get("name")) for v in videos[:10]) or "(文件名对比不出来)"
        return (
            "本地文件丢失",
            "crit",
            f"云端完好，但本地磁盘上检测不到：{names}，可能是误删，也可能是重复上传后主动清理，"
            "需要人工决定重新下载还是忽略",
        )
    return (issue_type, "warn", "未知问题类型")


# 2026-12-16加：改名成功后acknowledge用这个固定前缀打note(见fix_folder_name)，
# 跟人工手动点"忽略"区分开——都会把acknowledged_at打上，但语义不一样：改名
# 是"马上就不是invalid_name了，等心跳确认"，忽略是"就不管这个文件夹了，
# 但还能随时重新监控/改名"。只用字符串前缀区分，不新加列，这张表的note本来
# 就是给人看的自由文本，没必要为这一个区分单独建字段。
_RENAMED_ACK_NOTE_PREFIX = "已改名为 "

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

# 人工手动"忽略"过的命名错误文件夹——跟上面_INVALID_NAME_QUERY互斥(这张表
# 的acknowledged_at一个是NULL一个不是)，前端单独一个"已忽略"状态展示，
# 不是直接从看板消失(2026-12-16根用户要求：网盘上很多东西本身就不需要
# 下载，忽略之后应该还能看到、还能随时重新监控或改名)。改名acknowledge
# 用的note固定以_RENAMED_ACK_NOTE_PREFIX开头，这里用NOT LIKE排除掉，
# 不然刚改完名、还没等到下次心跳确认的那个窗口期会被误判成"已忽略"。
_IGNORED_NAME_QUERY = text("""
    SELECT DISTINCT ON (cloud_folder_id)
        id, cloud_folder_id, cloud_folder_path, videos, created_at, acknowledged_note
    FROM aliyun_sync_events
    WHERE event_type = 'issue' AND issue_type = 'invalid_session_name'
        AND acknowledged_at IS NOT NULL
        AND (acknowledged_note IS NULL OR acknowledged_note NOT LIKE :renamed_prefix)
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
            'local_files_missing'
        )
        AND acknowledged_at IS NULL
    ORDER BY cloud_folder_id, created_at DESC
""")

# 2026-12-16加：pending(还没判定完成下载)的文件夹专用的角标查询，目前
# 只有一种issue_type(pending_folder_vanished)，跟_READY_BADGE_QUERY分开
# 写是因为两边关注的issue_type集合完全不重叠，合成一个查询反而要多传
# 一堆不需要的issue_type进去，没有共享的价值。
_PENDING_BADGE_QUERY = text("""
    SELECT DISTINCT ON (cloud_folder_id)
        cloud_folder_id, id, issue_type, videos, created_at
    FROM aliyun_sync_events
    WHERE event_type = 'issue'
        AND issue_type IN ('pending_folder_vanished')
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
            # 2026-12-16加：给前端"忽略"按钮用，复用通用的/issues/{id}/acknowledge，
            # 不需要单独开一个忽略接口
            "issue_id": r["id"],
            "badge": None,
        })

    ignored_rows = (
        await session.execute(_IGNORED_NAME_QUERY, {"renamed_prefix": f"{_RENAMED_ACK_NOTE_PREFIX}%"})
    ).mappings().all()
    for r in ignored_rows:
        videos = r["videos"] or []
        current_name = videos[0].get("name") if videos else None
        folders.append({
            "status": "ignored",
            "cloud_folder_id": r["cloud_folder_id"],
            "cloud_folder_path": r["cloud_folder_path"],
            "current_name": current_name,
            "diagnosis": diagnose_session_folder_name(current_name) if current_name else [],
            "reported_at": r["created_at"],
            "ignore_issue_id": r["id"],
            "ignore_note": r["acknowledged_note"],
            "badge": None,
        })

    pending_badge_rows = (await session.execute(_PENDING_BADGE_QUERY)).mappings().all()
    pending_badges_by_folder = {r["cloud_folder_id"]: r for r in pending_badge_rows}

    pending_rows = (await session.execute(_FOLDERS_PENDING_QUERY)).mappings().all()
    for r in pending_rows:
        stable_hours = r["stable_hours"]
        stable_scans = (
            min(required_scans, int(stable_hours // ALIYUN_SCAN_INTERVAL_HOURS))
            if stable_hours is not None else 0
        )
        pending_badge_row = pending_badges_by_folder.get(r["cloud_folder_id"])
        pending_badge = None
        if pending_badge_row is not None:
            label, severity, detail = _issue_label_and_detail(
                pending_badge_row["issue_type"], pending_badge_row["videos"]
            )
            pending_badge = {
                "issue_id": pending_badge_row["id"],
                "issue_type": pending_badge_row["issue_type"],
                "severity": severity,
                "label": label,
                "detail": detail,
                "created_at": pending_badge_row["created_at"],
            }
        # 2026-12-16加：疑似彻底丢失的文件夹不再归到"监控中"(pending)——
        # 这种文件夹云端已经没了，"紧急下载"这个动作对它完全没有意义(没有
        # 云端内容可下载)，继续显示"监控中"+"紧急下载"按钮会误导人去点一个
        # 注定失败的操作。单独给一个status="vanished"，前端据此不展示
        # 紧急下载相关的UI，只给"忽略"。
        folders.append({
            "status": "vanished" if pending_badge is not None else "pending",
            "cloud_folder_id": r["cloud_folder_id"],
            "cloud_folder_path": r["cloud_folder_path"],
            "stable_hours": round(stable_hours, 1) if stable_hours is not None else None,
            "stable_scans": stable_scans,
            "required_scans": required_scans,
            "badge": pending_badge,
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

    # 2026-12-17加：网盘用量——list_drives本来就带total_size/used_size，
    # 跟_resolve_drive_id同一个"账号下只有1个drive"的前提，不用额外探测。
    # 阿里云API调用失败(网络抖动/CLI超时)不该把整个看板拖垮，拿不到就
    # 返回null，前端对应不渲染这个进度条，不是报错。
    storage = None
    try:
        cli = _build_cli()
        drives = await asyncio.to_thread(list_drives, cli, settings.aliyun_spaces)
        if len(drives) == 1:
            total_size = drives[0].get("total_size")
            used_size = drives[0].get("used_size")
            if isinstance(total_size, (int, float)) and total_size > 0 and isinstance(used_size, (int, float)):
                storage = {
                    "used_size": used_size,
                    "total_size": total_size,
                    "percent": round(used_size / total_size * 100, 1),
                }
    except Exception:  # noqa: BLE001
        storage = None

    return {
        "stable_hours_threshold": stable_hours_threshold,
        "required_scans": required_scans,
        "folders": folders,
        "storage": storage,
    }


class FixFolderNameRequest(BaseModel):
    cloud_folder_id: str
    new_name: str


def _resolve_drive_id(cli: Any, cloud_folder_id: str) -> str:
    """给cloud_folder_id配对出它所在的drive_id——这张表目前没存issue事件
    对应的drive_id。2026-12-16用户直接查了账号真实情况确认：
    AERIAL_ALIYUN_SPACES虽然配了personal/team/enterprise三个空间，这个
    阿里云企业账号下personal/team压根没有对应的drive，固定只有1个
    space_type='enterprise'的drive(drive_id='2')，不是"漏扫了什么"，是
    账号的真实结构。既然确定不存在"同一个file_id可能分属多个drive"这种
    歧义，没必要再对每个drive挨个调get-file去probe验证——list_drives()
    本身已经是权威来源，只有1个结果就直接用。

    如果以后这个账号真的多了第二个drive(目前没有迹象)，这里会直接报错
    (不会猜)，需要人工决定cloud_folder_id具体属于哪个——到那时候再加回
    按file_id探测的逻辑，不要在只有1个drive的现状下为可能性做提前优化。
    是同步阻塞调用，调用方要丢进线程池。"""
    drives = list_drives(cli, settings.aliyun_spaces)
    if len(drives) != 1:
        raise PdsError(
            f"预期账号下只有1个drive，实际找到{len(drives)}个，没法自动判断"
            f"file_id={cloud_folder_id}属于哪一个，需要人工确认"
        )
    drive_id = str(drives[0].get("drive_id") or "")
    if not drive_id:
        raise PdsError("list_drives返回的drive信息里没有drive_id字段")
    return drive_id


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

    # 2026-12-16修：原来只acknowledge最新一条(.limit(1))，但_report_invalid_
    # session_name只在新名字跟上一次报告的名字完全相同时才去重插入——同一个
    # cloud_folder_id如果被改错过不止一次(比如连续改了两次都不合规范)，会
    # 堆出好几条未acknowledge的记录。只标最新一条的话，_INVALID_NAME_QUERY
    # 的DISTINCT ON会在这条被忽略后露出下一条更老的未acknowledge记录，改名
    # 成功之后看板上这个文件夹还是会显示"命名错误"(红色)，跟这个接口自己的
    # 文档意图("让看板立刻不再显示它，避免用户以为改名没生效")直接矛盾。
    # 改成把这个cloud_folder_id下全部未acknowledge的invalid_session_name
    # 记录一次性标掉，不止最新一条。
    result = await session.execute(
        select(AliyunSyncEvent)
        .where(AliyunSyncEvent.cloud_folder_id == payload.cloud_folder_id)
        .where(AliyunSyncEvent.event_type == "issue")
        .where(AliyunSyncEvent.issue_type == "invalid_session_name")
        .where(AliyunSyncEvent.acknowledged_at.is_(None))
    )
    issues = result.scalars().all()
    if issues:
        now = datetime.now(timezone.utc)
        for issue in issues:
            issue.acknowledged_at = now
            issue.acknowledged_note = f"{_RENAMED_ACK_NOTE_PREFIX}{payload.new_name}，等待下次心跳重新识别"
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


@router.post("/issues/{issue_id}/reopen")
async def reopen_issue(issue_id: int, session: AsyncSession = Depends(get_session)):
    """跟acknowledge反过来：把acknowledged_at/acknowledged_note清空，issue
    重新变成"未处理"状态。2026-12-16加，专门给"已忽略"的命名错误文件夹用——
    忽略不是永久的，用户随时可能改主意想重新监控/改名这个文件夹。只清这
    两个字段，不改videos/cloud_folder_id等其他字段，重新打开后这条issue
    会重新出现在对应的_INVALID_NAME_QUERY之类的"未处理"查询里。"""
    issue = await session.get(AliyunSyncEvent, issue_id)
    if issue is None or issue.event_type != "issue":
        raise HTTPException(status_code=404, detail=f"issue不存在: {issue_id}")
    issue.acknowledged_at = None
    issue.acknowledged_note = None
    await session.commit()
    return {"status": "reopened", "issue_id": issue_id}


@router.get("/folders/children")
async def list_folder_children(cloud_folder_id: str):
    """列出cloud_folder_id下的直接子内容(文件夹+文件都列)——给看板的文件夹
    树形展开功能用。2026-12-16最初跟用户确认"只展开到子文件夹层级"，后来
    实测发现Mini/Air系列机型的会话文件夹本身直接装文件、没有子文件夹(见
    aliyun_sync.py模块docstring)，这种情况下"只列文件夹"会导致点开什么
    都看不到(显示"没有子文件夹"但其实一堆文件就在里面)——所以这版把文件
    也列出来，文件夹和文件分开返回，前端分别渲染(文件夹可以继续点开，
    文件是叶子节点，只展示名字+大小)。复用_resolve_drive_id拿drive_id、
    复用pds_sync.core现成的_paginate+ITEM_PROJECTION做翻页列目录，跟
    inventory_drive扫全量用的是同一套底层调用，只是这里只探一层、不递归。
    前端自己决定点开哪个子文件夹再调一次这个接口(懒加载，不是一次性把
    整棵树拉回来——有的location底下文件夹很多，没必要主动去探测没点开
    过的那部分)。"""
    cli = _build_cli()
    try:
        drive_id = await asyncio.to_thread(_resolve_drive_id, cli, cloud_folder_id)
        items = await asyncio.to_thread(
            _paginate,
            cli,
            [
                "list-file",
                "--drive-id", drive_id,
                "--parent-file-id", cloud_folder_id,
                "--limit", "100",
                "--cli-query", ITEM_PROJECTION,
            ],
        )
    except Exception as exc:  # noqa: BLE001
        # 2026-12-16加：这个file_id在阿里云那边真的查不到(被删/被覆盖)是
        # 生产环境里常见、预期内的情况(尤其是pending_folder_vanished那批)，
        # 不是真的调用出错——给个干净的提示，不是把CLI原始报错(一长串
        # SDKError堆栈)糊给用户看。只识别这一种明确的"not found"错误码，
        # 其他错误(网络/鉴权/超时等)照样原样透出，不要连真正的故障都吞掉。
        if "NotFound.ParentFileId" in str(exc) or "NotFound.File" in str(exc):
            raise HTTPException(status_code=404, detail="云上无对应文件夹(可能已被删除或覆盖)") from exc
        raise HTTPException(status_code=502, detail=f"调用阿里云CLI列目录失败：{exc}") from exc

    folders = [
        {"file_id": str(it.get("file_id") or ""), "name": str(it.get("name") or "")}
        for it in items
        if it.get("type") == "folder"
    ]
    files = [
        {
            "file_id": str(it.get("file_id") or ""),
            "name": str(it.get("name") or ""),
            "size": it.get("size"),
        }
        for it in items
        if it.get("type") != "folder"
    ]
    return {"cloud_folder_id": cloud_folder_id, "children": folders, "files": files}
