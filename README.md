# bms-event-bigpack-generator

BMS 活动大包生成器。以 manbow 活动数据为依据，自动完成：快照冻结、取件决策、原始包下载、解压与目录命名、HQ 化、按 4GiB 切分打包，以及清单与 SHA-256 校验。

第一组 BOF22 大包的执行口径见 `docs/requirement.md` 与 `docs/requirement-append.md`。

## 环境要求

- Python 3.12 以上，使用 [uv](https://docs.astral.sh/uv/) 管理依赖
- `7z`（打包）、`flac`（HQ 化）；命令不在 PATH 时可在配置文件 `[tools]` 段指定路径
- [bms-resource-scripts](https://github.com/brightmeows/bms-resource-scripts)，git 依赖自动安装（branch main，版本由 `uv.lock` 锁定）
- 可选：`agent-browser`（OneDrive、MEGA 等需要浏览器会话的来源）

## 使用

```bash
uv sync

# 1. 冻结快照（来源为 manbow-event-data 抓取到的 events/<id>.toml）
uv run bofgen snapshot --source ~/Codes/manbow-event-data/events/152.toml \
  --details ~/Codes/manbow-event-data/events/152.details.toml

# 2. 生成取件决策表与歧义清单
uv run bofgen select
# 人工确认歧义项后用 override 写入覆写（URL 必须是当前候选，picks 与 skip 都要 reason）
uv run bofgen override <编号> --picks <url> --reason "取哪个包"
uv run bofgen override <编号> --skip --reason "测试作"
uv run bofgen override <编号> --show

# 3. 下载（GDrive/Dropbox/MediaFire/直连自动；受限来源进手动队列）
uv run bofgen download            # 可加 --only 1,2,3 / --force
uv run bofgen retry-failed --dry-run        # 只重跑 network/truncated 类失败
uv run bofgen retry-failed --kinds quota,html
uv run bofgen browser --save-state  # 用 agent-browser 处理 OneDrive 等

# 4. 解压、命名与 HQ 化（成功后删除原始包）
uv run bofgen process

# 5. 打包（存在未就绪或校验失败的作品时拒绝打包）
# 打包前先列出输出目录现有归档，向用户确认哪些是历史归档，写入 historical-archives.json
uv run bofgen pack --type 1 --dry-run  # 先看切分（增量轮，自动排除已打包编号）
uv run bofgen pack --type 1

# 6. 后续批次（已交付包冻结不变；修订重解先行，更新包最后出）
uv run bofgen update-plan                          # 检出修订作品（快照对比，引导重解）
uv run bofgen download --force --only <修订编号> && \
  uv run bofgen process --only <修订编号> --force-reunpack
uv run bofgen download --only <新作品编号> && uv run bofgen process --only <新作品编号>

# 7. 生成更新包：对账一次产出 type 1（新作品）/ type 2（新 FS）/ type 3（差量）
uv run bofgen delta --dry-run                      # 先看对账报告（暂存目录 delta-report.json）
uv run bofgen delta                                # 出包并自动与预期对账

# 备选：按单类型手动打包
uv run bofgen pack --type 2 --only <FS 编号列表>    # 新 FS 组
uv run bofgen pack --type 1 --only <编号列表>       # 打指定编号（如按目录减去已交付算出的增量）
# 或省略 --only：自动排除已打包编号，只打未打包的增量
uv run bofgen pack --type 3                         # 只装变更文件的 UPDATE 差量包

# 8. Stella 差分包（type 4 APPEND-SABUN）
uv run bofgen sabun --dry-run   # 抓取 Event=BOF22 与全站近月条目，下载、匹配、整理
uv run bofgen sabun             # 整理后出包；未匹配项见暂存目录 sabun-manual.md

# 9. 一轮更新一次到位（第 6-8 步的编排；失败即停，修复后重跑续传）
uv run bofgen update --source ~/Codes/manbow-event-data/events/152.toml \
  --details ~/Codes/manbow-event-data/events/152.details.toml

# 10. 归档上传网盘后标记迁出（之后可从本机删除，pack 不再要求其存在）
uv run bofgen migrate BOF22-20261113-3-UPDATE-001-475.7z

# 进度
uv run bofgen status
uv run bofgen status --json        # 完整状态与门禁阻断项
```

`sabun` 的差分包归档根挂作品目录：差分 BMS 与主 BMS 同目录，文件名与差分包内相对位置保持不变，
解压覆盖到作品库后即可直接游玩。差分是第三方谱面，与本体质量、版本无关；应用前建议备份作品库。
`pack --type 4` 出包前把 `sabun-build` 复制到 `sabun-pack`，在副本上做增量剪枝，原树保留可重跑。

## 新机接续（已有大包续作）

在另一台电脑上基于已交付大包继续产出下一批。归档分两层：**本机增量层**（输出目录当前
`.7z`）与**网盘历史层**（`historical-archives.json` 里标 `migrated` 的归档，名字与
SHA-256 都在清单里）。接续件：

- 必迁：输出目录的 `manifest.csv`、`SHA256SUMS`、`historical-archives.json`，暂存目录的
  `archive-manifest.json`（归档文件级清单，`delta` 的差量基准，缺失时可从网盘取包现算）
  与 `selection-overrides.json`（人工裁定含事实性知识，是唯一不可重建的状态，必须随迁）
- 可选：`freeze.json` 提供快照 sha256 与冻结日期；没有时用 `--freeze-sha`/`--freeze-date`
  指定。`snapshot-<id>-<date>.toml` 历史基准可随迁，也可按需从 git 历史重放。
- 归档按需从网盘取：只有重建某个已交付作品的目录时才需要覆盖它的历史包
  （按包名区间定位；`pack` 对 migrated 归档不要求本机存在）

步骤：

1. clone 后 `uv sync`，配置 `[paths]` 与 `[tools]`
2. 接续件放入对应目录：manifest、SHA256SUMS、historical-archives.json 进大包输出目录，
   overrides 进暂存目录
3. 自动接续：`bofgen adopt --source-repo ~/Codes/manbow-event-data` 先出计划，
   确认后加 `--yes`。它会重放快照、按顺序解包、按 `_PACK.json` 清理改名与删除、
   补齐交付状态并重跑基准与逐作品校验。下面是手动排查步骤
4. 重建快照：从 manbow-event-data 取打包时点 commit，导出 `events/<id>.toml` 与
   `<id>.details.toml` 后 `bofgen snapshot --source/--details` 重放；`freeze.json`
   的 sha256 可与该 commit 内容比对验证。基准快照无需手工造：下次 `snapshot`
   刷新时自动备份本次冻结供 `update-plan` 缺省取用
5. `uv run bofgen update-plan` 检出修订作品（此时目录缺失，基准清单为空，先忽略）；
   按检出编号从网盘取覆盖它们的历史包解出作品目录，按日期顺序叠 UPDATE 差量包
   （UPDATE 不表达删除与改名，解完按编号检查并删除改名作品的旧目录），
   再跑一次 `update-plan` 重写基准清单（检出幂等，基准必须基于重建后的目录，
   否则 UPDATE 差量会失真成全量）
6. `download --force --only <修订编号>` 与 `process --only <修订编号> --force-reunpack`
   重解修订；新作品照常 `download`/`process`
7. `uv run bofgen select` 沿用 overrides 后照常流水线；`pack --type 1` 自动排除
   已打包编号，新 FS 组用 `pack --type 2 --only`，修订归 `pack --type 3`

验收口径见 `docs/requirement-append.md` 第八节。

## 目录与状态

路径默认用 `~/BMSCharts` 布局（Windows 同构，即 `%USERPROFILE%\BMSCharts`），可用仓库外配置文件或环境变量覆盖，优先级为环境变量 > 配置文件。配置文件不进仓库，查找顺序：

1. `--config` 参数或 `BOFGEN_CONFIG` 环境变量（指定但文件缺失时报错退出）
2. 平台配置目录：Linux 为 `~/.config/bofgen/config.toml`，Windows 为 `%APPDATA%\bofgen\config.toml`
3. 未找到时全部走默认布局

```toml
[paths]
staging = "~/BMSCharts/Cache/BOF22Packs"
event_dir = "~/BMSCharts/Events/BOF22"
packages_dir = "~/BMSCharts/Events/BOF22-Packages"

[tools]
# 缺省从 PATH 查找，可指定完整路径（Windows 上 7-Zip 常不在 PATH）
seven_zip = "C:\\Program Files\\7-Zip\\7z.exe"
# flac = ""
# agent_browser = ""
```

| 用途 | 默认路径 | 环境变量 |
| --- | --- | --- |
| 暂存（原始包、状态、报告） | `~/BMSCharts/Cache/BOF22Packs/` | `BOFGEN_STAGING` |
| 作品目录 | `~/BMSCharts/Events/BOF22/` | `BOFGEN_EVENT_DIR` |
| 大包输出 | `~/BMSCharts/Events/BOF22-Packages/` | `BOFGEN_PACKAGES_DIR` |

暂存目录中的关键文件：

- `snapshot-152.toml`、`freeze.json`：冻结快照与元信息
- `selection.csv`、`ambiguous.md`：取件决策表与歧义清单
- `selection-overrides.json`：人工覆写（`{"编号": {"picks": ["url"], "reason": "..."}}`；`{"编号": {"skip": true, "reason": "..."}}` 表示整条排除，不进取件表、下载、处理与包）
- `downloads.json`：下载状态
- `failed.md`、`manual.md`：下载失败与需人工下载清单
- `process.json`、`processing-failed.md`：处理与校验状态
- `update-round.json`：一轮 `update` 的冻结指纹、修订集合与已完成集合（轮次生命周期，不随接续迁移）
- `archive-manifest.json`：已交付归档的文件级清单（差量对账基准；`pack` 自动追加，`delta` 现算回填，接续时建议随迁）
- `delta-report.json`：最近一次 `delta` 的对账报告
- `cache/invalid-raw/`：下载层复检失败的原始包（移出 `raw/`，可人工检查后重下）
- `manual/`：手动补件目录，文件名以 `<编号>` 开头

输出目录中的 `manifest.csv` 记录每个作品的取件链接与大小，`SHA256SUMS` 记录每个归档的 SHA-256；`historical-archives.json` 记录用户确认的历史归档清单与 SHA-256。

## 约定

- 历史归档一律保留：任何已交付归档不删除、不覆盖。`pack` 启动时把早于本次冻结日、已在 `SHA256SUMS` 登记的归档自动补进 `historical-archives.json`，本轮产出仍可改名重打；上传网盘后用 `bofgen migrate` 标记迁出，`pack` 对 migrated 归档不要求本机存在，名字仍防撞。
- 子命令失败返回非零：`download`、`process` 有逐作品失败返回 1，`pack`、`delta` 门禁未通过返回 1，`download` 存在未裁定歧义返回 3；`update` 按退出码逐步停止，修复后重跑续传。
- 状态与清单文件逐文件原子写；`pack` 的归档先写临时文件、校验通过再换入，`manifest.csv`、`SHA256SUMS`、`archive-manifest.json` 缺记录时下次出包自动按归档补齐。
- `process` 解包在同盘暂存目录完成命名、HQ 化与校验，旧目录备份后换名，失败自动还原；下载时 zip 查尾、7z/rar 用 `7z l` 校验，存量坏包移到 `cache/invalid-raw/`。
- 归档根直挂作品目录，作品目录名为 `<编号>. <标题> [<艺术家>]`（由 BMS 文件内容生成）
- UPDATE 与 SABUN 归档根带 `_PACK.json`：记录变更文件、删除与改名，应用或接续时可据此清理；type 1/2 不带。
- 单包压缩前大小严格小于 4GiB（默认），单作品自身超限时独占一包
- 包名格式 `<event>-<date>-<type_order>-<type>-<startno>-<endno>.7z`
- 包名区间按类型全序号：type 1 首包接续第一组末端（当前 197），type 2 首包 001；历史层保留原名
- FINAL STRIKER 占位行（标题 `--------`、无链接）不参与打包，留给单独类型
- 浮点 WAV（32 位 float）与源包中损坏的 WAV 保留原样，校验记为警告

## 开发

仓库约定、命令与钩子说明见 [AGENTS.md](AGENTS.md)；包内模块契约见 [src/bofgen/AGENTS.md](src/bofgen/AGENTS.md)。提交前安装钩子：

```bash
pre-commit install
pre-commit run --all-files
```

`uv run ruff check --fix .` 与 `uv run ty check` 分别做 lint 修复与类型检查。
