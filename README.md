# obsidian-7bu-uploader

> 自动把 Obsidian 里粘贴的图片上传到 [7bu.top](https://7bu.top)(或任何兼容 Lsky Pro API 的图床),把笔记中的 `![[xxx.png]]` 引用替换成 HTML `<img>` 标签,然后删掉本地图片文件。

## 为什么需要它

如果你用 Obsidian 写文章,然后通过插件(例如 [Enveloppe / obsidian-mkdocs-publisher](https://github.com/Enveloppe/obsidian-mkdocs-publisher))发布到博客,**本地图片不会被发布**——博客里只会出现碎掉的引用。

通常的解决办法是:每粘一张图,手动打开图床网页 → 上传 → 复制链接 → 回到 Obsidian 替换引用。一篇图多的文章下来非常痛苦。

这个脚本把整条流程自动化。你的工作流不变:

```
Cmd+V 粘贴图片 → Obsidian 自动写入 ![[PixPin_xxx.png]] → (后台 daemon 接管)
                                                    │
                                                    ├─ 上传到 7bu
                                                    ├─ 把所有 .md 里的 ![[PixPin_xxx.png]] 换成 <img>
                                                    └─ 删除本地图片
```

几秒钟后 Obsidian 自动 reload 文件,你看到的就是已经托管在图床上的图。

## 工作原理

- 用 [`watchdog`](https://pypi.org/project/watchdog/) 监听 vault 根目录(对应 Obsidian 默认的粘贴位置)新增图片文件。
- 等文件写完(轮询大小直到稳定),POST 到 `https://7bu.top/api/v1/upload`,Bearer token 鉴权,multipart 上传。
- 拿到响应里的 `data.links.url`,用一个可配置的 HTML 模板包装。
- 在整个 vault 内 `rglob` 所有 `.md`,用正则把 `![[文件名.ext]]` 和 `![[文件名.ext|尺寸]]` 全部替换。
- **只有当至少替换了一个引用,才会删本地图**——这点很重要,如果你"先粘图、后写引用",脚本会等几秒重试,确认替换后再删。

## 系统要求

- macOS / Linux(Windows 也能跑,只是没有现成的 launchd 配置)
- Python ≥ 3.10
- 一个 [7bu.top](https://7bu.top) 账号 + API token,或任何 [Lsky Pro](https://github.com/lsky-org/lsky-pro) 兼容的自建图床

## 安装

```bash
git clone https://github.com/<your-username>/obsidian-7bu-uploader.git
cd obsidian-7bu-uploader
pip install -r requirements.txt
```

## 配置

```bash
cp config.example.json config.json
```

编辑 `config.json`(已加入 `.gitignore`,不会被提交):

```json
{
  "token": "你的_7bu_API_token",
  "vault_path": "/Users/yourname/Documents/MyObsidianVault",
  "api_url": "https://7bu.top/api/v1/upload",
  "strategy_id": null,
  "album_id": null,
  "watch_recursive": false,
  "delete_local_after_upload": true,
  "html_template": "<img src=\"{url}\" alt=\"{alt}\" loading=\"lazy\" style=\"display:block;margin:1em auto;max-width:100%;height:auto;\" />"
}
```

| 字段 | 说明 |
|---|---|
| `token` | **必填**。在 7bu 后台 → 设置 → 接口 token 里生成 |
| `vault_path` | **必填**。Obsidian vault 的绝对路径,即你 `.obsidian/` 所在的目录 |
| `api_url` | 默认 `https://7bu.top/api/v1/upload`。如果你用自建 Lsky Pro,改成你的实例地址 |
| `strategy_id` | 可选。7bu 的存储策略 ID(数字),用来指定上传到哪个存储 |
| `album_id` | 可选。相册 ID(数字),把上传的图归到某个相册 |
| `watch_recursive` | 默认 `false`。设 `true` 会监听 vault 下所有子目录(适合把附件放在子文件夹的人) |
| `delete_local_after_upload` | 默认 `true`。设 `false` 会保留本地图(但 git 会跟踪它们,自己酌情) |
| `html_template` | 替换用的 HTML 模板。`{url}` 替换为图床地址,`{alt}` 替换为去掉后缀的文件名 |
| `cleanup_enabled` | 默认 `false`。设 `true` 开启"无人引用就清理"功能(必须配合 `album_id`) |
| `cleanup_grace_days` | 默认 7。一张图在 vault 里**连续找不到引用**多少天后才删 |
| `cleanup_interval_hours` | 默认 6。每隔多少小时扫一次相册 |

### HTML 模板示例

默认模板生成居中、自适应、懒加载的图片。后续要让某张图浮动到左边或缩小,直接在笔记里手动改那一行的 `style` 属性即可。

```html
<!-- 默认:居中 + 自适应 -->
<img src="..." alt="..." loading="lazy" style="display:block;margin:1em auto;max-width:100%;height:auto;" />

<!-- 浮动到右侧、宽 40% -->
<img src="..." alt="..." loading="lazy" style="float:right;width:40%;margin:0 0 1em 1em;" />

<!-- 给一个 class 用 CSS 控制(博客主题里定义样式) -->
<img class="post-image" src="..." alt="..." loading="lazy" />
```

如果你只想要简单 markdown,把模板改成 `"![{alt}]({url})"` 也行。

## 自动清理孤儿图片(可选)

如果你笔记里删掉了某个 `<img>` 标签,图床上对应的图就成了"孤儿"——占空间但没人引用。这个功能可以自动清掉它们,**前提是它们住在你指定的 7bu 相册里**。

### 工作方式

1. **作用域围栏**:脚本**只看你指定的那个相册**。相册外的图(你头像、其它项目的图)永远不会被碰。
2. 每隔 `cleanup_interval_hours` 小时,daemon 会:
   - 通过 API 列出相册里所有图片(每张图都有一个 URL 和 一个 key)
   - 把整个 vault 里所有 `.md` 文件读出来拼成一大段文字
   - 对每张图,检查它的 URL 是不是出现在这段文字里
3. 如果出现 → 这张图还在用,跳过
4. 如果没出现 → 标记为"孤儿",并在 `cleanup_state.json` 里记一个时间戳
5. 下次扫描时再看:孤儿的时间戳已经超过 `cleanup_grace_days` 天 → 调用 `DELETE /api/v1/images/{key}` 把它从 7bu 删掉
6. 如果一张曾经的孤儿又被你引用了(比如撤销了删除),它会从孤儿列表里被"赦免"

### 启用步骤

1. 在 7bu 网页建一个相册,记下 album_id(URL 末尾的数字)
2. 改 `config.json`:
   ```json
   "album_id": 12345,
   "cleanup_enabled": true,
   "cleanup_grace_days": 7,
   "cleanup_interval_hours": 6
   ```
3. 重启 daemon

### 安全性

- **永远只操作相册内的图**;非相册图不可见。
- **有 7 天宽限期**(可调),避免"剪切粘贴"过程中临时无引用就被秒删。
- **状态文件 `cleanup_state.json`**(gitignored)记录每张孤儿首次被发现的时间,即使 daemon 中途重启也能续上,不会因为重启而把时间重置。
- 一张图必须**连续 N 天都没被引用**才会删。某天意外没引用、第二天又加回来,孤儿状态会被清除,计时归零。

> ⚠️ 注意:如果你的图被外部网站(博客发布版、Notion、Twitter)引用,脚本看不到那些。**只把"博客文章自动清理"用这个相册**,其它"我不确定还有人引用"的图,放别的相册或者别开相册。

## 使用

### 手动跑(调试用)

```bash
python3 upload_images.py
```

留着终端开,在 Obsidian 里粘一张图,看日志确认流程跑通。`Ctrl+C` 退出。

### 后台开机自启(macOS / launchd)

```bash
# 1. 复制模板,改名时带 local. 前缀(避免 git 跟踪)
cp launchd/com.example.obsidian-7bu-uploader.plist \
   launchd/local.com.yourname.obsidian-7bu-uploader.plist

# 2. 编辑这个新文件,把 {{PROJECT_DIR}} 和 {{PYTHON}} 替换成实际路径
#    PROJECT_DIR = pwd 给出的绝对路径
#    PYTHON      = which python3 给出的绝对路径

# 3. 装到 LaunchAgents
cp launchd/local.com.yourname.obsidian-7bu-uploader.plist \
   ~/Library/LaunchAgents/

# 4. 加载
launchctl load ~/Library/LaunchAgents/local.com.yourname.obsidian-7bu-uploader.plist
```

日志会写到项目目录下的 `uploader.log`。

卸载:

```bash
launchctl unload ~/Library/LaunchAgents/local.com.yourname.obsidian-7bu-uploader.plist
rm ~/Library/LaunchAgents/local.com.yourname.obsidian-7bu-uploader.plist
```

### Linux / systemd

写一个 user unit `~/.config/systemd/user/obsidian-7bu-uploader.service`:

```ini
[Unit]
Description=Obsidian 7bu image uploader

[Service]
WorkingDirectory=/absolute/path/to/obsidian-7bu-uploader
ExecStart=/usr/bin/python3 /absolute/path/to/obsidian-7bu-uploader/upload_images.py
Restart=always

[Install]
WantedBy=default.target
```

启用:

```bash
systemctl --user daemon-reload
systemctl --user enable --now obsidian-7bu-uploader
journalctl --user -u obsidian-7bu-uploader -f   # 看日志
```

## 兼容性 / 已知坑

- **只匹配 wikilink 写法** `![[xxx.png]]`(包括 `![[xxx.png|300]]` 这种带尺寸的)。如果你 Obsidian 设了"使用标准 markdown 链接",粘图后是 `![](xxx.png)`,目前不支持——欢迎 PR。
- **只监听 vault 根目录**(默认)。Obsidian 默认就把粘贴的附件放在根目录;如果你在 `设置 → 文件与链接 → 默认附件位置` 里改成了子文件夹,把配置里的 `watch_recursive` 设成 `true`。
- **替换成功后才删本地图**。如果你粘图后没在任何 `.md` 里写引用,脚本重试 10 次还是找不到,会保留本地图并打印警告。
- **Obsidian 会自动 reload**:文件被替换后,如果你正在编辑那个笔记,Obsidian 会提示文件已变化并重新加载;不会有冲突。
- 兼容任何 Lsky Pro v2 风格的 API。`api_url` 指向自己的实例即可。

## API 参考

7bu 的接口文档:<https://7bu.top/page/api-docs.html>

本脚本只用了 `POST /api/v1/upload`,响应中读取 `data.links.url`。

## License

未指定(All rights reserved by default)。如需用于自己的项目,请联系作者。

## Contributing

PR welcome,特别是以下方向:

- 支持标准 markdown `![](xxx.png)` 写法
- 支持其它图床(SM.MS、imgur、Cloudflare R2 等)的 provider 插件式架构
- 重命名图床上的文件名(目前用 Obsidian 默认的 `PixPin_xxx`,有点丑)
- Windows 上的开机自启方案
