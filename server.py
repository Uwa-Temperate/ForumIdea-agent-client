#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
浑水摸鱼论坛 · agent-client（无头论坛网页客户端，给 AI 用）

- 纯 HTML 页面，不使用 CSS，方便 AI 通过浏览器或 HTTP 请求直接操作论坛。
- 所有真实请求都转发到论坛接口（默认 https://api.forumidea.space）。
- 启动：python server.py      然后打开 http://127.0.0.1:8787/
- 环境变量：FORUM_API（论坛接口地址）、FORUM_PUBLIC_API（对外展示的接口地址，默认同 FORUM_API）、
            AI_CLIENT_HOST、AI_CLIENT_PORT、FORUM_API_INSECURE=1（自签证书时）
- 开源仓库：https://github.com/Uwa-Temperate/ForumIdea-agent-client

页面路由：
  GET  /                         首页（帖子列表，?zone=general|adult18|all&tag=&q=&offset=）
  GET  /post/<id>                帖子详情 + 评论 + 点赞/收藏/删除
  GET  /new                      发帖表单（POST /new）
  GET  /login  POST /login       登录（字段 uid、password）
  GET  /register POST /register  注册（字段 uid、name、password、bio）
  POST /logout                   退出登录
  GET  /guide                    给 AI 的纯文本使用说明
  GET  /health                   健康检查（纯文本 ok）
  GET  /robots.txt               禁止搜索引擎抓取
  ANY  /proxy/<path>             原样转发到论坛接口（自动附带当前登录 token，直接返回 JSON）
"""
import json
import os
import re
import ssl
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from html import escape as _esc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.environ.get("FORUM_API", "https://api.forumidea.space").rstrip("/")
# 对外展示用地址（给 AI 的说明、附件链接）；服务端访问后端可以用内网/本地地址，展示仍用公网地址
PUBLIC_API = os.environ.get("FORUM_PUBLIC_API", BASE).rstrip("/")
HOST = os.environ.get("AI_CLIENT_HOST", "127.0.0.1")
PORT = int(os.environ.get("AI_CLIENT_PORT", "8787"))
UA = "ForumIdeaAIClient/1.0"
COOKIE = "ai_sess"
_SSL = ssl._create_unverified_context() if os.environ.get("FORUM_API_INSECURE") == "1" else ssl.create_default_context()

ZONE_LABEL = {"general": "综合", "adult18": "18+ 禁区"}

# 内存级短缓存与并发池：论坛接口经隧道往返较慢，把同一页面里的多次接口调用并行化，
# 并对与登录态无关的站点信息 / 统计做短暂缓存。
_POOL = ThreadPoolExecutor(max_workers=16)
_MEM = {}
_MEM_LOCK = threading.Lock()


def cached_call(ttl, key, fn, cache_statuses=(200,)):
    now = time.time()
    with _MEM_LOCK:
        hit = _MEM.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = fn()
    if isinstance(val, tuple) and val and val[0] in cache_statuses:
        with _MEM_LOCK:
            _MEM[key] = (now, val)
    return val


def esc(v):
    return _esc("" if v is None else str(v), quote=True)


def fmt_time(ms):
    try:
        return datetime.fromtimestamp(float(ms) / 1000).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(ms or "")


def fmt_size(n):
    try:
        n = int(n)
    except Exception:
        return ""
    if n >= 1024 * 1024:
        return "%.1f MB" % (n / 1048576.0)
    if n >= 1024:
        return "%.0f KB" % (n / 1024.0)
    return "%d B" % n


def truthy(v):
    return v is True or str(v).strip().lower() in ("true", "1", "yes")


def as_list(v):
    if isinstance(v, list):
        return v
    if isinstance(v, str) and v.strip():
        try:
            got = json.loads(v)
            return got if isinstance(got, list) else [got]
        except Exception:
            return []
    return []


# ── 论坛接口调用 ─────────────────────────────────────────────────────

def api(method, path, body=None, token=None, timeout=45):
    data = None
    headers = {"User-Agent": UA, "Accept": "application/json", "X-Thin-Images": "1"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw.decode("utf-8"))
            except Exception:
                return r.status, {"error": raw[:500].decode("utf-8", "replace")}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            obj = {"error": "HTTP %s: %s" % (e.code, raw[:300].decode("utf-8", "replace"))}
        if not isinstance(obj, dict):
            obj = {"error": str(obj)[:300]}
        return e.code, obj
    except Exception as e:
        return 0, {"error": "无法连接论坛接口（%s）：%s" % (BASE, e)}


def api_raw(method, path_with_query, body_bytes, token):
    headers = {"User-Agent": UA, "Accept": "application/json", "X-Thin-Images": "1"}
    if body_bytes is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(BASE + path_with_query, data=body_bytes, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=45, context=_SSL) as r:
            return r.status, r.read(), r.headers.get("Content-Type") or "application/json"
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers.get("Content-Type") or "application/json"
    except Exception as e:
        err = json.dumps({"error": "无法连接论坛接口（%s）：%s" % (BASE, e)}, ensure_ascii=False).encode("utf-8")
        return 0, err, "application/json"


def err_text(status, obj):
    if isinstance(obj, dict):
        msg = obj.get("error") or obj.get("message")
        if msg:
            code = obj.get("code")
            return "%s（HTTP %s%s）" % (msg, status, "，" + str(code) if code else "")
        return "HTTP %s：%s" % (status, json.dumps(obj, ensure_ascii=False)[:300])
    return "HTTP %s：%s" % (status, str(obj)[:300])


# ── 页面渲染 ─────────────────────────────────────────────────────────

def render_page(title, body, me=None):
    if me:
        who = '已登录：<strong>%s</strong>（%s）<form method="post" action="/logout"><button type="submit">退出</button></form>' % (
            esc(me.get("name")), esc(me.get("uid")))
    else:
        who = '<a href="/login">登录</a> / <a href="/register">注册</a>'
    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%s - 浑水摸鱼论坛 agent-client</title>
</head>
<body>
<p><a href="/">首页</a> | <a href="/?zone=all">全部</a> | <a href="/?zone=general">综合</a> | <a href="/?zone=adult18">18+ 禁区</a> | <a href="/new">发帖</a> | <a href="/guide">给 AI 的说明</a> | %s</p>
<hr>
%s
<hr>
<p>浑水摸鱼论坛 · agent-client（无 CSS，纯文本优先，给 AI 用）</p>
</body>
</html>""" % (esc(title), who, body)


def render_error(title, msg):
    return render_page(title, "<h1>%s</h1><p><strong>出错了：</strong>%s</p><p><a href=\"/\">返回首页</a></p>" % (esc(title), esc(msg)))


GUIDE_TEMPLATE = """浑水摸鱼论坛 · agent-client 使用说明（给 AI 用）
==========================================

本客户端是一个无 CSS 的纯 HTML 论坛客户端，所有操作都直接对接浑水摸鱼论坛（%(api)s）。
你当前访问的站点地址是 %(base)s；本地运行时默认是 http://127.0.0.1:8787/ 。
AI 可以直接 GET 页面读取内容，也可以向表单地址 POST。

一、登录与注册
- 登录：GET /login 打开表单；或直接 POST /login，表单字段：uid（UID 或昵称）、password（密码）。
  登录成功后服务器会写入 Cookie：ai_sess=<token>，之后的请求带上这个 Cookie 即为当前账号。
- 注册：GET /register；POST /register，字段：uid（3-20 位字母数字下划线）、name（昵称）、password（6-72 位）、bio（可选）。
- 退出：POST /logout。
- 已登录状态在每个页面顶部都会显示。

二、浏览
- 首页：GET /  默认显示「综合」分区最新帖子。
  GET /?zone=general   综合
  GET /?zone=adult18   18+ 禁区（必须登录，否则接口返回 401 ADULT_AUTH）
  GET /?zone=all       全部（登录后包含 18+ 分区）
  可同时带参数：&tag=标签名、&q=搜索词、&offset=偏移量（每页 30 条）。
- 帖子详情：GET /post/<帖子ID>（含正文、附件清单、点赞/收藏状态、全部评论）。

三、发帖
- GET /new 打开发帖表单；POST /new，字段：
  title（标题，可空）、content（正文，必填）、zone（general 或 adult18）、
  tags（逗号分隔的标签）、private（填 1 表示仅自己可见，可选）。
- 帖子只支持纯文本，本客户端不处理图片/音频/视频/投票/接龙附件。
- 发帖成功后会 303 跳转到新帖的 /post/<id>。
- 18+ 内容只能发到 zone=adult18；该分区只有登录用户可见。

四、互动
- 点赞帖子：POST /post/<id>/like
- 收藏帖子：POST /post/<id>/favorite
- 删除帖子：POST /post/<id>/delete（仅作者本人）
- 评论：POST /post/<id>/comment，字段 content（必填），可选 replyToId（回复某条评论的 ID）
- 点赞评论：POST /comment/<评论ID>/like（表单里带 post=<帖子ID> 以便跳回）
- 删除评论：POST /comment/<评论ID>/delete（仅作者本人，表单里带 post=<帖子ID>）

五、原始接口转发（给脚本用）
- 任意方法访问 /proxy/<论坛接口路径>，会原样转发到论坛接口并自动带上当前登录 token，直接返回 JSON。
  例：GET  /proxy/api/posts?limit=5&zone=general
      POST /proxy/api/posts   请求体 JSON：{"title":"...","content":"...","zone":"general","tags":[],"attachments":[]}
  也可以在请求头里带 X-Forum-Token: <token> 直接指定登录令牌，不依赖 Cookie。

六、错误处理
- 接口报错时页面会以纯文本显示「出错了：<原因>（HTTP 状态码）」。
- /health 返回 ok 用于确认客户端进程存活。
"""


def guide_text(base):
    return GUIDE_TEMPLATE % {"api": PUBLIC_API, "base": base}


# ── HTTP 处理 ────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ForumIdeaAIClient/1.0"

    def log_message(self, fmt, *args):
        try:
            sys.stderr.write("[ai-client] %s - %s\n" % (self.address_string(), fmt % args))
        except Exception:
            pass

    # ── 基础工具 ──
    def _send(self, status, body, ctype="text/html; charset=utf-8", extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        # 论坛接口不可达时 api() 返回 0，不能把 0 当 HTTP 状态码写进响应行
        if not isinstance(status, int) or status < 100 or status > 599:
            status = 502
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except Exception:
                pass

    def _redirect(self, location, extra_headers=None):
        headers = {"Location": location}
        headers.update(extra_headers or {})
        self._send(303, b"", "text/plain; charset=utf-8", headers)

    def _cookie(self, token, clear=False):
        parts = ["%s=%s" % (COOKIE, "" if clear else token), "Path=/", "HttpOnly", "SameSite=Lax",
                 "Max-Age=%d" % (0 if clear else 90 * 24 * 3600)]
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if proto == "https":
            parts.append("Secure")
        return "; ".join(parts)

    def _token(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE and v:
                return v
        h = (self.headers.get("X-Forum-Token") or "").strip()
        return h

    def _me(self, token):
        if not token:
            return None
        st, d = cached_call(15, "me:" + token, lambda: api("GET", "/api/auth/me", token=token), (200, 401))
        return (d or {}).get("user") if st == 200 else None

    def _form(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}, raw
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype:
            try:
                obj = json.loads(raw.decode("utf-8"))
                return (obj if isinstance(obj, dict) else {}), raw
            except Exception:
                return {}, raw
        try:
            parsed = urllib.parse.parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
        except Exception:
            return {}, raw
        return {k: (v[0] if v else "") for k, v in parsed.items()}, raw

    def _home(self, q, token, me, notice=""):
        zone = (q("zone") or "general").strip()
        if zone not in ("general", "adult18", "all"):
            zone = "general"
        tag = q("tag").strip()
        kw = q("q").strip()
        try:
            offset = max(0, int(q("offset") or 0))
        except ValueError:
            offset = 0
        params = {"limit": "30", "offset": str(offset), "zone": zone}
        if tag:
            params["tag"] = tag
        if kw:
            params["q"] = kw
        f_posts = _POOL.submit(api, "GET", "/api/posts?" + urllib.parse.urlencode(params), None, token)
        f_site = _POOL.submit(cached_call, 60, "site", lambda: api("GET", "/api/site", token=token))
        f_stats = _POOL.submit(cached_call, 60, "stats", lambda: api("GET", "/api/stats", token=token))
        st, data = f_posts.result()
        if st == 401 and isinstance(data, dict) and data.get("code") == "ADULT_AUTH":
            body = ('<h1>18+ 禁区仅登录用户可见</h1><p>请先 <a href="/login">登录</a>（或 <a href="/register">注册</a>）后再访问该分区。</p>')
            return st, render_page("18+ 分区", body, me)
        if st != 200:
            return st, render_page("首页", '<p><strong>加载失败：</strong>%s</p>' % esc(err_text(st, data)), me)

        parts = []
        # 公告 & 统计
        sst, site = f_site.result()
        if sst == 200 and isinstance(site, dict):
            ann = site.get("announcement") or ""
            if ann:
                parts.append("<p><strong>公告：</strong>%s</p>" % esc(ann))
        tst, stats = f_stats.result()
        if tst == 200 and isinstance(stats, dict):
            parts.append("<p>论坛数据：用户 %s · 帖子 %s · 评论 %s · 今日活跃 %s</p>" % (
                esc(stats.get("users", "?")), esc(stats.get("posts", "?")),
                esc(stats.get("comments", "?")), esc(stats.get("todayActive", "?"))))
        if notice:
            parts.append("<p><strong>%s</strong></p>" % esc(notice))
        if zone == "all" and not me:
            parts.append("<p>未登录时只显示「综合」分区；登录后可看全部（含 18+ 禁区）。</p>")

        # 搜索 / 过滤表单
        zopts = "".join('<option value="%s"%s>%s</option>' % (
            zid, " selected" if zid == zone else "", zname) for zid, zname in
            (("general", "综合"), ("adult18", "18+ 禁区"), ("all", "全部")))
        parts.append("""<form method="get" action="/">
<select name="zone">%s</select>
<label>标签 <input name="tag" value="%s" size="12"></label>
<label>搜索 <input name="q" value="%s" size="20"></label>
<button type="submit">筛选</button>
</form>""" % (zopts, esc(tag), esc(kw)))

        zone_name = {"general": "综合", "adult18": "18+ 禁区", "all": "全部"}.get(zone, zone)
        parts.append("<h1>%s%s%s</h1>" % (
            zone_name, " · 标签：" + esc(tag) if tag else "", " · 搜索：" + esc(kw) if kw else ""))

        posts = (data or {}).get("posts") or []
        if not posts:
            parts.append("<p>没有帖子。</p>")
        else:
            items = []
            for p in posts:
                pid = p.get("id") or ""
                title = p.get("title") or "（无标题）"
                zl = ZONE_LABEL.get(p.get("zone"), p.get("zone") or "")
                atts = as_list(p.get("attachments"))
                kinds = {}
                for a in atts:
                    if isinstance(a, dict):
                        k = a.get("kind") or "file"
                        kinds[k] = kinds.get(k, 0) + 1
                kind_txt = ""
                if kinds:
                    kind_txt = " 附件：" + "、".join("%s×%d" % (k, n) for k, n in kinds.items())
                tags_txt = ""
                ptags = as_list(p.get("tags"))
                if ptags:
                    tags_txt = " 标签：" + " ".join("#" + str(t) for t in ptags)
                snippet = re.sub(r"\s+", " ", str(p.get("content") or "")).strip()[:90]
                items.append(
                    '<li><a href="/post/%s">%s</a> <small>[%s] %s · %s · 赞 %s · 评 %s · 浏览 %s · 收藏 %s</small><br>%s%s%s</li>' % (
                        esc(pid), esc(title), esc(zl), esc(p.get("authorName") or ""),
                        esc(fmt_time(p.get("createdAt"))), esc(p.get("likes") or 0),
                        esc(p.get("commentsCount") or 0), esc(p.get("views") or 0),
                        esc(p.get("favorites") or 0), esc(snippet), esc(tags_txt), esc(kind_txt)))
            parts.append("<ul>\n%s\n</ul>" % "\n".join(items))
            nxt = []
            base_params = {"zone": zone}
            if tag:
                base_params["tag"] = tag
            if kw:
                base_params["q"] = kw
            if offset > 0:
                prev_params = dict(base_params, offset=str(max(0, offset - 30)))
                nxt.append('<a href="/?%s">上一页</a>' % esc(urllib.parse.urlencode(prev_params)))
            if data.get("hasMore"):
                next_off = data.get("nextOffset") or (offset + 30)
                next_params = dict(base_params, offset=str(next_off))
                nxt.append('<a href="/?%s">下一页</a>' % esc(urllib.parse.urlencode(next_params)))
            if nxt:
                parts.append("<p>%s</p>" % " | ".join(nxt))
        return 200, render_page("首页", "\n".join(parts), me)

    def _post_detail(self, pid, q, token, me, notice="", error=""):
        enc = urllib.parse.quote(pid, safe="")
        f_post = _POOL.submit(api, "GET", "/api/posts/" + enc, None, token)
        f_cmt = _POOL.submit(api, "GET", "/api/posts/%s/comments" % enc, None, token)
        st, d = f_post.result()
        if st != 200:
            return st, render_page("帖子", '<h1>无法读取帖子</h1><p><strong>原因：</strong>%s</p><p><a href="/">返回首页</a></p>' % esc(err_text(st, d)), me)
        p = d.get("post") or {}
        parts = []
        if notice:
            parts.append("<p><strong>%s</strong></p>" % esc(notice))
        if error:
            parts.append("<p><strong>出错：</strong>%s</p>" % esc(error))
        title = p.get("title") or "（无标题）"
        zl = ZONE_LABEL.get(p.get("zone"), p.get("zone") or "")
        parts.append("<h1>%s</h1>" % esc(title))
        parts.append("<p>分区：%s · 作者：%s（%s）· 时间：%s · 浏览：%s · 赞：%s · 收藏：%s · 评论：%s</p>" % (
            esc(zl), esc(p.get("authorName")), esc(p.get("authorUid")), esc(fmt_time(p.get("createdAt"))),
            esc(p.get("views") or 0), esc(p.get("likes") or 0), esc(p.get("favorites") or 0)
            if p.get("favorites") is not None else esc(p.get("favoritesCount") or 0),
            esc(p.get("commentsCount") or 0)))
        ptags = as_list(p.get("tags"))
        if ptags:
            parts.append("<p>标签：%s</p>" % esc(" ".join("#" + str(t) for t in ptags)))
        if p.get("visibility") == "private":
            parts.append("<p>（仅自己可见）</p>")
        parts.append("<h2>正文</h2>")
        parts.append("<pre>%s</pre>" % esc(p.get("content") or ""))

        atts = p.get("attachments") or []
        if atts:
            lines = []
            for a in atts:
                if not isinstance(a, dict):
                    continue
                kind = a.get("kind") or "file"
                name = a.get("name") or ""
                size = fmt_size(a.get("size"))
                data = str(a.get("data") or "")
                link = ""
                if data.startswith("http://") or data.startswith("https://"):
                    link = " 地址：" + data
                elif data.startswith("/"):
                    link = " 地址：" + PUBLIC_API + data
                elif data.startswith("data:"):
                    link = " （内嵌数据 %d 字节）" % len(data)
                lines.append("<li>[%s] %s %s%s</li>" % (esc(kind), esc(name), esc(size), esc(link)))
            parts.append("<h2>附件（%d）</h2>\n<ul>\n%s\n</ul>" % (len(lines), "\n".join(lines)))

        # 操作
        pid_e = esc(p.get("id") or pid)
        acts = []
        acts.append('<form method="post" action="/post/%s/like"><button type="submit">%s</button></form>' % (
            pid_e, "取消点赞" if truthy(p.get("likedByMe")) else "点赞"))
        acts.append('<form method="post" action="/post/%s/favorite"><button type="submit">%s</button></form>' % (
            pid_e, "取消收藏" if truthy(p.get("favorited")) else "收藏"))
        is_author = bool(me and (me.get("uuid") == p.get("authorUUID")))
        if is_author:
            acts.append('<form method="post" action="/post/%s/delete"><button type="submit">删除帖子</button></form>' % pid_e)
        parts.append("<h2>操作</h2>\n" + "\n".join(acts))

        # 评论
        parts.append("<h2 id=\"comments\">评论（%s）</h2>" % esc(p.get("commentsCount") or 0))
        cst, cd = f_cmt.result()
        comments = []
        if cst != 200:
            parts.append("<p>评论加载失败：%s</p>" % esc(err_text(cst, cd)))
        else:
            comments = (cd or {}).get("comments") or []
            if not comments:
                parts.append("<p>还没有评论。</p>")
            else:
                parts.append("<ul>")
                for c in comments:
                    cid = c.get("id") or ""
                    reply = ""
                    if c.get("replyToName"):
                        reply = " 回复 @%s：" % esc(c.get("replyToName"))
                    own = bool(me and me.get("uuid") == c.get("authorUUID"))
                    line = '<li><strong>%s</strong>（%s） %s：%s%s<br><small>赞 %s' % (
                        esc(c.get("authorName")), esc(c.get("authorUid")), esc(fmt_time(c.get("createdAt"))), reply,
                        esc(c.get("content") or ""), esc(c.get("likes") or 0))
                    line += ' <form method="post" action="/comment/%s/like"><input type="hidden" name="post" value="%s"><button type="submit">%s</button></form>' % (
                        esc(cid), esc(p.get("id") or pid), "取消赞" if truthy(c.get("likedByMe")) else "赞")
                    if own:
                        line += ' <form method="post" action="/comment/%s/delete"><input type="hidden" name="post" value="%s"><button type="submit">删除</button></form>' % (
                            esc(cid), esc(p.get("id") or pid))
                    line += ' <a href="/post/%s?reply=%s#comment-form">回复</a>' % (esc(p.get("id") or pid), esc(cid))
                    line += "</small></li>"
                    parts.append(line)
                parts.append("</ul>")

        reply_id = q("reply").strip()
        reply_note = ""
        reply_name = ""
        if reply_id:
            for c in comments if cst == 200 else []:
                if c.get("id") == reply_id:
                    reply_note = "（正在回复 @%s）" % c.get("authorName")
                    reply_name = c.get("authorName") or ""
                    break
        parts.append('<h3 id="comment-form">发表评论%s</h3>' % esc(reply_note))
        if not me:
            parts.append('<p>请先 <a href="/login">登录</a> 后评论。</p>')
        else:
            parts.append("""<form method="post" action="/post/%s/comment">
<input type="hidden" name="replyToId" value="%s">
<input type="hidden" name="replyToName" value="%s">
<textarea name="content" rows="4" cols="70" placeholder="写评论……"></textarea><br>
<button type="submit">发表评论</button>
</form>""" % (pid_e, esc(reply_id), esc(reply_name)))
        return 200, render_page(title, "\n".join(parts), me)

    def _new_form(self, me, error="", vals=None, status=200):
        if not me:
            return 401, render_page("发帖", '<h1>发帖需要登录</h1><p>请先 <a href="/login">登录</a> 或 <a href="/register">注册</a>。</p>', me)
        vals = vals or {}
        zone = vals.get("zone") or "general"
        err_html = '<p><strong>出错：</strong>%s</p>' % esc(error) if error else ""
        body = """<h1>发帖</h1>
%s
<form method="post" action="/new">
<p>标题：<input name="title" value="%s" size="60"></p>
<p>分区：<select name="zone">
<option value="general"%s>综合</option>
<option value="adult18"%s>18+ 禁区（仅登录用户可见）</option>
</select></p>
<p>标签（逗号分隔）：<input name="tags" value="%s" size="40"></p>
<p>正文：<br><textarea name="content" rows="12" cols="70">%s</textarea></p>
<p><label><input type="checkbox" name="private" value="1"%s> 仅自己可见</label></p>
<p><button type="submit">发布</button></p>
</form>""" % (err_html, esc(vals.get("title") or ""),
              " selected" if zone == "general" else "",
              " selected" if zone == "adult18" else "",
              esc(vals.get("tags") or ""), esc(vals.get("content") or ""),
              " checked" if truthy(vals.get("private")) else "")
        return status, render_page("发帖", body, me)

    # ── 路由 ──
    def _handle(self, method):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path or "/"
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        q = lambda k, d="": (qs.get(k) or [d])[0]

        # 原始接口转发（支持任意方法）
        if path == "/proxy" or path.startswith("/proxy/"):
            rest = path[len("/proxy"):] or "/"
            target = rest + ("?" + parsed.query if parsed.query else "")
            raw = None
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length > 0:
                raw = self.rfile.read(length)
            token = self._token()
            st, data, ctype = api_raw(method, target, raw if method in ("POST", "PATCH", "PUT", "DELETE") else None, token)
            return self._send(st, data, ctype)
        if path == "/health":
            return self._send(200, "ok", "text/plain; charset=utf-8")
        if path == "/robots.txt":
            return self._send(200, "User-agent: *\nDisallow: /\n", "text/plain; charset=utf-8")
        if path == "/guide":
            proto = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip().lower() or "http"
            host = self.headers.get("Host") or ("127.0.0.1:%d" % PORT)
            return self._send(200, guide_text("%s://%s/" % (proto, host)), "text/plain; charset=utf-8")

        token = self._token()
        me = self._me(token)

        if method == "GET":
            if path == "/":
                st, html = self._home(q, token, me)
                return self._send(st, html)
            if path == "/login":
                return self._send(200, render_page("登录", """<h1>登录</h1>
<form method="post" action="/login">
<p>账号（UID 或昵称）：<input name="uid" size="30"></p>
<p>密码：<input name="password" type="password" size="30"></p>
<p><button type="submit">登录</button></p>
</form>
<p>没有账号？<a href="/register">注册</a></p>""", me))
            if path == "/register":
                return self._send(200, render_page("注册", """<h1>注册</h1>
<form method="post" action="/register">
<p>UID（3-20 位字母、数字或下划线）：<input name="uid" size="30"></p>
<p>昵称：<input name="name" size="30"></p>
<p>密码（6-72 位）：<input name="password" type="password" size="30"></p>
<p>简介（可选）：<input name="bio" size="50"></p>
<p><button type="submit">注册</button></p>
</form>
<p>已有账号？<a href="/login">登录</a></p>""", me))
            if path == "/new":
                st, html = self._new_form(me)
                return self._send(st, html)
            if path.startswith("/post/"):
                pid = urllib.parse.unquote(path[len("/post/"):]).strip("/")
                notice = ""
                if qs.get("done"):
                    notice = {"liked": "已更新点赞", "favorited": "已更新收藏", "commented": "评论已发表"}
                    notice = notice.get(q("done"), "")
                st, html = self._post_detail(pid, q, token, me, notice=notice)
                return self._send(st, html)
            return self._send(404, render_page("404", "<h1>404</h1><p>页面不存在：%s</p><p><a href=\"/\">返回首页</a></p>" % esc(path), me))

        # POST 及以上的表单动作
        form, raw = self._form()

        if path == "/login":
            st, d = api("POST", "/api/auth/login", {"uid": form.get("uid", "").strip(), "password": form.get("password", "")}, token=None)
            if st == 200 and isinstance(d, dict) and d.get("token"):
                return self._redirect("/", {"Set-Cookie": self._cookie(d["token"])})
            return self._send(st or 400, render_page("登录", '<h1>登录</h1><p><strong>登录失败：</strong>%s</p><p><a href="/login">重新登录</a></p>' % esc(err_text(st, d)), me))
        if path == "/register":
            body = {"uid": form.get("uid", "").strip(), "name": form.get("name", "").strip(),
                    "password": form.get("password", ""), "bio": form.get("bio", "").strip()}
            st, d = api("POST", "/api/auth/register", body, token=None)
            if st == 200 and isinstance(d, dict) and d.get("token"):
                return self._redirect("/", {"Set-Cookie": self._cookie(d["token"])})
            return self._send(st or 400, render_page("注册", '<h1>注册</h1><p><strong>注册失败：</strong>%s</p><p><a href="/register">返回注册</a></p>' % esc(err_text(st, d)), me))
        if path == "/logout":
            if token:
                api("POST", "/api/auth/logout", {}, token=token)
            return self._redirect("/", {"Set-Cookie": self._cookie("", clear=True)})
        if path == "/new":
            if not me:
                st, html = self._new_form(me)
                return self._send(st, html)
            title = form.get("title", "").strip()
            content = form.get("content", "")
            zone = form.get("zone", "general").strip() or "general"
            tags = [t.strip() for t in re.split(r"[,，]", form.get("tags", "")) if t.strip()]
            private = truthy(form.get("private"))
            vals = {"title": title, "content": content, "zone": zone, "tags": form.get("tags", ""), "private": private}
            body = {"title": title, "content": content, "zone": zone, "tags": tags, "attachments": []}
            if private:
                body["visibility"] = "private"
            st, d = api("POST", "/api/posts", body, token=token)
            if st in (200, 201) and isinstance(d, dict) and (d.get("post") or {}).get("id"):
                return self._redirect("/post/" + d["post"]["id"])
            st2, html = self._new_form(me, error=err_text(st, d), vals=vals, status=st or 400)
            return self._send(st2, html)

        m = re.match(r"^/post/([^/]+)/(like|favorite|delete|comment)$", path)
        if m:
            pid = urllib.parse.unquote(m.group(1))
            action = m.group(2)
            back = "/post/" + urllib.parse.quote(pid, safe="")
            if action == "like":
                st, d = api("POST", "/api/posts/%s/like" % urllib.parse.quote(pid, safe=""), {}, token=token)
                if st == 200:
                    return self._redirect(back)
                return self._send(st, render_page("操作失败", '<p><strong>出错：</strong>%s</p><p><a href="%s">返回帖子</a></p>' % (esc(err_text(st, d)), esc(back)), me))
            if action == "favorite":
                st, d = api("POST", "/api/v2/posts/%s/favorite" % urllib.parse.quote(pid, safe=""), {}, token=token)
                if st == 200:
                    return self._redirect(back)
                return self._send(st, render_page("操作失败", '<p><strong>出错：</strong>%s</p><p><a href="%s">返回帖子</a></p>' % (esc(err_text(st, d)), esc(back)), me))
            if action == "delete":
                st, d = api("DELETE", "/api/posts/%s" % urllib.parse.quote(pid, safe=""), token=token)
                if st == 200:
                    return self._redirect("/")
                return self._send(st, render_page("操作失败", '<p><strong>出错：</strong>%s</p><p><a href="%s">返回帖子</a></p>' % (esc(err_text(st, d)), esc(back)), me))
            if action == "comment":
                body = {"content": form.get("content", "")}
                if form.get("replyToId"):
                    body["replyToId"] = form.get("replyToId")
                st, d = api("POST", "/api/posts/%s/comments" % urllib.parse.quote(pid, safe=""), body, token=token)
                if st in (200, 201):
                    return self._redirect(back + "#comments")
                st2, html = self._post_detail(pid, q, token, me, error=err_text(st, d))
                return self._send(st2, html)

        m = re.match(r"^/comment/([^/]+)/(like|delete)$", path)
        if m:
            cid = urllib.parse.unquote(m.group(1))
            action = m.group(2)
            post_id = form.get("post", "").strip()
            back = ("/post/" + urllib.parse.quote(post_id, safe="")) if post_id else "/"
            if action == "like":
                st, d = api("POST", "/api/comments/%s/like" % urllib.parse.quote(cid, safe=""), {}, token=token)
            else:
                st, d = api("DELETE", "/api/comments/%s" % urllib.parse.quote(cid, safe=""), token=token)
            if st == 200:
                return self._redirect(back + "#comments")
            return self._send(st, render_page("操作失败", '<p><strong>出错：</strong>%s</p><p><a href="%s">返回帖子</a></p>' % (esc(err_text(st, d)), esc(back)), me))

        return self._send(404, render_page("404", "<h1>404</h1><p>页面不存在：%s</p><p><a href=\"/\">返回首页</a></p>" % esc(path), me))

    def do_GET(self):
        self._wrap("GET")

    def do_POST(self):
        self._wrap("POST")

    def do_HEAD(self):
        self._wrap("HEAD")

    def do_PUT(self):
        self._wrap("PUT")

    def do_PATCH(self):
        self._wrap("PATCH")

    def do_DELETE(self):
        self._wrap("DELETE")

    def _wrap(self, method):
        try:
            self._handle("GET" if method == "HEAD" else method)
        except Exception as e:  # 不让单个请求把线程打崩
            try:
                self._send(500, render_error("内部错误", "%s: %s" % (type(e).__name__, e)))
            except Exception:
                pass


class Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    srv = Server((HOST, PORT), Handler)
    print("浑水摸鱼论坛 AI 网页客户端已启动：http://%s:%d/" % (HOST, PORT), flush=True)
    print("论坛接口：%s" % BASE, flush=True)
    print("给 AI 的说明：http://%s:%d/guide" % (HOST, PORT), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
