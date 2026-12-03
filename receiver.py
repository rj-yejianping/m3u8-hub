#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
m3u8 下载中心：猫抓 / 网页表单 / 纯文本  →  N_m3u8DL-RE

入口：
  1) 网页表单   GET  /                     贴链接，自动识别「标题一行 + 链接一行」
  2) 纯文本 POST（一行一个链接，或标题与链接交替）  用 /api/tasks 看进度
  3) 猫抓「数据发送」POST JSON {"action":"catch","data":{...},"tabId":"..."}
  4) GET  /?url=...&referer=...&name=...   地址栏带参
  5) GET  /api/tasks                        任务列表 JSON
  6) POST /api/task   {"id":N,"op":"rename|retry|cancel|remove","name":"新名字"}
  7) POST /api/clear  {"what":"finished"}   清理已完成/失败记录
"""
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------- 配置 ----------------
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", "/downloads")
TMP_ROOT = os.environ.get("TMP_ROOT", os.path.join(DOWNLOAD_DIR, ".hub"))
NRE_BIN = os.environ.get("NRE_BIN", "N_m3u8DL-RE")
NRE_PROXY = os.environ.get("NRE_PROXY", "").strip()
NRE_ARGS = shlex.split(os.environ.get("NRE_ARGS", ""))
NRE_THREADS = os.environ.get("NRE_THREADS", "16")
NRE_ONLY_EXT = {e.strip().lower() for e in
                os.environ.get("NRE_ONLY_EXT", "m3u8,mpd,m3u").split(",") if e.strip()}
ARIA2_RPC = os.environ.get("ARIA2_RPC", "").strip()
ARIA2_TOKEN = os.environ.get("ARIA2_TOKEN", "").strip()
ARIA2_DIR = os.environ.get("ARIA2_DIR", "").strip()
ARIA2_EXT = {e.strip().lower() for e in os.environ.get(
    "ARIA2_EXT", "mp4,mkv,flv,webm,mov,avi,mp3,m4a,aac,zip,rar,7z,pdf,apk,iso").split(",")
    if e.strip()}
MAX_PARALLEL = int(os.environ.get("MAX_PARALLEL", "2"))
DEDUP_SECONDS = int(os.environ.get("DEDUP_SECONDS", "120"))
KEEP_TASKS = int(os.environ.get("KEEP_TASKS", "100"))
PORT = int(os.environ.get("PORT", "8089"))
LOG = lambda *a: print("[hub]", *a, flush=True)

_sem = threading.Semaphore(MAX_PARALLEL)
_seen = {}
_lock = threading.Lock()
_tasks = []
_seq = [0]
_shutting_down = False
MEDIA_EXT = (".ts", ".m4s", ".m4a", ".mp4", ".aac", ".mp3", ".vtt", ".srt", ".key", ".cmf", ".mp4a")
OUT_EXT = (".mp4", ".mkv", ".ts", ".m4a", ".aac", ".mp3", ".flv", ".webm", ".avi", ".mov")
ACTIVE = ("queued", "downloading")

# ---------------- 状态持久化（重启后可恢复） ----------------
STATE_FILE = os.environ.get("STATE_FILE", os.path.join(TMP_ROOT, "tasks.json"))
_slock = threading.Lock()


def _dump(t):
    return {k: t.get(k) for k in
            ("id", "url", "name", "hdrs", "status", "started", "ended", "rc", "out", "tail")}


def save_state():
    with _slock:
        try:
            with _lock:
                payload = {"seq": _seq[0], "tasks": [_dump(t) for t in _tasks]}
            d = os.path.dirname(STATE_FILE)
            if d:
                os.makedirs(d, exist_ok=True)
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, STATE_FILE)
        except Exception as e:
            LOG("save_state 失败:", repr(e))


def load_state():
    if not os.path.exists(STATE_FILE):
        return []
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        _seq[0] = int(d.get("seq") or 0)
        out = []
        for t in d.get("tasks") or []:
            for k, v in (("hdrs", []), ("out", []), ("tail", "")):
                t.setdefault(k, v)
            t["proc"] = None
            t["cancel"] = False
            t["tmp"] = None
            if t.get("status") in ACTIVE:
                t["status"] = "interrupted"
            out.append(t)
        return out
    except Exception as e:
        LOG("load_state 失败:", repr(e))
        return []


# ---------------- 粘贴内容解析：标题 + 链接 ----------------
URL_RE = re.compile(r"https?://[^\s'\"<>]+")


def clean_title(s):
    s = s.strip()
    s = re.sub(r"^(标题|名称|名字|文件名|链接|地址|title|name)\s*[:：]\s*", "", s, flags=re.I)
    return s.strip(" \t-—·|,，。;；")


def parse_pairs(text):
    """一行标题 + 一行链接；也支持「标题 https://...」同一行；可夹杂空行/注释"""
    items, pending = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = URL_RE.search(line)
        if m:
            url = m.group(0).rstrip("),.;]'\"”’)】")
            title = clean_title(line[:m.start()]) or clean_title(pending)
            item = {"url": url}
            if title:
                item["name"] = title
            items.append(item)
            pending = ""
        else:
            pending = line
    return items


# ---------------- 任务台账 ----------------
def new_task(url, name, headers):
    with _lock:
        _seq[0] += 1
        t = {"id": _seq[0], "url": url, "name": name, "hdrs": list(headers),
             "status": "queued", "queued_at": time.time(), "started": None,
             "ended": None, "rc": None, "out": [], "tail": "", "tmp": None,
             "proc": None, "cancel": False}
        _tasks.insert(0, t)
        del _tasks[KEEP_TASKS:]
    save_state()
    return t


def find_task(tid):
    with _lock:
        for t in _tasks:
            if t["id"] == tid:
                return t
    return None


def size_of(path):
    total = 0
    for root, _d, names in os.walk(path):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(root, n))
            except OSError:
                pass
    return total


def seg_progress(tmp):
    if not tmp or not os.path.isdir(tmp):
        return 0, None
    total, done = None, 0
    for root, _d, names in os.walk(tmp):
        for n in names:
            low = n.lower()
            if low.endswith((".m3u8", ".mpd")):
                try:
                    with open(os.path.join(root, n), "r", encoding="utf-8", errors="ignore") as f:
                        total = sum(1 for line in f if line.strip() and not line.startswith("#"))
                except OSError:
                    pass
            elif low.endswith(MEDIA_EXT):
                done += 1
    return done, total


def task_view(t):
    d = {k: v for k, v in t.items()
         if k not in ("hdrs", "proc", "tmp", "cancel", "queued_at")}
    if t["status"] in ACTIVE and t["tmp"]:
        b = size_of(t["tmp"])
        dn, tot = seg_progress(t["tmp"])
        d.update(bytes=b, seg_done=dn, seg_total=tot,
                 percent=(round(dn * 100.0 / tot, 1) if tot else None))
    else:
        d.update(bytes=0, seg_done=0, seg_total=None, percent=None)
    if t["started"]:
        d["elapsed"] = round((t["ended"] or time.time()) - t["started"], 1)
    d["can"] = {"rename": t["status"] in ("queued", "done"),
                "retry": t["status"] in ("failed", "canceled", "done"),
                "cancel": t["status"] in ACTIVE,
                "remove": t["status"] not in ACTIVE}
    return d


# ---------------- 小工具 ----------------
def sanitize(name):
    name = re.sub(r"[\\/:*?\"<>|\r\n\t]", "_", name or "").strip(" .")
    return name[:120]


def name_from(url, given="", title=""):
    """文件名优先级：title（页面标题） > name（猫抓资源名） > URL 末段"""
    t = sanitize(re.sub(r"\.(m3u8|mpd|m3u|ts|m4s|mp4|mkv)$", "", title or "", flags=re.I))
    if t and t.upper() not in ("NULL", "NONE"):
        return t
    n = sanitize(re.sub(r"\.(m3u8|mpd|m3u|ts|m4s|mp4|mkv|flv|webm)$", "", given or "", flags=re.I))
    if n:
        return n
    base = os.path.basename(urllib.parse.urlparse(url).path)
    base = re.sub(r"\.(m3u8|mpd|m3u|ts|m4s)$", "", base, flags=re.I)
    return sanitize(base) or ("video_%d" % _seq[0])


def unique_name(name):
    with _lock:
        taken = {t["name"] for t in _tasks if t["status"] in ACTIVE}
    if name not in taken and not any(
            os.path.exists(os.path.join(DOWNLOAD_DIR, name + e)) for e in OUT_EXT):
        return name
    return "%s_%s" % (name, time.strftime("%H%M%S"))


def first_header(req_headers, *keys):
    if not isinstance(req_headers, dict):
        return ""
    low = {str(k).lower(): v for k, v in req_headers.items() if v}
    for k in keys:
        v = low.get(k.lower())
        if v:
            return str(v)
    return ""


def build_headers(item):
    req_headers = item.get("requestHeaders") or {}
    cookie = item.get("cookie") or first_header(req_headers, "cookie")
    referer = first_header(req_headers, "referer") or str(item.get("initiator") or "")
    ua = first_header(req_headers, "user-agent")
    origin = first_header(req_headers, "origin")
    auth = first_header(req_headers, "authorization")
    hs = []
    if referer and referer != "null":
        hs.append("Referer: " + referer)
    if ua:
        hs.append("User-Agent: " + ua)
    if cookie:
        hs.append("Cookie: " + cookie)
    if auth:
        hs.append("Authorization: " + auth)
    if origin and origin != "null":
        hs.append("Origin: " + origin)
    return hs


def aria2_add_uri(uri, name, headers):
    params = []
    if ARIA2_TOKEN:
        params.append("token:" + ARIA2_TOKEN)
    opts = {}
    if name:
        opts["out"] = name
    if ARIA2_DIR:
        opts["dir"] = ARIA2_DIR
    if headers:
        opts["header"] = headers
    params.append([uri])
    params.append(opts)
    body = json.dumps({"jsonrpc": "2.0", "id": "cat-catch-hub",
                       "method": "aria2.addUri", "params": params}).encode()
    req = urllib.request.Request(ARIA2_RPC, data=body,
                                headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read().decode()[:200]


# ---------------- 下载执行 ----------------
def run_nre(task, url):
    _sem.acquire()
    name = task["name"]
    tmp = os.path.join(TMP_ROOT, str(task["id"]))
    try:
        if task.get("cancel"):
            task["status"] = "canceled"
            task["ended"] = time.time()
            return
        task["status"] = "downloading"
        task["started"] = time.time()
        task["tmp"] = tmp
        os.makedirs(tmp, exist_ok=True)
        save_state()
        cmd = [NRE_BIN, url, "--save-dir", DOWNLOAD_DIR, "--tmp-dir", tmp,
               "--save-name", name, "--auto-select", "--thread-count", NRE_THREADS]
        if NRE_PROXY:
            cmd += ["--custom-proxy", NRE_PROXY]
        for h in task["hdrs"]:
            cmd += ["-H", h]
        cmd += NRE_ARGS
        LOG("RUN:", " ".join(shlex.quote(c) for c in cmd))
        p = subprocess.Popen(cmd, cwd=DOWNLOAD_DIR, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT)
        task["proc"] = p
        try:
            out = p.communicate(timeout=12 * 3600)[0].decode("utf-8", "ignore")
        except subprocess.TimeoutExpired:
            p.kill()
            out = p.communicate()[0].decode("utf-8", "ignore")
            task["status"] = "failed"
            task["tail"] = "超时"
        task["rc"] = p.returncode
        tail = " / ".join(out.strip().splitlines()[-4:])
        if not task.get("cancel"):
            task["tail"] = tail
            task["status"] = "done" if p.returncode == 0 else "failed"
        LOG("DONE rc=%s canceled=%s %s" % (p.returncode, task.get("cancel"), tail[:160]))
    except Exception as e:
        task["status"] = "failed"
        task["tail"] = repr(e)
        LOG("ERROR:", repr(e))
    finally:
        task["proc"] = None
        task["ended"] = time.time()
        if task.get("cancel"):
            task["status"] = "canceled"
        if _shutting_down and task["status"] != "done":
            task["status"] = "interrupted"        # 正常退出中，留给下次启动续传
        try:
            task["out"] = [f for f in os.listdir(DOWNLOAD_DIR)
                           if f.startswith(name + ".") and not f.endswith((".aria2", ".part"))]
        except OSError:
            pass
        if task["status"] == "done":
            shutil.rmtree(tmp, ignore_errors=True)   # 只有成功才清临时目录
        task["tmp"] = None
        save_state()
        _sem.release()


def handle_item(item):
    if not isinstance(item, dict):
        return "skip"
    url = str(item.get("url") or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        return "skip"

    now = time.time()
    with _lock:
        last = _seen.get(url)
        if last and now - last < DEDUP_SECONDS:
            return "dup"
        _seen[url] = now
        if len(_seen) > 3000:
            for k in [k for k, v in _seen.items() if now - v > DEDUP_SECONDS * 10]:
                _seen.pop(k, None)

    ext = str(item.get("ext") or "").lower().lstrip(".")
    if not ext:
        ext = os.path.splitext(url.split("?")[0])[1].lower().lstrip(".")
    headers = build_headers(item)
    raw_name = str(item.get("name") or "")
    raw_title = str(item.get("title") or item.get("_title") or "")

    if ext in NRE_ONLY_EXT:
        name = unique_name(name_from(url, raw_name, raw_title))
        task = new_task(url, name, headers)
        LOG("HLS ->", url, "| ext=%s | name=%s | title=%s | hdrs=%d"
            % (ext, name, raw_title[:40], len(headers)))
        threading.Thread(target=run_nre, args=(task, url), daemon=True).start()
        return "queued-nre"

    if ARIA2_RPC and ext in ARIA2_EXT:
        try:
            out_name = sanitize(raw_name) or name_from(url, "", raw_title)
            aria2_add_uri(url, out_name, headers)
            task = new_task(url, out_name, headers)
            task["status"] = "sent-aria2"
            task["ended"] = task["started"] = time.time()
            LOG("DIRECT -> aria2:", url)
            return "queued-aria2"
        except Exception as e:
            LOG("aria2 转发失败:", repr(e))
            return "aria2-failed"

    LOG("IGNORE ->", url, "| ext=%s" % ext)
    return "ignored"


# ---------------- 任务管理 ----------------
def do_rename(task, newname):
    newname = sanitize(re.sub(r"\.(mp4|mkv|ts|m4a|aac|mp3|flv|webm)$", "", newname or "", flags=re.I))
    if not newname:
        return False, "名字为空"
    if task["status"] == "downloading":
        return False, "下载中，完成后再改"
    if task["status"] == "queued":
        task["name"] = newname
        return True, "已改名（排队中，生效于开始下载时）"
    if task["status"] != "done":
        return False, "只有「已完成」的任务能改文件名"
    files = list(task["out"])
    renamed = []
    for f in files:
        ext = os.path.splitext(f)[1]
        src = os.path.join(DOWNLOAD_DIR, f)
        dst = os.path.join(DOWNLOAD_DIR, newname + ext)
        if not os.path.exists(src):
            continue
        if os.path.exists(dst):
            return False, "目标已存在：%s" % (newname + ext)
        try:
            os.rename(src, dst)
            renamed.append(os.path.basename(dst))
        except OSError as e:
            return False, "重命名失败：%r" % e
    if not renamed:
        return False, "没找到成品文件"
    task["out"] = renamed
    task["name"] = newname
    LOG("RENAME ->", renamed)
    save_state()
    return True, "已重命名为 " + "、".join(renamed)


def do_retry(task):
    """原地重排：沿用同一个任务号与临时目录 → 复用已下载的分片（真续传）"""
    if task["status"] in ACTIVE:
        return False, "任务还在活动状态"
    task["status"] = "queued"
    task["started"] = task["ended"] = None
    task["rc"] = None
    task["tail"] = ""
    task["cancel"] = False
    LOG("RETRY ->", task["id"], task["url"])
    threading.Thread(target=run_nre, args=(task, task["url"]), daemon=True).start()
    save_state()
    return True, "已续传：#%d（复用已下载分片）" % task["id"]


def do_cancel(task):
    if task["status"] not in ACTIVE:
        return False, "任务不在下载中"
    task["cancel"] = True
    p = task.get("proc")
    if p and p.poll() is None:
        try:
            p.terminate()
            time.sleep(2)
            if p.poll() is None:
                p.kill()
        except Exception as e:
            LOG("cancel err", repr(e))
    task["status"] = "canceled"
    task["ended"] = time.time()
    LOG("CANCEL ->", task["id"], task["url"])
    save_state()
    return True, "已取消（临时分片保留，点「重试」可续传）"


def do_remove(task):
    if task["status"] in ACTIVE:
        return False, "先取消再删除"
    with _lock:
        if task in _tasks:
            _tasks.remove(task)
    save_state()
    return True, "已从列表移除（文件保留在下载目录）"


# ---------------- 网页 ----------------
PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>m3u8 下载</title>
<style>
 body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;max-width:980px;margin:22px auto;padding:0 16px;color:#222}
 h2{margin:0 0 6px} h3{margin:24px 0 8px;font-size:16px}
 .tip{color:#666;font-size:13px;margin-bottom:12px;line-height:1.7}
 .tip code{background:#f2f2f2;padding:1px 4px;border-radius:3px}
 textarea,input{width:100%;box-sizing:border-box;font-size:14px;padding:8px;border:1px solid #ccc;border-radius:6px}
 textarea{height:130px;font-family:ui-monospace,monospace}
 label{display:block;margin:8px 0 4px;font-size:13px;color:#444}
 button{margin-top:10px;padding:8px 16px;font-size:14px;border:0;border-radius:6px;background:#2b6cb0;color:#fff;cursor:pointer}
 button.mini{margin:0 3px 0 0;padding:2px 8px;font-size:12px;background:#eef2f7;color:#2b4a6f;border:1px solid #d6e0ea}
 button.mini:hover{background:#e0e9f4}
 table{width:100%;border-collapse:collapse;font-size:13px}
 th,td{text-align:left;padding:7px 6px;border-bottom:1px solid #eee;vertical-align:top}
 th{color:#555;font-weight:600;background:#fafafa}
 .st{display:inline-block;padding:1px 7px;border-radius:10px;font-size:12px;white-space:nowrap}
 .queued{background:#eee;color:#555}.downloading{background:#e6f0fa;color:#1a5fa8}
 .done{background:#e6f6ea;color:#1d7a3a}.failed{background:#fdeaea;color:#b02a2a}
 .canceled{background:#f4f0e6;color:#8a6d1f}.sent-aria2{background:#fff4e5;color:#96590a}
 .bar{background:#eee;border-radius:4px;height:8px;overflow:hidden;margin-top:4px;min-width:90px}
 .bar i{display:block;height:100%;background:#3b82f6}
 .u{color:#666;word-break:break-all;font-size:12px} .mono{font-family:ui-monospace,monospace}
 .row{display:flex;gap:10px;flex-wrap:wrap} .row>div{flex:1;min-width:200px}
</style></head><body>
<h2>m3u8 下载</h2>
<div class="tip">
 支持两种粘贴格式：<br>
 ① 一行一个链接<br>
 ② <b>标题一行、链接一行</b>（会自动把标题当作文件名）：
 <code>MKMP-750 某某标题<br>https://…/xxx.m3u8</code><br>
 同一行写「标题 https://…」也可以。防盗链的站请填 Referer。
</div>
<label>内容</label>
<textarea id="urls" placeholder="MKMP-750 某某标题&#10;https://example.com/xxx.m3u8&#10;&#10;另一部片子&#10;https://example.com/yyy.m3u8"></textarea>
<div class="row">
  <div><label>Referer（可选）</label><input id="referer" placeholder="https://来源站点/"></div>
  <div><label>Cookie（可选）</label><input id="cookie" placeholder="key=value; k2=v2"></div>
</div>
<button onclick="go()">开始下载</button>
<pre id="out" style="background:#f5f5f5;padding:8px;border-radius:6px;font-size:12px;white-space:pre-wrap">就绪</pre>

<h3>任务 <button class="mini" style="float:right" onclick="clearDone()">清理已结束</button></h3>
<table><thead><tr>
 <th style="width:32px">#</th><th>名称 / 地址</th><th style="width:82px">状态</th>
 <th style="width:150px">进度</th><th style="width:100px">成品</th><th style="width:170px">操作</th>
</tr></thead><tbody id="rows"><tr><td colspan="6" style="color:#888">加载中…</td></tr></tbody></table>

<script>
function fmt(b){if(!b)return '-';const u=['B','KB','MB','GB'];let i=0;while(b>=1024&&i<3){b/=1024;i++}return b.toFixed(i?1:0)+u[i];}
function esc(s){return (s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
async function api(path,body){
  const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  return await r.json();
}
async function tick(){
  try{
    const j=await (await fetch('api/tasks')).json();
    window.__tasks=j.tasks;
    const rows=document.getElementById('rows');
    if(!j.tasks.length){rows.innerHTML='<tr><td colspan="6" style="color:#888">还没有任务</td></tr>';return;}
    rows.innerHTML=j.tasks.map(t=>{
      let prog='-';
      if(t.status==='downloading'||t.status==='queued'){
        const pct=(t.percent!==null&&t.percent!==undefined)?t.percent:null;
        prog=`<div class="mono">${t.seg_total?t.seg_done+'/'+t.seg_total+' 片':'已下 '+fmt(t.bytes)}</div>`+
             (pct!==null?`<div class="bar"><i style="width:${Math.min(pct,100)}%"></i></div><div class="mono" style="font-size:11px">${pct}% · ${fmt(t.bytes)}</div>`
                        :`<div class="bar"><i style="width:100%;opacity:.3"></i></div>`);
      }else if(t.status==='done'){prog='<span class="mono">'+(t.elapsed||0)+'s</span>';}
      const outA=(t.out&&t.out.length)?t.out.map(esc).join('<br>'):'-';
      const err=t.tail&&t.status!=='done'?`<div class="u">${esc(t.tail).slice(0,160)}</div>`:'';
      let btns='';
      if(t.can.rename) btns+=`<button class="mini" onclick="rn(${t.id})">改名</button>`;
      if(t.can.retry)  btns+=`<button class="mini" onclick="act(${t.id},'retry')">重试</button>`;
      if(t.can.cancel) btns+=`<button class="mini" onclick="act(${t.id},'cancel')">取消</button>`;
      if(t.can.remove) btns+=`<button class="mini" onclick="act(${t.id},'remove')">删除</button>`;
      return `<tr><td>${t.id}</td>
        <td><div class="mono">${esc(t.name)||'(未命名)'}</div><div class="u">${esc(t.url)}</div>${err}</td>
        <td><span class="st ${t.status}">${t.status}</span></td>
        <td>${prog}</td><td class="u">${outA}</td><td>${btns}</td></tr>`;
    }).join('');
  }catch(e){document.getElementById('rows').innerHTML='<tr><td colspan="6" style="color:#b02a2a">'+e+'</td></tr>';}
}
async function act(id,op){
  if(op==='remove'&&!confirm('从列表移除？（文件不会被删）'))return;
  if(op==='cancel'&&!confirm('取消这个下载？'))return;
  const r=await api('api/task',{id:id,op:op});
  if(!r.ok) alert(r.msg||'失败');
  tick();
}
async function rn(id){
  const t=(window.__tasks||[]).find(x=>x.id===id);
  const cur=t?t.name:'';
  const n=prompt('新文件名（不需要写扩展名）：',cur);
  if(!n)return;
  const r=await api('api/task',{id:id,op:'rename',name:n});
  alert(r.ok?(r.msg||'已改名'):(r.msg||'失败'));
  tick();
}
async function clearDone(){const r=await api('api/clear',{what:'finished'});if(r.ok)tick();else alert(r.msg);}
async function go(){
  const txt=document.getElementById('urls').value;
  if(!txt.trim()){document.getElementById('out').textContent='没填内容';return;}
  const q=new URLSearchParams({referer:document.getElementById('referer').value.trim(),
                               cookie:document.getElementById('cookie').value.trim()});
  document.getElementById('out').textContent='提交中…';
  try{
    const r=await fetch('/?'+q.toString(),{method:'POST',headers:{'Content-Type':'text/plain'},body:txt});
    const j=await r.json();
    document.getElementById('out').textContent='已提交：'+JSON.stringify(j.results);
    document.getElementById('urls').value='';tick();
  }catch(e){document.getElementById('out').textContent='失败: '+e;}
}
tick();setInterval(tick,2500);
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _reply(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _html(self):
        data = PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n).decode("utf-8", "ignore") if n else ""

    def _handle_urls(self, urls, referer="", cookie=""):
        results = []
        for u in urls:
            u = (u or "").strip()
            if not u:
                continue
            item = {"url": u}
            if referer:
                item["requestHeaders"] = {"referer": referer}
                item["initiator"] = referer
            if cookie:
                item["cookie"] = cookie
            results.append(handle_item(item))
        return self._reply({"ok": True, "results": results})

    def _handle_json_items(self, payload):
        if isinstance(payload, list):
            items, action = payload, "catch"
        else:
            action = str(payload.get("action") or "catch")
            data = payload.get("data")
            items = data if isinstance(data, list) else [data]
        if action == "addKey":
            return self._reply({"ok": True, "handled": "addKey-ignored"})
        results = [handle_item(it) for it in items if it is not None]
        return self._reply({"ok": True, "results": results})

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query, keep_blank_values=True)
        if u.path.rstrip("/") == "/api/tasks":
            with _lock:
                return self._reply({"ok": True, "max_parallel": MAX_PARALLEL,
                                    "tasks": [task_view(t) for t in _tasks]})
        if q.get("url") and q["url"][0].strip():
            item = {"url": q["url"][0].strip()}
            if q.get("name", [""])[0]:
                item["name"] = q["name"][0]
            if q.get("referer", [""])[0]:
                item["requestHeaders"] = {"referer": q["referer"][0]}
                item["initiator"] = q["referer"][0]
            if q.get("cookie", [""])[0]:
                item["cookie"] = q["cookie"][0]
            return self._reply({"ok": True, "results": [handle_item(item)]})
        if "ping" in q:
            return self._reply({"ok": True, "service": "m3u8 hub"})
        self._html()

    def do_POST(self):
        try:
            raw = self._read_body()
            path = urllib.parse.urlparse(self.path).path.rstrip("/")
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query,
                                      keep_blank_values=True)

            if path == "/api/task":
                p = json.loads(raw or "{}")
                t = find_task(int(p.get("id") or 0))
                if not t:
                    return self._reply({"ok": False, "msg": "任务不存在"})
                op = p.get("op")
                if op == "rename":
                    ok, msg = do_rename(t, p.get("name") or "")
                elif op == "retry":
                    ok, msg = do_retry(t)
                elif op == "cancel":
                    ok, msg = do_cancel(t)
                elif op == "remove":
                    ok, msg = do_remove(t)
                else:
                    ok, msg = False, "未知操作"
                return self._reply({"ok": ok, "msg": msg})

            if path == "/api/clear":
                with _lock:
                    keep = [t for t in _tasks if t["status"] in ACTIVE]
                    n = len(_tasks) - len(keep)
                    _tasks[:] = keep
                save_state()
                return self._reply({"ok": True, "removed": n})

            if not raw.strip():
                return self._reply({"ok": False, "msg": "empty body"}, 400)

            ctype = (self.headers.get("Content-Type") or "").lower()
            looks_json = raw.lstrip().startswith(("{", "["))
            if "json" in ctype or looks_json:
                return self._handle_json_items(json.loads(raw))

            if "form-urlencoded" in ctype:
                p = urllib.parse.parse_qs(raw)
                return self._handle_urls(p.get("url", []), p.get("referer", [""])[0],
                                         p.get("cookie", [""])[0])

            # 纯文本：自动识别「标题 + 链接」
            items = parse_pairs(raw)
            if not items:
                items = [{"url": x.strip()} for x in raw.splitlines() if x.strip()]
            ref = q.get("referer", [""])[0]
            ck = q.get("cookie", [""])[0]
            for it in items:
                if ref:
                    it.setdefault("requestHeaders", {})["referer"] = ref
                    it.setdefault("initiator", ref)
                if ck:
                    it.setdefault("cookie", ck)
            results = [handle_item(it) for it in items]
            LOG("PASTE ->", [(i.get("name") or "", i["url"][:60]) for i in items])
            return self._reply({"ok": True, "results": results})
        except Exception as e:
            LOG("BAD REQUEST:", repr(e))
            return self._reply({"ok": False, "msg": repr(e)}, 400)

    def log_message(self, fmt, *args):
        pass


def resume_on_start():
    """启动时读回任务记录：回收孤儿临时目录，并把中断的任务自动续传"""
    saved = load_state()
    with _lock:
        _tasks[:] = saved
        if saved:
            _seq[0] = max(_seq[0], max(t["id"] for t in saved))
    try:
        keep = {str(t["id"]) for t in saved}
        for name in os.listdir(TMP_ROOT):
            p = os.path.join(TMP_ROOT, name)
            if os.path.isdir(p) and name not in keep:
                shutil.rmtree(p, ignore_errors=True)
                LOG("回收孤儿临时目录:", name)
    except OSError:
        pass
    if not saved:
        return 0
    LOG("读回任务记录 %d 条" % len(saved))
    n = 0
    # _tasks / 落盘文件都是「新的在前」，恢复时要按 **提交顺序（旧的先下）** 派发，
    # 否则重启后下载顺序会颠倒过来。
    for t in reversed(saved):
        if t["status"] == "interrupted":
            t["status"] = "queued"
            t["started"] = t["ended"] = None
            t["rc"] = None
            t["tail"] = "重启后自动续传"
            threading.Thread(target=run_nre, args=(t, t["url"]), daemon=True).start()
            n += 1
            LOG("自动续传 #%d %s" % (t["id"], t["name"]))
    save_state()
    return n


def graceful_exit(signum, _frame):
    global _shutting_down
    LOG("收到信号 %d：保存任务状态并退出（未完成的下次启动自动续传）" % signum)
    _shutting_down = True
    with _lock:
        for t in _tasks:
            if t["status"] in ACTIVE:
                t["status"] = "interrupted"
            p = t.get("proc")
            if p and p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
    save_state()
    time.sleep(1.5)
    os._exit(0)


if __name__ == "__main__":
    for d in (DOWNLOAD_DIR, TMP_ROOT):
        os.makedirs(d, exist_ok=True)
    signal.signal(signal.SIGTERM, graceful_exit)
    signal.signal(signal.SIGINT, graceful_exit)
    LOG("listening on 0.0.0.0:%d | dir=%s | tmp=%s | HLS ext=%s | aria2=%s"
        % (PORT, DOWNLOAD_DIR, TMP_ROOT, sorted(NRE_ONLY_EXT), ARIA2_RPC or "off"))
    try:
        resume_on_start()
    except Exception as e:
        LOG("resume_on_start 失败:", repr(e))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
