# 会场字幕投屏系统

会场投屏掉线场景的字幕导播系统：导播页录入字幕并开播，独立投屏页预取字幕、按许可播出，支持断线续播、撤下字幕与重连。长节目单（2 万条）下预取定位与单条查改均为对数级。

## 启动

```bash
docker compose up --build
# 导播页  http://localhost:8000/
# 投屏页  http://localhost:8000/screen
```

本地开发（无 Docker）：

```bash
pip install -r app/requirements.txt
python app/app.py          # 或 gunicorn --workers 1 --threads 16 --chdir app app:app
```

> 状态保存在单进程内存中，必须单 worker 运行（多线程 + 单把锁串行化）。

## 规则与协议

- **录入**：导播按开播后的起止秒录入字幕，服务端校验互不重叠（首尾相接允许；已撤下字幕的时段可复用）。录完后点「开播」。
- **预取与许可**：投屏页在线时每秒 `GET /api/prefetch`，服务端返回窗口 `[elapsed, elapsed+5s)` 内的字幕，每条附带 `license_expiry = now + 5s`（许可自发出起 5 秒）。
- **断线续播**：投屏页用缓存字幕按原时段续播；许可到期即丢弃并清屏。网页右上角「模拟掉线/模拟重连」按钮可演示。
- **撤下**：导播 `POST /api/subtitles/<id>/revoke`，受理后立即停发该条许可，状态转「撤下中」；撤下通知进入待发集合，在下一轮预取响应的 `revoked` 列表里一次性投递给在线投屏并出队。
- **腾出原时段**：只有收到投屏的清除确认（`POST /api/subtitles/<id>/ack`），或旧许可全部到期（到期最小堆惰性结算），状态才转「已撤下」并从时段索引摘除，原时段才允许补录复用。
- **补录即发**：补录字幕若仍命中当前预取窗口，下一轮预取立即为其发放许可。
- **不复播**：「撤下中/已撤下」字幕永不再发许可；投屏端用墓碑集合拦截晚到的旧响应；重连不会复活字幕。重复确认幂等。

## 数据结构与复杂度

| 操作 | 旧实现 | 现实现 |
| --- | --- | --- |
| 预取定位 | 全表扫描 O(n) | Treap floor/后继定位 O(log n)，定位后只遍历窗口内命中的可播字幕 |
| 撤下通知 | 全表扫描 O(n) | 待发集合 `pending_revokes`，每轮只处理待发项，投递即出队 |
| 到期结算 | 全表扫描 O(n) | 最小堆 `(licensed_until, id)`，只弹本轮到期项；失效堆项惰性丢弃 |
| 单条补录 | 全表扫描 O(n) | Treap floor + gte 相邻比较 O(log n)，插入 O(log n) |
| 撤下 / 清除确认 | O(n)（随全表结算） | 字典 O(1) + Treap 删除/堆操作 O(log n) |

- **Treap**：按 `(start, id)` 排序的随机平衡 BST，保存所有仍占用时段的字幕（scheduled/revoking）；已撤下即摘除，墓碑保留在字典里保证永不复播。
- **共同处理顺序**：预取、补录、撤下、清除确认全部在同一把锁内串行执行，并按受理顺序分配单调递增 `seq`（每个响应都带），并发结果等价于按 `seq` 全序依次处理。
- 投屏调试区（点右上角「调试」）显示**最近一轮实际检查的字幕条数**：定位探测数、窗口检查数、撤下通知数、到期检查数及在档总数；导播页顶部同步显示同一组数字。

## 长节目单

- 静态文件 `app/static/long_program.json`：20000 条互不重叠字幕（6s 槽位、5s 显示、1s 间隙），紧凑 JSON 约 1.7MB，浏览器可快速载入。
- 导播页点「载入长节目单（20000 条）」，或直接 `POST /api/subtitles/bulk`（body 同 JSON 结构），服务端整体校验后一次性重建 Treap。
- 重新生成：`python3 tests/gen_long_program.py [条数] [输出路径]`。
- 实测 2 万在档字幕时，每轮预取实际检查约 10–25 条（≈ log₂n + 窗口命中数），与节目单总长度无关。

## 测试

```bash
# 服务端协议冒烟测试（约 25 秒，模拟导播+投屏全流程）
python3 tests/smoke_test.py http://localhost:8000

# 并发与对数级复杂度自测（2 万条节目单 + 多线程并发预取/补录/撤下/确认）
python3 tests/concurrency_test.py http://localhost:8000

# 投屏端缓存/许可逻辑测试
node tests/screen_logic_test.js

# 容器内跑全部测试
docker compose --profile test up --build --abort-on-container-exit smoke concurrency
```

辅助接口：`GET /api/debug/verify` 返回 Treap 有序性、索引与状态一致性、堆项有效性等不变量；`GET /api/state?full=1` 可全量回传字幕（默认只回传窗口工作集、全部撤下中和最近已撤下记录，避免长节目单下大响应）。

## 演示断线撤字幕

1. 导播页录入几条字幕（如 2–8s、10–16s、20–26s），点「开播」。
2. 投屏页点「模拟掉线」：缓存字幕继续按原时段播，许可到期（约 5 秒）后清屏。
3. 掉线期间在导播页「撤下」一条当前/待播字幕：状态变「撤下中」，约 5 秒（旧许可到期）后自动变「已撤下」。
4. 投屏页点「模拟重连」：被撤字幕不再出现，其余字幕照常播出。
5. 在线时撤下：投屏约 1 秒内清除该条并确认，导播页随即显示「已撤下」，原时段可立即补录。

## 目录

```
app/app.py                    Flask 后端（Treap 索引 + 到期堆 + seq 全序状态机）
app/templates/director.html   导播页（含长节目单一键载入、预取检查条数展示）
app/templates/screen.html     投屏页（调试区显示最近一轮实际检查条数）
app/static/screen_logic.js    投屏端缓存/许可纯逻辑（页面与 node 测试共用）
app/static/long_program.json  20000 条长节目单（可由生成脚本重建）
tests/smoke_test.py           服务端端到端冒烟测试
tests/concurrency_test.py     并发与对数级复杂度自测
tests/screen_logic_test.js    投屏端逻辑测试
tests/gen_long_program.py     长节目单生成器
```

## 已知限制

- 状态在内存中，重启即丢失；单进程单 worker，未做水平扩展。
- 未做鉴权与多会场隔离。
- 时钟以服务器为准，客户端用偏移量对齐，未做 NTP 级校准（5 秒许可尺度下足够）。
- Treap 用递归插入/删除，期望深度 O(log n)；已把递归上限调到 10 万，理论极端退化（概率极低）下超深树仍可能触顶。
