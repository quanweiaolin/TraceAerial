"""一次性脚本：读`scripts/visual_filter_ads_locations.py`算出来、存成JSON的
结果快照，写进数据库——只做DB写入，不碰ffmpeg/SIFT，秒级完成。

背景：`visual_filter_ads_locations.py`那边的抽帧+SIFT比对在production机子
上(2026-12-10负载极不稳定，80核机器load average经常200+)可能要跑好几个
小时，而"要不要把这批结果写进数据库"是个需要人先review一遍再决定的事——
不该因为"确认要写库"就逼着重新跑一遍那个慢流程，机器负载还不稳定，重跑
一遍结果都不一定完全一样。所以拆成两步：慢脚本只负责算+存JSON快照，这个
脚本负责读快照、写库，两者独立，想什么时候写、写几次都行。

对每个location的JSON记录做的事：
1. `groups`里`round_no==1`的那一组：site就是这个location自己的site(没有
   新建)，把锚点帧路径写进`Location.representative_frames`，锚点视频
   sha256写进`Location.representative_video_sha256`(2026-12-10补，之前
   漏写了这个关联，只存了图片路径、没存是哪条视频抽的)，这一组全部
   成员(不只是锚点)标`Video.location_id_definite=True`。
2. `round_no>1`的每一组：新建一个`Location`(site是JSON里已经算好的名字，
   比如`ADS_YL_13_1a`)，`representative_frames`/`representative_video_
   sha256`同上设好，这一组的视频`location_id`改指过去，同样标
   `location_id_definite=True`，写一条`location_change_history`记录。
3. `unstable_sha256`列的视频：`location_id`清空，写一条`location_change_
   history`记录，理由是"visual_stable=False"。
4. 一个location新建的子location数超过`FRAGMENT_ALERT_THRESHOLD`(跟慢
   脚本同一个阈值)，发一条飞书提醒——这个提醒延后到真正写库这一步才发，
   不是算完dry-run就发，避免每次dry-run都刷屏。

`residual_sha256`(最终没法自动分组、原样留着的)不需要做任何事，JSON里
存着只是给人看。

2026-12-10加两条(跟人确认过的设计约束)：
- 锚点帧不再直接用JSON里`anchor_frames`指向的那个临时抽帧目录
  (`/tmp/visual_filter_ads_frames_xxx/`)——那个目录是慢脚本的工作目录，
  不保证一直存在(重启/例行清理会被清空)。这里改成先把三帧拷贝到持久盘
  `FRAMES_STORAGE_DIR`下，用拷贝后的路径写`representative_frames`，
  "location_id一旦定案就不该再变"这个承诺才站得住——不然悬空引用了，
  "锁定"的锚点其实没有真正留住。
- 新加`Video.location_id_definite`字段(见add_video_location_id_definite_
  column.sql)：这次apply确认进某个location的全部成员(不只是锚点，含
  超时保守保留的那些)都标`True`，语义是"这条视频在这个location_id下的
  归属已经视觉确认过、定案了，以后任何批量重跑/补漏扫描都不该再动它"。
  游离/残留的视频不标(还没定案，可能还要再处理)；排除出聚类
  (visual_stable=False)的也不标(已经没有location_id了，无所谓定不定)。

用法：
    uv run python scripts/apply_visual_filter_results.py \
        --results-file /tmp/visual_filter_ads_frames_xxx/results.json
    # 不加--apply是dry-run，只打印将要做的DB变更摘要，确认没问题再加
    # --apply正式写
    #     uv run python scripts/apply_visual_filter_results.py --results-file ... --apply
"""
import argparse
import asyncio
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import SessionContext  # noqa: E402
from app.models import Location, Video  # noqa: E402
from app.services.location_history import record_change  # noqa: E402
from app.services.notifier import send_feishu_message  # noqa: E402

PREFIX_LOCATION_CLUSTERING = "【地点聚类】"
FRAGMENT_ALERT_THRESHOLD = 5  # 跟visual_filter_ads_locations.py同一个数字

# 持久存representative_frames的地方——不能用/tmp(慢脚本的抽帧工作目录，
# 重启/例行清理会被清空)，也不能用根分区(/，7T盘只剩79G，见2026-12-10
# 生产端磁盘排查)。/mnt/Expansion2是本地盘(非NAS，不受网络链路影响)，
# 15T可用，之前跟人确认过临时先用这里，等跟NAS管理同学对齐后再统一挪
# 到NAS盘(到时候只改这一个常量)。
FRAMES_STORAGE_DIR = Path("/mnt/Expansion2/location_representative_frames")


def _persist_frames(anchor_frames: dict[str, str], site: str) -> dict[str, str] | None:
    """把临时目录里的锚点三帧拷贝到持久盘，返回拷贝后的路径字典；
    源文件已经不在了(比如隔了很久才--apply，/tmp被清过)就返回None，
    调用方要能处理"这次没法持久化锚点帧"的情况，不能硬塞一个悬空路径
    进数据库。"""
    dest_dir = FRAMES_STORAGE_DIR / site
    dest_dir.mkdir(parents=True, exist_ok=True)
    persisted = {}
    for position, src_path in anchor_frames.items():
        src = Path(src_path)
        if not src.is_file():
            print(f"    ⚠️ 锚点帧源文件已经不存在: {src_path}，没法持久化这一帧")
            return None
        dest = dest_dir / f"{position}{src.suffix}"
        shutil.copy2(src, dest)
        persisted[position] = str(dest)
    return persisted


async def main(results_file: str, apply: bool) -> None:
    data = json.loads(Path(results_file).read_text())
    print(f"快照生成时间: {data['generated_at']}，scope={data['scope']}")
    print(f"待写入location数: {len(data['locations'])}")

    # 2026-12-10加：写库前先按"流失占比"从高到低打印一遍缺口摘要——每条
    # 视频的location_id变更本身已经靠下面的record_change(location_change_
    # history.old_value)留痕，等于天然的备份；这里额外加的是"看得见"：
    # 一眼看出哪些location这一轮变动最大，方便决定要不要先核实再--apply，
    # 不用等commit完了再去数据库里反查
    drift_rows = []
    for loc_payload in data["locations"]:
        total = (
            len(loc_payload["residual_sha256"]) + len(loc_payload["unstable_sha256"])
            + sum(len(g["member_sha256"]) for g in loc_payload["groups"])
        )
        moved = sum(len(g["member_sha256"]) for g in loc_payload["groups"] if g["round_no"] > 1)
        unstable_n = len(loc_payload["unstable_sha256"])
        ratio = (moved + unstable_n) / total if total else 0.0
        if moved or unstable_n:
            drift_rows.append((ratio, loc_payload["original_site"], total, moved, unstable_n, len(loc_payload["groups"]) - 1))
    if drift_rows:
        drift_rows.sort(key=lambda row: row[0], reverse=True)
        print("\n流失占比从高到低(只列有变动的location)：")
        for ratio, site, total, moved, unstable_n, n_new in drift_rows:
            print(
                f"    [{site}] 共{total}条，拆出{moved}条到{n_new}个新location，"
                f"排除{unstable_n}条(visual_stable=False)，流失占比{ratio:.0%}"
            )
        print()

    total_new_groups = 0
    total_moved = 0
    total_unstable = 0

    async with SessionContext() as session:
        for loc_payload in data["locations"]:
            loc = await session.get(Location, loc_payload["original_location_id"])
            if loc is None:
                print(
                    f"⚠️ [{loc_payload['original_site']}] location_id="
                    f"{loc_payload['original_location_id']}已经不存在(可能被别的操作删了/改了)，"
                    f"跳过这个location的全部变更，需要人工看"
                )
                continue

            unstable_sha256 = loc_payload["unstable_sha256"]
            if unstable_sha256:
                total_unstable += len(unstable_sha256)
                print(f"[{loc.site}] {len(unstable_sha256)}条visual_stable=False，{'将' if apply else '会'}清空location_id")
                if apply:
                    for sha256_hex in unstable_sha256:
                        video = await session.get(Video, bytes.fromhex(sha256_hex))
                        if video is None:
                            print(f"    ⚠️ 视频{sha256_hex}已经不存在，跳过")
                            continue
                        record_change(
                            session,
                            entity_type="video",
                            entity_id=sha256_hex,
                            field_name="location_id",
                            old_value=str(video.location_id),
                            new_value=None,
                            changed_by=None,
                            reason=(
                                "apply_visual_filter_results.py: 首/中/尾三帧互相对不上"
                                f"(visual_stable=False)，等同is_stable=False处理，排除出聚类；"
                                f"抽帧留存于{data['frames_dir']}"
                            ),
                        )
                        video.location_id = None
                        video.visual_stable = False

            new_group_sites: list[str] = []
            for group in loc_payload["groups"]:
                if group["round_no"] == 1:
                    anchor_sha256 = bytes.fromhex(group["anchor_sha256"])
                    anchor_video = await session.get(Video, anchor_sha256)
                    if anchor_video is not None:
                        anchor_video.visual_stable = True
                    if apply:
                        persisted = _persist_frames(group["anchor_frames"], loc.site)
                        if persisted is not None:
                            loc.representative_frames = persisted
                            loc.representative_video_sha256 = anchor_sha256
                        for sha256_hex in group["member_sha256"]:
                            video = await session.get(Video, bytes.fromhex(sha256_hex))
                            if video is not None:
                                video.location_id_definite = True
                    continue

                new_site = group["site"]
                new_group_sites.append(new_site)
                total_new_groups += 1
                total_moved += len(group["member_sha256"])
                print(f"[{loc.site}] -> 新建location {new_site}，{len(group['member_sha256'])}条")
                if apply:
                    anchor_sha256 = bytes.fromhex(group["anchor_sha256"])
                    persisted = _persist_frames(group["anchor_frames"], new_site)
                    new_location = Location(
                        city=loc_payload["city"], site=new_site,
                        threshold_meters=loc_payload["threshold_meters"],
                        representative_frames=persisted,
                        representative_video_sha256=anchor_sha256 if persisted is not None else None,
                    )
                    session.add(new_location)
                    await session.flush()
                    for sha256_hex in group["member_sha256"]:
                        video = await session.get(Video, bytes.fromhex(sha256_hex))
                        if video is None:
                            print(f"    ⚠️ 视频{sha256_hex}已经不存在，跳过")
                            continue
                        old_location_id = video.location_id
                        record_change(
                            session,
                            entity_type="video",
                            entity_id=sha256_hex,
                            field_name="location_id",
                            old_value=str(old_location_id),
                            new_value=str(new_location.id),
                            changed_by=None,
                            reason=(
                                f"apply_visual_filter_results.py: 跟{loc.site}的锚点视觉不一致，"
                                f"重新分到{new_site}；抽帧留存于{data['frames_dir']}"
                            ),
                        )
                        video.location_id = new_location.id
                        video.location_id_definite = True
                        if video.sha256 == anchor_sha256:
                            video.visual_stable = True

            if len(new_group_sites) > FRAGMENT_ALERT_THRESHOLD:
                alert_text = (
                    f"{PREFIX_LOCATION_CLUSTERING} {loc.site} 下视觉拆分出"
                    f"{len(new_group_sites)}个子地点，超过{FRAGMENT_ALERT_THRESHOLD}个，"
                    f"建议人工核实：{', '.join(new_group_sites)}"
                )
                print(f"    ⚠️ {alert_text}")
                if apply:
                    await send_feishu_message(alert_text)

        if apply:
            await session.commit()
            print(
                f"\n已写入数据库(--apply)：新建{total_new_groups}个location，"
                f"挪动{total_moved}条视频，{total_unstable}条判定visual_stable=False并清空location_id"
            )
        else:
            print(
                f"\n这是dry-run，会新建{total_new_groups}个location、挪动{total_moved}条视频、"
                f"{total_unstable}条判定visual_stable=False，确认没问题后加 --apply 重新跑一遍"
                f"(这一遍是秒级的，放心重跑)"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--results-file", required=True, help="visual_filter_ads_locations.py生成的results.json路径")
    parser.add_argument("--apply", action="store_true", help="不加这个参数只是dry-run，确认没问题后加这个才真的写入")
    args = parser.parse_args()
    asyncio.run(main(args.results_file, args.apply))
