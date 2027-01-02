"""Text-based workflow adapter that never holds an upstream provider credential."""

import json
import os
import re

import litellm
import requests

from sterion_agent.models.litellm_textbased_model import LitellmTextbasedModel
from sterion_agent.models.policy import ModelPolicyError, enforce_request, gateway_required
from sterion_agent.utils.audit import audit_event, correlation_id
from sterion_agent.utils.security import redact_model_payload


class GatewayModel(LitellmTextbasedModel):
    @property
    def context_window(self) -> int:
        enforce_request(self.config.model_name, self.config.model_kwargs)
        if type(self.config.context_window) is not int or self.config.context_window <= 0:
            raise ModelPolicyError("Gateway model requires an explicitly configured context window.")
        return self.config.context_window

    def _query(self, messages: list[dict], **kwargs):
        if not gateway_required():
            raise ModelPolicyError("Gateway mode is not enabled.")
        options = enforce_request(self.config.model_name, self.config.model_kwargs | kwargs)
        token = os.getenv("STERION_GATEWAY_TOKEN")
        if not token or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
            raise ModelPolicyError("Gateway authentication is not configured.")
        body = redact_model_payload(
            {
                "model": self.config.model_name.partition("/")[2],
                "messages": [{"role": msg.get("role"), "content": msg.get("content")} for msg in messages],
                "token": token,
            }
        )
        body.pop("token")
        correlation = correlation_id()
        audit_event("gateway.requested", correlation=correlation)
        try:
            with requests.Session() as session:
                session.trust_env = False
                with session.post(
                    options["api_base"] + "/v1/chat/completions",
                    json=body,
                    headers={"Authorization": "Bearer " + token},
                    allow_redirects=False,
                    timeout=(10, 120),
                    stream=True,
                ) as response:
                    if response.status_code != 200:
                        raise ModelPolicyError("Gateway denied or could not complete the request.")
                    chunks = bytearray()
                    for chunk in response.iter_content(8192):
                        chunks.extend(chunk)
                        if len(chunks) > 4 * 1024 * 1024:
                            raise ModelPolicyError("Gateway response exceeded the allowed size.")
                    data = json.loads(chunks)
                    result = litellm.ModelResponse(**data)
                    if not result.choices or not isinstance(result.choices[0].message.content, str):
                        raise ModelPolicyError("Gateway returned an invalid text response.")
        except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
            audit_event("gateway.finished", correlation=correlation, outcome="error")
            raise ModelPolicyError("Gateway request failed; no direct provider fallback.") from None
        audit_event("gateway.finished", correlation=correlation, outcome="success")
        return result

    def _calculate_cost(self, response):
        # Local USD statistics are not a conversion of server-side estimated EUR spend.
        return {"cost": 0.0}
