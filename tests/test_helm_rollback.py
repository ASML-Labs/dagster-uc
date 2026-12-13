from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from dagster_uc._helm.models import ReleaseRevision
from dagster_uc.config import load_config
from dagster_uc.uc_handler import DagsterUserCodeHandler


def test_deploy_to_k8s_rolls_back_failed_release() -> None:
    """Verify failed Helm install/upgrade rolls back via installed.release without TypeError."""
    config = load_config("dev", path="tests/config/.config_user_code_deployments.yaml")
    handler = DagsterUserCodeHandler(config, MagicMock(name="kr8s_api"))

    mock_command = MagicMock()
    mock_command.rollback = AsyncMock()
    mock_command.status = AsyncMock(
        return_value={
            "name": config.dagster_chart_config.release_name,
            "namespace": config.kubernetes_config.namespace,
            "version": 1,
            "info": {
                "status": "deployed",
                "last_deployed": "2026-01-01T00:00:00Z",
            },
            "manifest": "",
        },
    )

    failed_revision = ReleaseRevision._from_status(
        {
            "name": config.dagster_chart_config.release_name,
            "namespace": config.kubernetes_config.namespace,
            "version": 2,
            "info": {
                "status": "failed",
                "last_deployed": "2026-01-01T00:00:00Z",
            },
            "manifest": "",
        },
        mock_command,
    )

    mock_configmap = {"data": {"yaml": yaml.dump({"deployments": []})}}
    mock_helm_client = MagicMock()
    mock_helm_client.get_chart = AsyncMock(return_value=MagicMock())
    mock_helm_client.install_or_upgrade_release = AsyncMock(return_value=failed_revision)

    with (
        patch.object(handler, "_read_namespaced_config_map", return_value=mock_configmap),
        patch.object(handler, "update_dagster_workspace_yaml"),
        patch("dagster_uc.uc_handler.login_registry_helm"),
        patch("dagster_uc._helm.Client", return_value=mock_helm_client),
        pytest.raises(Exception, match="Helm user-code deployment failed, had to rollback."),
    ):
        handler.deploy_to_k8s(reload_dagster=False)

    mock_command.rollback.assert_awaited_once()
    call_args = mock_command.rollback.call_args
    assert call_args.args[0] == config.dagster_chart_config.release_name
    assert call_args.kwargs["namespace"] == config.kubernetes_config.namespace
