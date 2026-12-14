from __future__ import annotations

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
    """Verify acquire_semaphore includes resourceVersion for optimistic concurrency."""
    handler = _make_handler()
    mock_cm = MagicMock()
    mock_cm.data = {"locked": "false"}
    mock_cm.metadata = {"resourceVersion": "42"}

    with patch("dagster_uc.uc_handler.ConfigMap.get", return_value=mock_cm):
        acquired = handler.acquire_semaphore(name="my-deploy")

    assert acquired is True
    mock_cm.patch.assert_called_once_with(
        {
            "data": {"locked": "true", "locker": "my-deploy"},
            "metadata": {"resourceVersion": "42"},
        },
    )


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
