from datetime import datetime, timezone
from unittest import mock
from uuid import UUID

from django.test import SimpleTestCase
from mtp_common.auth.exceptions import HttpServerError
from mtp_common.nomis import CreditTransactionNotSent
from requests.exceptions import HTTPError, JSONDecodeError, ReadTimeout

from cashbook.tasks import credit_individual_credit_to_nomis


class CreditNOMISTaskTestCase(SimpleTestCase):
    details = {'prison': 'BXI', 'prisoner_number': 'A1234BC', 'amount': 5200}
    claim_request = {**details, 'claim_token': mock.ANY}
    claim_token = 'a11d8ce9-c0f7-4c44-8838-7a0e4c964a55'
    record_rejection = mock.call(
        'credits/48/actions/record-nomis-credit-rejection/', json={'claim_token': claim_token},
    )

    @mock.patch('cashbook.tasks.get_api_session_with_session')
    @mock.patch('cashbook.tasks.nomis')
    @mock.patch('cashbook.tasks.send_email')
    def test_completion_retry_sends_one_confirmation_with_claimed_amount(self, send_email, nomis, get_session):
        api_session = get_session.return_value
        api_session.post.side_effect = [
            mock.Mock(status_code=201, **{'json.return_value': {**self.details, 'claim_token': self.claim_token}}),
            HttpServerError('502 Bad Gateway'),
            mock.Mock(status_code=204),
        ]
        nomis.create_transaction.return_value = {'id': '6179604-1'}
        queued_credit = {
            **self.details,
            'sender_name': 'Sender',
            'sender_email': 'sender@example.com',
            'received_at': datetime(2026, 11, 30, tzinfo=timezone.utc),
        }

        credit_individual_credit_to_nomis(None, {}, 48, queued_credit)

        nomis.create_transaction.assert_called_once()
        self.assertEqual(nomis.create_transaction.call_args.kwargs['amount'], 5200)
        completion = mock.call('credits/actions/credit/', json=[
            {'id': 48, 'credited': True, 'nomis_transaction_id': '6179604-1'},
        ])
        self.assertEqual(api_session.post.call_args_list[-2:], [completion, completion])
        send_email.assert_called_once()
        self.assertEqual(send_email.call_args.kwargs['personalisation']['amount'], '£52.00')

    @mock.patch('cashbook.tasks.get_api_session_with_session')
    @mock.patch('cashbook.tasks.nomis')
    @mock.patch('cashbook.tasks.send_email')
    def test_replayed_task_only_looks_up_the_original_transaction(self, send_email, nomis, get_session):
        attempt = self.details
        api_session = get_session.return_value
        api_session.post.side_effect = [
            mock.Mock(status_code=201, **{'json.return_value': {**attempt, 'claim_token': self.claim_token}}),
            mock.Mock(status_code=200, **{'json.return_value': attempt}),
            mock.Mock(status_code=204),
        ]
        nomis.create_transaction.side_effect = ReadTimeout()
        nomis.get_transaction_by_client_unique_ref.side_effect = [
            HTTPError(response=mock.Mock(status_code=404)),
            {'id': '6179604-1', 'amount': 5200, 'type': {'code': 'MTDS'}},
        ]

        credit = {**self.details, 'sender_name': 'Sender'}
        with self.assertLogs('mtp', level='ERROR'):
            credit_individual_credit_to_nomis(None, {}, 48, credit)
        credit_individual_credit_to_nomis(None, {}, 48, credit)

        nomis.create_transaction.assert_called_once()
        first_lookup, second_lookup = nomis.get_transaction_by_client_unique_ref.call_args_list
        self.assertEqual(first_lookup, second_lookup)
        self.assertEqual(second_lookup.kwargs['record_id'], '48')
        self.assertEqual(api_session.post.call_args_list, [
            mock.call('credits/48/actions/claim-nomis-credit/', json=self.claim_request),
            mock.call('credits/48/actions/claim-nomis-credit/', json=self.claim_request),
            mock.call('credits/actions/credit/', json=[
                {'id': 48, 'credited': True, 'nomis_transaction_id': '6179604-1'},
            ]),
        ])
        first_claim, second_claim, _ = api_session.post.call_args_list
        self.assertNotEqual(
            UUID(first_claim.kwargs['json']['claim_token']), UUID(second_claim.kwargs['json']['claim_token']),
        )
        send_email.assert_not_called()

    @mock.patch('cashbook.tasks.get_api_session_with_session')
    @mock.patch('cashbook.tasks.nomis')
    def test_lost_claim_response_retries_the_claim_before_posting_once(self, nomis, get_session):
        api_session = get_session.return_value
        api_session.post.side_effect = [
            HttpServerError('502 Bad Gateway'),
            mock.Mock(status_code=201, **{'json.return_value': {**self.details, 'claim_token': self.claim_token}}),
            mock.Mock(status_code=204),
        ]
        nomis.create_transaction.return_value = {'id': '6179604-1'}

        credit_individual_credit_to_nomis(None, {}, 48, {**self.details, 'sender_name': 'Sender'})

        first_claim, second_claim, completion = api_session.post.call_args_list
        self.assertEqual(first_claim, mock.call('credits/48/actions/claim-nomis-credit/', json=self.claim_request))
        self.assertEqual(first_claim, second_claim)
        self.assertEqual(completion, mock.call('credits/actions/credit/', json=[
            {'id': 48, 'credited': True, 'nomis_transaction_id': '6179604-1'},
        ]))
        nomis.create_transaction.assert_called_once()
        nomis.get_transaction_by_client_unique_ref.assert_not_called()

    @mock.patch('cashbook.tasks.get_api_session_with_session')
    @mock.patch('cashbook.tasks.nomis')
    def test_two_failed_claim_responses_retire_the_token_before_any_nomis_call(self, nomis, get_session):
        api_session = get_session.return_value
        api_session.post.side_effect = [ReadTimeout(), HttpServerError('502 Bad Gateway'), mock.Mock(status_code=204)]

        with self.assertLogs('mtp', level='ERROR'), self.assertRaises(HttpServerError):
            credit_individual_credit_to_nomis(None, {}, 48, self.details)

        first_claim, retried_claim, release = api_session.post.call_args_list
        self.assertEqual(first_claim, mock.call('credits/48/actions/claim-nomis-credit/', json=self.claim_request))
        self.assertEqual(first_claim, retried_claim)
        self.assertEqual(release, mock.call('credits/48/actions/release-nomis-credit-claim/', json={
            'claim_token': first_claim.kwargs['json']['claim_token'], 'abandon': True,
        }))
        nomis.create_transaction.assert_not_called()
        nomis.get_transaction_by_client_unique_ref.assert_not_called()

    @mock.patch('cashbook.tasks.get_api_session_with_session')
    @mock.patch('cashbook.tasks.nomis')
    def test_malformed_claim_response_is_abandoned_before_any_nomis_call(self, nomis, get_session):
        api_session = get_session.return_value
        invalid_responses = [
            mock.Mock(status_code=201, **{'json.side_effect': JSONDecodeError('Invalid JSON', '<html>', 0)}),
            mock.Mock(status_code=201, **{'json.return_value': {**self.details, 'amount': 5000}}),
            mock.Mock(status_code=201, **{'json.return_value': {**self.details, 'claim_token': 'invalid'}}),
        ]
        for response in invalid_responses:
            with self.subTest(response=response):
                api_session.post.reset_mock()
                api_session.post.side_effect = [response, mock.Mock(status_code=204)]
                with self.assertLogs('mtp', level='ERROR'), self.assertRaises(ValueError):
                    credit_individual_credit_to_nomis(None, {}, 48, self.details)

                claim, release = api_session.post.call_args_list
                self.assertEqual(claim, mock.call('credits/48/actions/claim-nomis-credit/', json=self.claim_request))
                self.assertEqual(release, mock.call('credits/48/actions/release-nomis-credit-claim/', json={
                    'claim_token': claim.kwargs['json']['claim_token'], 'abandon': True,
                }))
        nomis.create_transaction.assert_not_called()
        nomis.get_transaction_by_client_unique_ref.assert_not_called()

    @mock.patch('cashbook.tasks.get_api_session_with_session')
    @mock.patch('cashbook.tasks.nomis')
    def test_ineligible_credit_skips_nomis(self, nomis, get_session):
        get_session.return_value.post.return_value.status_code = 204

        credit_individual_credit_to_nomis(None, {}, 48, self.details)

        nomis.create_transaction.assert_not_called()
        nomis.get_transaction_by_client_unique_ref.assert_not_called()

    @mock.patch('cashbook.tasks.get_api_session_with_session')
    @mock.patch('cashbook.tasks.nomis')
    @mock.patch('cashbook.tasks.send_email')
    def test_lost_completion_response_does_not_send_another_confirmation(self, send_email, nomis, get_session):
        api_session = get_session.return_value
        api_session.post.side_effect = [
            mock.Mock(status_code=200, **{'json.return_value': {
                'prison': 'BXI', 'prisoner_number': 'A1234BC', 'amount': 5200,
            }}),
            ReadTimeout(),
            mock.Mock(status_code=200),
        ]
        nomis.get_transaction_by_client_unique_ref.return_value = {
            'id': '6179604-1', 'amount': 5200, 'type': {'code': 'MTDS'},
        }

        credit_individual_credit_to_nomis(None, {}, 48, {**self.details, 'sender_email': 'sender@example.com'})

        nomis.create_transaction.assert_not_called()
        nomis.get_transaction_by_client_unique_ref.assert_called_once()
        completion = mock.call('credits/actions/credit/', json=[
            {'id': 48, 'credited': True, 'nomis_transaction_id': '6179604-1'},
        ])
        self.assertEqual(api_session.post.call_args_list[-2:], [completion, completion])
        send_email.assert_not_called()

    @mock.patch('cashbook.tasks.get_api_session_with_session')
    @mock.patch('cashbook.tasks.nomis')
    def test_lookup_with_different_amount_leaves_credit_pending(self, nomis, get_session):
        get_session.return_value.post.return_value = mock.Mock(status_code=200, **{'json.return_value': {
            'prison': 'BXI', 'prisoner_number': 'A1234BC', 'amount': 5200,
        }})
        nomis.get_transaction_by_client_unique_ref.return_value = {
            'id': '6179604-1', 'amount': 1000, 'type': {'code': 'MTDS'},
        }

        with self.assertLogs('mtp', level='ERROR') as logs:
            credit_individual_credit_to_nomis(None, {}, 48, self.details)

        self.assertIn('ERROR:mtp:NOMIS transaction did not match credit 48', logs.output)
        get_session.return_value.post.assert_called_once_with(
            'credits/48/actions/claim-nomis-credit/', json=self.claim_request,
        )
        nomis.create_transaction.assert_not_called()

    @mock.patch('cashbook.tasks.get_api_session_with_session')
    @mock.patch('cashbook.tasks.nomis')
    def test_retry_of_a_failed_release_reuses_its_claim_token(self, nomis, get_session):
        api_session = get_session.return_value
        api_session.post.side_effect = [
            mock.Mock(status_code=201, **{'json.return_value': {**self.details, 'claim_token': self.claim_token}}),
            ReadTimeout(),
            mock.Mock(status_code=204),
        ]
        nomis.create_transaction.side_effect = CreditTransactionNotSent()

        with self.assertLogs('mtp', level='WARNING'):
            credit_individual_credit_to_nomis(None, {}, 48, {**self.details, 'sender_name': 'Sender'})

        self.assertEqual(api_session.post.call_args_list, [
            mock.call('credits/48/actions/claim-nomis-credit/', json=self.claim_request),
            mock.call('credits/48/actions/release-nomis-credit-claim/', json={'claim_token': self.claim_token}),
            mock.call('credits/48/actions/release-nomis-credit-claim/', json={'claim_token': self.claim_token}),
        ])
        nomis.get_transaction_by_client_unique_ref.assert_not_called()

    @mock.patch('cashbook.tasks.get_api_session_with_session')
    @mock.patch('cashbook.tasks.nomis')
    def test_unexpected_finance_error_recovers_a_posted_credit(self, nomis, get_session):
        api_session = get_session.return_value
        api_session.post.side_effect = [
            mock.Mock(status_code=201, **{'json.return_value': {**self.details, 'claim_token': self.claim_token}}),
            mock.Mock(status_code=204),
        ]
        nomis.create_transaction.side_effect = HTTPError(response=mock.Mock(
            status_code=400, url='https://nomis.test/prison/BXI/offenders/A1234BC/transactions',
            **{'json.return_value': {'userMessage': 'ORA-20013: Finance Exception'}},
        ))
        nomis.get_transaction_by_client_unique_ref.return_value = {
            'id': '6179604-1', 'amount': 5200, 'type': {'code': 'MTDS'},
        }

        with self.assertLogs('mtp', level='ERROR'):
            credit_individual_credit_to_nomis(None, {}, 48, {**self.details, 'sender_name': 'Sender'})

        nomis.create_transaction.assert_called_once()
        nomis.get_transaction_by_client_unique_ref.assert_called_once()
        self.assertEqual(api_session.post.call_args_list, [
            mock.call('credits/48/actions/claim-nomis-credit/', json=self.claim_request),
            mock.call('credits/actions/credit/', json=[
                {'id': 48, 'credited': True, 'nomis_transaction_id': '6179604-1'},
            ]),
        ])

    @mock.patch('cashbook.tasks.get_api_session_with_session')
    @mock.patch('cashbook.tasks.nomis')
    def test_rejected_post_recovers_an_existing_payment(self, nomis, get_session):
        api_session = get_session.return_value
        api_session.post.side_effect = [
            mock.Mock(status_code=201, **{'json.return_value': {**self.details, 'claim_token': self.claim_token}}),
            mock.Mock(status_code=204),
            mock.Mock(status_code=204),
        ]
        self._reject_nomis_post(nomis)
        nomis.get_transaction_by_client_unique_ref.return_value = {
            'id': '6179604-1', 'amount': 5200, 'type': {'code': 'MTDS'},
        }

        with self.assertLogs('mtp', level='WARNING'):
            credit_individual_credit_to_nomis(None, {}, 48, {**self.details, 'sender_name': 'Sender'})

        nomis.create_transaction.assert_called_once()
        nomis.get_transaction_by_client_unique_ref.assert_called_once()
        self.assertEqual(api_session.post.call_args_list, [
            mock.call('credits/48/actions/claim-nomis-credit/', json=self.claim_request),
            self.record_rejection,
            mock.call('credits/actions/credit/', json=[
                {'id': 48, 'credited': True, 'nomis_transaction_id': '6179604-1'},
            ]),
        ])

    @mock.patch('cashbook.tasks.get_api_session_with_session')
    @mock.patch('cashbook.tasks.nomis')
    def test_rejected_credit_stays_pending_when_lookup_is_inconclusive(self, nomis, get_session):
        api_session = get_session.return_value
        api_session.post.return_value = mock.Mock(
            status_code=201, **{'json.return_value': {**self.details, 'claim_token': self.claim_token}},
        )
        self._reject_nomis_post(nomis)
        lookup_errors = [
            mock.Mock(status_code=503),
            mock.Mock(status_code=404, **{'json.return_value': {'userMessage': 'Offender Not Found'}}),
            mock.Mock(status_code=404, **{'json.return_value': {'userMessage': 'Resource with id [49] not found.'}}),
        ]
        for error in lookup_errors:
            with self.subTest(error=error):
                api_session.post.reset_mock()
                nomis.get_transaction_by_client_unique_ref.reset_mock()
                nomis.get_transaction_by_client_unique_ref.side_effect = HTTPError(response=error)

                with self.assertLogs('mtp', level='ERROR'):
                    credit_individual_credit_to_nomis(None, {}, 48, {**self.details, 'sender_name': 'Sender'})

                nomis.get_transaction_by_client_unique_ref.assert_called_once()
                self.assertEqual(api_session.post.call_args_list, [
                    mock.call('credits/48/actions/claim-nomis-credit/', json=self.claim_request),
                    self.record_rejection,
                ])

    @mock.patch('cashbook.tasks.get_api_session_with_session')
    @mock.patch('cashbook.tasks.nomis')
    def test_rejected_credit_can_move_to_manual_after_later_lookup_confirms_absence(self, nomis, get_session):
        api_session = get_session.return_value
        api_session.post.side_effect = [
            mock.Mock(status_code=201, **{'json.return_value': {**self.details, 'claim_token': self.claim_token}}),
            mock.Mock(status_code=204),
            mock.Mock(status_code=200, **{'json.return_value': {
                **self.details, 'rejected_claim_token': self.claim_token,
            }}),
            mock.Mock(status_code=204),
        ]
        self._reject_nomis_post(nomis)
        nomis.get_transaction_by_client_unique_ref.side_effect = [
            HTTPError(response=mock.Mock(status_code=503)),
            HTTPError(response=mock.Mock(
                status_code=404, **{'json.return_value': {'userMessage': 'Resource with id [48] not found.'}},
            )),
        ]

        credit = {**self.details, 'sender_name': 'Sender'}
        with self.assertLogs('mtp', level='ERROR'):
            credit_individual_credit_to_nomis(None, {}, 48, credit)
        credit_individual_credit_to_nomis(None, {}, 48, credit)

        nomis.create_transaction.assert_called_once()
        self.assertEqual(api_session.post.call_args_list, [
            mock.call('credits/48/actions/claim-nomis-credit/', json=self.claim_request),
            self.record_rejection,
            mock.call('credits/48/actions/claim-nomis-credit/', json=self.claim_request),
            mock.call('credits/actions/setmanual/', json={'credit_ids': [48], 'claim_token': self.claim_token}),
        ])

    def _reject_nomis_post(self, nomis):
        nomis.create_transaction.side_effect = HTTPError(response=mock.Mock(
            status_code=400, url='https://nomis.test/prison/BXI/offenders/A1234BC/transactions',
            **{'json.return_value': {'userMessage': 'ORA-20017: Offender not in specified prison'}},
        ))
