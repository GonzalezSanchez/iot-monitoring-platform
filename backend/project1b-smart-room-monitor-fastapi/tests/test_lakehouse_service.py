import pytest

from repositories import lakehouse_repository
from services import lakehouse_service as lakehouse_service_module
from services.lakehouse_service import LakehouseService


@pytest.fixture
def service():
    return LakehouseService(ttl_seconds=100)


def test_get_summary_caches_within_ttl(monkeypatch, service):
    calls = []
    monkeypatch.setattr(
        lakehouse_repository, "get_summary", lambda: calls.append(1) or {"total_events": 1}
    )

    first = service.get_summary()
    second = service.get_summary()

    assert first == second == {"total_events": 1}
    assert len(calls) == 1


def test_get_summary_refetches_after_ttl(monkeypatch, service):
    calls = []
    monkeypatch.setattr(
        lakehouse_repository, "get_summary", lambda: calls.append(1) or {"total_events": len(calls)}
    )

    clock = {"t": 0.0}
    monkeypatch.setattr(lakehouse_service_module.time, "monotonic", lambda: clock["t"])

    first = service.get_summary()
    clock["t"] += 100.0  # ttl is 100s, so this must trigger a refetch
    second = service.get_summary()

    assert first == {"total_events": 1}
    assert second == {"total_events": 2}
    assert len(calls) == 2


def test_get_anomalies_different_limit_is_separate_cache_entry(monkeypatch, service):
    calls = []
    monkeypatch.setattr(
        lakehouse_repository,
        "get_anomalies",
        lambda limit: calls.append(limit) or [{"limit": limit}],
    )

    result_50 = service.get_anomalies(limit=50)
    result_100 = service.get_anomalies(limit=100)
    result_50_again = service.get_anomalies(limit=50)

    assert result_50 == [{"limit": 50}]
    assert result_100 == [{"limit": 100}]
    assert result_50_again == result_50
    assert calls == [50, 100]  # the second call for limit=50 hit the cache, not the repository


def test_get_rooms_exception_is_not_cached(monkeypatch, service):
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("warehouse unavailable")
        return [{"room_id": "r1"}]

    monkeypatch.setattr(lakehouse_repository, "get_rooms", flaky)

    with pytest.raises(RuntimeError):
        service.get_rooms()

    result = service.get_rooms()

    assert result == [{"room_id": "r1"}]
    assert len(calls) == 2
