# 智能理财助手 Web 原型

当前版本是一个零安装依赖的本地 Web 原型，聚焦交银理财、中银理财和浦银理财产品筛选，并支持宁波银行理财产品可售额度监测。额度监测入口位于产品详情页，当前仅宁波银行接入了可售额度接口，交银理财、中银理财和浦银理财详情页会显示暂未接入。

## 启动

Git 仓库包含 `data/products.json` 产品目录。已有部署首次拉取该文件前，请备份服务器上的旧目录。如需迁移现有净值历史和登录账号，通过 SCP 或 SFTP 将 `finance.db` 和 `users.json` 一起传到该目录。如果原有 `data/` 下有 `discovered-products.json`，也一起迁移。

Windows 下双击项目根目录的 `FinanceNAV.exe`，即可在右下角通知区域找到「净值平台」图标。若图标收在隐藏区域，点击任务栏的 `^` 即可看到。左键点击图标打开平台，右键可查看日志或退出服务。网页地址为 <http://127.0.0.1:8080>，日志追加到同目录下的 `server.stdout.log` 和 `server.stderr.log`。

运行时请把 `FinanceNAV.exe`、`FinanceNAV.runtime` 和原有 `data` 目录放在一起。修改代码或网页后，可停止应用并重新打包：

```powershell
python -m pip install PyInstaller pystray==0.19.5 -r requirements-puyin.txt
.\deploy\windows\build.ps1
```

### 从源代码运行

使用工作区配置的 Python 运行：

```powershell
python server.py
```

然后打开 <http://127.0.0.1:8080>。

管理员可以直接创建账号，或预留白名单用户名让用户自行注册：

```powershell
python auth.py add admin
python auth.py allow friend
```

预留后，用户在登录页点击「注册账号」，输入白名单用户名并设置至少 8 位的密码。密码哈希保存到 `data/users.json` 对应条目中，注册完成后即可登录。用户名区分大小写，同一用户名只能注册一次。登录会话有效期为 24 小时。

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

- 交银理财、中银理财、浦银理财、施罗德交银理财产品列表
- 按发行机构、风险等级、最短持有期、最新净值日期和关键词筛选
- 关键词支持产品名、代码和机构名的字符顺序模糊匹配。输入 `周周鑫8` 可以匹配“周周鑫稳健款最短持有期（交享版）8号A”；输入多个词时用空格分隔，所有词都匹配的产品才会显示
- 产品列表分页显示，每页 50 条，筛选后自动回到第 1 页
- 列表和详情默认只读取本地 SQLite 数据库，不会因为翻页或刷新反复访问官网
- 服务默认按服务器本机时间每天 06:00 更新最新净值，可通过 `FINANCE_SYNC_TIME` 调整。交行分享页如果同时返回历史净值，程序会先检查数据库中是否已有返回的最近一条历史净值。有则只写入最新一条，即使更早日期有缺口也会跳过；没有则写入这批净值
- 在项目根目录运行 `python update_nav.py` 手动更新最新净值，使用与定时任务相同的写入规则。加 `--with-history` 同时补拉全部产品的历史，加 `--history-only` 只补拉历史。手动补拉历史会写入全部返回的历史净值，并覆盖同日旧值
- 定时和手动净值更新的进度、结果和错误追加到项目根目录的 `server.log`。在 ECS 的项目目录运行 `tail -f server.log` 可以实时查看
- 使用 `python update_nav.py --issuer puyin` 单独更新本地目录中符合持有期筛选的全部浦银理财产品。交行代销份额优先查交行分享页，其余份额直接查浦银官网。加 `--history-only` 可单独补拉浦银的历史净值
- 可用 `--data-dir /path/to/data` 指定数据目录。同一数据库同时运行一个更新任务。定时任务遇到冲突时会等待，手动命令会提示已有任务
- 所有已接入机构的净值查询共用超时处理。单个产品或批次超时会记录产品 ID，官网分页超时会继续拉后面能访问的页，并根据成功结果筛出待补查产品。当施罗德理财网目录超时时，按机构补查目录。主轮结束后立即补查，仍超时则每隔 10 分钟再试，每个查询最多 5 次（含首次查询）。HTTP 403 和人工验证不会触发超时重试，补查队列和结果会写入本次任务的日志
- 采集和导入保留最短持有期为 30 天及以下的产品。更新前会清理超过 30 天的产品和净值，也可运行 `python update_nav.py --prune-only` 单独清理数据库
- 浦银官网目录同步只保留在售公募产品；停售产品和私募产品不会写入本地产品库。手动补拉时按产品查询历史净值
- 手机和电脑的产品表头都可点击切换升序和降序，服务端在分页前对所有筛选结果排序
- 产品详情和净值走势图
- 宁波银行产品可售额度监测：按产品代码添加、设置万元提醒金额和查询间隔；超过阈值后在网页弹窗提示
- 显示净值日期和数据新鲜度
- 采集器接口已拆分，后续可以接入公开 API、浏览器采集或授权数据供应商

`data/products.json` 保存产品目录和导入时的净值，定时采集的净值写入 SQLite。数据仅用于信息整理和分析，不代表实时行情或投资建议。

交银、中银和浦银的公开入口已经接入采集器。浦银官网原始接口返回的是产品母子记录，采集器按官网页面规则合并母子产品，并过滤停售和私募产品。浦银最新净值每批查询最多 50 个产品，每批提交到数据库后再等待并请求下一批。批次间隔默认 0.3 秒，可通过 `FINANCE_PUYIN_DELAY` 调整。后续批次失败时，已提交的净值保留。

已识别为交通银行销售且有分享渠道码的产品统一查询交行 App 公开分享页。程序从 `PRDAFD0002.ajax` 取最新净值和历史净值。没有可用净值时，从 `PRDAFD0003.ajax` 取最新业绩日期的万份收益和七日年化，保存到独立的业绩表。两处都没有可用数据时，查询发行机构官网。分享页查询无需点击页面控件。交银理财默认使用渠道码 `JY`，可通过 `FINANCE_JIAOYIN_SHARE_REGISTER_CODE` 修改。其他交行代销份额可在 `data/bocom-products.json` 按 `issuer` 和 `fundCode` 配置 `bocomShareRegisterCode`，也可以指定交行分享页使用的 `shareCode`。

浦银理财的交行代销份额使用渠道码 `66`。可运行 `scan_puyin_channels.py`，按母产品登记编码从浦银官网读取最新说明书，用「份额类型」的销售代码匹配「销售机构」的银行。结果保存到 `data/puyin-sales-channels.json`，供产品列表和净值更新读取。已核实的销售银行优先于名称线索，`data/bocom-products.json` 中手动配置的分享渠道码仍可覆盖。定时更新直接读取结果文件。

扫描说明书需要 Python 包 `pypdf`。脚本优先用 `curl` 下载。直连 TLS 握手失败或系统没有 `curl` 时，会复用下文的 Playwright Chromium 环境访问浦银官网。在项目目录运行以下命令。可加 `--limit 100` 分批扫描，或加 `--registration Z7006926001824` 核查单只母产品。已处理的同版说明书会复用保存的解析结果。

```bash
python3 -m pip install pypdf
python3 scan_puyin_channels.py
```

沃德标签独立从 `PRDAFD0007.ajax` 读取，`brandHeaderImageInfo.brandHeaderImageFlag` 为 `4` 时标记为沃德优选，并保存到 `data/bocom-tags.json`。查询失败或未发现标志时，保留此前从分享页或交行产品目录确认的标签。

批量查询默认复用一个浏览器页面。每只产品的查询都会带上它自己的产品代码和渠道码。复用页无法确认份额或缺少响应时，会打开该产品的分享页补查。两次开始查询的间隔至少为 `FINANCE_JIAOYIN_DELAY`（默认 0.35 秒）。需要双并发时可设置 `FINANCE_JIAOYIN_SHARE_WORKERS=2`，每个工作线程维护自己的页面。

浦银、施罗德和交银分享页采集通过无头 Chromium 访问公开页面。Linux 部署时，使用服务使用的 Python 安装 Playwright，并以服务运行账号安装浏览器：

```bash
python3 -m pip install -r requirements-puyin.txt
python3 -m playwright install --with-deps chromium
```

Windows 默认使用已安装的 Microsoft Edge，也可将环境变量 `FINANCE_PUYIN_BROWSER_CHANNEL` 设置为 `chrome` 来使用已安装的 Google Chrome。定时任务和 `update_nav.py` 都使用同一配置。

施罗德产品目录来自中国理财网。仓库中的 `data/schroder-products.seed.json` 包含 94 个产品的 96 个份额及已核实的公开净值快照。最短持有期均为 30 天及以下。最新和历史净值都通过交行 `JS` 分享页查询。分享页失败或没有可用净值或业绩时，保留已有数据，并在更新日志中统计跳过的份额。中国理财网目录仅在显式运行 `--interactive` 时用于扩充产品清单。

ECS 拉取代码并安装 Playwright 后，在项目目录运行：

```bash
python3 update_nav.py --issuer schroder --with-history
```

脚本自动读取随代码发布的份额清单，更新 `data/finance.db` 并将更新后的配置保存到 `data/schroder-products.json`。同一份额优先使用本地更新后的配置。使用 `--data-dir` 指定其他目录时，将初始清单放在对应目录。可在有图形界面的电脑运行 `python update_nav.py --issuer schroder --interactive`，按中国理财网的提示完成验证并扩充份额清单。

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
- `GET /api/monitors`、`POST /api/monitors`：读取和添加额度监测项
- `PATCH /api/monitors/{id}`、`DELETE /api/monitors/{id}`：暂停/启用或删除监测项
- `POST /api/monitors/{id}/check`：立即查询一次宁波银行可售额度
- `GET /api/monitor-alerts`、`POST /api/monitor-alerts/{id}/ack`：读取和确认网页告警

历史补拉覆盖全部已接入产品。官网历史接口返回 HTTP 403 时，结束该机构本轮官网历史查询，其余机构继续，未取到的数据保留原值。

额度监测目前使用宁波银行公开页面背后的产品目录接口，只按产品代码精确查询，不抓取全部产品。默认每 60 秒查询一次，允许的间隔范围为 30 秒至 1 小时；查询失败会保留上次成功额度并在监测项中显示错误。服务端需要能调用系统 `curl`（Windows 通常自带 `curl.exe`）。

支持的列表参数：`issuer`、`risk`、`maxHoldingDays`、`keyword`、`sort`、`order`。

## 导入真实数据

中国理财网或其他已授权来源导出的 JSON/CSV，可以通过统一入口导入：

```powershell
python sync.py --input data/import-example.json --source 中国理财网
```

导入器支持常见中文列名，例如产品名称、登记编码、发行机构、风险等级、最短持有期、净值日期和单位净值。真实文件建议先复制到 `data/` 目录，再执行导入。
