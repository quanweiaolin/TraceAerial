"""一次性诊断脚本：逐条(不抽样)查ADS老数据每条视频的MP4容器里有没有
DJI写的真实机型标签，按ADS code汇总出每个code里到底出现了几种机型。

背景：2026-12-08排查发现，MP4容器的format级`encoder`标签在"瘦身"(重新
编码)之前是真实机型名(比如"DJI DJIMavic3 Enterprise")，重新编码之后
会被编码工具自己的版本号(比如"Lavf58.76.100")覆盖掉，型号信息从文件里
彻底丢失、找不回来(查过SRT伴随文件和焦距字段，都没有型号信息)。

抽样(每个code最多15条)发现48个ADS code里有30个至少有一条幸存的真实
标签，理论上可以"一个code只用一种无人机"这个假设，把型号传播给整个code
下没有幸存标签的视频——但抽样没法排除"少数几条用了别的机器混进来"这种
情况(已经抓到一个真实反例：ADS_HX_28抽样就出现了Air3s/Mini4 Pro/
Mini5Pro三种)。这个脚本不抽样，每一条都查，才能真的确认每个code是不是
真的只有一种型号。

这个脚本只读不写——只打印每个ADS code的型号分布，不碰数据库。看完结果
再决定哪些code可以放心传播、哪些要按视频级别单独处理、哪些该标"未知"。

用法：
    uv run python aerial_backend/scripts/verify_ads_device_models.py \
        --database-url postgresql://user:pass@localhost:5432/aerial_db \
        --concurrency 32
"""
from __future__ import annotations

import argparse
import asyncio
import re
import subprocess
from collections import Counter, defaultdict

import asyncpg

PROGRESS_EVERY = 1000
ADS_CODE_RE = re.compile(r"/(ADS_[A-Za-z0-9]+_\d+)/")


def _probe_encoder(storage_path: str) -> str | None:
    """跟check_folder_consistency.py那次手工排查用的同一条ffprobe命令，
    只读format级的encoder标签，不碰视频内容本体，读取成本很低。"""
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format_tags=encoder",
             "-of", "default=noprint_wrappers=1:nokey=1", storage_path],
            capture_output=True, text=True, timeout=15,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    encoder = proc.stdout.strip()
    return encoder or None


def _is_real_model_tag(encoder: str | None) -> bool:
    """Lavf开头的是重新编码工具留下的版本号，不是机型；None/空字符串是
    探测失败或没有这个标签。两种都不算"真实机型标签"。"""
    return encoder is not None and not encoder.startswith("Lavf")


async def main(database_url: str, concurrency: int) -> None:
    conn = await asyncpg.connect(database_url, server_settings={"search_path": "aerial,public"})
    try:
        rows = await conn.fetch(
            "SELECT storage_path FROM videos WHERE deleted_at IS NULL AND city IS NOT NULL ORDER BY sha256"
        )
        ads_rows = [r["storage_path"] for r in rows if ADS_CODE_RE.search(r["storage_path"])]
        total = len(ads_rows)
        print(f"ADS老数据总视频数: {total}，并发度={concurrency}")

        semaphore = asyncio.Semaphore(concurrency)
        done_count = 0

        async def process(path: str) -> tuple[str, str | None]:
            nonlocal done_count
            async with semaphore:
                encoder = await asyncio.to_thread(_probe_encoder, path)
            done_count += 1
            if done_count % PROGRESS_EVERY == 0:
                print(f"[verify_ads] 进度 {done_count}/{total}", flush=True)
            return path, encoder

        results = await asyncio.gather(*(process(p) for p in ads_rows))

        by_code: dict[str, list[str | None]] = defaultdict(list)
        for path, encoder in results:
            code = ADS_CODE_RE.search(path).group(1)
            by_code[code].append(encoder)

        print("\n每个code的机型分布(只统计真实机型标签，Lavf/空的统一归为\"无标签\")：\n")
        clean_single = 0
        clean_single_videos = 0
        mixed_codes: list[str] = []
        no_tag_codes: list[str] = []

        for code, encoders in sorted(by_code.items(), key=lambda kv: -len(kv[1])):
            real_tag_counter = Counter(e for e in encoders if _is_real_model_tag(e))
            no_tag_count = sum(1 for e in encoders if not _is_real_model_tag(e))
            distinct_models = len(real_tag_counter)

            if distinct_models == 0:
                status = "⚠️ 全部无标签(真的找不到型号)"
                no_tag_codes.append(code)
            elif distinct_models == 1:
                status = "✅ 单一型号，可以放心传播"
                clean_single += 1
                clean_single_videos += len(encoders)
            else:
                status = "🚨 出现多个型号，不能整体传播，需要按视频处理"
                mixed_codes.append(code)

            print(f"[{code}] 共{len(encoders)}条 {status}")
            for model, n in real_tag_counter.most_common():
                print(f"    {model}: {n}条")
            if no_tag_count:
                print(f"    (无标签): {no_tag_count}条")

        print(
            f"\n汇总: {len(by_code)}个code，"
            f"单一型号可放心传播的{clean_single}个(覆盖{clean_single_videos}条视频)，"
            f"混用多个型号需要单独处理的{len(mixed_codes)}个({', '.join(mixed_codes) or '无'})，"
            f"全部无标签、型号真的找不到的{len(no_tag_codes)}个({', '.join(no_tag_codes) or '无'})"
        )
    finally:
        await conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--concurrency", type=int, default=32, help="同时跑ffprobe的并发数，默认32")
    args = parser.parse_args()
    asyncio.run(main(args.database_url, args.concurrency))
