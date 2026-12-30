#!/usr/bin/env python3

"""This is the central entry point to the sterion-extra script. Use subcommands
to invoke other command line utilities like running on benchmarks, editing config,
inspecting trajectories, etc.
"""

import sys
from importlib import import_module

from rich.console import Console

from sterion_agent.run.utilities.config import print_model_limits, print_startup_banner, warn_legacy_config
from sterion_agent.utils.security import redact

subcommands = [
    ("sterion_agent.run.utilities.config", ["config"], "Manage the global config file"),
    ("sterion_agent.run.utilities.inspector", ["inspect", "i", "inspector"], "Run inspector (browse trajectories)"),
    ("sterion_agent.run.benchmarks.swebench", ["swebench"], "Evaluate on SWE-bench (batch mode)"),
    ("sterion_agent.run.benchmarks.swebench_single", ["swebench-single"], "Evaluate on SWE-bench (single instance)"),
    ("sterion_agent.run.benchmarks.programbench", ["programbench"], "Run on ProgramBench (batch mode)"),
]


def get_docstring() -> str:
    lines = [
        "This is the [yellow]central entry point for all extra commands[/yellow] from sterion-agent.",
        "",
        "Available sub-commands:",
        "",
    ]
    for _, aliases, description in subcommands:
        alias_text = " or ".join(f"[bold green]{alias}[/bold green]" for alias in aliases)
        lines.append(f"  {alias_text}: {description}")
    return "\n".join(lines)


def main():
    print_startup_banner()
    warn_legacy_config()
    args = sys.argv[1:]

    if len(args) == 0 or len(args) == 1 and args[0] in ["-h", "--help"]:
        return Console().print(get_docstring())

    for module_path, aliases, _ in subcommands:
        if args[0] in aliases:
            if module_path.startswith("sterion_agent.run.benchmarks."):
                print_model_limits()
            try:
                return import_module(module_path).app(args[1:], prog_name=f"sterion-extra {aliases[0]}")
            except Exception as exc:
                Console(stderr=True).print(redact(f"{type(exc).__name__}: {exc}"), markup=False)
                raise SystemExit(1) from None

    return Console().print(get_docstring())


if __name__ == "__main__":
    main()
