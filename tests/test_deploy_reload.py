from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import yaml

from dagster_uc._helm.models import ReleaseRevisionStatus
from dagster_uc.config import load_config
from dagster_uc.uc_handler import DagsterUserCodeHandler


def _make_handler(environment: str = "dev") -> tuple[DagsterUserCodeHandler, MagicMock]:
    config = load_config(environment, path="tests/config/.config_user_code_deployments.yaml")
    mock_api = MagicMock(name="kr8s_api")
    handler = DagsterUserCodeHandler(config, mock_api)
    return handler, mock_api


def test_deploy_to_k8s_reloads_deployments_using_handler_api() -> None:
    """Verify Deployment.get receives api=self.api when reloading Dagster deployments."""
    handler, mock_api = _make_handler("acc")

    mock_configmap = {"data": {"yaml": yaml.dump({"deployments": []})}}
    mock_installed = MagicMock()
    mock_installed.status = ReleaseRevisionStatus.DEPLOYED

    mock_helm_client = MagicMock()
    mock_helm_client.get_chart = AsyncMock(return_value=MagicMock())
    mock_helm_client.install_or_upgrade_release = AsyncMock(return_value=mock_installed)

    mock_deployment = MagicMock()

    with (
        patch.object(handler, "_read_namespaced_config_map", return_value=mock_configmap),
        patch.object(handler, "update_dagster_workspace_yaml"),
        patch("dagster_uc.uc_handler.login_registry_helm"),
        patch("dagster_uc._helm.Client", return_value=mock_helm_client),
        patch("dagster_uc.uc_handler.Deployment.get", return_value=mock_deployment) as mock_get,
    ):
        handler.deploy_to_k8s(reload_dagster=True)

    assert mock_get.call_count == 2
    mock_get.assert_any_call(
        "dagster-daemon",
        namespace=handler.config.kubernetes_config.namespace,
        api=mock_api,
    )
    mock_get.assert_any_call(
        "dagster-dagster-webserver",
        namespace=handler.config.kubernetes_config.namespace,
        api=mock_api,
    )
    assert mock_deployment.patch.call_count == 2
    for call in mock_deployment.patch.call_args_list:
        patch_body = call.args[0]
        annotations = patch_body["spec"]["template"]["metadata"]["annotations"]
        assert "kubectl.kubernetes.io/restartedAt" in annotations


def test_deploy_to_k8s_skips_reload_when_disabled() -> None:
    """Verify Deployment.get is not called when reload_dagster is False."""
    handler, _ = _make_handler("dev")

    mock_configmap = {"data": {"yaml": yaml.dump({"deployments": []})}}
    mock_installed = MagicMock()
    mock_installed.status = ReleaseRevisionStatus.DEPLOYED

    mock_helm_client = MagicMock()
    mock_helm_client.get_chart = AsyncMock(return_value=MagicMock())
    mock_helm_client.install_or_upgrade_release = AsyncMock(return_value=mock_installed)

    with (
        patch.object(handler, "_read_namespaced_config_map", return_value=mock_configmap),
        patch.object(handler, "update_dagster_workspace_yaml"),
        patch("dagster_uc.uc_handler.login_registry_helm"),
        patch("dagster_uc._helm.Client", return_value=mock_helm_client),
        patch("dagster_uc.uc_handler.Deployment.get") as mock_get,
    ):
        handler.deploy_to_k8s(reload_dagster=False)

    mock_get.assert_not_called()
