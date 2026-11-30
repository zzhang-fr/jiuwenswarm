# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shared keys for runtime callback/context dictionaries."""

from __future__ import annotations


# Agent callback context extra key used to preserve the original request channel
# when downstream model-call inputs no longer carry channel metadata.
JIUWENSWARM_CHANNEL_CONTEXT_KEY = "__jiuwenswarm_channel__"
JIUWENSWARM_SKIP_A2UI_CONTEXT_KEY = "skip_a2ui"
# Agent callback context extra key that names the request an agent invocation
# serves: the request_id of its AgentRequest, which for a web chat.send is the
# id of the client's frame. A rail reads it at BEFORE_INVOKE to tell which
# request started the turn.
JIUWENSWARM_REQUEST_ID_CONTEXT_KEY = "__jiuwenswarm_request_id__"


__all__ = [
    "JIUWENSWARM_CHANNEL_CONTEXT_KEY",
    "JIUWENSWARM_REQUEST_ID_CONTEXT_KEY",
    "JIUWENSWARM_SKIP_A2UI_CONTEXT_KEY",
]
