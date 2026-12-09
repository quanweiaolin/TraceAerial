"""一次性脚本：对`scripts/backfill_ads_legacy_locations.py`刚生成的location，
逐个做簇内视觉一致性检查，踢掉GPS聚进来但画面对不上的视频。

背景：GPS+高度聚类(30m阈值)只保证"位置近"，不保证"画面是同一个地方"——
2026-12-09跟人确认的补充标准：一个location下的视频要同时满足(1)稳定
(2)GPS距离30m内(聚类阶段已经保证)(3)视觉上也站得住。这个脚本补第3条，
只做"踢出"不做"合并"——GPS因为飘导致一个地方被拆成好几个location这种
情况，交给人去Groups页面手动合并，不是这个脚本该管的事。

比对方式：每个location选一个锚点视频(duration最长的那条，画面质量/帧
间隔更可靠)，抽它的首/中/尾三帧；其余每条成员视频也抽首/中/尾三帧，跟
锚点对应位置的帧分别比对(不是两两全比，O(n)不是O(n²))。3帧里只要有
任意1帧比对不上(auto_accepted=False)，这条视频就判定跟锚点不是同一个
地方，踢出location(location_id设回NULL，city保留)——严格策略，宁可
错踢(踢出去的后面还能人工捞回来，比如重新指派location_id)，不要漏判。

复用`app/services/location_visual_match.py`的`compare_frames`(SIFT+RANSAC，
阈值内点数≥12、内点率≥0.35，跟extern/AD_pipeline_1的match_policy.
with_auto_acceptance一致——2026-12-09确认过这两边口径本来就对得上，不用
改)，跟`scripts/backfill_visual_match_group.py`同样的首/中/尾三帧抽取
逻辑(ffmpeg -ss定位到指定秒数)。

只处理`backfill_ads_legacy_locations.py`这批的产出(site以`ADS_`开头)，
不碰其它location。

用法：
    uv run python scripts/visual_filter_ads_locations.py
    # 不加--apply是dry-run，只打印每个location的锚点选择、被踢出的视频、
    # 踢出理由(哪一帧没匹配上)，确认没问题再加--apply正式写
    #     uv run python scripts/visual_filter_ads_locations.py --apply
"""
import argparse
import asyncio
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.db import SessionContext  # noqa: E402
from app.models import Location, Video  # noqa: E402
from app.services.location_visual_match import compare_frames  # noqa: E402
from app.services.video_metadata import probe_video  # noqa: E402

_FRAME_POSITIONS = ("first", "middle", "last")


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


def extract_three_frames(video_path: str, tmp_dir: str, tag: str) -> dict[str, str] | None:
    duration = probe_video(video_path)["duration_seconds"]
    if not duration:
        return None
    timestamps = {"first": 0.0, "middle": duration / 2, "last": max(duration - 1.0, 0.0)}
    frames: dict[str, str] = {}
    for position in _FRAME_POSITIONS:
        frame_path = str(Path(tmp_dir) / f"{tag}_{position}.jpg")
        try:
            extract_frame_at(video_path, timestamps[position], frame_path)
        except ValueError:
            continue
        frames[position] = frame_path
    return frames or None


async def main(apply: bool) -> None:
    async with SessionContext() as session:
        result = await session.execute(
            select(Location).where(Location.site.startswith("ADS_"))
        )
        locations = result.scalars().all()
        print(f"待检查location数: {len(locations)}")

        total_kicked = 0
        with tempfile.TemporaryDirectory(prefix="visual_filter_ads_") as tmp_dir:
            for loc in locations:
                members = (
                    await session.execute(
                        select(Video).where(Video.location_id == loc.id).order_by(Video.duration_seconds.desc().nullslast())
                    )
                ).scalars().all()
                if len(members) < 2:
                    continue  # 只有1个成员的location没有"簇内"可比，跳过

                anchor = members[0]  # duration最长的那条
                anchor_frames = extract_three_frames(anchor.storage_path, tmp_dir, "anchor")
                if anchor_frames is None or len(anchor_frames) < 3:
                    print(f"[{loc.site}] 锚点视频抽帧失败(sha256={anchor.sha256.hex()[:10]})，整组跳过，需要人工看")
                    continue

                kicked: list[tuple[Video, str, dict]] = []
                for video in members[1:]:
                    video_frames = extract_three_frames(video.storage_path, tmp_dir, f"v{video.sha256.hex()[:10]}")
                    if video_frames is None:
                        kicked.append((video, "抽帧失败(没有视频/没有时长)", {}))
                        continue
                    failed_position = None
                    verdict_for_fail = None
                    for position in _FRAME_POSITIONS:
                        if position not in anchor_frames or position not in video_frames:
                            failed_position = position
                            verdict_for_fail = {"auto_reason": "这一帧缺失(抽帧失败)"}
                            break
                        verdict = compare_frames(anchor_frames[position], video_frames[position])
                        if not verdict["auto_accepted"]:
                            failed_position = position
                            verdict_for_fail = verdict
                            break
                    if failed_position is not None:
                        kicked.append((video, f"{failed_position}帧不匹配: {verdict_for_fail.get('auto_reason', '')}", verdict_for_fail))

                print(f"[{loc.site}] {len(members)}个成员，锚点={anchor.sha256.hex()[:10]}，踢出{len(kicked)}个")
                for video, reason, verdict in kicked:
                    print(f"    踢出 {video.sha256.hex()[:10]}: {reason}")
                total_kicked += len(kicked)

                if apply and kicked:
                    for video, _reason, _verdict in kicked:
                        video.location_id = None

            if apply:
                await session.commit()
                print(f"\n已写入数据库(--apply)，共踢出{total_kicked}条视频(location_id设回NULL，city保留)")
            else:
                print(f"\n这是dry-run，共会踢出{total_kicked}条视频，确认上面输出没问题后加 --apply 重新跑一遍")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="不加这个参数只是dry-run，确认没问题后加这个才真的写入")
    args = parser.parse_args()
    asyncio.run(main(args.apply))
