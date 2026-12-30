import argparse
import csv
import io
import json
import os
import re
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

DEFAULT_PORT = 3137
HOST = "127.0.0.1"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")

LOCK = threading.RLock()

# ---------------- 数据模型（内存 + 预留同步元数据） ----------------

def now_iso():
    return datetime.now().isoformat(timespec="seconds")

def today_str():
    return date.today().isoformat()

def new_meta():
    return {"user_id": "guest", "device_id": "local", "updated_at": now_iso(), "conflict": False}

STATE = {
    "books": {},          # book_id -> book
    "words": {},          # word_id -> word
    "events": [],         # 统一学习事件
    "wrong": {},          # word_id -> wrong entry
    "settings": {"exam_date": (date.today() + timedelta(days=90)).isoformat(), "daily_new": 20},
    "plans": {},          # date -> {"new": [word_id], "review": [word_id]}
    "retest": [],         # 重测队列 word_id 列表
    "schema_version": 1,
}

# ---------------- 间隔重复（简化 SM-2 阶梯） ----------------
INTERVALS = [1, 2, 4, 7, 15, 30]
STATUS_NEW = "new"
STATUS_LEARNING = "learning"
STATUS_REVIEWING = "reviewing"
STATUS_MASTERED = "mastered"

def next_review(word, correct):
    """根据答题结果更新单词复习状态，返回 (status, next_date, interval_index)。"""
    idx = word.get("interval_index", 0)
    if correct:
        idx = min(idx + 1, len(INTERVALS) - 1)
        status = STATUS_MASTERED if idx >= len(INTERVALS) - 1 else (STATUS_REVIEWING if idx >= 2 else STATUS_LEARNING)
    else:
        idx = 0
        status = STATUS_LEARNING
    days = INTERVALS[idx]
    nd = (date.today() + timedelta(days=days)).isoformat()
    return status, nd, idx

# ---------------- 工具 ----------------

def err(code, msg, status=400):
    return status, {"ok": False, "code": code, "error": msg}

def ok(data, status=200):
    return status, {"ok": True, **data}

def normalize_answer(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())

def check_spelling(word, answer):
    ans = normalize_answer(answer)
    if not ans:
        return False
    targets = [normalize_answer(word["word"])]
    for m in re.split(r"[;；,，/]", word.get("meaning", "")):
        m = normalize_answer(m)
        if m:
            targets.append(m)
    return ans in targets

def add_event(word_id, kind, correct, extra=None):
    ev = {
        "id": uuid.uuid4().hex,
        "word_id": word_id,
        "kind": kind,  # study / review / spelling
        "correct": bool(correct),
        "ts": now_iso(),
        "date": today_str(),
        "meta": new_meta(),
    }
    if extra:
        ev.update(extra)
    STATE["events"].append(ev)
    return ev

def update_wrong(word_id, source):
    w = STATE["words"].get(word_id)
    if not w:
        return
    entry = STATE["wrong"].get(word_id)
    if entry is None:
        entry = {"word_id": word_id, "word": w["word"], "count": 0, "last_time": None, "sources": [], "history": [], "meta": new_meta()}
        STATE["wrong"][word_id] = entry
    entry["count"] += 1
    entry["last_time"] = now_iso()
    if source not in entry["sources"]:
        entry["sources"].append(source)
    entry["history"].append({"time": entry["last_time"], "source": source})
    entry["history"] = entry["history"][-10:]
    entry["meta"]["updated_at"] = now_iso()

def remove_wrong(word_id):
    STATE["wrong"].pop(word_id, None)

def apply_answer(word_id, kind, correct, answer=None):
    w = STATE["words"].get(word_id)
    if not w:
        return None
    status, nd, idx = next_review(w, correct)
    w["status"] = status
    w["next_review"] = nd
    w["interval_index"] = idx
    w["meta"]["updated_at"] = now_iso()
    add_event(word_id, kind, correct, {"answer": answer} if answer is not None else None)
    if correct:
        if word_id in STATE["retest"]:
            STATE["retest"].remove(word_id)
        if kind in ("spelling", "review") and word_id in STATE["wrong"]:
            remove_wrong(word_id)
    else:
        update_wrong(word_id, kind)
        if word_id not in STATE["retest"]:
            STATE["retest"].append(word_id)
    return w

# ---------------- 计划生成 ----------------

def rebuild_plans():
    """以今天为分界：历史日期只读保留，未来日期按新参数重建。"""
    today = date.today()
    exam = date.fromisoformat(STATE["settings"]["exam_date"])
    daily_new = int(STATE["settings"]["daily_new"])
    # 保留历史
    for d in list(STATE["plans"].keys()):
        if d < today.isoformat():
            continue
        STATE["plans"].pop(d, None)
    # 已学单词不重复计入新词
    learned = {wid for wid, w in STATE["words"].items() if w.get("status") != STATUS_NEW}
    new_pool = [wid for wid, w in STATE["words"].items() if wid not in learned]
    new_pool.sort(key=lambda x: STATE["words"][x]["word"].lower())
    # 待复习单词按 next_review 排期
    review_map = {}
    for wid, w in STATE["words"].items():
        if w.get("status") in (STATUS_LEARNING, STATUS_REVIEWING) and w.get("next_review"):
            review_map.setdefault(w["next_review"], []).append(wid)
    cur = today
    idx = 0
    while cur <= exam:
        ds = cur.isoformat()
        plan = STATE["plans"].get(ds, {"new": [], "review": []})
        if ds >= today.isoformat():
            plan["new"] = new_pool[idx: idx + daily_new]
            idx += daily_new
            plan["review"] = review_map.get(ds, [])
        STATE["plans"][ds] = plan
        cur += timedelta(days=1)
    return STATE["plans"]

def plan_preview(exam_date, daily_new):
    today = date.today()
    exam = date.fromisoformat(exam_date)
    learned = {wid for wid, w in STATE["words"].items() if w.get("status") != STATUS_NEW}
    new_pool = [wid for wid, w in STATE["words"].items() if wid not in learned]
    days = max((exam - today).days + 1, 0)
    capacity = days * int(daily_new)
    conflicts = []
    if exam < today:
        conflicts.append("考试日期早于今天")
    if capacity < len(new_pool):
        conflicts.append(f"新词容量不足：剩余 {len(new_pool)} 词，计划容量 {capacity}")
    return {"days": days, "capacity": capacity, "remaining_new": len(new_pool), "conflicts": conflicts}

# ---------------- 词书导入 ----------------

def parse_import(content, fmt):
    items = []
    if fmt == "json":
        data = json.loads(content)
        if isinstance(data, dict):
            data = data.get("words", [])
        if not isinstance(data, list):
            raise ValueError("JSON 需为数组或 {words: []}")
        items = data
    else:
        reader = csv.DictReader(io.StringIO(content))
        for row in reader:
            items.append({k.strip(): (v or "").strip() for k, v in row.items() if k})
    return items

def import_words(book_id, items):
    accepted, rejected, skipped = [], [], []
    existing = {w["word"].lower() for w in STATE["words"].values() if w["book_id"] == book_id}
    for i, it in enumerate(items):
        word = (it.get("word") or "").strip()
        meaning = (it.get("meaning") or "").strip()
        if not word or not meaning:
            rejected.append({"index": i, "word": word, "code": "E_MISSING_FIELD", "error": "缺少必填字段：word 与 meaning 为必填"})
            continue
        if word.lower() in existing:
            skipped.append({"index": i, "word": word, "code": "E_DUPLICATE", "error": "重复单词已跳过"})
            continue
        existing.add(word.lower())
        wid = uuid.uuid4().hex
        w = {
            "id": wid, "book_id": book_id, "word": word, "meaning": meaning,
            "phonetic": (it.get("phonetic") or "").strip(),
            "example": (it.get("example") or "").strip(),
            "status": STATUS_NEW, "next_review": None, "interval_index": 0,
            "meta": new_meta(),
        }
        STATE["words"][wid] = w
        accepted.append(w)
    return accepted, rejected, skipped

# ---------------- 统计 ----------------

def compute_stats(book_id=None):
    words = [w for w in STATE["words"].values() if book_id is None or w["book_id"] == book_id]
    wids = {w["id"] for w in words}
    learned = sum(1 for w in words if w["status"] != STATUS_NEW)
    today = today_str()
    due = sum(1 for w in words if w.get("next_review") and w["next_review"] <= today and w["status"] in (STATUS_LEARNING, STATUS_REVIEWING))
    evs = [e for e in STATE["events"] if e["word_id"] in wids and e["kind"] == "spelling"]
    total = len(evs)
    correct = sum(1 for e in evs if e["correct"])
    rate = round(correct / total, 4) if total else 0.0
    return {
        "scope": book_id or "all",
        "total_words": len(words),
        "learned": learned,
        "due_review": due,
        "spelling_total": total,
        "spelling_correct": correct,
        "spelling_accuracy": rate,
        "wrong_count": len([k for k in STATE["wrong"] if k in wids]),
        "empty": len(words) == 0,
    }

# ---------------- HTTP ----------------

class Handler(BaseHTTPRequestHandler):
    server_version = "KaoyanVocab/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return None

    def do_OPTIONS(self):
        self._send(204, b"")

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        if path == "/" or path == "/index.html":
            fp = os.path.join(BASE_DIR, "index.html")
            if os.path.exists(fp):
                with open(fp, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            else:
                self._send(404, {"ok": False, "code": "E_NOT_FOUND", "error": "index.html 不存在"})
            return
        if path == "/api/config":
            self._send(200, {"ok": True, "app": "考研英语单词背诵", "version": "1.0", "schema_version": STATE["schema_version"], "default_port": DEFAULT_PORT})
            return
        if path == "/api/books":
            with LOCK:
                books = list(STATE["books"].values())
                for b in books:
                    b["word_count"] = sum(1 for w in STATE["words"].values() if w["book_id"] == b["id"])
            self._send(200, {"ok": True, "books": books})
            return
        m = re.match(r"^/api/books/([^/]+)$", path)
        if m:
            with LOCK:
                b = STATE["books"].get(m.group(1))
                if not b:
                    self._send(404, {"ok": False, "code": "E_BOOK_NOT_FOUND", "error": "词书不存在"})
                    return
                words = [w for w in STATE["words"].values() if w["book_id"] == b["id"]]
            self._send(200, {"ok": True, "book": b, "words": words})
            return
        if path == "/api/plan/today":
            with LOCK:
                ds = today_str()
                plan = STATE["plans"].get(ds, {"new": [], "review": []})
                new_words = [STATE["words"][i] for i in plan["new"] if i in STATE["words"]]
                rev_words = [STATE["words"][i] for i in plan["review"] if i in STATE["words"]]
            self._send(200, {"ok": True, "date": ds, "new": new_words, "review": rev_words})
            return
        if path == "/api/plan":
            with LOCK:
                plans = STATE["plans"]
            self._send(200, {"ok": True, "plans": plans})
            return
        if path == "/api/wrong":
            with LOCK:
                items = list(STATE["wrong"].values())
            self._send(200, {"ok": True, "wrong": items})
            return
        if path == "/api/stats":
            book_id = qs.get("book_id", [None])[0]
            with LOCK:
                st = compute_stats(book_id)
            self._send(200, {"ok": True, "stats": st})
            return
        if path == "/api/settings":
            with LOCK:
                s = dict(STATE["settings"])
            self._send(200, {"ok": True, "settings": s})
            return
        if path == "/api/retest":
            with LOCK:
                items = [STATE["words"][i] for i in STATE["retest"] if i in STATE["words"]]
            self._send(200, {"ok": True, "retest": items})
            return
        if path == "/api/events":
            with LOCK:
                evs = STATE["events"][-200:]
            self._send(200, {"ok": True, "events": evs})
            return
        if path == "/api/export":
            with LOCK:
                data = {"schema_version": STATE["schema_version"], "books": STATE["books"], "words": STATE["words"], "events": STATE["events"], "wrong": STATE["wrong"], "settings": STATE["settings"], "plans": STATE["plans"]}
            self._send(200, {"ok": True, "data": data})
            return
        if path.startswith("/uploads/"):
            fn = os.path.basename(path)
            fp = os.path.join(UPLOAD_DIR, fn)
            if os.path.exists(fp):
                ctype = "application/octet-stream"
                if fn.endswith(".json"):
                    ctype = "application/json"
                elif fn.endswith(".csv"):
                    ctype = "text/csv"
                elif fn.endswith(".txt"):
                    ctype = "text/plain"
                with open(fp, "rb") as f:
                    self._send(200, f.read(), ctype)
            else:
                self._send(404, {"ok": False, "code": "E_FILE_NOT_FOUND", "error": "文件不存在"})
            return
        self._send(404, {"ok": False, "code": "E_NOT_FOUND", "error": "接口不存在"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        body = self._json_body()
        if body is None:
            self._send(400, {"ok": False, "code": "E_BAD_JSON", "error": "请求体不是合法 JSON"})
            return
        if path == "/api/books":
            name = (body.get("name") or "").strip()
            if not name:
                self._send(400, {"ok": False, "code": "E_MISSING_FIELD", "error": "词书名称必填"})
                return
            with LOCK:
                bid = uuid.uuid4().hex
                book = {"id": bid, "name": name, "description": (body.get("description") or "").strip(), "created_at": now_iso(), "meta": new_meta()}
                STATE["books"][bid] = book
                rebuild_plans()
            self._send(201, {"ok": True, "book": book})
            return
        m = re.match(r"^/api/books/([^/]+)/import$", path)
        if m:
            bid = m.group(1)
            with LOCK:
                if bid not in STATE["books"]:
                    self._send(404, {"ok": False, "code": "E_BOOK_NOT_FOUND", "error": "词书不存在"})
                    return
                fmt = (body.get("format") or "json").lower()
                content = body.get("content")
                if content is None:
                    self._send(400, {"ok": False, "code": "E_MISSING_FIELD", "error": "content 必填"})
                    return
                try:
                    items = parse_import(content, fmt)
                except Exception as e:
                    self._send(400, {"ok": False, "code": "E_PARSE_ERROR", "error": f"解析失败：{e}"})
                    return
                accepted, rejected, skipped = import_words(bid, items)
                rebuild_plans()
            self._send(200, {"ok": True, "accepted": len(accepted), "rejected": rejected, "skipped": skipped, "words": accepted})
            return
        if path == "/api/upload":
            # base64 JSON 上传
            filename = os.path.basename((body.get("filename") or "").strip())
            b64 = body.get("content_base64")
            if not filename or not b64:
                self._send(400, {"ok": False, "code": "E_MISSING_FIELD", "error": "filename 与 content_base64 必填"})
                return
            import base64
            try:
                raw = base64.b64decode(b64)
            except Exception:
                self._send(400, {"ok": False, "code": "E_BAD_BASE64", "error": "content_base64 非法"})
                return
            os.makedirs(UPLOAD_DIR, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
            stored = f"{uuid.uuid4().hex}_{safe}"
            with open(os.path.join(UPLOAD_DIR, stored), "wb") as f:
                f.write(raw)
            self._send(201, {"ok": True, "file": {"filename": filename, "stored": stored, "size": len(raw), "url": f"/uploads/{stored}"}})
            return
        if path == "/api/study/answer":
            wid = body.get("word_id")
            correct = body.get("correct")
            kind = body.get("kind") or "study"
            if not wid or correct is None:
                self._send(400, {"ok": False, "code": "E_MISSING_FIELD", "error": "word_id 与 correct 必填"})
                return
            with LOCK:
                w = apply_answer(wid, kind, bool(correct))
                if not w:
                    self._send(404, {"ok": False, "code": "E_WORD_NOT_FOUND", "error": "单词不存在"})
                    return
                rebuild_plans()
            self._send(200, {"ok": True, "word": w})
            return
        if path == "/api/spelling/test":
            wid = body.get("word_id")
            answer = body.get("answer")
            if not wid or answer is None:
                self._send(400, {"ok": False, "code": "E_MISSING_FIELD", "error": "word_id 与 answer 必填"})
                return
            with LOCK:
                w = STATE["words"].get(wid)
                if not w:
                    self._send(404, {"ok": False, "code": "E_WORD_NOT_FOUND", "error": "单词不存在"})
                    return
                correct = check_spelling(w, answer)
                w = apply_answer(wid, "spelling", correct, answer)
                rebuild_plans()
            self._send(200, {"ok": True, "correct": correct, "word": w, "feedback": "拼写正确" if correct else "拼写错误，已加入错词本与重测队列"})
            return
        if path == "/api/settings":
            exam = body.get("exam_date")
            daily = body.get("daily_new")
            if exam is None or daily is None:
                self._send(400, {"ok": False, "code": "E_MISSING_FIELD", "error": "exam_date 与 daily_new 必填"})
                return
            try:
                ed = date.fromisoformat(exam)
            except Exception:
                self._send(400, {"ok": False, "code": "E_BAD_DATE", "error": "考试日期格式应为 YYYY-MM-DD"})
                return
            if ed < date.today():
                self._send(400, {"ok": False, "code": "E_DATE_PAST", "error": "考试日期不能早于今天"})
                return
            try:
                dn = int(daily)
            except Exception:
                self._send(400, {"ok": False, "code": "E_BAD_NUMBER", "error": "每日新词量必须为整数"})
                return
            if dn < 1 or dn > 500:
                self._send(400, {"ok": False, "code": "E_OUT_OF_RANGE", "error": "每日新词量需在 1-500 之间"})
                return
            with LOCK:
                old = dict(STATE["settings"])
                hist_before = {k: v for k, v in STATE["plans"].items() if k < today_str()}
                STATE["settings"] = {"exam_date": exam, "daily_new": dn}
                try:
                    rebuild_plans()
                except Exception as e:
                    STATE["settings"] = old
                    self._send(500, {"ok": False, "code": "E_REBUILD_FAILED", "error": f"重算失败已回滚：{e}"})
                    return
                hist_after = {k: v for k, v in STATE["plans"].items() if k < today_str()}
                preserved = hist_before == hist_after
                preview = plan_preview(exam, dn)
            self._send(200, {"ok": True, "settings": STATE["settings"], "history_preserved": preserved, "preview": preview})
            return
        if path == "/api/plan/preview":
            exam = body.get("exam_date") or STATE["settings"]["exam_date"]
            daily = body.get("daily_new") or STATE["settings"]["daily_new"]
            try:
                p = plan_preview(exam, int(daily))
            except Exception as e:
                self._send(400, {"ok": False, "code": "E_BAD_PARAM", "error": str(e)})
                return
            self._send(200, {"ok": True, "preview": p})
            return
        if path == "/api/import/backup":
            data = body.get("data")
            if not isinstance(data, dict):
                self._send(400, {"ok": False, "code": "E_MISSING_FIELD", "error": "data 必填"})
                return
            with LOCK:
                STATE["books"] = data.get("books", {})
                STATE["words"] = data.get("words", {})
                STATE["events"] = data.get("events", [])
                STATE["wrong"] = data.get("wrong", {})
                STATE["settings"] = data.get("settings", STATE["settings"])
                STATE["plans"] = data.get("plans", {})
                rebuild_plans()
            self._send(200, {"ok": True, "restored": True})
            return
        self._send(404, {"ok": False, "code": "E_NOT_FOUND", "error": "接口不存在"})

    def do_PUT(self):
        parsed = urlparse(self.path)
        path = parsed.path
        body = self._json_body()
        if body is None:
            self._send(400, {"ok": False, "code": "E_BAD_JSON", "error": "请求体不是合法 JSON"})
            return
        m = re.match(r"^/api/books/([^/]+)$", path)
        if m:
            with LOCK:
                b = STATE["books"].get(m.group(1))
                if not b:
                    self._send(404, {"ok": False, "code": "E_BOOK_NOT_FOUND", "error": "词书不存在"})
                    return
                if "name" in body:
                    name = (body.get("name") or "").strip()
                    if not name:
                        self._send(400, {"ok": False, "code": "E_MISSING_FIELD", "error": "词书名称不能为空"})
                        return
                    b["name"] = name
                if "description" in body:
                    b["description"] = (body.get("description") or "").strip()
                b["meta"]["updated_at"] = now_iso()
            self._send(200, {"ok": True, "book": b})
            return
        m = re.match(r"^/api/words/([^/]+)$", path)
        if m:
            with LOCK:
                w = STATE["words"].get(m.group(1))
                if not w:
                    self._send(404, {"ok": False, "code": "E_WORD_NOT_FOUND", "error": "单词不存在"})
                    return
                if "word" in body:
                    v = (body.get("word") or "").strip()
                    if not v:
                        self._send(400, {"ok": False, "code": "E_MISSING_FIELD", "error": "word 不能为空"})
                        return
                    w["word"] = v
                if "meaning" in body:
                    v = (body.get("meaning") or "").strip()
                    if not v:
                        self._send(400, {"ok": False, "code": "E_MISSING_FIELD", "error": "meaning 不能为空"})
                        return
                    w["meaning"] = v
                for k in ("phonetic", "example"):
                    if k in body:
                        w[k] = (body.get(k) or "").strip()
                w["meta"]["updated_at"] = now_iso()
            self._send(200, {"ok": True, "word": w})
            return
        self._send(404, {"ok": False, "code": "E_NOT_FOUND", "error": "接口不存在"})

    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        m = re.match(r"^/api/books/([^/]+)$", path)
        if m:
            bid = m.group(1)
            cascade = qs.get("cascade", ["true"])[0].lower() != "false"
            with LOCK:
                if bid not in STATE["books"]:
                    self._send(404, {"ok": False, "code": "E_BOOK_NOT_FOUND", "error": "词书不存在"})
                    return
                wids = [wid for wid, w in STATE["words"].items() if w["book_id"] == bid]
                if cascade:
                    for wid in wids:
                        STATE["words"].pop(wid, None)
                        STATE["wrong"].pop(wid, None)
                        if wid in STATE["retest"]:
                            STATE["retest"].remove(wid)
                    STATE["events"] = [e for e in STATE["events"] if e["word_id"] not in set(wids)]
                STATE["books"].pop(bid, None)
                rebuild_plans()
            self._send(200, {"ok": True, "deleted": bid, "cascade": cascade, "removed_words": len(wids)})
            return
        m = re.match(r"^/api/words/([^/]+)$", path)
        if m:
            with LOCK:
                wid = m.group(1)
                if wid not in STATE["words"]:
                    self._send(404, {"ok": False, "code": "E_WORD_NOT_FOUND", "error": "单词不存在"})
                    return
                STATE["words"].pop(wid, None)
                STATE["wrong"].pop(wid, None)
                if wid in STATE["retest"]:
                    STATE["retest"].remove(wid)
                rebuild_plans()
            self._send(200, {"ok": True, "deleted": wid})
            return
        if path == "/api/wrong":
            with LOCK:
                STATE["wrong"].clear()
            self._send(200, {"ok": True, "cleared": True})
            return
        if path == "/api/data":
            with LOCK:
                STATE["books"].clear()
                STATE["words"].clear()
                STATE["events"].clear()
                STATE["wrong"].clear()
                STATE["plans"].clear()
                STATE["retest"].clear()
            self._send(200, {"ok": True, "cleared": True})
            return
        self._send(404, {"ok": False, "code": "E_NOT_FOUND", "error": "接口不存在"})


def main():
    parser = argparse.ArgumentParser(description="考研英语单词背诵网站 MVP 后端")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    server = ThreadingHTTPServer((HOST, args.port), Handler)
    print(f"Server running at http://{HOST}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


# --- P6 兼容层：允许以 file:// 直接打开前端时跨域访问本服务 ---
def _p6_enable_cors():
    import http.server as _p6_http

    handler_cls = None
    for _p6_value in list(globals().values()):
        if (isinstance(_p6_value, type)
                and issubclass(_p6_value, _p6_http.BaseHTTPRequestHandler)
                and _p6_value is not _p6_http.BaseHTTPRequestHandler):
            handler_cls = _p6_value
            break
    if handler_cls is None or getattr(handler_cls, "_p6_cors_ready", False):
        return

    def _p6_do_options(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    _p6_original_send_header = handler_cls.send_header

    def _p6_send_header(self, keyword, value):
        if str(keyword).lower() == "content-type":
            _p6_original_send_header(self, "Access-Control-Allow-Origin", "*")
        _p6_original_send_header(self, keyword, value)

    handler_cls.do_OPTIONS = _p6_do_options
    handler_cls.send_header = _p6_send_header
    handler_cls._p6_cors_ready = True


_p6_enable_cors()

# --- P6 兼容层：端口被占用时自动顺延，并记录实际监听地址 ---
def _p6_enable_auto_port():
    import json as _p6_json
    import os as _p6_os
    import socket as _p6_socket

    _p6_base = globals().get("ThreadingHTTPServer")
    if _p6_base is None or getattr(_p6_base, "_p6_auto_port_v2", False):
        return

    def _p6_port_busy(host, port):
        probe = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
        try:
            with _p6_socket.create_connection((probe, port), timeout=0.3):
                return True
        except OSError:
            return False

    class _p6AutoPortServer(_p6_base):
        _p6_auto_port_v2 = True

        def __init__(self, server_address, handler_cls, bind_and_activate=True):
            host = server_address[0]
            port = server_address[1]
            last_error = None
            for _ in range(50):
                if _p6_port_busy(host, port):
                    port += 1
                    continue
                try:
                    super().__init__((host, port), handler_cls, bind_and_activate)
                    break
                except OSError as error:
                    last_error = error
                    try:
                        self.socket.close()
                    except OSError:
                        pass
                    port += 1
            else:
                raise last_error
            actual = self.server_address[1]
            try:
                runtime_path = _p6_os.path.join(
                    _p6_os.path.dirname(_p6_os.path.abspath(__file__)), "runtime.json")
                with open(runtime_path, "w", encoding="utf-8") as runtime_file:
                    _p6_json.dump({"pid": _p6_os.getpid(), "port": actual,
                                   "url": f"http://{host}:{actual}/"},
                                  runtime_file, ensure_ascii=False)
            except OSError:
                pass

        def serve_forever(self, poll_interval=0.5):
            print(f"P6 实际监听地址: http://{self.server_address[0]}:{self.server_address[1]}/", flush=True)
            super().serve_forever(poll_interval)

    globals()["ThreadingHTTPServer"] = _p6AutoPortServer


_p6_enable_auto_port()

if __name__ == "__main__":
    main()
