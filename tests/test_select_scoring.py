"""评分器回归测试：20261113 轮 12 个实锤案例（fixtures_20261113）。

覆写（selection-overrides）永远压评分器；这里断言的是改进后评分器的自动行为。
"""

from bofgen.select import select_work
from bofgen.snapshot import Work
from tests.fixtures_20261113 import FIXTURES


def _work(no: str) -> Work:
    fixture = FIXTURES[no]
    return Work(
        no=int(no),
        title=fixture["title"],
        artist="",
        team="",
        size_text=fixture["size"],
        update="",
        regist="",
        addr=list(fixture["addr"]),
    )


def _picks(no: str) -> list[str]:
    return [c.url for c in select_work(_work(no)).picks]


def _assert_single_pick_with(tested_no: str, fragment: str) -> None:
    urls = _picks(tested_no)
    assert len(urls) == 1, urls
    assert fragment in urls[0]


def test_203_version_mutex_takes_latest() -> None:
    # 【ver1.0】与【ver1.1】互斥，取 ver1.1（0 号是 ver1.0，2 号是 ver1.1）
    _assert_single_pick_with("203", "1y0kTrFwbEWgNGDDIWV")


def test_181_deprecated_legacy_demoted() -> None:
    # Legacy 包降备用，取 2026/10/29 Revised 包（2 号）
    _assert_single_pick_with("181", "1nwJQlrYElar")


def test_174_latest_version_and_attachment_not_merged() -> None:
    # 只取 ver1.1 全量包（0 号）；Insane 譜面単体与 ver1.0 不进 picks
    selection = select_work(_work("174"))
    assert [c.url for c in selection.picks] == [
        "https://www.mediafire.com/file/q4r7s08fojws1l8/W0RK4H0L1C_bms_v1.1.zip/file"
    ]
    assert any("附件" in reason for reason in selection.reasons)


def test_472_strikethrough_link_demoted() -> None:
    # 划线废弃链接降备用，自动取 Latest revision（0 号）
    _assert_single_pick_with("472", "1BiOBb3vCHTWHE5LIZzCBs9KgsbOC8")


def test_222_attachment_raises_ambiguity() -> None:
    # 主包自动取 WAV 全档（2 号是 OGG/WAV 文件夹展开的 WAV 全包），KEY ONLY 列歧义待裁定
    expanded = [
        ("Be Like Thunder(OGG).zip", "https://drive.google.com/uc?id=1jA6v1W4gMxzatXMOJOJecwXwpvC_nJls"),
        ("Be Like Thunder(WAV).zip", "https://drive.google.com/uc?id=1tPC7kJJTFT7Dt5SP0dvi3wpY8OzfbakU"),
        ("_bga.zip", "https://drive.google.com/uc?id=1efKnfmLX3GDoUkeNhwauPy-wZWlpuoTV"),
        ("KEY ONLY(OGG).zip", "https://drive.google.com/uc?id=1v7t7NZakVWhPS15jLk4hPcUu4UdFqLJI"),
        ("KEY ONLY(WAV).zip", "https://drive.google.com/uc?id=1qvF1zv1RHLqCJWVb8v2DHAUAIo9ojcq_"),
    ]
    selection = select_work(_work("222"), list_folder=lambda url: expanded)
    assert selection.ambiguous
    assert any("附件" in reason for reason in selection.reasons)
    assert any("1tPC7kJJTFT7Dt5SP0dvi3wpY8OzfbakU" in url for url in [c.url for c in selection.picks])


def test_251_bga_only_never_wins_main() -> None:
    # BGA単体 不再冒充主包：v1+BGA 与 v1(BGAなし) 无内容信号，列歧义交人工
    selection = select_work(_work("251"))
    assert selection.ambiguous
    assert not any("BGA単体" in c.label for c in selection.picks)


def test_115_patch_is_attachment() -> None:
    # v2 追加パッチ 是附件，列歧义待裁定；Fulldata 与补丁不自动合并
    selection = select_work(_work("115"))
    assert selection.ambiguous
    assert any("附件" in reason for reason in selection.reasons)


def test_100_fix_diff_is_attachment() -> None:
    # flac 主包自动取出（1 号是 flac 版），修正差分列歧义待裁定
    selection = select_work(_work("100"))
    assert [c.url for c in selection.picks] == [
        "https://drive.google.com/uc?id=1CxTlFucsWKIqdgzCn3zyDGU4VaPTAs9b&export=download"
    ]
    assert selection.ambiguous


def test_015_addon_chart_is_attachment() -> None:
    # 追加譜面のみ 是附件：本体与附件无内容信号，列歧义
    assert select_work(_work("15")).ambiguous


def test_060_pms_diff_not_deprecated_by_old_in_title() -> None:
    # PMS 差分标题含 Good Old Days，不吃废弃降级，走附件歧义
    selection = select_work(_work("60"))
    assert selection.ambiguous
    assert not any("废弃" in note for note in selection.notes)


def test_078_not_recommended_links_demoted() -> None:
    # 两条带废弃标注的旧链接降备用后无内容信号，列歧义
    assert select_work(_work("78")).ambiguous


def test_327_old_labeled_demoted() -> None:
    # （Old）蓝奏云降备用，（New）与旧 Google 直连仍无内容信号，列歧义
    assert select_work(_work("327")).ambiguous
