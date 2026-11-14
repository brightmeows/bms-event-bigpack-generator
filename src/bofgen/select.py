"""候选链接的取件决策。

目标（已确认规则）：优先取得最高音质与最高画质；同一作品音视频分开发布时
两包都取并在作品目录内合并；自动判定不了的少量作品标记为歧义，交由人工确认。

评分只依赖标签与文件名中的关键词，不做网络请求；文件夹候选通过注入的
`list_folder` 回调展开（见 `listing.py`）。
"""

from __future__ import annotations

import csv
import difflib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .snapshot import Snapshot, Work

# 来源分类（顺序即主机优先级，数字越小越优先）
KIND_RANK: dict[str, int] = {
    "gdrive_file": 0,
    "dropbox_file": 1,
    "mediafire": 2,
    "direct": 3,
    "onedrive": 4,
    "mega": 5,
    "baidu": 6,
    "lanzou": 7,
    "gdrive_folder": 8,
    "dropbox_folder": 9,
    "unknown": 10,
}

HOST_PATTERNS: list[tuple[str, str]] = [
    ("drive.google.com/drive/u/", "gdrive_folder"),
    ("drive.google.com/drive/folders", "gdrive_folder"),
    ("drive.google.com/file", "gdrive_file"),
    ("drive.google.com/uc", "gdrive_file"),
    ("drive.usercontent.google.com", "gdrive_file"),
    ("dropbox.com/scl/fo", "dropbox_folder"),
    ("dropbox.com", "dropbox_file"),
    ("1drv.ms", "onedrive"),
    ("mega.nz", "mega"),
    ("mediafire.com", "mediafire"),
    ("pan.baidu.com", "baidu"),
    ("lanzn.com", "lanzou"),
    ("lanzou", "lanzou"),
]

MIRROR_TOKENS = ("mirror", "ミラー", "backup", "予備", "备用", "備份", "予备")

AUDIO_TOKENS: list[tuple[str, int]] = [("wav", 3), ("flac", 3), ("ogg", 2), ("opus", 2), ("mp3", 1)]
VIDEO_TOKENS: list[tuple[str, int]] = [("mp4", 3), ("avi", 2), ("wmv", 2), ("mpg", 1), ("mpeg", 1)]

LOW_SIZE_KB = 100.0
# 归一化标签相似度低于该值的候选不视作镜像
MIRROR_LABEL_SIMILARITY = 0.5
# 判定并列至少需要两个候选
TIE_MIN_COUNT = 2

# 实锤废弃标注：作者明示不要使用的链接，降为备用（20261113 轮 78/472/181/327 案例）
DEPRECATED_TOKENS = ("not recommended", "使用しないでください", "legacy", "old")
# 实锤附件标注：供已有本体的玩家补差的包，不与主包竞争；是否合并由人工裁定
# （251 BGA単体、222 KEY ONLY、174 譜面単体、115 追加パッチ、100 修正差分、15 追加譜面、60 差分追加、78 chart append）
ATTACHMENT_TOKENS = (
    "key only",
    "bga単体",
    "譜面単体",
    "追加譜面",
    "追加パッチ",
    "修正差分",
    "追加キー音",
    "差分追加",
    "chart append",
)
VERSION_RE = re.compile(r"(?<![a-z0-9])(?:ver\.?\s*|v)(\d+(?:\.\d+)?)(?![a-z0-9])")


def _has_token(text: str, token: str) -> bool:
    return re.search(rf"(?<![a-z]){re.escape(token)}(?![a-z])", text) is not None


def classify_kind(url: str) -> str:
    lowered = url.lower()
    for pattern, kind in HOST_PATTERNS:
        if pattern in lowered:
            return kind
    return "direct" if lowered.startswith("http") else "unknown"


# 标签归一化时忽略的主机、质量与结构性词
LABEL_STOPWORDS = (
    "google",
    "gdrive",
    "g-drive",
    "drive",
    "dropbox",
    "onedrive",
    "1drv",
    "mega",
    "mediafire",
    "baidu",
    "百度",
    "网盘",
    "lanzou",
    "url",
    "or",
    "mirror",
    "ミラー",
    "backup",
    "予備",
    "备用",
    "備份",
    "hq",
    "lq",
    "lr2",
    "beatoraja",
    "高画質",
    "低画質",
    "高音質",
    "低音質",
    "高品質",
    "低品質",
    "zip",
    "rar",
)


def label_key(label: str) -> str:
    """把标签归一化为内容指纹，用于判断多个候选是否同一内容的镜像。"""
    lowered = label.lower()
    lowered = re.sub(r"https?://\S+", "", lowered)
    for word in LABEL_STOPWORDS:
        lowered = re.sub(rf"(?<![a-z]){re.escape(word)}(?![a-z])", "", lowered)
    lowered = re.sub(r"[^0-9a-z\u3040-\u30ff\u4e00-\u9fff]", "", lowered)
    return re.sub(r"\d+", "", lowered)


def mirror_like(candidates: list[Candidate]) -> bool:
    """候选是否只是同一内容的多主机镜像：归一化标签彼此高度相似。"""
    keys = [label_key(candidate.label) for candidate in candidates]
    for index, first in enumerate(keys):
        for second in keys[index + 1 :]:
            if first == second:
                continue
            if difflib.SequenceMatcher(None, first, second).ratio() < MIRROR_LABEL_SIMILARITY:
                return False
    return True


def _label_version(candidate: Candidate) -> float | None:
    """取 label 中最高版本号（ver1.2 / v2）；无版本返回 None。"""
    matches = VERSION_RE.findall(candidate.label.lower())
    return max(float(m) for m in matches) if matches else None


@dataclass
class Candidate:
    label: str
    url: str
    kind: str
    source: str = "addr"
    audio: int = 0
    video: int = 0
    hq: int = 0
    lq: int = 0
    mirror: bool = False
    chart: bool = False
    attach: bool = False
    deprecated: bool = False

    @property
    def rank(self) -> int:
        return KIND_RANK.get(self.kind, 10)

    @property
    def content_score(self) -> int:
        return self.audio + self.video

    def scored(self, text: str) -> None:
        lowered = text.lower()
        for token, score in AUDIO_TOKENS:
            if _has_token(lowered, token):
                self.audio = max(self.audio, score)
        for token, score in VIDEO_TOKENS:
            if _has_token(lowered, token):
                self.video = max(self.video, score)
        if _has_token(lowered, "mv") and self.video == 0:
            self.video = 1
        if _has_token(lowered, "hq") or "高画質" in text or "高音質" in text or "高品質" in text:
            self.hq = 1
        if _has_token(lowered, "lq") or "低画質" in text or "低音質" in text or "低画質" in text:
            self.lq = 1
        if _has_token(lowered, "lr2"):
            self.lq = 1
        # 纯谱面主包：标签点明 BMS 且不含任何音视频信号；
        # 音视频分体发布的作品里，谱面包没有音质分会被碾压，必须必选
        if _has_token(lowered, "bms") and self.audio == 0 and self.video == 0:
            self.chart = True
        if any(token in lowered for token in MIRROR_TOKENS):
            self.mirror = True
        self.attach = any(token in lowered for token in ATTACHMENT_TOKENS)
        self.deprecated = not self.attach and any(token in lowered for token in DEPRECATED_TOKENS)

    def key(self, max_label: int = 100) -> str:
        label = self.label if len(self.label) <= max_label else self.label[: max_label - 1] + "…"
        return f"{label} | {self.url} | {self.kind} | a{self.audio} v{self.video} hq{self.hq} lq{self.lq}"


@dataclass
class Selection:
    work: Work
    picks: list[Candidate]
    fallbacks: list[Candidate] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ambiguous(self) -> bool:
        return len(self.reasons) > 0


def parse_candidates(work: Work) -> list[Candidate]:
    """解析 addr 数组：非链接文本累积为标签，链接生成候选并清空标签。"""
    candidates: list[Candidate] = []
    seen: set[str] = set()
    pending: list[str] = []
    for item in work.addr:
        text = item.strip()
        if not text:
            continue
        if text.startswith("http"):
            if text in seen:
                continue
            seen.add(text)
            label = " ".join(pending).strip()
            pending = []
            candidate = Candidate(label=label, url=text, kind=classify_kind(text))
            candidate.scored(f"{label} {text}")
            candidates.append(candidate)
            continue
        lowered = text.lower()
        if lowered.startswith("password") or set(text) <= {"-", "ー", "－", " "}:
            continue
        pending.append(text)
    return candidates


def _role_key(candidate: Candidate, role: str) -> tuple[int, int, int, int]:
    quality = candidate.hq - candidate.lq
    if role == "audio":
        return (candidate.audio, quality, candidate.video, -candidate.rank)
    return (candidate.video, quality, candidate.audio, -candidate.rank)


def _dedupe(candidates: list[Candidate]) -> list[Candidate]:
    seen: set[str] = set()
    result: list[Candidate] = []
    for candidate in candidates:
        if candidate.url in seen:
            continue
        seen.add(candidate.url)
        result.append(candidate)
    return result


def select_work(work: Work, list_folder: Callable[[str], list[tuple[str, str]]] | None = None) -> Selection:
    candidates = parse_candidates(work)
    if not candidates:
        return Selection(work=work, picks=[], reasons=["没有可用下载链接"])

    reasons: list[str] = []
    notes: list[str] = []

    # 只有 Google Drive 文件夹需要展开；Dropbox 文件夹整包即一个候选
    files = [c for c in candidates if c.kind != "gdrive_folder"]
    folders = [c for c in candidates if c.kind == "gdrive_folder"]
    if not files and folders:
        if list_folder is None:
            return Selection(work=work, picks=[], fallbacks=folders, reasons=["需要列举文件夹内容"])
        expanded: list[Candidate] = []
        for folder in folders:
            try:
                entries = list_folder(folder.url)
            except Exception as exc:  # noqa: BLE001 - 网络错误统一降级为歧义
                reasons.append(f"文件夹列举失败：{folder.url}（{exc}）")
                continue
            for name, url in entries:
                candidate = Candidate(label=name, url=url, kind=classify_kind(url), source=f"folder:{folder.url}")
                candidate.scored(f"{name} {url}")
                expanded.append(candidate)
        if not expanded:
            return Selection(work=work, picks=[], fallbacks=folders, reasons=reasons or ["文件夹为空"])
        notes.append(f"由文件夹展开 {len(expanded)} 个文件候选")
        candidates = expanded
        folders = []
    elif folders:
        notes.append("存在文件夹链接，但已有文件级候选，忽略文件夹")

    active = [c for c in candidates if not c.mirror] or candidates
    mirrors = [c for c in candidates if c.mirror]

    # 实锤废弃标注降为备用；附件类不吃废弃降级（如 PMS 差分标题里的 Good Old Days），走歧义列示
    deprecated = [c for c in active if c.deprecated]
    if deprecated and len(active) > len(deprecated):
        active = [c for c in active if not c.deprecated]
        notes.append("废弃标注候选降为备用：" + "；".join(c.label[:40] for c in deprecated))

    # 同作品多版本只取最高版本，低版本降为备用（203 ver1.0/ver1.1、174 ver1.0/ver1.1 案例）
    versions = [(v, c) for c in active if (v := _label_version(c)) is not None]
    if versions:
        max_ver = max(v for v, _ in versions)
        lower = [c for v, c in versions if v < max_ver]
        if lower:
            demoted_urls = {c.url for c in lower}
            active = [c for c in active if c.url not in demoted_urls]
            notes.append("低版本候选降为备用：" + "；".join(c.label[:40] for c in lower))

    content_known = [c for c in active if not c.attach and (c.audio > 0 or c.video > 0)]
    quality_known = [c for c in active if not c.attach and (c.hq > 0 or c.lq > 0)]
    if work.size_kb is not None and work.size_kb < LOW_SIZE_KB:
        reasons.append(f"声明大小仅 {work.size_kb:.0f} KB，疑似占位或残缺")

    chart_packs = [c for c in active if c.chart and not c.attach]
    if chart_packs:
        picks = chart_packs[:]
        rest_known = [c for c in active if not c.chart and not c.attach and (c.audio > 0 or c.video > 0)]
        if rest_known:
            best_audio = max((c for c in rest_known if c.audio > 0), key=lambda c: _role_key(c, "audio"), default=None)
            best_video = max((c for c in rest_known if c.video > 0), key=lambda c: _role_key(c, "video"), default=None)
            picks = _dedupe(picks + [c for c in (best_audio, best_video) if c is not None])
            notes.append("音视频补充包与谱面主包合并")
        notes.append(f"谱面主包必选：{'；'.join(c.label for c in chart_packs)}")
        picked_urls = {c.url for c in picks}
        fallbacks = [c for c in active + mirrors if c.url not in picked_urls]
    elif len(candidates) == 1:
        picks = candidates[:]
        fallbacks = mirrors
    elif content_known:
        max_audio = max(c.audio for c in content_known)
        max_video = max(c.video for c in content_known)
        dominant = [c for c in content_known if c.audio == max_audio and c.video == max_video]
        if dominant:
            # 存在同时含最高音质与最高画质的包，单独取它即可
            picks = [max(dominant, key=lambda c: (c.hq - c.lq, -c.rank, c.content_score))]
            ties = dominant
            if len(ties) > 1 and not mirror_like(ties):
                reasons.append("最高档并列：" + "；".join(f"{c.label}（{c.url}）" for c in ties))
        else:
            with_audio = [c for c in content_known if c.audio > 0]
            with_video = [c for c in content_known if c.video > 0]
            best_audio = max(with_audio, key=lambda c: _role_key(c, "audio")) if with_audio else None
            best_video = max(with_video, key=lambda c: _role_key(c, "video")) if with_video else None
            picks = _dedupe([c for c in (best_audio, best_video) if c is not None])
            if best_audio is not None and best_video is not None and best_audio.url != best_video.url:
                notes.append("音视频来自不同包，下载后合并")
            for role, pool, key in (
                ("音频", with_audio, lambda c: _role_key(c, "audio")),
                ("视频", with_video, lambda c: _role_key(c, "video")),
            ):
                if len(pool) < TIE_MIN_COUNT:
                    continue
                ranked = sorted(pool, key=key, reverse=True)
                top = key(ranked[0])
                ties = [c for c in ranked if key(c) == top]
                if len(ties) > 1 and not mirror_like(ties):
                    reasons.append(f"{role}角色并列：{'；'.join(f'{c.label}（{c.url}）' for c in ties)}")
        picked_urls = {c.url for c in picks}
        fallbacks = [c for c in active + mirrors if c.url not in picked_urls]
        fallbacks.sort(key=lambda c: (c.content_score, c.hq - c.lq, -c.rank), reverse=True)
    elif quality_known:
        ranked = sorted(quality_known, key=lambda c: (c.hq - c.lq, -c.rank), reverse=True)
        picks = [ranked[0]]
        others = [c for c in candidates if c.url != picks[0].url]
        if others and not mirror_like(picks + others):
            reasons.append(
                "同作品多个不同内容的候选，无法确定主包：" + "；".join(c.label for c in candidates if c.label)
            )
        picked_urls = {c.url for c in picks}
        fallbacks = [c for c in active + mirrors if c.url not in picked_urls]
        fallbacks.sort(key=lambda c: (c.hq - c.lq, -c.rank), reverse=True)
    elif len(active) == 1:
        picks = active[:]
        fallbacks = mirrors
    elif mirror_like(candidates):
        ranked = sorted(active, key=lambda c: c.rank)
        picks = [ranked[0]]
        picked_urls = {c.url for c in picks}
        fallbacks = [c for c in active + mirrors if c.url not in picked_urls]
        fallbacks.sort(key=lambda c: c.rank)
    else:
        picks = []
        fallbacks = active + mirrors
        reasons.append("多个候选且无法识别内容或质量，无法确定主包")

    # 附件类不进 picks；存在待裁定的合并类附件时列歧义交人工（A2：合并与否是内容决策）
    pending_attachments = [c for c in active if c.attach and c.url not in {p.url for p in picks}]
    if pending_attachments:
        reasons.append("附件类候选待裁定合并：" + "；".join(c.label[:60] for c in pending_attachments))

    return Selection(work=work, picks=picks, fallbacks=fallbacks, reasons=reasons, notes=notes)


@dataclass
class SelectionTable:
    date: str
    selections: list[Selection]
    skipped: set[int] = field(default_factory=set)

    @property
    def ambiguous(self) -> list[Selection]:
        return [item for item in self.selections if item.ambiguous]


def build_table(
    snapshot: Snapshot, list_folder: Callable[[str], list[tuple[str, str]]] | None = None
) -> SelectionTable:
    selections = [select_work(work, list_folder=list_folder) for work in snapshot.revealed]
    return SelectionTable(date=snapshot.date, selections=selections)


def apply_overrides(table: SelectionTable, overrides: dict[str, object]) -> SelectionTable:
    """按人工覆写结果替换指定作品的取件选择，并清除歧义标记。

    覆写值是 URL 列表，或形如 `{"picks": [...], "reason": "..."}` 的对象；
    `{"skip": true, "reason": "..."}` 表示整条排除（测试作、失格作等）。
    """
    by_no = {item.work.no: item for item in table.selections}
    for no_str, value in overrides.items():
        no = int(no_str)
        item = by_no.get(no)
        if item is None:
            continue
        if isinstance(value, dict):
            if value.get("skip"):
                table.selections = [entry for entry in table.selections if entry.work.no != no]
                table.skipped.add(no)
                continue
            urls = [str(item) for item in value.get("picks", [])]
            reason = str(value.get("reason", ""))
        elif isinstance(value, list):
            urls = [str(item) for item in value]
            reason = ""
        else:
            continue
        picks: list[Candidate] = []
        for url in urls:
            match = next((c for c in parse_candidates(item.work) if c.url == url), None)
            if match is None:
                match = Candidate(label="(manual override)", url=url, kind=classify_kind(url))
                match.scored(url)
            picks.append(match)
        item.picks = picks
        # 覆写 picks 是穷尽裁定，fallback 里的废弃包/专用包不能充当失败替补
        item.fallbacks = []
        item.reasons = []
        item.notes = [*item.notes, "人工覆写" + (f"：{reason}" if reason else "")]
    return table


def write_csv(table: SelectionTable, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "no",
                "title",
                "artist",
                "team",
                "size_kb",
                "picks",
                "files",
                "fallbacks",
                "ambiguous",
                "reasons",
                "notes",
            ]
        )
        for item in table.selections:
            writer.writerow(
                [
                    item.work.no,
                    item.work.title,
                    item.work.artist,
                    item.work.team,
                    "" if item.work.size_kb is None else f"{item.work.size_kb:.0f}",
                    " ;; ".join(c.key() for c in item.picks),
                    "",
                    " ;; ".join(c.key() for c in item.fallbacks[:6]),
                    "1" if item.ambiguous else "0",
                    " / ".join(item.reasons),
                    " / ".join(item.notes),
                ]
            )


def write_ambiguous_md(table: SelectionTable, path: Path, packed_nos: set[int] | None = None) -> None:
    lines: list[str] = ["# 取件歧义清单", ""]
    if not table.ambiguous:
        lines.append("无歧义项。")
    for item in table.ambiguous:
        work = item.work
        delivered = packed_nos is not None and work.no in packed_nos
        title = f"## No.{work.no} {work.title} [{work.artist}]"
        lines.append(title + ("（已交付，无需处理）" if delivered else ""))
        lines.append("")
        lines.append(f"- 团队：{work.team}")
        lines.append(f"- 声明大小：{work.size_text}")
        lines.append(f"- 歧义原因：{'；'.join(item.reasons)}")
        if item.notes:
            lines.append(f"- 备注：{'；'.join(item.notes)}")
        lines.append(f"- 当前自动选择：{'; '.join(c.key() for c in item.picks) or '（无）'}")
        lines.append("- 候选：")
        lines.extend(f"  - {candidate.key()}" for candidate in parse_candidates(work))
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
