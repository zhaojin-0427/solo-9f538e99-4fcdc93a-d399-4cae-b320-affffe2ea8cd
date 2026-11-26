"""会场字幕投屏系统 —— Flask 后端（对数级定位版）。

角色：
  /         导播页：录入字幕（开播后的起止秒，互不重叠）、开播、撤下字幕。
  /screen   投屏页：在线时每 1 秒预取未来 5 秒字幕；许可自发出起 5 秒有效。

性能约定（n = 当前有效字幕条数）：
  * 预取先用 Treap 做 O(log n) 二分定位，随后只处理命中窗口的可播字幕与
    待发的撤下通知，不再全表扫描。
  * 到期结算走最小堆，只弹出本轮到期的撤下记录（惰性删除失效堆项）。
  * 单条补录 / 撤下 / 清除确认的查改均为 O(log n)（撤下、确认的主路径为
    O(1) 字典访问 + O(log n) 到期堆操作）。

状态机规则：
  * 预取命中窗口 [elapsed, elapsed+5s) 且未撤下的字幕才发放许可（now+5s）。
  * 撤下受理后立即停发该条许可，状态变为"撤下中"，并加入待发撤下通知集合。
  * 投屏端清除该条后回确认（ack），或旧许可全部到期，才变为"已撤下"，
    腾出原时段（从 Treap 摘除，允许补录复用）。
  * "撤下中/已撤下"字幕永不再发许可：晚到响应与重连都不能使其复播。

并发顺序：
  * 所有变更/预取在同一把锁内串行执行，并按受理顺序分配单调递增 seq，
    预取、补录、撤下、清除确认并发时结果等价于按 seq 全序依次处理。

状态保存在单进程内存中，因此必须以单 worker 运行（gunicorn --workers 1）。
"""

import heapq
import random
import sys
import threading
import time

from flask import Flask, jsonify, render_template, request

sys.setrecursionlimit(100_000)  # Treap 递归插入/删除的安全余量（期望深度 O(log n)）

PREFETCH_WINDOW = 5.0    # 预取窗口：未来 5 秒
LICENSE_TTL = 5.0        # 许可时长：自发出起 5 秒
SCREEN_ONLINE_TTL = 2.5  # 距最近一次预取不足 2.5s 视为投屏在线
MAX_TEXT_LEN = 200
BULK_LIMIT = 100_000     # 节目单批量载入上限
STATE_ROW_LIMIT = 500    # /api/state 最多回传的字幕行数
RECENT_REVOKED_KEEP = 100

app = Flask(__name__)
lock = threading.Lock()


# ---------------- Treap：按 (start, id) 排序的随机平衡 BST ----------------
# 存储所有仍占用时段的字幕（scheduled / revoking）；已撤下或重置时摘除。
# 提供 floor / gte 二分定位与中序范围遍历，平均深度 O(log n)。


class Treap:
    __slots__ = ("key", "value", "priority", "left", "right")

    def __init__(self, key, value):
        self.key = key          # (start, id)
        self.value = value      # 字幕 id
        self.priority = random.getrandbits(64)
        self.left = None
        self.right = None


def _rotate_right(node):
    left = node.left
    node.left = left.right
    left.right = node
    return left


def _rotate_left(node):
    right = node.right
    node.right = right.left
    right.left = node
    return right


def _insert(node, key, value):
    if node is None:
        return Treap(key, value)
    if key < node.key:
        node.left = _insert(node.left, key, value)
        if node.left.priority > node.priority:
            node = _rotate_right(node)
    elif key > node.key:
        node.right = _insert(node.right, key, value)
        if node.right.priority > node.priority:
            node = _rotate_left(node)
    return node


def _delete(node, key):
    if node is None:
        return None
    if key < node.key:
        node.left = _delete(node.left, key)
    elif key > node.key:
        node.right = _delete(node.right, key)
    else:
        if node.left is None:
            return node.right
        if node.right is None:
            return node.left
        if node.left.priority > node.right.priority:
            node = _rotate_right(node)
            node.right = _delete(node.right, key)
        else:
            node = _rotate_left(node)
            node.left = _delete(node.left, key)
    return node


def _floor(node, bound):
    """最大的 key <= bound；返回 (node, 探测次数)。"""
    best = None
    probes = 0
    while node is not None:
        probes += 1
        if node.key <= bound:
            best = node
            node = node.right
        else:
            node = node.left
    return best, probes


def _gte(node, bound):
    """最小的 key >= bound；返回 (node, 探测次数)。"""
    best = None
    probes = 0
    while node is not None:
        probes += 1
        if node.key >= bound:
            best = node
            node = node.left
        else:
            node = node.right
    return best, probes


def _inorder_from(root, low_key):
    """从首个 key >= low_key 的节点开始，按序 yield Treap 节点。"""
    stack = []
    node = root
    while node is not None or stack:
        while node is not None:
            stack.append(node)
            if node.key >= low_key:
                node = node.left
            else:
                node = None
        if not stack:
            return
        node = stack.pop()
        if node.key >= low_key:
            yield node
        node = node.right


# ---------------- 全局状态 ----------------

state = {
    "broadcast_start": None,    # epoch 秒；None = 未开播
    "subtitles": {},            # id -> 字幕记录（含已撤下墓碑，保证永不复播）
    "next_id": 1,
    "index_root": None,         # Treap 根：在档字幕按 (start, id) 排序
    "index_count": 0,           # Treap 节点数（O(1) 读取，避免统计时全树遍历）
    "revoke_heap": [],          # [(licensed_until, id), ...] 撤下到期最小堆
    "revoking_ids": set(),      # 处于"撤下中"的 id：保证轮询始终可查
    "pending_revokes": set(),   # 待发投屏的撤下通知 id
    "recent_revoked": [],       # 最近已撤下 id（新→旧，限长）
    "events": [],               # 导播页事件日志（最多保留 100 条）
    "last_prefetch_at": None,   # 最近一次预取时刻，用于推断投屏在线
    "last_stats": None,         # 最近一轮预取实际检查条数（投屏调试区展示）
    "seq": 0,                   # 受理顺序号：所有操作的共同全序
}


def _now():
    return time.time()


def _next_seq():
    state["seq"] += 1
    return state["seq"]


def _log(msg):
    state["events"].append({"t": _now(), "msg": msg})
    del state["events"][:-100]


def _settle_due(now):
    """到期结算：只处理本轮到期的撤下堆项。

    返回 (结算条数, 检查的堆项数)。失效堆项（已确认/重置残留）惰性丢弃。
    """
    heap = state["revoke_heap"]
    settled = 0
    checked = 0
    while heap and heap[0][0] <= now:
        _, sid = heapq.heappop(heap)
        checked += 1
        sub = state["subtitles"].get(sid)
        if sub is None or sub["status"] != "revoking":
            continue  # 已被清除确认结算，或重置后的残留
        sub["status"] = "revoked"
        sub["revoked_at"] = now
        state["index_root"] = _delete(state["index_root"], (sub["start"], sid))
        state["index_count"] -= 1
        state["revoking_ids"].discard(sid)
        state["pending_revokes"].discard(sid)
        state["recent_revoked"].insert(0, sid)
        del state["recent_revoked"][RECENT_REVOKED_KEEP:]
        settled += 1
        _log(f"字幕 #{sid} 旧许可已全部到期 → 已撤下")
    return settled, checked


def _public(sub, now, elapsed):
    status = sub["status"]
    return {
        "id": sub["id"],
        "start": sub["start"],
        "end": sub["end"],
        "text": sub["text"],
        "status": status,
        "playing": bool(
            status == "scheduled" and elapsed is not None
            and sub["start"] <= elapsed < sub["end"]
        ),
        "finished": bool(elapsed is not None and sub["end"] <= elapsed),
        "license_remaining": round(max(0.0, sub["licensed_until"] - now), 2),
    }


def _err(msg, code=400):
    return jsonify({"error": msg}), code


def _new_subtitle(sid, start, end, text):
    return {
        "id": sid,
        "start": start,
        "end": end,
        "text": text,
        "status": "scheduled",
        "licensed_until": 0.0,  # 已发出许可的最晚到期时刻
        "revoke_requested_at": None,
        "revoked_at": None,
    }


# ---------------- 页面 ----------------

@app.get("/")
def director_page():
    return render_template("director.html")


@app.get("/screen")
def screen_page():
    return render_template("screen.html")


# ---------------- 导播接口 ----------------

@app.post("/api/subtitles")
def add_subtitle():
    """单条补录：Treap floor 定位 O(log n)，仅检查相邻时段即可判定重叠。"""
    data = request.get_json(silent=True) or {}
    try:
        start = float(data["start"])
        end = float(data["end"])
        text = str(data["text"]).strip()
    except (KeyError, TypeError, ValueError):
        return _err("参数错误：需要数值 start/end 与文本 text")
    if not (start >= 0 and end > start):
        return _err("需满足 0 ≤ start < end")
    if not text:
        return _err("字幕文本不能为空")
    if len(text) > MAX_TEXT_LEN:
        return _err(f"字幕文本过长（>{MAX_TEXT_LEN} 字）")

    with lock:
        now = _now()
        _settle_due(now)
        seq = _next_seq()
        # 互不重叠的时段按 start 有序时 end 也单调；只需与前驱、后继各比一次。
        node, _ = _floor(state["index_root"], (start, float("inf")))
        if node is not None:
            prev = state["subtitles"][node.value]
            if start < prev["end"]:
                return _err(
                    f"与字幕 #{prev['id']}（{prev['start']}–{prev['end']}s）重叠", 409)
        node2, _ = _gte(state["index_root"], (start, float("-inf")))
        if node2 is not None:
            nxt = state["subtitles"][node2.value]
            if end > nxt["start"]:
                return _err(
                    f"与字幕 #{nxt['id']}（{nxt['start']}–{nxt['end']}s）重叠", 409)
        sid = state["next_id"]
        state["next_id"] += 1
        state["subtitles"][sid] = _new_subtitle(sid, start, end, text)
        state["index_root"] = _insert(state["index_root"], (start, sid), sid)
        state["index_count"] += 1
        _log(f"录入字幕 #{sid}（{start}–{end}s）：{text}")
        return jsonify({"id": sid, "seq": seq}), 201


@app.post("/api/subtitles/bulk")
def bulk_load():
    """快速载入长节目单：整体校验通过后一次性重建 Treap（O(n log n)）。"""
    data = request.get_json(silent=True) or {}
    items = data.get("subtitles")
    if not isinstance(items, list) or not items:
        return _err("参数错误：需要非空 subtitles 数组")
    if len(items) > BULK_LIMIT:
        return _err(f"节目单过长（上限 {BULK_LIMIT} 条）")
    parsed = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            return _err(f"第 {i} 条格式错误")
        try:
            start = float(item["start"])
            end = float(item["end"])
            text = str(item["text"]).strip()
        except (KeyError, TypeError, ValueError):
            return _err(f"第 {i} 条参数错误：需要数值 start/end 与文本 text")
        if not (start >= 0 and end > start):
            return _err(f"第 {i} 条需满足 0 ≤ start < end")
        if not text:
            return _err(f"第 {i} 条字幕文本不能为空")
        if len(text) > MAX_TEXT_LEN:
            return _err(f"第 {i} 条字幕文本过长（>{MAX_TEXT_LEN} 字）")
        parsed.append((start, end, text))
    parsed.sort(key=lambda x: x[0])
    for i in range(1, len(parsed)):
        if parsed[i][0] < parsed[i - 1][1]:
            return _err(
                f"节目单内部重叠：第 {i} 条（{parsed[i][0]}s）早于前一条结束 "
                f"{parsed[i - 1][1]}s")

    with lock:
        now = _now()
        seq = _next_seq()
        state["broadcast_start"] = None
        state["subtitles"] = {}
        state["revoke_heap"] = []
        state["revoking_ids"] = set()
        state["pending_revokes"] = set()
        state["recent_revoked"] = []
        state["events"] = []
        state["last_prefetch_at"] = None
        state["last_stats"] = None
        root = None
        next_id = 1
        for start, end, text in parsed:
            state["subtitles"][next_id] = _new_subtitle(next_id, start, end, text)
            root = _insert(root, (start, next_id), next_id)
            next_id += 1
        state["index_root"] = root
        state["index_count"] = len(parsed)
        state["next_id"] = next_id
        _log(f"批量载入节目单 {len(parsed)} 条")
        return jsonify({"loaded": len(parsed), "seq": seq}), 201


@app.post("/api/broadcast/start")
def start_broadcast():
    with lock:
        if state["broadcast_start"] is not None:
            return _err("已开播", 409)
        # at 仅供测试/重放：把开播时刻前移，使 elapsed 直接到达指定秒数。
        try:
            at = float((request.get_json(silent=True) or {}).get("at", 0) or 0)
        except (TypeError, ValueError):
            return _err("at 参数错误")
        if at < 0:
            return _err("at 不能为负")
        state["broadcast_start"] = _now() - at
        seq = _next_seq()
        _log(f"开播（at={at:g}s）")
        return jsonify({"broadcast_start": state["broadcast_start"], "seq": seq})


@app.post("/api/subtitles/<int:sid>/revoke")
def revoke_subtitle(sid):
    """撤下当前或待播字幕：受理后立即停发该条许可（同一全序内生效）。"""
    with lock:
        now = _now()
        _settle_due(now)
        sub = state["subtitles"].get(sid)
        if sub is None:
            return _err("字幕不存在", 404)
        seq = _next_seq()
        if sub["status"] == "scheduled":
            sub["status"] = "revoking"
            sub["revoke_requested_at"] = now
            if sub["licensed_until"] <= now:
                # 从未发过许可或许可已全部到期：无投屏可持有该条，直接结算腾出时段
                sub["status"] = "revoked"
                sub["revoked_at"] = now
                state["index_root"] = _delete(
                    state["index_root"], (sub["start"], sid))
                state["index_count"] -= 1
                state["recent_revoked"].insert(0, sid)
                del state["recent_revoked"][RECENT_REVOKED_KEEP:]
                _log(f"撤下字幕 #{sid} → 已撤下（无未到期许可，原时段已腾出）")
            else:
                # 仍有未到期许可：停发并挂待发通知，许可到期后才腾出时段
                state["revoking_ids"].add(sid)
                state["pending_revokes"].add(sid)
                heapq.heappush(state["revoke_heap"], (sub["licensed_until"], sid))
                _log(f"撤下字幕 #{sid} → 撤下中（停发许可，等待确认或许可到期）")
        return jsonify({"id": sid, "status": sub["status"], "seq": seq,
                        "license_remaining": round(
                            max(0.0, sub["licensed_until"] - now), 2)})


@app.post("/api/subtitles/<int:sid>/ack")
def ack_subtitle(sid):
    """投屏端清除该条后的确认。晚到的确认幂等，不改变已撤下状态。"""
    with lock:
        now = _now()
        _settle_due(now)
        sub = state["subtitles"].get(sid)
        if sub is None:
            return _err("字幕不存在", 404)
        seq = _next_seq()
        if sub["status"] == "revoking":
            sub["status"] = "revoked"
            sub["revoked_at"] = now
            state["index_root"] = _delete(state["index_root"], (sub["start"], sid))
            state["index_count"] -= 1
            state["revoking_ids"].discard(sid)
            state["pending_revokes"].discard(sid)  # 确认即腾出，无需再发通知
            state["recent_revoked"].insert(0, sid)
            del state["recent_revoked"][RECENT_REVOKED_KEEP:]
            _log(f"收到字幕 #{sid} 的清除确认 → 已撤下")
        return jsonify({"id": sid, "status": sub["status"], "seq": seq})


@app.post("/api/reset")
def reset():
    with lock:
        state["broadcast_start"] = None
        state["subtitles"] = {}
        state["next_id"] = 1
        state["index_root"] = None
        state["index_count"] = 0
        state["revoke_heap"] = []
        state["revoking_ids"] = set()
        state["pending_revokes"] = set()
        state["recent_revoked"] = []
        state["events"] = []
        state["last_prefetch_at"] = None
        state["last_stats"] = None
        state["seq"] = 0
        _log("已重置")
        return jsonify({"ok": True})


# ---------------- 投屏接口 ----------------

@app.get("/api/prefetch")
def prefetch():
    """投屏预取：Treap 对数级定位后，只处理命中窗口的字幕与待发撤下通知。"""
    with lock:
        now = _now()
        state["last_prefetch_at"] = now
        settled, due_checked = _settle_due(now)
        seq = _next_seq()
        bs = state["broadcast_start"]
        stats = {
            "probes": 0,          # 二分定位的树探测次数（O(log n)）
            "window_checked": 0,  # 定位后实际检查的字幕条数
            "revocations_sent": 0,
            "due_checked": due_checked,
            "settled": settled,
            "index_size": 0,
        }
        if bs is None:
            # 未开播也要投递撤下通知（撤下可能发生在开播前）。
            revoked_ids = sorted(state["pending_revokes"])
            stats["revocations_sent"] = len(revoked_ids)
            state["pending_revokes"].clear()
            stats["scanned"] = stats["probes"] + stats["window_checked"] \
                + stats["revocations_sent"] + stats["due_checked"]
            state["last_stats"] = stats
            return jsonify({"started": False, "now": now, "subtitles": [],
                            "revoked": revoked_ids, "seq": seq, "stats": stats})

        elapsed = now - bs
        window_end = elapsed + PREFETCH_WINDOW
        license_expiry = now + LICENSE_TTL
        root = state["index_root"]
        stats["index_size"] = state["index_count"]

        out = []
        touched = set()

        # 1) 对数级定位：start <= elapsed 的最后一条（可能正在播，start 早于窗口下界）
        floor_node, probes = _floor(root, (elapsed, float("inf")))
        stats["probes"] += probes
        if floor_node is not None:
            sub = state["subtitles"].get(floor_node.value)
            if sub is not None:
                stats["window_checked"] += 1
                touched.add(sub["id"])
                if (sub["status"] == "scheduled"
                        and sub["end"] > elapsed
                        and sub["start"] <= window_end):
                    sub["licensed_until"] = max(sub["licensed_until"], license_expiry)
                    out.append({
                        "id": sub["id"],
                        "text": sub["text"],
                        "start": sub["start"],
                        "end": sub["end"],
                        "license_expiry": license_expiry,
                    })

        # 2) 从中序后继开始，只遍历命中窗口的节点，越过窗口上界即停
        low = (elapsed, float("inf"))
        for node in _inorder_from(root, low):
            sub = state["subtitles"].get(node.value)
            if sub is None or sub["id"] in touched:
                continue
            if sub["start"] > window_end:
                break
            stats["window_checked"] += 1
            touched.add(sub["id"])
            if sub["status"] != "scheduled":
                continue  # 撤下中：停发，清除走 pending 通知
            if sub["end"] > elapsed:
                sub["licensed_until"] = max(sub["licensed_until"], license_expiry)
                out.append({
                    "id": sub["id"],
                    "text": sub["text"],
                    "start": sub["start"],
                    "end": sub["end"],
                    "license_expiry": license_expiry,
                })

        # 3) 待发撤下通知随本轮响应一次性投递并出队
        revoked_ids = sorted(state["pending_revokes"])
        stats["revocations_sent"] = len(revoked_ids)
        state["pending_revokes"].clear()

        stats["scanned"] = (stats["probes"] + stats["window_checked"]
                            + stats["revocations_sent"] + stats["due_checked"])
        state["last_stats"] = stats
        return jsonify({
            "started": True,
            "now": now,
            "elapsed": elapsed,
            "subtitles": out,
            "revoked": revoked_ids,
            "seq": seq,
            "stats": stats,
        })


def _treap_size(node):
    """调试用：实际清点 Treap 节点数（仅 /api/debug/verify 调用，核对计数器）。"""
    if node is None:
        return 0
    stack = [node]
    count = 0
    while stack:
        cur = stack.pop()
        count += 1
        if cur.left is not None:
            stack.append(cur.left)
        if cur.right is not None:
            stack.append(cur.right)
    return count


# ---------------- 导播页状态轮询 ----------------

@app.get("/api/state")
def get_state():
    """长节目单下默认只回传工作集：窗口附近在档字幕 + 全部撤下中 + 最近已撤下。

    撤下中的字幕即使滑出窗口也始终回传（数量少且导播要盯状态）；
    ?full=1 可全量回传（测试/调试用），但仍限制 STATE_ROW_LIMIT 行。
    """
    with lock:
        now = _now()
        _settle_due(now)
        bs = state["broadcast_start"]
        elapsed = None if bs is None else now - bs
        last = state["last_prefetch_at"]

        rows = []
        seen = set()
        full = request.args.get("full") == "1"
        if full:
            for sid, sub in state["subtitles"].items():
                rows.append(_public(sub, now, elapsed))
                seen.add(sid)
                if len(rows) >= STATE_ROW_LIMIT:
                    break
        elif bs is not None:
            # 当前时刻前后一个预取窗口内的在档字幕（O(log n + k)）
            low = elapsed - PREFETCH_WINDOW
            for node in _inorder_from(state["index_root"], (low, float("-inf"))):
                sub = state["subtitles"].get(node.value)
                if sub is None:
                    continue
                if sub["start"] > elapsed + PREFETCH_WINDOW:
                    break
                rows.append(_public(sub, now, elapsed))
                seen.add(sub["id"])
                if len(rows) >= STATE_ROW_LIMIT:
                    break
        else:
            # 未开播：展示最早的待播字幕，便于导播核对载入的节目单
            for node in _inorder_from(state["index_root"],
                                      (float("-inf"), float("-inf"))):
                sub = state["subtitles"].get(node.value)
                if sub is None:
                    continue
                rows.append(_public(sub, now, elapsed))
                seen.add(sub["id"])
                if len(rows) >= STATE_ROW_LIMIT:
                    break

        # 撤下中的字幕始终回传（不在窗口内也要能被查到）
        for sid in sorted(state["revoking_ids"]):
            if sid in seen:
                continue
            sub = state["subtitles"].get(sid)
            if sub is not None:
                rows.append(_public(sub, now, elapsed))
                seen.add(sid)
        # 再补最近已撤下的墓碑记录
        for sid in state["recent_revoked"]:
            if len(rows) >= STATE_ROW_LIMIT:
                break
            if sid in seen:
                continue
            sub = state["subtitles"].get(sid)
            if sub is not None:
                rows.append(_public(sub, now, elapsed))
                seen.add(sid)
        rows.sort(key=lambda s: (s["start"], s["id"]))

        return jsonify({
            "now": now,
            "started": bs is not None,
            "elapsed": elapsed,
            "screen_online": bool(last is not None and now - last < SCREEN_ONLINE_TTL),
            "subtitles": rows,
            "total_active": state["index_count"],
            "total_subtitles": len(state["subtitles"]),
            "last_prefetch_stats": state["last_stats"],
            "seq": state["seq"],
            "events": list(reversed(state["events"][-15:])),
        })


@app.get("/api/debug/verify")
def debug_verify():
    """自测用不变量检查：Treap 有序性、在档集合与状态一致性、堆项有效性。"""
    with lock:
        keys = []
        for node in _inorder_from(state["index_root"], (float("-inf"), float("-inf"))):
            keys.append(node.key)
        ordered = all(keys[i] < keys[i + 1] for i in range(len(keys) - 1))
        indexed = {v for _, v in keys}
        in_tree_status = {sid: state["subtitles"][sid]["status"] for sid in indexed}
        consistent = all(st in ("scheduled", "revoking") for st in in_tree_status.values())
        non_tree = [sid for sid, s in state["subtitles"].items() if sid not in indexed]
        consistent = consistent and all(
            state["subtitles"][sid]["status"] == "revoked" for sid in non_tree)
        revoking_set_ok = state["revoking_ids"] == {
            sid for sid, s in state["subtitles"].items() if s["status"] == "revoking"}
        consistent = consistent and revoking_set_ok
        heap_ok = all(
            state["subtitles"].get(sid, {}).get("status") in ("revoking", "revoked")
            for _, sid in state["revoke_heap"])
        return jsonify({
            "ordered": ordered,
            "consistent": consistent,
            "heap_ok": heap_ok,
            "index_size": len(indexed),
            "index_count_matches": state["index_count"] == len(indexed),
            "total_subtitles": len(state["subtitles"]),
            "seq": state["seq"],
        })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, threaded=True)
