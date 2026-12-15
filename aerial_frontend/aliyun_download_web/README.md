# 阿里云下载看板

可视化看板，给阿里云PDS自动下载流程(`aerial_backend/app/services/aliyun_sync.py`)用的运营前端：
红(命名错误)/黄(监控中)/绿(已下载)三色状态，支持一键紧急下载、修正云端文件夹命名、忽略/处理已下载
文件夹后续出现的问题。详细设计背景见跟用户的对话记录(状态机/方案B角标设计/三个新增issue_type)。

## 跑起来

```bash
npm install
npm run dev
```

默认通过`vite.config.ts`的dev proxy把`/aliyun/*`转发到`http://localhost:8088`——这是这台机器上
aerial_backend固定用的端口，不要改(其余后端服务占着别的端口)。如果是在自己电脑上开发、想连生产的
真实数据，复制`.env.example`成`.env.local`填`VITE_API_BASE_URL`成完整地址(比如生产的tailscale地址)，
这种情况下不走dev proxy，直接请求那个地址(后端CORS已开放)。

## 依赖的后端

- `GET /aliyun/dashboard` — 看板主数据源，后端已经把红/黄/绿状态+角标文案拼好，前端不做任何业务判断
- `POST /aliyun/urgent-download?session_name=...` — 紧急下载/再次下载都走这个(已有接口，没改)
- `POST /aliyun/fix-folder-name` — 改云端文件夹名，`drive_id`后端自动probe(生产实测只有1个drive在用)
- `POST /aliyun/issues/{id}/acknowledge` — "标记已处理"/"忽略"，同一个接口

部署前记得先在数据库上手动跑一次 `add_aliyun_sync_event_tracking_columns.sql`(仓库根目录)——这几个
新列(`triggered_by`/`acknowledged_at`/`acknowledged_note`)不加，新接口会报错。

## v1已知的简化(没做的事)

- `file_deleted`/`local_files_missing`角标的严重程度(warn/crit)目前按issue_type给了个固定默认值，
  没有把当时`_handle_possible_deletion`真实算出来的"本地是否也丢了"这个布尔值持久化下来再读出来——
  这个值目前只用来决定发飞书时用哪个emoji，没存进表里。真要做到跟后端判断完全一致，需要在
  `aliyun_sync_events`再加一列存这个severe标志，这次先不做。
- 改名之后云端那边的名字立刻就对了，但看板要等下一次心跳(最长6小时)才会把这个文件夹从"监控中/
  已下载"里正确归类——改名接口会先把旧的"命名错误"标记忽略掉，让它从红色列表消失，但在下次心跳
  之前它既不在监控中也不在已下载里，是一个预期内的短暂空窗。
- 没做鉴权，跟其余`/aliyun/*`接口的"内部人数可控"假设一致。
