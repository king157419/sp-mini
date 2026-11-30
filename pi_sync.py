"""把周历同步到树莓派，给微信 bot（wechat-agy-bridge，底层是 Antigravity CLI）读。

做法：小窗后台每 15 秒从主程序取一次任务，连同课表整理成 weekly.json；内容一变（或者半小时没推过）
就用 SSH 写到树莓派的 ~/schedule/weekly.json（先写临时文件再改名，bot 不会读到半截）。
在小窗或平面视图里改了任务，会立刻触发一次（见 kick）。推不上（树莓派关机、断网）就等一分钟再试。

本机也留一份 weekly.json 在小窗文件夹里，方便核对。
"""
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time

PI_HOST = "king@100.113.186.124"      # 树莓派（主机名 king）的 Tailscale 地址
REMOTE_DIR = "schedule"               # 相对树莓派用户主目录
DAYS_BEFORE = 1                       # 带上昨天，方便 bot 说「昨天还有没做完的」
DAYS_AHEAD = 7                        # 今天往后 7 天
POLL = 15                             # 秒
HEARTBEAT = 30 * 60                   # 内容没变也每半小时推一次，updated_at 保持新鲜
WEEKDAYS = "一二三四五六日"

README = """# 周历同步说明（电脑上的「周历小窗」自动写入，请勿手动修改）

- weekly.json：今天前后的安排，内容一变约 15 秒内更新；内容没变也每 30 分钟刷新一次 updated_at。
- 时间都是「电脑上 Super Productivity 里显示的时间」，时区见 timezone 字段。
  如果 timezone 不是 UTC+08:00，说明电脑时区设错了，提醒用户时以 days[].items[].time 的字面时间为准，并顺带提醒他改电脑时区。
- updated_at 超过 2 小时没变，说明电脑关机或断网，数据可能不是最新的。

字段：
- days[]：每天一项。date（YYYY-MM-DD）、weekday（周一…周日）、is_today、items[]。
- items[]：kind = task（任务）/ course（课）/ deadline（截止日）；time = "HH:MM" 或 "HH:MM-HH:MM"，没定时间是 null；
  title；project（所属项目，可能为 null）；done（是否完成，课没有这个字段）；estimate_min（预计用时，分钟）；location（课的教室）。
- overdue[]：日期已过还没完成的任务（含原定日期 date）。
- unscheduled[]：还没排日子的任务。
- summary：today_total / today_done / today_left / overdue 的数量。
"""


def _ssh_exe():
    win = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe")
    return win if os.path.exists(win) else (shutil.which("ssh") or "ssh")


def _tz_label():
    off = dt.datetime.now().astimezone().utcoffset() or dt.timedelta(0)
    mins = int(off.total_seconds() // 60)
    sign = "+" if mins >= 0 else "-"
    return "UTC%s%02d:%02d" % (sign, abs(mins) // 60, abs(mins) % 60)


def _hm(minutes):
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def build(tasks, projects, courses, now=None):
    """把主程序的任务和课表整理成 weekly.json 的内容（不含 updated_at）。"""
    now = now or dt.datetime.now()
    today = now.date()
    first = today - dt.timedelta(days=DAYS_BEFORE)
    last = today + dt.timedelta(days=DAYS_AHEAD)
    pname = {p.get("id"): p.get("title") for p in projects or []}
    titles = {t.get("id"): t.get("title") for t in tasks or []}
    days = {first + dt.timedelta(days=i): [] for i in range((last - first).days + 1)}
    overdue, unscheduled = [], []

    for t in tasks or []:
        title = (t.get("title") or "").strip()
        if not title:
            continue
        if t.get("parentId"):
            title = "%s（%s 的子任务）" % (title, titles.get(t["parentId"]) or "")
        done = bool(t.get("isDone"))
        est = int((t.get("timeEstimate") or 0) // 60000) or None
        item = {"kind": "task", "time": None, "title": title, "project": pname.get(t.get("projectId")),
                "done": done, "estimate_min": est}
        day = None
        if t.get("dueWithTime"):
            start = dt.datetime.fromtimestamp(t["dueWithTime"] / 1000)
            day = start.date()
            sm = start.hour * 60 + start.minute
            item["time"] = _hm(sm) + ("-" + _hm(min(24 * 60 - 1, sm + est)) if est else "")
        elif t.get("dueDay"):
            try:
                day = dt.date.fromisoformat(t["dueDay"])
            except ValueError:
                day = None
        if day is None:
            if not done and not t.get("parentId"):
                unscheduled.append({"title": title, "project": item["project"], "estimate_min": est})
        else:
            if day in days:
                days[day].append(item)
            if day < today and not done:
                overdue.append(dict(item, date=day.isoformat()))
        # 截止日单独列一条
        dl = None
        if t.get("deadlineWithTime"):
            dl = dt.datetime.fromtimestamp(t["deadlineWithTime"] / 1000)
        elif t.get("deadlineDay"):
            try:
                dl = dt.datetime.combine(dt.date.fromisoformat(t["deadlineDay"]), dt.time())
            except ValueError:
                dl = None
        if dl and dl.date() in days and not done:
            days[dl.date()].append({"kind": "deadline", "time": dl.strftime("%H:%M") if t.get("deadlineWithTime") else None,
                                    "title": "截止：" + title, "project": item["project"], "done": False})

    for e in (courses or {}).get("events") or []:
        try:
            d = dt.date.fromisoformat(e["d"])
        except (KeyError, ValueError):
            continue
        if d in days:
            days[d].append({"kind": "course", "time": "%s-%s" % (_hm(int(e.get("s", 0))), _hm(int(e.get("e", 0)))),
                            "title": e.get("t") or "课", "location": e.get("l") or None})

    def order(it):
        return (it["time"] is None, it["time"] or "", it["kind"] != "course", it["title"])

    out_days = []
    for d in sorted(days):
        items = sorted(days[d], key=order)
        out_days.append({"date": d.isoformat(), "weekday": "周" + WEEKDAYS[d.weekday()], "is_today": d == today, "items": items})
    tdy = [i for i in days[today] if i["kind"] == "task"]
    return {
        "timezone": _tz_label() + "（电脑时区）",
        "today": today.isoformat(),
        "range": {"from": first.isoformat(), "to": last.isoformat()},
        "summary": {"today_total": len(tdy), "today_done": sum(i["done"] for i in tdy),
                    "today_left": sum(not i["done"] for i in tdy), "overdue": len(overdue)},
        "days": out_days,
        "overdue": sorted(overdue, key=lambda i: i["date"]),
        "unscheduled": unscheduled[:40],
    }


class PiSync:
    def __init__(self, call, app_dir, courses_path, log):
        self._call, self._dir, self._courses_path, self._log = call, app_dir, courses_path, log
        self._ev = threading.Event()
        self._last_hash = None
        self._last_push = 0.0
        self._next_try = 0.0
        self._readme_done = False

    def kick(self):
        """任务刚改过：一秒后同步一次（等这次修改在主程序里落地）。"""
        t = threading.Timer(1.0, self._ev.set)
        t.daemon = True
        t.start()

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        time.sleep(5)
        while True:
            try:
                self._once()
            except Exception as e:  # 同步出错不能影响小窗
                self._log("同步到树莓派出错：%r" % e)
            self._ev.wait(POLL)
            self._ev.clear()

    def _courses(self):
        try:
            with open(self._courses_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _once(self):
        r = self._call("GET", "/tasks?includeDone=true")
        if not r.get("ok"):
            return
        p = self._call("GET", "/projects")
        doc = build(r.get("data") or [], p.get("data") or [] if p.get("ok") else [], self._courses())
        h = hashlib.sha1(json.dumps(doc, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        now = time.time()
        if h == self._last_hash and now - self._last_push < HEARTBEAT:
            return
        if now < self._next_try and h == self._last_hash:
            return
        doc = {"updated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), **doc}
        text = json.dumps(doc, ensure_ascii=False, indent=1)
        try:
            with open(os.path.join(self._dir, "weekly.json"), "w", encoding="utf-8") as f:
                f.write(text)
        except OSError:
            pass
        if not self._readme_done:
            self._readme_done = self._push("README.md", README)
        if self._push("weekly.json", text):
            changed = h != self._last_hash
            self._last_hash, self._last_push, self._next_try = h, now, 0.0
            if changed:
                s = doc["summary"]
                self._log("已同步到树莓派：今天 %d 件（剩 %d），过期 %d" % (s["today_total"], s["today_left"], s["overdue"]))
        else:
            self._last_hash = h   # 内容记下，避免每 15 秒狂试；一分钟后再试
            self._last_push = 0.0
            self._next_try = now + 60

    def _push(self, name, text):
        remote = ("mkdir -p ~/{d} && cat > ~/{d}/.{n}.tmp && mv -f ~/{d}/.{n}.tmp ~/{d}/{n}"
                  .format(d=REMOTE_DIR, n=name))
        cmd = [_ssh_exe(), "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "StrictHostKeyChecking=accept-new",
               "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2", PI_HOST, remote]
        try:
            pr = subprocess.run(cmd, input=text.encode("utf-8"), capture_output=True, timeout=60,
                                creationflags=0x08000000)
        except (OSError, subprocess.TimeoutExpired) as e:
            self._log("推到树莓派失败（%s）：%r" % (name, e))
            return False
        if pr.returncode != 0:
            self._log("推到树莓派失败（%s）：%s" % (name, pr.stderr.decode("utf-8", "replace").strip()[:200]))
            return False
        return True
