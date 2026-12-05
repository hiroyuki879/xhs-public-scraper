# -*- coding: utf-8 -*-
"""
xhs_public.py —— 小红书 / rednote 公开数据抓取（游客模式，不登录）

原理
  用 Playwright 打开本机的 Edge（或 Chrome），以游客身份访问页面，同时做两件事：
    1) 读页面里的 window.__INITIAL_STATE__（服务端直接渲染进页面的数据）
    2) 监听页面自己发出的 /api/sns/ 接口请求，把返回的 JSON 原样存下来（抓包）
  不逆向签名、不绕过验证码。遇到登录墙就跳过这一条，遇到验证码就整体停下。

游客能拿到的（2026-12 实测）
  笔记页：标题、正文、标签、发布时间、IP 属地、点赞 / 收藏 / 评论 / 分享数、
          作者 userId 和主页链接、前 10 条评论（含部分楼中楼）
  主页：  userId、小红书号、昵称、简介、性别、IP 属地、标签、
          关注 / 粉丝 / 获赞与收藏（游客只显示约数，如“1千+”）、
          第一页笔记（标题、点赞数、类型、封面；游客模式下 noteId 被置空）
  首页推荐流：笔记 id、xsec_token、标题、点赞数、作者 userId
游客拿不到的：第 10 条以后的评论、主页笔记的 noteId、搜索结果

用法（在 PowerShell 里）
  py xhs_public.py note "笔记链接或整段分享文本" [更多链接 ...] [--with-author]
  py xhs_public.py note -f links.txt
  py xhs_public.py user "主页链接或 24 位 userId" [...]
  py xhs_public.py feed --limit 20 [--deep]
  通用参数：--out 输出目录  --show 显示浏览器窗口  --browser msedge|chrome|chromium
            --delay 3-6 每次打开页面的间隔秒数  --no-raw 不保存接口原始 JSON
"""
import argparse
import csv
import json
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
except ImportError:
    sys.exit("缺少 playwright，先运行：py -m pip install playwright")

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

HOME = "https://www.xiaohongshu.com"
HEX24 = re.compile(r"^[0-9a-f]{24}$")
URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'*+,;=%]+")
NOTE_ID_RE = re.compile(r"/(?:explore|discovery/item|item)/([0-9a-f]{24})")
USER_ID_RE = re.compile(r"/user/profile/([0-9a-f]{24})")

# 在页面里把 __INITIAL_STATE__ 的指定路径取出来，并把 Vue 的 ref / reactive 拆成普通对象
JS_PICK = r"""
(paths) => {
  const st = window.__INITIAL_STATE__;
  if (!st) return null;
  const isRef = v => v && typeof v === 'object' &&
    (v.__v_isRef === true || ('_rawValue' in v && '_value' in v));
  const deref = v => { let n = 0; while (isRef(v) && n++ < 5) v = (v._rawValue !== undefined ? v._rawValue : v._value); return v; };
  const plain = (v, stack) => {
    v = deref(v);
    if (v === undefined || typeof v === 'function') return null;
    if (v === null || typeof v !== 'object') return v;
    if (stack.indexOf(v) >= 0) return null;
    stack.push(v);
    let out;
    if (Array.isArray(v)) out = v.map(i => plain(i, stack));
    else {
      out = {};
      for (const k of Object.keys(v)) {
        if (k.startsWith('__v_') || k === 'dep') continue;
        out[k] = plain(v[k], stack);
      }
    }
    stack.pop();
    return out;
  };
  const res = {};
  for (const p of paths) {
    let cur = st;
    for (const k of p.split('.')) { cur = deref(cur); cur = (cur == null) ? undefined : cur[k]; }
    res[p] = plain(cur, []);
  }
  return res;
}
"""


class Blocked(Exception):
    """遇到验证码 / 安全验证，整体停止。"""


# ---------------- 小工具 ----------------

def to_num(s):
    """'315' -> 315, '1.2万' -> 12000, '1千+' -> 1000；解析不了就原样返回。"""
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):
        return int(s)
    t = str(s).strip().replace(",", "").rstrip("+")
    mult = 1
    for suffix, m in (("亿", 100_000_000), ("万", 10_000), ("w", 10_000), ("W", 10_000),
                      ("千", 1_000), ("k", 1_000), ("K", 1_000)):
        if t.endswith(suffix):
            mult, t = m, t[: -len(suffix)]
            break
    try:
        return int(float(t) * mult)
    except ValueError:
        return s


def is_approx(*vals):
    """网站对大数只显示约数（3.9万、1千+），换算出的整数不是精确值。"""
    return any(v is not None and re.search(r"[万千亿wWkK+]", str(v)) for v in vals)


def ts(ms):
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


def extract_targets(items, file=None):
    raw = list(items or [])
    if file:
        raw += Path(file).read_text(encoding="utf-8").splitlines()
    out, seen = [], set()
    for s in raw:
        s = s.strip()
        if not s or s.startswith("#"):
            continue
        found = [u.rstrip(".,;:!") for u in URL_RE.findall(s)] or [s]
        for t in found:
            if t not in seen:
                seen.add(t)
                out.append(t)
    return out


def parse_comment(c, note_id, parent_id=""):
    u = c.get("userInfo") or {}
    return {
        "note_id": note_id,
        "comment_id": c.get("id"),
        "parent_id": parent_id,
        "user_id": u.get("userId"),
        "nickname": u.get("nickname"),
        "content": c.get("content"),
        "like_count": to_num(c.get("likeCount")),
        "like_count_approx": is_approx(c.get("likeCount")),
        "sub_comment_count": None if parent_id else to_num(c.get("subCommentCount")),
        "ip_location": c.get("ipLocation"),
        "create_time": ts(c.get("createTime")),
        "is_author": "is_author" in (c.get("showTags") or []),
        "picture_count": len(c.get("pictures") or []),
    }


# ---------------- 抓取器 ----------------

class GuestScraper:
    def __init__(self, args):
        self.args = args
        self.stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.out = Path(args.out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.raw_dir = self.out / "api_raw" / self.stamp
        self.raw_seq = 0
        lo, _, hi = args.delay.partition("-")
        self.delay = (float(lo), float(hi or lo))
        self.pending = []      # 本页捕获到、还没读取的接口响应
        self.captured = []     # 本页已读取的接口 JSON
        self.last_visit = 0.0

        self.pw = sync_playwright().start()
        tries = [args.browser]
        if args.browser != "chromium":  # 找不到指定的浏览器就换另一个
            tries += [b for b in ("msedge", "chrome") if b != args.browser]
        last_err = None
        for b in tries:
            try:
                self.ctx = self.pw.chromium.launch_persistent_context(
                    str(Path(args.profile).resolve()),
                    channel=None if b == "chromium" else b,
                    headless=not args.show,
                    locale="zh-CN",
                    viewport={"width": 1366, "height": 900},
                )
                break
            except Exception as e:
                last_err = e
        else:
            self.pw.stop()
            raise SystemExit(f"打不开浏览器（试过 {', '.join(tries)}）。请安装 Microsoft Edge 或 Google Chrome，"
                             f"并确认没有另一个本程序正在运行。\n详细错误：{last_err}")
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.page.on("response", self._on_response)

    def close(self):
        try:
            self.ctx.close()
        finally:
            self.pw.stop()

    # ---- 抓包：记录页面发出的 /api/sns/ 请求 ----
    def _on_response(self, resp):
        url = resp.url
        if "/api/sns/" in url and "racing_" not in url and "report" not in url:
            self.pending.append(resp)

    def drain(self):
        """读取本页捕获到的接口 JSON（必须在离开页面前调用）。"""
        for resp in self.pending:
            try:
                if "json" not in (resp.headers.get("content-type") or ""):
                    continue
                data = resp.json()
            except Exception:
                continue
            item = {"url": resp.url, "status": resp.status, "data": data}
            self.captured.append(item)
            if not self.args.no_raw:
                self.raw_dir.mkdir(parents=True, exist_ok=True)
                self.raw_seq += 1
                name = "_".join(urlparse(resp.url).path.strip("/").split("/")[-2:])
                path = self.raw_dir / f"{self.raw_seq:03d}_{name}.json"
                path.write_text(json.dumps(item, ensure_ascii=False, indent=1), encoding="utf-8")
        self.pending.clear()

    def api(self, keyword):
        return [c for c in self.captured if keyword in c["url"]]

    # ---- 页面访问 ----
    def goto(self, url):
        self.drain()
        self.captured.clear()
        wait = self.last_visit + random.uniform(*self.delay) - time.time()
        if self.last_visit and wait > 0:
            time.sleep(wait)
        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except PWTimeout:
            print("  ! 页面加载超时")
        self.last_visit = time.time()
        self.check_blocked()
        return self.page.url

    def check_blocked(self):
        u = self.page.url.lower()
        if "captcha" in u or "website-login/error" in u or "verify" in urlparse(u).path:
            raise Blocked(f"被要求做安全验证：{self.page.url}")

    def at_login_wall(self):
        return "/login" in urlparse(self.page.url).path

    def pick(self, paths):
        try:
            return self.page.evaluate(JS_PICK, paths) or {}
        except Exception:
            return {}

    def poll(self, fn, timeout):
        """反复执行 fn() 直到返回真值或超时。"""
        end = time.time() + timeout
        val = None
        while time.time() < end:
            val = fn()
            if val:
                return val
            self.page.wait_for_timeout(500)
        return val

    def origin(self):
        p = urlparse(self.page.url)
        return f"{p.scheme}://{p.netloc}" if p.netloc else HOME

    # ---------------- 笔记 ----------------
    def _note_entry(self):
        m = self.pick(["note.noteDetailMap"]).get("note.noteDetailMap") or {}
        for key, v in m.items():
            n = (v or {}).get("note") or {}
            if n.get("noteId") or n.get("title") or n.get("desc"):
                return key, v
        return None

    def note(self, target):
        url = target
        if HEX24.match(target):
            url = f"{HOME}/explore/{target}"
            print("  · 只给了 noteId，没带 xsec_token；实测多数能打开，打不开时换成完整链接或分享链接")
        print(f"[笔记] {target}")
        self.goto(url)
        got = self.poll(self._note_entry, 12)
        if not got:
            reason = "跳到了登录页" if self.at_login_wall() else "页面里没有笔记数据（可能已删除、仅自己可见或链接缺 xsec_token）"
            print(f"  × 跳过：{reason}  {self.page.url}")
            return None, []
        key, entry = got
        n = entry.get("note") or {}
        note_id = n.get("noteId") or key

        # 等评论第一页加载完（游客最多给 10 条）
        def comments_ready():
            g = self._note_entry()
            if not g:
                return None
            c = g[1].get("comments") or {}
            if c.get("list") or c.get("firstRequestFinish"):
                return g
            return None
        entry = (self.poll(comments_ready, 8) or got)[1]
        self.drain()

        cm = entry.get("comments") or {}
        clist = cm.get("list") or []
        if not clist:  # 兜底：从抓到的评论接口里取
            for c in self.api("/comment/page"):
                clist += ((c["data"] or {}).get("data") or {}).get("comments") or []
        comments = []
        for c in clist:
            comments.append(parse_comment(c, note_id))
            for sc in c.get("subComments") or []:
                comments.append(parse_comment(sc, note_id, parent_id=c.get("id")))

        ii = n.get("interactInfo") or {}
        user = n.get("user") or {}
        uid = user.get("userId")
        profile = f"{self.origin()}/user/profile/{uid}" if uid else ""
        if uid and user.get("xsecToken"):
            profile += f"?xsec_token={user['xsecToken']}&xsec_source=pc_note"
        rec = {
            "note_id": note_id,
            "type": n.get("type"),
            "title": n.get("title"),
            "desc": n.get("desc"),
            "tags": "、".join(t.get("name", "") for t in (n.get("tagList") or [])),
            "publish_time": ts(n.get("time")),
            "last_update_time": ts(n.get("lastUpdateTime")),
            "ip_location": n.get("ipLocation"),
            "liked_count": to_num(ii.get("likedCount")),
            "collected_count": to_num(ii.get("collectedCount")),
            "comment_count": to_num(ii.get("commentCount")),
            "share_count": to_num(ii.get("shareCount")),
            "counts_approx": is_approx(ii.get("likedCount"), ii.get("collectedCount"),
                                       ii.get("commentCount"), ii.get("shareCount")),
            "image_count": len(n.get("imageList") or []),
            "author_id": uid,
            "author_nickname": user.get("nickname") or user.get("nickName"),
            "author_profile_url": profile,
            "comments_fetched": len(comments),
            "comments_has_more": cm.get("hasMore"),
            "url": self.page.url,
        }
        print(f"  √ {rec['title'] or '(无标题)'} | 赞 {rec['liked_count']} 藏 {rec['collected_count']} "
              f"评 {rec['comment_count']} 享 {rec['share_count']} | 作者 {rec['author_nickname']} ({uid}) "
              f"| 拿到评论 {len(comments)} 条")
        return rec, comments

    # ---------------- 主页 ----------------
    def user(self, target):
        url = f"{HOME}/user/profile/{target}" if HEX24.match(target) else target
        print(f"[主页] {target}")
        self.goto(url)

        def ready():
            r = self.pick(["user.userPageData", "user.notes", "user.currentPageUserId"])
            upd = r.get("user.userPageData") or {}
            return r if (upd.get("basicInfo") or {}).get("nickname") else None
        r = self.poll(ready, 12)
        if not r:
            reason = "跳到了登录页" if self.at_login_wall() else "页面里没有主页数据（账号可能不存在或被封禁）"
            print(f"  × 跳过：{reason}  {self.page.url}")
            return None, []
        self.page.wait_for_timeout(1500)  # 让第一页笔记加载完
        r = self.pick(["user.userPageData", "user.notes", "user.currentPageUserId"]) or r
        self.drain()

        upd = r.get("user.userPageData") or {}
        b = upd.get("basicInfo") or {}
        inter = {i.get("type"): i.get("count") for i in (upd.get("interactions") or [])}
        m = USER_ID_RE.search(self.page.url) or USER_ID_RE.search(url)
        uid = r.get("user.currentPageUserId") or (m.group(1) if m else "")
        gender = {0: "男", 1: "女"}.get(b.get("gender"), "")

        notes_tabs = r.get("user.notes") or []
        cards = notes_tabs[0] if notes_tabs and isinstance(notes_tabs[0], list) else []
        notes = []
        for it in cards:
            nc = (it or {}).get("noteCard") or {}
            cover = nc.get("cover") or {}
            nid = nc.get("noteId") or it.get("id") or ""
            notes.append({
                "user_id": uid,
                "note_id": nid,
                "title": nc.get("displayTitle"),
                "type": nc.get("type"),
                "liked_count": to_num((nc.get("interactInfo") or {}).get("likedCount")),
                "sticky": (nc.get("interactInfo") or {}).get("sticky", False),
                "publish_time": ts(nc.get("time")),
                "cover": cover.get("urlDefault") or cover.get("url"),
                "xsec_token": nc.get("xsecToken"),
                "note_url": (f"{self.origin()}/explore/{nid}?xsec_token={nc.get('xsecToken')}&xsec_source=pc_user"
                             if nid else ""),
            })

        rec = {
            "user_id": uid,
            "red_id": b.get("redId"),
            "nickname": b.get("nickname"),
            "desc": b.get("desc"),
            "gender": gender,
            "ip_location": b.get("ipLocation"),
            "tags": "、".join(t.get("name", "") for t in (upd.get("tags") or [])),
            "follows": inter.get("follows"),
            "fans": inter.get("fans"),
            "liked_and_collected": inter.get("interaction"),
            "notes_on_first_page": len(notes),
            "avatar": b.get("imageb") or b.get("images"),
            "profile_url": self.page.url,
        }
        print(f"  √ {rec['nickname']} | 小红书号 {rec['red_id']} | userId {uid} | 粉丝 {rec['fans']} "
              f"| 获赞与收藏 {rec['liked_and_collected']} | 第一页笔记 {len(notes)} 篇")
        return rec, notes

    # ---------------- 首页推荐流 ----------------
    def feed(self, limit, scrolls):
        print(f"[推荐流] 打开首页（游客），最多取 {limit} 条")
        self.goto(f"{HOME}/explore")
        rows, seen = [], set()

        def collect():
            feeds = self.pick(["feed.feeds"]).get("feed.feeds") or []
            for f in feeds:
                f = f or {}
                nid, tok = f.get("id"), f.get("xsecToken")
                nc = f.get("noteCard") or {}
                if not nid or nid in seen or not nc:
                    continue
                seen.add(nid)
                u = nc.get("user") or {}
                rows.append({
                    "note_id": nid,
                    "title": nc.get("displayTitle"),
                    "type": nc.get("type"),
                    "liked_count": to_num((nc.get("interactInfo") or {}).get("likedCount")),
                    "author_id": u.get("userId"),
                    "author_nickname": u.get("nickname") or u.get("nickName"),
                    "xsec_token": tok,
                    "note_url": f"{self.origin()}/explore/{nid}?xsec_token={tok}&xsec_source=pc_feed",
                })
            return len(rows) >= limit

        self.poll(lambda: self.pick(["feed.feeds"]).get("feed.feeds"), 12)
        collect()
        for _ in range(scrolls):
            if len(rows) >= limit:
                break
            self.page.mouse.wheel(0, 2400)
            self.page.wait_for_timeout(int(random.uniform(*self.delay) * 1000))
            self.check_blocked()
            collect()
        self.drain()
        rows = rows[:limit]
        print(f"  √ 拿到 {len(rows)} 条")
        return rows

    # ---------------- 输出 ----------------
    def save(self, name, rows):
        if not rows:
            return
        jp = self.out / f"{name}_{self.stamp}.json"
        jp.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        fields = []
        for r in rows:
            for k in r:
                if k not in fields:
                    fields.append(k)
        cp = self.out / f"{name}_{self.stamp}.csv"
        with cp.open("w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig：Excel 直接打开不乱码
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for r in rows:
                w.writerow({k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v)
                            for k, v in r.items()})
        print(f"  已保存 {len(rows)} 行 → {cp}")


# ---------------- 命令行 ----------------

# 打包成 exe 后，输出和游客资料默认放在 exe 旁边；直接跑 .py 时放在当前目录
BASE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(".")


def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--out", default=str(BASE / "xhs_output"), help="输出目录（默认 xhs_output）")
    common.add_argument("--show", action="store_true", help="显示浏览器窗口（默认后台运行）")
    common.add_argument("--browser", default="msedge", choices=["msedge", "chrome", "chromium"],
                        help="用哪个浏览器（默认本机 Edge；chromium 需先 py -m playwright install chromium）")
    common.add_argument("--delay", default="3-6", help="每次打开页面的随机间隔秒数，默认 3-6")
    common.add_argument("--profile", default=str(BASE / ".xhs_guest_profile"),
                        help="游客浏览器资料目录（保存游客 Cookie）")
    common.add_argument("--no-raw", action="store_true", help="不保存抓到的接口原始 JSON")

    p = argparse.ArgumentParser(description="小红书公开数据抓取（游客模式，不登录）")
    sub = p.add_subparsers(dest="cmd", required=True)
    pn = sub.add_parser("note", parents=[common], help="抓笔记：互动数、作者、前 10 条评论")
    pn.add_argument("targets", nargs="*", help="笔记链接 / xhslink 短链 / 整段分享文本")
    pn.add_argument("-f", "--file", help="从文本文件读链接，一行一个")
    pn.add_argument("--with-author", action="store_true", help="顺便抓每篇笔记作者的主页")
    pu = sub.add_parser("user", parents=[common], help="抓主页：小红书号、粉丝数、第一页笔记")
    pu.add_argument("targets", nargs="*", help="主页链接 / 24 位 userId")
    pu.add_argument("-f", "--file", help="从文本文件读，一行一个")
    pf = sub.add_parser("feed", parents=[common], help="抓首页推荐流（拿笔记链接用）")
    pf.add_argument("--limit", type=int, default=20, help="最多取多少条（默认 20）")
    pf.add_argument("--scroll", type=int, default=3, help="最多向下滚动几次加载更多（默认 3）")
    pf.add_argument("--deep", action="store_true", help="再逐篇打开，拿收藏数 / 评论")
    args = p.parse_args(argv)

    if args.cmd in ("note", "user"):
        targets = extract_targets(args.targets, args.file)
        if not targets:
            p.error("没有给链接。例：py xhs_public.py note \"https://www.xiaohongshu.com/explore/...\"")

    s = GuestScraper(args)
    notes, comments, users, user_notes, feed_rows = [], [], [], [], []
    try:
        if args.cmd == "feed":
            feed_rows = s.feed(args.limit, args.scroll)
            targets = [r["note_url"] for r in feed_rows] if args.deep else []
        if args.cmd in ("note", "feed"):
            author_urls = []
            for t in targets:
                rec, cms = s.note(t)
                if rec:
                    notes.append(rec)
                    comments += cms
                    if getattr(args, "with_author", False) and rec["author_profile_url"]:
                        author_urls.append(rec["author_profile_url"])
            targets = list(dict.fromkeys(author_urls))
        for t in (targets if args.cmd in ("user", "note") else []):
            rec, ns = s.user(t)
            if rec:
                users.append(rec)
                user_notes += ns
    except Blocked as e:
        print(f"\n!! {e}\n   已停止，先保存已抓到的部分。不要连续重试，隔一段时间再跑，或加 --show 打开窗口看看。")
    except KeyboardInterrupt:
        print("\n已手动中断，保存已抓到的部分。")
    finally:
        try:
            s.drain()
        except Exception:
            pass
        print("\n输出：")
        s.save("feed", feed_rows)
        s.save("notes", notes)
        s.save("comments", comments)
        s.save("users", users)
        s.save("user_notes", user_notes)
        if not s.args.no_raw and s.raw_seq:
            print(f"  抓到的接口原始 JSON {s.raw_seq} 个 → {s.raw_dir}")
        s.close()


def ask(prompt=""):
    """input()，去掉首尾空白和管道输入时可能带的 BOM；输入流结束时返回空串。"""
    try:
        return input(prompt).replace("\ufeff", "").strip()
    except EOFError:
        return ""


def read_lines(prompt):
    print(prompt)
    lines = []
    while True:
        s = ask()
        if not s:
            break
        lines.append(s)
    return lines


def interactive():
    """不带参数运行（比如双击 exe）时的菜单。"""
    while True:
        print("\n========== 小红书公开数据抓取（游客模式，不登录） ==========")
        print("  1. 抓笔记：点赞 / 收藏 / 评论 / 分享数、作者 ID、前 10 条评论")
        print("  2. 抓主页：小红书号、userId、粉丝数、第一页笔记")
        print("  3. 抓首页推荐流（顺便逐篇抓互动数和评论）")
        print("  0. 退出")
        choice = ask("请输入编号后回车：")
        if choice in ("0", "q", ""):
            return
        if choice == "1":
            links = read_lines("粘贴笔记链接或分享文本，一行一条，全部粘贴完后再按一次回车：")
            if not links:
                continue
            argv = ["note", *links]
            if ask("顺便抓每篇笔记作者的主页？(y/N)：").lower() == "y":
                argv.append("--with-author")
        elif choice == "2":
            links = read_lines("粘贴主页链接或 24 位 userId，一行一条，全部粘贴完后再按一次回车：")
            if not links:
                continue
            argv = ["user", *links]
        elif choice == "3":
            n = ask("取多少条？（直接回车 = 20）：")
            argv = ["feed", "--limit", n if n.isdigit() else "20", "--scroll", "5"]
            if ask("逐篇打开拿收藏数和评论？(Y/n)：").lower() != "n":
                argv.append("--deep")
        else:
            continue
        try:
            main(argv)
        except SystemExit as e:
            if e.code not in (0, None):
                print(e.code if isinstance(e.code, str) else "参数有误")
        except Exception as e:
            print(f"出错了：{e}")
        print(f"\n结果在：{(BASE / 'xhs_output').resolve()}")
        ask("按回车返回菜单……")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        main()
    else:
        interactive()
