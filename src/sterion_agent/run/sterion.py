#!/usr/bin/env python3

"""Run Sterion in your local environment. This is the default executable `sterion`."""
# Read this first: https://github.com/yashwanthanands/sterion-agent/blob/main/docs/usage/sterion.md  (usage)

import os
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from sterion_agent import global_config_dir
from sterion_agent.agents import get_agent
from sterion_agent.agents.utils.prompt_user import _multiline_prompt
from sterion_agent.config import builtin_config_dir, get_config_from_spec
from sterion_agent.environments import get_environment
from sterion_agent.environments.policy import workspace_root
from sterion_agent.models import get_model
from sterion_agent.models.policy import enterprise_mode_enabled
from sterion_agent.run.utilities.config import (
    configure_if_first_time,
    print_model_limits,
    print_startup_banner,
    warn_legacy_config,
)
from sterion_agent.utils.security import redact, register_secrets
from sterion_agent.utils.serialize import UNSET, recursive_merge

DEFAULT_CONFIG_FILE = Path(os.getenv("STERION_CONFIG_PATH", builtin_config_dir / "sterion.yaml"))
DEFAULT_OUTPUT_FILE = global_config_dir / "last_sterion_run.traj.json"


_HELP_TEXT = """Run Sterion in your local environment.

[not dim]
More information about the usage: [bold green]https://github.com/yashwanthanands/sterion-agent/blob/main/docs/usage/sterion.md[/bold green]
[/not dim]
"""

_CONFIG_SPEC_HELP_TEXT = """Path to config files, filenames, or key-value pairs.

[bold red]IMPORTANT:[/bold red] [red]If you set this option, the default config file will not be used.[/red]
So you need to explicitly set it e.g., with [bold green]-c sterion.yaml <other options>[/bold green]

Multiple configs will be recursively merged.

Examples:

[bold red]-c model.model_kwargs.temperature=0[/bold red] [red]You forgot to add the default config file! See above.[/red]

[bold green]-c sterion.yaml -c model.model_kwargs.temperature=0.5[/bold green]

[bold green]-c swebench.yaml agent.mode=yolo[/bold green]
"""

console = Console(highlight=False)
app = typer.Typer(rich_markup_mode="rich")


# fmt: off
@app.command(help=_HELP_TEXT)
def main(
    model_name: str | None = typer.Option(None, "-m", "--model", help="Model to use",),
    model_class: str | None = typer.Option(None, "--model-class", help="Model class to use (e.g., 'litellm' or 'sterion_agent.models.litellm_model.LitellmModel')", rich_help_panel="Advanced"),
    agent_class: str | None = typer.Option(None, "--agent-class", help="Agent class to use (e.g., 'interactive' or 'sterion_agent.agents.interactive.InteractiveAgent')", rich_help_panel="Advanced"),
    environment_class: str | None = typer.Option(None, "--environment-class", help="Environment class to use (e.g., 'local' or 'sterion_agent.environments.local.LocalEnvironment')", rich_help_panel="Advanced"),
    task: str | None = typer.Option(None, "-t", "--task", help="Task/problem statement", show_default=False),
    yolo: bool = typer.Option(False, "-y", "--yolo", help="Run without confirmation"),
    cost_limit: float | None = typer.Option(None, "-l", "--cost-limit", help="Cost limit. Set to 0 to disable."),
    config_spec: list[str] = typer.Option([str(DEFAULT_CONFIG_FILE)], "-c", "--config", help=_CONFIG_SPEC_HELP_TEXT),
    output: Path | None = typer.Option(DEFAULT_OUTPUT_FILE, "-o", "--output", help="Output trajectory file"),
    exit_immediately: bool = typer.Option(False, "--exit-immediately", help="Exit immediately when the agent wants to finish instead of prompting.", rich_help_panel="Advanced"),
) -> Any:
    # fmt: on
    configure_if_first_time()

    # Build the config from the command line arguments
    configs = [get_config_from_spec(spec) for spec in config_spec]
    for item in configs:
        register_secrets(item)
    console.print(f"Building agent config from {len(config_spec)} specification(s).")
    configs.append({
        "run": {
            "task": task or UNSET,
        },
        "agent": {
            "agent_class": agent_class or UNSET,
            "mode": "yolo" if yolo else UNSET,
            "cost_limit": cost_limit if cost_limit is not None else UNSET,
            "confirm_exit": False if exit_immediately else UNSET,
            "output_path": output or UNSET,
        },
        "model": {
            "model_class": model_class or UNSET,
            "model_name": model_name or UNSET,
        },
        "environment": {
            "environment_class": environment_class or UNSET,
        },
    })
    config = recursive_merge(*configs)

    console.print(redact(f"Model: {config.get('model', {}).get('model_name') or os.getenv('STERION_MODEL_NAME', 'not configured')}"), markup=False)
    console.print(f"Workspace: {workspace_root() if enterprise_mode_enabled() else Path.cwd()}", markup=False)
    console.print(f"Execution mode: {config.get('agent', {}).get('mode', 'confirm')}", markup=False)

    if (run_task := config.get("run", {}).get("task", UNSET)) is UNSET:
        console.print("[bold yellow]What would you like to work on?")
        run_task = _multiline_prompt()
        console.print("[bold green]Got that, thanks![/bold green]")

    model = get_model(config=config.get("model", {}))
    env = get_environment(config.get("environment", {}), default_type="local")
    try:
        agent = get_agent(model, env, config.get("agent", {}), default_type="interactive")
        result = agent.run(run_task)
        if enterprise_mode_enabled() and (patch := result.get("workspace_patch")):
            console.print(f"Review patch (not applied): {patch}", markup=False)
            console.print(f"Base commit: {result['workspace_base_commit']}", markup=False)
    finally:
        if enterprise_mode_enabled():
            env.close()
    if (output_path := config.get("agent", {}).get("output_path")):
        console.print(f"Saved trajectory to [bold green]'{output_path}'[/bold green]")
    return agent


def cli():
    print_startup_banner()
    print_model_limits()
    warn_legacy_config()
    try:
        app()
    except Exception as exc:
        Console(stderr=True).print(redact(f"{type(exc).__name__}: {exc}"), markup=False)
        raise SystemExit(1) from None


if __name__ == "__main__":
    cli()
