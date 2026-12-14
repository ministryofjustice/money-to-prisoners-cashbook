from datetime import datetime, timedelta, timezone
from unittest import mock

from django.test import SimpleTestCase
from django.utils.timezone import now
from mtp_common.auth.exceptions import HttpServerError
from mtp_common.nomis import CreditTransactionNotSent
from requests.exceptions import HTTPError, ReadTimeout

from cashbook.tasks import credit_individual_credit_to_nomis


class CreditNOMISTaskTestCase(SimpleTestCase):
    details = {'prison': 'BXI', 'prisoner_number': 'A1234BC', 'amount': 5200}
    credit = {
        **details, 'sender_name': 'Sender', 'sender_email': 'sender@example.com',
        'received_at': datetime(2026, 11, 30, tzinfo=timezone.utc),
    }
    claim_path = 'credits/48/actions/claim-nomis-credit/'
    completion = mock.call('credits/actions/credit/', json=[
        {'id': 48, 'credited': True, 'nomis_transaction_id': '6179604-1'},
    ])
    transaction = {'id': '6179604-1', 'amount': 5200, 'type': {'code': 'MTDS'}}

    def setUp(self):
        super().setUp()
        self.api = self.enterContext(mock.patch('cashbook.tasks.get_api_session_with_session')).return_value
        self.nomis = self.enterContext(mock.patch('cashbook.tasks.nomis'))
        self.send_email = self.enterContext(mock.patch('cashbook.tasks.send_email'))
        self.nomis.create_credit_transaction.return_value = {'id': '6179604-1'}

    def run_credit(self):
        credit_individual_credit_to_nomis(None, {}, 48, self.credit)

    def grant(self, *, takeover=False, expires_at=None):
        def respond(path, *, json):
            self.assertEqual(path, self.claim_path)
            return mock.Mock(status_code=201, **{'json.return_value': {
                **self.details,
                'claim_token': json['claim_token'],
                'lookup_required': takeover,
                'expires_at': (expires_at or now() + timedelta(minutes=10)).isoformat(),
            }})
        return respond

    def api_responses(self, *steps):
        responses = iter(steps)

        def post(path, *, json):
            step = next(responses)
            if isinstance(step, Exception):
                raise step
            return step(path, json=json) if callable(step) and not isinstance(step, mock.Mock) else step

        self.api.post.side_effect = post

    @staticmethod
    def error(status, message=''):
        return HTTPError(response=mock.Mock(status_code=status, **{'json.return_value': {'userMessage': message}}))

    def test_completion_retry_sends_one_confirmation_with_claimed_amount(self):
        self.api_responses(self.grant(), HttpServerError('502 Bad Gateway'), mock.Mock(status_code=204))

        self.run_credit()

        self.nomis.create_credit_transaction.assert_called_once()
        self.assertEqual(self.nomis.create_credit_transaction.call_args.kwargs['amount'], 5200)
        self.assertEqual(self.api.post.call_args_list[-2:], [self.completion, self.completion])
        self.assertEqual(self.send_email.call_args.kwargs['personalisation']['amount'], '£52.00')
        self.send_email.assert_called_once()

    def test_active_claim_allows_lookup_without_posting(self):
        self.api_responses(
            mock.Mock(status_code=200, **{'json.return_value': self.details}), mock.Mock(status_code=204),
        )
        self.nomis.get_transaction_by_client_unique_ref.return_value = self.transaction

        self.run_credit()

        self.nomis.create_credit_transaction.assert_not_called()
        self.assertEqual(self.nomis.get_transaction_by_client_unique_ref.call_args.kwargs['record_id'], '48')
        self.assertEqual(self.api.post.call_args_list[-1], self.completion)

    def test_lost_claim_response_retries_the_same_token_before_posting_once(self):
        self.api_responses(ReadTimeout(), self.grant(), mock.Mock(status_code=204))

        self.run_credit()

        first, second, completion = self.api.post.call_args_list
        self.assertEqual(first, second)
        self.assertEqual(completion, self.completion)
        self.nomis.create_credit_transaction.assert_called_once()
        self.nomis.get_transaction_by_client_unique_ref.assert_not_called()

    def test_two_failed_claim_responses_cannot_post_to_nomis(self):
        self.api_responses(ReadTimeout(), HttpServerError('502 Bad Gateway'))

        with self.assertLogs('mtp', level='ERROR'), self.assertRaises(HttpServerError):
            self.run_credit()

        self.nomis.create_credit_transaction.assert_not_called()
        self.assertEqual(self.api.post.call_args_list[0], self.api.post.call_args_list[1])

    def test_invalid_claim_response_cannot_post_to_nomis(self):
        self.api_responses(mock.Mock(status_code=201, **{'json.return_value': {
            **self.details, 'claim_token': 'wrong', 'lookup_required': False, 'expires_at': now().isoformat(),
        }}))

        with self.assertLogs('mtp', level='ERROR'), self.assertRaises(ValueError):
            self.run_credit()

        self.nomis.create_credit_transaction.assert_not_called()
        self.api.post.assert_called_once()

    def test_expired_response_cannot_post_to_nomis(self):
        self.api_responses(self.grant(expires_at=now() - timedelta(seconds=1)))

        self.run_credit()

        self.nomis.create_credit_transaction.assert_not_called()
        self.api.post.assert_called_once()

    def test_ineligible_credit_skips_nomis(self):
        self.api_responses(mock.Mock(status_code=204))

        self.run_credit()

        self.nomis.create_credit_transaction.assert_not_called()
        self.nomis.get_transaction_by_client_unique_ref.assert_not_called()

    def test_lost_completion_response_does_not_send_a_confirmation(self):
        self.api_responses(self.grant(), ReadTimeout(), mock.Mock(status_code=200))

        self.run_credit()

        self.nomis.create_credit_transaction.assert_called_once()
        self.assertEqual(self.api.post.call_args_list[-2:], [self.completion, self.completion])
        self.send_email.assert_not_called()

    def test_takeover_posts_once_after_a_retryable_failure_and_confirmed_absence(self):
        self.api_responses(self.grant(), self.grant(takeover=True), mock.Mock(status_code=204))
        self.nomis.create_credit_transaction.side_effect = [ReadTimeout(), {'id': '6179604-1'}]
        self.nomis.get_transaction_by_client_unique_ref.side_effect = self.error(
            404, 'Resource with id [48] not found.',
        )

        with self.assertLogs('mtp', level='ERROR'):
            self.run_credit()
        self.run_credit()

        first, second, completion = self.api.post.call_args_list
        self.assertNotEqual(first.kwargs['json']['claim_token'], second.kwargs['json']['claim_token'])
        self.assertEqual(completion, self.completion)
        self.assertEqual(self.nomis.create_credit_transaction.call_count, 2)
        self.assertEqual([call[0] for call in self.nomis.mock_calls], [
            'create_credit_transaction', 'get_transaction_by_client_unique_ref',
            'get_transaction_by_client_unique_ref', 'create_credit_transaction',
        ])

    def test_takeover_completes_matching_transaction_without_posting(self):
        self.api_responses(self.grant(takeover=True), mock.Mock(status_code=204))
        self.nomis.get_transaction_by_client_unique_ref.return_value = self.transaction

        self.run_credit()

        self.nomis.create_credit_transaction.assert_not_called()
        self.assertEqual(self.api.post.call_args_list[-1], self.completion)

    def test_takeover_with_inconclusive_lookup_stays_pending(self):
        for outcome in (
            self.error(503), self.error(404, 'Resource with id [49] not found.'),
            {**self.transaction, 'amount': 5300},
        ):
            with self.subTest(outcome=outcome), self.assertLogs('mtp', level='ERROR'):
                self.api.reset_mock()
                self.api_responses(self.grant(takeover=True))
                self.nomis.get_transaction_by_client_unique_ref.side_effect = [outcome]
                self.run_credit()
                self.nomis.create_credit_transaction.assert_not_called()
                self.api.post.assert_called_once()

    def test_presend_failure_stays_eligible_for_a_later_takeover(self):
        self.api_responses(self.grant())
        self.nomis.create_credit_transaction.side_effect = CreditTransactionNotSent()

        with self.assertLogs('mtp', level='WARNING'):
            self.run_credit()

        self.api.post.assert_called_once()
        self.nomis.get_transaction_by_client_unique_ref.assert_not_called()

    def test_rejection_with_matching_payment_recovers_the_transaction(self):
        self.api_responses(self.grant(), mock.Mock(status_code=204))
        self.nomis.create_credit_transaction.side_effect = self.error(400, 'ORA-20013: Finance Exception')
        self.nomis.get_transaction_by_client_unique_ref.return_value = self.transaction

        with self.assertLogs('mtp', level='WARNING'):
            self.run_credit()

        self.assertEqual(self.api.post.call_args_list[-1], self.completion)

    def test_rejection_hands_off_after_absence_is_confirmed(self):
        for status, message, missing in (
            (400, 'ORA-20005: No active booking', 'Resource with id [48] not found.'),
            (400, 'ORA-20013: Finance Exception', 'Resource with id [48] not found.'),
            (404, 'Offender Not Found', 'Offender Not Found'),
        ):
            with self.subTest(message=message), self.assertLogs('mtp', level='WARNING'):
                self.api.reset_mock()
                self.api_responses(self.grant(), mock.Mock(status_code=204))
                self.nomis.create_credit_transaction.side_effect = self.error(status, message)
                self.nomis.get_transaction_by_client_unique_ref.side_effect = self.error(404, missing)
                self.run_credit()

                claim, handoff = self.api.post.call_args_list
                self.assertEqual(handoff, mock.call('credits/actions/setmanual/', json={
                    'credit_ids': [48], 'claim_token': claim.kwargs['json']['claim_token'],
                }))
                self.send_email.assert_not_called()

    def test_rejection_with_failed_lookup_stays_pending(self):
        self.api_responses(self.grant())
        self.nomis.create_credit_transaction.side_effect = self.error(400, 'ORA-20013: Finance Exception')
        self.nomis.get_transaction_by_client_unique_ref.side_effect = self.error(503)

        with self.assertLogs('mtp', level='ERROR'):
            self.run_credit()

        self.api.post.assert_called_once()
