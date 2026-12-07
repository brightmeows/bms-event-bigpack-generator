# bms-event-bigpack-generator

## 项目定位

以 manbow 活动数据为权威源生成活动大包：快照冻结、取件决策、下载、解压与命名、HQ 化、4GiB 切分打包、清单与 SHA-256。解压、命名与 HQ 转换复用 `bms-resource-scripts`（本仓库以 path 依赖安装其发行包），不重复实现该流水线。

文档分工：命令用法见 [README.md](README.md)，执行口径与第一组产出见 [docs/requirement.md](docs/requirement.md) 与 [docs/requirement-append.md](docs/requirement-append.md)，包内模块契约见 [src/bofgen/AGENTS.md](src/bofgen/AGENTS.md)。

## 管道

`snapshot` → `select` → `download` / `browser` → `process` → `update-plan` → `pack` / `delta` / `sabun`，
`update` 把其中一轮完整编排成一条命令，`migrate` 登记已上传网盘的归档，`status` 查看进度。

| 子命令 | 作用 |
| --- | --- |
| `snapshot` | 冻结 manbow 数据快照到暂存目录（区分已揭示作品与 FINAL STRIKER 占位） |
| `select` | 生成取件决策表与歧义清单；人工覆写写 `selection-overrides.json` |
| `override` | 参数式写入或查看人工覆写（picks/skip 必须写 reason，URL 必须是当前候选） |
| `download` | 自动下载 GDrive/Dropbox/MediaFire/自建直连，失败重试与备用链接 |
| `retry-failed` | 按结构化错误类型重跑下载失败的作品，默认 network/truncated |
| `browser` | 用 agent-browser 兜底 OneDrive/MEGA 等需要浏览器会话的来源 |
| `process` | 解压、按 BMS 命名、递归 HQ 化；成功后删除原始包，失败保留 |
| `pack` | 按 4GiB 切分、生成 7z、`manifest.csv` 与 `SHA256SUMS` |
| `delta` | 归档清单对账（当前目录减去已交付清单），一次产出 type 1/2/3 更新包；新批次不再重打全集，只出增量 |
| `sabun` | 抓取 Stella BOF22 差分，下载匹配后产出 type 4 APPEND-SABUN 包 |
| `update` | 一轮更新一次到位：数据源同步、冻结、裁定、修订检出、下载、重解、type 1/2/3、type 4；失败即停并给指引，重跑续传 |
| `migrate` | 把已上传网盘的归档标记 `migrated`（哈希以 `SHA256SUMS` 为权威，本地存在时先核对） |
| `adopt` | 新机接续：校验接续件与归档、按 freeze sha 重放快照、按序解包、按 `_PACK.json` 清理改名与删除、重跑基准与校验；默认 dry-run |
| `status` | 汇总已下载、已处理、待下载、待浏览器与失败数；`--json` 输出完整状态与门禁阻断项 |

## 新设备上手

clone 后按序执行，任一步失败先解决再继续：

1. 安装 uv 与 Python 3.12 以上
2. `uv sync`：依赖连同 `bms-resource-scripts`（git 依赖）一并装好，无需同级目录
3. 确认外部命令可用：`7z`（打包）、`flac`（HQ 化）、`agent-browser`（浏览器兑底，可选）；不在 PATH 时写配置文件 `[tools]` 段指定完整路径，格式见 README
4. 设置路径：写配置文件 `[paths]` 段（暂存、作品目录、大包输出三个键，示例见 README）或设 `BOFGEN_*` 环境变量；不配置则用默认 `~/BMSCharts` 布局（Windows 同构）
5. `pre-commit install`：安装提交钩子

## 命令

提交前钩子与 `bms-resource-scripts` 同一套（ruff、format、ty、markdownlint、中文引号、混淆字符、提交信息）。钩子只检查不写入；本仓库不配置 CI。

```bash
pre-commit install       # 安装 pre-commit 与 commit-msg 钩子
pre-commit run --all-files
uv run ruff check --fix . && uv run ruff format .   # 修复
uv run ty check
```

## 约定

- 权威源唯一：ruff/ty 配置在 `pyproject.toml`，打包口径在 `docs/requirement-append.md`，产出记录在输出目录的 `manifest.csv` 与 `SHA256SUMS`；代码与文档不重复这些事实。
- 目录：默认 `~/BMSCharts/Cache/BOF22Packs/`（暂存）、`~/BMSCharts/Events/BOF22/`（作品）、`~/BMSCharts/Events/BOF22-Packages/`（输出）；可用仓库外配置文件或 `BOFGEN_*` 环境变量覆盖（优先级环境变量 > 配置文件 > 默认布局），配置文件查找与 `[tools]` 命令路径见 README。
- 包名 `<event>-<date>-<type_order>-<type>-<startno>-<endno>.7z`；单包压缩前严格小于 4GiB；归档根直挂作品目录。
- 取件规则：最高音质加最高画质自动判定，无法判定的歧义项列清单人工确认；覆写必须写 `reason`。
- 打包类型与冻结口径：分包只按两条死线——类型（type 1/2/3 必拆）与单包 4GiB（触线才拆）；
  包名区间按类型全序号：type 1 首包接续第一组末端（当前 197），type 2 首包 001；历史层保留原名。
  历史归档一律保留，任何已交付归档都不删除、不覆盖；同类型新批次以当前日期生成全集包并追加
  `manifest.csv`、`SHA256SUMS` 行，不清理旧行。第一组交付包（20261011-*）同样永久保留。
  每次执行前先同步最新数据并冻结快照。执行口径见 docs/requirement-append.md 第七节与第十节。
- type 4 APPEND-SABUN 只装 Stella 差分，不混入本体修订；差分按原文件名与包内相对位置整理，
  BMS 与主 BMS 同目录，解压覆盖到作品库即用；未匹配项写暂存目录 `sabun-manual.md`。
- type 4 增量：`pack --type 4` 出包前把 `sabun-build` 复制到 `sabun-pack`，在副本上按全部已交付
  SABUN 归档的文件 CRC 并集剪枝，与任一已交付版本一致的内容不重复交付；出包失败不破坏原树。
  `sabun` 抓取缓存需 `--refresh` 才重抓列表，`update` 已固定该开关。
- 历史归档：`pack` 启动时把早于本次冻结日、已在 `SHA256SUMS` 登记的归档自动补进输出目录的 `historical-archives.json`，本轮产出仍可改名重打；已上传网盘的归档在条目标 `migrated: true` 后可从本机删除，`pack` 对其不要求本机存在；`pack` 校验清单与 manifest/SHA 引用的非 migrated 归档，缺失或目标命中历史清单时拒绝出包。
- 失败门禁：`download` 与 `process` 有逐作品失败返回非零；`delta` 出包前要求“已揭示、未 skip、不在基准”的作品都有合法目录，否则拒绝出包；`pack` 对未就绪或校验失败的作品拒绝出包。浮点 WAV 与源包损坏 WAV 保留原样、仅记警告（理由与判据见需求补充文档）。
- 歧义门禁：全量 `download` 只拦尚未落地（没有合法作品目录）的作品，已交付作品的遗留歧义不拦路；`--only` 仍逐个检查指定作品。
- 状态文件是唯一进度来源：`freeze.json`、`selection.csv`、`downloads.json`、`process.json`、`update-round.json`、`failed.md`、`manual.md`；报告由状态重建，不手工修补。
- 复杂度豁免集中登记在 `pyproject.toml` 的 `[tool.ruff.lint.per-file-ignores]`，新增豁免必须写明理由。
- 归档文件级清单（`archive-manifest.json`，暂存目录）是差量对账的基准状态：`pack` 成功后自动追加本次归档的清单，`delta` 对有本体而无清单的归档现算回填；接续迁移时建议随迁，缺失时可从网盘取包现算重建。
- 提交信息遵循 Conventional Commits（简中），scope 用模块名（如 `download`、`pack`、`hooks`、`agents`）。

## 诊断注意

- `bms-resource-scripts` 是 git 依赖（branch main，`uv.lock` 锁定具体版本），任意机器 clone 后 `uv sync` 直接成功；跟进上游改动跑 `uv lock --upgrade`。
- GDrive 大文件会出现病毒扫描确认页：HTML 响应一律判失败，`download` 会自动解析确认链接并回退直连；配额受限是文件级的，换 IP/代理无效——重试秒结束且持续失败时等窗口重置（实测十余小时自愈），不盲目重跑。另一种症状是连接层限流：批量下载集体 SSL EOF，python 层断而 curl 通，实测约 2 小时自愈，同样等放行后一次补齐。
- 截断归档在下载层拦截：zip 查尾部 EOCD，7z/rar 用 `7z l` 列表校验；存量 raw 在跳过前也复检，坏包移到暂存目录 `cache/invalid-raw/` 后重新下载。数据区损坏仍由 `process` 解压暴露。
- `process` 解包在同一文件系统的暂存目录完成命名、HQ 化与校验，旧目录先移到暂存备份，换名成功后再删除；中途被杀不会留下半截作品目录，下次 `process` 会恢复旧目录或丢弃未换入的暂存。仍不要套短 timeout，HQ 化耗时长。没有原始包时 `--force-reunpack` 直接判失败，不再静默 skipped。process 运行期间也不要并发跑 `delta`。
- MEGA 直连在本机网络不通，但经 agent-browser 的浏览器会话可下载；匿名配额耗尽时页面报 Transfer quota exceeded，换代理出口可继续。百度与蓝奏等仍建议手动取回。
- `download` 与 `browser` 串行执行：并发跑会互相覆盖 `downloads.json` 丢状态；`browser` 全队列跑前确认 raw 里没有已打包作品的原始包——打包会清理 raw，而 `browser` 按 raw 是否存在跳过，会无谓重下已交付作品。
- 执行顺序 `update-plan` 先于重解（`download --force` / `process --force-reunpack`）：它抓的 sha512 基准清单是重解前状态，重解后重跑即重抓，基准丢失就无法算差量。
- `update-round.json` 以冻结快照的 sha256 与日期为轮次身份：同轮重跑保留 `done_revisions`，重新冻结即重置；它只服务断点续传，不随新机接续迁移，删掉只会让下一轮重新处理全部修订。
- 三类型打包顺序：修订重解先行 → 类型包（`pack --type 1/2`）→ `pack --type 3` 最后；UPDATE 打包前从计划中剔除已随本批类型包交付的修订（重解先于类型打包即视为已交付，否则重复装包）。
- 从归档解出基准做 sha512 差量比对时，清单根必须取解包出的作品子目录（相对路径与当前清单键对齐）；直接用解包根会让目录名前缀导致键全部错位，把整个作品误判为变更（2026-10-17 实测 30 个作品 2.75 GiB 假差量，真差量仅 15 个 0.38 GiB）。
- UPDATE 包不表达删除与改名：应用或从包重建作品库后，按编号检查并删除改名作品残留的旧目录（2026-10-17 No.162 实锤）。
- sabun 抓取结果缓存在暂存目录 `sabun-entries.json`，重跑不加 `--refresh` 会一直读旧缓存、漏掉新差分（2026-11-13 实锤：缓存停在 10/29，站点已有 11 月新帖）。
- 新机接续按 README“新机接续”节执行：历史快照从 manbow-event-data 按冻结时点 commit 重放（`freeze.json` 的 sha256 锚定验证），overrides 随接续迁移；口径见 docs/requirement-append.md 第八节。
- FINAL STRIKER LIST 的作品表要用真浏览器渲染后提取（agent-browser），readable 抓取只回 headline，拿不到表。
- 数据源仓库每小时自动抓取出 PR，禁 merge commit 需 squash 合并；数据未到位时可 `gh workflow run update-hourly.yml -R brightmeows/manbow-event-data` 手动触发。
- `flac` 命令行编码器不支持 32 位浮点 WAV（format type 3），转换失败后保留原文件并记警告。
- `update-plan` 检出基准取最近交付冻结日（从 manifest.csv 归档名推导）对应的 dated 快照，缺失才回退
  最新 dated 并告警：未交付轮晋升的基准快照不会再漏检修订（2026-12-07 No.449 实锤的机制化修复）。
  基准快照仍按“上一轮冻结日”落盘，同日重冻不生成当日中间态快照。
- 取件候选的注释前置/后置因作者而异，作者标签也会说谎（No.371“本体+追加”实为单谱面差分）：
  修订重解有内容证据门，解包结果音频或谱面全失即拒绝换入并保留旧目录；歧义覆写前先核对内容
  证据，不轻信标签文字。
- 公開終了（撤包）作品的目录保留原地（作者明示“保管はご自由に”），delta 门禁放行并记 warning，
  不参与出包。
- 未交付的缺陷草稿归档可删除并同步清理 SHA256SUMS/manifest.csv 行；历史不可变约束只针对已
  交付（已上传或确认保留）的归档（2026-12-08 旧污染包 001-468 处置实锤）。
- HQ 转换按目录逐层执行（`process` 会递归子目录，如 `keysounds/`），调用 `bms-resource-scripts` 的函数本身只处理单层。
- 使用前确认外部命令存在：`7z`（打包）、`flac`（HQ 化）、`agent-browser`（兜底下载）。
