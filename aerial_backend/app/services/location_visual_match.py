"""
地址人工复核——视觉校验：比较"候选地址的参考截图"和"视频抽帧"是否拍的是
同一个地方。

自己实现SIFT+RANSAC特征匹配，不import extern/AD_pipeline_1的
point_matching.py——那个仓库是独立的第三方流水线，这里只是借鉴它的
算法思路(SIFT关键点+knn比值筛选+RANSAC单应矩阵求内点)，不跨仓库依赖。

跟video_metadata.py里probe_video/extract_gps_from_srt同一个原则："能自动
判断就判断，判断不出来就返回描述性的失败结果，不向上抛异常中断主流程"——
compare_frames对任何中间步骤失败(读图失败/特征点不够/单应矩阵求不出来)
都返回matched=False而不是raise，因为视觉校验只是人工复核流程里的辅助
参考，不能让它的内部异常打断整个复核请求。
"""
from __future__ import annotations

import subprocess
import tempfile
import time
from itertools import combinations
from pathlib import Path

# cv2/numpy只在compare_frames内部用到，故意不放在模块顶层导入(Finding
# I4)：extract_frame这条路径是纯ffmpeg子进程，不依赖OpenCV，如果
# opencv-python-headless还没装进某个环境，之前的模块级import会让整个
# 模块(进而app.main整条router链)import失败，连不需要视觉比对的功能也
# 跟着挂掉；移到函数体内后，缺cv2只会让compare_frames这一个函数在被
# 真正调用时才报ImportError，不影响别的功能。

# RANSAC求单应矩阵的重投影误差阈值(像素)：误差超过这个值的匹配点对不计入内点。
_RANSAC_REPROJ_THRESHOLD = 4.0
_RANSAC_MAX_ITERS = 3000
_RANSAC_CONFIDENCE = 0.995

# knn匹配比值测试阈值：最近邻距离/次近邻距离 < 0.8 才算"好的匹配"，
# 过滤掉模糊/重复纹理场景里容易产生的误匹配。
_KNN_RATIO_THRESHOLD = 0.8

# 自动判定为"同一地点"的门槛，跟match_policy.with_auto_acceptance里用的数值
# 一致(内点数≥12 且 内点率≥0.35)，逻辑在这里单独写一遍，不import那个文件。
_MIN_INLIERS = 12
_MIN_INLIER_RATIO = 0.35

# 2026-12-11加：给compute_visual_stable抽首/中/尾帧用——NAS网络抖动会让
# 单次ffmpeg调用偶尔失败/产出截断的坏图，这里跟scripts/visual_filter_
# ads_locations.py(现在已废弃)的extract_frame_at同一个重试策略，这个
# 检查现在要跑在正常入库路径(scanner.py)上，不能因为一次网络抖动就把
# 一条好视频误判成"没法判断"而放行(保守方向应该是"没法判断就不排除"，
# 不该因为重试不够而频繁触发这个保守分支)。
_EXTRACT_RETRIES = 3
_RETRY_BACKOFF_SECONDS = 2.0

_NO_HOMOGRAPHY_RESULT = {
    "matched": False,
    "inliers": 0,
    "inlier_ratio": 0.0,
    "auto_accepted": False,
    "auto_reason": "无法估计有效对齐矩阵",
    # 2026-12-10加：这个结果的所有触发路径(读图失败/关键点不够/好的匹配
    # 对不够4对/RANSAC求不出单应矩阵)共同的含义是"根本没法完成比对"，
    # 不是"比对完了、确认画面不一样"——两者在这之前共用同一个auto_
    # accepted=False，调用方(visual_filter_ads_locations.py)没法区分，
    # 导致一张纯水面/天空/黑屏(特征点天然就少，无人机航拍常见)的帧会被
    # 当成"确认视觉不一致"去触发拆分location，这是跟SIFT比对超时同一类
    # 问题，只是触发路径不同。调用方要把inconclusive=True当成跟timed_out
    # 同等地位处理——不能当真的"不匹配"。只有真的算出了单应矩阵、内点数/
    # 内点率不达标那个结果，才是"真的比对完、确认不像"，inconclusive=False。
    "inconclusive": True,
}


def extract_frame(video_path: str, output_path: str) -> None:
    """用ffmpeg从视频里截第一帧存成图片，跟video_metadata.py里
    probe_video调ffprobe走的是同一个subprocess惯例(capture_output+text+
    timeout，非0退出码时把stderr塞进异常信息里，方便排查)。

    这里不用check=True直接让CalledProcessError冒泡，是因为想在异常信息
    里带上ffmpeg自己打印的stderr原因(比如"文件不是视频"/"编码器不支持")，
    而不是只有一个退出码——跟调用方(视觉校验流程)约定好统一抛ValueError，
    不关心具体是subprocess哪一层出的错。
    """
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(video_path),
                "-vframes", "1", "-q:v", "2", str(output_path),
            ],
            capture_output=True, text=True, timeout=30,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise ValueError(f"截图提取失败: {exc}") from exc

    if proc.returncode != 0:
        raise ValueError(f"截图提取失败: {proc.stderr}")

    if not Path(output_path).is_file():
        raise ValueError(f"截图提取失败: {proc.stderr}")


def _is_valid_image(path: str) -> bool:
    """只看文件存在、非空不够——NAS网络抖动可能生成一个"看起来存在"但内容
    被截断/损坏的文件。这里用cv2真的解码一遍，解不出来就算无效，逼着
    调用方重试，而不是把一张坏图喂给后面的SIFT比对(SIFT对坏图通常是
    直接找不到关键点，容易被误判成"真的对不上"而不是"图本身就有问题")。"""
    import cv2

    if not Path(path).is_file() or Path(path).stat().st_size == 0:
        return False
    img = cv2.imread(path)
    return img is not None


def extract_frame_at(video_path: str, timestamp_seconds: float, output_path: str) -> None:
    """跟extract_frame同一个ffmpeg惯例，区别是可以指定任意时间点(不是只
    截第一帧)，给compute_visual_stable抽首/中/尾帧用。带重试(NAS短暂
    抖动/短线导致单次ffmpeg失败或产出截断坏图，不该当成"这一帧真的有
    问题"，多试几次更稳)。"""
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
            time.sleep(_RETRY_BACKOFF_SECONDS)
    raise ValueError(f"截图提取失败(重试{_EXTRACT_RETRIES}次仍失败): {last_error}")


_SELF_CHECK_POSITIONS = ("first", "middle", "last")

# 2026-12-11加：compare_frames本身没有超时保护(SIFT detectAndCompute/
# knnMatch是纯CPU调用，Python没有安全的办法强行打断一个正在跑C扩展代码
# 的线程)——backfill_visual_stable.py真实跑存量数据时，40条测试样本里
# 有3条在40个并发槛位里挂了20多分钟纯CPU占用都没出结果(跟compute_
# visual_stable自己1小时内处理完其余37条比，明显是个别图片触发了SIFT
# 的病态情况，不是正常速度)——跟2026-12-10/11那次"真实生产事故"同一类
# 风险，当时的教训是：超时和"真的比对不一致"必须分开处理，不能让一次
# 异常慢的比对占死一个并发槛位不放。这里用一个独立的单线程池给每次
# compare_frames调用包一层硬超时，超时就当成"没法判断"(None)，不是
# "确认不一致"(False)——保守方向跟is_stable解析不出轨迹时的None一致。
_COMPARE_TIMEOUT_SECONDS = 180.0


def _compare_frames_with_timeout(frame_a_path: str, frame_b_path: str) -> dict:
    """compare_frames包一层硬超时，用法跟原来visual_filter_ads_locations.py
    (已废弃)里的_compare_frames_with_timeout同一个道理，只是这里是sync
    函数(compute_visual_stable两个调用方——入库路径的extract_new_video_
    fields和backfill脚本——都是sync上下文，不能用asyncio.wait_for)，
    改用concurrent.futures的单线程池+future.result(timeout=...)实现同样
    效果：超时之后调用方不再傻等，但没法真的强行杀掉卡住的那个OS线程，
    会变成"泄漏"的线程继续占一点CPU直到整个进程退出——这是能做到的最好
    权衡，跟原来async版本的取舍一致。

    2026-12-11真实跑backfill_visual_stable.py测试时暴露一个bug：第一版
    用`with ThreadPoolExecutor(...) as executor`，`with`退出时默认
    shutdown(wait=True)会傻等那个已经判定超时、放弃等待的线程真的跑完——
    等于完全抵消了上面future.result(timeout=...)的效果(实测：所谓的
    "180秒超时"实际卡了30多分钟都没返回，跟没加超时之前一样)。改成不用
    `with`，超时分支显式shutdown(wait=False)——不等，立刻把控制权还给
    调用方，泄漏线程留给自己在后台跑完(或者跑到进程退出)，这才是真的
    "调用方不再傻等"。"""
    import concurrent.futures

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = executor.submit(compare_frames, frame_a_path, frame_b_path)
    try:
        result = future.result(timeout=_COMPARE_TIMEOUT_SECONDS)
    except concurrent.futures.TimeoutError:
        result = dict(_NO_HOMOGRAPHY_RESULT)
    executor.shutdown(wait=False)
    return result


def compute_visual_stable(video_path: str, duration_seconds: float | None) -> bool | None:
    """跟`is_stable`同一类"排除废片"检查，不同维度：这条视频自己拍摄内容
    首/中/尾三帧互相是否连贯(镜头有没有中途剧烈抖动/转向/飞去别的地方)，
    不跟任何其他视频比较、不参与跨视频分组。

    2026-12-11确认的架构：location_id只按GPS+高度聚类决定，视觉比对
    不再新建/拆分location(那套递归跨视频比对机制已经废弃)——这个函数
    是视觉检查的全部，只用来判断"这条视频该不该整条排除出聚类"，跟
    `is_stable`在scanner.py的_assign_city_site里并列检查。

    返回True(首/中/尾互相都一致)/False(确认了至少一对不一致，整条
    排除出聚类，跟is_stable=False同等地位)/None(没法判断——没有
    duration、抽帧失败、或者比对本身inconclusive，比如纯水面/天空/
    黑屏这种特征点天然就少的画面；跟is_stable解析不出轨迹时是None
    同一个约定，保守方向是"不确定就不排除"，不是"不确定就当成False"）。
    """
    if not duration_seconds:
        return None
    # DB读出来的duration_seconds是decimal.Decimal(列是NUMERIC)，ffprobe
    # 现算的是float——这两种调用方都会传进来，这里统一转一次，不然
    # Decimal跟下面的float(1.0)做减法会直接抛TypeError
    duration_seconds = float(duration_seconds)

    timestamps = {
        "first": 0.0,
        "middle": duration_seconds / 2,
        "last": max(duration_seconds - 1.0, 0.0),
    }
    with tempfile.TemporaryDirectory(prefix="visual_stable_") as tmpdir:
        frames: dict[str, str] = {}
        for position in _SELF_CHECK_POSITIONS:
            frame_path = str(Path(tmpdir) / f"{position}.jpg")
            try:
                extract_frame_at(video_path, timestamps[position], frame_path)
            except ValueError:
                return None
            frames[position] = frame_path

        for pos_a, pos_b in combinations(_SELF_CHECK_POSITIONS, 2):
            result = _compare_frames_with_timeout(frames[pos_a], frames[pos_b])
            if result["inconclusive"]:
                return None
            if not result["auto_accepted"]:
                return False
        return True


def _auto_accept(inliers: int, inlier_ratio: float) -> bool:
    """跟match_policy.with_auto_acceptance的门槛数值一致(内点数≥12 且
    内点率≥0.35)，逻辑自己写一个小函数，不import那个文件。"""
    return inliers >= _MIN_INLIERS and inlier_ratio >= _MIN_INLIER_RATIO


def compare_frames(frame_a_path: str, frame_b_path: str) -> dict:
    """拿两张图(候选地址参考截图 vs 视频抽帧)做SIFT+RANSAC视觉比对。

    思路借鉴(不import) extern/AD_pipeline_1里point_matching.py的
    _image_homography：灰度化→SIFT关键点+描述子→BFMatcher(NORM_L2)的
    knnMatch(k=2)+0.8倍比值测试筛好的匹配→少于4对匹配直接判"无法估计"
    (findHomography至少需要4对点)→RANSAC求单应矩阵H和内点mask→H求不出来
    (None)也判"无法估计"→inliers=mask里1的个数，inlier_ratio=inliers/
    好的匹配总数→按内点数≥12且内点率≥0.35判auto_accepted。

    任何一步失败(读图失败/找不到足够特征点/单应矩阵求不出来)都返回
    描述性的失败结果，不向上抛异常——这只是人工复核流程的辅助参考，不能
    让内部异常打断整个复核请求。
    """
    import cv2
    import numpy as np

    # 2026-12-11加：OpenCV默认会给SIFT/knnMatch这类操作自己开一套内部
    # 多线程池(通常按核数来，这台生产机80核)，而这个函数本身已经是被
    # scripts/visual_filter_ads_locations.py用asyncio.to_thread并发跑的
    # (--concurrency控制并发数)——两层并发叠加，一次compare_frames调用
    # 背后可能冒出几十个OS线程，不是我们以为的"一个"。2026-12-11凌晨
    # 生产端实测：一个视觉过滤批量跑了几小时后，线程数涨到300+(其中100+
    # 同时处于可运行状态抢CPU)，把真正的计算活活饿死——表现成进程还活着、
    # CPU还在涨，但好几个小时一个新location都算不出来。setNumThreads(1)
    # 让这个调用只用自己所在的那一个线程，不再自己另开线程池，--concurrency
    # 这个数字才是"真的只有这么多个并发SIFT调用"，不会被OpenCV自己的
    # 并行化放大。每次调用都设一次，开销可以忽略(就是设个内部标志位)。
    cv2.setNumThreads(1)

    img_a = cv2.imread(frame_a_path, cv2.IMREAD_GRAYSCALE)
    img_b = cv2.imread(frame_b_path, cv2.IMREAD_GRAYSCALE)
    if img_a is None or img_b is None:
        return dict(_NO_HOMOGRAPHY_RESULT)

    sift = cv2.SIFT_create()
    kp_a, desc_a = sift.detectAndCompute(img_a, None)
    kp_b, desc_b = sift.detectAndCompute(img_b, None)
    if desc_a is None or desc_b is None or len(kp_a) < 2 or len(kp_b) < 2:
        return dict(_NO_HOMOGRAPHY_RESULT)

    # 2026-12-11改：BFMatcher(暴力匹配，O(n*m))在无人机航拍这种特征点
    # 密集的场景下实测单次比对能跑到5分钟+(一对关键点数两三万的图，零
    # 并发干扰的隔离测试里first-middle这一对就跑了334秒)——compare_frames
    # 现在唯一的真实调用方是compute_visual_stable(原本的人工复核视觉校验
    # 调用方location_review_web今晚已经整体删除)，换成FLANN近似最近邻
    # 匹配(SIFT场景下加速暴力匹配的标准做法，不是魔改算法)可以把这类
    # 密集场景的匹配耗时降一个量级，RANSAC+现有内点数/内点率阈值完全
    # 不变，只是找"好的匹配对"这一步换了实现，不改变比对的判定标准。
    matcher = cv2.FlannBasedMatcher(
        {"algorithm": 1, "trees": 5},  # FLANN_INDEX_KDTREE，SIFT(浮点描述子)标准配置
        {"checks": 50},
    )
    try:
        knn_matches = matcher.knnMatch(desc_b, desc_a, k=2)
    except cv2.error:
        return dict(_NO_HOMOGRAPHY_RESULT)

    good_matches = [
        pair[0]
        for pair in knn_matches
        if len(pair) == 2 and pair[0].distance < _KNN_RATIO_THRESHOLD * pair[1].distance
    ]
    if len(good_matches) < 4:
        return dict(_NO_HOMOGRAPHY_RESULT)

    src_pts = np.float32([kp_b[m.queryIdx].pt for m in good_matches]).reshape(-1, 1, 2)
    dst_pts = np.float32([kp_a[m.trainIdx].pt for m in good_matches]).reshape(-1, 1, 2)

    try:
        homography, mask = cv2.findHomography(
            src_pts, dst_pts, cv2.RANSAC,
            _RANSAC_REPROJ_THRESHOLD,
            maxIters=_RANSAC_MAX_ITERS,
            confidence=_RANSAC_CONFIDENCE,
        )
    except cv2.error:
        return dict(_NO_HOMOGRAPHY_RESULT)

    if homography is None or mask is None:
        return dict(_NO_HOMOGRAPHY_RESULT)

    inliers = int(mask.sum())
    inlier_ratio = inliers / len(good_matches)
    auto_accepted = _auto_accept(inliers, inlier_ratio)

    return {
        "matched": True,
        "inliers": inliers,
        "inlier_ratio": inlier_ratio,
        "auto_accepted": auto_accepted,
        "auto_reason": "内点数与内点率均达标" if auto_accepted else "内点数或内点率未达标，需人工复核",
        # 真的算出了单应矩阵，这是实打实比对完的结果(无论auto_accepted
        # 是True还是False)，不是"没法比较"
        "inconclusive": False,
    }
