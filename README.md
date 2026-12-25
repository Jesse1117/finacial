# 智能理财助手 Web 原型

当前版本是一个零安装依赖的本地 Web 原型，聚焦交银理财、中银理财和浦银理财产品筛选，并支持宁波银行理财产品可售额度监测。额度监测入口位于产品详情页，当前仅宁波银行接入了可售额度接口，交银理财、中银理财和浦银理财详情页会显示暂未接入。

## 启动

通过 Git 克隆后，请先将实际的 `products.json` 放到 `data/`。如需迁移现有净值历史和登录账号，通过 SCP 或 SFTP 将 `finance.db` 和 `users.json` 一起传到该目录。如果原有 `data/` 下有 `discovered-products.json`，也一起迁移。

Windows 下双击项目根目录的 `FinanceNAV.exe`，即可在右下角通知区域找到「净值平台」图标。若图标收在隐藏区域，点击任务栏的 `^` 即可看到。左键点击图标打开平台，右键可查看日志或退出服务。网页地址为 <http://127.0.0.1:8080>，日志追加到同目录下的 `server.stdout.log` 和 `server.stderr.log`。

运行时请把 `FinanceNAV.exe`、`FinanceNAV.runtime` 和原有 `data` 目录放在一起。修改代码或网页后，可停止应用并重新打包：

```powershell
python -m pip install PyInstaller pystray==0.19.5
.\deploy\windows\build.ps1
```

### 从源代码运行

使用工作区配置的 Python 运行：

```powershell
python server.py
```

然后打开 <http://127.0.0.1:8080>。

首次使用前创建白名单账号（密码不会以明文保存）：

```powershell
python auth.py add admin
python auth.py add friend
```

只有 `data/users.json` 中的账号可以登录。登录会话有效期为 24 小时，退出或过期后需要重新登录。

也可以直接指定端口：

```powershell
python server.py --port 8090
```

## 让外部用户访问

本项目默认只监听 `127.0.0.1:8080`，不需要在路由器上开放端口。推荐使用 Cloudflare Tunnel 将本地服务映射到自己的 HTTPS 域名，外部用户打开域名后仍然必须通过本项目的白名单登录。

前置条件：

- 一个已经添加到 Cloudflare 的域名，例如 `example.com`
- 当前电脑可以正常访问互联网
- 已先创建至少一个白名单账号

在项目根目录 PowerShell 中执行：

```powershell
python auth.py add admin
.\deploy\cloudflared\install.ps1
.\deploy\cloudflared\setup.ps1 -Hostname finance.example.com
.\deploy\cloudflared\start.ps1
```

首次执行 `setup.ps1` 时会打开 Cloudflare 授权页面，需要选择该域名所在的站点。配置完成后，把 `https://finance.example.com` 发给白名单用户即可。以后只需在本机运行 `.\deploy\cloudflared\start.ps1`；它会自动启动本地服务和隧道。按 `Ctrl+C` 可停止隧道。

不要把 `data/users.json`、`tools/cloudflared.exe` 或 `config.yml` 发给他人，也不要把服务改为监听 `0.0.0.0`。如果更换域名，重新执行 `setup.ps1 -Hostname 新域名` 即可。

## 当前能力

- 交银理财、中银理财、浦银理财产品列表
- 按发行机构、风险等级、最短持有期、最新净值日期和关键词筛选
- 产品列表分页显示，每页 50 条，筛选后自动回到第 1 页
- 列表和详情默认只读取本地 SQLite 数据库，不会因为翻页或刷新反复访问官网
- 服务运行期间每天按本机时间 00:00 全量更新三家机构的净值，刷新最新净值并按批次补拉历史。可通过 `FINANCE_SYNC_TIME` 调整时间，或通过 `POST /api/sync` 手动触发一次
- 浦银官网目录同步只保留在售公募产品；停售产品和私募产品不会写入本地产品库。浦银详情页按单产品查询净值并缓存，避免搬运官网 135 万条历史记录
- 只有本地没有历史记录的产品，首次查看详情才会请求完整历史；历史缓存最多保留 300 个最近查看产品
- 按近 7 日、30 日年化收益、单位净值、更新时间排序
- 产品详情和净值走势图
- 宁波银行产品可售额度监测：按产品代码添加、设置万元提醒金额和查询间隔；超过阈值后在网页弹窗提示
- 显示数据来源、净值日期、采集时间和数据新鲜度
- 采集器接口已拆分，后续可以接入公开 API、浏览器采集或授权数据供应商

`data/products.json` 保存最近一次同步结果。页面会同时显示净值日期、采集时间和数据新鲜度；净值日期落后时会标记为可能滞后。数据仅用于信息整理和分析，不代表实时行情或投资建议。

交银、中银和浦银的公开入口已经接入采集器。浦银官网原始接口返回的是产品母子记录，采集器按官网页面规则合并母子产品，并过滤停售和私募产品。需要注意，浦银的“只更新当前净值”接口按最新记录流读取前 5 页，详情页会按指定产品补拉并缓存完整净值历史；这是为了避免直接搬运官网超过 135 万条历史记录。

```powershell
python sync.py --live --issuer puyin
```

如果只想补采某一个产品，可以按交银产品代码定向同步：

```powershell
python sync.py --live --issuer jiaoyin --keyword 5811226356 --limit 1
```

同步完成后刷新网站即可看到官网数据。全量目录同步会按产品代码合并，保留本地已经采集的历史净值；采集器使用官网公开页面/接口，不需要银行账号或登录信息。官网调整页面结构时，需重新校准对应适配器。

## API

- `GET /api/products`
- `GET /api/products/{product_id}`
- `GET /api/sources`
- `GET /api/source-runs`
- `POST /api/sync`：后台启动一次手动全量更新；先更新最新净值，再为本地历史少于 30 条的产品补拉历史，已有 30 条及以上的产品只更新最新值
- `POST /api/sync-latest`：后台启动一次只更新当前净值的任务；只调用两家官网的产品列表净值接口，不请求历史净值，适合历史接口风控期间使用；任务完成后页面会自动刷新列表
- `GET /api/sync-status`：查询更新机构、页码、已写入数量和百分比
- `GET /api/monitors`、`POST /api/monitors`：读取和添加额度监测项
- `PATCH /api/monitors/{id}`、`DELETE /api/monitors/{id}`：暂停/启用或删除监测项
- `POST /api/monitors/{id}/check`：立即查询一次宁波银行可售额度
- `GET /api/monitor-alerts`、`POST /api/monitor-alerts/{id}/ack`：读取和确认网页告警

手动历史补拉每次最多处理 50 个产品；如果官网历史接口返回 403，会立即停止该机构本轮历史请求并进入 30 小时冷却，但最新净值更新不受影响。

额度监测目前使用宁波银行公开页面背后的产品目录接口，只按产品代码精确查询，不抓取全部产品。默认每 60 秒查询一次，允许的间隔范围为 30 秒至 1 小时；查询失败会保留上次成功额度并在监测项中显示错误。服务端需要能调用系统 `curl`（Windows 通常自带 `curl.exe`）。

支持的列表参数：`issuer`、`risk`、`maxHoldingDays`、`keyword`、`sort`、`order`。

## 导入真实数据

中国理财网或其他已授权来源导出的 JSON/CSV，可以通过统一入口导入：

```powershell
python sync.py --input data/import-example.json --source 中国理财网
```

导入器支持常见中文列名，例如产品名称、登记编码、发行机构、风险等级、最短持有期、净值日期和单位净值。真实文件建议先复制到 `data/` 目录，再执行导入。
