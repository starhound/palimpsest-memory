"""Fresh synthetic Hermes process; the only allowed socket is its fixture."""
import contextlib
import inspect
import json
import os
from pathlib import Path
import socket
import sys
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit


def run(cfg):
    from agent import background_review, inline_tool_executors
    from agent.memory_manager import MemoryManager
    from agent.tool_executor import execute_tool_calls_sequential
    from run_agent import AIAgent
    from test_hermes_authority_provider import HermesAuthorityTests, REPO
    from tools.skill_provenance import reset_current_write_origin, set_current_write_origin

    home = Path(os.environ['HERMES_HOME'])
    profile = HermesAuthorityTests()
    profile.home = home
    (home / 'plugins' / 'palimpsest').mkdir(parents=True, exist_ok=True)
    profile.install_plugin()
    profile.write_config(endpoint=cfg['url'], namespace=cfg['namespace'], workspace=cfg['workspace'],
                         auto_approve=not cfg['protected'])
    profile.write_tokens(cfg['read'], cfg['write'])
    profile.write_hermes_config()
    root = AIAgent(model='gpt-4o-mini', provider='custom', api_key='synthetic-no-model',
                   base_url='http://127.0.0.1:1/v1', api_mode='chat_completions', platform='cli',
                   enabled_toolsets=['memory'], quiet_mode=True, skip_context_files=True,
                   save_trajectories=False, session_id='fixture-session')
    try:
        profile.assert_deployed(root._memory_store, 'PalimpsestMemoryStore')
        provider_path = Path(inspect.getfile(type(root._memory_store)))
        assert provider_path.read_bytes() == (REPO / 'integrations/hermes/authority_store.py').read_bytes()
        args, ident = cfg['args'], cfg['call_id']
        function = {'name': 'memory', 'arguments': json.dumps(args)}
        message = {'role': 'assistant', 'tool_calls': [{'id': ident, 'function': function}]}
        fake_call = SimpleNamespace(id=ident, type='function', function=SimpleNamespace(**function))
        mirrored = []

        def dispatch(agent):
            messages = [message]
            token = set_current_write_origin(agent._memory_write_origin)
            try:
                assert (agent._memory_write_origin == 'background_review') == (cfg['origin'] == 'background_review')
                execute_tool_calls_sequential(agent, SimpleNamespace(tool_calls=[fake_call]), messages, 'fixture-turn')
                return messages
            finally:
                reset_current_write_origin(token)

        def model_turn(fork, **_):
            assert fork._memory_store is root._memory_store
            fork._session_messages = dispatch(fork)

        with patch.object(MemoryManager, 'on_memory_write', lambda self, *a, **kw: mirrored.append(a)), patch(
                'approval.write_approval.write_approval_enabled', return_value=cfg['local_approval']), patch(
                'approval.write_approval._prompt_inline_memory_approval', return_value=None), patch(
                'approval.write_approval.stage_write', side_effect=AssertionError('local queue forbidden')):
            if cfg['origin'] == 'background_review':
                st = background_review._ReviewForkState()
                with patch.object(AIAgent, 'run_conversation', model_turn):
                    background_review._run_review_fork(root, [], 'Synthetic review', None, None, st, review_memory=True)
                messages = st.review_messages
            else:
                messages = dispatch(root)
        raw = next(m['content'] for m in messages if m.get('tool_call_id') == ident)
        result = json.JSONDecoder().raw_decode(raw)[0]
        summary = background_review.summarize_background_review_actions(messages, [], notification_mode='on')
        return dict(result=result, summary=summary, mirrored=mirrored,
                    host_source=inline_tool_executors.__file__, provider_source=str(provider_path))
    finally:
        root.close()
        profile.assert_no_memory_file()


def main():
    cfg = json.load(sys.stdin)
    endpoint = urlsplit(cfg['url'])
    assert endpoint.scheme == 'http' and endpoint.hostname == '127.0.0.1' and endpoint.port and endpoint.path == '/mcp'
    connect = socket.socket.connect

    def connect_fixture(sock, address):
        if address != ('127.0.0.1', endpoint.port):
            raise PermissionError('Only the owned loopback authority is allowed')
        return connect(sock, address)

    with patch.object(socket.socket, 'connect', connect_fixture), contextlib.redirect_stdout(sys.stderr):
        result = run(cfg)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
