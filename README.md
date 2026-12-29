# Kindle 家庭学习看板

飞书表单录入 → GitHub Actions 定时读取多维表格 → 生成墨水屏网页和 758×1024 PNG → Kindle 浏览器或越狱图片看板展示。

```text
手机飞书表单
   ↓
飞书多维表格「孩子学习看板」
   ↓ 每 10 分钟
GitHub Actions + 飞书只读接口
   ↓
index.html + board.png 发布到 GitHub Pages
   ↓
Kindle 浏览器打开网页，或 Kindle 端脚本定时拉取 board.png 全屏刷屏
```

## 一、飞书表格信息

- Base：`孩子学习看板`
- 数据表：`看板内容`
- 字段：内容、栏目、日期、完成、置顶、提交人、提交时间
- 手机表单：`手机快速提交`
- 管理视图：`Kindle展示`

栏目固定为：`今日作业`、`好词好句`、`待完成`、`老师通知`。

## 二、本地生成预览

依赖 Python 3.10+，无需安装第三方包。

```powershell
# 1. 用已登录的 lark-cli 导出记录
lark-cli base +record-list --as user `
  --base-token $env:FEISHU_APP_TOKEN `
  --table-id $env:FEISHU_TABLE_ID `
  --format json --limit 200 | Out-File -Encoding utf8 seeds/latest-records.json

# 2. 生成网页和 Kindle 原生分辨率 PNG
python scripts/build_board.py `
  --cli-json seeds/latest-records.json `
  --out site/index.html `
  --png site/board.png
```

直接双击 `site/index.html` 可在电脑浏览器预览；`site/board.png` 是 758×1024 固定单屏图片，可直接复制到 Kindle 查看，也可供越狱后的自动刷新脚本下载。生成 PNG 需要本机安装 Chrome、Chromium 或 Edge；GitHub Actions 会自动准备浏览器和中文字体。

## 三、配置飞书只读应用（GitHub Actions 用）

1. 打开飞书开放平台 <https://open.feishu.cn/>，创建「企业自建应用」。
   - 如果账号下没有企业/团队，按页面提示创建测试企业或团队，并把自己加入应用可用范围。
2. 在「权限管理」中开通只读权限：
   - `bitable:app:readonly`（查看、评论和导出多维表格）；
   - 若控制台按细粒度展示，则开通 `base:table:read`、`base:record:read`。
3. 在「版本管理与发布」中创建版本并发布（测试企业通常免审核或管理员即本人）。
4. 打开多维表格 → 右上角 `···` → `更多` → `添加文档应用`，把刚创建的应用加为协作者，权限选「可阅读」。
5. 在「凭证与基础信息」复制 `App ID` 和 `App Secret`。

> 应用只有多维表格只读权限，且只能访问被显式授权的这一个 Base。

## 四、发布到 GitHub Pages

1. 在 GitHub 创建一个**空仓库**（建议随机名称，不要写孩子姓名、学校）。
2. 推送本目录：

```powershell
git init
git branch -M main
git add .
git commit -m "Kindle family board"
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

3. 仓库 `Settings → Secrets and variables → Actions` 添加：

| Secret 名 | 值 |
|---|---|
| `FEISHU_APP_ID` | 飞书 App ID |
| `FEISHU_APP_SECRET` | 飞书 App Secret |
| `FEISHU_APP_TOKEN` | Base 链接中 `/base/` 后的 token |
| `FEISHU_TABLE_ID` | `tbl` 开头的数据表 ID |

4. 仓库 `Settings → Pages → Build and deployment → Source` 选择 **GitHub Actions**。
5. 打开 `Actions`，手动运行一次 `Sync Feishu to Kindle Board`。成功后在部署结果中得到 Pages 地址，形如：

```text
https://<用户名>.github.io/<仓库名>/
```

## 五、Kindle 上查看

1. Kindle 连接家庭 WiFi，打开「实验性浏览器」。
2. 输入 GitHub Pages 地址并加入书签。
3. 页面每 10 分钟自动刷新；Kindle 休眠后自动刷新会暂停，唤醒后手动刷新即可。
4. 若旧系统无法打开 HTTPS 地址，改用局域网方案：电脑运行

```powershell
python -m http.server 8000 --directory site
```

Kindle 访问 `http://<电脑局域网IP>:8000/`（需与电脑同一 WiFi，电脑不能关机/睡眠）。

## 六、PNG 全屏看板（越狱后的固定展示方案）

GitHub Actions 成功后，除网页外还会发布：

```text
https://<用户名>.github.io/<仓库名>/board.png
```

这张图没有浏览器地址栏，适合配合 KUAL、`eips`/FBInk、`kindle-dash` 或自定义定时唤醒脚本使用。Kindle 端只负责下载并显示图片，不在 Kindle 上直接勾选作业；完成状态仍由家长在飞书表格或表单中更新。

未越狱系统没有官方 kiosk 模式，不能可靠隐藏地址栏或锁定到单一网址。越狱、安装 KUAL/USBNetwork、屏蔽 OTA 和定时刷新脚本需要单独操作，操作前应备份 Kindle 文档并确认固件版本。

## 七、日常使用

- 手机飞书打开「手机快速提交」表单，粘贴微信群内容并提交。
- 作业完成后，在飞书表格勾选「完成」，Kindle 上会显示删除线。
- 重要通知可勾选「置顶」。
- 展示时间窗口可通过环境变量调整：`GOOD_DAYS`（好词好句，默认 3 天）、`NOTICE_DAYS`（通知，默认 7 天）、`TODO_DAYS`（待完成，默认 30 天）。

## 八、隐私注意

- 免费 GitHub Pages 的链接任何拿到地址的人都能访问，使用随机仓库名/地址，且不要填写孩子全名、学校、班级、老师联系方式等敏感信息。
- `site/index.html` 和 `seeds/latest-records.json` 已在 `.gitignore` 中，避免把真实内容提交到公开仓库；页面由 Actions 在运行时生成。
- GitHub 定时任务在仓库长期无活动时可能被自动停用，届时在 Actions 页面手动启用或改用本地定时推送。
