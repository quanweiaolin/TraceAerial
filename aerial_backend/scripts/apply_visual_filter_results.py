"""一次性脚本：读`scripts/visual_filter_ads_locations.py`算出来、存成JSON的
结果快照，写进数据库——只做DB写入，不碰ffmpeg/SIFT，秒级完成。

背景：`visual_filter_ads_locations.py`那边的抽帧+SIFT比对在production机子
上(2026-12-10负载极不稳定，80核机器load average经常200+)可能要跑好几个
小时，而"要不要把这批结果写进数据库"是个需要人先review一遍再决定的事——
不该因为"确认要写库"就逼着重新跑一遍那个慢流程，机器负载还不稳定，重跑
一遍结果都不一定完全一样。所以拆成两步：慢脚本只负责算+存JSON快照，这个
脚本负责读快照、写库，两者独立，想什么时候写、写几次都行。

对每个location的JSON记录做的事：
1. `groups`里`round_no==1`的那一组：site就是这个location自己的site(没有
   新建)，把锚点帧路径写进`Location.representative_frames`，锚点视频
   sha256写进`Location.representative_video_sha256`(2026-12-10补，之前
   漏写了这个关联，只存了图片路径、没存是哪条视频抽的)，这一组全部
   成员(不只是锚点)标`Video.location_id_definite=True`。
2. `round_no>1`的每一组：新建一个`Location`(site是JSON里已经算好的名字，
   比如`ADS_YL_13_1a`)，`representative_frames`/`representative_video_
   sha256`同上设好，这一组的视频`location_id`改指过去，同样标
   `location_id_definite=True`，写一条`location_change_history`记录。
3. `unstable_sha256`列的视频：`location_id`清空，写一条`location_change_
   history`记录，理由是"visual_stable=False"。
4. 一个location新建的子location数超过`FRAGMENT_ALERT_THRESHOLD`(跟慢
   脚本同一个阈值)，发一条飞书提醒——这个提醒延后到真正写库这一步才发，
   不是算完dry-run就发，避免每次dry-run都刷屏。

`residual_sha256`(最终没法自动分组、原样留着的)不需要做任何事，JSON里
存着只是给人看——但2026-12-10review发现：残留可能混着"确认跟锚点不
一致、只是没凑出新锚点"的视频，不全是单纯超时没跑完的，所以现在只要
一个location的residual非空，这次就**不锁定**这个location(round_no==1
那组不设representative_frames)，留着下次重跑有机会重新处理，不然这些
视频会永久卡在一个已经证明它们不属于的地方。

2026-12-10加两条(跟人确认过的设计约束)：
- 锚点帧不再直接用JSON里`anchor_frames`指向的那个临时抽帧目录——慢脚本
  那边的工作目录(`<repo>/tmp/visual_filter_scratch/`)只是草稿纸，候选/
  成员帧用完就删，连锚点帧也不保证能等到这个脚本跑的时候还在。这里改成
  先把三帧拷贝到持久盘`FRAMES_STORAGE_DIR`(`/mnt/Expansion2/location_
  ids/`，人工建好的专用目录，用`city_site`而不是单独`site`做子目录名，
  2026-12-10修：单独用site两个城市恰好同名会互相覆盖)下，用拷贝后的
  路径写`representative_frames`。**源文件已经不在了直接抛异常让整个
  location失败**(2026-12-10review发现的HIGH问题：之前失败只是跳过锁定，
  其它写入照样提交，变成"数据搬家了但没锁上"的中间状态，下次重跑这个
  (已经变小的)location可能跟已经建好的子location撞名，撞名保护又默默
  跳过，视频就卡死了——现在改成整个location要么全成功要么全回滚)。
- 新加`Video.location_id_definite`字段(见add_video_location_id_definite_
  column.sql)：这次apply确认进某个location的全部成员(不只是锚点，含
  超时保守保留的那些)都标`True`，语义是"这条视频在这个location_id下的
  归属已经视觉确认过、定案了，以后任何批量重跑/补漏扫描都不该再动它"。
  游离/残留的视频不标(还没定案，可能还要再处理)；排除出聚类
  (visual_stable=False)的也不标(已经没有location_id了，无所谓定不定)。
- 2026-12-10review还发现两处"部分写入"风险，一并修了：撞名(city,site)
  不再静默跳过，直接抛异常让整个location失败；给每条要改`location_id`
  的视频加"新鲜度"检查——如果它当前的`location_id`已经不是快照记录的
  那个值(说明快照生成之后、apply之前，已经有别的东西动过)，跳过不覆盖，
  避免拿一份可能过时的快照盖掉别人刚做的改动。

2026-12-10再改：`visual_filter_ads_locations.py`那边为了支持断点续跑，
不再一次性写一份嵌套的`results.json`，改成`meta.json`(scope/开始时间)+
`results.jsonl`(一行一个location，算完一个追加一行)两个文件。这个脚本
跟着改成读`--results-dir`(那个慢脚本打印出来的目录)，把两个文件拼回
跟以前`data`同样形状的结构，下面的逻辑不用再改。写了一半没法parse的行
(断点续跑过程中被打断留下的)会被跳过，等同于"这个location还没算完"，
不会被写库。

用法：
    uv run python scripts/apply_visual_filter_results.py \
        --results-dir /tmp/visual_filter_ads_frames_xxx
    # 不加--apply是dry-run，只打印将要做的DB变更摘要，确认没问题再加
    # --apply正式写
    #     uv run python scripts/apply_visual_filter_results.py --results-dir ... --apply
"""
import argparse
import asyncio
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.db import SessionContext  # noqa: E402
from app.models import Location, Video  # noqa: E402
from app.services.location_history import record_change  # noqa: E402
from app.services.notifier import send_feishu_message  # noqa: E402

PREFIX_LOCATION_CLUSTERING = "【地点聚类】"
FRAGMENT_ALERT_THRESHOLD = 5  # 跟visual_filter_ads_locations.py同一个数字

# 持久存representative_frames的地方——人直接在生产端建好的专用目录，
# 只放最终锁定的锚点帧，不跟慢脚本的工作区(tmp/visual_filter_scratch/，
# 候选/成员帧用完即删，不是权威记录)混在一起。/mnt/Expansion2是本地盘
# (非NAS，不受网络链路影响)，15T可用。
FRAMES_STORAGE_DIR = Path("/mnt/Expansion2/location_ids")


class FramePersistError(RuntimeError):
    """锚点帧没法持久化(源文件已经不在了)。2026-12-10改：之前这种情况
    只是打印警告、跳过"锁定"这一步，但其它写入(新建location、挪动
    location_id)照样继续、照样提交——导致"部分生效"：数据真的搬家了，
    但代表这批数据的锚点没锁上，下次这个(已经变小的)location被重新
    聚类，字母从头编号，可能跟这次已经建好的子location撞名，撞名保护
    再默默跳过，确认视觉不一致的视频就卡在原地没人知道。现在改成：
    持久化失败直接抛异常，让这个location的全部改动跟着一起失败/回滚，
    下次整个重试，不会有"锁没上但数据已经搬家"这种中间状态。"""


def _persist_frames(anchor_frames: dict[str, str], city: str, site: str) -> dict[str, str]:
    """把临时目录里的锚点三帧拷贝到持久盘，返回拷贝后的路径字典。
    目录用city_site而不是单独site做key(2026-12-10修：之前只用site，
    两个城市恰好同名site会互相覆盖对方的锚点帧，因为真正唯一的是
    (city, site)这个组合，不是site单独)。源文件已经不在了就抛
    FramePersistError，不返回None静默处理——见上面FramePersistError
    的说明。"""
    dest_dir = FRAMES_STORAGE_DIR / f"{city}_{site}"
    dest_dir.mkdir(parents=True, exist_ok=True)
    persisted = {}
    for position, src_path in anchor_frames.items():
        src = Path(src_path)
        if not src.is_file():
            raise FramePersistError(f"锚点帧源文件已经不存在: {src_path}")
        dest = dest_dir / f"{position}{src.suffix}"
        shutil.copy2(src, dest)
        persisted[position] = str(dest)
    return persisted


def _load_results(results_dir: str) -> dict:
    """把meta.json+results.jsonl拼回跟以前单个results.json同样形状的
    dict——下面main()的逻辑不用关心慢脚本那边存储格式的变化。写了一半
    没法parse的行(断点续跑被打断时留下的)跳过不算，等同于这个location
    还没算完，不该被写库。"""
    base = Path(results_dir)
    meta = json.loads((base / "meta.json").read_text())
    locations_payload = []
    with open(base / "results.jsonl") as f:
        for line_no, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                locations_payload.append(json.loads(line))
            except json.JSONDecodeError:
                print(f"    ⚠️ {base / 'results.jsonl'}第{line_no}行写了一半，跳过(对应location没算完)")
    return {
        "scope": meta["scope"],
        "generated_at": meta["started_at"],
        "frames_dir": str(base),
        "locations": locations_payload,
    }


async def _apply_one_location(
    session, loc: Location, loc_payload: dict, apply: bool, frames_dir: str
) -> tuple[int, int, int, list[str]]:
    """处理一个location的JSON记录，返回(新建location数, 挪动视频数,
    排除视频数, 这次新建的子location site列表)。失败(持久化锚点帧失败、
    新site名撞名、锚点视频已经不存在)直接抛异常，调用方负责rollback+
    跳过，不在这里吞掉——这样这个location的变更要么完全生效要么完全
    不生效，不会卡在中间状态(2026-12-10review发现的HIGH级问题，彻底改掉
    "持久化失败就跳过锁定、其它照样提交"这种部分生效的行为)。飞书提醒
    延后到调用方commit成功之后再发，不在这里发——避免webhook抖动把一个
    本来成功的location回滚掉。"""
    unstable_count = 0
    unstable_sha256 = loc_payload["unstable_sha256"]
    if unstable_sha256:
        unstable_count = len(unstable_sha256)
        print(f"[{loc.site}] {len(unstable_sha256)}条visual_stable=False，{'将' if apply else '会'}清空location_id")
        if apply:
            for sha256_hex in unstable_sha256:
                video = await session.get(Video, bytes.fromhex(sha256_hex))
                if video is None:
                    print(f"    ⚠️ 视频{sha256_hex}已经不存在，跳过")
                    continue
                # 2026-12-10加两条检查：
                # (a) 幂等性——如果location_id已经是None了，说明这条视频
                #     上次apply就处理过了(这个location本身因为round_no==1
                #     那组从来没建成过而没法被"representative_frames已经
                #     有值"这个总闸挡住，比如整池子都找不到自检通过的锚点、
                #     只有unstable、groups是空列表的情况)，不用再重复插入
                #     一条location_change_history
                # (b) 新鲜度——如果location_id已经指向了别的地方(不是None
                #     也不是原来记录的值)，说明快照生成之后、这次apply之前，
                #     已经有别的东西动过这条视频，不该被这份可能过时的快照
                #     覆盖，跳过并提醒人工看
                if video.location_id is None:
                    continue
                if video.location_id != loc.id:
                    print(f"    ⚠️ 视频{sha256_hex}的location_id已经不是{loc.site}了(可能被别的操作动过)，跳过，不覆盖")
                    continue
                record_change(
                    session,
                    entity_type="video",
                    entity_id=sha256_hex,
                    field_name="location_id",
                    old_value=str(video.location_id),
                    new_value=None,
                    changed_by=None,
                    reason=(
                        "apply_visual_filter_results.py: 首/中/尾三帧互相对不上"
                        f"(visual_stable=False)，等同is_stable=False处理，排除出聚类；"
                        f"抽帧留存于{frames_dir}"
                    ),
                )
                video.location_id = None
                video.visual_stable = False

    total_new_groups = 0
    total_moved = 0
    new_group_sites: list[str] = []
    # 2026-12-10加：有残留(游离但没凑出新锚点)的location不锁——残留里
    # 可能混着"确认跟锚点不一致、只是没找到搭档"的视频(不只是单纯超时
    # 没跑完的)，一旦round_no==1这组被锁定(representative_frames设好)，
    # 这个location以后再也不会被批量脚本碰，这些残留视频就永久卡在一个
    # 已经证明它们不属于的地方。不锁的话，下次重跑这个批量脚本还会
    # 重新处理这整个location(residual还在池子里)，给它们机会再找锚点
    has_residual = bool(loc_payload["residual_sha256"])
    for group in loc_payload["groups"]:
        if group["round_no"] == 1:
            if has_residual:
                print(
                    f"    [{loc.site}] 还有{len(loc_payload['residual_sha256'])}条残留没分组，"
                    f"{'这次' if apply else '预计'}不会锁定这个location，下次重跑还会处理"
                )
            elif apply:
                anchor_sha256 = bytes.fromhex(group["anchor_sha256"])
                anchor_video = await session.get(Video, anchor_sha256)
                if anchor_video is None:
                    raise RuntimeError(f"锚点视频{group['anchor_sha256']}已经不存在，没法锁定{loc.site}")
                anchor_video.visual_stable = True
                persisted = _persist_frames(group["anchor_frames"], loc.city, loc.site)
                loc.representative_frames = persisted
                loc.representative_video_sha256 = anchor_sha256
                for sha256_hex in group["member_sha256"]:
                    video = await session.get(Video, bytes.fromhex(sha256_hex))
                    if video is None:
                        continue
                    if video.location_id != loc.id:
                        print(f"    ⚠️ 视频{sha256_hex}的location_id已经不是{loc.site}了(可能被别的操作动过)，跳过锁定标记")
                        continue
                    video.location_id_definite = True
            continue

        new_site = group["site"]
        print(f"[{loc.site}] -> 新建location {new_site}，{len(group['member_sha256'])}条")
        if apply:
            # 2026-12-10加：新建前先查一下这个(city, site)是不是已经存在——
            # 正常情况下不会(上面loc.representative_frames的跳过已经挡住了
            # 重复apply)，这里是防万一的第二道保险。2026-12-10review指出：
            # 之前发现撞名就静默continue跳过，等于让这批确认视觉不一致的
            # 视频永久卡在原location——现在改成直接抛异常，让整个location
            # 失败回滚，不吞掉这个冲突，逼着人去看为什么会撞名
            existing = await session.execute(
                select(Location).where(Location.city == loc_payload["city"], Location.site == new_site)
            )
            if existing.scalar_one_or_none() is not None:
                raise RuntimeError(f"location({loc_payload['city']}, {new_site})已经存在，撞名，需要人工看")

            anchor_sha256 = bytes.fromhex(group["anchor_sha256"])
            persisted = _persist_frames(group["anchor_frames"], loc_payload["city"], new_site)
            new_location = Location(
                city=loc_payload["city"], site=new_site,
                threshold_meters=loc_payload["threshold_meters"],
                representative_frames=persisted,
                representative_video_sha256=anchor_sha256,
            )
            session.add(new_location)
            await session.flush()
            moved_this_group = 0
            for sha256_hex in group["member_sha256"]:
                video = await session.get(Video, bytes.fromhex(sha256_hex))
                if video is None:
                    print(f"    ⚠️ 视频{sha256_hex}已经不存在，跳过")
                    continue
                if video.location_id != loc.id:
                    print(f"    ⚠️ 视频{sha256_hex}的location_id已经不是{loc.site}了(可能被别的操作动过)，跳过，不覆盖")
                    continue
                old_location_id = video.location_id
                record_change(
                    session,
                    entity_type="video",
                    entity_id=sha256_hex,
                    field_name="location_id",
                    old_value=str(old_location_id),
                    new_value=str(new_location.id),
                    changed_by=None,
                    reason=(
                        f"apply_visual_filter_results.py: 跟{loc.site}的锚点视觉不一致，"
                        f"重新分到{new_site}；抽帧留存于{frames_dir}"
                    ),
                )
                video.location_id = new_location.id
                video.location_id_definite = True
                if video.sha256 == anchor_sha256:
                    video.visual_stable = True
                moved_this_group += 1
            total_new_groups += 1
            total_moved += moved_this_group
            new_group_sites.append(new_site)
        else:
            # dry-run：没有撞名检查、没有持久化，纯粹按JSON里的数字估算，
            # 跟--apply真正执行时可能不完全一致(比如dry-run时还没检测到
            # 的撞名，--apply时才会报错)，仅供预览参考
            total_new_groups += 1
            total_moved += len(group["member_sha256"])
            new_group_sites.append(new_site)

    return total_new_groups, total_moved, unstable_count, new_group_sites


async def main(results_dir: str, apply: bool) -> None:
    data = _load_results(results_dir)
    print(f"快照生成时间: {data['generated_at']}，scope={data['scope']}")
    print(f"待写入location数: {len(data['locations'])}")

    # 2026-12-10加：写库前先按"流失占比"从高到低打印一遍缺口摘要——每条
    # 视频的location_id变更本身已经靠下面的record_change(location_change_
    # history.old_value)留痕，等于天然的备份；这里额外加的是"看得见"：
    # 一眼看出哪些location这一轮变动最大，方便决定要不要先核实再--apply，
    # 不用等commit完了再去数据库里反查
    drift_rows = []
    for loc_payload in data["locations"]:
        total = (
            len(loc_payload["residual_sha256"]) + len(loc_payload["unstable_sha256"])
            + sum(len(g["member_sha256"]) for g in loc_payload["groups"])
        )
        moved = sum(len(g["member_sha256"]) for g in loc_payload["groups"] if g["round_no"] > 1)
        unstable_n = len(loc_payload["unstable_sha256"])
        residual_n = len(loc_payload["residual_sha256"])
        # 2026-12-10加：残留也算进流失占比的分子——2026-12-10review指出，
        # 之前这里只算moved+unstable，一个location如果有几百条卡在
        # residual里(比如整池子都找不到自检通过的锚点)，流失占比会显示
        # 成0%，看起来完全正常，但其实有一大块视频根本没被处理，人工
        # review这份摘要的时候完全看不出来
        ratio = (moved + unstable_n + residual_n) / total if total else 0.0
        if moved or unstable_n or residual_n:
            drift_rows.append((ratio, loc_payload["original_site"], total, moved, unstable_n, residual_n, len(loc_payload["groups"]) - 1))
    if drift_rows:
        drift_rows.sort(key=lambda row: row[0], reverse=True)
        print("\n流失占比从高到低(只列有变动的location，含残留)：")
        for ratio, site, total, moved, unstable_n, residual_n, n_new in drift_rows:
            # 2026-12-10修：之前不管residual_n是不是0都写死"这次不会锁定"，
            # 结果比如id39_2(residual=0)这种其实会被正常锁定的location，
            # 预览里却显示"不会锁定"，跟真正apply时的行为对不上
            residual_note = f"残留{residual_n}条(没分组，这次不会锁定这个location)" if residual_n else "残留0条"
            print(
                f"    [{site}] 共{total}条，拆出{moved}条到{n_new}个新location，"
                f"排除{unstable_n}条(visual_stable=False)，{residual_note}，"
                f"流失占比{ratio:.0%}"
            )
        print()

    total_new_groups = 0
    total_moved = 0
    total_unstable = 0
    skipped_already_applied = 0
    failed_sites: list[str] = []

    async with SessionContext() as session:
        for loc_payload in data["locations"]:
            loc = await session.get(Location, loc_payload["original_location_id"])
            if loc is None:
                print(
                    f"⚠️ [{loc_payload['original_site']}] location_id="
                    f"{loc_payload['original_location_id']}已经不存在(可能被别的操作删了/改了)，"
                    f"跳过这个location的全部变更，需要人工看"
                )
                continue

            # 2026-12-10加：这个location之前已经apply过(round_no==1那组会
            # 把representative_frames设好)，整条跳过，不重复处理——这样
            # 同一份results.jsonl不小心被apply两次，或者上次apply跑到一半
            # 挂了重跑，都不会对已经成功的location做重复/冲突的操作(尤其
            # 是round_no>1要新建Location，重复建会撞UniqueConstraint
            # (city,site)导致崩溃)
            if loc.representative_frames is not None:
                skipped_already_applied += 1
                print(f"[{loc.site}] representative_frames已经有值，说明之前apply过，跳过")
                continue

            try:
                new_groups_count, moved_count, unstable_count, new_group_sites = await _apply_one_location(
                    session, loc, loc_payload, apply, data["frames_dir"]
                )
                # 2026-12-10改：commit放进try里——之前commit在try外面，
                # 一次commit失败(死锁/连接断开/FK冲突)会直接把整个脚本
                # 崩掉，没有failed_sites记录、没有优雅退出。现在commit
                # 失败也走跟其它异常一样的处理：rollback、记进failed_
                # sites、继续下一个location。提交粒度是单个location，
                # 不是单条视频，这样一个location内部(锚点帧/representative_
                # frames/全部成员的location_id)保持原子一致。
                if apply:
                    await session.commit()
            except Exception as exc:
                if apply:
                    await session.rollback()
                print(f"⚠️ [{loc_payload['original_site']}] 处理失败，跳过，需要人工看: {exc!r}")
                failed_sites.append(loc_payload["original_site"])
                continue

            total_new_groups += new_groups_count
            total_moved += moved_count
            total_unstable += unstable_count

            # 2026-12-10改：飞书提醒挪到commit成功之后，而且单独try/except
            # 自己兜底——之前飞书在commit之前、还在同一个try里，webhook
            # 超时/DNS失败会被当成普通异常触发rollback，把一个本来完全
            # 成功的location跟着回滚掉，而且这条提醒还是"改动还没真正生效"
            # 就提前发出去的。现在即使飞书发送失败，也不影响已经提交的
            # DB变更，只是提醒本身没发出去(打印出来兜底)。
            if len(new_group_sites) > FRAGMENT_ALERT_THRESHOLD:
                alert_text = (
                    f"{PREFIX_LOCATION_CLUSTERING} {loc_payload['original_site']} 下视觉拆分出"
                    f"{len(new_group_sites)}个子地点，超过{FRAGMENT_ALERT_THRESHOLD}个，"
                    f"建议人工核实：{', '.join(new_group_sites)}"
                )
                print(f"    ⚠️ {alert_text}")
                if apply:
                    try:
                        await send_feishu_message(alert_text)
                    except Exception as feishu_exc:
                        print(f"    ⚠️ 飞书提醒发送失败(不影响已经写库的结果，上面已经打印过提醒内容): {feishu_exc!r}")

        if apply:
            print(
                f"\n已写入数据库(--apply)：新建{total_new_groups}个location，"
                f"挪动{total_moved}条视频，{total_unstable}条判定visual_stable=False并清空location_id"
                + (f"，{skipped_already_applied}个location之前已经apply过被跳过" if skipped_already_applied else "")
            )
            if failed_sites:
                print(f"⚠️ 以下{len(failed_sites)}个location处理失败，需要人工看: {', '.join(failed_sites)}")
        else:
            print(
                f"\n这是dry-run，会新建{total_new_groups}个location、挪动{total_moved}条视频、"
                f"{total_unstable}条判定visual_stable=False，确认没问题后加 --apply 重新跑一遍"
                f"(这一遍是秒级的，放心重跑)"
                + (f"，{skipped_already_applied}个location之前已经apply过会被跳过" if skipped_already_applied else "")
            )
            if failed_sites:
                print(f"⚠️ 以下{len(failed_sites)}个location dry-run阶段就处理失败，需要人工看: {', '.join(failed_sites)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--results-dir", required=True,
        help="visual_filter_ads_locations.py打印出来的frames_dir路径(里面有meta.json和results.jsonl)",
    )
    parser.add_argument("--apply", action="store_true", help="不加这个参数只是dry-run，确认没问题后加这个才真的写入")
    args = parser.parse_args()
    asyncio.run(main(args.results_dir, args.apply))
