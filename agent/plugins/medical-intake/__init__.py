import base64
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError
import urllib.request


CAPTION = 'medical-intake consent-configured-model'
MAX_BYTES = 10485760
PLUGIN_VERSION = '0.2.3'
REVIEW_CALLBACK_PATTERN = r'^mi:r:([0-9a-f-]{36}):([ar])$'


def intake_api_version():
    try:
        with urllib.request.urlopen('http://intake-api:8001/healthz', timeout=5) as response:
            return json.load(response).get('version', 'unknown')
    except Exception:
        return 'unknown'


def service_token():
    token = os.environ.get('MEDICAL_INTAKE_TOKEN')
    if not token:
        path = Path(os.environ.get('MEDICAL_INTAKE_TOKEN_FILE', '/run/secrets/medical_intake_token'))
        if path.is_symlink() or not path.is_file():
            raise ValueError('intake service token file is unavailable')
        with path.open('rb') as handle:
            data = handle.read(16385)
        if len(data) > 16384:
            raise ValueError('invalid intake service token file')
        try:
            values = json.loads(data, object_pairs_hook=lambda pairs: pairs)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError('invalid intake service token file') from None
        if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], tuple) or values[0][0] != 'medical_intake_token':
            raise ValueError('invalid intake service token file')
        token = values[0][1]
    if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43,256}', token):
        raise ValueError('invalid intake service token')
    return token


def request_json(path, payload, timeout=20):
    request = urllib.request.Request('http://intake-api:8001' + path, data=json.dumps(payload).encode(),
                                     headers={'Authorization': 'Bearer ' + service_token(), 'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)['data']
    except HTTPError as error:
        reason = 'request was rejected'
        component = 'intake-api'
        version = None
        try:
            detail = json.loads(error.read())
            reason = detail.get('reason') or detail.get('error') or reason
            if detail.get('type'):
                reason += ' (' + str(detail['type'])[:80] + ')'
            component = detail.get('component') or component
            version = detail.get('version')
        except (ValueError, UnicodeDecodeError):
            pass
        version = version or intake_api_version()
        raise RuntimeError(f'{component} {version}: {str(reason)[:240]}') from None


def authorized(update, allowed_users):
    user = getattr(update, 'effective_user', None)
    chat = getattr(update, 'effective_chat', None)
    allowed = {value for value in re.split(r'[,\s]+', allowed_users.strip()) if value.isdecimal()}
    return bool(user and chat and chat.type == 'private' and not getattr(user, 'is_bot', False)
                and str(user.id) in allowed and str(chat.id) == str(user.id))


def upload(filename, original):
    return request_json('/v1/upload', {
        'filename': filename, 'content_base64': base64.b64encode(original).decode('ascii'),
        'consent': 'configured_model_for_this_document',
    }, timeout=150)


def file_unverified(document_id):
    return request_json('/v1/file-unverified', {'document_id': document_id})


def create_review_card(document_id, telegram_user_id):
    return request_json('/v1/review-card', {'document_id': document_id, 'telegram_user_id': str(telegram_user_id)})


def record_review_intent(card_id, choice, telegram_user_id):
    return request_json('/v1/review-intent', {'card_id': card_id, 'choice': choice, 'telegram_user_id': str(telegram_user_id)})


def review_callback_data(card_id, choice):
    action = {'accept': 'a', 'reject': 'r'}.get(choice)
    if action is None:
        raise ValueError('unsupported review action')
    return f'mi:r:{card_id}:{action}'


def review_text(card):
    proposal = card['proposal']
    parts = [
        f"medical-intake {PLUGIN_VERSION} | intake-api {card.get('api_version', 'unknown')} | intake-operator {card.get('operator_version', 'unknown')}",
        'Proposal review. Accept/Reject records a choice only; it does not finalize.',
        'Document: ' + str(card['document_id']),
        'Revision: ' + str(card['revision']),
        'Source SHA-256: ' + card['source_sha256'],
        'Proposal SHA-256: ' + card['proposal_sha256'],
        'Title: ' + str(proposal.get('title', ''))[:160],
        'Type: ' + proposal['document_type'],
    ]
    if proposal.get('document_date'):
        parts.append('Document date: ' + str(proposal['document_date']))
    if proposal.get('summary'):
        parts.append('Draft summary: ' + str(proposal['summary'])[:300])
    if proposal.get('patient_name'):
        name = proposal['patient_name']
        parts.append('Patient name candidate: ' + name['name'] + ' [' + name['normalization'] + ']; source: ' + name['source_text'][:180])
    for item in proposal.get('medications', [])[:5]:
        values = [str(item[key]) for key in ('drug_name', 'strength', 'dose', 'route', 'schedule_text') if item.get(key)]
        if values:
            parts.append('Medication: ' + ' '.join(values) + ' | source: ' + item['source_text'][:180])
    if len(proposal.get('medications', [])) > 5:
        parts.append('Additional medication candidates: ' + str(len(proposal['medications']) - 5))
    pharmacy = proposal.get('pharmacy')
    if pharmacy:
        price = str(pharmacy.get('total_price')) + ' ' + str(pharmacy.get('currency') or 'currency unknown') if pharmacy.get('total_price') is not None else 'total unknown'
        parts.append('Pharmacy sale: ' + str(pharmacy.get('sale_date') or 'date unknown') + ', ' + price + ' | source: ' + pharmacy['source_text'][:180])
        for item in pharmacy.get('items', [])[:5]:
            line = 'Pharmacy item: ' + str(item.get('product_name', ''))
            if item.get('quantity') is not None:
                line += ', quantity ' + str(item['quantity'])
            if item.get('line_total') is not None:
                line += ', line total ' + str(item['line_total'])
            parts.append(line + ' | source: ' + item['source_text'][:180])
    for item in proposal.get('laboratories', [])[:8]:
        result = item['result_text'] + ((' ' + item['unit']) if item.get('unit') else '')
        parts.append('Lab: ' + item['test_name'] + ' = ' + result + ' | source: ' + item['source_text'][:180])
    if proposal.get('clarifications'):
        parts.extend('Clarification: ' + item[:240] for item in proposal['clarifications'][:5])
        if len(proposal['clarifications']) > 5:
            parts.append('Additional clarifications: ' + str(len(proposal['clarifications']) - 5))
    return '\n'.join(parts)[:3800]


def register(ctx):
    def factory(native, adapter):
        if os.environ.get('HEALTH_INTAKE_ENABLED') != '1':
            return
        import asyncio
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, MessageHandler, filters

        async def receive(update, context):
            if not authorized(update, os.environ.get('TELEGRAM_ALLOWED_USERS', '')):
                raise ApplicationHandlerStop
            message = update.effective_message
            attachment = message.document or (message.photo[-1] if message.photo else None)
            if attachment is None or not attachment.file_size or attachment.file_size > MAX_BYTES:
                await message.reply_text('Intake requires a PDF, JPEG, PNG or UTF-8 Markdown (.md) file of at most 10 MiB.')
                raise ApplicationHandlerStop
            filename = Path(getattr(attachment, 'file_name', None) or 'telegram-photo.jpg').name
            if filename.lower().endswith('.docx'):
                await message.reply_text('DOCX is not supported. Send a PDF, JPEG, PNG or UTF-8 Markdown (.md) file.')
                raise ApplicationHandlerStop
            try:
                remote = await attachment.get_file()
                if not remote.file_size or remote.file_size > MAX_BYTES:
                    raise ValueError('invalid original size')
                original = bytes(await remote.download_as_bytearray())
                if not 0 < len(original) <= MAX_BYTES:
                    raise ValueError('invalid original size')
                result = await asyncio.to_thread(upload, filename, original)
                keyboard = InlineKeyboardMarkup([[InlineKeyboardButton('File as unverified', callback_data='medical-intake:file:' + result['document_id'])]])
                await message.reply_text(f"medical-intake {PLUGIN_VERSION} | intake-api {result.get('api_version', 'unknown')}\nUpload stored. Choose “File as unverified” for searchable archiving, or ask me to draft structured facts for review. Nothing is accepted as a verified prescription or medication order yet.\nDocument: " + result['document_id'] + '\nSource SHA-256: ' + result['source_sha256'], reply_markup=keyboard)
            except Exception:
                await message.reply_text('Intake failed. No clinical data was accepted. Check file type, readability, size and service availability; retrying the same file is safe.')
            raise ApplicationHandlerStop

        async def handle_file_callback(update, context):
            query = update.callback_query
            match = re.fullmatch(r'medical-intake:file:([0-9a-f-]{36})', query.data or '')
            if not authorized(update, os.environ.get('TELEGRAM_ALLOWED_USERS', '')) or match is None:
                await query.answer('This filing action is not authorized.', show_alert=True)
                raise ApplicationHandlerStop
            try:
                result = await asyncio.to_thread(file_unverified, match.group(1))
                await query.answer('Filed as unverified.')
                text = ('Saved to searchable documents as unverified extracted text. No medication facts were verified or accepted.'
                        if not result['duplicate'] else 'This source was already filed; no duplicate was created.')
                await query.message.reply_text(text)
            except Exception:
                await query.answer('Could not file this document. No clinical facts were accepted.', show_alert=True)
            raise ApplicationHandlerStop

        async def present_review(update, context):
            if not authorized(update, os.environ.get('TELEGRAM_ALLOWED_USERS', '')):
                raise ApplicationHandlerStop
            if len(context.args) != 1:
                await update.effective_message.reply_text('Usage: /intake_review DOCUMENT_UUID')
                raise ApplicationHandlerStop
            try:
                card = await asyncio.to_thread(create_review_card, context.args[0], update.effective_user.id)
                keyboard = InlineKeyboardMarkup([[
                    InlineKeyboardButton('Accept', callback_data=review_callback_data(card['card_id'], 'accept')),
                    InlineKeyboardButton('Reject', callback_data=review_callback_data(card['card_id'], 'reject')),
                ]])
                await update.effective_message.reply_text(review_text(card), reply_markup=keyboard, parse_mode=None)
            except (RuntimeError, ValueError) as error:
                await update.effective_message.reply_text(f'medical-intake {PLUGIN_VERSION}: Could not present this proposal: ' + str(error)[:300] + '. No decision was recorded.', parse_mode=None)
            except Exception as error:
                await update.effective_message.reply_text(f'medical-intake {PLUGIN_VERSION}: Could not present this proposal (unexpected error: {type(error).__name__}). Check the displayed intake API version and service health. No decision was recorded.', parse_mode=None)
            raise ApplicationHandlerStop

        async def handle_review_choice(update, context):
            query = update.callback_query
            match = re.fullmatch(REVIEW_CALLBACK_PATTERN, query.data or '')
            if not authorized(update, os.environ.get('TELEGRAM_ALLOWED_USERS', '')) or match is None:
                await query.answer('This review action is not authorized.', show_alert=True)
                raise ApplicationHandlerStop
            try:
                choice = {'a': 'accept', 'r': 'reject'}[match.group(2)]
                result = await asyncio.to_thread(record_review_intent, match.group(1), choice, update.effective_user.id)
                await query.answer('Choice recorded; not finalized.')
                duplicate = ' This choice was already recorded.' if result['duplicate'] else ''
                await query.message.reply_text('Recorded your ' + result['choice'] + ' choice for revision ' + str(result['revision']) + '. It is NOT final. ' + result['finalization_note'] + '\n' + result['cli_command'] + duplicate, parse_mode=None)
            except Exception:
                await query.answer('Could not record this choice. The card may have expired or the proposal may have changed.', show_alert=True)
            raise ApplicationHandlerStop

        native.add_handler(MessageHandler((filters.Document.ALL | filters.PHOTO) & filters.CaptionRegex(r'^' + re.escape(CAPTION) + r'$'), receive), group=-10)
        native.add_handler(CallbackQueryHandler(handle_file_callback, pattern=r'^medical-intake:file:[0-9a-f-]{36}$'), group=-10)
        native.add_handler(CommandHandler('intake_review', present_review), group=-10)
        native.add_handler(CallbackQueryHandler(handle_review_choice, pattern=REVIEW_CALLBACK_PATTERN), group=-10)

    ctx.register_telegram_handler(factory)