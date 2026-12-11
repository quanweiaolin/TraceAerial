"""给存量视频补算`Video.visual_stable`——跟`is_stable`同一类"排除废片"
检查，不同维度：这条视频自己的首/中/尾三帧互相SIFT+RANSAC比对对不对得上
(见app/services/location_visual_match.py的compute_visual_stable)，不跟
任何其他视频比较，不参与、不触发任何跨视频视觉分组。

背景：2026-12-11确认location_id只按GPS+高度聚类决定，之前
scripts/visual_filter_ads_locations.py那套"挑锚点、跟同GPS簇其他视频
比、对不上就递归拆出新location"的机制已经废弃(实测发现连同一天拍的
视频都会被拆到两个不同组，结果不直觉也不可靠)。`visual_stable`现在是
视觉检查的全部——只用来判断"这条视频该不该整条排除出聚类"，跟`is_stable`
在scanner.py的_assign_city_site里并列检查，正常入库(extract_new_video_
fields)已经顺带算好，这个脚本只补存量数据。

只处理 visual_stable IS NULL(还没测过) 且 deleted_at IS NULL(还活着)
的视频——跟refresh_srt_fields.py不一样，这次不是"刷新可能不准的旧值"，
是"第一次补全从来没测过的字段"，按NULL筛选本身就是正确的、天然幂等的
断点续跑(已经测过的不会重复测，中途中断重跑只会继续处理剩下的)。

duration_seconds直接读DB里现成的值(入库时ffprobe已经探测过)，不重新跑
ffprobe——没有duration(极少数老数据探测失败)的直接跳过，compute_visual_
stable本身也会在没有duration时返回None(没法判断，不是确认不稳定)。

并发：跟is_stable的纯IO不同，这里是真的CPU(SIFT)+ffmpeg抽帧，默认并发
度给得比refresh_srt_fields.py(32，纯IO)低很多——compare_frames内部已经
setNumThreads(1)(2026-12-11凌晨那次300+线程失控事故的教训，见project_
visual_filter_feishu_crash_incident记忆)，但--concurrency本身仍然是
"同时有几个视频在跑SIFT"，太大会把NAS+CPU一起打满，默认8，比ADS视觉
过滤脚本的4稍高(因为这里只有1次self-check/视频，不是O(n)跨视频比对)。

这一步**只写visual_stable这一列**，不碰location_id——已经有location_id
但visual_stable=False的存量视频要不要把location_id挪空，是下一步
(scripts/exclude_visual_unstable_locations.py)的事，先dry-run存json
让人看一眼变化范围，确认后再统一入库，不在这个脚本里直接改。

用法：
    uv run python scripts/backfill_visual_stable.py --concurrency 8
    # 不加--apply是dry-run：只算、打印统计，不写库。
    # --limit 100 先跑一小批验证速度/结果再决定要不要全量跑
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.services.location_visual_match import compute_visual_stable  # noqa: E402

PROGRESS_EVERY = 100


async def main(database_url: str, apply: bool, limit: int | None, concurrency: int) -> None:
    conn = await asyncpg.connect(database_url, server_settings={"search_path": "aerial,public"})
    try:
        query = (
            "SELECT sha256, storage_path, duration_seconds FROM videos "
            "WHERE deleted_at IS NULL AND visual_stable IS NULL ORDER BY sha256"
        )
        if limit is not None:
            query += f" LIMIT {int(limit)}"
        rows = await conn.fetch(query)

        total = len(rows)
        print(f"待处理: {total} 条(visual_stable还没测过的活记录)，并发度={concurrency}")
        if total == 0:
            return

        semaphore = asyncio.Semaphore(concurrency)
        write_lock = asyncio.Lock()  # 同一个asyncpg连接不能并发execute，写入这步串行
        done_count = 0
        stable_true = stable_false = still_unknown = 0

        async def process(row) -> None:
            # 2026-12-11改：算完立刻写库(每条自己提交)，不是全部算完再一次性
            # 写——这个脚本要跑接近2天处理26000+条存量视频，之前"等
            # asyncio.gather全部返回才开始写"意味着中途进程被杀(机器重启/
            # 手动kill)就会把已经算完但还没写的全部白白扔掉，对这么长的
            # 任务是不可接受的风险。现在每条视频独立commit(asyncpg默认
            # autocommit)，断点续跑直接靠下次重跑时WHERE visual_stable IS
            # NULL天然跳过已经写过的，不需要额外的进度文件。
            nonlocal done_count, stable_true, stable_false, still_unknown
            async with semaphore:
                result = await asyncio.to_thread(
                    compute_visual_stable, row["storage_path"], row["duration_seconds"]
                )
            if result is True:
                stable_true += 1
            elif result is False:
                stable_false += 1
            else:
                still_unknown += 1  # None不写库，跟is_stable解析不出轨迹时一样保持NULL

            if apply and result is not None:
                async with write_lock:
                    await conn.execute(
                        "UPDATE videos SET visual_stable = $2 WHERE sha256 = $1",
                        row["sha256"], result,
                    )

            done_count += 1
            if done_count % PROGRESS_EVERY == 0:
                print(f"[backfill_visual_stable] 进度 {done_count}/{total}", flush=True)

        await asyncio.gather(*(process(r) for r in rows))

        print(
            f"\n完成: 共{total}条，{'已更新' if apply else '将更新(dry-run)'}: "
            f"True(首中尾一致) {stable_true} 条，False(确认不一致，排除出聚类) {stable_false} 条，"
            f"仍无法判断(没法抽帧/比对inconclusive，保持NULL不写) {still_unknown} 条"
        )
        if not apply:
            print("这是dry-run，没有真的写入数据库，确认上面统计没问题后加 --apply 重新跑一遍")
        elif stable_false:
            print(
                f"\n注意: 有{stable_false}条被标记visual_stable=False——如果这些视频已经有"
                f"location_id(是在这次检查之前入库/聚类的老数据)，它们现在违反了"
                f"'visual_stable=False不该参与聚类'的约束，需要跑"
                f"scripts/exclude_visual_unstable_locations.py(dry-run先看一眼影响范围，"
                f"确认后再--apply)把这些视频的location_id挪空。"
            )
    finally:
        await conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--limit", type=int, default=None, help="本次最多处理几条，不传就不限制")
    parser.add_argument(
        "--concurrency", type=int, default=8,
        help="同时跑SIFT自检的视频数，真实CPU+ffmpeg工作(不是纯IO)，默认8，太慢可以调大，机器扛不住就调小",
    )
    parser.add_argument("--apply", action="store_true", help="不加这个参数只是dry-run(算但不写库)，确认没问题后加这个才真的写入")
    args = parser.parse_args()
    asyncio.run(main(args.database_url, args.apply, args.limit, args.concurrency))
