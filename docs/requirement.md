# 大包创建指南

我希望创建BOF22的大包，包含这个BMS活动的所有作品。
作品目录和下载链接见： `git@github:brightmeows/manbow-event-data` 仓库里的 `152.toml` 文件。
每个作品的下载链接不同，常见的下载源有直连、谷歌云盘、微软云盘、MEGA盘、MediaFire、蓝奏云等。

## 活动作品目录

- `EVENT_DIR`：`~/BMSCharts/Events/BOF22/`
- 要求每个作品的目录风格都是：`<EVENT_DIR>/<no>. <title> [<artist>]/xxx.{bms,bme,bml,pms,bmson}`

## 处理脚本

见 `git@github:brightmeows/bms-resource-scripts`。
尤其注意以下功能：

1. 目录命名
2. 原包转HQ版包（我的整理目标就是HQ版包）
3. 目录内容同步
4. 大包、活动包相关脚本。

## 大包整理

文件名格式：`<event>-<date>-<type_order>-<type>-<startno>-<endno>.7z`
例如：`BOF22-20261011-1-NEW-GENERAL-001-195.7z`

参数解释：

- `event`：活动标识
- `date`：打包日期
- `type_order` / `type`：打包类型，见下文
- `startno` / `endno`：作品编号范围（两端包含）

打包类型如下，编号即为`type_order`的值：

1. `NEW-GENERAL`：新的非Final Striker作品。
2. `NEW-FINAL-STRIKER`：新的Final Striker作品。
3. `UPDATE`：对已有作品的更新。
4. `APPEND-SABUN`：活动评价期结束后的差分追加。目前活动未结束，不考虑。

## 打包拆分规则

- 不同打包类型必须拆分。
- 单包压缩前大小大于等于 `4GiB` 必须拆分。
