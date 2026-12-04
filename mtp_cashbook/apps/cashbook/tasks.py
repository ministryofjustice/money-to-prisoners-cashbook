import logging
from threading import local
from urllib.parse import urljoin, urlsplit
from uuid import UUID, uuid4

from django.conf import settings
from django.utils.dateformat import format as format_date
from mtp_common import nomis
from mtp_common.auth.api_client import get_api_session_with_session
from mtp_common.auth.exceptions import HttpServerError
from mtp_common.nomis import CreditTransactionNotSent
from mtp_common.spooling import spoolable
from mtp_common.tasks import send_email
from mtp_common.utils import format_currency
import requests
from requests.exceptions import ChunkedEncodingError, ConnectionError, HTTPError, RequestException, Timeout

logger = logging.getLogger('mtp')
_TRANSIENT_API_ERRORS = (ChunkedEncodingError, ConnectionError, HttpServerError, Timeout)
_CLAIM_RESPONSE_ERRORS = _TRANSIENT_API_ERRORS + (ValueError,)

thread_local = local()
thread_local.nomis_session = requests.Session()


@spoolable(body_params=('user', 'user_session', 'selected_credit_ids', 'credits',))
def credit_selected_credits_to_nomis(*, user, user_session, selected_credit_ids, credits):
    queued = 0
    for credit_id in selected_credit_ids:
        if credit_id in credits:
            credit_individual_credit_to_nomis(user, user_session, credit_id, credits[credit_id])
            queued += 1
        else:
            logger.warning('Credit %(credit_id)s is no longer available', {'credit_id': credit_id})
    logger.info('Queued %(count)d credits for NOMIS', {'count': queued})

    if settings.PRISONER_CAPPING_ENABLED:
        prisoner_locations = set(
            (credit['prison'], credit['prisoner_number'])
            for credit in credits.values()
        )
        for prison, prisoner_number in prisoner_locations:
            check_balance_is_below_cap(prison, prisoner_number)


@spoolable()
def credit_individual_credit_to_nomis(user, user_session, credit_id, credit):
    api_session = get_api_session_with_session(user, user_session)
    selected_details = {field: credit[field] for field in ('prison', 'prisoner_number', 'amount')}
    claim_token = str(uuid4())
    try:
        claim = _post_credit_action(
            api_session, f'credits/{credit_id}/actions/claim-nomis-credit/',
            {**selected_details, 'claim_token': claim_token},
        )
        if claim.status_code == requests.codes.no_content:
            return
        attempt = _parse_nomis_claim(claim, selected_details)
    except _CLAIM_RESPONSE_ERRORS:
        _release_nomis_claim(api_session, credit_id, claim_token, abandon=True)
        raise

    if not hasattr(thread_local, 'nomis_session'):
        thread_local.nomis_session = requests.Session()

    amount = attempt['amount']
    transaction_args = {
        'prison_id': attempt['prison'],
        'prisoner_number': attempt['prisoner_number'],
        'record_id': str(credit_id),
        'session': thread_local.nomis_session,
    }
    if claim.status_code == requests.codes.created:
        transaction_id = post_nomis_credit(
            credit_id, credit['sender_name'], attempt, transaction_args, api_session,
        )
    else:
        transaction_id = _reconcile_nomis_credit(
            credit_id, amount, transaction_args, api_session, attempt.get('rejected_claim_token'),
        )
    if not transaction_id:
        return

    credit_update = {'id': credit_id, 'credited': True, 'nomis_transaction_id': transaction_id}
    result = _post_credit_action(api_session, 'credits/actions/credit/', [credit_update])
    if result.status_code != requests.codes.no_content:
        return

    if credit.get('sender_email'):
        ref_number = credit.get('short_payment_ref') or ''
        prisoner_name = credit.get('intended_recipient') or ''
        send_email(
            template_name='cashbook-credited-confirmation',
            to=credit['sender_email'],
            personalisation={
                'amount': format_currency(amount),
                'has_ref_number': 'yes' if ref_number else 'no',
                'ref_number': ref_number,
                'received_at': format_date(credit['received_at'], 'd/m/Y'),
                'has_prisoner_name': 'yes' if prisoner_name else 'no',
                'prisoner_name': prisoner_name,
                'help_url': urljoin(settings.SEND_MONEY_URL, '/help/'),
                'site_url': settings.START_PAGE_URL,
            },
            reference=f'credited-{credit_id}',
            staff_email=False,
        )


def _parse_nomis_claim(response, selected_details):
    if response.status_code not in (requests.codes.ok, requests.codes.created):
        raise ValueError(f'Unexpected status {response.status_code} from NOMIS credit claim')
    attempt = response.json()
    if not isinstance(attempt, dict) or any(attempt.get(field) != value for field, value in selected_details.items()):
        raise ValueError('NOMIS claim details do not match the selected credit')
    token_field = 'claim_token' if response.status_code == requests.codes.created else 'rejected_claim_token'
    if response.status_code == requests.codes.created or token_field in attempt:
        token = attempt.get(token_field)
        if not isinstance(token, str):
            raise ValueError('Missing or invalid token in NOMIS credit claim')
        UUID(token)
    return attempt


def _post_credit_action(api_session, path, payload):
    # Claim updates carry a stable token. Manual handoff and completion only apply while the credit is pending.
    try:
        return api_session.post(path, json=payload)
    except _TRANSIENT_API_ERRORS:
        return api_session.post(path, json=payload)


def _release_nomis_claim(api_session, credit_id, claim_token, *, abandon=False):
    payload = {'claim_token': claim_token}
    if abandon:
        payload['abandon'] = True
    _post_credit_action(api_session, f'credits/{credit_id}/actions/release-nomis-credit-claim/', payload)


def post_nomis_credit(credit_id, sender_name, attempt, transaction_args, api_session):
    amount = attempt['amount']
    rejected_claim_token = None
    try:
        response = nomis.create_transaction(
            **transaction_args, amount=amount, description=f'Sent by {sender_name}', transaction_type='MTDS',
        )
        if isinstance(response, dict) and response.get('id'):
            return response['id']
    except CreditTransactionNotSent:
        logger.warning('NOMIS credit %(credit_id)s could not be sent', {'credit_id': credit_id}, exc_info=True)
        _release_nomis_claim(api_session, credit_id, attempt['claim_token'])
        return None
    except HTTPError as e:
        status = e.response.status_code
        if status == 409:
            logger.error('Credit %(credit_id)s was already present in NOMIS', {'credit_id': credit_id})
        elif is_nomis_credit_rejection(e.response):
            logger.warning('Credit %(credit_id)s was rejected by NOMIS', {'credit_id': credit_id})
            rejected_claim_token = attempt['claim_token']
            _post_credit_action(api_session, f'credits/{credit_id}/actions/record-nomis-credit-rejection/', {
                'claim_token': rejected_claim_token,
            })
        else:
            logger.error('NOMIS returned HTTP %(status)s for credit %(credit_id)s', {
                'status': status, 'credit_id': credit_id,
            })
    except RequestException:
        logger.exception('NOMIS transaction outcome is unknown for credit %(credit_id)s', {'credit_id': credit_id})

    return _reconcile_nomis_credit(credit_id, amount, transaction_args, api_session, rejected_claim_token)


def _reconcile_nomis_credit(credit_id, amount, transaction_args, api_session, rejected_claim_token):
    transaction_id, reference_missing = find_nomis_credit(credit_id, amount, transaction_args)
    if rejected_claim_token and reference_missing:
        _post_credit_action(api_session, 'credits/actions/setmanual/', {
            'credit_ids': [int(credit_id)], 'claim_token': rejected_claim_token,
        })
    return transaction_id


def is_nomis_credit_rejection(response):
    if response.status_code not in (400, 404) or not urlsplit(response.url or '').path.endswith('/transactions'):
        return False
    message = _nomis_error_message(response)
    if message is None:
        return False
    if response.status_code == 404:
        return message in ('Offender Not Found', 'Prison Not Found')

    # Prison API also returns HTTP 400 for an unexpected finance exception (ORA-20013).
    return message.startswith((
        'ORA-20009:',  # Insufficient funds
        'ORA-20017:',  # Offender not in the specified prison
        'ORA-20018:',  # Invalid transaction type
    ))


def _nomis_error_message(response):
    try:
        error = response.json()
    except ValueError:
        return None
    message = error.get('userMessage') if isinstance(error, dict) else None
    return message if isinstance(message, str) else None


def find_nomis_credit(credit_id, amount, transaction_args):
    """Return the matching transaction ID and whether NOMIS confirmed the reference was absent."""
    try:
        existing = nomis.get_transaction_by_client_unique_ref(**transaction_args)
    except HTTPError as e:
        missing_message = f'Resource with id [{transaction_args["record_id"]}] not found.'
        if e.response.status_code == requests.codes.not_found and _nomis_error_message(e.response) == missing_message:
            return None, True
        logger.exception('NOMIS lookup failed for credit %(credit_id)s', {'credit_id': credit_id})
        return None, False
    except RequestException:
        logger.exception('NOMIS lookup failed for credit %(credit_id)s', {'credit_id': credit_id})
        return None, False

    transaction_type = existing.get('type') if isinstance(existing, dict) else None
    if (
        isinstance(transaction_type, dict) and transaction_type.get('code') == 'MTDS' and
        existing.get('amount') == amount and existing.get('id')
    ):
        return existing['id'], False
    logger.error('NOMIS transaction did not match credit %(credit_id)s', {'credit_id': credit_id})
    return None, False


NOMIS_ACCOUNTS = {'cash', 'spends', 'savings'}


@spoolable()
def check_balance_is_below_cap(prison, prisoner_number):
    # NB: balances are not known in private estate currently, but cashbook is not used in there
    try:
        nomis_account_balances = nomis.get_account_balances(prison, prisoner_number)
        assert set(nomis_account_balances.keys()) == NOMIS_ACCOUNTS, 'response keys differ from expected'
        assert all(
            isinstance(nomis_account_balances[account], int) and nomis_account_balances[account] >= 0
            for account in NOMIS_ACCOUNTS
        ), 'not all response values are natural ints'
    except AssertionError as e:
        logger.exception(
            'NOMIS balances for %(prisoner_number)s is malformed',
            {'prisoner_number': prisoner_number, 'exception': e}
        )
    except requests.RequestException:
        logger.exception(
            'Cannot lookup NOMIS balances for %(prisoner_number)s',
            {'prisoner_number': prisoner_number}
        )
    else:
        prisoner_account_balance = sum(nomis_account_balances[account] for account in NOMIS_ACCOUNTS)
        if prisoner_account_balance > settings.PRISONER_CAPPING_THRESHOLD_IN_POUNDS * 100:
            # a warning rather than an error, so it is recorded in the logs and Application Insights
            # but does not go to Sentry: it is not a fault in the service and needs no action from developers
            logger.warning(
                'NOMIS account balance for %(prisoner_number)s exceeds cap',
                {'prisoner_number': prisoner_number}
            )
