# xhs-public-scraper · 小红书公开数据抓取（不登录）

用本机的 Edge / Chrome 浏览器以**游客身份**打开小红书页面，读取页面自带的数据，同时把页面发出的 `/api/sns/` 接口返回存成 JSON（抓包）。全程不登录、不破解签名、不处理验证码。

能抓：笔记的点赞 / 收藏 / 评论 / 分享数、作者 userId、前 10 条评论；主页的小红书号、userId、粉丝数、第一页笔记；首页推荐流的笔记链接。

## 直接用（Windows，不用装 Python）

1. 到本仓库的 **Releases** 下载 `xhs-public.exe`，放进一个单独的文件夹。
2. 双击运行，按菜单选：
   - `1` 抓笔记：粘贴笔记链接或 App 里复制的整段分享文本，一行一条，粘完再按一次回车
   - `2` 抓主页：粘贴主页链接或 24 位 userId
   - `3` 抓首页推荐流：可顺便逐篇抓互动数和评论
3. 结果在 exe 旁边的 `xhs_output` 文件夹里，CSV 可以直接用 Excel 打开。

电脑上要有 Microsoft Edge（Win10 / Win11 自带）或 Google Chrome。exe 也能在命令行带参数用，参数和下面的 Python 版一样，例如 `xhs-public.exe note "链接"`。

> 第一次运行时 Windows 可能弹出"已保护你的电脑"，因为 exe 没有数字签名：点"更多信息" → "仍要运行"。

## 用 Python 运行源码

```powershell
py -m pip install -r requirements.txt
```

| 命令 | 作用 | 例子 |
|---|---|---|
| `note` | 抓笔记：点赞、收藏、评论、分享数、作者 userId、前 10 条评论 | `py xhs_public.py note "链接或整段分享文本"` |
| `user` | 抓主页：userId、小红书号、粉丝数、获赞与收藏、第一页笔记 | `py xhs_public.py user <24位userId>` |
| `feed` | 抓首页推荐流，拿一批笔记链接；加 `--deep` 再逐篇打开 | `py xhs_public.py feed --limit 20 --deep` |

- 笔记链接可以是 `xiaohongshu.com/explore/…`、`/discovery/item/…`、`xhslink.com` 短链，或整段分享文本，脚本会自己找出链接。
- 链接多时写进文本文件，一行一个：`py xhs_public.py note -f links.txt`
- `note` 加 `--with-author` 会顺便抓每篇笔记作者的主页（拿到小红书号）。
- 不带参数运行 `py xhs_public.py` 会出现和 exe 一样的菜单。

常用参数：`--out 目录`（默认 `xhs_output`）、`--show` 显示浏览器窗口、`--browser msedge|chrome`、`--delay 3-6` 两次打开页面之间随机等几秒、`--no-raw` 不保存接口原始 JSON。

## 自己打包 exe

```powershell
.\build.ps1
```

生成的 `dist\xhs-public.exe` 是单文件程序（约 50 MB），里面带了 Python 和 Playwright，但不带浏览器，运行时调用电脑上的 Edge / Chrome。

## 输出文件

| 文件 | 内容 |
|---|---|
| `notes_*.csv` | note_id、标题、正文、标签、发布时间、IP 属地、liked / collected / comment / share 数、作者 author_id、作者主页链接 |
| `comments_*.csv` | 评论 id、上级评论 id（楼中楼）、评论者 user_id、昵称、内容、点赞数、IP 属地、时间、是否作者 |
| `users_*.csv` | user_id、red_id（小红书号）、昵称、简介、性别、IP 属地、标签、关注 / 粉丝 / 获赞与收藏 |
| `user_notes_*.csv` | 主页第一页的笔记：标题、点赞数、类型、发布时间、封面 |
| `feed_*.csv` | 推荐流里的笔记 id、标题、点赞数、作者 id、可直接打开的链接 |
| `api_raw/时间/*.json` | 抓到的接口原始返回，例如 `comment_page.json` 就是评论接口 |

## 游客模式的限制（2026-12 实测）

- 第 10 条以后的评论要登录（页面显示"登录查看全部评论内容"）。
- 主页笔记列表的 noteId 被网站置空，没法从主页直接点进每篇笔记，要用推荐流或分享链接拿笔记。
- 粉丝数、获赞与收藏对游客只显示约数（"1千+"、"1万+"）。点赞过万也只显示"3.9万"这种约数，脚本会换算成 39000，并在 `counts_approx` / `like_count_approx` 列标 True。
- 没做搜索，游客基本搜不了。
- 部分地区打开 xiaohongshu.com 会跳到 rednote.com（国际版域名），数据结构一样，脚本两个都认。

## 注意

- 遇到登录页会跳过这一条；遇到验证码会**整体停下**并保存已抓的部分。这时别连着重试，隔一段时间再跑。
- 请控制量和频率：默认每次打开页面间隔 3~6 秒，推荐流默认最多 20 条。小红书用户协议不允许未经授权的自动抓取，评论里的昵称、IP 属地属于个人信息，只用于自己的分析研究，不要批量收集个人信息或转卖。
- 网站改版后页面里的数据位置可能变；读不到数据时会提示"页面里没有笔记数据"，需要按新结构调整 `xhs_public.py` 里的字段路径。
- `.xhs_guest_profile` 文件夹存的是游客浏览器的 Cookie，删掉也没关系，下次运行会重新生成。
