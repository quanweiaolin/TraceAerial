"""一次性脚本：把scripts/verify_ads_device_models.py确认过的28个"单一型号"
ADS code，整体传播写入videos.device_id。

只处理这28个——不碰ADS_HX_27/ADS_HX_28(混用多个型号，需要按视频单独
处理，不在这个脚本范围内)，也不碰剩下18个全部无标签、型号真的找不到的
code。CLEAN_CODE_MODELS这张表是2026-12-08用verify_ads_device_models.py
逐条(不是抽样)扫过全部22507条ADS老数据后人工确认的结果，这里直接写死，
不在这个脚本里重新跑一遍ffprobe——跑过一次、结果已经验证过，没必要重复
这个耗时的扫描。

传播逻辑：这28个code里，即使有极少数视频自己的MP4标签丢了(重新编码)，
因为整个code已经验证过只出现一种型号，没有竞争候选，所以可以放心不分青
红皂白地把这个型号写给code下全部视频，包括没有标签的那些。

2026-12-10加：上面提到的"剩下18个全部无标签"的code，学生那边手动查清楚
了17个(只有ADS_GZX_18还是确定不了，继续留着不处理)——这批是学生直接给
的短代号(m3e/air2/mini3pro)，不是ffprobe原始encoder标签，所以跟
CLEAN_CODE_MODELS走的映射路径不一样：不经过ENCODER_TO_SHORT_CODE这层
翻译，直接拿短代号传给_get_or_create_device。两批数据来源不同、人工
确认的依据不同，所以分两张表写，不合并，保留"这条数据是怎么来的"这个
信息。
"""
from __future__ import annotations

import argparse
import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.db import SessionContext  # noqa: E402
from app.models import Video  # noqa: E402
from app.services.scanner import _get_or_create_device  # noqa: E402

ADS_CODE_RE = re.compile(r"/(ADS_[A-Za-z0-9]+_\d+)/")

# ffprobe的encoder标签字符串 -> 我们白名单里的短码。目前只出现过这两种，
# 新出现的型号要先在这里补映射才能被这个脚本处理。
ENCODER_TO_SHORT_CODE = {
    "DJI DJIMavic3 Enterprise": "m3e",
    "DJI Air3": "air3",  # 不是air3s——DJI Air3(无s)是另一个型号，目前
    # devices表里还没有这条记录，_get_or_create_device会自动建一条
    # (device_code=model="air3")，sensor_config留空，p2x之后再补。
}

# code -> ffprobe确认过的真实机型标签(见模块docstring)
CLEAN_CODE_MODELS: dict[str, str] = {
    "ADS_1_5": "DJI DJIMavic3 Enterprise",
    "ADS_3_3": "DJI DJIMavic3 Enterprise",
    "ADS_YL_13": "DJI DJIMavic3 Enterprise",
    "ADS_HZY_35": "DJI DJIMavic3 Enterprise",
    "ADS_HX_25": "DJI DJIMavic3 Enterprise",
    "ADS_HZY_33": "DJI DJIMavic3 Enterprise",
    "ADS_HS_24": "DJI DJIMavic3 Enterprise",
    "ADS_HZY_34": "DJI DJIMavic3 Enterprise",
    "ADS_3_6": "DJI DJIMavic3 Enterprise",
    "ADS_HS_23": "DJI DJIMavic3 Enterprise",
    "ADS_LFY_37": "DJI DJIMavic3 Enterprise",
    "ADS_ZHL_40": "DJI DJIMavic3 Enterprise",
    "ADS_HIT_1": "DJI Air3",
    "ADS_LFY_36": "DJI DJIMavic3 Enterprise",
    "ADS_HS_12": "DJI DJIMavic3 Enterprise",
    "ADS_ZHL_13": "DJI DJIMavic3 Enterprise",
    "ADS_HIT_2": "DJI Air3",
    "ADS_ZX_5": "DJI DJIMavic3 Enterprise",
    "ADS_HIT_5": "DJI Air3",
    "ADS_HIT_6": "DJI Air3",
    "ADS_HIT_4": "DJI Air3",
    "ADS_HIT_3": "DJI Air3",
    "ADS_BS_14": "DJI DJIMavic3 Enterprise",
    "ADS_BS_15": "DJI DJIMavic3 Enterprise",
    "ADS_LFY_38": "DJI DJIMavic3 Enterprise",
    "ADS_WZY_11": "DJI DJIMavic3 Enterprise",
    "ADS_ZHL_39": "DJI DJIMavic3 Enterprise",
    "ADS_BS_16": "DJI DJIMavic3 Enterprise",
}

# code -> 短代号，直接来自学生人工确认(2026-12-10)，不经过ENCODER_TO_SHORT_CODE
CODE_TO_SHORT_MODEL_BATCH2: dict[str, str] = {
    "ADS_4_4": "m3e",
    "ADS_4_8": "m3e",
    "ADS_4_9": "m3e",
    "ADS_2_7": "m3e",
    "ADS_2_2": "m3e",
    "ADS_1_1": "m3e",
    "ADS_3_1": "m3e",
    "ADS_HYX_32": "air2",
    "ADS_HYX_29": "air2",
    "ADS_3_10": "m3e",
    "ADS_HX_26": "mini3pro",
    "ADS_WZY_22": "m3e",
    "ADS_WZY_17": "m3e",
    "ADS_KHR_19": "m3e",
    "ADS_WZY_20": "m3e",
    "ADS_HYX_31": "air2",
    "ADS_HYX_30": "air2",
}


async def main(apply: bool) -> None:
    async with SessionContext() as session:
        result = await session.execute(
            select(Video.sha256, Video.storage_path, Video.device_id)
            .where(Video.deleted_at.is_(None), Video.city.isnot(None))
        )
        rows = result.all()
        ads_rows = [(sha256, path, device_id) for sha256, path, device_id in rows if ADS_CODE_RE.search(path)]

        to_update: dict[str, list[bytes]] = {}  # 短代号 -> [sha256,...]
        already_has_device = 0
        not_in_scope = 0

        for sha256, path, device_id in ads_rows:
            code = ADS_CODE_RE.search(path).group(1)
            model_tag = CLEAN_CODE_MODELS.get(code)
            short_code = ENCODER_TO_SHORT_CODE[model_tag] if model_tag else CODE_TO_SHORT_MODEL_BATCH2.get(code)
            if short_code is None:
                not_in_scope += 1
                continue
            if device_id is not None:
                # 已经有device_id的不覆盖——这个脚本只管"之前完全没有"的那批，
                # 不负责纠正已有数据
                already_has_device += 1
                continue
            to_update.setdefault(short_code, []).append(sha256)

        print(f"ADS老数据总视频数: {len(ads_rows)}")
        print(f"不在已确认型号的code范围内，跳过(含ADS_GZX_18等仍未知的): {not_in_scope}")
        print(f"已经有device_id(不覆盖): {already_has_device}")
        for short_code, shas in to_update.items():
            print(f"将写入 device={short_code}: {len(shas)}条")
        total_to_write = sum(len(v) for v in to_update.values())
        print(f"共{total_to_write}条视频将被更新")

        if apply:
            for short_code, shas in to_update.items():
                device_id = await _get_or_create_device(session, short_code)
                for sha256 in shas:
                    video = await session.get(Video, sha256)
                    video.device_id = device_id
            await session.commit()
            print("已写入数据库(--apply)")
        else:
            print("这是dry-run，没有真的写入数据库，确认上面统计没问题后加 --apply 重新跑一遍")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="不加这个参数只是dry-run，确认没问题后加这个才真的写入")
    args = parser.parse_args()
    asyncio.run(main(args.apply))
