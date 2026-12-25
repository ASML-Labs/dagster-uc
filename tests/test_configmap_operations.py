from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import httpx
import kr8s
import pytest
import yaml

from dagster_uc.config import load_config
from dagster_uc.uc_handler import DagsterUserCodeHandler


def _make_handler() -> DagsterUserCodeHandler:
    config = load_config("dev", path="tests/config/.config_user_code_deployments.yaml")
    return DagsterUserCodeHandler(config, MagicMock(name="kr8s_api"))


def _make_server_error(status_code: int) -> kr8s.ServerError:
    response = httpx.Response(status_code=status_code)
    return kr8s.ServerError(f"HTTP {status_code}", response=response)


def test_upsert_user_deployment_replaces_existing_in_single_patch() -> None:
    """Verify upsert replaces an existing deployment entry with a single ConfigMap patch."""
    handler = _make_handler()
    existing_yaml = yaml.dump(
        {
            "deployments": [
                {"name": "other-deploy", "image": {"tag": "1.0.0-0"}},
                {"name": "target-deploy", "image": {"tag": "1.0.0-0"}},
            ],
        },
    )
    mock_cm = MagicMock()
    mock_cm.__getitem__.side_effect = lambda key: (
        {"annotations": {}} if key == "metadata" else {"yaml": existing_yaml}
    )

    with patch.object(handler, "_read_namespaced_config_map", return_value=mock_cm):
        handler.upsert_user_deployment_in_configmap(
            {"name": "target-deploy", "image": {"tag": "1.0.0-1"}},
        )

    mock_cm.patch.assert_called_once()
    patched_yaml = yaml.safe_load(mock_cm.patch.call_args.args[0]["data"]["yaml"])
    deployments = patched_yaml["deployments"]
    assert deployments == [
        {"name": "other-deploy", "image": {"tag": "1.0.0-0"}},
        {"name": "target-deploy", "image": {"tag": "1.0.0-1"}},
    ]


def test_upsert_user_deployment_appends_when_missing() -> None:
    """Verify upsert appends a new deployment entry when not already present."""
    handler = _make_handler()
    existing_yaml = yaml.dump({"deployments": [{"name": "other-deploy"}]})
    mock_cm = MagicMock()
    mock_cm.__getitem__.side_effect = lambda key: (
        {"annotations": {}} if key == "metadata" else {"yaml": existing_yaml}
    )

    with patch.object(handler, "_read_namespaced_config_map", return_value=mock_cm):
        handler.upsert_user_deployment_in_configmap({"name": "new-deploy"})

    mock_cm.patch.assert_called_once()
    patched_yaml = yaml.safe_load(mock_cm.patch.call_args.args[0]["data"]["yaml"])
    assert patched_yaml["deployments"] == [{"name": "other-deploy"}, {"name": "new-deploy"}]


def test_acquire_semaphore_uses_resource_version_on_patch() -> None:
    """Verify acquire_semaphore includes resourceVersion, lock_id, and acquired_at."""
    handler = _make_handler()
    mock_cm = MagicMock()
    mock_cm.data = {"locked": "false"}
    mock_cm.metadata = {"resourceVersion": "42"}

    with patch("dagster_uc.uc_handler.ConfigMap.get", return_value=mock_cm):
        acquired = handler.acquire_semaphore(name="my-deploy")

    assert acquired is True
    assert handler._lock_id is not None
    mock_cm.patch.assert_called_once()
    patch_body = mock_cm.patch.call_args.args[0]
    assert patch_body["metadata"] == {"resourceVersion": "42"}
    assert patch_body["data"]["locked"] == "true"
    assert patch_body["data"]["locker"] == "my-deploy"
    assert patch_body["data"]["lock_id"] == handler._lock_id
    assert datetime.fromisoformat(patch_body["data"]["acquired_at"]).tzinfo is not None


def test_acquire_semaphore_reclaims_stale_lock() -> None:
    """Verify acquire_semaphore reclaims a lock whose acquired_at is older than the TTL."""
    handler = _make_handler()
    stale_time = (datetime.now(UTC) - timedelta(seconds=3600)).isoformat()
    mock_cm = MagicMock()
    mock_cm.data = {
        "locked": "true",
        "locker": "crashed-deploy",
        "lock_id": "old-id",
        "acquired_at": stale_time,
    }
    mock_cm.metadata = {"resourceVersion": "7"}

    with patch("dagster_uc.uc_handler.ConfigMap.get", return_value=mock_cm):
        acquired = handler.acquire_semaphore(name="new-deploy", lock_ttl_seconds=1800)

    assert acquired is True
    mock_cm.patch.assert_called_once()
    patch_body = mock_cm.patch.call_args.args[0]
    assert patch_body["metadata"] == {"resourceVersion": "7"}
    assert patch_body["data"]["locker"] == "new-deploy"
    assert patch_body["data"]["lock_id"] != "old-id"


def test_acquire_semaphore_respects_fresh_lock() -> None:
    """Verify acquire_semaphore does not steal a lock acquired within the TTL."""
    handler = _make_handler()
    fresh_time = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
    mock_cm = MagicMock()
    mock_cm.data = {
        "locked": "true",
        "locker": "active-deploy",
        "lock_id": "active-id",
        "acquired_at": fresh_time,
    }
    mock_cm.metadata = {"resourceVersion": "7"}

    with patch("dagster_uc.uc_handler.ConfigMap.get", return_value=mock_cm):
        acquired = handler.acquire_semaphore(name="new-deploy", lock_ttl_seconds=1800)

    assert acquired is False
    mock_cm.patch.assert_not_called()


def test_acquire_semaphore_treats_legacy_lock_without_timestamp_as_active() -> None:
    """Verify locks without acquired_at are not treated as stale."""
    handler = _make_handler()
    mock_cm = MagicMock()
    mock_cm.data = {"locked": "true", "locker": "legacy-deploy"}
    mock_cm.metadata = {"resourceVersion": "7"}

    with patch("dagster_uc.uc_handler.ConfigMap.get", return_value=mock_cm):
        assert handler.acquire_semaphore(name="new-deploy", lock_ttl_seconds=1800) is False
    mock_cm.patch.assert_not_called()


def test_release_semaphore_skips_when_handler_never_acquired_lock() -> None:
    """Verify release_semaphore does not unlock when this handler owns no lock_id."""
    handler = _make_handler()
    assert handler._lock_id is None

    with patch("dagster_uc.uc_handler.ConfigMap.get") as mock_get:
        handler.release_semaphore()

    mock_get.assert_not_called()


def test_release_semaphore_skips_when_owned_by_another_lock_id() -> None:
    """Verify release_semaphore does not unlock a lock stolen or reset by another caller."""
    handler = _make_handler()
    handler._lock_id = "my-lock-id"
    mock_cm = MagicMock()
    mock_cm.data = {
        "locked": "true",
        "locker": "other-deploy",
        "lock_id": "other-lock-id",
    }
    mock_cm.metadata = {"resourceVersion": "9"}

    with patch("dagster_uc.uc_handler.ConfigMap.get", return_value=mock_cm):
        handler.release_semaphore()

    mock_cm.patch.assert_not_called()
    assert handler._lock_id is None


def test_release_semaphore_patches_with_resource_version_when_owned() -> None:
    """Verify release_semaphore unlocks with resourceVersion when lock_id matches."""
    handler = _make_handler()
    handler._lock_id = "my-lock-id"
    mock_cm = MagicMock()
    mock_cm.data = {
        "locked": "true",
        "locker": "my-deploy",
        "lock_id": "my-lock-id",
    }
    mock_cm.metadata = {"resourceVersion": "9"}

    with patch("dagster_uc.uc_handler.ConfigMap.get", return_value=mock_cm):
        handler.release_semaphore()

    mock_cm.patch.assert_called_once_with(
        {
            "data": {"locked": "false", "locker": "", "lock_id": "", "acquired_at": ""},
            "metadata": {"resourceVersion": "9"},
        },
    )
    assert handler._lock_id is None


def test_release_semaphore_handles_conflict_gracefully() -> None:
    """Verify a 409 Conflict during release does not raise."""
    handler = _make_handler()
    handler._lock_id = "my-lock-id"
    mock_cm = MagicMock()
    mock_cm.data = {"locked": "true", "locker": "my-deploy", "lock_id": "my-lock-id"}
    mock_cm.metadata = {"resourceVersion": "9"}
    mock_cm.patch.side_effect = _make_server_error(409)

    with patch("dagster_uc.uc_handler.ConfigMap.get", return_value=mock_cm):
        handler.release_semaphore()

    assert handler._lock_id is None


def test_deployment_lock_times_out_when_lock_stays_held() -> None:
    """Verify deployment_lock raises TimeoutError once lock_timeout elapses."""
    handler = _make_handler()
    with (
        patch.object(handler, "acquire_semaphore", return_value=False),
        patch.object(handler, "acquire_semaphore_locker", return_value="other-deploy"),
        patch("dagster_uc.uc_handler.time.sleep"),
        patch("dagster_uc.uc_handler.time.monotonic", side_effect=[0.0, 5.0, 10.0]),
        pytest.raises(TimeoutError, match="Timed out after 10s.*other-deploy"),
        handler.deployment_lock(name="my-deploy", lock_timeout=10, poll_interval=5),
    ):
        pass


def test_deployment_lock_only_resets_on_first_attempt() -> None:
    """Verify reset_lock=True is only sent on the initial acquisition attempt."""
    handler = _make_handler()
    with (
        patch.object(handler, "acquire_semaphore", side_effect=[False, True]) as mock_acquire,
        patch.object(handler, "acquire_semaphore_locker", return_value="other-deploy"),
        patch.object(handler, "release_semaphore") as mock_release,
        patch("dagster_uc.uc_handler.time.sleep"),
        patch("dagster_uc.uc_handler.time.monotonic", side_effect=[0.0, 1.0]),
        handler.deployment_lock(
            name="my-deploy",
            reset_lock=True,
            lock_timeout=30,
            poll_interval=5,
        ),
    ):
        pass

    assert mock_acquire.call_count == 2
    assert mock_acquire.call_args_list[0].kwargs == {"reset_lock": True, "name": "my-deploy"}
    assert mock_acquire.call_args_list[1].kwargs == {"reset_lock": False, "name": "my-deploy"}
    mock_release.assert_called_once()


def test_deployment_lock_releases_on_exception() -> None:
    """Verify deployment_lock always releases the semaphore when body raises."""
    handler = _make_handler()
    with (
        patch.object(handler, "acquire_semaphore", return_value=True),
        patch.object(handler, "release_semaphore") as mock_release,
        pytest.raises(RuntimeError, match="boom"),
        handler.deployment_lock(name="my-deploy"),
    ):
        raise RuntimeError("boom")

    mock_release.assert_called_once()


def test_deployment_lock_validates_timeout_and_poll_interval() -> None:
    """Verify deployment_lock rejects negative lock_timeout and non-positive poll_interval."""
    handler = _make_handler()
    with pytest.raises(ValueError, match="lock_timeout"), handler.deployment_lock(lock_timeout=-1):
        pass
    with (
        pytest.raises(ValueError, match="poll_interval"),
        handler.deployment_lock(poll_interval=0),
    ):
        pass


def test_deployment_lock_fails_immediately_when_lock_timeout_is_zero() -> None:
    """Verify lock_timeout=0 fails immediately without sleeping when lock is held."""
    handler = _make_handler()
    with (
        patch.object(handler, "acquire_semaphore", return_value=False),
        patch.object(handler, "acquire_semaphore_locker", return_value="other-deploy"),
        patch("dagster_uc.uc_handler.time.sleep") as mock_sleep,
        patch("dagster_uc.uc_handler.time.monotonic", side_effect=[0.0, 0.0]),
        pytest.raises(TimeoutError, match="Timed out after 0s"),
        handler.deployment_lock(name="my-deploy", lock_timeout=0),
    ):
        pass
    mock_sleep.assert_not_called()


def test_replace_all_user_deployments_in_configmap() -> None:
    """Verify replace_all_user_deployments_in_configmap keeps only the new deployment."""
    handler = _make_handler()
    existing_yaml = yaml.dump(
        {
            "deployments": [
                {"name": "broken-a"},
                {"name": "broken-b"},
                {"name": "target-deploy", "image": {"tag": "1.0.0-0"}},
            ],
        },
    )
    mock_cm = MagicMock()
    mock_cm.__getitem__.side_effect = lambda key: (
        {"annotations": {}} if key == "metadata" else {"yaml": existing_yaml}
    )

    with patch.object(handler, "_read_namespaced_config_map", return_value=mock_cm):
        handler.replace_all_user_deployments_in_configmap(
            {"name": "target-deploy", "image": {"tag": "1.0.0-1"}},
        )

    mock_cm.patch.assert_called_once()
    patched_yaml = yaml.safe_load(mock_cm.patch.call_args.args[0]["data"]["yaml"])
    assert patched_yaml["deployments"] == [
        {"name": "target-deploy", "image": {"tag": "1.0.0-1"}},
    ]


def test_acquire_semaphore_returns_false_on_patch_conflict() -> None:
    """Verify acquire_semaphore returns False when another caller wins the patch race (409)."""
    handler = _make_handler()
    mock_cm = MagicMock()
    mock_cm.data = {"locked": "false"}
    mock_cm.metadata = {"resourceVersion": "42"}
    mock_cm.patch.side_effect = _make_server_error(409)

    with patch("dagster_uc.uc_handler.ConfigMap.get", return_value=mock_cm):
        assert handler.acquire_semaphore(name="my-deploy") is False


def test_acquire_semaphore_returns_false_on_create_conflict() -> None:
    """Verify acquire_semaphore returns False when another caller wins the create race (409)."""
    handler = _make_handler()
    mock_cm_instance = MagicMock()
    mock_cm_instance.create.side_effect = _make_server_error(409)

    with patch("dagster_uc.uc_handler.ConfigMap", return_value=mock_cm_instance) as mock_cm_cls:
        mock_cm_cls.get.side_effect = kr8s.NotFoundError("not found")
        assert handler.acquire_semaphore(name="my-deploy") is False

    mock_cm_instance.create.assert_called_once()


def test_acquire_semaphore_reraises_non_conflict_server_error() -> None:
    """Verify acquire_semaphore does not swallow non-409 Kubernetes API errors."""
    handler = _make_handler()
    mock_cm = MagicMock()
    mock_cm.data = {"locked": "false"}
    mock_cm.metadata = {"resourceVersion": "42"}
    mock_cm.patch.side_effect = _make_server_error(500)

    with (
        patch("dagster_uc.uc_handler.ConfigMap.get", return_value=mock_cm),
        pytest.raises(kr8s.ServerError),
    ):
        handler.acquire_semaphore(name="my-deploy")


def test_acquire_semaphore_locker_handles_missing_configmap() -> None:
    """Verify acquire_semaphore_locker returns fallback string if ConfigMap disappears."""
    handler = _make_handler()
    with patch("dagster_uc.uc_handler.ConfigMap.get", side_effect=kr8s.NotFoundError("gone")):
        assert handler.acquire_semaphore_locker() == "Unknown Locking Deployment"
