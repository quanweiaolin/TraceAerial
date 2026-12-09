"""一次性脚本：对`scripts/backfill_ads_legacy_locations.py`刚生成的location，
逐个做簇内视觉一致性检查，把GPS聚进来但画面对不上的视频拆出去重新分组。

背景：GPS+高度聚类(30m阈值)只保证"位置近"，不保证"画面是同一个地方"——
2026-12-09跟人确认的补充标准：一个location下的视频要同时满足(1)稳定
(2)GPS距离30m内(聚类阶段已经保证)(3)视觉上也站得住。这个脚本补第3条。

## 算法(2026-12-09第二版，比第一版多两层鲁棒性)

单纯"挑一个锚点、其余都跟它比"有两个真实风险：(a)锚点自己可能就是个
不靠谱的参考(比如抽到的三帧里有一帧其实是起飞爬升，锚点自己内部都对不
上)，拿这种锚点当基准会错杀一大片本来没问题的视频；(b)被踢出去的那批
如果是因为跨季节/跨天气/不同机型导致跟锚点对不上，而不是真的不是一个
地方，直接拆成一堆孤立的单视频location没有意义，它们之间很可能彼此是
一致的，应该重新聚成一组。

所以改成递归处理一个"待分组池"：
1. 按视频时长从长到短排序，依次尝试候选锚点。
2. 候选锚点的首/中/尾三帧先互相两两自检(同一套compare_frames+auto_accepted
   阈值)——三帧互相对不上，说明这条视频自己都不稳(可能飞到一半掉头)，
   不配当锚点，换下一个候选，但它不会被直接判死刑，还留在池子里，后面
   照样有机会被别的锚点收进去。
3. 自检通过的锚点，拿去跟池子里其余每条视频的首/中/尾三帧分别比(不是
   两两全比，O(n)不是O(n²))，3帧里任意1帧对不上就不算同组。
4. 跟锚点同组的这批，如果这是第一轮，直接留在原location不动；第二轮
   及以后每一组都新建一个location。
5. 没跟上锚点的那批("游离池")，只要还有≥2条，回到第1步重新找锚点、
   重新分组——递归下去，直到游离池空了，或者连续一轮都找不出任何能
   自检通过的锚点(整池子都不稳，放弃自动处理，原样保留、打印警告留
   给人工看)。

site命名：第二轮起新建的每一组，site=`{原site}{字母}`(比如原location是
`ADS_YL_13_1`，第一组新location叫`ADS_YL_13_1a`，第二组`ADS_YL_13_1b`，
不管这一组是1条视频还是好几条，按字母顺延)——用字母不用数字后缀，是因为
`backfill_ads_legacy_locations.py`判断"这个site是不是属于某个code家族、
该编到第几号"用的是"前缀匹配+纯数字后缀"，字母后缀不会被那套自动编号
逻辑误认成同一批GPS聚类产出的新簇，不用改现有脚本。

本脚本只做"拆分/重组"不做"跨location合并"——GPS因为飘导致一个地方被
拆成好几个独立location这种情况，交给人去Groups页面手动合并。

证据留存：不新建表，复用现有的`location_change_history`——这张表本来就是
给"字段变了、谁变的、为什么"用的，这里给每条被挪到新location的视频写一条
`field_name="location_id"`的记录，`reason`里带比对结果摘要+帧文件路径，
`changed_by`留空(脚本驱动，不是人工决策)。帧图本身留存在磁盘(不自动清理)，
`reason`只存路径引用，方便人工事后调出来看一眼而不用重新计算一遍。

复用`app/services/location_visual_match.py`的`compare_frames`(SIFT+RANSAC，
阈值内点数≥12、内点率≥0.35，跟extern/AD_pipeline_1的match_policy.
with_auto_acceptance一致，2026-12-09确认过两边口径对得上，不用改)。

只处理`backfill_ads_legacy_locations.py`这批的产出(site以`ADS_`开头)。

用法：
    uv run python scripts/visual_filter_ads_locations.py
    # 不加--apply是dry-run，打印每个location的分组结果(每组锚点是谁、
    # 成员有哪些、游离池多轮递归的情况)，确认没问题再加--apply正式写
    #     uv run python scripts/visual_filter_ads_locations.py --apply
"""
import argparse
import asyncio
import string
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from itertools import combinations  # noqa: E402

from sqlalchemy import select  # noqa: E402

from app.db import SessionContext  # noqa: E402
from app.models import Location, Video  # noqa: E402
from app.services.location_history import record_change  # noqa: E402
from app.services.location_visual_match import compare_frames  # noqa: E402
from app.services.video_metadata import probe_video  # noqa: E402

_FRAME_POSITIONS = ("first", "middle", "last")
_MAX_ROUNDS = 20  # 防御性上限，正常情况不会跑到这么多轮


def extract_frame_at(video_path: str, timestamp_seconds: float, output_path: str) -> None:
    """跟backfill_visual_match_group.py同一个小变体：加-ss定位到指定秒数，
    不改共享的生产函数`location_visual_match.extract_frame`(那个只截第一帧)。"""
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-y", "-ss", str(max(timestamp_seconds, 0.0)),
                "-i", str(video_path), "-vframes", "1", "-q:v", "2", str(output_path),
            ],
            capture_output=True, text=True, timeout=30,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise ValueError(f"截图提取失败: {exc}") from exc
    if proc.returncode != 0 or not Path(output_path).is_file():
        raise ValueError(f"截图提取失败: {proc.stderr}")


def extract_three_frames(video_path: str, frames_dir: str, tag: str) -> dict[str, str] | None:
    duration = probe_video(video_path)["duration_seconds"]
    if not duration:
        return None
    timestamps = {"first": 0.0, "middle": duration / 2, "last": max(duration - 1.0, 0.0)}
    frames: dict[str, str] = {}
    for position in _FRAME_POSITIONS:
        frame_path = str(Path(frames_dir) / f"{tag}_{position}.jpg")
        try:
            extract_frame_at(video_path, timestamps[position], frame_path)
        except ValueError:
            continue
        frames[position] = frame_path
    return frames if len(frames) == 3 else None


def frames_self_consistent(frames: dict[str, str]) -> bool:
    """锚点自检：首/中/尾三帧互相两两比，全部auto_accepted才算自己稳。"""
    for pos_a, pos_b in combinations(_FRAME_POSITIONS, 2):
        verdict = compare_frames(frames[pos_a], frames[pos_b])
        if not verdict["auto_accepted"]:
            return False
    return True


def matches_anchor(anchor_frames: dict[str, str], video_frames: dict[str, str]) -> tuple[bool, str]:
    for position in _FRAME_POSITIONS:
        verdict = compare_frames(anchor_frames[position], video_frames[position])
        if not verdict["auto_accepted"]:
            return False, f"{position}帧不匹配: {verdict['auto_reason']}"
    return True, ""


@dataclass
class Group:
    anchor: Video
    members: list[Video]
    round_no: int  # 第1轮(=1)留在原location，第2轮起新建location


def cluster_visually(
    pool: list[Video], frames_dir: str, tag_prefix: str, round_no: int = 1
) -> tuple[list[Group], list[Video]]:
    """对一个待分组池递归分组。返回(分出来的组列表, 最终没法自动处理的
    残留视频列表)——残留视频原样保留在它们目前的location，不动。"""
    if len(pool) < 2:
        return [], pool  # 不足2条没法谈"簇内一致性"，原样留着

    by_duration = sorted(pool, key=lambda v: v.duration_seconds or 0, reverse=True)
    anchor = None
    anchor_frames = None
    disqualified_count = 0
    for candidate in by_duration:
        tag = f"{tag_prefix}_r{round_no}_cand{candidate.sha256.hex()[:10]}"
        candidate_frames = extract_three_frames(candidate.storage_path, frames_dir, tag)
        if candidate_frames is None:
            disqualified_count += 1
            continue
        if frames_self_consistent(candidate_frames):
            anchor, anchor_frames = candidate, candidate_frames
            break
        disqualified_count += 1

    if anchor is None:
        print(
            f"    [第{round_no}轮] 池子里{len(pool)}条视频，找不到任何能自检通过的锚点"
            f"(候选都抽帧失败或自己三帧对不上)，原样保留，需要人工看"
        )
        return [], pool

    matched = [anchor]
    unmatched = []
    for video in pool:
        if video is anchor:
            continue
        tag = f"{tag_prefix}_r{round_no}_v{video.sha256.hex()[:10]}"
        video_frames = extract_three_frames(video.storage_path, frames_dir, tag)
        if video_frames is None:
            unmatched.append(video)
            continue
        ok, _reason = matches_anchor(anchor_frames, video_frames)
        (matched if ok else unmatched).append(video)

    print(
        f"    [第{round_no}轮] 锚点={anchor.sha256.hex()[:10]}，本组{len(matched)}条，"
        f"剩余游离{len(unmatched)}条"
    )
    groups = [Group(anchor=anchor, members=matched, round_no=round_no)]

    if len(unmatched) >= 2 and round_no < _MAX_ROUNDS:
        sub_groups, residual = cluster_visually(unmatched, frames_dir, tag_prefix, round_no + 1)
        groups.extend(sub_groups)
        return groups, residual
    return groups, unmatched


def _next_letters():
    """a, b, c, ..., z, aa, ab, ... 不设上限。"""
    for n in range(1, 10**6):
        letters = ""
        k = n
        while k > 0:
            k, rem = divmod(k - 1, 26)
            letters = string.ascii_lowercase[rem] + letters
        yield letters


async def main(apply: bool) -> None:
    frames_dir = Path(f"/tmp/visual_filter_ads_frames_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}")
    frames_dir.mkdir(parents=True, exist_ok=True)
    print(f"抽出来的帧留存在: {frames_dir}（不会自动清理，方便事后人工核对）")

    async with SessionContext() as session:
        result = await session.execute(select(Location).where(Location.site.startswith("ADS_")))
        locations = result.scalars().all()
        print(f"待检查location数: {len(locations)}")

        total_new_groups = 0
        total_moved = 0
        for loc in locations:
            members = (
                await session.execute(select(Video).where(Video.location_id == loc.id))
            ).scalars().all()
            if len(members) < 2:
                continue

            print(f"[{loc.site}] {len(members)}个成员")
            groups, residual = cluster_visually(members, str(frames_dir), loc.site)
            if residual:
                print(f"    最终残留{len(residual)}条未能自动分组，原样留在{loc.site}，不动")

            letters = _next_letters()
            for group in groups:
                if group.round_no == 1:
                    continue  # 第1轮留在原location，不用动
                new_site = f"{loc.site}{next(letters)}"
                total_new_groups += 1
                print(
                    f"    -> 新建location {new_site}，{len(group.members)}条"
                    f"(锚点{group.anchor.sha256.hex()[:10]})"
                )
                if apply:
                    new_location = Location(
                        city=loc.city, site=new_site, threshold_meters=loc.threshold_meters
                    )
                    session.add(new_location)
                    await session.flush()
                    for video in group.members:
                        old_location_id = video.location_id
                        record_change(
                            session,
                            entity_type="video",
                            entity_id=video.sha256.hex(),
                            field_name="location_id",
                            old_value=str(old_location_id),
                            new_value=str(new_location.id),
                            changed_by=None,
                            reason=(
                                f"visual_filter_ads_locations.py: 跟{loc.site}的锚点视觉不一致，"
                                f"重新分到{new_site}；抽帧留存于{frames_dir}"
                            ),
                        )
                        video.location_id = new_location.id
                        total_moved += 1

        if apply:
            await session.commit()
            print(f"\n已写入数据库(--apply)：新建{total_new_groups}个location，挪动{total_moved}条视频")
        else:
            print(f"\n这是dry-run，会新建{total_new_groups}个location、挪动{total_moved}条视频，确认没问题后加 --apply 重新跑一遍")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="不加这个参数只是dry-run，确认没问题后加这个才真的写入")
    args = parser.parse_args()
    asyncio.run(main(args.apply))
