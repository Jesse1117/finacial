# 外部访问配置

这组脚本使用 Cloudflare Tunnel，将本机的 `127.0.0.1:8080` 映射到 HTTPS 域名，不需要开放路由器端口。

## 首次配置

在项目根目录打开 PowerShell：

```powershell
python auth.py add admin
.\deploy\cloudflared\install.ps1
.\deploy\cloudflared\setup.ps1 -Hostname finance.example.com
```

`finance.example.com` 必须替换成已经添加到当前 Cloudflare 账号的域名。`setup.ps1` 会打开一次浏览器授权，并创建名为 `finance-radar` 的 Tunnel。授权证书和 Tunnel 凭据保存在当前 Windows 用户的 `.cloudflared` 目录中。

## 启动访问

```powershell
.\deploy\cloudflared\start.ps1
```

脚本会检查本地服务，未启动时自动启动，然后运行 Tunnel。外部访问地址是 `https://finance.example.com`，用户仍需输入 `data/users.json` 中创建的白名单账号和密码。

## 注意事项

- 电脑关机或脚本停止时，外部访问会中断。
- 不要开放 `8080` 端口，不要把服务监听地址改成 `0.0.0.0`。
- 不要提交或分享 `data/users.json`、`tools/cloudflared.exe`、`deploy/cloudflared/config.yml`。
- 要停止外部访问，在运行窗口按 `Ctrl+C`。
