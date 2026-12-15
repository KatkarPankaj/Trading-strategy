from threading import Event, Thread

from stockmarket.core.observability.health import HealthMonitor
from stockmarket.core.persistence.database import SQLiteDatabase


def test_wal_health_probe_does_not_contend_with_paper_writer(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "paper.db"), lock_timeout=0.05)
    entered, release = Event(), Event()

    def persist():
        with db.transaction():
            entered.set()
            release.wait(3)

    writer = Thread(target=persist)
    writer.start()
    health = HealthMonitor()
    health.register_check("database", db.healthy)
    try:
        assert entered.wait(2)
        assert db.healthy()
        assert health.report()["status"] != "DOWN"
    finally:
        release.set()
        writer.join()
        db.close()
    assert not db.healthy()
    assert health.report()["status"] == "DOWN"


def test_genuine_protection_failure_is_critical():
    health = HealthMonitor()
    health.register_check("protection", lambda: False)
    assert health.report()["status"] == "DOWN"
