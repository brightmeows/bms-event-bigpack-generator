# src/bofgen/ — 生成器包

## 结构

| 模块 | 职责 |
| --- | --- |
| `config` | 仓库外 TOML 配置文件加载（`--config` / `BOFGEN_CONFIG` / 平台配置目录）与外部命令值解析 |
| `paths` | 路径解析（暂存、作品目录、输出目录），按环境变量 > 配置文件 > 默认布局取值 |
| `snapshot` | 快照加载、FINAL STRIKER 占位识别、冻结与元信息（覆盖前按日期备份历史基准） |
| `select` | 候选评分、镜像判定、歧义标记与人工覆写（含 skip 排除），歧义清单标注已交付作品 |
| `override` | 参数式写入或查看 `selection-overrides.json`，URL 对当前候选校验 |
| `listing` | GDrive 文件夹列举（gdown） |
| `download` | 各来源下载、结构化错误分类、失败集合重试、状态与报告重建 |
| `browser` | agent-browser 兜底下载（打开页面、点击下载控件、轮询落盘） |
| `process` | 解压、按 BMS 命名、递归 HQ 化、同盘暂存换名、原始包清理 |
| `verify` | 逐作品校验与 WAV 编码识别 |
| `update` | type 3 UPDATE：修订检出、sha512 基准清单与差量文件计算 |
| `round` | 一轮 `update` 的轮次状态（冻结指纹、修订集合、已完成集合、phase） |
| `state` | 状态文件原子写（临时文件 + `Path.replace`） |
| `delta` | 归档清单对账（当前目录减去已交付清单），一次产出 type 1/2/3 更新包 |
| `sabun` | Stella 差分抓取、下载、BMS 标题匹配与作品目录整理（type 4） |
| `pack` | 4GiB 切分、`--type` 四类型（1 增量/2 FS/3 UPDATE 差量/4 SABUN）、7z 创建与校验、清单与 SHA-256 追加 |
| `adopt` | 新机接续：接续件校验、快照 git 历史重放、归档顺序解包、`_PACK.json` 清理、基线与校验重建 |
| `cli` | 子命令入口与参数解析 |

## 契约

- 状态文件写在暂存目录，字段与语义见 `docs/requirement-append.md`；报告（`failed.md`、`manual.md`、`manifest.csv`）由状态重建。
- 状态、CSV、SHA 与归档清单一律用 `state` 的原子写；`pack` 的归档先写临时文件、校验通过再换入，避免半截归档覆盖旧包。
- `download` 在下载层校验 zip 尾部与 7z/rar 列表结构；存量 raw 跳过前复检，坏包移到 `cache/invalid-raw/`。`process` 在 `event_dir.parent/.bofgen-staging/<event>/<no>/` 完成解包、命名、HQ 化与校验，旧目录备份后换名，失败自动还原。
  `process` 解包前按内容哈希去重归档（force 重下的同名副本只解一次）；修订重解（force_reunpack）有内容证据门：update-baseline 记录该作品且重解结果音频或谱面全失即拒绝换入，旧目录保持原状（首轮交付无基线不适用）。
- `downloads.json` 写入合并既有条目（`--only` 只更新触达作品，不丢其他作品溯源）；`cmd_download` 挂 faulthandler 看门狗，600 秒周期把全线程栈落 stderr（下载收尾僵死的自动尸检）。
- `pack`/`delta` 启动时补齐本地归档缺失的 `SHA256SUMS`、`manifest.csv` 与 `archive-manifest.json` 记录；`manifest` 缺行按归档顶层目录重建最小记录。
- `pack --type 4` 在 `sabun-pack` 副本上剪枝后出包，`sabun-build` 原树保留，出包失败可重跑。
- UPDATE 与 SABUN 归档根带 `_PACK.json`（`version`、归档名、type、date、range、works 的 files/deleted/renamed_from）；type 1/2 不带，`verify` 忽略该文件。删除与改名基准取最新基础包加后续 UPDATE，SABUN 不作为本体删除基准。
- 退出码：`0` 完成或仅剩浏览器待办，`1` 逐作品失败或门禁未通过，`3` 存在未裁定歧义；`update` 按退出码逐步停止。
- 下载错误类型固定为 quota/rate_limit/auth/html/truncated/network/not_found/disk/browser/unknown，`retry-failed` 默认只重跑 network 与 truncated，旧状态无类型记 unknown。
- `status --json` 输出 `schema_version`、snapshot、counts、works、gates 与 round；门禁阻断项来自下载失败、处理失败与未交付作品的目录缺失。
- 轮次状态 `update-round.json` 以冻结快照的 sha256 与日期为身份：同轮重跑保留 `done_revisions`，重新冻结即重置；进程处理完成后按 `process.json` 回填完成集合。
- `update-plan` 检出基准取最近交付冻结日（manifest.csv 归档名推导）对应的 dated 快照，缺失回退最新 dated 并告警；未交付轮晋升的基准快照不再漏检修订。
- `delta` 出包前要求“已揭示、未 skip、不在基准”的作品都有合法目录，缺失即拒绝出包；目录里有快照已登记但未揭示的作品（公開終了、FS 占位）记 warning 并放行，快照未登记的才拒绝。全量 `download` 的歧义门禁忽略已有合法目录的作品，`--only` 仍逐个检查。
- 归档文件级清单（`archive-manifest.json`）是差量对账基准：`pack` 成功后自动追加本次归档清单，`delta` 优先读清单、有本体而无清单时现算回填；清单不参与冻结口径（可随时从归档重建），但接续时建议随迁。
- 冻结口径：已产出的归档与 `manifest.csv`、`SHA256SUMS` 旧行永不重写，`pack` 按追加模式只加本次包的行；
  历史归档一律保留，不删除、不覆盖；已上传网盘的归档在 `historical-archives.json`
  条目标 `migrated: true` 后可从本机删除，`pack` 对其不要求本机存在，名字仍防撞。
  `pack` 启动时要求输出目录 `historical-archives.json`（历史归档名与 SHA-256），并把早于本次冻结日、已在 `SHA256SUMS` 登记的归档自动补入；校验清单与 manifest/SHA 引用的非 migrated 归档存在；
  目标归档名命中历史清单时拒绝出包。`--type 1` 自动排除已打包编号
  （与 UPDATE 检出共用 `update.packed_nos`），`--type 2` 由 `--only` 传 FS 编号集合，`--type 3` 读 `update-plan.json` 与
  `update-baseline.json` 只装变更文件，`--type 4` 读 `sabun-plan.json` 与 `sabun-build/`，中间态缺失时拒绝出包。
- 包名区间：type 1 首包接续第一组末端（当前 197），type 2 首包 001；后续接续前包 end+1，末包到快照全局最大；历史层保留原名。
- 覆写对象支持 `{"skip": true, "reason": "..."}`：`select` 将其移出取件表与歧义清单，`download`、`process`、`pack` 一致跳过，被排除作品不进归档与 manifest。
- 外部边界只有三类：`bms-resource-scripts`（模块级导入，不复制其实现）、`agent-browser`（子进程 CLI）、`7z`/`flac`（外部命令）。新增外部依赖要同步 `pyproject.toml` 与 AGENTS.md 的诊断注意。
- 业务常量集中在模块顶部（如 `verify` 的 WAV 头常量、`select` 的相似度阈值、`download` 的 slug 长度与报告行数、`cli` 的 `STATUS_SAMPLE_LIMIT`）；CLI 层不再定义业务常量。
- 单作品失败隔离：`process` 与 `download` 的逐作品循环捕获异常并记录到结果对象，不中断整批。

## 坑

- 依赖 `bms-resource-scripts` 的顶层模块名（`bms`、`fs`、`media`、`options`）；上游改签名或改包名需同步本包与 `uv.lock`。
- `process` 可重复执行：已有合法目录会跳过；`--reconvert` 用于对已处理作品重跑 HQ 转换（例如补齐子目录 WAV）。状态里的目录名以磁盘实际名称为准，外部改名后重跑会自动同步。
- `process --force-reunpack` 没有原始包时直接判失败，不再因为旧目录校验通过而返回 skipped；修订重下失败必须停在更新步骤。
- `process` 的暂存目录在 `event_dir` 同级，保证 rename 同文件系统；换名中断时 `_recover_staging` 会恢复旧目录或丢弃未换入的暂存，不要手工删除 `original.json`。
- flac 由上游转换函数内部经 PATH 查找，本仓库无法直接传参；配置了 flac 完整路径时，`process_all` 会把该文件所在目录前置进进程 PATH 再开始转换。
- `pack` 在存在未就绪或校验失败作品时拒绝出包，并写 `pack-blocked.json`；`--reuse-archives` 只重建清单与哈希；`--repack 归档名` 只重建列出的包（其余沿用现有文件并重新核对），重建前会先删除旧归档以免留下改名前的旧条目。
- 下载临时文件在 `cache/dl/`，产物按魔数纠正扩展名后落 `raw/`；重跑靠已有文件跳过，不依赖列表顺序。
- `update-round.json` 只服务断点续传，不随新机接续迁移；删除它会让下一轮重新处理全部修订。
