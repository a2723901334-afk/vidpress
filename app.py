# -*- coding: utf-8 -*-
"""影压 VidPress —— 本地视频压缩工具（后端，纯标准库实现）"""
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

BASE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(BASE, "cache")
THUMBS = os.path.join(CACHE, "thumbs")
OUTDIR_DEFAULT = os.path.join(BASE, "压缩结果")
OUT_SCOPES = [OUTDIR_DEFAULT]
HOST = "127.0.0.1"
PORT = 8787
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
LONG_EDGE_CHOICES = (0, 3840, 2560, 1920, 1280, 854, 640)


def ensure_dirs():
    for d in (CACHE, THUMBS, OUTDIR_DEFAULT):
        os.makedirs(d, exist_ok=True)


def find_bin(name):
    for cand in (os.path.join(BASE, "ffmpeg", "bin", name + ".exe"),
                 os.path.join(BASE, "ffmpeg", name + ".exe")):
        if os.path.isfile(cand):
            return cand
    return shutil.which(name) or ""


FFMPEG = find_bin("ffmpeg")
FFPROBE = find_bin("ffprobe")

ENCODERS = {"libx264": False, "libx265": False, "libsvtav1": False, "libaom-av1": False,
            "h264_nvenc": False, "hevc_nvenc": False,
            "h264_qsv": False, "hevc_qsv": False,
            "h264_amf": False, "hevc_amf": False}

VERSION = {"ffmpeg": ""}


def hw_encode_ok(name):
    """用一小段测试画面验证显卡编码器是否真的能用"""
    try:
        r = subprocess.run(
            [FFMPEG, "-hide_banner", "-v", "error", "-f", "lavfi",
             "-i", "testsrc2=size=640x360:rate=10", "-frames:v", "8",
             "-c:v", name, "-f", "null", "-"],
            capture_output=True, timeout=20, creationflags=NO_WINDOW)
        return r.returncode == 0
    except Exception:
        return False


def detect_engine():
    if not FFMPEG:
        return
    try:
        out = subprocess.run([FFMPEG, "-hide_banner", "-encoders"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=25,
                             creationflags=NO_WINDOW).stdout or ""
        for key in list(ENCODERS):
            listed = re.search(r"\s" + re.escape(key) + r"\s", out) is not None
            ENCODERS[key] = listed
        # 硬件编码器光“编译进来了”不算能用，还要实际跑一次小样确认显卡在位
        for key in ("h264_nvenc", "hevc_nvenc", "h264_qsv", "hevc_qsv",
                    "h264_amf", "hevc_amf"):
            if ENCODERS.get(key):
                ENCODERS[key] = hw_encode_ok(key)
    except Exception:
        pass
    try:
        out = subprocess.run([FFMPEG, "-hide_banner", "-version"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=15,
                             creationflags=NO_WINDOW).stdout or ""
        first = out.splitlines()[0] if out else ""
        VERSION["ffmpeg"] = first.replace("ffmpeg version ", "").split(" Copyright")[0][:60]
    except Exception:
        pass


# ---------------------------------------------------------------- 任务管理

JOBS = {}
JOB_ORDER = []
JOB_LOCK = threading.RLock()
WORK_QUEUE = queue.Queue()


def public_job(j):
    keys = ("id", "name", "size", "duration", "width", "height", "fps",
            "vcodec", "status", "percent", "speed", "outSize", "outName",
            "outPath", "error", "eta", "bigger", "hwUsed", "note",
            "stage", "stageTotal", "copied")
    d = {}
    for k in keys:
        d[k] = j.get(k)
    return d


def parse_rate(s):
    try:
        if not s:
            return 0.0
        if "/" in str(s):
            a, b = str(s).split("/")[:2]
            return float(a) / float(b) if float(b) else 0.0
        return float(s)
    except Exception:
        return 0.0


def probe(path):
    info = {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0,
            "vcodec": "", "acodec": "", "bitrate": 0, "audioKbps": 0}
    if not FFPROBE:
        return info
    try:
        out = subprocess.run([FFPROBE, "-v", "error", "-print_format", "json",
                              "-show_format", "-show_streams", path],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=60,
                             creationflags=NO_WINDOW).stdout
        data = json.loads(out or "{}")
    except Exception:
        return info
    fmt = data.get("format") or {}
    info["duration"] = float(fmt.get("duration") or 0)
    try:
        info["bitrate"] = int(float(fmt.get("bit_rate") or 0))
    except Exception:
        info["bitrate"] = 0
    for s in data.get("streams") or []:
        if s.get("codec_type") == "video" and not info["vcodec"]:
            info["vcodec"] = s.get("codec_name") or ""
            info["width"] = int(s.get("width") or 0)
            info["height"] = int(s.get("height") or 0)
            info["fps"] = parse_rate(s.get("avg_frame_rate")) or parse_rate(s.get("r_frame_rate"))
            # 旋转元数据：手机上竖拍常见，宽高会颠倒
            rot = 0
            for sd in s.get("side_data_list") or []:
                if "rotation" in sd:
                    try:
                        rot = abs(int(float(sd["rotation"])))
                    except Exception:
                        rot = 0
            if rot in (90, 270) and info["width"] and info["height"]:
                info["width"], info["height"] = info["height"], info["width"]
        elif s.get("codec_type") == "audio" and not info["acodec"]:
            info["acodec"] = s.get("codec_name") or ""
            try:
                info["audioKbps"] = int(float(s.get("bit_rate") or 0) / 1000)
            except Exception:
                info["audioKbps"] = 0
    if not info["duration"] and info["bitrate"] and os.path.getsize(path):
        info["duration"] = os.path.getsize(path) * 8 / info["bitrate"]
    return info


def make_thumb(job_id, path, duration):
    dst = os.path.join(THUMBS, job_id + ".jpg")
    if not FFMPEG:
        return
    ss = max(0.5, min(duration * 0.18, 30)) if duration else 0.5
    cmds = [
        [FFMPEG, "-y", "-ss", "%.2f" % ss, "-i", path, "-frames:v", "1",
         "-vf", "scale=360:-2", "-q:v", "4", dst],
        [FFMPEG, "-y", "-i", path, "-frames:v", "1",
         "-vf", "scale=360:-2", "-q:v", "5", dst],
    ]
    for cmd in cmds:
        try:
            subprocess.run(cmd, capture_output=True, timeout=40, creationflags=NO_WINDOW)
            if os.path.isfile(dst) and os.path.getsize(dst) > 0:
                return
        except Exception:
            continue


def safe_name(name, fallback="video"):
    name = os.path.basename(name or "") or fallback
    # 个别客户端会把中文名按 GBK 传上来，这里顺手纠正一下
    try:
        if any(0x80 <= ord(ch) <= 0xFF for ch in name):
            name = name.encode("latin-1", "strict").decode("gbk", "strict")
    except Exception:
        pass
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip() or fallback
    return name[:180]


def unique_path(path):
    if not os.path.exists(path):
        return path
    root, ext = os.path.splitext(path)
    i = 2
    while os.path.exists("%s(%d)%s" % (root, i, ext)):
        i += 1
    return "%s(%d)%s" % (root, i, ext)


def video_filter(job, s):
    vf = []
    le = int(s.get("longEdge") or 0)
    w, h = job.get("width") or 0, job.get("height") or 0
    if le and max(w, h) > le + 2:
        if w >= h:
            vf.append("scale=%d:-2" % le)
        else:
            vf.append("scale=-2:%d" % le)
    cap = float(s.get("fpsCap") or 0)
    src_fps = job.get("fps") or 0
    if cap and src_fps > cap + 0.05:
        vf.append("fps=%g" % cap)
    return vf


def pick_encoder(codec, hw):
    """返回 (编码器名, 是否硬件, 附加参数)"""
    if codec == "x265":
        if hw and ENCODERS.get("hevc_nvenc"):
            return "hevc_nvenc", True, []
        if hw and ENCODERS.get("hevc_qsv"):
            return "hevc_qsv", True, []
        return "libx265", False, ["-tag:v", "hvc1", "-x265-params", "log-level=error"]
    if codec == "av1":
        if ENCODERS.get("libsvtav1"):
            return "libsvtav1", False, []
        if ENCODERS.get("libaom-av1"):
            return "libaom-av1", False, ["-cpu-used", "6", "-row-mt", "1"]
        if ENCODERS.get("libx265"):
            return "libx265", False, ["-tag:v", "hvc1", "-x265-params", "log-level=error"]
        return "libx264", False, []
    if hw and ENCODERS.get("h264_nvenc"):
        return "h264_nvenc", True, []
    if hw and ENCODERS.get("h264_qsv"):
        return "h264_qsv", True, []
    return "libx264", False, []


def audio_kbps(s, job):
    a = s.get("audio") or "128"
    if a == "none":
        return 0
    if a == "copy":
        return int(job.get("audioKbps") or 128)
    try:
        return int(re.sub(r"[^0-9]", "", a) or 128)
    except Exception:
        return 128


def audio_args(s):
    audio = s.get("audio") or "128"
    if audio == "none":
        return ["-an"]
    if audio == "copy":
        return ["-c:a", "copy"]
    kbps = re.sub(r"[^0-9]", "", audio) or "128"
    return ["-c:a", "aac", "-b:a", kbps + "k", "-ac", "2"]


def encoder_args(enc, is_hw, crf=None, kbps=None, pass_no=0, passlog=None):
    a = ["-c:v", enc]
    if enc in ("h264_nvenc", "hevc_nvenc"):
        a += ["-preset", "p5"]
        if kbps:
            a += ["-rc", "vbr", "-b:v", "%dk" % kbps,
                  "-maxrate", "%dk" % int(kbps * 1.4), "-bufsize", "%dk" % (kbps * 2)]
        else:
            a += ["-rc", "constqp", "-qp", str(min(51, crf + 1))]
    elif enc in ("h264_qsv", "hevc_qsv"):
        if kbps:
            a += ["-b:v", "%dk" % kbps, "-maxrate", "%dk" % int(kbps * 1.4)]
        else:
            a += ["-global_quality", str(crf)]
    elif enc in ("libx264", "libx265"):
        a += ["-preset", "medium"]
        if kbps:
            a += ["-b:v", "%dk" % kbps]
            if not pass_no:
                a += ["-maxrate", "%dk" % int(kbps * 1.4), "-bufsize", "%dk" % (kbps * 2)]
        else:
            a += ["-crf", str(crf)]
        if pass_no:
            a += ["-pass", str(pass_no), "-passlogfile", passlog]
    elif enc == "libsvtav1":
        a += ["-preset", "6"]
        a += (["-b:v", "%dk" % kbps] if kbps else ["-crf", str(crf)])
    else:  # libaom-av1
        if kbps:
            a += ["-b:v", "%dk" % kbps]
        else:
            a += ["-crf", str(crf), "-b:v", "0"]
    return a


def build_plan(job, s):
    """返回 {stages:[(cmd, 起点%, 终点%)], hwUsed, note, copy}"""
    src, dst = job["src"], job["dst"]
    vf = video_filter(job, s)
    codec = s.get("codec") or "x264"
    crf = max(4, min(51, int(s.get("crf") or 23)))
    enc, is_hw, extra = pick_encoder(codec, bool(s.get("hw")))
    mode = s.get("mode") or "crf"
    note = ""
    kbps = None
    two_pass = False

    if mode == "target":
        try:
            target = float(s.get("targetMB") or 0) * 1024 * 1024
        except Exception:
            target = 0
        dur = job.get("duration") or 0
        src_size = job.get("size") or 0
        if target <= 0 or dur <= 0:
            note = "目标体积无法计算，已改用画质模式"
            mode = "crf"
        elif src_size and target >= src_size * 0.97:
            return {"stages": [], "hwUsed": False, "copy": True, "passlog": None,
                    "note": "原片本来就没超过目标体积，已保留原画质"}
        else:
            ab = audio_kbps(s, job)
            bits = target * 8 * 0.96 - ab * 1000 * dur
            kbps = max(60, int(bits / dur / 1000))
            if kbps <= 150:
                note = "目标体积偏小，已降到最低可行码率 %d kbps" % kbps
            two_pass = enc in ("libx264", "libx265") and not is_hw

    passlog = os.path.join(CACHE, "pass_" + job["id"]) if two_pass else None
    base = [FFMPEG, "-hide_banner", "-y", "-i", src]
    tail_common = ["-pix_fmt", "yuv420p"]
    if vf:
        tail_common += ["-vf", ",".join(vf)]

    def vargs(pass_no=0):
        return encoder_args(enc, is_hw, crf=crf, kbps=kbps,
                            pass_no=pass_no, passlog=passlog) + list(extra)

    prog = ["-progress", "pipe:1", "-nostats", "-threads", "0"]
    stages = []
    if two_pass:
        p1 = base + vargs(1) + tail_common + ["-an", "-sn", "-dn", "-f", "null"] + prog + ["-"]
        p2 = (base + vargs(2) + tail_common + audio_args(s) +
              ["-sn", "-dn", "-map_metadata", "0", "-movflags", "+faststart"] + prog + [dst])
        stages.append((p1, 0.0, 45.0))
        stages.append((p2, 45.0, 100.0))
    else:
        cmd = (base + vargs(0) + tail_common + audio_args(s) +
               ["-sn", "-dn", "-map_metadata", "0", "-movflags", "+faststart"] + prog + [dst])
        stages.append((cmd, 0.0, 100.0))
    return {"stages": stages, "hwUsed": is_hw, "note": note, "copy": False, "passlog": passlog}


def finish_job(job, out_size):
    with JOB_LOCK:
        job["outSize"] = out_size
        job["percent"] = 100.0
        job["eta"] = 0
        job["bigger"] = out_size > (job.get("size") or 0) - 1024
        job["status"] = "done"
        job["finished"] = time.time()


def run_job(job_id):
    needs_copy = False
    passlog = None
    stages = []
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        if job.get("_cancel"):
            job["status"] = "canceled"
            return
        job["status"] = "running"
        job["percent"] = 0.0
        job["started"] = time.time()
        job["error"] = None
        job["note"] = ""
        s = dict(job["settings"])
        try:
            plan = build_plan(job, s)
        except Exception as e:
            job["status"] = "error"
            job["error"] = "参数生成失败：%s" % e
            return
        job["hwUsed"] = plan["hwUsed"]
        if plan["note"]:
            job["note"] = plan["note"]
        passlog = plan.get("passlog")
        if plan["copy"]:
            needs_copy = True
        else:
            stages = plan["stages"]
            job["cmd"] = " ; ".join(subprocess.list2cmdline(c[0]) for c in stages)

    if needs_copy:
        try:
            shutil.copy2(job["src"], job["dst"])
        except Exception as e:
            with JOB_LOCK:
                job["status"] = "error"
                job["error"] = "复制失败：%s" % e
            return
        with JOB_LOCK:
            job["copied"] = True
        finish_job(job, os.path.getsize(job["dst"]) if os.path.exists(job["dst"]) else 0)
        return

    duration = job.get("duration") or 0
    tail = []
    proc = None
    try:
        for idx, (cmd, f0, f1) in enumerate(stages):
            with JOB_LOCK:
                if job.get("_cancel"):
                    job["status"] = "canceled"
                    return
            if passlog and idx > 0:
                # 本机 ffmpeg 第二遍读取 <passlog>-1.log，而第一遍写出 <passlog>-0.log，
                # 直接把统计文件补一份对应后缀，避免 pass-2 打不开日志。
                try:
                    d = os.path.dirname(passlog)
                    b = os.path.basename(passlog)
                    for f in os.listdir(d):
                        if f.startswith(b + "-0"):
                            src_f = os.path.join(d, f)
                            dst_f = os.path.join(d, b + "-1" + f[len(b + "-0"):])
                            if not os.path.exists(dst_f):
                                shutil.copy2(src_f, dst_f)
                except Exception:
                    pass
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT,
                                    creationflags=NO_WINDOW)
            with JOB_LOCK:
                job["_proc"] = proc
                job["stage"] = idx + 1
                job["stageTotal"] = len(stages)
            for raw in proc.stdout:
                text = raw.decode("utf-8", "replace").strip()
                if not text:
                    continue
                if "=" in text:
                    k, v = text.split("=", 1)
                    if k == "out_time_us" and duration:
                        try:
                            us = float(v)
                            inner = min(99.9, us / 1e6 / duration * 100.0)
                            overall = f0 + inner * (f1 - f0) / 100.0
                            with JOB_LOCK:
                                job["percent"] = max(job.get("percent") or 0, min(99.4, overall))
                                el = time.time() - (job.get("started") or time.time())
                                if overall > 1:
                                    job["eta"] = max(0, el / overall * (100 - overall))
                        except Exception:
                            pass
                    elif k == "speed":
                        with JOB_LOCK:
                            job["speed"] = v.strip()
                    elif k == "total_size":
                        try:
                            with JOB_LOCK:
                                job["outSize"] = int(v)
                        except Exception:
                            pass
                else:
                    tail.append(text)
                    if len(tail) > 40:
                        tail.pop(0)
            code = proc.wait()
            with JOB_LOCK:
                job["_proc"] = None
                cancelled = job.get("_cancel")
            if cancelled:
                job["status"] = "canceled"
                try:
                    if os.path.exists(job["dst"]):
                        os.remove(job["dst"])
                except Exception:
                    pass
                return
            if code != 0:
                err = "\n".join(tail[-6:]) or ("ffmpeg 退出码 %s" % code)
                job["status"] = "error"
                job["error"] = err[-1200:]
                return
        if not os.path.exists(job["dst"]):
            job["status"] = "error"
            job["error"] = "没有生成输出文件"
            return
        finish_job(job, os.path.getsize(job["dst"]))
    except Exception as e:
        with JOB_LOCK:
            job["status"] = "error"
            job["error"] = "运行失败：%s" % e
    finally:
        if proc is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
        with JOB_LOCK:
            job["_proc"] = None
        if passlog:
            d = os.path.dirname(passlog)
            for f in os.listdir(d):
                if f.startswith(os.path.basename(passlog)):
                    try:
                        os.remove(os.path.join(d, f))
                    except Exception:
                        pass

def worker():
    while True:
        jid = WORK_QUEUE.get()
        try:
            run_job(jid)
        except Exception:
            try:
                import traceback
                with open(os.path.join(CACHE, "worker.log"), "a", encoding="utf-8") as f:
                    f.write("%s %s\n%s\n" % (time.strftime("%H:%M:%S"), jid, traceback.format_exc()))
            except Exception:
                pass
            with JOB_LOCK:
                j = JOBS.get(jid)
                if j and j.get("status") == "running":
                    j["status"] = "error"
                    j["error"] = "内部错误，详见 cache\\worker.log"


# ---------------------------------------------------------------- HTTP 服务

MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".jpg": "image/jpeg", ".png": "image/png",
        ".svg": "image/svg+xml", ".ico": "image/x-icon"}


class Handler(BaseHTTPRequestHandler):
    server_version = "VidPress/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # ---------- 基础发送
    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, data, ctype, code=200, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, path, ctype="application/octet-stream", download_name=None):
        if not os.path.isfile(path):
            self.send_json({"ok": False, "error": "文件不存在"}, 404)
            return
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Accept-Ranges", "bytes")
        if download_name:
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''%s" % quote(download_name))
        self.end_headers()
        with open(path, "rb") as f:
            while True:
                buf = f.read(1024 * 1024)
                if not buf:
                    break
                try:
                    self.wfile.write(buf)
                except Exception:
                    return

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 4 * 1024 * 1024:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def in_scope(self, path):
        p = os.path.abspath(path)
        for root in [OUTDIR_DEFAULT, CACHE] + OUT_SCOPES:
            root = os.path.abspath(root)
            if p.startswith(root + os.sep) or p == root:
                return True
        return False

    # ---------- GET
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path
        if path in ("/", "/index.html"):
            ui = os.path.join(BASE, "ui.html")
            if not os.path.isfile(ui):
                self.send_json({"ok": False, "error": "缺少 ui.html"}, 500)
                return
            with open(ui, "rb") as f:
                self.send_bytes(f.read(), MIME[".html"])
            return
        if path == "/api/info":
            self.send_json({
                "ok": True,
                "ready": bool(FFMPEG),
                "ffmpeg": FFMPEG,
                "version": VERSION.get("ffmpeg", ""),
                "encoders": ENCODERS,
                "hw": bool(ENCODERS.get("h264_nvenc") or ENCODERS.get("hevc_nvenc")
                           or ENCODERS.get("h264_qsv") or ENCODERS.get("hevc_qsv")
                           or ENCODERS.get("h264_amf") or ENCODERS.get("hevc_amf")),
                "outDir": OUTDIR_DEFAULT,
                "longEdges": LONG_EDGE_CHOICES,
                "pid": os.getpid(),
            })
            return
        if path == "/api/jobs":
            with JOB_LOCK:
                jobs = [public_job(JOBS[j]) for j in JOB_ORDER if j in JOBS]
            self.send_json({"ok": True, "jobs": jobs, "outDir": OUTDIR_DEFAULT})
            return
        if path == "/api/thumb":
            jid = (q.get("id") or [""])[0]
            safe = re.sub(r"[^a-f0-9]", "", jid)
            p = os.path.join(THUMBS, safe + ".jpg")
            self.send_file(p, "image/jpeg")
            return
        if path == "/api/file":
            p = (q.get("path") or [""])[0]
            if p and self.in_scope(p):
                self.send_file(p, "video/mp4", os.path.basename(p))
            else:
                self.send_json({"ok": False, "error": "越界路径"}, 403)
            return
        if path == "/api/zip":
            self.send_json(self.build_zip())
            return
        self.send_json({"ok": False, "error": "not found"}, 404)

    # ---------- POST
    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path
        if path == "/api/upload":
            self.handle_upload(q)
            return
        if path == "/api/zip":
            self.read_json()
            self.send_json(self.build_zip())
            return
        data = self.read_json()
        if path == "/api/start":
            ids = data.get("ids") or []
            settings = data.get("settings") or {}
            outdir = data.get("outDir") or OUTDIR_DEFAULT
            outdir = os.path.abspath(outdir)
            try:
                os.makedirs(outdir, exist_ok=True)
            except Exception as e:
                self.send_json({"ok": False, "error": "输出目录不可用：%s" % e}, 400)
                return
            if outdir not in OUT_SCOPES:
                OUT_SCOPES.append(outdir)
            started = []
            with JOB_LOCK:
                for jid in ids:
                    j = JOBS.get(jid)
                    if not j or j.get("status") in ("running", "queued"):
                        continue
                    if j.get("status") in ("done", "error", "canceled"):
                        if j.get("_proc"):
                            continue
                    j["settings"] = settings
                    j["_cancel"] = False
                    j["_proc"] = None
                    base, _ = os.path.splitext(j.get("name") or "video")
                    ext = ".mkv" if settings.get("container") == "mkv" else ".mp4"
                    j["dst"] = unique_path(os.path.join(outdir, "%s_压缩%s" % (base, ext)))
                    j["outName"] = os.path.basename(j["dst"])
                    j["outPath"] = j["dst"]
                    j["status"] = "queued"
                    j["percent"] = 0.0
                    j["outSize"] = 0
                    j["error"] = None
                    j["note"] = ""
                    j["copied"] = False
                    j["hwUsed"] = False
                    j["stage"] = 0
                    j["stageTotal"] = None
                    j["eta"] = 0
                    j["bigger"] = False
                    started.append(jid)
                    WORK_QUEUE.put(jid)
            self.send_json({"ok": True, "started": started, "outDir": outdir})
            return
        if path == "/api/cancel":
            jid = data.get("id")
            with JOB_LOCK:
                j = JOBS.get(jid)
                if j:
                    j["_cancel"] = True
                    p = j.get("_proc")
                    if p is not None:
                        try:
                            p.kill()
                        except Exception:
                            pass
                    elif j.get("status") == "queued":
                        j["status"] = "canceled"
            self.send_json({"ok": True})
            return
        if path == "/api/remove":
            jid = data.get("id")
            with JOB_LOCK:
                j = JOBS.pop(jid, None)
                if jid in JOB_ORDER:
                    JOB_ORDER.remove(jid)
            if j:
                for p in (j.get("src"), os.path.join(THUMBS, jid + ".jpg")):
                    try:
                        if p and os.path.isfile(p):
                            os.remove(p)
                    except Exception:
                        pass
            self.send_json({"ok": True})
            return
        if path == "/api/clear":
            with JOB_LOCK:
                ids = list(JOB_ORDER)
            removed = 0
            for jid in ids:
                with JOB_LOCK:
                    j = JOBS.get(jid)
                    running = j and j.get("status") in ("running", "queued")
                if running:
                    continue
                with JOB_LOCK:
                    j = JOBS.pop(jid, None)
                    if jid in JOB_ORDER:
                        JOB_ORDER.remove(jid)
                if j:
                    removed += 1
                    for p in (j.get("src"), os.path.join(THUMBS, jid + ".jpg")):
                        try:
                            if p and os.path.isfile(p):
                                os.remove(p)
                        except Exception:
                            pass
            self.send_json({"ok": True, "removed": removed})
            return
        if path == "/api/pickdir":
            chosen = pick_dir()
            if chosen and chosen not in OUT_SCOPES:
                OUT_SCOPES.append(chosen)
            self.send_json({"ok": True, "path": chosen})
            return
        if path == "/api/reveal":
            target = data.get("path") or OUTDIR_DEFAULT
            try:
                if os.path.isdir(target):
                    os.startfile(target)
                elif os.path.isfile(target):
                    subprocess.Popen(["explorer", "/select,", target])
                else:
                    os.startfile(OUTDIR_DEFAULT)
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, 500)
                return
            self.send_json({"ok": True})
            return
        if path == "/api/quit":
            self.send_json({"ok": True})
            threading.Timer(0.6, lambda: os._exit(0)).start()
            return
        self.send_json({"ok": False, "error": "not found"}, 404)

    # ---------- 上传
    def handle_upload(self, q):
        name = (q.get("name") or ["video.mp4"])[0]
        name = safe_name(name)
        size = 0
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except Exception:
            size = 0
        jid = uuid.uuid4().hex
        ext = os.path.splitext(name)[1].lower() or ".mp4"
        src = os.path.join(CACHE, jid + ext)
        left = size
        try:
            with open(src, "wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(1024 * 1024, left))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
        except Exception as e:
            self.send_json({"ok": False, "error": "保存失败：%s" % e}, 500)
            return
        if not os.path.isfile(src) or os.path.getsize(src) == 0:
            self.send_json({"ok": False, "error": "空文件"}, 400)
            return
        info = probe(src)
        job = {
            "id": jid, "name": name, "src": src, "size": os.path.getsize(src),
            "duration": info["duration"], "width": info["width"],
            "height": info["height"], "fps": info["fps"],
            "vcodec": info["vcodec"], "acodec": info["acodec"],
            "audioKbps": info["audioKbps"],
            "status": "ready", "percent": 0.0, "speed": "",
            "outSize": 0, "outName": "", "outPath": "", "error": None,
            "eta": 0, "bigger": False, "hwUsed": False, "note": "",
            "created": time.time(),
        }
        with JOB_LOCK:
            JOBS[jid] = job
            JOB_ORDER.append(jid)
        try:
            make_thumb(jid, src, info["duration"])
        except Exception:
            pass
        self.send_json({"ok": True, "job": public_job(job)})

    def build_zip(self):
        with JOB_LOCK:
            files = []
            for jid in JOB_ORDER:
                j = JOBS.get(jid)
                if j and j.get("status") == "done" and j.get("outPath") and os.path.isfile(j["outPath"]):
                    files.append(j["outPath"])
        if not files:
            return {"ok": False, "error": "还没有压缩完成的文件"}
        name = "影压结果_%s.zip" % time.strftime("%Y%m%d_%H%M")
        zp = os.path.join(CACHE, "zip_" + uuid.uuid4().hex[:8] + ".zip")
        try:
            with zipfile.ZipFile(zp, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
                for f in files:
                    z.write(f, os.path.basename(f))
        except Exception as e:
            return {"ok": False, "error": "打包失败：%s" % e}
        return {"ok": True, "path": zp, "name": name, "count": len(files)}


def pick_dir():
    """用 PowerShell 弹出选择文件夹对话框，返回用户选择的路径"""
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$f=New-Object System.Windows.Forms.FolderBrowserDialog;"
        "$f.Description='选择压缩后视频的保存位置';"
        "$f.ShowNewFolderButton=$true;"
        "if($f.ShowDialog() -eq 'OK'){[Console]::Out.Write($f.SelectedPath)}"
    )
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=180,
                             creationflags=NO_WINDOW).stdout
        return (out or "").strip()
    except Exception:
        return ""


def port_open(host, port):
    s = socket.socket()
    s.settimeout(0.6)
    try:
        s.connect((host, port))
        return True
    except Exception:
        return False
    finally:
        s.close()


def main():
    ensure_dirs()
    if port_open(HOST, PORT):
        print("影压已在运行： http://%s:%d/" % (HOST, PORT))
        return
    detect_engine()
    t = threading.Thread(target=worker, daemon=True)
    t.start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    print("影压 VidPress 已启动： http://%s:%d/" % (HOST, PORT))
    print("ffmpeg：%s" % (FFMPEG or "未找到（请把 ffmpeg.exe 放到 ffmpeg\\bin 目录）"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
