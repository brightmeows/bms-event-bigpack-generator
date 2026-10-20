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
# 人工确认歧义项后，写入暂存目录的 selection-overrides.json
# （picks 指定取件；skip=true 整条排除，如测试作）

# 3. 下载（GDrive/Dropbox/MediaFire/直连自动；受限来源进手动队列）
uv run bofgen download            # 可加 --only 1,2,3 / --force
uv run bofgen browser --save-state  # 用 agent-browser 处理 OneDrive 等

# 4. 解压、命名与 HQ 化（成功后删除原始包）
uv run bofgen process

# 5. 打包（存在未就绪或校验失败的作品时拒绝打包）
# 打包前先列出输出目录现有归档，向用户确认哪些是历史归档，写入 historical-archives.json
uv run bofgen pack --type 1 --dry-run  # 先看切分（增量轮，自动排除已打包编号）
uv run bofgen pack --type 1

# 6. 后续组次（已交付包冻结不变；修订重解先行，UPDATE 最后打）
uv run bofgen update-plan                          # 检出修订作品并写 sha512 基准清单（先于重解）
uv run bofgen download --force --only <修订编号> && \
  uv run bofgen process --only <修订编号> --force-reunpack
uv run bofgen download --only <新作品编号> && uv run bofgen process --only <新作品编号>
uv run bofgen pack --type 2 --only <FS 编号列表>    # 新 FS 组
uv run bofgen pack --type 1 --only <该类型全集编号>  # 重打该类型全集；旧包保留，manifest/SHA 追加
# 或省略 --only：只打未打包的增量，不合并旧包
# 从 update-plan.json 剔除已随类型包交付的修订编号后：
uv run bofgen pack --type 3                         # 只装变更文件的 UPDATE 差量包

# 进度
uv run bofgen status
```

## 新机接续（已有大包续作）

在另一台电脑上基于已交付大包继续产出下一批，接续件为输出目录的全部 `.7z`、
`manifest.csv`、`SHA256SUMS`、`historical-archives.json`，加暂存目录的 `selection-overrides.json`
（人工裁定含事实性知识，是唯一不可重建的状态，必须随迁）。步骤：

1. clone 后 `uv sync`，配置 `[paths]` 与 `[tools]`
2. 接续件放入对应目录：7z、manifest、SHA256SUMS、historical-archives.json 进大包输出目录，overrides 进暂存目录
3. 重建作品目录：按包名日期与类型顺序解包到作品目录，主包在前、UPDATE 最后
   （UPDATE 只装变更文件，覆盖同名目录且不表达改名，解完按编号检查并删除改名作品的旧目录）
4. 重建快照：从 manbow-event-data 取打包时点 commit，导出 `events/<id>.toml` 与
   `<id>.details.toml` 后 `bofgen snapshot --source/--details` 重放；`freeze.json`
   的 sha256 可与该 commit 内容比对验证。基准快照无需手工造：下次 `snapshot`
   刷新时自动备份本次冻结供 `update-plan` 缺省取用
5. `uv run bofgen select` 沿用 overrides 后照常流水线；`pack --type 1` 自动排除
   已打包编号，`update-plan` 检出新一轮修订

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
- `manual/`：手动补件目录，文件名以 `<编号>` 开头

输出目录中的 `manifest.csv` 记录每个作品的取件链接与大小，`SHA256SUMS` 记录每个归档的 SHA-256；`historical-archives.json` 记录用户确认的历史归档清单与 SHA-256。

## 约定

- 历史归档一律保留：任何已交付归档不删除、不覆盖；每次 `pack` 前先向用户确认历史归档并写入 `historical-archives.json`，`pack` 校验清单与 manifest/SHA 引用的归档。
- 归档根直挂作品目录，作品目录名为 `<编号>. <标题> [<艺术家>]`（由 BMS 文件内容生成）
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
