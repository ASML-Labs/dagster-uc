from __future__ import annotations

import asyncio
import logging
import posixpath
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import NamedTuple

import kr8s
import yaml
from kr8s.objects import (
    ConfigMap,
    Deployment,
    Pod,
)
from kr8s.objects import Role as Role
from kr8s.objects import RoleBinding as RoleBinding
from kr8s.objects import Service as Service
from kr8s.objects import ServiceAccount as ServiceAccount
from packaging.version import Version

from dagster_uc.config import DagsterUserCodeConfiguration
from dagster_uc.configmaps import BASE_CONFIGMAP, BASE_CONFIGMAP_DATA
from dagster_uc.log import logger
from dagster_uc.utils import login_registry_helm


class DagsterDeployment(NamedTuple):
    """Dagster deployment names"""

    full_name: str
    branch_name: str


class DagsterUserCodeHandler:
    """This the dagster-user code handler for common activities such as updating config maps, listing them and modifying them."""

    def __init__(self, config: DagsterUserCodeConfiguration, kr8s_api: kr8s.Api) -> None:
        self.config = config
        self.api = kr8s_api
        self._lock_id: str | None = None

    def _get_default_base_configmap(self) -> dict:
        from copy import deepcopy

        # Create the configmap data
        default_configmap_data = deepcopy(BASE_CONFIGMAP_DATA)
        default_configmap_data["imagePullSecrets"] = [
            item.model_dump() for item in self.config.kubernetes_config.image_pull_secrets
        ]
        default_configmap_data["serviceAccount"]["annotations"] = (
            self.config.kubernetes_config.service_account_annotations
        )

        # Create configmap manifest
        dagster_user_deployments_values_yaml_configmap = deepcopy(BASE_CONFIGMAP)
        dagster_user_deployments_values_yaml_configmap["metadata"]["name"] = (
            self.config.dagster_chart_config.deployments_configmap_name
        )
        # dump raw yaml of the configmap data content into the configmap
        dagster_user_deployments_values_yaml_configmap["data"]["yaml"] = yaml.dump(
            default_configmap_data,
        )
        return dagster_user_deployments_values_yaml_configmap

    def maybe_create_user_deployments_configmap(self) -> None:
        """Creates a user deployments_configmap if it doesn't exist yet."""
        try:
            self._read_namespaced_config_map(
                self.config.dagster_chart_config.deployments_configmap_name,
            )
        except kr8s.NotFoundError:
            dagster_user_deployments_values_yaml_configmap = self._get_default_base_configmap()

            ConfigMap(
                resource=dagster_user_deployments_values_yaml_configmap,
                namespace=self.config.kubernetes_config.namespace,
                api=self.api,
            ).create()

    def remove_all_deployments(self) -> None:
        """This function removes in its entirety the values.yaml for dagster's user-code deployment chart from the k8s
        cluster and replaces it with one with an empty deployments array as read
        from dagster_user_deployments_values_yaml_configmap.
        """
        dagster_user_deployments_values_yaml_configmap = self._get_default_base_configmap()
        configmap = self._read_namespaced_config_map(
            self.config.dagster_chart_config.deployments_configmap_name,
        )
        configmap.patch(dagster_user_deployments_values_yaml_configmap)

    def list_deployments(
        self,
    ) -> list[dict]:
        """Get the contents of the deployments array from the values.yaml of dagster's user-code deployment chart as it is
        currently stored on k8s.
        """
        config_map = self._read_namespaced_config_map(
            self.config.dagster_chart_config.deployments_configmap_name,
        )
        current_deployments: list = yaml.safe_load(config_map["data"]["yaml"])["deployments"]
        return current_deployments

    def get_deployment(
        self,
        name: str,
    ) -> dict | None:
        """Return None if the deployment does not exist. Otherwise, return the deployment config."""
        current_deployments = self.list_deployments()
        deployments = list(filter(lambda x: x["name"] == name, current_deployments))
        if len(deployments):
            return deployments[0]
        else:
            return None

    def _check_deployment_exists(
        self,
        name: str,
    ) -> bool:
        """Return True if the deployment exists. This is done by reading the configmap of values.yaml for dagster's
        user-code deployment chart and checking if the deployments array contains this particular deployment_name
        """
        return self.get_deployment(name) is not None

    def update_dagster_workspace_yaml(
        self,
    ) -> None:
        """This function updates dagster's dagster-workspace-yaml configmap to include all currently configured
        deployments. Should be called after adding or removing user-code deployments.
        """
        configmap = self._read_namespaced_config_map(
            self.config.dagster_chart_config.workspace_yaml_configmap_name,
        )

        last_applied_configuration = (
            configmap["metadata"]
            .get("annotations", {})
            .get("kubectl.kubernetes.io/last-applied-configuration", None)
        )

        def generate_grpc_servers_yaml(servers: list[dict]) -> str:
            data = {"load_from": []}
            for server in servers:
                grpc_server = {
                    "host": server["name"],
                    "port": 3030,
                    "location_name": server["name"].replace(
                        "--",
                        ":",
                    ),  ## We replace the -- separator with `:` for more friendly UI name
                }
                data["load_from"].append({"grpc_server": grpc_server})
            return yaml.dump(data)

        workspaceyaml = generate_grpc_servers_yaml(
            self.list_deployments(),
        )

        new_configmap = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "data": {"workspace.yaml": workspaceyaml},
        }
        new_configmap["metadata"] = {
            "name": self.config.dagster_chart_config.workspace_yaml_configmap_name,
            "namespace": self.config.kubernetes_config.namespace,
            "annotations": {
                "kubectl.kubernetes.io/last-applied-configuration": last_applied_configuration,
            },
        }
        configmap.patch(new_configmap)  # type: ignore

    def deploy_to_k8s(
        self,
        reload_dagster: bool = True,
    ) -> None:
        """This will read the values.yaml for dagster's user-code deployment chart as it exists on k8s, and feed it into
        dagster's user-code deployment chart, generating k8s yaml files for user-code deployments. These yamls are
        applied such that the cluster will now reflect the latest version of the user-code deployment configuration.
        """
        from datetime import datetime

        from pytz import timezone

        from dagster_uc._helm import Client
        from dagster_uc._helm.models import ReleaseRevisionStatus

        tz = timezone("Europe/Amsterdam")

        values_dict = yaml.safe_load(
            self._read_namespaced_config_map(
                self.config.dagster_chart_config.deployments_configmap_name,
            )["data"]["yaml"],
        )
        self.update_dagster_workspace_yaml()

        if (
            self.config.docker_config.use_az_login
            and self.config.docker_config.container_registry_chart_path is not None
        ):
            if self.config.docker_config.deployment_container_registry is None:
                raise ValueError("Deployment Container Registry is not set")
            login_registry_helm(self.config.docker_config.deployment_container_registry)

        RELEASE_NAME = self.config.dagster_chart_config.release_name  # noqa
        helm_client = Client(kubecontext=self.config.kubernetes_config.context)

        async def _deploy_helm_release() -> None:
            if self.config.docker_config.container_registry_chart_path is None:
                chart = await helm_client.get_chart(
                    chart_ref="dagster-user-deployments",
                    repo="https://dagster-io.github.io/helm",
                    version=self.config.dagster_version
                    if not self.config.use_latest_chart_version
                    else None,
                )
            else:
                chart = await helm_client.get_chart(
                    chart_ref=posixpath.join(
                        f"oci://{self.config.docker_config.deployment_container_registry}",
                        self.config.docker_config.container_registry_chart_path,
                    ),
                    version=self.config.dagster_version
                    if not self.config.use_latest_chart_version
                    else None,
                )
            logger.info(
                "Upgrading helm release '%s'...",
                RELEASE_NAME,
            )
            installed = await helm_client.install_or_upgrade_release(
                RELEASE_NAME,
                chart,
                values_dict,
                create_namespace=self.config.helm_config.create_new_namespace,
                namespace=self.config.kubernetes_config.namespace,
                wait=True,
                disable_openapi_validation=self.config.helm_config.disable_openapi_validation,
                skip_schema_validation=self.config.helm_config.skip_schema_validation,
            )
            if installed.status == ReleaseRevisionStatus.FAILED:
                logger.error(
                    "Dagster-usercode helm release install or upgrade failed, rolling back now..",
                )

                await installed.release.rollback()
                raise Exception("Helm user-code deployment failed, had to rollback.")

        asyncio.run(_deploy_helm_release())

        if reload_dagster:
            for deployment_name in ["dagster-daemon", "dagster-dagster-webserver"]:
                deployment = Deployment.get(
                    deployment_name,
                    namespace=self.config.kubernetes_config.namespace,
                    api=self.api,
                )

                reload_patch = {
                    "spec": {
                        "template": {
                            "metadata": {
                                "annotations": {
                                    "kubectl.kubernetes.io/restartedAt": datetime.now(tz).strftime(
                                        "%Y-%m-%dT%H:%M:%S%z",
                                    ),
                                },
                            },
                        },
                    },
                }
                deployment.patch(reload_patch)

    def gen_new_deployment_yaml(
        self,
        name: str,
        image_prefix: str | None,
        tag: str,
    ) -> dict:
        """This function generates yaml for a single user-code deployment, which is to be part of the 'deployments' array in the
        values.yaml for dagster's user-code deployments chart.
        """
        deployment_container_registry = self.config.docker_config.deployment_container_registry
        if deployment_container_registry is None:
            raise ValueError("Deployment container registry was not set")
        deployment = {
            "name": name,
            "image": {
                "repository": posixpath.join(
                    deployment_container_registry,
                    image_prefix or "",
                    name,
                ),
                "tag": tag,
                "pullPolicy": self.config.kubernetes_config.pull_policy,  # Safe, due to versioning of each deployment image
            },
            "dagsterApiGrpcArgs": [
                "-f",
                posixpath.join(self.config.docker_config.docker_root, self.config.code_path),
            ],
            "port": 3030,
            "includeConfigInLaunchedRuns": {
                "enabled": self.config.kubernetes_config.include_config_in_launched_runs,
            },
            "env": [
                item.model_dump() for item in self.config.kubernetes_config.user_code_deployment_env
            ],
            "envConfigMaps": [],
            "envSecrets": [
                item.model_dump()
                for item in self.config.kubernetes_config.user_code_deployment_env_secrets
            ],
            "annotations": {},
            "nodeSelector": {"agentpool": self.config.kubernetes_config.node},
            "affinity": {},
            "resources": {
                "limits": self.config.kubernetes_config.limits.model_dump()
                if self.config.kubernetes_config.limits is not None
                else None,
                "requests": self.config.kubernetes_config.requests.model_dump()
                if self.config.kubernetes_config.requests is not None
                else None,
            },
            "tolerations": [
                {
                    "key": "agentpool",
                    "operator": "Equal",
                    "value": self.config.kubernetes_config.node,
                    "effect": "NoSchedule",
                },
            ],
            "imagePullSecrets": [
                item.model_dump() for item in self.config.kubernetes_config.image_pull_secrets
            ],
            "podSecurityContext": {},
            "securityContext": {},
            "labels": self.config.kubernetes_config.pod_labels,
            "readinessProbe": {
                "enabled": True,
                "periodSeconds": 20,
                "timeoutSeconds": 10,
                "successThreshold": 1,
                "failureThreshold": 3,
            },
            "livenessProbe": {},
            "startupProbe": {"enabled": False},
            "service": {
                "annotations": {
                    "meta.helm.sh/release-name": self.config.dagster_chart_config.release_name,
                    "meta.helm.sh/release-namespace": self.config.kubernetes_config.namespace,
                },
            },
        }
        logger.debug("Generated user code deployment:\n%s", deployment)
        return deployment

    def _read_namespaced_config_map(
        self,
        name: str,
    ) -> ConfigMap:
        """Read a configmap that exists on the k8s cluster"""
        configmap = ConfigMap.get(
            name=name,
            namespace=self.config.kubernetes_config.namespace,
            api=self.api,
        )
        return configmap

    def add_user_deployment_to_configmap(
        self,
        new_deployment: dict,
    ) -> None:
        """This function takes a new user-code deployment yaml and adds it to the deployments array
        in the values.yaml of dagster's user-code deployment chart.
        (referring to the values.yaml that is stored in a configmap on k8s.)
        """

        def modify_func(current_deployments: list[dict]) -> list[dict]:
            return current_deployments + [new_deployment]

        self._modify_user_deployments(modify_func)

    def upsert_user_deployment_in_configmap(
        self,
        new_deployment: dict,
    ) -> None:
        """Replaces an existing user-code deployment in the values.yaml configmap or appends it if absent,
        in a single atomic ConfigMap update.
        """

        def modify_func(current_deployments: list[dict]) -> list[dict]:
            filtered = [d for d in current_deployments if d["name"] != new_deployment["name"]]
            return filtered + [new_deployment]

        self._modify_user_deployments(modify_func)

    def replace_all_user_deployments_in_configmap(
        self,
        new_deployment: dict,
    ) -> None:
        """Replaces the entire deployments array in the values.yaml configmap with only new_deployment."""

        def modify_func(current_deployments: list[dict]) -> list[dict]:
            removed = [
                d["name"] for d in current_deployments if d["name"] != new_deployment["name"]
            ]
            if removed:
                logger.info(
                    "Removing all other deployments from '%s': %s",
                    self.config.environment,
                    ", ".join(removed),
                )
            return [new_deployment]

        self._modify_user_deployments(modify_func)

    def remove_user_deployment_from_configmap(
        self,
        name: str,
    ) -> None:
        """This function removes a user-code deployment yaml from the deployments array
        in the values.yaml of dagster's user-code deployment chart.
        (referring to the values.yaml that is stored in a configmap on k8s.)
        """

        def modify_func(current_deployments: list[dict]) -> list[dict]:
            filtered = list(filter(lambda d: d["name"] != name, current_deployments))
            if len(filtered) == len(current_deployments):
                logger.warning(
                    f'Deployment name "{name}" does not seem to exist in environment "{self.config.environment}". Proceeding to attempt deletion of k8s resources anyways.',
                )
            return filtered

        self._modify_user_deployments(modify_func)

    def _modify_user_deployments(
        self,
        modify_func: Callable[[list[dict]], list[dict]],
    ) -> None:
        """Modifies the deployments array of the values.yaml for Dagster's user-code deployment chart on k8s.

        This function allows for customization of the deployments array by providing a `modify_func` which
        will process the current list of deployments and should return the modified list of deployments.
        This operation is treated as a transaction.

        Args:
            modify_func (Callable[[List[dict]], List[dict]]): A function that takes the current list of
                deployments as input and returns the modified list of deployments.
            config (UserCodeDeploymentsConfig): Config object
        Examples:
            To keep only the first deployment, you can pass the following `modify_func`

            >>> modify_user_deployments(lambda deployment_list: deployment_list[0:1])
        """
        from copy import deepcopy

        configmap = self._read_namespaced_config_map(
            self.config.dagster_chart_config.deployments_configmap_name,
        )
        last_applied_configuration = (
            configmap["metadata"]
            .get("annotations", {})
            .get("kubectl.kubernetes.io/last-applied-configuration", None)
        )
        current_deployments: list = yaml.safe_load(configmap["data"]["yaml"])["deployments"]

        current_deployments = modify_func(current_deployments)

        depl_list_str = (
            "\n".join([d["name"] for d in current_deployments])
            if len(current_deployments)
            else "No deployments"
        )
        logging.debug(f"List of currently configured deployments:\n{depl_list_str}\n\n")
        new_configmap_data = deepcopy(BASE_CONFIGMAP_DATA)
        new_configmap_data["deployments"] = current_deployments
        new_configmap_data["imagePullSecrets"] = [
            item.model_dump() for item in self.config.kubernetes_config.image_pull_secrets
        ]
        new_configmap_data["serviceAccount"]["annotations"] = (
            self.config.kubernetes_config.service_account_annotations
        )

        new_configmap = deepcopy(BASE_CONFIGMAP)
        new_configmap["data"]["yaml"] = yaml.dump(new_configmap_data)

        new_configmap["metadata"] = {
            "name": self.config.dagster_chart_config.deployments_configmap_name,
            "namespace": self.config.kubernetes_config.namespace,
            "annotations": {
                "kubectl.kubernetes.io/last-applied-configuration": last_applied_configuration,
            },
        }
        configmap.patch(new_configmap)

    def get_deployment_name(  # noqa: D102
        self,
        deployment_name_suffix: str | None = None,
        use_project_name: bool = True,
        project_name_override: str = "",
        branch: str | None = None,
    ) -> DagsterDeployment:
        """Creates a deployment name based on the name of the pyproject.toml and name of git branch"""
        logger.debug("Determining deployment name...")

        if project_name_override != "":
            project_name = project_name_override
        elif use_project_name:
            project_name = self._get_project_name()
        else:
            project_name = None
        if self.config.cicd and branch is None:
            branch = self.config.environment
        else:
            if branch is None:
                branch = subprocess.check_output(
                    ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                ).decode()
            if deployment_name_suffix:
                branch += deployment_name_suffix
            branch = re.sub(r"[^a-zA-Z0-9]+", "-", branch).strip("-")  # Strips double --

        name = f"{project_name}--{branch}" if project_name is not None else branch

        return DagsterDeployment(
            full_name=name,
            branch_name=branch,
        )

    def _ensure_dagster_version_match(self) -> None:
        """Raises an exception if the cluster version of dagster is different than the local version"""
        logger.debug("Going to read the cluster dagster version...")
        local_dagster_version = Version(self.config.dagster_version)

        ## GETS cluster version from dagster daemon pod
        daemon_pod = Pod.get(
            label_selector="deployment=daemon",
            namespace=self.config.kubernetes_config.namespace,
            api=self.api,
        )

        ex = daemon_pod.exec(command=["dagster", "--version"])
        output = ex.stdout.decode("ascii")  # type: ignore
        cluster_dagster_version = re.findall("version (.*)", output)

        if len(cluster_dagster_version) != 1:
            raise Exception(
                f"Failed parsing the cluster dagster version, exec response from container `{output}`",
            )
        else:
            cluster_dagster_version = Version(cluster_dagster_version[0])

        logger.debug(
            "Cluster dagster version detected to be '%s'",
            cluster_dagster_version,
        )
        if not cluster_dagster_version == local_dagster_version:
            raise Exception(
                f"Dagster version mismatch. Local: {local_dagster_version}, Cluster: {cluster_dagster_version}. Try pulling the latest changes from the develop branch and then rebuilding the local python environment.",
            )

    def check_if_code_pod_exists(self, label: str) -> bool:
        """Checks if the code location pod of specific label is available"""
        running_pods = list(
            self.api.get(
                Pod,
                label_selector=f"deployment={label}",
                namespace=self.config.kubernetes_config.namespace,
            ),
        )
        return len(running_pods) > 0

    @staticmethod
    def _is_conflict_error(exc: kr8s.ServerError) -> bool:
        """Return True if a Kubernetes ServerError represents an HTTP 409 Conflict."""
        if exc.response is not None and exc.response.status_code == 409:
            return True
        return isinstance(exc.status, dict) and exc.status.get("code") == 409

    @staticmethod
    def _is_lock_stale(data: dict[str, str], ttl_seconds: int, now: datetime) -> bool:
        """Return True if a lock's acquired_at timestamp is older than ttl_seconds."""
        if ttl_seconds <= 0:
            return False
        acquired_at_raw = data.get("acquired_at")
        if not acquired_at_raw:
            return False
        try:
            acquired_at = datetime.fromisoformat(acquired_at_raw)
        except ValueError:
            return False
        if acquired_at.tzinfo is None:
            acquired_at = acquired_at.replace(tzinfo=UTC)
        return (now - acquired_at).total_seconds() >= ttl_seconds

    def acquire_semaphore(
        self,
        reset_lock: bool = False,
        name: str | None = None,
        lock_ttl_seconds: int | None = None,
    ) -> bool:
        """Acquires a semaphore by creating or atomically patching a configmap."""
        if reset_lock:
            try:
                semaphore = ConfigMap.get(
                    self.config.dagster_chart_config.deployment_semaphore_name,
                    namespace=self.config.kubernetes_config.namespace,
                    api=self.api,
                )
                semaphore.delete()
            except kr8s.NotFoundError:
                pass

        ttl_seconds = (
            self.config.dagster_chart_config.deployment_semaphore_ttl_seconds
            if lock_ttl_seconds is None
            else lock_ttl_seconds
        )
        now = datetime.now(UTC)
        lock_id = uuid.uuid4().hex
        lock_data: dict[str, str] = {
            "locked": "true",
            "locker": name or "",
            "lock_id": lock_id,
            "acquired_at": now.isoformat(),
        }

        try:
            semaphore = ConfigMap.get(
                self.config.dagster_chart_config.deployment_semaphore_name,
                namespace=self.config.kubernetes_config.namespace,
                api=self.api,
            )
            if semaphore.data.get("locked") == "true":
                if not self._is_lock_stale(semaphore.data, ttl_seconds, now):
                    return False
                logger.warning(
                    "Deployment lock held by '%s' since %s is stale (>=%ss); reclaiming lock.",
                    semaphore.data.get("locker", "Unknown Locking Deployment"),
                    semaphore.data.get("acquired_at"),
                    ttl_seconds,
                )
            patch_body: dict = {"data": lock_data}
            resource_version = semaphore.metadata.get("resourceVersion")
            if resource_version is not None:
                patch_body["metadata"] = {"resourceVersion": resource_version}
            try:
                semaphore.patch(patch_body)
                self._lock_id = lock_id
                return True
            except kr8s.NotFoundError:
                return False
            except kr8s.ServerError as exc:
                if self._is_conflict_error(exc):
                    return False
                raise
        except kr8s.NotFoundError:
            # Create semaphore if it does not exist
            try:
                ConfigMap(
                    {
                        "metadata": {
                            "name": self.config.dagster_chart_config.deployment_semaphore_name,
                            "namespace": self.config.kubernetes_config.namespace,
                        },
                        "data": lock_data,
                    },
                    api=self.api,
                ).create()
                self._lock_id = lock_id
                return True
            except kr8s.ServerError as exc:
                if self._is_conflict_error(exc):
                    return False
                raise

    def acquire_semaphore_locker(self) -> str:
        """Acquire which deployment locked a semaphore"""
        try:
            semaphore = ConfigMap.get(
                self.config.dagster_chart_config.deployment_semaphore_name,
                namespace=self.config.kubernetes_config.namespace,
                api=self.api,
            )
        except kr8s.NotFoundError:
            return "Unknown Locking Deployment"
        locker = semaphore.data.get("locker")
        if locker:
            return locker
        return "Unknown Locking Deployment"

    def release_semaphore(self) -> None:
        """Releases the semaphore lock if still owned by this handler."""
        expected_lock_id = self._lock_id
        if expected_lock_id is None:
            logger.debug("No deployment lock owned by this handler; skipping release.")
            return
        try:
            semaphore = ConfigMap.get(
                self.config.dagster_chart_config.deployment_semaphore_name,
                namespace=self.config.kubernetes_config.namespace,
                api=self.api,
            )
            if semaphore.data.get("locked") != "true":
                logger.debug("Semaphore is already unlocked; skipping release.")
                return
            current_lock_id = semaphore.data.get("lock_id")
            if current_lock_id != expected_lock_id:
                logger.warning(
                    "Deployment lock is now held by '%s' (lock_id=%s); skipping release.",
                    semaphore.data.get("locker", "Unknown Locking Deployment"),
                    current_lock_id or "<none>",
                )
                return
            patch_body: dict = {
                "data": {"locked": "false", "locker": "", "lock_id": "", "acquired_at": ""},
            }
            resource_version = semaphore.metadata.get("resourceVersion")
            if resource_version is not None:
                patch_body["metadata"] = {"resourceVersion": resource_version}
            try:
                semaphore.patch(patch_body)
                logger.debug("patched semaphore to locked: false")
            except kr8s.ServerError as exc:
                if self._is_conflict_error(exc):
                    logger.warning(
                        "Deployment lock changed concurrently during release; skipping.",
                    )
                    return
                raise
        except kr8s.NotFoundError:
            logger.debug("Semaphore configmap not found during release; nothing to unlock.")
        except Exception as e:
            logger.error("Failed to release deployment lock: %s", e)
        finally:
            self._lock_id = None

    @contextmanager
    def deployment_lock(
        self,
        name: str | None = None,
        *,
        reset_lock: bool = False,
        lock_timeout: int = 600,
        poll_interval: int = 10,
    ) -> Iterator[None]:
        """Acquire the cluster deployment lock with bounded wait, and release on exit."""
        if lock_timeout < 0:
            raise ValueError("lock_timeout must be non-negative")
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        deadline = time.monotonic() + lock_timeout
        count = 0
        while not self.acquire_semaphore(reset_lock=reset_lock and count == 0, name=name):
            locker = self.acquire_semaphore_locker()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out after {lock_timeout}s waiting for deployment lock "
                    f"(held by '{locker}'). You can force a reset with '--reset-lock'.",
                )
            sleep_for = min(poll_interval, remaining)
            logger.error(
                "Attempt %s: %s is in progress. Trying again in %.1f seconds. "
                "You can force a reset of the deployment lock by using '--reset-lock'",
                count,
                locker,
                sleep_for,
            )
            count += 1
            time.sleep(sleep_for)

        try:
            yield
        finally:
            self.release_semaphore()

    def _get_project_name(self) -> str | None:
        import tomli

        try:
            with open("pyproject.toml", "rb") as fp:
                data = tomli.load(fp)
                return re.sub("[^a-zA-Z0-9-]", "-", data["project"]["name"]).strip("-")
        except FileNotFoundError:
            logger.warning("""
            pyproject.toml not found, no project name will be used.
            Make sure dagster-uc is called in the same directory as the project""")
            return None
