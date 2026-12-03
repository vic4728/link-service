# CHANGELOG — 变更记录（复盘文档）

> 每次修改、修复 bug、增减功能都必须在此追加一条记录（最新在上）。
> 格式：`## [日期] 类型: 标题` + 改了什么 / 为什么改 / 怎么验证 / 影响范围。
> 类型：feat（功能）/ fix（修复）/ refactor（重构）/ docs（文档）/ infra（部署/环境）。


> 本文件为 link-service 仓库视角；插件侧变更见 Emby.Plugin.Link 仓库 CHANGELOG.md。

---
## [2026-12-05] infra: VICETK 项目定位澄清 + fork 上游同步

**改了什么**
- 确认 VICETK = vic4728/115-station（fork of pancras-loe/115-station）的 custom 分支：主体 115-station + ETK 部分功能移植（约 20 个 vicetk*.go，internal/api/）+ 个人需求定制
- 同步上游 master（1c55c9f TG 机器人修复）→ custom（merge commit 7db4b0b），custom 现 ahead 109 / behind 0
- 用户级记忆 + DEV_ENV.md §0.1 写入项目拓扑与分支策略

**为什么改**
- 明确代码修改路径（fork 仓库 custom 分支 → 同步宿主机 → compose build），避免直接改宿主机拷贝导致漂移

**怎么验证**
- `gh api repos/vic4728/115-station/compare/master...custom` → ahead 109 / behind 0
- 宿主机 `/opt/115-station` 含 19 个 vicetk*.go（与 GitHub custom 分支一致）

**影响范围**：VICETK 后续所有定制开发的基准路径；上游更新同步方式（GitHub API merge，非 rebase）

---

---
## [2026-12-04] docs: 仓库描述中性化（移除第三方项目对照表述）

**改了什么**
- Emby.Plugin.Link：README/configPage.html/csproj Description/VicetkNfoProviderBase 注释，共 6 处
- link-service：link_service.py 注释/docstring/CLI description（24 处）+ README + docker-compose.yml（3 处）
- 对照性表述改中性："类 ETK 一键安装"→"一键自动部署"、"ETK 类后端"→"联动服务后端"等；VICETK 产品名保留

**为什么改**
- 用户红线：仓库描述不带对第三方项目的对照性表述（避免 PR 时归属混淆）

**怎么验证**
- 逐行上下文脚本复核（区分 VICETK 子串）：双仓库独立引用 = 0
- 插件 dotnet build 0 错误；PR #1/#2 CI 绿勾合入

**影响范围**：所有对外可见的文档与注释；红线已写入跨会话记忆

---

---
## [2026-12-04] infra: GitHub 仓库建立 + CI 流水线 + PR 工作流

**改了什么**
- 新建 vic4728/Emby.Plugin.Link（main）与 vic4728/link-service（main），基线提交含完整三段式描述
- 各加 `.github/workflows/ci.yml`：插件 dotnet build Release + DLL 产物校验；服务端 py_compile + find_free_port 冒烟
- README 增加"分支工作流说明"章节

**为什么改**
- 用户要求：功能走 PR 流程、main 干净、提交描述规范（改了什么/为什么改/怎么验证），便于后期 PR 给上游作者审核

**怎么验证**
- Actions 双仓库全绿（17s / 10s）；PR 全流程演练（feat 分支 → CI → merge → 删分支 → main 同步）

**影响范围**：后续所有功能开发的固定流程；注意 MCP token 无建仓权限，用 gh CLI

---

---
## [2026-12-04] infra: link-service 迁移 Compose 部署（零手动部署定型）

**改了什么**
- 服务器形态三连演进：本机 systemd 版（Windows 5257）→ SSH 部署 → **Compose 容器版（Emby 宿主机 192.168.50.18:/opt/link-service）**
- docker-compose.yml：python:3.12-slim + host 网络 + 挂载 docker.sock/Emby 配置/VICETK 配置(ro)
- 修复 Docker Socket 大归档 PUT ConnectionReset：分块发送（64KB memoryview）+ shutdown(SHUT_WR)
- systemd 版 disable 停用

**为什么改**
- 用户确认 VICETK 与 Emby 同主机 → link-service 应同宿主机部署，docker.sock 通道零凭据零 SSH

**怎么验证**
- 容器内 docker.sock 部署单测通过；全新状态（删 DLL+重启）→ docker exec 一条 install 命令完整恢复
- reconcile 113 条转发 113/113，VICETK 入库事件累计 467 条

**影响范围**：运维入口变为 docker compose/docker exec；开发机仅改码+pscp 同步

---

---
## [2026-12-04] feat: 端口自动同步 + 双令牌模型（link-service）

**改了什么**
- serve 端口被占自动顺延（+1..+20），实际端口写 state.json（service_port）；install 读它生成 ServerUrl，三方端口一致
- 双令牌：push_token（=插件 ApiKey，出站校验）/ event_token（=插件 EventToken，入站回调）分离，服务端两者都接受
- VICETK token 三级获取：SSH 反查 users.db > 同机直读 setting.yaml（emby-notify 段）> 无
- 事件映射修正：VICETK 只识别入库类——Added/Updated/Reconcile→item.add，Removed→item.deleted

**为什么改**
- 端口/令牌硬编码导致换部署环境即失效；VICETK 401 拒收 item.updated

**怎么验证**
- 占用 5257 启动第二实例自动切 5258 并写 state；reconcile 全链路转发成功

**影响范围**：换端口/换 IP 部署零配置改动

---
