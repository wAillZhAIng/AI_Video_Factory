"""UNIT_ONLY late acknowledged image recovery observes one exact consumer."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.integrations import factory_shadowbot_chatgpt as desktop
from app.integrations import shadowbot_runtime_repair as runtime


class LateDownloadRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.factory = self.home / 'Factory'
        self.storage = self.factory / 'storage'
        self.directory = self.storage / 'rpa/backgrounds/unit-task' / ('a' * 64) / 'BG01'
        self.directory.mkdir(parents=True)
        self.request_path = self.directory / 'background_image_request.json'
        self.request = {'action': 'generate', 'identity': 'a' * 64, 'execution_id': 'b' * 32,
            'instruction': 'UNIT_ONLY original background',
            'chatgpt_url': 'https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'}
        self.write(self.request_path, self.request)
        self.write(self.directory / 'rpa_response.json', {**self.request, 'status': 'failed',
            'error': 'FACTORY_RPA_IMAGE_IDENTITY_UNCONFIRMED', 'recovery': 'download_only', 'paid_requests': 0})
        self.queue = self.storage / 'rpa/rpa_queue'
        self.queue.mkdir()
        self.ticket = {k: self.request[k] for k in ('identity', 'execution_id')}
        self.ticket['request_path'] = str(self.request_path)
        self.write(self.queue / (self.request['execution_id'] + '.json'), self.ticket)
        self.write(self.queue / (self.request['execution_id'] + '.claim.json'), self.ticket)
        self.proof = {**self.ticket, 'late_bound_image_recovery': True, 'lookup_only': True,
            'completed': False, 'prompt_turn_key': 'original-user-turn',
            'request_sha256': '4' * 64,
            'submit_receipt_sha256': 'c' * 64, 'presubmit_checkpoint_sha256': 'd' * 64,
            'source_response_sha256': 'e' * 64, 'current_response_sha256': 'f' * 64,
            'original_claim_sha256': '1' * 64, 'download_claim_sha256': '2' * 64,
            'reservation_key': 'unit-task:original:BG01', 'reservation_authorization_id': 'original-auth',
            'reservation_ledger_sha256': '3' * 64}
        self.permit = {**self.proof, 'action': 'resume_download_only', 'paid_requests': 0,
                       'handler_fingerprint': desktop.HANDLER_FINGERPRINT}
        self.write(self.directory / 'one_click_download_repair.json', self.permit)
        self.expected = self.factory / 'scripts/shadowbot_factory_task.py'
        self.expected.parent.mkdir(parents=True)
        self.expected.write_text('UNIT_ONLY_PINNED_FACTORY_ENTRY')
        self.installed = self.home / 'Library/Application Support/Shadowbot/users/955756821028474882/apps' / runtime.APP_ID / 'xbot_robot/factory_task.py'
        self.installed.parent.mkdir(parents=True)
        self.installed.write_bytes(self.expected.read_bytes())
        self.entry_sha = hashlib.sha256(self.expected.read_bytes()).hexdigest()
        self.receipt = self.storage / 'rpa/consumer-repair.json'
        self.write(self.receipt, {'status': 'START_ACCEPTED', 'app_id': runtime.APP_ID,
            'action': 'START_FACTORY_CONSUMER', 'paid_requests': 0,
            'result': {'accepted': True, 'appId': runtime.APP_ID, 'taskId': 'accepted-consumer'}})
        self.running = {'appId': runtime.APP_ID, 'appName': '', 'taskId': 'accepted-consumer'}
        self.client = Mock()
        self.client.request.return_value = {'loggedIn': True, 'task': {'running': self.running, 'queueLength': 0}}
        for patcher in (
            patch.object(runtime.Path, 'home', return_value=self.home),
            patch.object(runtime, '_installed_entry', return_value=self.installed),
            patch.object(runtime, 'FACTORY_ENTRY_SHA256', self.entry_sha),
            patch.object(desktop, 'read_request', return_value=(self.request_path, self.request)),
            patch.object(desktop, 'late_submitted_download_proof', return_value=self.proof, create=True),
            patch.object(desktop, 'submitted_window_image_failure', return_value=False),
            patch.object(desktop, 'submitted_multiple_image_failure', return_value=False),
            patch.object(desktop, 'download_repair_permitted', return_value=True),
            patch.object(desktop, '_configured_probe_conversation', return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value))

    def repair(self, expected=None):
        return runtime.ensure_factory_consumer(self.storage, self.factory, 'unit-task', client=self.client,
            expected_business_recovery=copy.deepcopy(self.proof if expected is None else expected),
            verify_late_download=lambda:True)

    def test_matching_late_ticket_is_the_only_excluded_unknown(self):
        self.assertIsNone(runtime.unresolved_business_tickets(self.storage, allowed_system_presubmit=self.proof))
        self.assertEqual(runtime.unresolved_business_tickets(self.storage), 'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        other = copy.deepcopy(self.ticket)
        other['execution_id'] = '9' * 32
        other_path = self.directory.parent / 'BG02/background_image_request.json'
        other_path.parent.mkdir()
        self.write(other_path, {**self.request, 'execution_id': other['execution_id']})
        other['request_path'] = str(other_path)
        self.write(self.queue / (other['execution_id'] + '.json'), other)
        self.assertEqual(runtime.unresolved_business_tickets(self.storage, allowed_system_presubmit=self.proof),
                         'RPA_BUSINESS_REQUEST_UNCONFIRMED')

    def test_late_empty_name_exact_accepted_loop_is_observed_without_post(self):
        before = self.receipt.read_bytes()
        result = self.repair()
        self.assertTrue(result['observe_recovery'])
        self.assertEqual(result['paid_requests'], 0)
        self.assertEqual(result['consumer_identity']['task_id'], 'accepted-consumer')
        self.assertEqual(self.client.request.call_args_list[0].args, ('GET', '/api/v1/system/state'))
        self.assertEqual(self.client.request.call_count, 1)
        self.assertEqual(self.receipt.read_bytes(), before)

    def test_missing_permit_wrong_proof_or_task_cannot_observe(self):
        for key in ('prompt_turn_key', 'submit_receipt_sha256', 'source_response_sha256'):
            changed = {**self.proof, key: 'changed'}
            self.assertEqual(self.repair(changed)['error_code'], 'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        with patch.object(desktop, 'download_repair_permitted', return_value=False):
            self.assertEqual(self.repair()['error_code'], 'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        result = runtime.ensure_factory_consumer(self.storage, self.factory, 'foreign-task', client=self.client,
            expected_business_recovery=self.proof)
        self.assertEqual(result['error_code'], 'RPA_BUSINESS_RECOVERY_TASK_CHANGED')
        self.assertFalse(any(call.args[0] == 'POST' for call in self.client.request.call_args_list))

    def test_entry_or_start_identity_change_remains_blocked(self):
        self.installed.write_text('UNIT_ONLY_CHANGED')
        self.assertEqual(self.repair()['error_code'], 'RPA_FACTORY_ENTRY_CHANGED')
        self.installed.write_bytes(self.expected.read_bytes())
        self.running['taskId'] = 'foreign-running-task'
        self.assertEqual(self.repair()['error_code'], 'RPA_TASK_ALREADY_RUNNING')
        self.running['taskId'] = 'accepted-consumer'
        self.receipt.unlink()
        self.assertEqual(self.repair()['error_code'], 'RPA_TASK_ALREADY_RUNNING')
        self.assertFalse(any(call.args[0] == 'POST' for call in self.client.request.call_args_list))

    def test_late_recovery_never_starts_when_previous_acceptance_unresolved_or_queued(self):
        self.client.request.return_value = {'loggedIn': True, 'task': {'running': None, 'queueLength': 0}}
        self.assertEqual(self.repair()['error_code'], 'RPA_START_ACCEPTED_PENDING')
        self.client.request.return_value = {'loggedIn': True, 'task': {'running': self.running, 'queueLength': 1}}
        self.assertEqual(self.repair()['error_code'], 'RPA_TASK_ALREADY_RUNNING')
        self.assertFalse(any(call.args[0] == 'POST' for call in self.client.request.call_args_list))

    def test_running_consumer_does_not_report_observation_if_business_proof_changes(self):
        result=runtime.ensure_factory_consumer(self.storage,self.factory,'unit-task',client=self.client,
            expected_business_recovery=copy.deepcopy(self.proof),verify_late_download=lambda:False)
        self.assertEqual(result['error_code'],'RPA_LATE_DOWNLOAD_EVIDENCE_CHANGED')
        self.assertFalse(result.get('observe_recovery',False))
        self.assertFalse(any(call.args[0]=='POST' for call in self.client.request.call_args_list))

    def test_a_late_flag_without_ack_proof_does_not_expand_empty_name_business(self):
        with patch.object(desktop, 'late_submitted_download_proof', return_value=None):
            self.assertEqual(self.repair()['error_code'], 'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        ordinary = {k:v for k,v in self.proof.items() if k != 'late_bound_image_recovery'}
        self.assertEqual(self.repair(ordinary)['error_code'], 'RPA_BUSINESS_REQUEST_UNCONFIRMED')

    def test_named_late_consumer_still_needs_the_pinned_accepted_identity(self):
        self.running['appName'] = runtime.APP_NAME
        self.assertTrue(self.repair()['observe_recovery'])
        self.receipt.unlink()
        self.assertEqual(self.repair()['error_code'], 'RPA_TASK_ALREADY_RUNNING')
        self.assertFalse(any(call.args[0] == 'POST' for call in self.client.request.call_args_list))

    def test_ticket_or_permit_change_during_get_remains_blocked(self):
        def change(method, path):
            (self.directory/'one_click_download_repair.json').unlink()
            return {'loggedIn': True, 'task': {'running': self.running, 'queueLength': 0}}
        self.client.request.side_effect = change
        self.assertEqual(self.repair()['error_code'], 'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        self.assertEqual(self.client.request.call_count, 1)
        self.assertFalse(any(call.args[0] == 'POST' for call in self.client.request.call_args_list))

    def test_late_permit_cannot_be_downgraded_to_a_generic_download(self):
        # Keep the generic permission helper true to prove runtime independently
        # demands the late ACK binding instead of trusting a weaker fallback.
        changes = [dict(self.permit)]
        changes[0].pop('late_bound_image_recovery')
        for key in desktop.LATE_DOWNLOAD_PROOF_KEYS:
            changed = dict(self.permit)
            changed.pop(key)
            changes.append(changed)
        changes.extend({**self.permit, **change} for change in (
            {'lookup_only': False}, {'action': 'resume_send_only'},
            {'paid_requests': False}, {'handler_fingerprint': 'foreign-handler'},
            {'request_path': str(self.directory/'foreign_request.json')},
        ))
        for changed in changes:
            with self.subTest(changed=changed):
                self.write(self.directory/'one_click_download_repair.json', changed)
                result = self.repair()
                self.assertEqual(result['error_code'], 'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        self.client.request.assert_not_called()


if __name__ == '__main__':
    unittest.main()
