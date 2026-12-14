from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from dagster_uc._helm.models import ReleaseRevisionStatus
from dagster_uc.config import load_config
from dagster_uc.uc_handler import DagsterUserCodeHandler


def _make_handler() -> DagsterUserCodeHandler:
    config = load_config("dev", path="tests/config/.config_user_code_deployments.yaml")
    return DagsterUserCodeHandler(config, MagicMock(name="kr8s_api"))


def test_deploy_to_k8s_closes_event_loop_on_success() -> None:
    """Verify deploy_to_k8s closes its asyncio event loop after deploying."""
    handler = _make_handler()
    mock_configmap = {"data": {"yaml": yaml.dump({"deployments": []})}}
    mock_installed = MagicMock()
    mock_installed.status = ReleaseRevisionStatus.DEPLOYED

    captured_loops: list[asyncio.AbstractEventLoop] = []

    async def fake_get_chart(*args, **kwargs) -> MagicMock:  # noqa: ARG001
        captured_loops.append(asyncio.get_running_loop())
        return MagicMock()

    mock_helm_client = MagicMock()
    mock_helm_client.get_chart = AsyncMock(side_effect=fake_get_chart)
    mock_helm_client.install_or_upgrade_release = AsyncMock(return_value=mock_installed)

    with (
        patch.object(handler, "_read_namespaced_config_map", return_value=mock_configmap),
        patch.object(handler, "update_dagster_workspace_yaml"),
        patch("dagster_uc.uc_handler.login_registry_helm"),
        patch("dagster_uc._helm.Client", return_value=mock_helm_client),
    ):
        handler.deploy_to_k8s(reload_dagster=False)

    assert len(captured_loops) == 1
    assert captured_loops[0].is_closed()


def test_deploy_to_k8s_closes_event_loop_on_error() -> None:
    """Verify deploy_to_k8s still closes its asyncio event loop when Helm raises."""
    handler = _make_handler()
    mock_configmap = {"data": {"yaml": yaml.dump({"deployments": []})}}

    captured_loops: list[asyncio.AbstractEventLoop] = []

    async def failing_get_chart(*args, **kwargs) -> MagicMock:  # noqa: ARG001
        captured_loops.append(asyncio.get_running_loop())
        raise RuntimeError("chart fetch failed")

    mock_helm_client = MagicMock()
    mock_helm_client.get_chart = AsyncMock(side_effect=failing_get_chart)

    with (
        patch.object(handler, "_read_namespaced_config_map", return_value=mock_configmap),
        patch.object(handler, "update_dagster_workspace_yaml"),
        patch("dagster_uc.uc_handler.login_registry_helm"),
        patch("dagster_uc._helm.Client", return_value=mock_helm_client),
        pytest.raises(RuntimeError, match="chart fetch failed"),
    ):
        handler.deploy_to_k8s(reload_dagster=False)

    assert len(captured_loops) == 1
    assert captured_loops[0].is_closed()
