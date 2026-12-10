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
   阈值)——三帧互相对不上，判定`Video.visual_stable=False`，这条视频
   自己拍摄内容就不连贯(可能中途大幅转向/变焦/飞去了别的地方)，跟
   `is_stable=False`(GPS轨迹不稳)是同一类问题、不同维度，2026-12-09
   跟人确认整条排除出聚类，不会再被拿去跟任何锚点比对，`location_id`
   最后会设回空(main()里统一处理)。自检通过的则`visual_stable=True`。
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

默认只处理`backfill_ads_legacy_locations.py`这批的产出(site以`ADS_`开头)；
`--scope non-ads`可以切到"新数据"(走`session_naming.py`规范命名的
location，数据量小得多，3161条vs ADS的22507条，适合先验证整套逻辑)，
`--scope all`两边都处理。

用法：
    uv run python scripts/visual_filter_ads_locations.py [--concurrency 16]
    # 不加--apply是dry-run，打印每个location的分组结果(每组锚点是谁、
    # 成员有哪些、游离池多轮递归的情况)，确认没问题再加--apply正式写
    #     uv run python scripts/visual_filter_ads_locations.py --apply
    # --concurrency控制同时抽帧/比对几条视频(2026-12-10加，默认16，
    # 跟refresh_srt_fields.py同一个量级)，这批数据量大、单线程跑一次要
    # 好几天，production机子上NAS还有别的任务在抢资源，不并发基本跑不完
"""
import argparse
import asyncio
import shutil
import string
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from itertools import combinations  # noqa: E402

from sqlalchemy import select, true  # noqa: E402

from app.db import SessionContext  # noqa: E402
from app.models import Location, Video  # noqa: E402
from app.services.location_history import record_change  # noqa: E402
from app.services.location_visual_match import compare_frames  # noqa: E402
from app.services.notifier import send_feishu_message  # noqa: E402
from app.services.video_metadata import probe_video  # noqa: E402

_FRAME_POSITIONS = ("first", "middle", "last")
_MAX_ROUNDS = 20  # 防御性上限，正常情况不会跑到这么多轮
_EXTRACT_RETRIES = 3  # NAS网络抖动/短线导致的抽帧失败，重试几次再放弃
_RETRY_BACKOFF_SECONDS = 2.0

PREFIX_LOCATION_CLUSTERING = "【地点聚类】"
# 一个location视觉拆出超过这个数量的子location，说明这个GPS簇本身可能
# 混了好几个真实地方(不只是个别视频拍差了)，直接飞书提醒人去看，不等到
# 更夸张的数字(2026-12-09跟人确认，先定5，不是之前讨论过的12)
FRAGMENT_ALERT_THRESHOLD = 5

# 锚点帧缓存的持久化目录——本地盘(不是NAS网络挂载)，暂时先放这里，以后
# 跟NAS管理同学对齐后只用改这一个常量，不用改调用它的逻辑
FRAMES_STORAGE_DIR = Path("/mnt/Expansion2/location_representative_frames")


def _is_valid_image(path: str) -> bool:
    """只看文件存在、非空不够——NAS网络抖动可能生成一个"看起来存在"但
    内容被截断/损坏的文件(比如ffmpeg还没写完连接就断了)。这里用cv2真的
    解码一遍，解不出来就算无效，逼着调用方重试，而不是把一张坏图喂给
    后面的SIFT比对(SIFT对坏图通常是直接找不到关键点，不会报错，容易
    被误判成"真的对不上"而不是"图本身就有问题")。"""
    import cv2

    if not Path(path).is_file() or Path(path).stat().st_size == 0:
        return False
    img = cv2.imread(path)
    return img is not None


def extract_frame_at(video_path: str, timestamp_seconds: float, output_path: str) -> None:
    """跟backfill_visual_match_group.py同一个小变体：加-ss定位到指定秒数，
    不改共享的生产函数`location_visual_match.extract_frame`(那个只截第一帧)。

    2026-12-09加重试：NAS是网络挂载，短暂的网络抖动/短线会让单次ffmpeg
    调用失败或者产出截断的坏图——这个脚本抽出来的帧要长期当"锚点"反复复用
    (见Location.representative_frame_path)，宁可多试几次、慢一点，也不能
    把一次偶然的网络抖动误判成"这条视频/这一帧真的有问题"。"""
    last_error: str | None = None
    for attempt in range(1, _EXTRACT_RETRIES + 1):
        try:
            proc = subprocess.run(
                [
                    "ffmpeg", "-y", "-ss", str(max(timestamp_seconds, 0.0)),
                    "-i", str(video_path), "-vframes", "1", "-q:v", "2", str(output_path),
                ],
                capture_output=True, text=True, timeout=30,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            last_error = str(exc)
        else:
            if proc.returncode == 0 and _is_valid_image(output_path):
                return
            last_error = proc.stderr or "ffmpeg返回非0或产出的图片解不出来(可能是截断的坏图)"
        if attempt < _EXTRACT_RETRIES:
            import time

            time.sleep(_RETRY_BACKOFF_SECONDS)
    raise ValueError(f"截图提取失败(重试{_EXTRACT_RETRIES}次仍失败): {last_error}")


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
        except ValueError as exc:
            print(f"      [警告] {tag}_{position} 抽帧失败: {exc}", flush=True)
            continue
        frames[position] = frame_path
    return frames if len(frames) == 3 else None


_COMPARE_TIMEOUT_SECONDS = 180.0  # 单次SIFT+RANSAC比对的超时——2026-12-10
# 生产环境实测发现：ffmpeg抽帧本身有超时保护，但compare_frames这个纯CPU
# 调用完全没有，某一对图片一旦触发SIFT的病态情况(卡死不返回)，这个
# semaphore槽位会永久占住不释放——多撞上几次，16个并发槽位会被陆续耗光，
# 整条流水线表现成"进程还活着、线程数一直涨、但完全没有新进度"。
#
# 2026-12-10当天再次实测：生产机当时load average 200-300+(80核超卖3-4倍)，
# 单独跑SIFT detectAndCompute隔离测试只要4.6秒，但在这种负载下一次完整
# compare_frames(2次SIFT+匹配+RANSAC)排队等CPU能轻松超过60秒——不是SIFT
# 真的卡死，是机器太挤。原来60秒的阈值在这种负载下几乎每次都会触发，而且
# (在这次修复之前)超时被错误当成"真的比对不一致"，导致几乎全部视频被
# 错判visual_stable=False。现在超时已经单独处理、不会再污染判定结果，
# 但阈值还是调宽到180秒，减少"明明没问题只是排队"触发超时、把这条视频
# 打成inconclusive(浪费这次机会、要等下一轮重试)的频率。


async def _compare_frames_with_timeout(path_a: str, path_b: str) -> dict:
    """compare_frames包一层超时——用asyncio.wait_for只能让调用方(asyncio
    任务)不再傻等，不能真的强制杀掉卡住的那个OS线程(Python没有安全的办法
    强行终止一个正在执行C扩展代码的线程)，所以超时之后那个线程会变成
    "泄漏"的，继续占着一点CPU直到整个脚本进程退出——但至少不会让semaphore
    槽位/事件循环被永久拖死，这是能做到的最好权衡。

    2026-12-10修复一个真实事故：超时结果原来跟"SIFT真的判定不匹配"用的
    是同一个`auto_accepted=False`，production机子负载暴涨到load 300+、
    swap打满的时候，几乎每一次比对都触发了60秒超时，而不是真的拍到了
    不一样的画面——但代码把这些超时全部当成"真的不匹配"，导致几乎全部
    视频被错误判定visual_stable=False、整条排除出聚类。这是严重bug，
    已经产生过一次错误的dry-run结果(没有--apply，没有真的写库，但必须
    修复才能继续跑)。修复：超时和"真的不匹配"必须是两个不同的结果，
    这里加一个独立的`timed_out`标记，调用方必须分开处理，不能混为一谈。"""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(compare_frames, path_a, path_b), timeout=_COMPARE_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        return {
            "matched": False, "inliers": 0, "inlier_ratio": 0.0, "auto_accepted": False,
            "auto_reason": f"SIFT比对超过{_COMPARE_TIMEOUT_SECONDS:.0f}秒未完成(机器负载过高，不代表真的不匹配)",
            "timed_out": True,
        }


# 自检/锚点比对的三态结果——"inconclusive"专门给超时用，调用方必须区分
# "真的确认不一致"(ok_false)和"没法确认"(inconclusive)，不能像2026-12-10
# 那次事故一样把两者混为一谈
_RESULT_OK_TRUE = "ok_true"
_RESULT_OK_FALSE = "ok_false"
_RESULT_INCONCLUSIVE = "inconclusive"


async def frames_self_consistent(frames: dict[str, str]) -> str:
    """锚点自检：首/中/尾三帧互相两两比。返回三态：ok_true(全部一致)、
    ok_false(确认了至少一对不一致，不是超时)、inconclusive(至少一次
    比对超时，没法下结论，不能当成ok_false处理)。"""
    for pos_a, pos_b in combinations(_FRAME_POSITIONS, 2):
        verdict = await _compare_frames_with_timeout(frames[pos_a], frames[pos_b])
        if verdict.get("timed_out"):
            return _RESULT_INCONCLUSIVE
        if not verdict["auto_accepted"]:
            return _RESULT_OK_FALSE
    return _RESULT_OK_TRUE


async def matches_anchor(anchor_frames: dict[str, str], video_frames: dict[str, str]) -> tuple[str, str]:
    """返回(三态结果, 原因文字)——同frames_self_consistent的三态约定。"""
    for position in _FRAME_POSITIONS:
        verdict = await _compare_frames_with_timeout(anchor_frames[position], video_frames[position])
        if verdict.get("timed_out"):
            return _RESULT_INCONCLUSIVE, f"{position}帧比对超时"
        if not verdict["auto_accepted"]:
            return _RESULT_OK_FALSE, f"{position}帧不匹配: {verdict['auto_reason']}"
    return _RESULT_OK_TRUE, ""


@dataclass
class Group:
    anchor: Video
    anchor_frames: dict[str, str]  # 锚点的首/中/尾三帧临时路径，用来持久化缓存
    members: list[Video]
    round_no: int  # 第1轮(=1)留在原location，第2轮起新建location


async def _extract_and_match(
    video: Video,
    anchor_frames: dict[str, str],
    frames_dir: str,
    tag: str,
    semaphore: asyncio.Semaphore,
) -> tuple[Video, str]:
    """并发worker：抽一条视频的三帧、跟锚点比，丢进asyncio.to_thread里跑
    (ffmpeg子进程+cv2解码+SIFT都是阻塞调用，不占事件循环)，外层
    semaphore控制同时跑多少个，避免NAS/CPU被瞬间打满。返回三态结果
    (同matches_anchor的约定)，抽帧失败也算inconclusive，不是"确认不匹配"。"""
    async with semaphore:
        video_frames = await asyncio.to_thread(extract_three_frames, video.storage_path, frames_dir, tag)
        if video_frames is None:
            return video, _RESULT_INCONCLUSIVE
        result, _reason = await matches_anchor(anchor_frames, video_frames)
        return video, result


async def cluster_visually(
    pool: list[Video],
    frames_dir: str,
    tag_prefix: str,
    semaphore: asyncio.Semaphore,
    round_no: int = 1,
) -> tuple[list[Group], list[Video], list[Video]]:
    """对一个待分组池递归分组。返回(分出来的组列表, 最终没法自动处理的
    残留视频列表, 因为自检不通过被整条排除出聚类的视频列表)——残留视频
    原样保留在它们目前的location，不动；被排除的视频(visual_stable=False)
    不参与任何分组，等main()把它们的location_id设回空。

    找锚点那一步(自检、按候选顺序试)保持串行——通常1-2个候选就够，
    串行开销很小；真正的大头是"剩余成员分别跟锚点比"这一步(大location
    可能有几百条)，这一步用semaphore控制的并发跑，2026-12-10因为
    production机子上单线程跑太慢(NAS+另一个无关的ffmpeg任务抢资源)
    改的。"""
    if len(pool) < 2:
        return [], pool, []  # 不足2条没法谈"簇内一致性"，原样留着

    by_duration = sorted(pool, key=lambda v: v.duration_seconds or 0, reverse=True)
    anchor = None
    anchor_frames = None
    extract_failed = 0
    inconclusive_candidates = 0
    unstable: list[Video] = []
    for candidate in by_duration:
        tag = f"{tag_prefix}_r{round_no}_cand{candidate.sha256.hex()[:10]}"
        async with semaphore:
            # 2026-12-10补：挑锚点这步虽然在单个location内部是串行的，
            # 但现在是跨location并发跑cluster_visually，每个location各自
            # 串行挑锚点这步如果不包进同一个semaphore，叠加起来实际并发
            # ffmpeg数会远超预期的concurrency——必须跟_extract_and_match
            # 抢同一个池子，才能保证"同一时刻全局最多concurrency个重活"
            # 这个约束在任何阶段都成立
            candidate_frames = await asyncio.to_thread(extract_three_frames, candidate.storage_path, frames_dir, tag)
            if candidate_frames is not None:
                consistency = await frames_self_consistent(candidate_frames)
            else:
                consistency = None
        if candidate_frames is None:
            extract_failed += 1
            continue
        if consistency == _RESULT_OK_TRUE:
            candidate.visual_stable = True
            anchor, anchor_frames = candidate, candidate_frames
            break
        if consistency == _RESULT_INCONCLUSIVE:
            # 2026-12-10修复：超时不等于"确认不一致"，不能在没有真的
            # 比对出结果的情况下就判visual_stable=False——换下一个候选
            # 试，这条视频留在池子里，不排除、也不判定
            inconclusive_candidates += 1
            continue
        # 这里是consistency == _RESULT_OK_FALSE：真的比对出了"三帧互相
        # 对不上"，不是超时——2026-12-09跟人确认，等同于is_stable=False
        # 的严重程度(只是维度换成画面内容而不是GPS轨迹)，整条排除出聚类，
        # 不会再被拿去跟任何锚点比对，不留侥幸匹配上的可能性
        candidate.visual_stable = False
        unstable.append(candidate)

    remaining_pool = [v for v in pool if v not in unstable]
    if unstable:
        print(
            f"    [{tag_prefix}/第{round_no}轮] {len(unstable)}个视频自己首/中/尾互相对不上(非超时，"
            f"真实比对结果)，判定visual_stable=False，整条排除出聚类"
        , flush=True)
    if inconclusive_candidates:
        print(
            f"    [{tag_prefix}/第{round_no}轮] ⚠️ {inconclusive_candidates}个候选锚点自检超时"
            f"(机器负载过高，不是真的比对出不一致)，已跳过、不判定visual_stable，留在池子里"
        , flush=True)

    if anchor is None:
        if len(remaining_pool) >= 2:
            print(
                f"    [{tag_prefix}/第{round_no}轮] 排除掉不稳定的之后还剩{len(remaining_pool)}条，"
                f"但找不到能自检通过的锚点(抽帧失败{extract_failed}个，自检超时{inconclusive_candidates}个)，"
                f"原样保留，需要人工看"
            , flush=True)
        return [], remaining_pool, unstable

    to_match = [v for v in remaining_pool if v is not anchor]
    results = await asyncio.gather(*(
        _extract_and_match(
            video, anchor_frames, frames_dir,
            f"{tag_prefix}_r{round_no}_v{video.sha256.hex()[:10]}", semaphore,
        )
        for video in to_match
    ))
    matched = [anchor]
    unmatched = []
    inconclusive_members = 0
    for video, result in results:
        if result == _RESULT_OK_TRUE:
            matched.append(video)
        else:
            if result == _RESULT_INCONCLUSIVE:
                inconclusive_members += 1
            unmatched.append(video)

    print(
        f"    [{tag_prefix}/第{round_no}轮] 锚点={anchor.sha256.hex()[:10]}，本组{len(matched)}条，"
        f"剩余游离{len(unmatched)}条" + (f"(其中{inconclusive_members}条是超时/抽帧失败，不是真的确认对不上)" if inconclusive_members else "")
    , flush=True)
    groups = [Group(anchor=anchor, anchor_frames=anchor_frames, members=matched, round_no=round_no)]

    if len(unmatched) >= 2 and round_no < _MAX_ROUNDS:
        sub_groups, residual, sub_unstable = await cluster_visually(
            unmatched, frames_dir, tag_prefix, semaphore, round_no + 1
        )
        groups.extend(sub_groups)
        return groups, residual, unstable + sub_unstable
    return groups, unmatched, unstable


def persist_representative_frames(site: str, anchor_frames: dict[str, str]) -> dict[str, str]:
    """把锚点三帧从临时目录拷贝到持久化目录(FRAMES_STORAGE_DIR)，文件名用
    site打头，不会跟别的location冲突；返回新路径，写进Location.
    representative_frames。拷贝失败(比如目录没权限/磁盘问题)不抛异常中断
    整个脚本——这是锦上添花的缓存，不是这次拆分/重组本身的必要条件，拷贝
    失败只打印警告，下次视觉检查会被迫重新抽帧，但不影响这次的分组结果。"""
    FRAMES_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    saved: dict[str, str] = {}
    for position, src in anchor_frames.items():
        dest = FRAMES_STORAGE_DIR / f"{site}_{position}.jpg"
        try:
            shutil.copyfile(src, dest)
        except OSError as exc:
            print(f"    [警告] {site}的{position}帧持久化失败: {exc}", flush=True)
            continue
        saved[position] = str(dest)
    return saved


def _next_letters():
    """a, b, c, ..., z, aa, ab, ... 不设上限。"""
    for n in range(1, 10**6):
        letters = ""
        k = n
        while k > 0:
            k, rem = divmod(k - 1, 26)
            letters = string.ascii_lowercase[rem] + letters
        yield letters


async def main(apply: bool, concurrency: int, scope: str) -> None:
    frames_dir = Path(f"/tmp/visual_filter_ads_frames_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}")
    frames_dir.mkdir(parents=True, exist_ok=True)
    print(f"抽出来的帧留存在: {frames_dir}（不会自动清理，方便事后人工核对）", flush=True)
    print(f"并发度={concurrency}，scope={scope}", flush=True)
    semaphore = asyncio.Semaphore(concurrency)

    async with SessionContext() as session:
        # 2026-12-10加scope参数：脚本名字虽然叫ads_locations，但同一套
        # 视觉一致性检查对"新数据"(走session_naming.py规范命名的location，
        # site不以ADS_开头)同样适用——新数据量小(3161条vs ADS的22507条)，
        # 适合先用来快速验证整套逻辑(锚点自检/超时处理/递归分组)有没有
        # 跑对，不用在ADS这个大数据集上死等。
        if scope == "ads":
            site_filter = Location.site.startswith("ADS_")
        elif scope == "non-ads":
            site_filter = ~Location.site.startswith("ADS_")
        else:  # "all"
            site_filter = true()
        result = await session.execute(select(Location).where(site_filter))
        locations = result.scalars().all()
        print(f"待检查location数: {len(locations)}", flush=True)

        # 先把每个location的成员数都查出来，按从少到多处理——成员少的
        # location几秒钟就出结果，能尽早看到进度在动，不用干等着大location
        # (几百条成员)先跑完才看到第一行输出
        loc_members: dict[int, list[Video]] = {}
        for loc in locations:
            loc_members[loc.id] = (
                await session.execute(select(Video).where(Video.location_id == loc.id))
            ).scalars().all()
        locations = sorted(locations, key=lambda loc: len(loc_members[loc.id]))

        eligible = [(loc, loc_members[loc.id]) for loc in locations if len(loc_members[loc.id]) >= 2]
        print(
            f"开始并发聚类计算：{len(eligible)}个location共享并发度={concurrency}"
            f"(不是每个location各自16个，是全部location一起抢这16个槽位，"
            f"小location不会浪费并发能力)",
            flush=True,
        )

        async def _compute_one(loc: Location, members: list[Video]):
            groups, residual, unstable = await cluster_visually(members, str(frames_dir), loc.site, semaphore)
            return loc, groups, residual, unstable

        # 聚类计算阶段(抽帧+SIFT比对)完全不碰数据库——video.visual_stable
        # 只是ORM对象的内存属性赋值，真正的DB写入(record_change/新建
        # location/commit)全部挪到下面这个阶段之后、串行做，因为同一个
        # AsyncSession不能被多个协程并发操作，并发只对不碰DB的计算部分
        # 安全
        compute_results = await asyncio.gather(*(_compute_one(loc, members) for loc, members in eligible))
        print(f"\n并发计算全部完成({len(eligible)}个location)，开始串行写入...\n", flush=True)

        total_new_groups = 0
        total_moved = 0
        total_unstable = 0
        for loc, groups, residual, unstable in compute_results:
            print(f"[{loc.site}]", flush=True)
            if residual:
                print(f"    最终残留{len(residual)}条未能自动分组，原样留在{loc.site}，不动", flush=True)
            if unstable:
                total_unstable += len(unstable)
                print(
                    f"    共{len(unstable)}条判定visual_stable=False，"
                    f"{'将' if apply else '会'}清空location_id", flush=True
                )
                if apply:
                    for video in unstable:
                        record_change(
                            session,
                            entity_type="video",
                            entity_id=video.sha256.hex(),
                            field_name="location_id",
                            old_value=str(video.location_id),
                            new_value=None,
                            changed_by=None,
                            reason=(
                                "visual_filter_ads_locations.py: 首/中/尾三帧互相对不上"
                                f"(visual_stable=False)，等同is_stable=False处理，排除出聚类；"
                                f"抽帧留存于{frames_dir}"
                            ),
                        )
                        video.location_id = None

            new_group_sites: list[str] = []
            letters = _next_letters()
            for group in groups:
                if group.round_no == 1:
                    # 第1轮留在原location，不新建行，但锚点帧缓存照样要存
                    if apply:
                        loc.representative_frames = persist_representative_frames(
                            loc.site, group.anchor_frames
                        )
                    continue

                new_site = f"{loc.site}{next(letters)}"
                new_group_sites.append(new_site)
                total_new_groups += 1
                print(
                    f"    -> 新建location {new_site}，{len(group.members)}条"
                    f"(锚点{group.anchor.sha256.hex()[:10]})"
                , flush=True)
                if apply:
                    new_location = Location(
                        city=loc.city, site=new_site, threshold_meters=loc.threshold_meters
                    )
                    new_location.representative_frames = persist_representative_frames(
                        new_site, group.anchor_frames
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

            if len(new_group_sites) > FRAGMENT_ALERT_THRESHOLD:
                alert_text = (
                    f"{PREFIX_LOCATION_CLUSTERING} {loc.site} 下视觉拆分出"
                    f"{len(new_group_sites)}个子地点，超过{FRAGMENT_ALERT_THRESHOLD}个，"
                    f"建议人工核实：{', '.join(new_group_sites)}"
                )
                print(f"    ⚠️ {alert_text}", flush=True)
                if apply:
                    await send_feishu_message(alert_text)

        if apply:
            await session.commit()
            print(
                f"\n已写入数据库(--apply)：新建{total_new_groups}个location，"
                f"挪动{total_moved}条视频，{total_unstable}条判定visual_stable=False并清空location_id",
                flush=True,
            )
        else:
            print(
                f"\n这是dry-run，会新建{total_new_groups}个location、挪动{total_moved}条视频、"
                f"{total_unstable}条判定visual_stable=False，确认没问题后加 --apply 重新跑一遍",
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="不加这个参数只是dry-run，确认没问题后加这个才真的写入")
    parser.add_argument(
        "--concurrency", type=int, default=16,
        help="同时跑几个视频的抽帧+比对，默认16——跟refresh_srt_fields.py同样的量级，"
             "NAS扛不住就往下调，想更快可以往上调",
    )
    parser.add_argument(
        "--scope", choices=["ads", "non-ads", "all"], default="ads",
        help="处理哪些location——ads(默认，site以ADS_开头，老数据清洗)、"
             "non-ads(新数据，走session_naming.py规范命名的)、all(两边都要)",
    )
    args = parser.parse_args()
    asyncio.run(main(args.apply, args.concurrency, args.scope))
