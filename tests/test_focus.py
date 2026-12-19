"""pigeon/focus.py: one agent window in front at a time, never while the person is using the Mac."""
import threading
import time

import pytest

from pigeon import focus


@pytest.fixture
def mac(monkeypatch):
    state = {"idle": 60.0, "front": 100, "log": []}  # 100 is the person's app
    monkeypatch.setattr(focus, "user_idle", lambda: state["idle"])
    monkeypatch.setattr(focus, "frontmost", lambda: state["front"])

    def activate(pid):
        state["front"] = pid
        state["log"].append(pid)
        return True
    monkeypatch.setattr(focus, "activate", activate)
    return state


def make(pid, tmp_path, **kw):
    return focus.Focus(pid, lock_path=tmp_path / "focus.lock", idle=0.5, **kw)


def test_takes_the_front_and_gives_it_back(mac, tmp_path):
    f = make(1, tmp_path)
    f.take()
    assert f.held and mac["front"] == 1
    f.release()
    assert not f.held and mac["front"] == 100


def test_one_agent_in_front_at_a_time(mac, tmp_path):
    a, b = make(1, tmp_path), make(2, tmp_path)
    a.take()
    got = threading.Event()
    t = threading.Thread(target=lambda: (b.take(), got.set()))
    t.start()
    time.sleep(0.6)
    assert not got.is_set() and mac["front"] == 1
    a.release()
    assert got.wait(3) and mac["front"] == 2
    b.release()
    t.join()


def test_waits_for_the_person(mac, tmp_path):
    mac["idle"] = 0.0
    f = make(1, tmp_path)
    done = threading.Event()
    t = threading.Thread(target=lambda: (f.take(), done.set()))
    t.start()
    time.sleep(0.7)
    assert not done.is_set() and mac["front"] == 100
    mac["idle"] = 10.0
    assert done.wait(3) and mac["front"] == 1
    assert f.waited >= 0.5
    f.release()
    t.join()


def test_lets_go_when_the_person_comes_back(mac, tmp_path):
    f = make(1, tmp_path)
    f.take()
    mac["idle"] = 0.1  # they touched the mouse mid-burst
    done = threading.Event()
    t = threading.Thread(target=lambda: (f.take(), done.set()))
    t.start()
    time.sleep(0.3)
    assert mac["front"] == 100 and not done.is_set()  # handed back at once, now waiting
    mac["idle"] = 10.0
    assert done.wait(3) and mac["front"] == 1
    f.release()
    t.join()


def test_stop_while_waiting(mac, tmp_path):
    mac["idle"] = 0.0
    f = make(1, tmp_path, stop=lambda: True)
    with pytest.raises(focus._Stopped):
        f.take()
    assert not f.held


def test_plain_pages_have_no_baton():
    class P:
        context = object()
    assert focus.for_page(P()) is None
