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
2. 候选锚点抽首/中/尾三帧，先自检首尾2帧是否一致(同一套compare_frames+
   auto_accepted阈值，2026-12-11根人确认从"三帧互相两两比"砍成"只比
   首尾2帧"，中间帧没带来额外信心，只拖慢速度)——首尾对不上，判定
   `Video.visual_stable=False`，这条视频自己拍摄内容就不连贯(可能中途
   大幅转向/变焦/飞去了别的地方)，跟`is_stable=False`(GPS轨迹不稳)是
   同一类问题、不同维度，2026-12-09跟人确认整条排除出聚类，不会再被拿去
   跟任何锚点比对，`location_id`最后会设回空(main()里统一处理)。自检
   通过的则`visual_stable=True`。锚点三帧仍然全部保留，最终选中的锚点
   会把三帧都存进representative_frames给人工复核看。
3. 自检通过的锚点，拿去跟池子里其余每条视频比——2026-12-11根人确认从
   "首/中/尾三帧分别比、任意1帧不匹配就不算同组"砍成"只比首帧"：判断
   "是不是同一个位置"首帧对齐基本就够，member视频数量是真正的大头(一个
   location动辄几十几百条)，这里是提速的主要来源；member现在也只抽首帧
   (不再抽中/尾帧，见extract_first_frame)，不只是比对次数变少，连抽帧
   这步本身也少了2/3的ffmpeg调用。
4. 跟锚点同组的这批，如果这是第一轮，直接留在原location不动；第二轮
   及以后每一组都新建一个location。
5. 没跟上锚点的那批("游离池")，只要还有≥2条，回到第1步重新找锚点、
   重新分组——递归下去，直到游离池空了，或者连续一轮都找不出任何能
   自检通过的锚点(整池子都不稳，放弃自动处理，原样保留、打印警告留
   给人工看)。

2026-12-10再次改(跟人确认的新约束)：学生那边已经开始把location_id合并
进location_name用了，已有的location_id(尤其是第一轮留在原location的
那个"大头")不能因为这套自动检查而发生大的变动——真正应该被拆出去的，
只能是"确认看出不一样"(ok_false)的视频；"没法确认"(inconclusive，
比如比对超时/抽帧失败)的视频，不能因为暂时没法判断就被挪出大头、
送进"游离池"递归重新分组——那样等于让机器负载的偶然波动决定了location_id
该怎么变，跟"大头要稳定"的要求直接冲突。所以第3步的三态结果现在这样
处理：ok_true和inconclusive都留在锚点这一组(第一轮=大头不动，不管
是真的匹配还是没法确认)；只有ok_false才会被送进游离池、参与递归拆分。
被保留下来的inconclusive视频会单独计数打印、存进`results.jsonl`每组的
`inconclusive_sha256`里，方便事后人工抽查"这些到底是真的一样还是侦察
不到的巧合"，但自动流程不会因为它们而去动已有的location_id。

site命名：第二轮起新建的每一组，site=`{原site}{字母}`(比如原location是
`ADS_YL_13_1`，第一组新location叫`ADS_YL_13_1a`，第二组`ADS_YL_13_1b`，
不管这一组是1条视频还是好几条，按字母顺延)——用字母不用数字后缀，是因为
`backfill_ads_legacy_locations.py`判断"这个site是不是属于某个code家族、
该编到第几号"用的是"前缀匹配+纯数字后缀"，字母后缀不会被那套自动编号
逻辑误认成同一批GPS聚类产出的新簇，不用改现有脚本。

本脚本只做"拆分/重组"不做"跨location合并"——GPS因为飘导致一个地方被
拆成好几个独立location这种情况，交给人去Groups页面手动合并。

复用`app/services/location_visual_match.py`的`compare_frames`(SIFT+RANSAC，
阈值内点数≥12、内点率≥0.35，跟extern/AD_pipeline_1的match_policy.
with_auto_acceptance一致，2026-12-09确认过两边口径对得上，不用改)。

默认只处理`backfill_ads_legacy_locations.py`这批的产出(site以`ADS_`开头)；
`--scope non-ads`可以切到"新数据"(走`session_naming.py`规范命名的
location，数据量小得多，3161条vs ADS的22507条，适合先验证整套逻辑)，
`--scope all`两边都处理。

2026-12-10改：这个脚本现在**只算不写库**——production机子负载极不稳定，
算一遍可能要好几个小时，不该每次"要不要入库"都重新跑一遍。算完一个
location就立刻把结果(这个location分出了哪几组、每组锚点是谁、哪些视频
被判定visual_stable=False)追加写一行进`<frames_dir>/results.jsonl`(不是
等全部location都算完才一次性写，见下面"断点续跑"那条)，review这份结果
没问题之后，用`scripts/apply_visual_filter_results.py`读这份JSONL去
写库——那个脚本只做DB写入，不碰ffmpeg/SIFT，秒级完成，想什么时候写、
写几次都行，不用重新跑这个慢流程。

2026-12-10再改：支持断点续跑——这批数据大小分布极不均匀(有的location
2条，有的635条)，一次完整跑下来可能要很多小时，中途进程被杀/机器重启
不该前功尽弃。`results.jsonl`一行一个location、算完立刻追加写，重跑时
传`--output-dir <之前打印出来的frames_dir>`，会跳过已经完整写过的
location(要求整行能被完整parse成JSON，写了一半的不算，对应location
会重新算)，只处理还没算过的。

2026-12-10再加一条约束(跟人确认)：`representative_frames`已经有值的
location会被跳过，不会再处理——这代表这个location已经apply过、锚点
已经定案，location_id不该再变(下游学生已经在用了，反复变动会导致大量
返工)。这个脚本每次都从头重新挑锚点，如果不跳过已定案的，重跑一遍可能
因为机器负载不同挑出不同的候选锚点，进而让本来稳定的结果发生变化——
不是画面真的变了，纯粹是锚点选择本身不是完全确定性的。已经定案的
location以后只应该通过任务3(增量入库视觉校验，拿缓存的锚点帧比对新
视频，还没实现)去碰，这个批量脚本不再碰。

用法：
    uv run python scripts/visual_filter_ads_locations.py [--concurrency 16] [--scope ads]
    # --concurrency控制同时抽帧/比对几条视频(2026-12-10加，默认16，
    # 跟refresh_srt_fields.py同一个量级)，这批数据量大、单线程跑一次要
    # 好几天，production机子上NAS还有别的任务在抢资源，不并发基本跑不完
"""
import argparse
import asyncio
import json
import os
import string
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select, true  # noqa: E402

from app.db import SessionContext  # noqa: E402
from app.models import Location, Video  # noqa: E402
from app.services.location_visual_match import compare_frames  # noqa: E402
from app.services.notifier import send_feishu_message  # noqa: E402
from app.services.video_metadata import probe_video  # noqa: E402

# 2026-12-10加：results.jsonl/meta.json不再写/tmp——/tmp重启会被清空，
# 断点续跑的意义就没了。改成放仓库自己的工作目录(tmp/是repo .gitignore
# 里已经忽略的路径，不会被commit)，不放/mnt/Expansion2——跟人确认过：
# NAS盘是做持久化的，不是用来存这种会被不断创建/删除的小碎文件的，而且
# 本地SSD更快；也不放系统/tmp(/dev/nvme0n1p2根分区只剩50多G，这个工作区
# 跟根分区是同一块盘，所以"不大"这件事要靠下面的清理逻辑保证，不是因为
# 换了个目录就自动成立)。候选锚点/被比对成员的帧用完即删(见下面
# _cleanup_frames)，只留最后选中的锚点帧活到写进results.jsonl那一刻，
# 真正长期保留、被数据库引用的锚点帧由apply_visual_filter_results.py
# 拷贝到另一个专门的持久目录(FRAMES_STORAGE_DIR，在/mnt/Expansion2上)。
_DEFAULT_SCRATCH_BASE = Path(__file__).resolve().parent.parent.parent / "tmp" / "visual_filter_scratch"

_FRAME_POSITIONS = ("first", "middle", "last")
_MAX_ROUNDS = 20  # 防御性上限，正常情况不会跑到这么多轮
_EXTRACT_RETRIES = 3  # NAS网络抖动/短线导致的抽帧失败，重试几次再放弃
_RETRY_BACKOFF_SECONDS = 2.0

PREFIX_LOCATION_CLUSTERING = "【地点聚类】"
# 一个location视觉拆出超过这个数量的子location，说明这个GPS簇本身可能
# 混了好几个真实地方(不只是个别视频拍差了)，直接飞书提醒人去看，不等到
# 更夸张的数字(2026-12-09跟人确认，先定5，不是之前讨论过的12)
FRAGMENT_ALERT_THRESHOLD = 5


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


def extract_first_frame(video_path: str, frames_dir: str, tag: str) -> dict[str, str] | None:
    """2026-12-11加：跟人确认，判断"是否同一个位置"只看首帧对不对齐就够，
    不用再抽中/尾帧跟锚点比——member视频数量是真正的大头(一个location
    动辄几十几百条)，之前每条都抽3帧+比3次，这里砍成抽1帧+比1次，是这次
    提速的主要来源(之前跑了大半夜还没跑完非ADS这批，核心瓶颈就是这个)。
    只给"跟锚点比对"这一步用；候选锚点自己的自检(frames_self_consistent)
    和最终选中的锚点仍然用extract_three_frames，因为(a)自检这次改成只
    比首尾2帧，还是需要首尾两帧；(b)选中的锚点三帧要存进representative_
    frames给人工复核看，不能只有首帧。"""
    duration = probe_video(video_path)["duration_seconds"]
    if not duration:
        return None
    frame_path = str(Path(frames_dir) / f"{tag}_first.jpg")
    try:
        extract_frame_at(video_path, 0.0, frame_path)
    except ValueError as exc:
        print(f"      [警告] {tag}_first 抽帧失败: {exc}", flush=True)
        return None
    return {"first": frame_path}


def _cleanup_frames(frames: dict[str, str] | None) -> None:
    """2026-12-10加：跟人确认过，候选锚点(没选上的)和被比对的成员视频，
    它们的帧用完就删，不长期留着——只有最终选中的锚点帧要活到写进
    results.jsonl那一刻(后面apply_visual_filter_results.py会把它拷到
    持久盘)。这个工作目录现在挪到跟代码同一块盘(根分区只剩50多G)，
    "不大"这件事得靠主动清理保证，不能指望跑完几万条视频的帧全堆着
    没事。删不掉(文件已经不在/权限问题)不算错误，忽略。"""
    if not frames:
        return
    for path in frames.values():
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass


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
            "inconclusive": True,  # 跟location_visual_match.py里"没法比较"那类结果统一口径
        }


# 自检/锚点比对的三态结果——"inconclusive"专门给超时用，调用方必须区分
# "真的确认不一致"(ok_false)和"没法确认"(inconclusive)，不能像2026-12-10
# 那次事故一样把两者混为一谈
_RESULT_OK_TRUE = "ok_true"
_RESULT_OK_FALSE = "ok_false"
_RESULT_INCONCLUSIVE = "inconclusive"


async def frames_self_consistent(frames: dict[str, str]) -> str:
    """锚点自检：2026-12-11根人确认改成只比首尾2帧(原来是首/中/尾三帧
    互相两两比，3次比对)——中间帧没带来额外信心，只拖慢速度，首尾对得上
    基本就能说明这条视频整个拍摄过程没有剧烈跳变/转场/飞去别的地方。
    返回三态：ok_true(一致)、ok_false(确认了不一致，不是超时/没法比较)、
    inconclusive(超时，或者SIFT根本没法完成比对——比如纯水面/天空/黑屏
    这种特征点天然就少的画面，2026-12-10修复：这类情况之前跟"真的确认
    不一致"用同一个auto_accepted=False，混为一谈，是跟超时那次事故同一类
    问题)。"""
    verdict = await _compare_frames_with_timeout(frames["first"], frames["last"])
    if verdict.get("timed_out") or verdict.get("inconclusive"):
        return _RESULT_INCONCLUSIVE
    if not verdict["auto_accepted"]:
        return _RESULT_OK_FALSE
    return _RESULT_OK_TRUE


async def matches_anchor(anchor_frames: dict[str, str], video_frames: dict[str, str]) -> tuple[str, str]:
    """返回(三态结果, 原因文字)——2026-12-11根人确认改成只比首帧(原来是
    首/中/尾三帧全比，任意1帧不匹配就算不同组)：判断"是不是同一个位置"
    首帧对齐基本就够，member视频数量是真正的大头，三帧全比太慢。
    video_frames现在只有"first"这一个key(见extract_first_frame)，
    anchor_frames仍然是三帧全的dict(锚点要存三帧给人工复核)，这里只取
    它的"first"。三态约定同frames_self_consistent。"""
    verdict = await _compare_frames_with_timeout(anchor_frames["first"], video_frames["first"])
    if verdict.get("timed_out"):
        return _RESULT_INCONCLUSIVE, "首帧比对超时"
    if verdict.get("inconclusive"):
        return _RESULT_INCONCLUSIVE, "首帧没法完成比对(特征点不够，不代表真的不一致)"
    if not verdict["auto_accepted"]:
        return _RESULT_OK_FALSE, f"首帧不匹配: {verdict['auto_reason']}"
    return _RESULT_OK_TRUE, ""


@dataclass
class Group:
    anchor: Video
    anchor_frames: dict[str, str]  # 锚点的首/中/尾三帧临时路径，用来持久化缓存
    members: list[Video]
    round_no: int  # 第1轮(=1)留在原location，第2轮起新建location
    inconclusive_members: list[Video] = field(default_factory=list)
    # 上面members里混着的、跟锚点比对"没法确认"(超时/抽帧失败)的子集——
    # 保守地留在这一组、不参与递归拆分，但单独记一份名单方便人工抽查
    # (2026-12-10新约束，见模块docstring)


async def _extract_and_match(
    video: Video,
    anchor_frames: dict[str, str],
    frames_dir: str,
    tag: str,
    semaphore: asyncio.Semaphore,
) -> tuple[Video, str]:
    """并发worker：抽一条视频的首帧、跟锚点首帧比(2026-12-11改成只抽1帧，
    见extract_first_frame)，丢进asyncio.to_thread里跑(ffmpeg子进程+cv2
    解码+SIFT都是阻塞调用，不占事件循环)，外层semaphore控制同时跑多少个，
    避免NAS/CPU被瞬间打满。返回三态结果(同matches_anchor的约定)，抽帧
    失败也算inconclusive，不是"确认不匹配"。"""
    async with semaphore:
        video_frames = await asyncio.to_thread(extract_first_frame, video.storage_path, frames_dir, tag)
        if video_frames is None:
            return video, _RESULT_INCONCLUSIVE
        result, _reason = await matches_anchor(anchor_frames, video_frames)
        # 比对结果已经算出来了，这条视频(不是锚点)的帧不用再留——锚点的帧
        # 是另外单独传进来的anchor_frames，不受这里影响
        _cleanup_frames(video_frames)
        return video, result


async def cluster_visually(
    pool: list[Video],
    frames_dir: str,
    tag_prefix: str,
    semaphore: asyncio.Semaphore,
    round_no: int = 1,
) -> tuple[list[Group], list[Video], list[Video], list[tuple[Video, str]]]:
    """对一个待分组池递归分组。返回(分出来的组列表, 最终没法自动处理的
    残留视频列表, 因为自检不通过被整条排除出聚类的视频列表, 超时/抽帧
    失败没法确认的视频名单及原因)——残留视频原样保留在它们目前的
    location，不动；被排除的视频(visual_stable=False)不参与任何分组，
    等main()把它们的location_id设回空；第4项(inconclusive_log)给上层
    汇总发飞书提醒用(2026-12-10加，见模块docstring"残留处理"那段)——
    跟人确认过：这批(backfill一次性清洗)不额外重试，单次超时/抽帧失败
    就记一条，attempts更密集的重试策略(x2递增)留给以后任务3(增量入库
    视觉校验)做，不在这个脚本里加。

    找锚点那一步(自检、按候选顺序试)保持串行——通常1-2个候选就够，
    串行开销很小；真正的大头是"剩余成员分别跟锚点比"这一步(大location
    可能有几百条)，这一步用semaphore控制的并发跑，2026-12-10因为
    production机子上单线程跑太慢(NAS+另一个无关的ffmpeg任务抢资源)
    改的。"""
    if len(pool) < 2:
        return [], pool, [], []  # 不足2条没法谈"簇内一致性"，原样留着

    by_duration = sorted(pool, key=lambda v: v.duration_seconds or 0, reverse=True)
    anchor = None
    anchor_frames = None
    extract_failed = 0
    inconclusive_candidates = 0
    unstable: list[Video] = []
    inconclusive_log: list[tuple[Video, str]] = []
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
            inconclusive_log.append((candidate, "候选锚点抽帧失败"))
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
            inconclusive_log.append((candidate, "候选锚点自检没法确认(超时或特征点不够)"))
            _cleanup_frames(candidate_frames)  # 没选上，帧不用留
            continue
        # 这里是consistency == _RESULT_OK_FALSE：真的比对出了"三帧互相
        # 对不上"，不是超时——2026-12-09跟人确认，等同于is_stable=False
        # 的严重程度(只是维度换成画面内容而不是GPS轨迹)，整条排除出聚类，
        # 不会再被拿去跟任何锚点比对，不留侥幸匹配上的可能性
        candidate.visual_stable = False
        unstable.append(candidate)
        _cleanup_frames(candidate_frames)  # 没选上，帧不用留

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
        return [], remaining_pool, unstable, inconclusive_log

    to_match = [v for v in remaining_pool if v is not anchor]
    results = await asyncio.gather(*(
        _extract_and_match(
            video, anchor_frames, frames_dir,
            f"{tag_prefix}_r{round_no}_v{video.sha256.hex()[:10]}", semaphore,
        )
        for video in to_match
    ))
    matched = [anchor]
    unmatched = []  # 只有ok_false(真的确认对不上)才会进这里，参与递归拆分
    inconclusive_members: list[Video] = []  # 超时/抽帧失败，保守地留在matched里，不拆
    for video, result in results:
        if result == _RESULT_OK_FALSE:
            unmatched.append(video)
        else:
            matched.append(video)
            if result == _RESULT_INCONCLUSIVE:
                inconclusive_members.append(video)
                inconclusive_log.append((video, "跟锚点比对没法确认(超时/抽帧失败/特征点不够)"))

    print(
        f"    [{tag_prefix}/第{round_no}轮] 锚点={anchor.sha256.hex()[:10]}，本组{len(matched)}条"
        + (f"(其中{len(inconclusive_members)}条超时/抽帧失败没法确认，保守保留在本组，建议人工抽查)" if inconclusive_members else "")
        + f"，确认视觉不一致游离{len(unmatched)}条"
    , flush=True)
    groups = [Group(
        anchor=anchor, anchor_frames=anchor_frames, members=matched, round_no=round_no,
        inconclusive_members=inconclusive_members,
    )]

    if len(unmatched) >= 2 and round_no < _MAX_ROUNDS:
        sub_groups, residual, sub_unstable, sub_inconclusive_log = await cluster_visually(
            unmatched, frames_dir, tag_prefix, semaphore, round_no + 1
        )
        groups.extend(sub_groups)
        return groups, residual, unstable + sub_unstable, inconclusive_log + sub_inconclusive_log
    return groups, unmatched, unstable, inconclusive_log


def _next_letters():
    """a, b, c, ..., z, aa, ab, ... 不设上限。"""
    for n in range(1, 10**6):
        letters = ""
        k = n
        while k > 0:
            k, rem = divmod(k - 1, 26)
            letters = string.ascii_lowercase[rem] + letters
        yield letters


async def main(concurrency: int, scope: str, output_dir: str | None, location_ids: list[int] | None = None) -> None:
    # 2026-12-10改：原来是算完全部location才一次性写一份results.json——
    # 这批数据大小分布极不均匀(有的location 2条，有的635条)，跑了好几个
    # 小时还没到大location，万一进程被杀/机器重启，之前算的全部白费。
    # 改成每算完一个location就立刻追加写一行(results.jsonl，一行一个
    # location)，重启时能跳过已经完整写过的，不用从头来——"完整写过"
    # 严格要求这一行能被完整parse成JSON，写了一半(比如正好被kill -9
    # 打断)的行不算数，对应location视为没跑完，下次会重新处理
    if output_dir:
        frames_dir = Path(output_dir)
        frames_dir.mkdir(parents=True, exist_ok=True)
        print(f"续跑，复用目录: {frames_dir}", flush=True)
    else:
        frames_dir = _DEFAULT_SCRATCH_BASE / f"visual_filter_ads_frames_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}"
        frames_dir.mkdir(parents=True, exist_ok=True)
    print(
        f"工作目录: {frames_dir}"
        f"（候选/成员帧用完即删，只有每个location最终选中的锚点帧会留到这里，"
        f"等apply_visual_filter_results.py拷到持久盘）"
    , flush=True)
    print(f"并发度={concurrency}，scope={scope}", flush=True)
    semaphore = asyncio.Semaphore(concurrency)

    results_path = frames_dir / "results.jsonl"
    meta_path = frames_dir / "meta.json"
    if not meta_path.exists():
        meta_path.write_text(json.dumps(
            {"scope": scope, "started_at": datetime.now(timezone.utc).isoformat()}, ensure_ascii=False
        ))

    done_location_ids: set[int] = set()
    if results_path.exists():
        with open(results_path) as f:
            for line_no, line in enumerate(f, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    print(
                        f"    [续跑] {results_path}第{line_no}行写了一半(没法parse)，"
                        f"忽略，对应location会重新算"
                    , flush=True)
                    continue
                done_location_ids.add(entry["original_location_id"])
        if done_location_ids:
            print(f"[续跑] 已经完整写过的location数: {len(done_location_ids)}，跳过不重算", flush=True)

        # 2026-12-10加：如果文件最后没有以换行结尾(上次正好在写一半的时候
        # 被kill -9打断，没写完整行也没写trailing \n)，这次续跑如果直接
        # 往后追加，新的一行会跟那半行粘在一起，变成两条都解析不了的垃圾——
        # 不仅丢了这次要写的新记录，连上一条真正完整的记录也可能因为粘连
        # 被拖累(如果上一条紧挨着这半行、中间也没有\n分隔)。这里主动把
        # 文件截断到最后一个完整换行处，垃圾尾巴直接丢弃，保证后面每次
        # 追加都是从一个干净的行边界开始
        raw = results_path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            last_newline = raw.rfind(b"\n")
            truncate_to = last_newline + 1 if last_newline != -1 else 0
            with open(results_path, "r+b") as f:
                f.truncate(truncate_to)
            print(
                f"    [续跑] {results_path}最后一行没有换行结尾(大概率是上次被中断)，"
                f"已截断到上一个完整行边界，避免跟接下来要追加的新行粘连"
            , flush=True)

    write_lock = asyncio.Lock()

    async def _write_entry(payload: dict) -> None:
        async with write_lock:
            with open(results_path, "a") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())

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
        if location_ids:
            # 2026-12-10加：小批量验证用——只处理指定的几个location_id，
            # 完全不管--scope(覆盖掉，不是取交集——之前写成&，导致
            # --location-ids传了非ADS的id、--scope又默认是ads，俩条件
            # 交出空集，一个location都查不到，已经实测踩过这个坑)，方便
            # 挑1-2个小的+1个中等大小的先跑通整条链路(算+apply+再次apply
            # 验证幂等)，不用在几十个甚至几千个location上等结果
            site_filter = Location.id.in_(location_ids)
            print(f"[--location-ids] 只处理指定的{len(location_ids)}个location: {location_ids}", flush=True)
        # 2026-12-10加：representative_frames已经有值的location跳过——
        # 有值说明这个location之前已经跑过这套视觉校验并且apply过，锚点已经
        # 定案(跟人确认：location_id一旦定下来就不该再变，下游学生已经在用
        # 了)。这个脚本每次都是从头重新挑锚点，不读这个缓存，如果不加这条
        # 过滤，手滑重跑一遍会把已经定案的location重新拆一遍，锚点换了、
        # 结果可能跟上次不一样——不是因为画面真的变了，纯粹是这次挑的锚点
        # 跟上次不同。跳过它们，意味着"已经定案的，以后只能通过任务3那套
        # 增量比对流程(拿缓存的锚点帧比对新视频)去碰，这个批量脚本不再碰"。
        result = await session.execute(
            select(Location).where(site_filter, Location.representative_frames.is_(None))
        )
        locations = [loc for loc in result.scalars().all() if loc.id not in done_location_ids]
        print(
            f"待检查location数: {len(locations)}"
            f"(已经定案、跳过不处理的和续跑已完整算过的都不算在内)",
            flush=True,
        )

        # 先把每个location的成员数都查出来，按从少到多处理——成员少的
        # location几秒钟就出结果，能尽早看到进度在动，不用干等着大location
        # (几百条成员)先跑完才看到第一行输出
        loc_members: dict[int, list[Video]] = {}
        for loc in locations:
            loc_members[loc.id] = (
                await session.execute(
                    # deleted_at过滤2026-12-10补：之前漏了，姐妹脚本
                    # (backfill_address_clustering.py/backfill_ads_legacy_
                    # locations.py)选同location视频时都带这个条件——软删除
                    # (重新编码/瘦身替换)的旧记录共用同一个storage_path，
                    # 混进来可能被当成候选锚点，甚至让representative_
                    # video_sha256指向一条已经下线的记录
                    select(Video).where(Video.location_id == loc.id, Video.deleted_at.is_(None))
                )
            ).scalars().all()
        locations = sorted(locations, key=lambda loc: len(loc_members[loc.id]))

        eligible = [(loc, loc_members[loc.id]) for loc in locations if len(loc_members[loc.id]) >= 2]
        print(
            f"开始并发聚类计算：{len(eligible)}个location共享并发度={concurrency}"
            f"(不是每个location各自16个，是全部location一起抢这16个槽位，"
            f"小location不会浪费并发能力)",
            flush=True,
        )
    # 2026-12-10加：session在这里就主动关掉(async with块结束)，不要带着它
    # 一路开到几个小时后计算全部结束——2026-12-10当天实际发生过一次事故：
    # 这个session除了上面几条查询之外全程什么都不干，但底层事务一直没
    # commit/关闭，变成"idle in transaction"一直占着videos/locations表的
    # 锁，把人工手动执行的ALTER TABLE、甚至生产端scanner.py自己定时任务的
    # INSERT都卡住了(靠pg_terminate_backend才解开)。下面的计算阶段(抽帧+
    # SIFT比对)完全不碰数据库——video.visual_stable只是ORM对象的内存属性
    # 赋值，不会被commit(这个脚本从不调用commit)，真正的DB写入(record_
    # change/新建location/commit)交给apply_visual_filter_results.py去做，
    # 所以提前把session关掉完全安全，没有任何逻辑依赖它还开着。

    async def _compute_one(loc: Location, members: list[Video]) -> tuple[int, int, int]:
        # 2026-12-10加：整个函数体包一层try/except——之前是asyncio.gather
        # 不带return_exceptions，任何一个location算的时候抛异常(比如SIFT
        # 在内存紧张时真的抛cv2.error)，会直接把整个gather、也就是整个
        # 计算进程拖垮，白白损失其它还在算/已经算完但还没来得及写行的
        # location。现在一个location算炸了只打印错误、不写这一行(等同于
        # "没算完"，下次续跑会重新处理这一个)，不连累其它location。
        try:
            groups, residual, unstable, inconclusive_log = await cluster_visually(
                members, str(frames_dir), loc.site, semaphore
            )
        except Exception as exc:
            print(f"[{loc.site}] ⚠️ 计算过程抛异常，这个location这次跳过(下次续跑会重新处理): {exc!r}", flush=True)
            return 0, 0, 0

        print(f"[{loc.site}]", flush=True)
        if residual:
            print(f"    最终残留{len(residual)}条未能自动分组，原样留在{loc.site}，不动", flush=True)
        if unstable:
            print(f"    共{len(unstable)}条判定visual_stable=False，会清空location_id", flush=True)

        new_group_sites: list[str] = []
        groups_payload = []
        letters = _next_letters()
        new_groups_count = 0
        moved_count = 0
        for group in groups:
            new_site = loc.site if group.round_no == 1 else f"{loc.site}{next(letters)}"
            if group.round_no > 1:
                new_group_sites.append(new_site)
                new_groups_count += 1
                moved_count += len(group.members)
                print(
                    f"    -> 新建location {new_site}，{len(group.members)}条"
                    f"(锚点{group.anchor.sha256.hex()[:10]})"
                , flush=True)
            groups_payload.append({
                "round_no": group.round_no,
                "site": new_site,  # round_no=1时就是原location自己的site，不新建
                "anchor_sha256": group.anchor.sha256.hex(),
                "anchor_frames": group.anchor_frames,
                "member_sha256": [v.sha256.hex() for v in group.members],
                # member_sha256的子集，没法确认(超时/抽帧失败)、保守留在本组，
                # 不是真的验证过匹配——人工抽查用，apply脚本不需要特殊处理
                "inconclusive_sha256": [v.sha256.hex() for v in group.inconclusive_members],
            })

        if len(new_group_sites) > FRAGMENT_ALERT_THRESHOLD:
            print(
                f"    ⚠️ {loc.site} 下视觉拆分出{len(new_group_sites)}个子地点，"
                f"超过{FRAGMENT_ALERT_THRESHOLD}个，建议人工核实：{', '.join(new_group_sites)}"
            , flush=True)

        # 2026-12-10加：这个location里凡是超时/抽帧失败没法确认的视频，
        # 汇总一条飞书提醒(不是每条都单独发一条，避免刷屏)——跟人确认过：
        # 这批(一次性backfill)不做x2递增重试，单次失败就记一条，重试策略
        # 留给以后任务3做；但"有没法确认的"这件事本身不该被悄悄吞掉，
        # 至少要让人知道哪些视频需要人工看一眼
        if inconclusive_log:
            # 2026-12-10修：真实事故——这条飞书发送本身超时(httpx.ConnectTimeout，
            # 生产机到飞书webhook的网络偶尔不通)，而这个await没有被任何try/except
            # 保护，异常从asyncio.gather一路冒泡、把整个跑了几个小时的计算进程
            # 直接带崩——更糟的是进程没有干净退出，残留的"泄漏"超时线程(见
            # _compare_frames_with_timeout的说明)继续占着CPU，看起来像还活着
            # 但其实一个新location都不会再算了。这条提醒失败不该搭上整条
            # 计算流水线和这个location已经算好的结果，单独兜底、失败只打印。
            detail = "、".join(f"{v.sha256.hex()[:10]}({reason})" for v, reason in inconclusive_log)
            try:
                await send_feishu_message(
                    f"{PREFIX_LOCATION_CLUSTERING} {loc.site} 下{len(inconclusive_log)}条视频"
                    f"SIFT比对/抽帧没法确认(超时或NAS抖动，不代表真的不一致)，建议人工看一眼："
                    f"{detail}"
                )
            except Exception as feishu_exc:
                print(f"    ⚠️ [{loc.site}] 飞书提醒发送失败(不影响这个location的计算结果): {feishu_exc!r}", flush=True)

        await _write_entry({
            "original_location_id": loc.id,
            "original_site": loc.site,
            "city": loc.city,
            "threshold_meters": loc.threshold_meters,
            "groups": groups_payload,
            "residual_sha256": [v.sha256.hex() for v in residual],
            "unstable_sha256": [v.sha256.hex() for v in unstable],
        })
        return new_groups_count, moved_count, len(unstable)

    per_location_totals = await asyncio.gather(*(_compute_one(loc, members) for loc, members in eligible))

    total_new_groups = sum(t[0] for t in per_location_totals)
    total_moved = sum(t[1] for t in per_location_totals)
    total_unstable = sum(t[2] for t in per_location_totals)
    print(
        f"\n这一轮新算完成({len(eligible)}个location)：新建{total_new_groups}个location、"
        f"挪动{total_moved}条视频、{total_unstable}条判定visual_stable=False"
        f"(只统计这一轮新算的，不含续跑时已经算过、跳过的那些)。\n"
        f"全部结果(含续跑前已经算好的)在: {results_path}\n"
        f"确认结果没问题后，跑:\n"
        f"    uv run python scripts/apply_visual_filter_results.py --results-dir {frames_dir} --apply\n"
        f"不用重新跑这个慢脚本。",
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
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
    parser.add_argument(
        "--output-dir", default=None,
        help="续跑用：传入之前某次运行打印出来的frames_dir路径，会跳过"
             "那个目录下results.jsonl里已经完整写过的location，只算剩下"
             "的。不传就跟以前一样，新建一个按时间戳命名的目录从头跑。",
    )
    parser.add_argument(
        "--location-ids", default=None,
        help="小批量验证用：逗号分隔的location_id列表，只处理这几个，"
             "忽略--scope。比如--location-ids 17,47,46",
    )
    args = parser.parse_args()
    location_ids = [int(x) for x in args.location_ids.split(",")] if args.location_ids else None
    asyncio.run(main(args.concurrency, args.scope, args.output_dir, location_ids))
