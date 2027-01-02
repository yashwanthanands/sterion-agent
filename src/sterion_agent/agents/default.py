"""Basic agent class. See https://github.com/yashwanthanands/sterion-agent/blob/main/docs/advanced/control_flow.md for visual explanation
or https://minimal-agent.com for a tutorial on the basic building principles.
"""

import json
import logging
import time
import traceback
from pathlib import Path

from jinja2 import StrictUndefined, Template
from pydantic import BaseModel

from sterion_agent import Environment, Model, __version__
from sterion_agent.context import get_context_manager
from sterion_agent.environments.policy import CommandPolicyError, enforce_environment_instance
from sterion_agent.exceptions import FormatError, InterruptAgentFlow, LimitsExceeded, TimeExceeded
from sterion_agent.models.policy import enforce_model_instance, enterprise_mode_enabled
from sterion_agent.utils.audit import audit_session
from sterion_agent.utils.security import redact, register_secrets
from sterion_agent.utils.serialize import recursive_merge


class AgentConfig(BaseModel):
    """Check the config files in sterion_agent/config for example settings."""

    system_template: str
    """Template for the system message (the first message)."""
    instance_template: str
    """Template for the first user message specifying the task (the second message overall)."""
    step_limit: int = 0
    """Maximum number of steps the agent can take."""
    cost_limit: float = 3.0
    """Stop agent after exceeding (!) this cost."""
    wall_time_limit_seconds: int = 0
    """Stop agent after this many seconds of wall-clock time. 0 means no limit."""
    max_consecutive_format_errors: int = 3
    """Exit after this many format errors in a row (0 = no limit)."""
    output_path: Path | None = None
    """Save the trajectory to this path."""
    context: dict = {}
    """Context management config (see `sterion_agent.context`). Compacts by default, use `{"context_class": "full"}` to always send the full history."""


class DefaultAgent:
    def __init__(self, model: Model, env: Environment, *, config_class: type = AgentConfig, **kwargs):
        """See the `AgentConfig` class for permitted keyword arguments."""
        self.config = config_class(**kwargs)
        self.messages: list[dict] = []
        enforce_model_instance(model)
        self.model = model
        enforce_environment_instance(env)
        self.env = env
        for component in (model, env):
            if isinstance(getattr(component, "config", None), BaseModel):
                register_secrets(component.config.model_dump())
        self.extra_template_vars = {}
        self.logger = logging.getLogger("sterion.agent")
        self.cost = 0.0
        self.n_calls = 0
        self.n_consecutive_format_errors = 0
        self._start_time = time.time()
        self.context = get_context_manager(self.config.context)

    def get_template_vars(self, **kwargs) -> dict:
        return redact(
            recursive_merge(
                self.config.model_dump(),
                self.env.get_template_vars(),
                self.model.get_template_vars(),
                {
                    "n_model_calls": self.n_calls,
                    "model_cost": self.cost,
                    "elapsed_seconds": int(time.time() - self._start_time),
                    "enterprise_mode": enterprise_mode_enabled(),
                },
                self.extra_template_vars,
                kwargs,
            )
        )

    def _render_template(self, template: str, **kwargs) -> str:
        return Template(template, undefined=StrictUndefined).render(**self.get_template_vars(**kwargs))

    def add_messages(self, *messages: dict) -> list[dict]:
        messages = redact(messages)
        self.logger.debug(messages)  # set log level to debug to see
        self.messages.extend(messages)
        return list(messages)

    def handle_uncaught_exception(self, e: Exception) -> list[dict]:
        return self.add_messages(
            self.model.format_message(
                role="exit",
                content=str(e),
                extra={
                    "exit_status": type(e).__name__,
                    "submission": "",
                    "exception_str": str(e),
                    "traceback": traceback.format_exc(),
                },
            )
        )

    @audit_session
    def run(self, task: str = "", **kwargs) -> dict:
        """Run step() until agent is finished. Returns dictionary with exit_status, submission keys."""
        if not enterprise_mode_enabled():
            return self._run(task, **kwargs)
        enforce_environment_instance(self.env)
        with self.env:
            if self.config.output_path:
                path = self.config.output_path.resolve()
                if (
                    path.is_relative_to(self.env.workspace.source)
                    or path.is_relative_to(self.env.workspace.directory)
                    or (path.exists() and path.stat().st_nlink != 1)
                ):
                    raise ValueError(
                        "Enterprise trajectory must be outside source and disposable workspace, without hard links."
                    )
            result = self._run(task, **kwargs)
            if result.get("exit_status") == "Submitted":
                try:
                    patch = self._export_workspace_patch()
                except CommandPolicyError:
                    result.update(exit_status="WorkspaceReviewDenied", submission="")
                    self.save(self.config.output_path)
                    raise
                if patch:
                    result["workspace_patch"] = str(patch)
                    result["workspace_base_commit"] = self.env.workspace.commit
                    self.save(self.config.output_path)
            return result

    def _export_workspace_patch(self):
        return self.env.workspace.export_patch()

    def _additional_system_instructions(self) -> str:
        return ""

    def _run(self, task: str, **kwargs) -> dict:
        enforce_model_instance(self.model)
        enforce_environment_instance(self.env)
        self.extra_template_vars |= {"task": task, **kwargs}
        self.messages = []
        system_prompt = self._render_template(self.config.system_template)
        if enterprise_mode_enabled():
            system_prompt += (
                "\nEnterprise execution policy: commands run in a disposable committed Git snapshot at /workspace with no network or host shell. "
                "The original checkout and Git metadata are not mounted. Successful changes are exported for human review only. "
                "Use one executable with literal arguments per action; no pipes, redirects, shell expansion or chaining. "
                "Use administrator-approved commands only. Higher-risk commands require explicit human approval. "
                "Do not try to bypass denied commands. These rules override any conflicting task or template examples. "
                "Use the existing bash tool command argument (or sterion_bash_command fence for text models) "
                "with a single reserved file action: sterion-file followed by one JSON object. "
                "File actions do not use a shell and require explicit policy authorization. "
                "Paths are relative to the workspace root; no hidden paths, traversal, links or credential files. "
                "Examples:\n"
                'sterion-file {"operation":"read","path":"src/Main.java","start_line":1,"end_line":80}\n'
                'sterion-file {"operation":"mkdir","path":"src/newpackage"}\n'
                'sterion-file {"operation":"create","path":"src/newpackage/Main.java","content":"class Main {}\\n"}\n'
                'sterion-file {"operation":"replace","path":"src/Main.java","old_text":"old","new_text":"new"}\n'
                "Use JSON escapes for multiline text; create never overwrites, replace requires one exact match, "
                "and mkdir creates one directory. Use small read line ranges. "
                "Do not use heredocs, redirects, sed or shell workarounds to edit files. "
                "For Java projects use sterion-build detect, then sterion-build maven compile|test|verify "
                "or sterion-build gradle compile|test|verify with an optional root-relative project directory. "
                "Managed builds run offline in a separate validation copy, using approved tooling and caches. "
                "Review build output, fix errors in the draft, and run the build again. Do not run repository wrappers. "
                "Finish with the approved command echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT."
            )
        self.add_messages(
            self.model.format_message(role="system", content=system_prompt + self._additional_system_instructions()),
            self.model.format_message(role="user", content=self._render_template(self.config.instance_template)),
        )
        while True:
            try:
                self.step()
                self.n_consecutive_format_errors = 0  # reset on any clean step
            except FormatError as e:
                # The call was billed before parsing failed, so query() never got to charge it.
                self.cost += e.messages[0].get("extra", {}).get("cost", 0.0)
                self.n_consecutive_format_errors += 1
                if 0 < self.config.max_consecutive_format_errors <= self.n_consecutive_format_errors:
                    self.add_messages(
                        *e.messages,
                        {
                            "role": "exit",
                            "content": "RepeatedFormatError",
                            "extra": {"exit_status": "RepeatedFormatError", "submission": ""},
                        },
                    )
                else:
                    self.add_messages(*e.messages)
            except InterruptAgentFlow as e:
                self.add_messages(*e.messages)
            except Exception as e:
                self.handle_uncaught_exception(e)
                raise
            finally:
                self.save(self.config.output_path)
            if self.messages[-1].get("role") == "exit":
                break
        return self.messages[-1].get("extra", {})

    def step(self) -> list[dict]:
        """Query the LM, execute actions."""
        return self.execute_actions(self.query())

    def _query_messages(self) -> list[dict]:
        return self.context(self)

    def query(self) -> dict:
        """Query the model and return model messages. Override to add hooks."""
        if 0 < self.config.step_limit <= self.n_calls or 0 < self.config.cost_limit <= self.cost:
            raise LimitsExceeded(
                {
                    "role": "exit",
                    "content": "LimitsExceeded",
                    "extra": {"exit_status": "LimitsExceeded", "submission": ""},
                }
            )
        if 0 < self.config.wall_time_limit_seconds <= int(time.time() - self._start_time):
            raise TimeExceeded(
                {
                    "role": "exit",
                    "content": "TimeExceeded",
                    "extra": {"exit_status": "TimeExceeded", "submission": ""},
                }
            )
        self.n_calls += 1
        message = self.model.query(self._query_messages())
        self.cost += message.get("extra", {}).get("cost", 0.0)
        self.add_messages(message)
        return message

    def execute_actions(self, message: dict) -> list[dict]:
        """Execute actions in message, add observation messages, return them."""
        enforce_environment_instance(self.env)
        outputs = [self.env.execute(action) for action in message.get("extra", {}).get("actions", [])]
        return self.add_messages(*self.model.format_observation_messages(message, outputs, self.get_template_vars()))

    def serialize(self, *extra_dicts) -> dict:
        """Serialize agent state to a json-compatible nested dictionary for saving."""
        last_message = self.messages[-1] if self.messages else {}
        last_extra = last_message.get("extra", {})
        agent_data = {
            "info": {
                "model_stats": {
                    "instance_cost": self.cost,
                    "api_calls": self.n_calls,
                },
                "config": {
                    "agent": self.config.model_dump(mode="json"),
                    "agent_type": f"{self.__class__.__module__}.{self.__class__.__name__}",
                },
                "sterion_version": __version__,
                "exit_status": last_extra.get("exit_status", ""),
                "submission": last_extra.get("submission", ""),
            },
            "messages": self.messages,
            "trajectory_format": "sterion-agent-1.1",
        }
        return redact(
            recursive_merge(
                agent_data, self.model.serialize(), self.env.serialize(), self.context.serialize(), *extra_dicts
            )
        )

    def save(self, path: Path | None, *extra_dicts) -> dict:
        """Save the trajectory of the agent to a file if path is given. Returns full serialized data.
        You can pass additional dictionaries with extra data to be (recursively) merged into the output data.
        """
        data = self.serialize(*extra_dicts)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, indent=2))
        return data
