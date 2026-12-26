"""虚笔预警：首次出现推、延伸不推、消失不补发、转确认走确认、新虚笔再推。"""

from datetime import datetime, timedelta, timezone

from realtime_analyze_api.rules import RuleConfig
from realtime_analyze_api.samples import BiSpec, make_raw
from realtime_analyze_api.snapshot import trim_snapshot
from realtime_analyze_api.store_mem import MemStore

T0 = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)

D0 = BiSpec("Down", "09:30", "09:45", 105.0, 100.0, True)
U1_UNSURE = BiSpec("Up", "09:45", "09:48", 100.0, 101.0, False)      # 虚笔首次出现
U1_EXTENDED = BiSpec("Up", "09:45", "09:54", 100.0, 103.0, False)    # 同虚笔端点延伸
U1_SURE = BiSpec("Up", "09:45", "09:57", 100.0, 104.0, True)         # 转确认
D2_UNSURE = BiSpec("Down", "09:57", "10:00", 104.0, 102.0, False)    # 新虚笔（新起点）


def snap(last, bis):
    return trim_snapshot(make_raw(last=last, bis=tuple(bis)))


class Runner:
    def __init__(self, **cfg_kw):
        self.store = MemStore()
        self.cfg = RuleConfig(source="srvA", **cfg_kw)
        self.now = T0

    def run(self, last, bis):
        self.now += timedelta(minutes=3)
        return self.store.run(snap(last, bis), self.cfg, self.now)

    def texts(self):
        return [n.text for n in self.store.sent()]


def test_first_appearance_warns_once_and_extension_silent():
    r = Runner()
    r.run("09:45", (D0,))                       # 冷启动基线
    r.run("09:48", (D0, U1_UNSURE))             # 虚笔首次出现 -> 预警
    assert len(r.texts()) == 1
    assert "虚笔预警（未确认）" in r.texts()[0]
    assert "向上笔形成中" in r.texts()[0] and "底分型" in r.texts()[0]
    r.run("09:54", (D0, U1_EXTENDED))           # 端点延伸 -> 不重复推
    assert len(r.texts()) == 1


def test_disappearance_no_cancellation():
    r = Runner()
    r.run("09:45", (D0,))
    r.run("09:48", (D0, U1_UNSURE))
    assert len(r.texts()) == 1
    r.run("09:51", (D0,))                       # 虚笔消失（结构破坏）-> 不补发撤销
    assert len(r.texts()) == 1
    assert all("撤销" not in t for t in r.texts())


def test_turning_sure_uses_existing_confirmation_and_new_bi_warns_again():
    r = Runner()
    r.run("09:45", (D0,))
    r.run("09:48", (D0, U1_UNSURE))             # 虚笔预警
    r.run("10:00", (D0, U1_SURE, D2_UNSURE))    # 转确认走确认消息 + 新虚笔预警
    texts = r.texts()
    assert len(texts) == 3
    assert "虚笔预警" in texts[0]
    assert "向上笔确认" in texts[1]
    assert "虚笔预警（未确认）" in texts[2]
    assert "向下笔形成中" in texts[2] and "顶分型" in texts[2]


def test_cold_start_baseline_silent():
    r = Runner()
    r.run("09:48", (D0, U1_UNSURE))             # 冷启动已有虚笔 -> 只记基线不推
    assert r.texts() == []
    r.run("09:54", (D0, U1_EXTENDED))           # 延伸仍不推
    assert r.texts() == []


def test_switch_off_disables_warning():
    r = Runner(bi_warn_enabled=False)
    r.run("09:45", (D0,))
    r.run("09:48", (D0, U1_UNSURE))
    assert r.texts() == []
