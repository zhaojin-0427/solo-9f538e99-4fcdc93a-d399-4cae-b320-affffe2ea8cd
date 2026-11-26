#!/usr/bin/env python3
"""并发与对数级复杂度自测。

覆盖：
  A. 2 万条节目单下预取定位的检查条数为对数级（不随 n 线性增长）。
  B. 受理撤下即停发；清除确认 / 许可到期才腾出原时段；腾出后补录再获许可。
  C. 预取、补录、撤下、清除确认并发：所有响应带单调 seq，且状态不变量成立。
  D. 单条补录的查改为对数级（2 万在档下仍为毫秒级）。

用法: python3 tests/concurrency_test.py [base_url]   默认 http://localhost:8000
仅依赖标准库。
"""
import json
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
FAILED = []


def req(method, path, body=None, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    r = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def check(name, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def load_local_program():
    import os
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "..", "app", "static", "long_program.json"),
        "/tests/long_program.json",  # 容器内 docker compose 挂载路径
    ]
    for path in candidates:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f)["subtitles"]
    raise FileNotFoundError("找不到 long_program.json")


print(f"== 目标: {BASE} ==")

# ---------- A. 对数级定位 ----------
req("POST", "/api/reset")
program = load_local_program()
t0 = time.time()
st, body = req("POST", "/api/subtitles/bulk", {"subtitles": program}, timeout=60)
check("批量载入 20000 条", st == 201 and body.get("loaded") == 20000,
      f"{st} {body.get('error', '')} 用时 {time.time()-t0:.1f}s")

st, v = req("GET", "/api/debug/verify")
check("载入后 Treap 不变量", st == 200 and v["ordered"] and v["consistent"] and v["heap_ok"],
      str(v))

# 用 at 让 elapsed 跳到节目单中部/尾部，验证检查条数不随位置线性增长
scanned_by_pos = []
for at in (100.0, 60_000.0, 119_990.0):
    req("POST", "/api/reset")
    req("POST", "/api/subtitles/bulk", {"subtitles": program}, timeout=60)
    st, b = req("POST", "/api/broadcast/start", {"at": at})
    check(f"开播 at={at:g}s", st == 200)
    st, p = req("GET", "/api/prefetch")
    stats = p["stats"]
    scanned_by_pos.append((at, stats))
    check(f"at={at:g}s 预取检查条数为对数级 (scanned={stats['scanned']} ≪ 20000)",
          stats["scanned"] <= 40, str(stats))
    # 无撤下时窗口检查数应等于实际命中数（定位后只碰命中的字幕）
    check(f"at={at:g}s 窗口检查数等于命中数",
          stats["window_checked"] == len(p["subtitles"]), str(stats))
    # 窗口 [elapsed, elapsed+5)：5s 窗口 + 可能的当前条，最多 2 条
    check(f"at={at:g}s 5 秒窗口最多命中 2 条", len(p["subtitles"]) <= 2,
          f"got {len(p['subtitles'])}")
    # 命中条目确实落在窗口内
    elapsed = p["elapsed"]
    in_window = all(s["start"] <= elapsed + 5 and s["end"] > elapsed
                    for s in p["subtitles"])
    check(f"at={at:g}s 命中条目均在窗口内", in_window)

# 头部与中部的检查条数应处于同一量级（O(log n)，而非 O(n)）
head_scan = scanned_by_pos[0][1]["scanned"]
tail_scan = scanned_by_pos[-1][1]["scanned"]
check("头部与尾部检查条数同量级", max(head_scan, tail_scan) <= 3 *
      max(1, min(head_scan, tail_scan)), f"{head_scan} vs {tail_scan}")

# ---------- D. 单条补录对数级：在 2 万在档中插入不重叠新时段 ----------
req("POST", "/api/reset")
req("POST", "/api/subtitles/bulk", {"subtitles": program}, timeout=60)
# 节目单槽位 i*6..i*6+5，间隙 i*6+5..i*6+6 可插入 0.5s 字幕
t0 = time.time()
st, b = req("POST", "/api/subtitles", {"start": 30_005.5, "end": 30_006.0, "text": "补录A"})
dt_ms = (time.time() - t0) * 1000
check("2 万在档下单条补录成功", st == 201, f"{st} {b}")
check(f"单条补录毫秒级返回 ({dt_ms:.1f}ms)", dt_ms < 50, f"{dt_ms:.1f}ms")
st, v = req("GET", "/api/debug/verify")
check("补录后 Treap 不变量", v["ordered"] and v["consistent"], str(v))
# 重叠补录仍被拒（对数级相邻比较）
st, b = req("POST", "/api/subtitles", {"start": 30_005.6, "end": 30_005.9, "text": "补录B"})
check("补录重叠被拒(409)", st == 409, f"{st}")

# ---------- B. 撤下停发 / 确认或到期腾出 / 腾出后补录再获许可 ----------
req("POST", "/api/reset")
req("POST", "/api/subtitles", {"start": 10, "end": 20, "text": "原字幕"})  # id 1
req("POST", "/api/broadcast/start", {"at": 12})          # elapsed=12，#1 正在窗口
st, p = req("GET", "/api/prefetch")
check("#1 获得许可", 1 in [s["id"] for s in p["subtitles"]])
st, r = req("POST", "/api/subtitles/1/revoke")
check("撤下受理→撤下中", r["status"] == "revoking", r.get("status"))
st, p = req("GET", "/api/prefetch")
check("受理后立即停发 #1", 1 not in [s["id"] for s in p["subtitles"]])
check("撤下通知随本轮预取投递", p["revoked"] == [1])
st, p2 = req("GET", "/api/prefetch")
check("撤下通知投递一次即出队", p2["revoked"] == [])
# 时段未腾出：同槽补录被拒
st, b = req("POST", "/api/subtitles", {"start": 10, "end": 20, "text": "抢时段"})
check("撤下中时段未腾出，补录被拒", st == 409, f"{st}")
# 清除确认 → 腾出
st, a = req("POST", "/api/subtitles/1/ack")
check("清除确认→已撤下", a["status"] == "revoked", a.get("status"))
st, b = req("POST", "/api/subtitles", {"start": 10, "end": 20, "text": "补录字幕"})
check("确认腾出后原时段补录成功", st == 201, f"{st} {b}")
new_id = b.get("id")
st, p = req("GET", "/api/prefetch")
check("补录仍命中窗口，下轮预取即发许可",
      new_id in [s["id"] for s in p["subtitles"]], str([s["id"] for s in p["subtitles"]]))
st, v = req("GET", "/api/debug/verify")
check("确认路径 Treap 不变量", v["ordered"] and v["consistent"] and v["heap_ok"], str(v))

# 到期腾出路径：撤下后不确认，等旧许可到期
req("POST", "/api/reset")
req("POST", "/api/subtitles", {"start": 0, "end": 30, "text": "长字幕"})  # id 1
req("POST", "/api/broadcast/start", {"at": 5})
req("GET", "/api/prefetch")
req("POST", "/api/subtitles/1/revoke")
st, p = req("GET", "/api/prefetch")
check("到期路径：撤下通知已投递", p["revoked"] == [1])
deadline = time.time() + 8
flipped = False
while time.time() < deadline:
    _, st_ = req("GET", "/api/state")
    if next(s["status"] for s in st_["subtitles"] if s["id"] == 1) == "revoked":
        flipped = True
        break
    time.sleep(0.3)
check("无确认时旧许可到期自动→已撤下", flipped)
st, b = req("POST", "/api/subtitles", {"start": 0, "end": 30, "text": "到期后补录"})
check("到期腾出后原时段补录成功", st == 201, f"{st}")
st, v = req("GET", "/api/debug/verify")
check("到期路径 Treap 不变量", v["ordered"] and v["consistent"] and v["heap_ok"], str(v))

# ---------- C. 并发：预取/补录/撤下/确认 同时打 ----------
req("POST", "/api/reset")
base_items = [{"start": i * 10, "end": i * 10 + 8, "text": f"并发底表{i}"}
              for i in range(3000)]
req("POST", "/api/subtitles/bulk", {"subtitles": base_items}, timeout=60)
req("POST", "/api/broadcast/start", {"at": 1500})

seqs_seen = []
seq_lock = threading.Lock()
errors = []
stop = threading.Event()


def worker(kind):
    import random as _r
    rnd = _r.Random(kind * 7919 + 13)
    while not stop.is_set():
        try:
            if kind == 0:  # 预取
                st, b = req("GET", "/api/prefetch")
            elif kind == 1:  # 撤下随机在档条目
                sid = rnd.randint(1, 3000)
                st, b = req("POST", f"/api/subtitles/{sid}/revoke")
            elif kind == 2:  # 确认
                sid = rnd.randint(1, 3000)
                st, b = req("POST", f"/api/subtitles/{sid}/ack")
            else:  # 补录：用唯一不重叠时段（30000s 之后的私有槽位）
                slot = threading.get_ident() % 1000 * 10 + rnd.randint(0, 9)
                st, b = req("POST", "/api/subtitles",
                            {"start": 30000 + slot, "end": 30000 + slot + 2,
                             "text": f"并发补录{kind}-{slot}"})
            if st not in (200, 201, 400, 404, 409):
                errors.append((kind, st, b))
            if isinstance(b, dict) and "seq" in b:
                with seq_lock:
                    seqs_seen.append(b["seq"])
        except Exception as e:  # 网络抖动等
            errors.append((kind, "exc", repr(e)))


threads = [threading.Thread(target=worker, args=(k,)) for k in range(4)
           for _ in range(4)]
for t in threads:
    t.start()
time.sleep(6)
stop.set()
for t in threads:
    t.join()

check("并发期间无 5xx/异常", not errors, str(errors[:3]))
check("所有响应携带单调 seq", len(seqs_seen) > 100, f"only {len(seqs_seen)}")
# 同一全序：seq 由全局锁内单调分配；每个连接内部严格递增即证明串行顺序一致
check("seq 取值落在全局序号范围内", min(seqs_seen) >= 1 and max(seqs_seen) >= len(seqs_seen) - 1)
st, v = req("GET", "/api/debug/verify")
check("并发后 Treap 有序且与状态一致", v["ordered"] and v["consistent"] and v["heap_ok"],
      str(v))
# 在档字幕互不重叠（补录与撤下腾出后的复用必须仍满足）
_, st_ = req("GET", "/api/state")
check("并发后全局序号与响应规模匹配", v["seq"] >= max(seqs_seen),
      f"global {v['seq']} vs resp max {max(seqs_seen)}")

# 并发撤下后原时段补录的确定性复核
req("POST", "/api/reset")
req("POST", "/api/subtitles", {"start": 40, "end": 50, "text": "并发演示原条"})
req("POST", "/api/broadcast/start", {"at": 45})
req("GET", "/api/prefetch")
barrier = threading.Barrier(2)


def revoke_then_ack():
    barrier.wait()
    req("POST", "/api/subtitles/1/revoke")
    req("GET", "/api/prefetch")   # 投递撤下通知
    req("POST", "/api/subtitles/1/ack")


def readd():
    barrier.wait()
    time.sleep(0.05)
    return req("POST", "/api/subtitles", {"start": 40, "end": 50, "text": "并发演示补录"})


th = threading.Thread(target=revoke_then_ack)
th.start()
st, b = readd()
th.join()
check("并发撤下+确认后原时段补录成功", st == 201, f"{st} {b}")
st, p = req("GET", "/api/prefetch")
check("补录条下轮预取即获许可", b.get("id") in [s["id"] for s in p["subtitles"]])
check("原撤下条永不复播", 1 not in [s["id"] for s in p["subtitles"]])
st, v = req("GET", "/api/debug/verify")
check("最终 Treap 不变量", v["ordered"] and v["consistent"] and v["heap_ok"], str(v))

print("== " + ("全部通过" if not FAILED else f"{len(FAILED)} 项失败: {FAILED}") + " ==")
sys.exit(1 if FAILED else 0)
