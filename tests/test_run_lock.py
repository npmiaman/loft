"""A laptop that sleeps (or loses the network) for more than the lock's 2-minute lifetime must still be able to save its session,
unless someone else saved a newer version in the meantime."""
from pigeon.client import PigeonError
from pigeon.engine import RunLock


class FakeClient:
    def __init__(self, version=9, refuse_heartbeat=True, lock_error=None):
        self.version, self.refuse_heartbeat, self.lock_error = version, refuse_heartbeat, lock_error
        self.unlocked, self.locks_taken = [], 0

    def heartbeat(self, pid, lock):
        if self.refuse_heartbeat:
            raise PigeonError(423, "you must hold the run lock to upload profile data")
        return {"ok": True}

    def lock(self, pid):
        if self.lock_error:
            raise self.lock_error
        self.locks_taken += 1
        return {"lock": f"new-{self.locks_taken}", "version": self.version}

    def unlock(self, pid, lock="", force=False):
        self.unlocked.append(lock)


def test_healthy_heartbeat_keeps_the_token():
    k = RunLock(FakeClient(refuse_heartbeat=False), 5, "tok", 9, log=lambda m: None)
    assert k.renew() and k.token == "tok"


def test_lapsed_lock_is_retaken_when_nothing_changed():
    c, logs = FakeClient(version=9), []
    k = RunLock(c, 5, "tok", 9, log=logs.append)
    assert k.renew()
    assert k.token == "new-1" and not k.lost
    assert any("re-taken" in m for m in logs)


def test_newer_version_saved_meanwhile_is_never_overwritten():
    c, logs = FakeClient(version=10), []
    k = RunLock(c, 5, "tok", 9, log=logs.append)
    assert not k.renew()
    assert k.token == "tok" and k.lost
    assert c.unlocked == ["new-1"]  # the lock we briefly took is given straight back
    assert any("not re-taking" in m for m in logs)


def test_someone_else_running_it_is_not_taken_over():
    c = FakeClient(lock_error=PigeonError(409, "profile is running: x on another-mac"))
    k = RunLock(c, 5, "tok", 9, log=lambda m: None)
    assert not k.renew() and k.lost and k.token == "tok"


def test_network_down_does_not_crash_and_recovers():
    class Down(FakeClient):
        def heartbeat(self, pid, lock):
            raise ConnectionError("network is down")
    k = RunLock(Down(), 5, "tok", 9, log=lambda m: None)
    assert not k.renew() and k.token == "tok"
    k.client = FakeClient(refuse_heartbeat=False)
    assert k.renew()
