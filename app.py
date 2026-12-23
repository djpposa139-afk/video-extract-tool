#!/usr/bin/env python3
# 视频提取工具 - 基于开源 yt-dlp (Unlicense) + ffmpeg，仅提取本人/已授权/公开许可内容
import ipaddress, json, os, re, shutil, socket, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, unquote
import urllib.request

ROOT = Path(__file__).parent
PORT = int(os.environ.get("PORT", "8080"))
MAX_MB = int(os.environ.get("MAX_MB", "200"))
MAX_DURATION = int(os.environ.get("MAX_DURATION", "1800"))
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "200"))
YTDLP = os.environ.get("YTDLP_BIN") or shutil.which("yt-dlp") or str(ROOT / ".venv/bin/yt-dlp")
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
JOB = threading.Semaphore(1)          # 单任务并发，护免费小内存
RATE = {}                             # ip -> [timestamps]
RATE_LOCK = threading.Lock()

def rate_ok(ip):
    now = time.time()
    with RATE_LOCK:
        lst = [t for t in RATE.get(ip, []) if now - t < 60]
        if len(lst) >= 20: return False
        lst.append(now); RATE[ip] = lst; return True

def check_url(url):
    """SSRF防护：只允许 http/https 公网地址；自动从抖音等分享口令里抠出链接"""
    if not url or len(url) > 5000: raise ValueError("链接太长或为空")
    m = re.search(r'https?://[^\s<>"\'，。；：、）】》」』]+', url)
    if not m: raise ValueError("没找到链接，把抖音分享口令整段粘贴进来就行")
    url = m.group(0).rstrip('.,;:!?)]}\'"')
    if len(url) > 2048: raise ValueError("链接太长或为空")
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("只支持 http/https 视频链接")
    host = p.hostname.lower()
    if host in ("localhost",) or host.endswith((".local", ".internal")):
        raise ValueError("不允许内网地址")
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        raise ValueError("链接域名解析不了，请检查链接")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        # 198.18.0.0/15 是本机沙箱/Clash假DNS段；真实服务器默认仍拦截，
        # 仅本地测试时可用 SSRF_ALLOW_FAKE_DNS=1 放行，生产禁止开启。
        if os.environ.get("SSRF_ALLOW_FAKE_DNS") == "1" and ip in ipaddress.ip_network("198.18.0.0/15"):
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise ValueError("不允许内网或本机地址")
    return url

def clean_name(name, fallback="video"):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", (name or "").strip())[:80].strip(" .")
    return name or fallback

def run(cmd, timeout):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

def ytdlp_base():
    return [YTDLP, "--no-playlist", "--no-warnings", "--socket-timeout", "20",
            "--retries", "2", "--no-check-certificates"] if False else \
           [YTDLP, "--no-playlist", "--no-warnings", "--socket-timeout", "20", "--retries", "2"]

UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")

def is_douyin(url):
    h = (urlparse(url).hostname or "").lower()
    return h.endswith("douyin.com") or h.endswith("iesdouyin.com")

def _unescape(s):
    return s.replace("\\u002F", "/").replace("\\/", "/").replace("\\u0026", "&")

def douyin_info(url):
    """抖音专用解析：yt-dlp 在服务器 IP 上常被要求登录，改读公开分享页。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA_MOBILE})
    with urllib.request.urlopen(req, timeout=30) as resp:
        final = resp.geturl()
        page = resp.read(3_000_000).decode("utf-8", "ignore")
    m = re.search(r'"play_addr":\{"uri":"[^"]+","url_list":\["([^"]+)"', page)
    if not m:
        # 分享页没给出播放地址时，退回用视频 ID 拼分享页再试一次
        vid = re.search(r"/video/(\d+)", final)
        if vid and "iesdouyin" not in final:
            return douyin_info(f"https://www.iesdouyin.com/share/video/{vid.group(1)}/")
        raise ValueError("抖音没给出视频地址，可能已删除或设为私密")
    play = _unescape(m.group(1))
    title_m = re.search(r'"desc":"((?:[^"\\]|\\.)*)"', page)
    title = "抖音视频"
    if title_m:
        try: title = json.loads('"' + title_m.group(1) + '"').strip().split("\n")[0] or title
        except Exception: pass
    nick_m = re.search(r'"nickname":"((?:[^"\\]|\\.)*)"', page)
    cover_m = re.search(r'"cover":\{"uri":"[^"]+","url_list":\["([^"]+)"', page)
    durs = [int(x) for x in re.findall(r'"duration":(\d+)', page)]
    duration = None
    for d in durs:
        if d > 10000: duration = d // 1000; break
    if duration is None and durs: duration = durs[0]
    return {"title": title, "thumbnail": _unescape(cover_m.group(1)) if cover_m else None,
            "duration": duration,
            "uploader": json.loads('"' + nick_m.group(1) + '"') if nick_m else None,
            "formats": [{"height": 720, "label": "720p", "ext": "mp4"}],
            "subtitles": [], "extractor": "DouyinShare", "_direct_url": play,
            "_cover_url": _unescape(cover_m.group(1)) if cover_m else None}

def parse_url(url):
    if is_douyin(url):
        try:
            info = douyin_info(url)
            return {k: v for k, v in info.items() if not k.startswith("_")}
        except ValueError:
            raise
        except Exception:
            pass  # 分享页解析失败再走 yt-dlp
    r = run(ytdlp_base() + ["-J", "--skip-download", url], timeout=90)
    if r.returncode != 0:
        raise ValueError(friendly_err(r.stderr))
    d = json.loads(r.stdout)
    if d.get("_type") == "playlist" and d.get("entries"):
        d = d["entries"][0]
    fmts = []
    for f in d.get("formats") or []:
        if f.get("vcodec") in (None, "none"): continue
        h = f.get("height")
        if h and h not in [x["height"] for x in fmts]:
            fmts.append({"height": h, "label": f"{h}p", "ext": f.get("ext")})
    fmts.sort(key=lambda x: -x["height"])
    subs = sorted(set(list((d.get("subtitles") or {}).keys()) + list((d.get("automatic_captions") or {}).keys())))
    return {"title": d.get("title") or "未命名视频", "thumbnail": d.get("thumbnail"),
            "duration": d.get("duration"), "uploader": d.get("uploader"),
            "formats": fmts[:8], "subtitles": subs[:10],
            "extractor": d.get("extractor_key")}

def friendly_err(stderr):
    s = (stderr or "").lower()
    if "sign in" in s or "login" in s or "cookies" in s:
        return "这个视频需要登录才能看，本工具不绕过登录限制"
    if "private" in s: return "这是私密视频，提取不了"
    if "drm" in s: return "这个视频有 DRM 保护，提取不了"
    if "unsupported url" in s: return "这个平台暂时不支持，换个链接试试"
    if "404" in s or "not found" in s: return "链接失效了，视频可能已删除"
    if "timed out" in s or "timeout" in s: return "源站太慢超时了，稍后再试"
    return "解析失败，链接可能失效或平台限制，请换个链接"

def fetch_file(src, dst):
    req = urllib.request.Request(src, headers={"User-Agent": UA_MOBILE})
    total = 0
    with urllib.request.urlopen(req, timeout=60) as resp, open(dst, "wb") as f:
        while True:
            chunk = resp.read(262144)
            if not chunk: break
            total += len(chunk)
            if total > MAX_MB * 1024 * 1024:
                raise ValueError(f"视频太大，上限 {MAX_MB}MB")
            f.write(chunk)
    if total == 0: raise ValueError("下载到的文件是空的，稍后再试")
    return dst

def download(url, kind, height):
    """返回 (临时目录, 文件路径)。调用方负责清理。"""
    tmp = Path(tempfile.mkdtemp(prefix="vextract-"))
    if is_douyin(url) and kind in ("video", "audio", "cover"):
        try:
            info = douyin_info(url)
            if kind == "cover":
                if not info.get("_cover_url"): raise ValueError("这个视频没有封面")
                return tmp, fetch_file(info["_cover_url"], tmp / "media.jpg")
            src = fetch_file(info["_direct_url"], tmp / "media.mp4")
            if kind == "video":
                return tmp, src
            dst = tmp / "media.mp3"
            r = run([FFMPEG, "-y", "-i", str(src), "-vn", "-codec:a", "libmp3lame", "-q:a", "2", str(dst)], timeout=600)
            if not dst.exists() or dst.stat().st_size == 0:
                raise ValueError("提取音频失败，这个视频可能没有声音")
            src.unlink(missing_ok=True)
            return tmp, dst
        except ValueError:
            shutil.rmtree(tmp, ignore_errors=True); raise
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            tmp = Path(tempfile.mkdtemp(prefix="vextract-"))  # 直链失败再走 yt-dlp
    out = str(tmp / "media.%(ext)s")
    common = ytdlp_base() + ["--max-filesize", f"{MAX_MB}M", "-o", out]
    if kind == "video":
        sel = f"bv*[height<={height}]+ba/b[height<={height}]/bv*+ba/b" if height else "bv*+ba/b"
        cmd = common + ["-f", sel, "--merge-output-format", "mp4", url]
    elif kind == "audio":
        cmd = common + ["-x", "--audio-format", "mp3", "--audio-quality", "0", url]
    elif kind == "cover":
        cmd = common + ["--skip-download", "--write-thumbnail", "--convert-thumbnails", "jpg", url]
    elif kind == "subtitle":
        cmd = common + ["--skip-download", "--write-subs", "--write-auto-subs",
                        "--sub-langs", "zh.*,en.*", "--convert-subs", "srt", url]
    else:
        raise ValueError("未知提取类型")
    try:
        r = run(cmd, timeout=600)
        files = [p for p in tmp.iterdir() if p.is_file() and p.stat().st_size > 0]
        if not files:
            raise ValueError(friendly_err(r.stderr) if kind != "subtitle" else "这个视频没有字幕")
        return tmp, max(files, key=lambda p: p.stat().st_size)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True); raise

def extract_upload(data, filename, kind):
    tmp = Path(tempfile.mkdtemp(prefix="vextract-up-"))
    try:
        src = tmp / ("input" + (Path(filename).suffix[:10] or ".mp4"))
        src.write_bytes(data)
        if kind == "audio":
            dst = tmp / "audio.mp3"
            cmd = [FFMPEG, "-y", "-i", str(src), "-vn", "-codec:a", "libmp3lame", "-q:a", "2", str(dst)]
        else:
            dst = tmp / "cover.jpg"
            cmd = [FFMPEG, "-y", "-ss", "1", "-i", str(src), "-frames:v", "1", "-q:v", "2", str(dst)]
        r = run(cmd, timeout=300)
        if not dst.exists() or dst.stat().st_size == 0:
            raise ValueError("提取失败，这个文件可能没有音频或不是视频")
        return tmp, dst
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True); raise

def parse_multipart(body, content_type):
    m = re.search(r'boundary=(.+)$', content_type or "")
    if not m: raise ValueError("上传格式不对")
    boundary = m.group(1).strip().strip('"').encode()
    fields = {}
    for part in body.split(b"--" + boundary):
        if b"\r\n\r\n" not in part: continue
        head, data = part.split(b"\r\n\r\n", 1)
        data = data.rstrip(b"\r\n-")
        name = re.search(rb'name="([^"]+)"', head)
        fname = re.search(rb'filename="([^"]*)"', head)
        if name:
            fields[name.group(1).decode()] = (fname.group(1).decode() if fname else None, data)
    return fields

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send_json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b))); self.end_headers()
        self.wfile.write(b)
    def send_file(self, path, download_name):
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition",
            f"attachment; filename*=UTF-8''{__import__('urllib.parse',fromlist=['quote']).quote(download_name)}")
        self.send_header("Content-Length", str(len(data))); self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if self.path in ("/", "/index.html"):
            b = (ROOT / "static/index.html").read_bytes()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        elif self.path == "/health":
            self.send_json({"ok": True, "yt_dlp": Path(YTDLP).exists() or bool(shutil.which("yt-dlp")),
                            "ffmpeg": bool(shutil.which("ffmpeg"))})
        else:
            self.send_json({"ok": False, "error": "页面不存在"}, 404)
    def do_POST(self):
        ip = self.client_address[0]
        if not rate_ok(ip):
            return self.send_json({"ok": False, "error": "操作太频繁，歇一分钟再试"}, 429)
        length = int(self.headers.get("Content-Length") or 0)
        if length > (MAX_UPLOAD_MB + 10) * 1024 * 1024:
            return self.send_json({"ok": False, "error": f"文件太大，上限 {MAX_UPLOAD_MB}MB"}, 413)
        body = self.rfile.read(length) if length else b""
        tmp = None
        try:
            if self.path == "/api/parse":
                url = check_url(json.loads(body or b"{}").get("url", ""))
                with JOB: info = parse_url(url)
                if info.get("duration") and info["duration"] > MAX_DURATION:
                    return self.send_json({"ok": False, "error": f"视频太长，上限 {MAX_DURATION//60} 分钟"}, 400)
                self.send_json({"ok": True, **info})
            elif self.path == "/api/download":
                req = json.loads(body or b"{}")
                url = check_url(req.get("url", ""))
                kind = req.get("kind", "video")
                height = req.get("height")
                height = int(height) if str(height).isdigit() else None
                with JOB: tmp, f = download(url, kind, height)
                ext = f.suffix or ".mp4"
                self.send_file(f, clean_name(req.get("title")) + ext)
            elif self.path == "/api/upload":
                fields = parse_multipart(body, self.headers.get("Content-Type", ""))
                fname, data = fields.get("file", (None, b""))
                kind = fields.get("kind", (None, b"audio"))[1].decode(errors="ignore")
                if not data: raise ValueError("没收到文件")
                with JOB: tmp, f = extract_upload(data, fname or "video.mp4", kind)
                self.send_file(f, clean_name(Path(fname or "video").stem) + f.suffix)
            else:
                self.send_json({"ok": False, "error": "接口不存在"}, 404)
        except ValueError as e:
            self.send_json({"ok": False, "error": str(e)}, 400)
        except subprocess.TimeoutExpired:
            self.send_json({"ok": False, "error": "处理超时，视频可能太大，换个短一点的"}, 504)
        except Exception:
            self.send_json({"ok": False, "error": "服务器忙，稍后再试"}, 500)
        finally:
            if tmp: shutil.rmtree(tmp, ignore_errors=True)

if __name__ == "__main__":
    print(f"视频提取工具 http://0.0.0.0:{PORT} yt-dlp={YTDLP}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
