# Docker 部署指南

- 适用版本：1.2
- 镜像基础：`python:3.12-alpine`，构建后约 75 MB
- 容器内端口：`8010`，数据目录：`/data`
- 运行用户：`10001:10001`（非 root），无第三方 Python 依赖

> 本文档已脱敏：不包含局域网 IP、访问令牌或 API Key。示例地址统一使用 `localhost`。

---

## 1. 准备

```bash
git clone <你的仓库地址> multi-model-agent
cd multi-model-agent
cp .env.example .env
```

编辑 `.env`，至少填写模型密钥：

```dotenv
AGENT_PORT=8010
AGENT_DEFAULT_MODEL=deepseek
KIMI_API_KEY=你的 Kimi Key
DEEPSEEK_API_KEY=你的 DeepSeek Key
```

如果模型服务不在公网（例如跑在本机代理或内网网关），用 `AGENT_BASE_URL_*` 覆盖地址：

```dotenv
AGENT_BASE_URL_DEEPSEEK=http://host.docker.internal:8030/v1
```

`host.docker.internal` 在 Docker Desktop 上可直接访问宿主机；Linux 服务器上改用网关地址或容器网络内的服务名。

## 2. 启动

### 2.1 使用 docker compose（推荐）

```bash
docker compose up -d --build
docker compose logs -f
```

访问 `http://localhost:8010/?token=<令牌>`。

### 2.2 使用 docker run

```bash
docker build -t multi-model-agent:latest .

docker run -d --name multi-model-agent \
  --restart unless-stopped \
  -p 8010:8010 \
  -e AGENT_TOKEN=你的访问令牌 \
  -e AGENT_DEFAULT_MODEL=deepseek \
  -e KIMI_API_KEY=你的 Kimi Key \
  -e DEEPSEEK_API_KEY=你的 DeepSeek Key \
  -v agent-data:/data \
  --memory 256m --cpus 1 \
  multi-model-agent:latest
```

不带 `-e AGENT_TOKEN` 时，容器会在数据卷内自动生成令牌：

```bash
docker exec multi-model-agent cat /data/server.token
```

### 2.3 直接拉取预构建镜像

推送到 `v*` 标签时，GitHub Actions 会构建 `linux/amd64` 与 `linux/arm64` 双架构镜像并推送到镜像仓库：

```bash
docker pull ghcr.io/<你的账号>/<仓库名>:latest
docker run -d --name multi-model-agent -p 8010:8010 \
  -e DEEPSEEK_API_KEY=你的 Key \
  -v agent-data:/data \
  ghcr.io/<你的账号>/<仓库名>:latest
```

小服务器（1 核 512 MB、ARM 架构）可直接拉取 arm64 镜像运行，无需在服务器上安装编译工具。

## 3. 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AGENT_HOST` | `0.0.0.0` | 监听地址 |
| `AGENT_PORT` | `8010`（镜像内） | 容器内监听端口；`docker run -p` 左侧才是宿主机端口 |
| `AGENT_TOKEN` | 空 | 访问令牌；为空则在 `/data/server.token` 自动生成 |
| `AGENT_HOME` | `/data` | 数据根目录：会话、运行、Token 日志、下载目录 |
| `AGENT_DEFAULT_MODEL` | `deepseek` | 默认模型别名 |
| `AGENT_USAGE_LOG` | `/data/usage.jsonl` | Token 流水文件路径；镜像已指向数据卷 |
| `AGENT_DOWNLOAD_DIR` | `$AGENT_HOME/downloads` | 「文件下载」目录 |
| `AGENT_CONFIG` | `/app/models.json` | 模型配置文件路径 |
| `AGENT_BASE_URL_KIMI` | 空 | 覆盖 Kimi 接口地址 |
| `AGENT_BASE_URL_DEEPSEEK` | 空 | 覆盖 DeepSeek 接口地址 |
| `KIMI_API_KEY` | 空 | Kimi 密钥（优先于配置文件） |
| `DEEPSEEK_API_KEY` | 空 | DeepSeek 密钥（优先于配置文件） |
| `TZ` | `Asia/Shanghai` | 时区，影响 Token 统计的时间分桶 |

`--auto` 已在镜像的 `CMD` 中开启：容器内的 shell 与写文件不再逐次询问，仅建议在可信网络中使用。

## 4. 数据卷

所有持久化数据都在 `/data`：

```
/data/
├── server.token          # 自动生成的访问令牌
├── usage.jsonl           # Token 用量流水（统计与按范围聚合的数据源）
├── conversations/        # 多轮对话（左侧导航栏的历史会话）
├── runs/                 # 团队运行：计划、事件、产物、断点
└── downloads/            # 「文件下载」按钮列出的目录
```

使用命名卷 `agent-data` 时，Docker 会自动把目录所有者设为 `10001`。**改用 bind mount 时需手动授权**：

```bash
mkdir -p ./data && sudo chown -R 10001:10001 ./data
docker run ... -v "$PWD/data:/data" ...
```

备份：

```bash
docker run --rm -v agent-data:/data -v "$PWD:/backup" alpine \
  tar czf /backup/agent-data.tar.gz -C /data .
```

升级：拉新镜像后 `docker compose up -d`，数据卷内容保留；回滚用旧标签启动即可。

## 5. 健康检查与排错

镜像内置 `HEALTHCHECK`，每 30 秒请求 `/healthz`：

```bash
docker inspect --format '{{.State.Health.Status}}' multi-model-agent
curl -s http://localhost:8010/healthz
```

常见问题：

| 现象 | 处理 |
| --- | --- |
| 容器启动即退出 | `docker logs multi-model-agent`；多为端口占用或数据卷无写权限 |
| 页面提示模型不可用 | 未配置对应密钥，或 `AGENT_BASE_URL_*` 指向的地址容器内不可达 |
| 访问返回 401 | 令牌缺失或错误：`docker exec multi-model-agent cat /data/server.token` |
| 统计没有新数据 | 检查容器时区 `TZ`，以及 `/data/usage.jsonl` 是否可写 |

## 6. 反向代理示例（可选）

```nginx
server {
    listen 80;
    server_name agent.example.com;

    location / {
        proxy_pass http://127.0.0.1:8010;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Connection "";
        proxy_buffering off;      # SSE 实时事件流需要关闭缓冲
        proxy_read_timeout 3600s;
    }
}
```

SSE 事件流依赖长连接，务必关闭响应缓冲并放宽读超时，否则页面会出现「每一步都要手动刷新」的现象。
