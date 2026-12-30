#!/usr/bin/env python3

"""Utility to manage the global config file.

You can also directly edit the `.env` file in the config directory.

It is located at [bold green]{global_config_file}[/bold green].
"""

import os
import subprocess
from pathlib import Path

from dotenv import load_dotenv, set_key, unset_key
from platformdirs import user_config_dir
from rich.console import Console
from rich.rule import Rule
from typer import Argument, Typer

from sterion_agent import __version__, global_config_file
from sterion_agent.utils.security import is_sensitive_name, register_secrets


def _reload_config():
    load_dotenv(dotenv_path=global_config_file, override=True)


app = Typer(
    help=__doc__.format(global_config_file=global_config_file),  # type: ignore
    no_args_is_help=True,
    rich_markup_mode="rich",
    add_completion=False,
)
console = Console(highlight=False)
_legacy_config_warned = False


def print_startup_banner():
    if not os.getenv("STERION_SILENT_STARTUP"):
        console.print(
            f"[bold red]S T E R I O N[/bold red]  [bold]{__version__}[/bold]\n"
            f"Enterprise AI Coding Agent\n"
            f"Loading configuration from [bold green]'{global_config_file}'[/bold green]"
        )


def print_model_limits():
    if os.getenv("STERION_SILENT_STARTUP"):
        return
    from sterion_agent.models import GLOBAL_MODEL_STATS

    if GLOBAL_MODEL_STATS.cost_limit > 0 or GLOBAL_MODEL_STATS.call_limit > 0:
        console.print(
            f"Global cost/call limit: ${GLOBAL_MODEL_STATS.cost_limit:.4f} / {GLOBAL_MODEL_STATS.call_limit}"
        )


def warn_legacy_config():
    global _legacy_config_warned
    if _legacy_config_warned:
        return
    if (
        (Path.home() / ".config" / "mini-swe-agent").exists()
        or Path(user_config_dir("mini-swe-agent")).exists()
        or any(key.startswith("MSWEA_") for key in os.environ)
    ):
        Console(stderr=True).print(
            "Warning: Legacy mini-SWE-agent configuration (~/.config/mini-swe-agent, platform-specific "
            "config directory, or MSWEA_* environment variables) is no longer read. See "
            "https://github.com/yashwanthanands/sterion-agent/blob/main/docs/advanced/v2_migration.md",
            style="yellow",
            markup=False,
            soft_wrap=True,
        )
        _legacy_config_warned = True


_SETUP_HELP = """To get started, we need to set up your global config file.

You can edit it manually or use the [bold green]sterion-extra config set[/bold green] or [bold green]sterion-extra config edit[/bold green] commands.

This setup will ask you for your model and an API key.

Here's a few popular models and the required API keys:

[bold green]anthropic/claude-opus-4-6-20260205[/bold green] ([bold green]ANTHROPIC_API_KEY[/bold green])
[bold green]openai/gpt-5.4[/bold green] or [bold green]openai/gpt-5.4-mini[/bold green] ([bold green]OPENAI_API_KEY[/bold green])
[bold green]gemini/gemini-3-pro-preview[/bold green] ([bold green]GEMINI_API_KEY[/bold green])

[bold]Note: Please always include the provider (e.g., "openai/") in the model name.[/bold]

[bold yellow]You can leave any setting blank to skip it.[/bold yellow]

More information at https://github.com/yashwanthanands/sterion-agent/blob/main/docs/quickstart.md
To find the best model, check the leaderboard at https://swebench.com/
"""


def prompt(*args, **kwargs):
    # Defer import to avoid slow import module
    from prompt_toolkit.shortcuts.prompt import prompt as _prompt

    return _prompt(*args, **kwargs)


def configure_if_first_time():
    warn_legacy_config()
    if not os.getenv("STERION_CONFIGURED"):
        console.print(Rule())
        setup()
        console.print(Rule())


@app.command()
def setup():
    """Setup the global config file."""
    console.print(_SETUP_HELP.format(global_config_file=global_config_file))
    default_model = prompt(
        "Enter your default model (e.g., anthropic/claude-opus-4-6-20260205): ",
        default=os.getenv("STERION_MODEL_NAME", ""),
    ).strip()
    if default_model:
        set_key(global_config_file, "STERION_MODEL_NAME", default_model)
    console.print(
        "[bold yellow]If you already have your API keys set as environment variables, you can ignore the next question.[/bold yellow]"
    )
    key_name = prompt("Enter your API key name (e.g., ANTHROPIC_API_KEY): ").strip()
    key_value = None
    if key_name:
        key_value = prompt("Enter your API key value (leave blank to keep existing settings): ", is_password=True).strip()
        if key_value:
            register_secrets({"api_key": key_value})
            set_key(global_config_file, key_name, key_value)
    if not key_value:
        console.print(
            "[bold red]API key setup not completed.[/bold red] Totally fine if you have your keys as environment variables."
        )
    set_key(global_config_file, "STERION_CONFIGURED", "true")
    _reload_config()
    console.print(
        "\n[bold yellow]Config finished.[/bold yellow] If you want to revisit it, run [bold green]sterion-extra config setup[/bold green]."
    )


@app.command()
def set(
    key: str | None = Argument(None, help="The key to set"),
    value: str | None = Argument(None, help="The value to set"),
):
    """Set a key in the global config file."""
    if key is None:
        key = prompt("Enter the key to set: ")
    if value is None:
        value = prompt(f"Enter the value for {key}: ", **({"is_password": True} if is_sensitive_name(key) else {}))
    register_secrets({key: value})
    set_key(global_config_file, key, value)
    _reload_config()


@app.command()
def unset(key: str | None = Argument(None, help="The key to unset")):
    """Unset a key in the global config file."""
    if key is None:
        key = prompt("Enter the key to unset: ")
    unset_key(global_config_file, key)
    _reload_config()


@app.command()
def edit():
    """Edit the global config file."""
    editor = os.getenv("EDITOR", "nano")
    subprocess.run([editor, global_config_file])
    _reload_config()


if __name__ == "__main__":
    app()
