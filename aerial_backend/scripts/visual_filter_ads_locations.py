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
地方，踢出原location——严格策略，宁可错踢，不要漏判。

踢出去的视频不是变成"游离"(location_id=NULL)：它本身GPS+稳定性都是
合格的，只是跟原簇锚点视觉对不上，所以给它单独建一个新location，
site命名为`{原site}{字母}`(比如原location是`ADS_YL_13_1`，第一条踢出
去的叫`ADS_YL_13_1a`，第二条`ADS_YL_13_1b`，按字母顺延)——故意用字母
不用数字后缀，因为`backfill_ads_legacy_locations.py`判断"这个site是不是
属于某个code家族、该编到第几号"用的是"前缀匹配+纯数字后缀"，字母后缀
不会被那套自动编号逻辑误认成同一批GPS聚类产出的新簇，不用改现有脚本。
这些"_a/_b"是各自独立的单视频location，不会互相合并——如果好几条被踢
出的视频之间其实还是同一个地方(GPS把两个真实地方聚到一起了这种情况)，
这个脚本不负责把它们重新聚到一起，那是人去Groups页面的事。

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
import string
import subprocess
import sys
from datetime import datetime, timezone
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


def _next_letters():
    """a, b, c, ..., z, aa, ab, ... 不限25个——理论上一个location被踢出
    26+条的概率极低，但不设上限，免得真遇到了脚本直接崩溃。"""
    for n in range(1, 10**6):
        letters = ""
        k = n
        while k > 0:
            k, rem = divmod(k - 1, 26)
            letters = string.ascii_lowercase[rem] + letters
        yield letters


async def main(apply: bool) -> None:
    # 不用TemporaryDirectory——跑完不自动删，留给人工事后翻一眼被踢出
    # 视频到底是不是真的对不上，不用重新算一遍
    frames_dir = Path(f"/tmp/visual_filter_ads_frames_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}")
    frames_dir.mkdir(parents=True, exist_ok=True)
    print(f"抽出来的帧留存在: {frames_dir}（不会自动清理，方便事后人工核对）")

    async with SessionContext() as session:
        result = await session.execute(
            select(Location).where(Location.site.startswith("ADS_"))
        )
        locations = result.scalars().all()
        print(f"待检查location数: {len(locations)}")

        total_kicked = 0
        for loc in locations:
            members = (
                await session.execute(
                    select(Video).where(Video.location_id == loc.id).order_by(Video.duration_seconds.desc().nullslast())
                )
            ).scalars().all()
            if len(members) < 2:
                continue  # 只有1个成员的location没有"簇内"可比，跳过

            anchor = members[0]  # duration最长的那条
            anchor_frames = extract_three_frames(anchor.storage_path, str(frames_dir), f"{loc.site}_anchor")
            if anchor_frames is None or len(anchor_frames) < 3:
                print(f"[{loc.site}] 锚点视频抽帧失败(sha256={anchor.sha256.hex()[:10]})，整组跳过，需要人工看")
                continue

            kicked: list[tuple[Video, str]] = []
            for video in members[1:]:
                tag = f"{loc.site}_v{video.sha256.hex()[:10]}"
                video_frames = extract_three_frames(video.storage_path, str(frames_dir), tag)
                if video_frames is None:
                    kicked.append((video, "抽帧失败(没有视频/没有时长)"))
                    continue
                failed_position = None
                fail_reason = None
                for position in _FRAME_POSITIONS:
                    if position not in anchor_frames or position not in video_frames:
                        failed_position = position
                        fail_reason = "这一帧缺失(抽帧失败)"
                        break
                    verdict = compare_frames(anchor_frames[position], video_frames[position])
                    if not verdict["auto_accepted"]:
                        failed_position = position
                        fail_reason = verdict["auto_reason"]
                        break
                if failed_position is not None:
                    kicked.append((video, f"{failed_position}帧不匹配: {fail_reason}"))

            print(f"[{loc.site}] {len(members)}个成员，锚点={anchor.sha256.hex()[:10]}，踢出{len(kicked)}个")
            for video, reason in kicked:
                print(f"    踢出 {video.sha256.hex()[:10]}: {reason}")
            total_kicked += len(kicked)

            if apply and kicked:
                letters = _next_letters()
                for video, _reason in kicked:
                    new_site = f"{loc.site}{next(letters)}"
                    new_location = Location(city=loc.city, site=new_site, threshold_meters=loc.threshold_meters)
                    session.add(new_location)
                    await session.flush()  # 拿到new_location.id
                    video.location_id = new_location.id

        if apply:
            await session.commit()
            print(f"\n已写入数据库(--apply)，共踢出{total_kicked}条视频，各自建了新的单视频location(命名{{原site}}{{字母}})")
        else:
            print(f"\n这是dry-run，共会踢出{total_kicked}条视频，确认上面输出没问题后加 --apply 重新跑一遍")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="不加这个参数只是dry-run，确认没问题后加这个才真的写入")
    args = parser.parse_args()
    asyncio.run(main(args.apply))
