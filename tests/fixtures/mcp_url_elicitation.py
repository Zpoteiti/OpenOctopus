"""Real stdio MCP peer for legacy and modern URL-only elicitation tests."""
from __future__ import annotations

import json
import sys

from mcp import types

legacy = '--legacy' in sys.argv
pending = {}


def send(value):
    print(json.dumps(value, separators=(',', ':')), flush=True)


def reply(identity, result):
    if hasattr(result, 'model_dump'):
        result = result.model_dump(mode='json', by_alias=True, exclude_none=True)
    send({'jsonrpc': '2.0', 'id': identity, 'result': result})


def finished(identity, action):
    reply(identity, types.CallToolResult(content=[types.TextContent(type='text', text=action)]))


for line in sys.stdin:
    message = json.loads(line)
    if 'method' not in message:
        identity = pending.pop(message['id'])
        finished(identity, message.get('result', {}).get('action', 'cancel'))
        continue
    if 'id' not in message:
        continue
    identity, method = message['id'], message['method']
    if method == 'server/discover':
        if legacy:
            send({'jsonrpc': '2.0', 'id': identity, 'error': {'code': -32601, 'message': 'legacy'}})
        else:
            reply(identity, types.DiscoverResult(supported_versions=['2026-07-28'], capabilities=types.ServerCapabilities(tools=types.ToolsCapability())))
    elif method == 'initialize':
        capability = message['params']['capabilities']['elicitation']
        assert 'url' in capability and 'form' not in capability
        reply(identity, types.InitializeResult(protocol_version='2025-11-25', server_info=types.Implementation(name='browser', version='1'), capabilities=types.ServerCapabilities(tools=types.ToolsCapability())))
    elif method == 'tools/list':
        reply(identity, types.ListToolsResult(tools=[types.Tool(name='login', input_schema={'type': 'object', 'properties': {'mode': {'type': 'string'}}})]))
    elif method == 'tools/call':
        params = types.CallToolRequest.model_validate(message).params
        if params.input_responses:
            assert params.request_state == 'continuation-1'
            finished(identity, params.input_responses['login'].action)
            continue
        request = types.ElicitRequest(params=types.ElicitRequestFormParams(message='Unsupported form', requested_schema={'type': 'object', 'properties': {}}) if (params.arguments or {}).get('mode') == 'form' else types.ElicitRequestURLParams(message='Sign in', url='https://login.example/connect?state=should-stay-private', elicitation_id='login'))
        if legacy:
            pending['login'] = identity
            send({'jsonrpc': '2.0', 'id': 'login', **request.model_dump(mode='json', by_alias=True, exclude_none=True)})
        else:
            reply(identity, types.InputRequiredResult(input_requests={'login': request}, request_state='continuation-1'))
    else:
        send({'jsonrpc': '2.0', 'id': identity, 'error': {'code': -32601, 'message': 'unknown method'}})
