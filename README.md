# link-service — Emby 联动服务端

Emby.Plugin.Link 插件的配套服务端：事件接收 + VICETK 协议适配 + 插件一键自动部署。Python 3.8+，纯标准库，零第三方依赖。

## 功能

### 1. 插件自动部署（ETK 同款 Docker Socket 方案）
- 挂载 `/var/run/docker.sock`，经 Docker Engine API 完成：定位 Emby 容器（镜像/名称特征）→ 从容器 Mounts 解析插件目录 → `put_archive` 写入 DLL（旧版备份 `.bak`）→ `container.restart` → 轮询 `/Plugins` 确认加载 → REST 回写配置 → ping 端到端验证
- 部署通道优先级：docker.sock（同宿主机，零凭据）> Emby API 直传 > SSH（可选）> 手动指引

### 2. VICETK 协议适配层
- VICETK 的事件入口是 Emby-webhook 契约（`/api/emby/webhook?token=`），与插件出站契约不同，本服务做协议转换
- 事件映射：Added/Updated/Reconcile → `item.add`，Removed → `item.deleted`（VICETK 只识别入库类）
- VICETK 自动发现：端口探测（SPA title 指纹）+ webhook token 三级获取（SSH 反查 users.db > 同机直读 setting.yaml > 无）

### 3. 事件接收与令牌
- `POST /api/link/events`：双令牌校验（push_token=插件 ApiKey / event_token=插件 EventToken，两者都接受）
- 端口自动同步：serve 端口被占自动顺延并写 `state.json`，install 读取它生成 ServerUrl，全链路一致
- 每次请求热读 `state.json`（install 更新令牌后无需重启服务）

## 部署（Docker Compose，推荐）

```yaml
# docker-compose.yml（与 Emby 同宿主机）
services:
  link-service:
    image: python:3.12-slim
    container_name: link-service
    restart: unless-stopped
    network_mode: host
    volumes:
      - ./link_service.py:/app/link_service.py:ro
      - ./plugins:/app/plugins:ro
      - ./state.json:/app/state.json
      - /opt/emby/config:/opt/emby/config
      - /opt/115-station/config:/opt/115-station/config:ro
      - /var/run/docker.sock:/var/run/docker.sock
    working_dir: /app
    command: ["python3", "link_service.py", "serve", "--port", "5257"]
```

安装/更新插件（零 SSH）：

```bash
docker exec link-service python3 /app/link_service.py install \
    --emby-url http://<emby-host>:8096 --api-key <KEY> --force-deploy
```

## 已知工程要点

- Docker Socket 大归档 PUT 需分块发送 + `shutdown(SHUT_WR)`，否则 ConnectionReset
- Emby 4.10 对 `/api/*` 路由有全局鉴权前置：调用插件回调需同时带 API KEY 与 X-Link-Token
- `serve` 端口被占自动顺延（+1..+20），实际端口写 `state.json` 的 `service_port`
- 配套插件仓库：[Emby.Plugin.Link](https://github.com/vic4728/Emby.Plugin.Link)

## 分支规范

与插件仓库一致：`feat/*` 分支开发 → PR 合入 main；提交描述说明 what/why/verify。
