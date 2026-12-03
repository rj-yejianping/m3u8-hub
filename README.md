# m3u8-hub

一个跑在本地的小服务：把网页里的 m3u8 / 视频直链丢给它，由 [N_m3u8DL-RE](https://github.com/nilaoda/N_m3u8DL-RE)
在后台下载、合并成 mp4/mkv，网页上看进度，支持重启续传。

适合给自己 NAS / 小主机装一个，配合浏览器插件「猫抓」一键抓取。

## 功能

- **三种投递方式**
  - 网页表单：贴「标题 + 链接」或只贴链接
  - 猫抓「数据发送」：POST JSON `{"action":"catch","data":{...},"tabId":"..."}`
  - 纯文本 POST：一行一个链接，或标题与链接交替
  - 地址栏带参：`GET /?url=...&referer=...&name=...`
- **自动带请求头**：从猫抓/表单里取 Referer / Cookie / UA / Origin / Authorization 传给 N_m3u8DL-RE
- **文件名优先级**：页面标题 > 猫抓资源名 > URL 末段，自动去后缀、避重复
- **任务状态落盘**：`/downloads/.hub/tasks.json`，容器重启后自动续传，且按原来的提交顺序继续
- **进度可见**：分片总数 / 已完成 / 百分比 / 已下载字节
- **可选 aria2 直链转发**：普通文件（mp4/mkv/zip…）直接交给 aria2 JSON-RPC
- **网页端操作**：修改文件名、重试、取消、删除记录

## 快速开始

```bash
git clone https://github.com/<you>/m3u8-hub.git
cd m3u8-hub
cp .env.example .env      # 按需修改
docker compose up -d --build
```

打开 `http://<主机IP>:8089/`。

> 构建期需要联网下载 `N_m3u8DL-RE` 以及 apt 安装 python3/ffmpeg。若所在网络需要代理，
> 在 `.env` 里设置 `BUILD_PROXY=http://<代理>:<端口>`。

单独构建镜像（跳过 BuildKit，兼容老版本 Docker）：

```bash
DOCKER_BUILDKIT=0 docker build -t m3u8-hub:1.0 .
```

## 配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `BUILD_PROXY` | 空 | 构建期代理（apt / 下载 N_m3u8DL-RE） |
| `DOWNLOAD_HOST_DIR` | `./downloads` | 宿主机下载目录，映射到容器 `/downloads` |
| `NRE_PROXY` | 空 | 运行期传给 N_m3u8DL-RE 的代理 |
| `NRE_ARGS` | `-M format=mkv` | N_m3u8DL-RE 附加参数 |
| `MAX_PARALLEL` | `2` | 同时下载的任务数 |
| `NRE_THREADS` | `16` | 单任务分片线程数 |
| `DEDUP_SECONDS` | `120` | 同一 URL 去重窗口（秒） |
| `KEEP_TASKS` | `100` | 列表里最多保留多少条任务 |
| `ARIA2_RPC` | 空 | aria2 JSON-RPC 地址，如 `http://127.0.0.1:6800/jsonrpc`；留空则本地下载 |
| `ARIA2_TOKEN` | 空 | aria2 RPC secret |
| `ARIA2_DIR` | `/downloads` | 交给 aria2 时的保存目录 |

## HTTP 接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/` | 网页控制台 |
| GET | `/?url=...&referer=...&name=...` | 地址栏投递 |
| GET | `/api/tasks` | 任务列表 JSON（含进度） |
| POST | `/api/task` | `{"id":N,"op":"rename\|retry\|cancel\|remove","name":"新名字"}` |
| POST | `/api/clear` | `{"what":"finished"}` 清理已完成/失败记录 |
| POST | `/` | 纯文本或 JSON（猫抓）投递 |
| GET | `/?ping` | 健康检查 |

## 目录结构

```
docker-compose.yml   # 单文件部署（内含 Dockerfile）
receiver.py          # 服务本体，HTTP 入口 + 任务调度
.env.example         # 配置模板
```

## 说明

- 仅供个人自用/学习，请遵守目标站点的服务条款与当地法律法规，不要用于批量抓取或再分发受版权保护的内容。
- 容器内的 `N_m3u8DL-RE` 版本与下载地址在 `docker-compose.yml` 的 `ARG NRE_VERSION` / `NRE_ASSET` 处，升级时同步改这两项。
