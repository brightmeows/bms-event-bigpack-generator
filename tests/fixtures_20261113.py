"""20261113 更新轮实锤案例的真快照 addr 片段：评分器回归基线。"""

from typing import TypedDict


class FixtureCase(TypedDict):
    title: str
    size: str
    addr: list[str]


FIXTURES: dict[str, FixtureCase] = {
    "203": {
        "title": "adiantum-2026 VIVID BMS edit-",
        "size": "54671 KB",
        "addr": [
            "【ver1.0】",
            "https://drive.google.com/file/d/1I5yVZEoAzYaMR-3_9c4fm-_LkH7XK1n-/view?usp=drive_link",
            "【ver1.1】",
            "https://drive.google.com/file/d/1y0kTrFwbEWgNGDDIWV_LP1QvpvdIrtDC/view?usp=drive_link",
        ],
    },
    "174": {
        "title": "W0RK4H0L1C",
        "size": "99344 KB",
        "addr": [
            "■ver1.1：Insane譜面追加版",
            "BMSファイル全量↓",
            "https://www.mediafire.com/file/q4r7s08fojws1l8/W0RK4H0L1C_bms_v1.1.zip/file",
            "Insane譜面単体↓",
            "https://www.mediafire.com/file/91ee4haycaq80vk/_W0RK4H0L1C_SPI.bms/file",
            "～ old ～",
            "■ver1.0",
            "https://www.mediafire.com/file/5zf0tijo8qejwdn/W0RK4H0L1C_bms.zip/file",
        ],
    },
    "181": {
        "title": "Through the Interstice",
        "size": "36217 KB",
        "addr": [
            "OGG + AVI(Legacy, 1:1 ratio, WMV codec):",
            "https://drive.google.com/file/d/1pcXEEpOfLJ1wdodoRWoT6cM775gOu-L8",
            "(32.8MB)",
            "2026/10/29 Revised:",
            "OGG + AVI(16:9 ratio, MPEG-4 codec):",
            "https://drive.google.com/file/d/1nwJQlrYElar_rytCodY_O9eja8KjPmyw",
            "(35.3MB)",
        ],
    },
    "472": {
        "title": "4HAKKUH",
        "size": "75000 KB",
        "addr": [
            "(Latest revision / 最新版)",
            "https://drive.google.com/file/d/1BiOBb3vCHTWHE5LIZzCBs9KgsbOC8-vW/view?usp=sharing",
            "(Please do not use this URL below / 下記のURLは使用しないでください)",
            "~~",
            "https://drive.google.com/file/d/1Kb3xNCrKrtMd4dUHn9IrYmDLcb4ofWyg/view?usp=sharing~~",
        ],
    },
    "222": {
        "title": "Be Like Thunder",
        "size": "45513 KB",
        "addr": [
            "OGG/WAV BMS download",
            "https://drive.google.com/drive/folders/1vDD6z_4Zil9KHQXGOkvKQtuNrF-ZlMDz?usp=sharing",
            "KEY or BGA only",
            "https://drive.google.com/drive/folders/1qMGSE2V7FkH4PdDWrSWoGV6zis8jLw7F?usp=sharing",
        ],
    },
    "251": {
        "title": "ywvhrakscz",
        "size": "51966 KB",
        "addr": [
            "v1+BGA:",
            "https://drive.usercontent.google.com/download?id=1XJ-mr5arXYFj5PCgOvV6hsSCOewLj7yT&export=download",
            "BGA単体(mp4/beatoraja向け):",
            "https://drive.usercontent.google.com/download?id=10lR0b3cH1XBlzYDedMRLtMyIiZ7UElbb&export=download",
            "BGA単体(mpg/LR2向け):",
            "https://drive.usercontent.google.com/download?id=10bt34Z-7zoEGVIiWGbl_twB_D6RkXnzX&export=download",
            "v1(BGAなし):",
            "https://drive.usercontent.google.com/download?id=1bKiiEVogq7TkvjuSuJpMGwOpwq26AaEk&export=download",
        ],
    },
    "115": {
        "title": "Never say Never",
        "size": "97416 KB",
        "addr": [
            "v2 Fulldata",
            "https://drive.google.com/uc?export=download&id=1GdvZl9kZGIBREnMwLMkwRueHw1JUuuh2",
            "v2 追加パッチ（～10/30 DL者用 / 7K BEGINNER+9K+readme）",
            "https://drive.google.com/uc?export=download&id=1cKYw8lrgjn_dCKVXH64NZgR5F6daFaRm",
        ],
    },
    "100": {
        "title": "Fragments VI",
        "size": "14482 KB",
        "addr": [
            "ogg（mpeg，解像度392x392）版（14,482 kB）",
            "https://drive.google.com/uc?id=1Eyk_9yjzcw3ghFu6P-NZFQoFgFXiDBPx&export=download",
            "低音質ogg・低画質（mpeg，解像度256x256）版（8,260 kB）",
            "https://drive.google.com/uc?id=10cIdfqDf1NprNeKLW_Pgg6WqxnknRR46&export=download",
            "低音質ogg・低画質mp4（mp4，解像度392x392）版（5,869 kB）",
            "https://drive.google.com/uc?id=1XoIZDFpWY4-8ifvkS_X_HfwOhrAr-T2z&export=download",
            "ogg+mp4版（mp4，解像度640x360）（11,037 kB）",
            "https://drive.google.com/uc?id=1j2zb0k8qGH8W11a0ds74dHBOSN-0j6WD&export=download",
            "高音質ogg+mp4版（mp4，解像度640x360）（17,232 kB）",
            "https://drive.google.com/uc?id=1m-s83d0fme8qfMUuqw-3im9GlH0AHtB2&export=download",
            "flac版（mp4，解像度640x360）（39,399 kB）",
            "https://drive.google.com/uc?id=1CxTlFucsWKIqdgzCn3zyDGU4VaPTAs9b&export=download",
            "7keys hyper修正差分ファイル（9 kB）",
            "https://drive.google.com/uc?id=1Trrlg4Kvzavyl09C52KXZ2mcGBZ1fr5q&export=download",
        ],
    },
    "15": {
        "title": "いただきっ！聖夜の一番星！",
        "size": "86000 KB",
        "addr": [
            "https://drive.google.com/file/d/1_gubNS4cGd7c_i_AR18naFaIyznVlJw_/view?usp=sharing",
            "（本体 9K N,DP N/H追加済）",
            "https://drive.google.com/file/d/1ew9sdRxFGdjJ_zFXPYGZGltRfKeI3V38/view?usp=sharing",
            "（すでに本体を持っている方向け 追加譜面のみ）",
        ],
    },
    "60": {
        "title": "Breather",
        "size": "132198 KB",
        "addr": [
            "Original:",
            "https://drive.google.com/file/d/1BJleehPQ_fgiJD8qnyn3Bsb8nbR6nMFi/view?usp=sharing",
            "【PMS差分追加】【45★ PMS [Good Old Days] by 9RAN】",
            "https://drive.google.com/file/d/14KvZY3tSZXus2vCoW54Iows-uruyH6tP/view?usp=sharing",
        ],
    },
    "78": {
        "title": "帰墟一葉",
        "size": "600000 KB",
        "addr": [
            "new link:",
            "https://drive.google.com/file/d/18j4gjaQwbPzGR4lnKpuTis8Vm6GPuRic/view?usp=sharing",
            "(not recommended)10/10 BGA fix/SPL chart BGA fix link:",
            "https://drive.google.com/file/d/1_J3Omo3x2YwSJ59n003LtT-pJgkHZ62o/view?usp=sharing",
            "(not recommended)10/02 original link:",
            "https://drive.google.com/file/d/1gWCFYXCnL8OA6-XVtAcqaQyIpuzn2BE_/view?usp=sharing",
            "(for 10/02 pack)BGA fix/SPL BGA patch:",
            "https://drive.google.com/drive/folders/1l4KoGz67tk-8kja47QV9C0MO1GALp1TG?usp=drive_link",
            "11/06 kiitsu chart append:",
            "https://drive.google.com/file/d/13cLCVUGEsKbksjoZ95Xjdj3TMloPwcx9/view?usp=drive_link",
        ],
    },
    "327": {
        "title": "Go Forward。 With Yourself",
        "size": "54100 KB",
        "addr": [
            "（Old）",
            "蓝奏云：",
            "https://wwbfy.lanzn.com/iwBBd4ch3q2f",
            "Google：",
            "https://drive.google.com/file/d/19y4fdu8i60vAEQsrcyrJnRxAY8YrokWq/view?usp=drive_link",
            "（New）",
            "Google：",
            "https://drive.google.com/file/d/1Zt2A71pFAQxKdoFzrm3mubUESiSdCzK1",
        ],
    },
}
