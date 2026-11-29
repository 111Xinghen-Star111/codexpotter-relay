import json
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from relay.appserver import AppServerRpcError
from relay.db import Database
from relay.turn_handoff import Monitor, continue_chat, read_goal, read_rollout


class TurnHookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / 'relay.db'
        db = Database(self.db_path)
        db.migrate()
        db.close()
        self.monitor = Monitor(self.root / 'monitor.db', self.db_path, self.root)
        self.session = str(uuid.uuid4())
        self.turn = str(uuid.uuid4())
        self.transcript = self.root / 'sessions' / f'rollout-{self.session}.jsonl'
        self.transcript.parent.mkdir()
        self.payload = {
            'session_id': self.session, 'turn_id': self.turn, 'cwd': str(self.root),
            'transcript_path': str(self.transcript), 'hook_event_name': 'Stop',
        }

    def rollout(self, used=400, source='vscode', originator='Codex Desktop'):
        rows = [
            ('session_meta', {'id': self.session, 'source': source, 'originator': originator}),
            ('turn_context', {'turn_id': self.turn}),
            ('response_item', {'type': 'message', 'role': 'developer', 'content': [{'text': 'exclude-me'}]}),
            ('response_item', {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Fix the tests'}]}),
            ('event_msg', {'type': 'token_count', 'info': {
                'model_context_window': 1000, 'last_token_usage': {'input_tokens': used, 'output_tokens': 10},
                'total_token_usage': {'input_tokens': 1200000},
            }}),
        ]
        self.transcript.write_text('\n'.join(json.dumps({'type': kind, 'payload': data}) for kind, data in rows) + '\n')

    def compact(self, event, trigger='auto'):
        return self.monitor.handle(dict(self.payload, hook_event_name=event, trigger=trigger))

    def record(self):
        with closing(sqlite3.connect(self.monitor.state_path)) as db:
            return db.execute('SELECT status, child FROM handoffs WHERE session = ?', (self.session,)).fetchone()

    def test_stop_audits_existing_chains_and_does_not_touch_relay_database(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("INSERT INTO chains (id,project_root,goal,mode,state,work_branch,created_at,updated_at,config_json) "
                       "VALUES ('orphan','x','sensitive goal','production','running','relay/orphan',0,0,'{}')")
        before = self.db_path.read_bytes()
        self.rollout()
        with patch('relay.turn_handoff.launch_worker') as launch:
            result = self.monitor.handle(self.payload)
        launch.assert_not_called()
        self.assertIn('orphan', result['systemMessage'])
        self.assertNotIn('sensitive goal', result['systemMessage'])
        self.assertEqual(before, self.db_path.read_bytes())

    def test_threshold_uses_latest_tokens_and_claims_only_once(self):
        self.rollout(used=800)
        with patch('relay.turn_handoff.launch_worker') as launch:
            self.monitor.handle(self.payload)
            self.assertIsNone(self.record(), 'Pressure before the first compaction cannot transfer the chat')
            self.compact('PreCompact')
            self.compact('PostCompact')
            self.monitor.handle(self.payload)
            self.monitor.handle(self.payload)
        launch.assert_called_once()
        snapshot = read_rollout(self.transcript, self.session, self.turn)
        self.assertAlmostEqual(snapshot.ratio, 0.81)
        self.assertIn('Fix the tests', snapshot.brief)
        self.assertNotIn('exclude-me', snapshot.brief)

    def test_manual_and_first_automatic_compaction_do_not_transfer_chat(self):
        self.rollout()
        with patch('relay.turn_handoff.launch_worker') as launch:
            self.compact('PreCompact', 'manual')
            self.compact('PostCompact', 'manual')
            first = self.compact('PreCompact')
            self.compact('PostCompact')
            self.monitor.handle(self.payload)
        self.assertIsNone(self.record())
        self.assertIsNot(first.get('continue'), False)
        launch.assert_not_called()

    def test_goal_api_disabled_or_absent_is_treated_as_no_goal(self):
        for code, message in ((-32600, "goals feature is disabled"), (-32601, "method not found")):
            with self.subTest(code=code), patch("relay.turn_handoff.AppServer") as app:
                app.request.side_effect = AppServerRpcError("thread/goal/get", {"code": code, "message": message})
                self.assertIsNone(read_goal(app, self.session))
        with patch("relay.turn_handoff.AppServer") as app:
            app.request.side_effect = AppServerRpcError("thread/goal/get", {"code": -32603, "message": "internal error"})
            with self.assertRaises(AppServerRpcError):
                read_goal(app, self.session)

    def test_stop_queues_handoff_only_inside_inclusive_round_end_range(self):
        for tokens, should_queue in ((699, False), (700, True), (750, True), (900, True), (901, False)):
            with self.subTest(tokens=tokens):
                self.session = str(uuid.uuid4())
                self.payload['session_id'] = self.session
                self.rollout(used=tokens - 10)
                self.compact('PostCompact')
                with patch('relay.turn_handoff.launch_worker'):
                    result = self.monitor.handle(self.payload)
                expected = ('queued', None) if should_queue else None
                self.assertEqual(self.record(), expected)
                self.assertEqual(result.get('continue') is False, should_queue)

    def test_second_compaction_can_transfer_above_round_end_range(self):
        self.rollout(used=930)
        self.compact('PostCompact')
        with patch('relay.turn_handoff.launch_worker'):
            self.assertIsNone(self.monitor.handle(self.payload).get('continue'))
            self.assertIs(self.compact('PreCompact').get('continue'), False)

    def test_second_automatic_compaction_queues_durable_checkpoint_then_stops(self):
        self.rollout()
        self.compact('PreCompact')
        self.compact('PostCompact')
        self.turn = str(uuid.uuid4())
        self.payload['turn_id'] = self.turn
        self.rollout()
        observed = []

        def launch(state_path, session):
            path = state_path.parent / 'handoff-checkpoints' / f'{session}.json'
            observed.append(json.loads(path.read_text(encoding='utf-8')))

        with patch('relay.turn_handoff.launch_worker', side_effect=launch):
            decision = self.compact('PreCompact')
        self.assertIs(decision.get('continue'), False)
        self.assertEqual(self.record(), ('queued', None))
        self.assertEqual(observed[0]['turn'], self.turn)
        self.assertIn('Fix the tests', observed[0]['brief'])

    def test_attempt_that_cannot_launch_leaves_compaction_free_to_proceed(self):
        self.rollout()
        self.compact('PostCompact')
        with patch('relay.turn_handoff.launch_worker', side_effect=OSError('worker unavailable')):
            result = self.compact('PreCompact')
        self.assertIsNot(result.get('continue'), False)
        self.assertIn('Relay', result['systemMessage'])
        with patch('relay.turn_handoff.launch_worker'):
            self.assertIs(self.compact('PreCompact').get('continue'), False)

    def test_queued_handoff_blocks_new_prompts_only_in_the_source(self):
        self.rollout()
        self.compact('PostCompact')
        with patch('relay.turn_handoff.launch_worker'):
            self.compact('PreCompact')
        prompt = dict(self.payload, hook_event_name='UserPromptSubmit', turn_id=None)
        self.assertEqual(self.monitor.handle(prompt)['decision'], 'block')
        self.assertEqual(self.monitor.handle(prompt, auto_handoff=False)['decision'], 'block')
        self.assertEqual(self.monitor.handle(dict(prompt, session_id=str(uuid.uuid4()))), {})
        self.monitor.update(self.session, 'failed')
        self.assertEqual(self.monitor.handle(prompt), {})

    def test_known_running_command_defers_handoff_until_its_poll_exits(self):
        self.rollout()
        self.compact('PostCompact')

        def append_items(*items):
            with self.transcript.open('a', encoding='utf-8') as stream:
                for item in items:
                    stream.write(json.dumps({'type': 'response_item', 'payload': item}) + '\n')

        append_items(
            {'type': 'function_call', 'name': 'exec_command', 'call_id': 'begin'},
            {'type': 'function_call_output', 'call_id': 'begin', 'output': 'Process running with session ID 42'},
        )
        with self.transcript.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'type': 'event_msg', 'payload': {'unused': 'x' * (512 * 1024 + 1)}}) + '\n')
        append_items({'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Continue the test'}]})
        with patch('relay.turn_handoff.launch_worker'):
            self.assertIsNone(self.compact('PreCompact').get('continue'))
            self.assertIsNone(self.record())
            append_items(
                {'type': 'function_call', 'name': 'write_stdin', 'call_id': 'poll',
                 'arguments': json.dumps({'session_id': 42})},
                {'type': 'function_call_output', 'call_id': 'poll', 'output': 'Process exited with code 0'},
            )
            self.assertIs(self.compact('PreCompact').get('continue'), False)

    def test_restrictive_source_profile_stays_in_the_original_chat(self):
        self.rollout(used=800)
        rows = [json.loads(line) for line in self.transcript.read_text(encoding='utf-8').splitlines()]
        for row in rows:
            if row['type'] == 'turn_context':
                row['payload']['permission_profile'] = {
                    'type': 'managed', 'file_system': {'type': 'restricted', 'entries': []}
                }
        self.transcript.write_text('\n'.join(json.dumps(row) for row in rows) + '\n', encoding='utf-8')
        self.compact('PostCompact')
        with patch('relay.turn_handoff.launch_worker'):
            self.assertIsNone(self.monitor.handle(self.payload).get('continue'))
            self.assertIsNone(self.compact('PreCompact').get('continue'))
        self.assertIsNone(self.record())

    def test_worker_transfers_goal_only_after_source_stops_and_preserves_remaining_budget(self):
        self.rollout()
        self.compact('PostCompact')
        with patch('relay.turn_handoff.launch_worker'):
            self.compact('PreCompact')
        job = json.loads(self.monitor.checkpoint_path(self.session).read_text(encoding='utf-8'))
        job['settings'] = {'sandbox_policy': {'type': 'workspace-write'}, 'approval_policy': 'on-request',
                           'turn_id': job['turn']}
        with self.transcript.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'type': 'event_msg', 'payload': {
                'type': 'turn_aborted', 'turn_id': job['turn'],
            }}) + '\n')
        child = str(uuid.uuid4())
        child_turn = str(uuid.uuid4())
        goal = {'status': 'active', 'objective': 'Fix the tests', 'tokenBudget': 9000, 'tokensUsed': 2000}
        trace = []

        def request(method, params):
            trace.append((method, params))
            thread = params.get('threadId')
            if method == 'thread/goal/get':
                return {'goal': goal if thread == self.session else {'status': 'complete'}}
            if method == 'thread/goal/set':
                if thread == self.session:
                    goal['status'] = params['status']
                return {'goal': {'status': params['status']}}
            if method == 'thread/read':
                return {'thread': {'turns': [{'id': job['turn'], 'status': 'interrupted'}]}}
            if method == 'thread/start':
                return {'thread': {'id': child}}
            if method == 'turn/start':
                return {'turn': {'id': child_turn}}
            raise AssertionError(method)

        with patch('relay.turn_handoff.AppServer') as app, patch('relay.turn_handoff.CodexAgent') as agent:
            app.return_value.request.side_effect = request
            agent.return_value.wait_for_turn.return_value.status = 'completed'
            continue_chat(self.monitor, job)
        self.assertEqual(self.record(), ('done', child))
        operations = [(m, p.get('threadId'), p.get('status')) for m, p in trace]
        self.assertLess(operations.index(('thread/read', self.session, None)), operations.index(('turn/start', child, None)))
        self.assertLess(operations.index(('thread/goal/set', self.session, 'paused')), operations.index(('turn/start', child, None)))
        turn = next(p for m, p in trace if m == 'turn/start')
        self.assertEqual(turn['sandboxPolicy']['type'], 'workspaceWrite')
        self.assertEqual(turn['approvalPolicy'], 'on-request')
        self.assertIn('Continue', turn['input'][0]['text'])
        activation = next(p for m, p in trace if m == 'thread/goal/set' and p['threadId'] == child)
        self.assertEqual(activation['objective'], goal['objective'])
        self.assertEqual(activation['tokenBudget'], 7000)

    def test_internal_threads_and_relay_chain_workers_do_not_spawn_handoffs(self):
        with patch('relay.turn_handoff.launch_worker') as launch:
            for source, originator in [({'subagent': {'other': 'guardian'}}, 'Codex Desktop'), ('vscode', 'codexpotter-relay')]:
                self.rollout(used=950, source=source, originator=originator)
                self.monitor.handle(dict(self.payload, turn_id=str(uuid.uuid4())))
        launch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
