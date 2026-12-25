from __future__ import annotations

import contextlib
import json
import logging
import posixpath
import pprint
import re
import subprocess
import time
from typing import Annotated, cast

import httpx
import kr8s
import typer
from kr8s.objects import (
    Pod,
)

from dagster_uc.config import (
    DagsterUserCodeChartConfiguration,
    DagsterUserCodeConfiguration,
    DockerConfiguration,
    HelmConfiguration,
    HookScript,
    KubernetesConfiguration,
    KubernetesEnvVar,
    load_config,
)
from dagster_uc.log import logger
from dagster_uc.uc_handler import DagsterUserCodeHandler
from dagster_uc.utils import (
    BuildTool,
    build_and_push,
    gen_tag,
    is_command_available,
)

# Regex pattern for hook template variables: {{ variable_name }}
HOOK_TEMPLATE_PATTERN = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")


def render_hook_template(value: str, template_vars: dict[str, str]) -> str:
    """Render a hook template string with the given variables.

    Recognizes {{ variable_name }} pattern and replaces with corresponding value.
    Supports optional whitespace inside the braces.
    Variable names are case-insensitive (normalized to lowercase before lookup).
    Raises ValueError for unknown variables or unresolved placeholders.
    """

    def replace(match: re.Match[str]) -> str:
        original_name = match.group(1)
        name = original_name.lower()

        if name not in template_vars:
            available = ", ".join(sorted(template_vars))
            raise ValueError(
                f"Unknown hook template variable {original_name!r}. "
                f"Available variables: {available}",
            )

        return template_vars[name]

    rendered = HOOK_TEMPLATE_PATTERN.sub(replace, value)

    # Defensive validation: unresolved dagster-uc hook placeholders
    # must never reach the subprocess.
    if HOOK_TEMPLATE_PATTERN.search(rendered):
        raise ValueError(
            f"Unresolved hook template variable in: {rendered!r}",
        )

    return rendered


app = typer.Typer(invoke_without_command=True)
deployment_app = typer.Typer(
    name="deployment",
    help="Contains various subcommands for managing user code deployments",
    no_args_is_help=True,
)
app.add_typer(deployment_app)
deployment_delete_app = typer.Typer(
    name="delete",
    help="Delete one or more user code deployments",
)
deployment_app.add_typer(deployment_delete_app)
deployment_check_app = typer.Typer(
    name="check",
    help="Check status of the user code deployment",
)
deployment_app.add_typer(deployment_check_app)

handler: DagsterUserCodeHandler
config: DagsterUserCodeConfiguration


@app.command("show-config", help="Outputs the configuration that is currently in use")
def show_config():
    """Pretty print the config object"""
    pprint.pprint(config, indent=4)


@app.command(
    name="init-config",
    help="Create a config for dagster deployment",
    no_args_is_help=True,
)
def init_config(
    file: Annotated[
        str,
        typer.Option(
            "--file",
            "-f",
            help="File and path where to save the config example.",
        ),
    ],
):
    """Initiates a config template"""

    def optional_prompt(text: str) -> str | None:
        var = typer.prompt(text, default="")
        if var:
            return var
        else:
            return None

    initialized_config = DagsterUserCodeConfiguration.model_construct(
        environment=typer.prompt("""What environment is this config for [dev, acc, prod etc.]"""),
        code_path=typer.prompt("Path of the Definitions python file inside docker image"),
        repository_root=typer.prompt("Path of project scope", default="."),
        dagster_version=typer.prompt(
            "Version of dagster in project (should mirror dagster deployment!)",
        ),
        cicd=typer.confirm(
            "Whether it's executed in CICD. If set to True, then the deployment_name is created from the env",
        ),
        dagster_gui_url=optional_prompt("URL of dagster UI"),
        use_latest_chart_version=typer.confirm(
            "Whether to use latest chart version, if disabled will always use the config dagster version",
        ),
        use_project_name=typer.confirm(
            "Whether to use the pyproject.toml project-name as deployment name prefix.",
        ),
        project_name_override=typer.prompt(
            "Override deployment name prefix if not empty",
            default="",
        ),
        docker_config=DockerConfiguration(
            docker_root=typer.prompt("Path of docker scope", default="."),
            dockerfile=typer.prompt("Path of dockerfile", default="./Dockerfile"),
            image_prefix=typer.prompt("Prefix for container image to use"),
            container_registry=typer.prompt("Container registry address"),
            container_registry_chart_path=optional_prompt(
                "Relative helm chart path of the previously provided container registry",
            ),
            use_az_login=typer.confirm(
                "Whether to use az cli to login to container registry with podman, and helm if oci charts are used.",
            ),
        ),
        helm_config=HelmConfiguration(),
        kubernetes_config=KubernetesConfiguration(
            context=typer.prompt("Kubernetes context of the cluster to use for api calls"),
            namespace=typer.prompt("Namespace of kubernetes deployment"),
            node=typer.prompt("Kubernetes node for user-code pod"),
            requests=json.loads(
                typer.prompt(
                    "Request for the user pod in k8s in json formatted string",
                    default=json.dumps({"cpu": "1", "memory": "1Gi"}),
                ),
            ),
            limits=json.loads(
                typer.prompt(
                    "Limits for the user pod in k8s in json formatted string",
                    default=json.dumps({"cpu": "2", "memory": "2Gi"}),
                ),
            ),
        ),
        dagster_chart_config=DagsterUserCodeChartConfiguration(
            deployments_configmap_name=typer.prompt(
                "Configmap name to use for user_code_deployments",
                default="dagster-user-deployments-values-yaml",
            ),
            workspace_yaml_configmap_name=typer.prompt(
                "Configmap name of the dagster_workspace_yaml",
                default="dagster-workspace-yaml",
            ),
        ),
    )

    with open(file, "w") as fp:
        import yaml

        config_dict = initialized_config.model_dump(by_alias=True)
        complete_dict = {config_dict["environment"]: config_dict}
        yaml.dump(complete_dict, fp, default_flow_style=False, sort_keys=False)
    typer.echo(f"Template configuration file generated as '{file}'.")


@app.callback(invoke_without_command=True, no_args_is_help=True)
def default(
    ctx: typer.Context,
    environment: str = typer.Option("dev", "--environment", "-e", help="The environment"),
    config_file_path: str = typer.Option(
        None,
        "--config-file",
        "-c",
        help="Path to the config file.",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Output DEBUG logging"),
) -> None:
    """This function executes before any other nested cli command is called and loads the configuration object."""
    global logger
    global config
    global handler

    if ctx.invoked_subcommand == "init-config":
        pass
    else:
        logger.setLevel(logging.DEBUG if verbose else logging.INFO)
        config = load_config(environment, config_file_path)

        if verbose:
            config.verbose = True
        logger.debug(
            "Switching kubernetes context to %s...",
            config.environment,
        )
        kr8s_api = kr8s.api(
            context=f"{config.kubernetes_config.context}",
            namespace=config.kubernetes_config.namespace,
        )

        handler = DagsterUserCodeHandler(config, kr8s_api)
        handler.maybe_create_user_deployments_configmap()
        logger.debug(
            "Done: Switched kubernetes context to %s",
            config.environment,
        )


def run_hook_script(
    hook: HookScript,
    template_vars: dict[str, str] | None = None,
) -> bool:
    """Run a single hook script with its arguments.

    Supports hook template variables using {{ variable_name }} syntax.

    Returns True if the script ran successfully, False otherwise.
    """
    if not hook.script:
        logger.debug("No hook script configured, skipping.")
        return True

    template_vars = template_vars or {}

    # Apply hook template substitution to script path and args
    script = render_hook_template(hook.script, template_vars)
    logger.info("Hook args: %s", hook.args)
    args = [render_hook_template(arg, template_vars) for arg in hook.args]

    logger.info(
        "Running hook script: %s with args: %s",
        script,
        args,
    )

    try:
        cmd = ["python3", script] + args
        result = subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True,
        )
        if result.stdout:
            logger.info("Hook script output:\n%s", result.stdout)
        if result.stderr:
            logger.warning("Hook script errors:\n%s", result.stderr)
        logger.info("Hook script completed successfully.")
        return True
    except subprocess.CalledProcessError as e:
        logger.error(
            "Hook script failed with exit code %s",
            e.returncode,
        )
        if e.stdout:
            logger.error("Hook script output:\n%s", e.stdout)
        if e.stderr:
            logger.error("Hook script errors:\n%s", e.stderr)
        return False
    except Exception as e:
        logger.error("Failed to run hook script: %s", e)
        return False


def run_hook_scripts(
    hooks: list[HookScript],
    template_vars: dict[str, str] | None = None,
) -> bool:
    """Run multiple hook scripts in order.

    Supports hook template variables using {{ variable_name }} syntax.

    Returns True if all scripts ran successfully, False if any failed.
    Stops at the first failure.
    """
    if not hooks:
        logger.debug("No hook scripts configured, skipping.")
        return True

    all_success = True
    for hook in hooks:
        if not run_hook_script(hook, template_vars):
            all_success = False
            break

    return all_success


def build_push_container(
    deployment_name: str,
    branch_name: str,
    image_prefix: str | None,
    config: DagsterUserCodeConfiguration,
    use_sudo: bool,
    tag: str,
) -> None:
    """Builds a docker image for a user-code deployment of the current branch and uploads it to the image registry"""
    handler.update_dagster_workspace_yaml()
    build_and_push(
        config.repository_root,
        config.docker_config.container_registry,
        image_name=deployment_name
        if not image_prefix
        else posixpath.join(image_prefix, deployment_name),
        dockerfile=config.docker_config.dockerfile,
        use_sudo=use_sudo,
        tag=tag,
        branch_name=branch_name,
        use_az_login=config.docker_config.use_az_login,
        build_envs=config.docker_config.docker_env_vars,
        build_args=config.docker_config.docker_build_args,
        build_format=config.docker_config.build_format,
    )

    # Build template variables for hook scripts
    image_name = (
        deployment_name if not image_prefix else posixpath.join(image_prefix, deployment_name)
    )
    full_image = f"{config.docker_config.container_registry}/{image_name}:{tag}"

    template_vars = {
        "image_name": image_name,
        "image_tag": tag,
        "full_image": full_image,
        "deployment_name": deployment_name,
        "branch_name": branch_name,
        "registry": config.docker_config.container_registry,
        "environment": config.environment,
    }

    # Run pre-deployment hooks after build and push
    if config.hooks.pre_deployment:
        logger.info("Running pre-deployment hooks...")
        run_hook_scripts(config.hooks.pre_deployment, template_vars)


@deployment_app.command(
    name="list",
    help="List user code deployments that are currently active",
)
def deployment_list():
    """Outputs a list of currently active deployments"""
    typer.echo(
        "\033[1mActive user code deployments\033[0m\n"
        + "\n".join(
            ["* " + d["name"] for d in handler.list_deployments()],
        ),
    )


@deployment_app.command(
    name="revive",
    help="Redeploy an old user code deployment using the latest existing image from the container registry",
)
def deployment_revive(
    name: Annotated[
        str,
        typer.Option("--name", "-n", help="The name of the deployment to revive."),
    ],
    tag: Annotated[str, typer.Option("--tag", "-t", help="The tag of the deployment to revive.")],
    reset_lock: Annotated[
        bool,
        typer.Option(
            "--reset-lock",
            "-r",
            help="Reset the deployment semaphore of any ongoing other deployments.",
        ),
    ] = False,
    lock_timeout: Annotated[
        int,
        typer.Option(
            "--lock-timeout",
            help="Maximum time in seconds to wait for the deployment lock.",
        ),
    ] = 600,
):
    """Revives an old deployment from the container registry."""
    # In case the UI name separator of the deployment is passed
    name = name.replace(":", "--")

    with handler.deployment_lock(
        name=name,
        reset_lock=reset_lock,
        lock_timeout=lock_timeout,
    ):
        if not handler._check_deployment_exists(
            name,
        ):
            handler.add_user_deployment_to_configmap(
                handler.gen_new_deployment_yaml(
                    name,
                    image_prefix=handler.config.docker_config.image_prefix,
                    tag=tag,
                ),
            )
            handler.deploy_to_k8s()
            logger.info("Deployed %s", name)
        else:
            raise Exception(f'Deployment "{name}" already exists')


@deployment_delete_app.callback(invoke_without_command=True)
def deployment_delete(
    delete_all: Annotated[
        bool,
        typer.Option(
            "--all",
            "-a",
            help="If this is provided, all deployments will be deleted including CI/CD provided deployments.",
        ),
    ] = False,
    name: Annotated[
        str | None,
        typer.Option(
            "--name",
            "-n",
            help="The name of the deployment to delete. If none is provided, the deployment corresponding to the currently checked out git branch will be deleted.",
        ),
    ] = None,
    branch: Annotated[
        str | None,
        typer.Option(
            "--branch",
            "-b",
            help="Can be the branch name as-is, this will be converted to a dagster-uc compatible deployment name.",
        ),
    ] = None,
    reset_lock: Annotated[
        bool,
        typer.Option(
            "--reset-lock",
            "-r",
            help="Reset the deployment semaphore of any ongoing other deployments.",
        ),
    ] = False,
    lock_timeout: Annotated[
        int,
        typer.Option(
            "--lock-timeout",
            help="Maximum time in seconds to wait for the deployment lock.",
        ),
    ] = 600,
) -> None:
    """Delete a registered user-code deployment from kubernetes."""
    if delete_all:
        with handler.deployment_lock(
            name="delete-all",
            reset_lock=reset_lock,
            lock_timeout=lock_timeout,
        ):
            handler.remove_all_deployments()
            handler.deploy_to_k8s(reload_dagster=True)
        typer.echo("\033[1mDeleted all deployments\033[0m")
    else:
        if name is not None:
            # In case the UI name separator of the deployment is passed
            name = name.replace(":", "--")
        elif branch is not None:
            name = handler.get_deployment_name(
                use_project_name=config.use_project_name,
                project_name_override=config.project_name_override,
                branch=branch,
            ).full_name
        else:
            name = handler.get_deployment_name(
                use_project_name=config.use_project_name,
                project_name_override=config.project_name_override,
            ).full_name

        with handler.deployment_lock(
            name=name,
            reset_lock=reset_lock,
            lock_timeout=lock_timeout,
        ):
            handler.remove_user_deployment_from_configmap(name)
            handler.deploy_to_k8s(reload_dagster=True)
        typer.echo(f"Deleted deployment \033[1m{name}\033[0m")


@deployment_check_app.callback(invoke_without_command=True)
def check_deployment(
    name: Annotated[
        str,
        typer.Option(
            "--name",
            "-n",
            help="The name of the deployment to check. If not provided, checks deployment corresponding to the current branch.",
        ),
    ] = "",
    timeout: Annotated[
        int,
        typer.Option(
            "--timeout",
            "-t",
            help="The timeout duration in seconds to keep following the logs of user code pod.",
        ),
    ] = 60,
) -> None:
    """Check the status and logs of a user code deployment."""
    if not name:
        name = handler.get_deployment_name(
            use_project_name=config.use_project_name,
            project_name_override=config.project_name_override,
        ).full_name
    else:
        # In case the UI name separator of the deployment is passed
        name = name.replace(":", "--")
    if not handler._check_deployment_exists(name):
        logger.warning(
            "Deployment with name '%s' does not seem to exist in environment '%s'. "
            "Attempting to proceed with status check anyways.",
            name,
            config.environment,
        )
    typer.echo(f"\033[1mStatus for deployment {name}\033[0m")
    pods = [
        cast(Pod, pod)
        for pod in handler.api.get(
            Pod,
            label_selector=f"deployment={name}",
            namespace=config.kubernetes_config.namespace,
        )
    ]
    if not pods:
        logger.error(
            "No pods found for deployment '%s' in namespace '%s'.",
            name,
            config.kubernetes_config.namespace,
        )
        raise typer.Exit(code=1)

    code_server_started = False
    for pod in pods:
        try:
            for line in pod.logs(pretty=True, follow=True, timeout=timeout):  # type: ignore
                typer.echo(line)
                if "started dagster code server" in line.lower():
                    code_server_started = True
                    break
        except (
            TimeoutError,
            kr8s.ServerError,
            kr8s.NotFoundError,
            kr8s.APITimeoutError,
            kr8s.ConnectionClosedError,
            httpx.HTTPError,
        ) as exc:
            logger.warning(
                "Failed while streaming logs for pod '%s': %s",
                getattr(pod, "name", "<unknown>"),
                exc,
            )
        if code_server_started:
            break

    if not code_server_started:
        logger.error(
            "Deployment '%s' did not report a started Dagster code server within %ss.",
            name,
            timeout,
        )
        raise typer.Exit(code=1)


def _wait_for_code_pods(
    deployment_name: str,
    namespace: str,
    timeout: int,
    poll_interval: int = 2,
) -> list[Pod]:
    """Poll until at least one pod for the deployment appears or the timeout expires."""
    deadline = time.monotonic() + timeout
    while True:
        code_pods = [
            cast(Pod, pod)
            for pod in handler.api.get(
                Pod,
                label_selector=f"deployment={deployment_name}",
                namespace=namespace,
            )
        ]
        if code_pods:
            return code_pods
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Timed out after {timeout}s waiting for pods of deployment '{deployment_name}' "
                f"in namespace '{namespace}'.",
            )
        time.sleep(min(poll_interval, remaining))


@deployment_app.command(
    name="deploy",
    help="Deploys the currently checked out git branch as a user code deployment",
)
def deployment_deploy(
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-f",
            help="If this is provided, a full redeploy will always be done, rather than just rebooting user code pods if they already exist in order to trigger a new image pull",
        ),
    ] = False,
    skip_build: bool = typer.Option(
        False,
        "--skip-build",
        "-b",
        help="Image build and push will be skipped",
    ),
    deployment_name_suffix: str = typer.Option(
        "",
        "--deployment-name-suffix",
        "-s",
        help="Suffix to append to the default deployment name (which is based on the git branch name) - useful for doing parallel deployments from the same branch.",
    ),
    deployment_name: str = typer.Option(
        "",
        "--deployment-name",
        "-n",
        help="Overrides the name of the deployment, including any --deployment-name-suffix value",
    ),
    reset_lock: bool = typer.Option(
        False,
        "--reset-lock",
        "-r",
        help="Reset the deployment semaphore of any ongoing other deployments.",
    ),
    use_sudo: Annotated[
        bool,
        typer.Option(
            "--use-sudo",
            "-u",
            help="If this is provided, buildah or docker will be called with sudo",
        ),
    ] = False,
    ignore_check: Annotated[
        bool,
        typer.Option(
            "--ignore-check",
            help="If this is provided, ignore the check for if podman is installed. This is used for some CI/CD environments that require podman to always be in sudo mode",
        ),
    ] = False,
    extra_env_args: Annotated[
        list[str] | None,
        typer.Option(
            "--extra-env",
            help="If this is provided in the format 'key=value', this supplies extra key-value pairs to user_code_deployment_env, if an option is provided that is not in this format, an error is raised",
        ),
    ] = None,
    extra_build_args: Annotated[
        list[str] | None,
        typer.Option(
            "--extra-build",
            help="If this is provided in the format 'key=value', this supplies extra key-value pairs to docker_build_args, if an option is provided that is not in this format, an error is raised",
        ),
    ] = None,
    lock_timeout: Annotated[
        int,
        typer.Option(
            "--lock-timeout",
            help="Maximum time in seconds to wait for the deployment lock.",
        ),
    ] = 600,
    delete_all_others: Annotated[
        bool,
        typer.Option(
            "--delete-all-others",
            help="Remove all other user code deployments from the cluster, leaving only this deployment.",
        ),
    ] = False,
):
    """Handles deployment to kubernetes cluster."""
    handler._ensure_dagster_version_match()
    if extra_env_args is not None:
        for eea in extra_env_args:
            pattern = r"^(\w+)=(\S+)$"  # captures in key=value format

            match = re.match(pattern, eea)
            if match:
                key, value = match.groups()  # Extract the groups
                config.kubernetes_config.user_code_deployment_env.append(
                    KubernetesEnvVar(name=key, value=value),
                )
            else:
                raise ValueError(f"{eea} is not in key=value format")
    if extra_build_args is not None:
        for ba in extra_build_args:
            pattern = r"^(\w+)=(\S+)$"  # captures in key=value format
            match = re.match(pattern, ba)
            if match:
                key, value = match.groups()  # Extract the groups
                config.docker_config.docker_build_args.append(
                    ba,
                )
            else:
                raise ValueError(f"{ba} is not in key=value format")
    if deployment_name:
        (deployment_name, branch_name) = (deployment_name, deployment_name)
    else:
        dagster_deployment = handler.get_deployment_name(
            deployment_name_suffix,
            use_project_name=config.use_project_name,
            project_name_override=config.project_name_override,
        )
        (deployment_name, branch_name) = (
            dagster_deployment.full_name,
            dagster_deployment.branch_name,
        )
    with handler.deployment_lock(
        name=deployment_name,
        reset_lock=reset_lock,
        lock_timeout=lock_timeout,
    ):
        logger.debug("Determining build tool...")
        if not ignore_check and not is_command_available(BuildTool.podman.value):
            raise Exception("Podman installation is required to run dagster-uc.")

        logger.debug("Using 'podman' to build image.")

        logger.debug("Determining tag...")
        new_tag = gen_tag(
            deployment_name
            if not config.docker_config.image_prefix
            else posixpath.join(config.docker_config.image_prefix, deployment_name),
            config.docker_config.container_registry,
            config.dagster_version,
            config.docker_config.use_az_login,
            use_sudo=use_sudo,
        )

        typer.echo(f"Deploying deployment \033[1m'{deployment_name}:{new_tag}'\033[0m")

        full_redeploy_done = False
        if not skip_build:
            build_push_container(
                deployment_name,
                branch_name=branch_name,
                image_prefix=handler.config.docker_config.image_prefix,
                config=config,
                use_sudo=use_sudo,
                tag=new_tag,
            )

        if delete_all_others:
            logger.info(
                "Replacing all deployments in '%s' with '%s' (--delete-all-others).",
                config.environment,
                deployment_name,
            )
            handler.replace_all_user_deployments_in_configmap(
                handler.gen_new_deployment_yaml(
                    deployment_name,
                    image_prefix=handler.config.docker_config.image_prefix,
                    tag=new_tag,
                ),
            )
            handler.deploy_to_k8s(reload_dagster=True)
            full_redeploy_done = True
        elif not handler._check_deployment_exists(deployment_name):
            logger.info(
                "Deployment with name '%s' does not exist yet in '%s'. Adding deployment to configmap",
                deployment_name,
                config.environment,
            )
            handler.add_user_deployment_to_configmap(
                handler.gen_new_deployment_yaml(
                    deployment_name,
                    image_prefix=handler.config.docker_config.image_prefix,
                    tag=new_tag,
                ),
            )
            handler.deploy_to_k8s()
            full_redeploy_done = True
        else:
            logger.info(
                "Deployment with name '%s' exists in '%s'. Updating deployment in configmap",
                deployment_name,
                config.environment,
            )
            handler.upsert_user_deployment_in_configmap(
                handler.gen_new_deployment_yaml(
                    deployment_name,
                    image_prefix=handler.config.docker_config.image_prefix,
                    tag=new_tag,
                ),
            )
            if config.cicd or force:
                handler.deploy_to_k8s()
                full_redeploy_done = True
            elif not handler.check_if_code_pod_exists(label=deployment_name):
                logger.info(
                    "Code deployment present in configmap but pod not found, triggering full deploy...",
                )
                handler.deploy_to_k8s()  # Something went wrong - redeploy yamls and reload webserver
                full_redeploy_done = True
            else:
                logger.info(
                    "Code deployment present in configmap and pod found...",
                )
                handler.deploy_to_k8s(reload_dagster=False)
    if config.dagster_gui_url:
        typer.echo(
            f"Your assets: {config.dagster_gui_url.rstrip('/')}/locations/{deployment_name.replace('--', ':')}/assets\033[0m",
        )
    time.sleep(5)
    timeout = 40 if not full_redeploy_done else 240

    code_pods = _wait_for_code_pods(
        deployment_name=deployment_name,
        namespace=config.kubernetes_config.namespace,
        timeout=timeout,
    )

    ready_pods = 0
    failed_pods = 0
    for code_pod in code_pods:
        metadata = getattr(code_pod, "metadata", None)
        if isinstance(metadata, dict) and metadata.get("deletionTimestamp"):
            logger.debug(
                "Skipping terminating pod '%s' during readiness wait.",
                getattr(code_pod, "name", "<unknown>"),
            )
            continue
        try:
            code_pod.wait("condition=Ready", timeout=timeout)  # type: ignore
            ready_pods += 1
        except kr8s.NotFoundError as exc:
            logger.info(
                "Pod '%s' for deployment '%s' disappeared during rollout: %s",
                getattr(code_pod, "name", "<unknown>"),
                deployment_name,
                exc,
            )
        except (
            TimeoutError,
            kr8s.ServerError,
            kr8s.APITimeoutError,
            kr8s.ConnectionClosedError,
            httpx.HTTPError,
        ) as exc:
            failed_pods += 1
            logger.error(
                "Pod '%s' for deployment '%s' did not become Ready within %ss: %s",
                getattr(code_pod, "name", "<unknown>"),
                deployment_name,
                timeout,
                exc,
            )

    if ready_pods == 0 or failed_pods > 0:
        with contextlib.suppress(typer.Exit):
            check_deployment(deployment_name, timeout=10)
        logger.error(
            "Rollout failed for deployment '%s': %s pod(s) ready, %s pod(s) failed within %ss.",
            deployment_name,
            ready_pods,
            failed_pods,
            timeout,
        )
        raise typer.Exit(code=1)

    check_deployment(deployment_name)


if __name__ == "__main__":
    app()
