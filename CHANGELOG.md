# Changelog

All notable changes are documented here. Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.10.0] - 2026-12-12

### 三态冷热分层与 AI 定期整理

- 新增三态生命周期：`active`（热库）/ `archived`（冷归档）/ `trashed`（回收站）。满库自动沉降进冷归档，不再把正常记忆扔进回收站（回收站只保留手动删除）。
- 热库默认容量从 500 提升至 2000，支持 `ownmem capacity [N|--reset]` 动态调整；已被取代的历史链（`superseded_by != ''`）不再占用热库容量配额。
- 修复满库「写入即死」问题：`add()` 强制排除刚写入的自身条目，并增加 14 天新写入保护期；写入同项目近 4 小时相近 `progress`/`process` 进度时给出 `supersedes` 接链提示。
- 新增自动整理与 AI 维护体检模块 `core/housekeep.py`：提供 `ownmem tidy [--apply]`、`ownmem archive/unarchive/archived`、MCP 工具 `housekeep_report` / `archive_memory` / `unarchive_memory` 及 WebUI 对应 API，支持安全冷沉降过时流水、检出碎片簇与超长条目（永不硬删、永不动 `always` 红线、全审计留痕）。
- 检索与备份全面支持冷归档：`search_memory` / `ownmem search --archived` 可按需检索冷库；`full_export` / `import_bundle` 支持 `archived` 完整备份并向后兼容旧备份；`wipe` 同步覆盖冷归档不留死角。

### 2026-12 代码审查修复

- 首页增加跨 Agent 交接示例。`ownmem demo` 打开合成交接回执，`ownmem demo --terminal` 在终端显示交接上下文。
- 修复：满库时 `restore` 恢复的条目会立刻被再次淘汰；`add --project global` 未归一为全局；踩坑复发记在已作废旧条而不是取代链链头。
- 修复：纯 MCP 会话每轮重复注入「上次进度」；被白纸/双断拦下的 MCP 读取被记成正常查询。
- 修复：嵌套事务改用 SAVEPOINT（内层失败只回滚内层）；旧版程序打开新版数据库时不再把 schema 版本写回降级；审计表新增 `memory_id` 索引。
- 修复：网关请求体无上限、无 socket 超时导致停机可能卡住；网关与审计台共用单实例锁。
- 修复：审计台逐轮召回的 metadata 数值字段未转义（导入恶意备份可造成存储型 XSS）；审计筛选的旧响应会覆盖新结果。
- 修复：CLI `answer-first` 缺少阶段校验；`link --agent` 未写入审计；`delete/restore/wipe/promote/discard` 失败仍返回 0；手动 `search` 不再记成召回轮次。
- 修复：MCP stdio 对非法 JSON 返回 -32700、`id: null` 不再被当作通知、参数错误与工具内部 TypeError 分开处理。
- 修复：README 与 Claude Code 文档里的 `SessionEnd` hook 位置错误（放在顶层会静默不生效）；更新过期的交接文档和接入说明。
- 测试：测试输出改为 GBK 安全的 ASCII 标记；新增本轮回归测试；基准测试同时检查「错误注入」。
- 构建：版本号单一来源；CI 覆盖 Python 3.14 并加入 ruff；pytest 配置去掉只有 pytest-asyncio 认识的选项。

## [0.9.1] - 2026-12-06

- 修复 Python 3.10 网关在复用上游连接时偶发返回 502。
- 修复 GitHub Release 工作流读取版本标签说明的方式。

## [0.9.0] - 2026-12-06

### 分类与跨 Agent 交接

- 新增记忆用途分类、审计台分类筛选与批量整理、会话分类范围。旧条目进入未分类，召回、MCP 工具、判重和待定区应用分类。
- 新增「进度与交接」分类。MCP 和 CLI 写入支持显式分类及本地自动判断，写入审计记录分类来源。
- 相比上一公开版本，新增逐轮召回审计、只读预览、来源引用、历史版本查询和备份恢复。会话身份识别、网关回退和待定区清理也已改进。
- 新增 `ownmem setup` 和 `ownmem demo`，用于生成客户端接入配置和体验合成数据审计台。

## [0.8.0]

> 0.8.0 未在本仓库打过 tag（历史被压缩进初始提交）。以下是当时的开发期记录，
> 其中个别条目实际随 0.9.0 发布，按版本升级时请以 0.9.0/0.9.1 的说明为准。

### 会话隔离和审计

- Hook 与 MCP 按客户端实例对齐。网关使用稳定会话 ID，身份未知时转发原请求。网关审计失败时回滚账目并转发原始字节。
- 待定区改用稳定编号，丢弃及过期清理同步移除关联摘录。旧库升级时清除无法关联的暂存和拦截正文摘录。隐身与双断会话跳过沉淀。
- 审计台提供逐轮召回和只读预览，记录条目、来源、命中原因与字数开销。会话回执分别记录注入轮次、MCP 查询和读取条目。
- 记忆支持来源引用、生效日期和历史版本查询。沉淀可追溯到来源条目，永久删除会清理引用和关联审计。
- 增加 `alias:` 术语、本地候选索引和中英文合成评测。推送版本标签后，GitHub 工作流构建并发布 wheel 和源码包。

### Added

- **Web 审计台治理闭环**：新增「07 / 治理」视图与抽屉就地编辑能力——支持直接在界面编辑记忆（内容/重要度/标签/项目归属，`POST /api/memory/edit`）、查看存量重复体检并一键挂取代链（`GET /api/duplicates` + `POST /api/memory/link`）、查看会话沉淀（`GET /api/digests`）以及合并导入 JSON 备份（`POST /api/import`）。
- **模型网关支持 Anthropic Messages API（`/v1/messages`）与 Prompt Cache 友好注入**：兼容多模态 `list` 形态的 `system`/`developer` 内容块（追加新 block 不破坏原有 `cache_control`），支持 `OWNMEM_PROXY_INJECT_POS=user` 将动态召回附加在最新一条 user 消息前；上游异常时返回规范 HTTP 502 JSON，且启用 `daemon_threads=False` 优雅停机。
- **`ownmem edit` 支持仅修改元字段与清空标签**：位置参数 `content` 改为可选，新增 `--clear-tags`，并与底层 `MemoryStore.update()` 统一为单一实现。
- **测试套件全面兼容 `pytest`**：封装 `test_v2_p1.py` / `test_v2_p2.py` 顶层执行并补齐脚本测试桥接与 `tests/test_audit_improvements.py` 回归套件，保留 `python tests/test_*.py` 直跑的同时开箱支持 `pytest`。
- **`ownmem retag` —— 改记忆的项目归属，带审计留痕。** 此前 `ownmem edit` 只能改内容/标签/重要度，`ownmem project` 只切「当前会话」的归属、并不动记忆本身，要给已有记忆换项目只能直接改库——那样改动不进审计台，与「每一步都有账」相冲。现在：`ownmem retag <id...> --project <名字>`，支持一次改多条；`--global` 退回全局（Windows 命令行里空参数会被吞，所以给的是显式开关而不是 `--project ""`）；不给目标项目时直接拒绝执行（别把「没写」当成「退回全局」）。**常驻规则（importance=always）默认不动**——recall 读常驻层时也按项目过滤，一条红线被打上项目标签后在别的项目的会话里就不再冒头，那等于悄悄降级了一条红线；确要改加 `--force`，审计里会留痕。审计新增 `retag` 事件。

### Fixed

- **已被取代作废的常驻规则（`always`）依然会被注入**：`store.pinned()` 补齐 `AND superseded_by=''`；`cmd_unreached`、`cmd_doctor` 注意力统计与 `store.decay_report()` 同步排除已作废的历史条目。
- **正反语义记忆被误判为 100% 重复 + 中英混排跨边界假 bigram**：`core/text.py` 从停用字移出否定字与高频实词字并加入正反极性保护，同时按连续汉字段切分 bigram、保留独立字母数字 token（如方案 A/B），`dedup.scan` 保持与 `text.similarity` 逐位一致。
- **模型网关流式 SSE 卡顿与审计留存用户原话**：`proxy._relay` 从 `resp.read(4096)` 改为 `resp.read1(4096)` 避免凑满 4KB 阻塞流式吐字；`proxy_inject` 审计只记查询字数，不再落盘用户原始提问摘录。
- **MCP Server 全量工具 SQLite 连接泄漏与权限边界**：每次工具调用结束后及时关闭连接；禁止模型直接写 `importance="always"`（自动降级为 `critical` 并提示用户）；`session_mode`/`session_view` 拒绝拼写错误；`memory_stats` 受 `ReadScope` 约束且不再泄露本机绝对路径。
- **`incognito` 模式下 `channel="auto"` 绕过模式拦截**：`policy.guarded_write` 先执行模式写闸门再跑质量闸门，并把 `supersedes` 校验、写入、挂链与审计合入同一事务（挂链失败自动回滚不留孤儿）。
- **取代链完整性与彻底删除清理**：`store.link_supersede` 新增防闭环、防覆盖已有 `supersedes`、防回收站条目挂链；`store._erase` 彻底删除时同步清理悬空取代链指针及早期无 `memory_id` 的待定区审计摘录；`store.record_recurrence` 改为事务内重读防并发丢计数。
- **Web 审计台跨平台兼容与口径对齐**：修复非 Windows 平台启动 `ownmem ui` 因 `ctypes.windll` 崩溃及实例锁失效的问题（`core/proc.py` 同步补齐 64 位句柄类型声明与本机时区）；修复 `/api/discard` 漏传 `agent="webui"`、`/api/memories` 带搜索词时项目筛选漏掉全局记忆、以及 `EVENT_LABELS` 缺失 `stage_discard` 标签。
- **其他边界修复**：`recall._when_keywords` 支持合并同一条记忆上的多个 `when:` 标签；`dedup.scan` 用全库构建多跳链索引防止筛选导致假断链；`bridge.read` 与 `policy.prune_staged`/`staged_stats` 容忍无时区时间戳。
- **改写记忆的审计只记新内容、不记旧内容——「这条改之前是什么样」永远查不到。** `cli.cmd_edit` 写的 detail 是 `改写内容｜<新内容>`，而 `retag` / `supersede` 都是「旧｜新」。改写是「新事实覆盖旧事实」的操作，旧的那半句消失了恰恰是最该留的一笔；只记新内容等于账本只记录了结果、丢掉了过程。现在 detail 改为 `改写内容｜旧：…｜新：…`（只改内容时才带旧/新，仅改标签或重要度时不重复记正文）。顺带补上底层 `MemoryStore.update()`：它过去**一个字都不记**（CLI 走的是裸 SQL，绕过了它），现接受可选 `agent`/`session_id` 并写同一口径的审计。回归：`tests/test_fixes.py` 新增第 15 组 4 条断言（CLI 留痕带旧内容、同时带新内容、底层 update 确实改写成功、底层 update 也留账且带旧内容），全量 10 个脚本 358 项全绿。⚠️ 历史缺口：本次改动之前的改写只有新内容，旧内容无法事后复原（`ownmem edit` 是就地覆盖，不留副本），该段历史留白。

- 场景规则耗尽预算时，无条件常驻规则仍会进入常驻段。预算跳过的规则不会进入相关记忆段。

- 编辑当前版本时，判重会跳过它自己已取代的旧版本，同时继续检查其他相似记忆。

- `ownmem duplicates` 会沿取代链检查间接关联，避免把同一条链的两个版本报成独立重复。

- **Hook payload 与 MCP 首行带 BOM 时整条链路失效。** Windows 上 PowerShell 管道、部分编码器会在 JSON 前塞一个 U+FEFF，而 `str.strip()` 不吃它（U+FEFF 不是空白字符）：hook 侧 `json.loads` 判非法后把整段 JSON 当成 prompt 去检索，召回出来全是噪音且看不出哪里坏了；MCP 侧整行被丢掉，服务端只留一句「忽略非 JSON 输入」。新增 `core.text.strip_bom`，CLI 的 hook payload 解析与 MCP stdio 读行都先过它。回归测试见 `tests/test_fixes.py` 第 11 组。

- **Hook recall silently failed on non-UTF-8 Windows.** `cli._fix_console` reconfigured only stdout/stderr — stdin stayed on the pipe default (GBK), so the hook payload either decoded to mojibake or raised `UnicodeDecodeError`, which `_read_stdin_safe` swallowed as `ValueError`: every recall returned an empty injection with exit 0 and no trace of an error. stdin is now reconfigured to UTF-8 like `mcp_stdio` has done all along.
- **Gated pinned rules crowded real memories out of recall.** Memories rejected by the `when:` scene gate still carry `ALWAYS_PIN_SCORE` inside `search.rank`, but the related-memory search only compensated `limit` for the pinned entries that *passed* the gate. With several gated rules the top-N slots were all occupied by rejected pinned entries and genuinely relevant memories never entered the candidate list (reproduced: 9 gated + 1 pinned + 3 relevant, query hit the topic, 0 relevant injected). `limit` now also compensates for `gate_closed`.
- **`ownmem budget --reset` was dead code** — the "show current values" branch returned first whenever `--recall/--always` were absent, so a bare `--reset` displayed the values and kept them. The reset branch now runs first.
- **`ownmem mode <typo>` silently fell back to `normal` with exit 0** — on a privacy tool, "I thought I was incognito" is the wrong failure direction. `mode` and `view` now validate the input against `MODES`/`VIEWS` plus aliases and exit 1 with the valid options on stderr; the fallback stays for internal callers only.
- **`ownmem digest --session-end` ended the session but never wrote the digest**, contradicting its own help text, and then printed "no digest yet" for the session it had just ended. It now ends the session *and* saves the digest (same output path as `session-end`).
- **`ownmem edit` could leave a half-updated row and bypass dedup.** With autocommit, the content/tags UPDATEs landed before the importance validation failed (exit 1) — the row was changed, `updated_at` was not refreshed and no audit event existed. All validation (importance, length, near-duplicate via `find_duplicate`) now happens before any write, and the update + audit land in one transaction. `--tags` also stores a JSON array like `store.add` (raw strings made `_row_to_dict` fall back to `[]`, silently killing `when:` gates), and the misleading no-op `conn.commit()` was removed.
- **`store.link_supersede` was check-then-act**: two concurrent linkers could both pass the "not yet superseded" check and the second write overwrote the first — exactly the fork the chain design forbids. It is now a conditional `UPDATE ... WHERE superseded_by=''` + rowcount check inside a transaction (link + audit atomic); the loser gets a clear refusal.
- **Webui XSS via `importance` fallback.** `IMP[x.importance] || x.importance` interpolated the raw fallback into `innerHTML` in three places. Unreachable through normal writes (store normalizes), but `backup.import_bundle` inserts rows verbatim — a crafted or tampered backup JSON would execute script on console open (no CSP as second line of defense). All three sites now escape the fallback, and `import_bundle` normalizes `importance/kind/status` to the valid enums and skips non-dict rows (which previously crashed `row.items()` with `AttributeError`).
- **`purge` / `wipe --hard` were not atomic across their statements.** A crash (or the hard thread-kill below) between `DELETE` and the audit-detail wipe left "memory deleted, excerpt still in the ledger" — the opposite of the purge promise. Both now run their statements + audit events in one transaction (`VACUUM` stays outside, it cannot run in one).
- **"Stop service" hard-killed in-flight write threads.** `ThreadingHTTPServer.daemon_threads=True` meant `serve()` returning killed requests mid-write. The webui server now runs with `daemon_threads=False` (server_close joins in-flight requests) and a per-request socket timeout so a stuck client cannot turn graceful shutdown into an infinite wait.
- **Audit console had no clickjacking protection** — any page could iframe `127.0.0.1:8787` under lure content. All responses (including `/api/export`) now send `X-Frame-Options: DENY` + `Content-Security-Policy: frame-ancestors 'none'`.
- **Blind review could be undone by the model itself.** `session_view` had no ratchet (unlike `session_mode`'s tighten-only rule), and `search_memory` / `divergence_report` / `duplicates_report` / `last_progress` ignored the view entirely — one tool call re-exposed what blind-review was hiding. The view now tightens only (normal/cross-check → result-only → blind-review), and those tools filter or refuse under blind-review, matching recall's semantics.
- **Webui connection init raced.** First concurrent requests could both run the DDL (one got `database is locked` and a bare traceback); `db.connect` now takes a lock around first-init, and webui handlers open the connection inside the try block so failures return JSON 500 instead of a stack trace.
- Frontend: the overview "recent activity" timeline rows did nothing on click (or opened a stale group — `openEvents` always read `#audit-list`'s groups instead of the rendering container); the live 5s audit polling silently stopped after switching views and back (state said live, timer was dead); `KEY_EVENTS` was frozen before `/api/meta` merged backend event types, so e.g. `backup_restore` never showed in the default filtered view.
- `delete`/`restore` (CLI and webui) and webui mode/view switches now batch with their audit events in one transaction; the no-op `conn.commit()` calls on autocommit connections were removed.
- Missing `EVENT_LABELS` entries (`view`, `answer_first`, `shutdown`) made the CLI/audit console show raw English event names.
- `tests/test_attention.py` had a tautological assertion (`X or pinned_gated in hot`, the second half already proven true) and set `OWNMEM_HOME` after importing `ownmem` (harmless only because `db.home_dir()` is lazy); both fixed.
- Recall renders full entries by default and charges based on the rendered length. The top relevant hit may exceed its configured budget when it would otherwise be omitted.
- **MCP stdio server could be killed by Chinese input on Windows.** Only stdout/stderr were reconfigured to UTF-8; stdin stayed on the pipe default (GBK without `PYTHONUTF8`), and a decode error escaped the read loop. All three streams are now reconfigured with `errors="replace"`.
- `sys.exception()` in the webui error handler is 3.11+; the project supports 3.10. Replaced with `sys.exc_info()[1]`.
- **Audit-console export could be force-downloaded by any web page.** `/api/export` was a GET without the custom-header requirement, so a cross-site navigation/iframe could dump the whole privacy ledger. Export now requires `X-OwnMem-UI` like every write; the frontend uses a button + `fetch` instead of a bare download link.
- **Staging area lost entries and metadata.** `stage/promote/discard` did read-modify-write on a JSON blob without a transaction (concurrent hooks could overwrite each other), and `stage()` dropped `kind/project/importance/tags`, so promoting a staged pitfall silently became a global conclusion. All staging paths are now transactional, metadata is stored with each staged item and restored on promote.
- Search results were silently capped at 30 (`min(limit, 30)`), breaking web pagination totals and `search --limit 50`. The cap is removed.
- Gateway proxy: thread-local connection pool never hit (one thread per request) and leaked sockets — replaced with a lock-protected global idle pool; POST retries could double-bill when the *response* phase failed — retries now cover only the request phase; non-object JSON payloads crashed `.get` instead of failing open; chunked request bodies were silently dropped; `ConnectionAbortedError` (Windows client cancel) was uncaught; `/ownmem/health` leaked a DB connection on error.
- `ownmem unreached` distinguishes records that were previously recalled from records that the configured probes missed.
- `sessions.touch_session` could raise `IntegrityError` when two processes created the same session concurrently; now `INSERT OR IGNORE` + re-read.
- Capacity eviction could trash `always` rules when overflow was large enough (the comment promised "never", the code only sorted them last). `always` entries are now skipped outright.
- `store.purge` ran a full `VACUUM` on every single purge, blocking concurrent writers; removed (hard wipe still vacuums).
- Webui `?limit=` had no upper bound (`?limit=1e9` was honored); now capped at 10000 with graceful fallback on invalid values.
- Near-duplicate detection includes superseded entries when ranking candidates, so it can recognize restatements of outdated conclusions.
- `ownmem edit` did not update `updated_at`, so a just-rewritten conclusion still looked months old in the audit console.
- The gateway self-test checked for a hard-coded header (`OwnMem 自动召回`) that `recall_context` no longer renders: 3 cases failed and 2 more passed vacuously (`not in` was always true). The test now imports `RELATED_HEADER` from the implementation, so all 11 cases are real assertions again.

### Added

- **`ownmem discard` 现在会留一笔「发生过丢弃」的账（只记条数与编号，不记内容）。** 此前 `promote` 写审计、`discard` 完全不写，discard 成了全库唯一不留账的写操作——「用户丢弃过什么」永远查不到，对不上「每一步都有账」。内容不留是对的（用户明确说不要的东西，审计台也不该再存一份摘要），所以新增 `stage_discard` 审计事件只记条目数与 sid。回归：`tests/test_fixes.py` 新增第 14 组 5 条断言（确实删掉、待定区清空、留了审计痕迹、审计里不出现内容原文）。
- `tests/test_fixes.py` grew a 2026-11-17 batch: gate-crowding recall regression, concurrent `link_supersede` (no fork), and subprocess-level CLI checks for `budget --reset`, `mode`/`view` typo rejection, `digest --session-end` persistence, and `edit` validation/dedup/audit behavior.
- CI now runs on `windows-latest` as well (the project is Windows-first: GBK pipes, cmd/vbs launchers, CRLF), installs the package and smoke-tests the `ownmem` entry point, and includes `scripts/test_gateway_proxy.py` (the only `/responses` wire-format coverage) in the suite.
- **Backup closure: full export + import + SQLite snapshot.** New `core/backup.py` unifies the export format (memories, trash, audit, sessions, digests, settings — transient session keys excluded). `ownmem export --json` and the webui export now produce the same full bundle; `ownmem import <file>` merges by id (audit untouched), `--replace --yes` restores the whole ledger including audit; `ownmem backup [--out]` takes a consistent WAL-safe SQLite snapshot via `conn.backup()` without stopping services.
- Configurable recall preview: `recall_preview` setting / `OWNMEM_RECALL_PREVIEW` env (0 = full injection, the default; >0 = truncated preview style, charged at the truncated length).
- `tests/test_fixes.py` (29 checks) covering the recall fix, staging metadata/concurrency, backup round-trips, search cap, pure-BM25 dedup candidates, concurrent session creation, gateway fail-open/chunked/injection, and capacity protection; 8 new webui checks for export CSRF, full-bundle shape and limit caps.
- `ownmem duplicates` — full-library near-duplicate audit. Lists similar pairs, marks whether a supersede link already exists, groups them into clusters and suggests a concrete action. Reports only; never auto-merges.
  - `--min`, `--since`, `--project`, `--unlinked`, `--full`, `--json`, `--topics`.
- `ownmem link <old> <new>` — link two **existing** memories without writing a third copy. Useful when a newer entry already covers an older one.
- `duplicates_report` MCP tool, so an agent can check for duplicates from inside a session.
- `ownmem doctor` now reports the number of near-duplicate pairs that are not linked.
- `--topics` report: topic clusters, single-day write bursts and oversized entries — the "same thing rewritten five times" kind of redundancy that literal similarity cannot catch.
- `tests/test_dedup.py` (13 checks) covering the fix, scan correctness, equivalence with the original similarity function and read-only behaviour.
- English README, contribution guide, issue/PR templates, changelog and CI workflow.

### Changed

- Recall hit-counting and audit writes are batched in one reentrant `db.transaction` (one WAL flush per recall instead of a dozen); BM25 corpus statistics are cached with a content fingerprint (max 4 libraries); dedup candidates are ranked by pure BM25 (`weighted=False`) so pinned rules no longer occupy candidate slots unconditionally.
- Near-duplicate scanning precomputes token sets and preserves the similarity scores from `text.similarity`.
- Test fixtures and scripted examples were replaced with synthetic, neutral content. No real memory entries, personal names, account metrics, or machine-specific paths remain in files tracked by git.

## [0.7.0] - 2026-11-08

Initial public release (MIT).

- Four session modes: `normal` / `incognito` / `blank` / `ghost`.
- Automatic recall through hooks, plus a model gateway for agents without hook or MCP support.
- Three ledgers (`conclusion` / `process` / `pitfall`), project isolation, session digests, session views.
- Supersede chains, pitfall recurrence counters, importance-weighted decay, injection budgets.
- Write-side quality gate with a staging area for uncertain content.
- Zero-dependency MCP stdio server (18 tools) and a local web audit console.
