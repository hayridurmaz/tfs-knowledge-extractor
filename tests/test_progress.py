import logging

from kg.progress import Progress, duration


def test_duration():
    assert [duration(s) for s in (0, 59, 61, 3700)] == ["0s", "59s", "1m01s", "1h01m"]


def test_tick_prefix():
    p = Progress(logging.getLogger("t"), "fetch", 4)
    assert p.tick().startswith("[1/4 25%")
    p.tick(), p.tick()
    assert p.tick() == "[4/4 100%]"
    assert Progress(logging.getLogger("t"), "x").tick() == "[1]"   # unknown total


def test_add_logs_percentage_and_finish(caplog):
    caplog.set_level(logging.INFO)
    p = Progress(logging.getLogger("t"), "embed DocSection", 1000, every=0)
    p.add(250, "10 embedded")
    p.finish("1,000 embedded")
    lines = [r.getMessage() for r in caplog.records]
    assert lines[0].startswith("embed DocSection: 25% (250/1,000), 10 embedded, ")
    assert lines[1].startswith("embed DocSection: 25% (250/1,000), 1,000 embedded, ")


def test_quiet_when_fast(caplog):
    caplog.set_level(logging.INFO)
    p = Progress(logging.getLogger("t"), "neo4j write", 10)   # every=30 s: a short step logs nothing
    p.add(10)
    p.finish()
    assert not caplog.records
