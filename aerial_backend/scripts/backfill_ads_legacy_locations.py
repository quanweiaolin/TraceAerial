"""一次性初始化脚本：给老数据(storage_path里带`ADS_<code>_<编号>`这段、
不符合现在session_naming.py命名规范的历史视频)补location_id。

背景：约22765条历史视频的storage_path不符合`city_site_drone_height_
person_date`这套会话命名规范，Video.city/location_id永久是NULL——
2026-12-07排查发现其中22507条(98.9%)的路径里带有`ADS_<code>_<编号>`
这一段(飞手/学生手动整理时起的编号，比如`ADS_YL_13`，也有纯数字的
`ADS_4_4`，两种都算)，这个code本身就是一个紧凑的、唯一对应一个city的
物理地点标记(全量22765条排查：0个code对应了不止一个city)。

这个脚本不信任"一个code=一个location_id"这种偷懒做法——下游视觉特征/
基准帧流程还是需要真实的、GPS验证过的location粒度。所以每个code内部
照样跑一遍complete-linkage层次聚类(逻辑跟scripts/backfill_address_
clustering.py里的_cluster_one_city完全一致，这里按"一次性脚本各自独立"
的既有惯例(参照scripts/download_from_aliyun.py的说法)复制一份而不是
跨脚本import，只是分组维度从"city"换成了"ADS code"，聚出来的location
数量可能是1个，也可能不止1个——不强行假设一个code只对应一个物理点。

命名：location.site = f"{ads_code}_{n}"，ads_code保留原始大小写(比如
`ADS_YL_13_1`，不转小写)——这是2026-12-07跟人确认过的，这批数据外部
已经在用这个编号，改了反而对不上。这次不建LocationGroup层，ADS code
直接体现在site里，没有额外的分组包装。

city来源：从另一段老文件夹格式`{年份}-{城市}-AerialVideo-V{版本号}`
(比如`2026-Changchun-AerialVideo-V1`)解析出来、转小写，这是全量验证过
跟ADS code一一对应、没有冲突的来源，是写入DB的权威值。AMap反查(用
AMAP_API_KEY，高德地图逆地理编码)只是对每个聚出来的簇的GPS重心做一次
交叉验证，把"高德查到的中文城市名"打印出来给人工比对，不参与实际写入
决策——两边的城市名格式不一样(高德返回"东莞市"，我们库里存"dongguan"
拼音)，没有做自动转换比较，这个事留给人工核对打印出来的这两行。

用法：
    uv run python aerial_backend/scripts/backfill_ads_legacy_locations.py \
        --database-url postgresql://user:pass@localhost:5432/aerial_db \
        --threshold-meters 30
    # 不加--apply是dry-run，先看每个code聚出几个location、簇内最大两两
    # 距离、AMap交叉验证的城市名是否对得上，确认没问题再加--apply正式写。
    # AMAP_API_KEY从环境变量读，没设置就跳过交叉验证(只打印一行提示)，
    # 不影响聚类/写入本身。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path

import asyncpg
import httpx
import numpy as np
from sklearn.cluster import AgglomerativeClustering

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.services.geo import distance_3d_meters, latlon_to_local_meters  # noqa: E402

PROGRESS_EVERY = 500

ADS_CODE_RE = re.compile(r"/(ADS_[A-Za-z0-9]+_\d+)/")
LEGACY_CITY_RE = re.compile(r"/\d{4}-([A-Za-z]+)-AerialVideo-V\d+/")
AMAP_REGEO_URL = "https://restapi.amap.com/v3/geocode/regeo"


class VideoRow:
    __slots__ = ("sha256", "storage_path", "ads_code", "city", "lon", "lat", "srt_height", "is_stable")

    def __init__(self, sha256, storage_path, lon, lat, srt_height, is_stable):
        self.sha256 = sha256
        self.storage_path = storage_path
        self.lon = lon
        self.lat = lat
        self.srt_height = srt_height
        self.is_stable = is_stable
        self.ads_code = None
        self.city = None


def _cluster_one_code(rows: list[VideoRow], threshold_meters: float) -> list[list[VideoRow]]:
    """跟backfill_address_clustering.py的_cluster_one_city同一套算法，这里
    只是分组维度换成ADS code，不是city——复制而非跨脚本import，理由见
    模块docstring。"""
    if len(rows) == 1:
        return [rows]
    ref_lon, ref_lat = rows[0].lon, rows[0].lat
    coords = np.array(
        [[*latlon_to_local_meters(r.lon, r.lat, ref_lon, ref_lat), r.srt_height] for r in rows]
    )
    model = AgglomerativeClustering(
        n_clusters=None, distance_threshold=threshold_meters, linkage="complete", metric="euclidean"
    )
    labels = model.fit_predict(coords)
    clusters: dict[int, list[VideoRow]] = defaultdict(list)
    for row, label in zip(rows, labels):
        clusters[label].append(row)
    return list(clusters.values())


def _max_pairwise_distance(members: list[VideoRow]) -> float:
    if len(members) < 2:
        return 0.0
    return max(
        distance_3d_meters(a.lon, a.lat, a.srt_height, b.lon, b.lat, b.srt_height)
        for a, b in combinations(members, 2)
    )


async def _amap_reverse_geocode(client: httpx.AsyncClient, api_key: str, lon: float, lat: float) -> str | None:
    """用簇的GPS重心做一次逆地理编码，只用来打印交叉验证，不参与写入决策
    (见模块docstring)。网络失败/超时/高德报错都只返回None，不中断脚本——
    这是锦上添花的校验，不是聚类流程的必要条件。"""
    try:
        resp = await client.get(
            AMAP_REGEO_URL,
            params={"location": f"{lon:.6f},{lat:.6f}", "key": api_key},
            timeout=10.0,
        )
        data = resp.json()
        if data.get("status") != "1":
            return None
        return data["regeocode"]["addressComponent"]["city"] or None
    except (httpx.HTTPError, KeyError, ValueError):
        return None


async def main(database_url: str, apply: bool, threshold_meters: float) -> None:
    amap_api_key = os.environ.get("AMAP_API_KEY")
    if not amap_api_key:
        print("未设置AMAP_API_KEY环境变量，跳过AMap交叉验证(不影响聚类/写入)")

    conn = await asyncpg.connect(database_url, server_settings={"search_path": "aerial,public"})
    try:
        # 跟backfill_address_clustering.py同样的安全闸：location_confirmed
        # =false防止覆盖人工锁定的视频；location_id IS NULL保证幂等，重跑
        # 不会动已经处理过的记录
        rows_raw = await conn.fetch(
            "SELECT sha256, storage_path, collect_lon, collect_lat, srt_height, is_stable FROM videos "
            "WHERE deleted_at IS NULL AND city IS NULL AND location_id IS NULL "
            "AND location_confirmed = false ORDER BY sha256"
        )
        print(f"待检查: {len(rows_raw)} 条(city IS NULL的老数据候选行)")

        no_ads_code = 0
        no_city_match = 0
        no_gps_or_height = 0
        unstable = 0
        by_code: dict[str, list[VideoRow]] = defaultdict(list)
        excluded_but_city_known: list[VideoRow] = []

        for processed, r in enumerate(rows_raw, start=1):
            ads_match = ADS_CODE_RE.search(r["storage_path"])
            if ads_match is None:
                no_ads_code += 1
                continue
            city_match = LEGACY_CITY_RE.search(r["storage_path"])
            if city_match is None:
                no_city_match += 1
                continue

            db_lon = float(r["collect_lon"]) if r["collect_lon"] is not None else None
            db_lat = float(r["collect_lat"]) if r["collect_lat"] is not None else None
            row = VideoRow(r["sha256"], r["storage_path"], db_lon, db_lat, r["srt_height"], r["is_stable"])
            row.ads_code = ads_match.group(1)
            row.city = city_match.group(1).lower()

            # 老数据文件夹名里没有flight_height这个字段(跟现行命名规范不
            # 一样)，高度维度只能用srt_height，没有就没法参与聚类——跟
            # backfill_address_clustering.py"没有可靠高度就不参与聚类"
            # 是同一个原则，只是这里没有flight_height可以退回
            if row.lon is None or row.lat is None or row.srt_height is None:
                no_gps_or_height += 1
                excluded_but_city_known.append(row)
            elif row.is_stable is False:
                unstable += 1
                excluded_but_city_known.append(row)
            else:
                by_code[row.ads_code].append(row)

            if processed % PROGRESS_EVERY == 0:
                print(f"[backfill_ads] 扫描进度 {processed}/{len(rows_raw)}", flush=True)

        print(
            f"\n带ADS code: {len(rows_raw) - no_ads_code}/{len(rows_raw)}；"
            f"其中解析不出老格式城市段: {no_city_match}(这部分city也留空，跳过，不处理)\n"
            f"没有GPS或没有srt_height(没法参与聚类，但city会补上): {no_gps_or_height}，"
            f"is_stable=False(同上): {unstable}\n"
            f"将参与聚类的code数: {len(by_code)}\n"
        )

        existing_locations = await conn.fetch("SELECT city, site FROM locations")
        next_index: dict[str, int] = {}
        for loc in existing_locations:
            for ads_code in by_code:
                prefix = f"{ads_code}_"
                if loc["site"].startswith(prefix) and loc["site"][len(prefix):].isdigit():
                    next_index[ads_code] = max(next_index.get(ads_code, 0), int(loc["site"][len(prefix):]))

        total_clusters = 0
        location_inserts: list[tuple[str, str, float]] = []
        video_updates: list[tuple[bytes, str, str | None]] = []

        async with httpx.AsyncClient() as client:
            for ads_code, rows in sorted(by_code.items()):
                clusters = _cluster_one_code(rows, threshold_meters)
                total_clusters += len(clusters)
                city = rows[0].city  # 同一个code下全部一致，已在全量排查里确认过
                print(f"[{ads_code}] city={city} {len(rows)}个视频 -> {len(clusters)}个location")
                for members in clusters:
                    next_index[ads_code] = next_index.get(ads_code, 0) + 1
                    site_label = f"{ads_code}_{next_index[ads_code]}"
                    max_dist = _max_pairwise_distance(members)
                    print(
                        f"    {site_label}: {len(members)}个成员，簇内最大两两距离={max_dist:.2f}m"
                        + (" ⚠️ 超过阈值!" if max_dist > threshold_meters else "")
                    )
                    if amap_api_key:
                        centroid_lon = sum(m.lon for m in members) / len(members)
                        centroid_lat = sum(m.lat for m in members) / len(members)
                        amap_city = await _amap_reverse_geocode(client, amap_api_key, centroid_lon, centroid_lat)
                        print(f"      AMap反查城市: {amap_city or '(查询失败)'} | 文件夹解析城市: {city}")
                    location_inserts.append((city, site_label, threshold_meters))
                    for m in members:
                        video_updates.append((m.sha256, city, site_label))

        for row in excluded_but_city_known:
            video_updates.append((row.sha256, row.city, None))

        print(f"\n共{total_clusters}个新location，{len(video_updates)}条视频记录将被更新")

        if apply:
            async with conn.transaction():
                location_ids: dict[tuple[str, str], int] = {}
                for city, site, thr in location_inserts:
                    row = await conn.fetchrow(
                        "INSERT INTO locations (city, site, threshold_meters) VALUES ($1, $2, $3) "
                        "RETURNING id",
                        city, site, thr,
                    )
                    location_ids[(city, site)] = row["id"]
                for sha256, city, site in video_updates:
                    location_id = location_ids.get((city, site)) if site is not None else None
                    await conn.execute(
                        "UPDATE videos SET city = $2, location_id = $3 "
                        "WHERE sha256 = $1 AND location_confirmed = false",
                        sha256, city, location_id,
                    )
            print("已写入数据库(--apply)")
        else:
            print("这是dry-run，没有真的写入数据库，确认上面输出没问题后加 --apply 重新跑一遍")
    finally:
        await conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database-url", required=True)
    parser.add_argument(
        "--threshold-meters", type=float, default=30.0,
        help="簇内最大两两距离(米)，要跟.env里AERIAL_ADDRESS_CLUSTER_MAX_DIAMETER_METERS一致，默认30",
    )
    parser.add_argument("--apply", action="store_true", help="不加这个参数只是dry-run，确认没问题后加这个才真的写入")
    args = parser.parse_args()
    asyncio.run(main(args.database_url, args.apply, args.threshold_meters))
