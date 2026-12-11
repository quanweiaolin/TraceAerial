"""一次性脚本：把`visual_stable=False`但已经有location_id的存量视频，
location_id挪空——补上`scripts/backfill_visual_stable.py`跑完之后的
下一步。

背景：`visual_stable`是2026-12-11新加的"排除废片"检查(见app/services/
location_visual_match.py的compute_visual_stable)，正常入库路径
(scanner.py的_assign_city_site)现在已经会在分配location_id之前先挡掉
visual_stable=False的视频，跟is_stable=False同等地位。但存量视频是在
这个检查存在之前就已经分配过location_id的，backfill_visual_stable.py
补算出False之后，这些视频就违反了"False不该参与聚类"这条约束，需要
retroactively挪空location_id，跟GPS/is_stable后补字段导致location_id
要重新判定是同一类问题(对比scripts/backfill_missing_location_id.py)。

跟人确认过的流程(2026-12-11)：**不是算完直接写库**，先dry-run把"会被
挪空的视频清单"存成一份json(包含sha256/当前location_id/site/city/
拍摄时间等，方便人工看一眼变化范围是否合理)，确认没问题之后再加--apply
真的写库——这一步会实际改变已有数据的location_id，比单纯"新加一列"
风险高，所以要比backfill_visual_stable.py多一道人工确认。

不会新建location、不会把这些视频挪到别的location——跟is_stable=False
一样，直接把location_id设为NULL，这条视频就变成"没有地址"，后续如果
有任何回填机制重新判定is_stable/visual_stable(比如视频被重新标注/
人工纠正)，可以再参与一次正常的GPS聚类(走scripts/backfill_missing_
location_id.py那条路，这个脚本不负责"救回来"，只负责"挪空"这一半)。

用法：
    uv run python scripts/exclude_visual_unstable_locations.py \
        --database-url postgresql://user:pass@localhost:5432/aerial_db \
        --out /path/to/affected_videos.json
    # 不加--apply是dry-run：只查、把会被影响的视频清单写进--out指定的
    # json文件，不写库。人工看完json确认没问题后，加--apply重新跑一遍
    # (--out仍然要传，复用同一份清单，不重新查一遍防止两次查询结果不一致)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _json_default(value):
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"不知道怎么序列化: {type(value)!r}")


async def main(database_url: str, apply: bool, out_path: str) -> None:
    conn = await asyncpg.connect(database_url, server_settings={"search_path": "aerial,public"})
    try:
        rows = await conn.fetch(
            """
            SELECT v.sha256, v.original_name, v.storage_path, v.collected_at,
                   v.location_id, l.site, l.city
            FROM videos v
            JOIN locations l ON l.id = v.location_id
            WHERE v.deleted_at IS NULL AND v.visual_stable = false
            ORDER BY l.city, l.site, v.collected_at
            """
        )

        affected = [
            {
                "sha256": r["sha256"].hex(),
                "original_name": r["original_name"],
                "storage_path": r["storage_path"],
                "collected_at": r["collected_at"],
                "location_id": r["location_id"],
                "site": r["site"],
                "city": r["city"],
            }
            for r in rows
        ]

        by_location: dict[int, int] = {}
        for item in affected:
            by_location[item["location_id"]] = by_location.get(item["location_id"], 0) + 1

        print(f"受影响视频: {len(affected)} 条，分布在 {len(by_location)} 个location里")
        for loc_id, count in sorted(by_location.items(), key=lambda kv: -kv[1])[:20]:
            site = next(it["site"] for it in affected if it["location_id"] == loc_id)
            city = next(it["city"] for it in affected if it["location_id"] == loc_id)
            print(f"    {city}/{site} (id={loc_id}): {count} 条")
        if len(by_location) > 20:
            print(f"    ...(只列前20个，完整清单在{out_path})")

        Path(out_path).write_text(
            json.dumps(affected, ensure_ascii=False, indent=2, default=_json_default),
            encoding="utf-8",
        )
        print(f"\n完整清单已写入: {out_path}")

        if apply:
            shas = [r["sha256"] for r in rows]
            if shas:
                await conn.execute(
                    "UPDATE videos SET location_id = NULL WHERE sha256 = ANY($1::bytea[])", shas
                )
            print(f"已写库: {len(shas)} 条视频的location_id已清空")
        else:
            print("这是dry-run，没有真的写入数据库。人工看完上面的json确认没问题后，加--apply重新跑一遍")
    finally:
        await conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--out", required=True, help="受影响视频清单存成json的路径")
    parser.add_argument("--apply", action="store_true", help="不加这个参数只是dry-run(查但不写库)，确认没问题后加这个才真的写入")
    args = parser.parse_args()
    asyncio.run(main(args.database_url, args.apply, args.out))
