"""Telegram intake for Health Assist (docs/intake-guide.md, docs/spec/intake.md §6.1).

Runs inside the Hermes gateway (Telegram handlers in group -10, ahead of the agent). Only
private chats of users in TELEGRAM_ALLOWED_USERS, and only when HEALTH_INTAKE_ENABLED=1; the
intake service additionally requires the Telegram user to be linked in Health Assist
(`health-assist access link-telegram`). Talks only to the intake service
(http://intake:8001, token MEDICAL_INTAKE_TOKEN from the Hermes home's .env).

| In the chat | What happens |
|---|---|
| file with caption `intake draft` (or the legacy consent caption) | stored for the linked person; the text is read; with this consent a draft request is created and the agent is asked to draft it in this chat |
| file with caption `intake` | stored and read only; draft it later from the web app |
| `/intake_review DOCUMENT_ID` | the latest draft as a review card with Accept / Reject |
| Accept / Reject | a choice for exactly that revision, recorded; it is NOT final: a person confirms it in Health Assist (Clinical › Intake) |

Files without one of these captions go to the agent as usual. Nothing here decides, accepts
or files anything. Messages never echo secrets; document content stays in the review card.
"""

import asyncio
import base64
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.request


PLUGIN_VERSION = '1.0.0'
SERVICE = 'http://intake:8001'
MAX_BYTES = 10 * 1024 * 1024
CAPTION_DRAFT = re.compile(r'^\s*(intake\s+draft|medical-intake\s+consent-configured-model)\s*$', re.I)
CAPTION_STORE = re.compile(r'^\s*intake\s*$', re.I)
CAPTION_ANY = r'(?i)^\s*(intake(\s+draft)?|medical-intake\s+consent-configured-model)\s*$'
REVIEW_CALLBACK = r'^mi:r:([0-9a-f-]{36}):([ar])$'
WAIT_FOR_DRAFT_SECONDS = 360
POLL_SECONDS = 10
TOKEN = re.compile(r'[A-Za-z0-9_-]{43,256}')


class IntakeRefused(Exception):
    """A refusal of the intake service with a message meant for the person."""


def service_token():
    token = os.environ.get('MEDICAL_INTAKE_TOKEN', '').strip()
    if not TOKEN.fullmatch(token):
        path = Path(os.environ.get('MEDICAL_INTAKE_TOKEN_FILE', '/run/secrets/medical_intake_token'))
        try:
            token = path.read_text(encoding='utf-8')[:300].strip()
        except OSError:
            token = ''
    if not TOKEN.fullmatch(token):
        raise ValueError('the intake service token is not configured (run hermes-register)')
    return token


def call(path, payload, timeout=30):
    request = urllib.request.Request(SERVICE + path, data=json.dumps(payload).encode(), method='POST', headers={
        'Authorization': 'Bearer ' + service_token(), 'Content-Type': 'application/json', 'Host': 'intake:8001'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)['data']
    except urllib.error.HTTPError as error:
        try:
            body = json.loads(error.read())
        except (ValueError, UnicodeDecodeError):
            body = {}
        if isinstance(body, dict) and body.get('message'):
            raise IntakeRefused(str(body['message'])[:300]) from None
        raise RuntimeError(f'intake service answered {error.code}') from None


def allowed_users():
    return {value for value in re.split(r'[,\s]+', os.environ.get('TELEGRAM_ALLOWED_USERS', '').strip()) if value.isdecimal()}


def authorized(update):
    user = getattr(update, 'effective_user', None)
    chat = getattr(update, 'effective_chat', None)
    return bool(user and chat and chat.type == 'private' and not getattr(user, 'is_bot', False)
                and str(user.id) in allowed_users() and str(chat.id) == str(user.id))


def link_hint(refusal, update):
    """For an unlinked user: the id to link (the sender's own, shown only in their private chat)."""
    if 'not linked' not in str(refusal):
        return ''
    return (f'\nYour Telegram user id is {update.effective_user.id}. The operator links it with: '
            f'access link-telegram {update.effective_user.id} --subject <subject> --as <identity>')


def review_text(card):
    """The card: what the draft says, with each line's quote, and what Accept/Reject means."""
    proposal = card['proposal'] or {}
    parts = [f"Review: {card['filename']} — revision {card['revision']}",
             'Accept/Reject records your choice only; confirm it in Health Assist (Clinical › Intake) to file it.',
             'Kind: ' + str(proposal.get('document_type', '')).replace('_', ' ') + ' · ' + str(proposal.get('title', ''))[:160]]
    if proposal.get('document_date'):
        parts.append('Document date: ' + str(proposal['document_date']))

    def quote(item):
        layer = 'image' if item.get('quote_source') == 'transcription' else 'OCR'
        return f" | p.{item.get('page')} {layer}: {str(item.get('source_text', ''))[:140]}"

    for item in (proposal.get('laboratories') or [])[:12]:
        result = str(item.get('result_text', '')) + ((' ' + item['unit']) if item.get('unit') else '')
        parts.append('Lab: ' + str(item.get('test_name', '')) + ' = ' + result + quote(item))
    for item in (proposal.get('medications') or [])[:6]:
        values = [str(item[key]) for key in ('drug_name', 'strength', 'dose', 'route', 'schedule_text') if item.get(key)]
        parts.append('Medication: ' + ' '.join(values) + quote(item))
    pharmacy = proposal.get('pharmacy')
    if pharmacy:
        total = (str(pharmacy.get('total_price')) + ' ' + str(pharmacy.get('currency') or '(currency unknown)')
                 if pharmacy.get('total_price') is not None else 'total unknown')
        parts.append('Pharmacy sale: ' + str(pharmacy.get('sale_date') or 'date unknown') + ', ' + total + quote(pharmacy))
        for item in (pharmacy.get('items') or [])[:6]:
            parts.append('Item: ' + str(item.get('product_name', '')) + ', ' + str(item.get('line_total') or '-') + quote(item))
    for text in (proposal.get('clarifications') or [])[:8]:
        parts.append('Open question: ' + str(text)[:240])
    if len(proposal.get('laboratories') or []) > 12 or len(proposal.get('medications') or []) > 6:
        parts.append('More lines: see Health Assist.')
    return '\n'.join(parts)[:3800]


def register(ctx):
    def factory(native, adapter):
        if os.environ.get('HEALTH_INTAKE_ENABLED') != '1':
            return
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, MessageHandler, filters

        async def wait_and_draft(update, document_id, filename):
            """Once the text is read and the draft request exists, ask the agent to draft it here."""
            message = update.effective_message
            for _ in range(WAIT_FOR_DRAFT_SECONDS // POLL_SECONDS):
                await asyncio.sleep(POLL_SECONDS)
                try:
                    pending = await asyncio.to_thread(call, '/v1/pending', {})
                except Exception:
                    continue
                if any(item.get('document_id') == document_id for item in pending.get('items', [])):
                    origin = {'platform': 'telegram', 'chat_id': str(update.effective_chat.id), 'chat_type': 'dm',
                              'user_id': str(update.effective_user.id)}
                    text = (f'Draft the intake upload "{filename}" (document {document_id}) now: use the intake-drafting '
                            'skill for its pending draft request, and report here with /intake_review ' + document_id + '.')
                    try:
                        if ctx.inject_message(text, origin=origin):
                            return
                    except Exception:
                        pass
                    await message.reply_text('The text is read. Send /intake_drafting to draft it now.')
                    return
            await message.reply_text('The text is still being read or could not be read. Check Health Assist '
                                     '(Clinical › Intake), or send /intake_drafting later.')

        async def receive(update, context):
            if not authorized(update):
                raise ApplicationHandlerStop
            message = update.effective_message
            consent = bool(CAPTION_DRAFT.match(message.caption or ''))
            attachment = message.document or (message.photo[-1] if message.photo else None)
            if attachment is None or not attachment.file_size or attachment.file_size > MAX_BYTES:
                await message.reply_text('Intake takes a PDF, JPEG, PNG or Markdown (.md) file of at most 10 MiB.')
                raise ApplicationHandlerStop
            filename = Path(getattr(attachment, 'file_name', None) or 'telegram-photo.jpg').name
            try:
                remote = await attachment.get_file()
                original = bytes(await remote.download_as_bytearray())
                if not 0 < len(original) <= MAX_BYTES:
                    raise IntakeRefused('the file is empty or larger than 10 MiB')
                result = await asyncio.to_thread(call, '/v1/chat/upload', {
                    'telegram_user_id': str(update.effective_user.id), 'filename': filename,
                    'content_base64': base64.b64encode(original).decode('ascii'), 'consent': consent}, 150)
            except IntakeRefused as refusal:
                await message.reply_text('Not stored: ' + str(refusal) + link_hint(refusal, update))
                raise ApplicationHandlerStop
            except Exception as error:
                await message.reply_text(f'Intake failed ({type(error).__name__}); nothing was filed. Retrying the same file is safe.')
                raise ApplicationHandlerStop
            document_id = result['document_id']
            lines = [('Already uploaded: ' if result['duplicate'] else 'Stored: ') + result['filename'] + f' (document {document_id}).']
            if consent:
                lines.append('Reading the text; Hermes drafts it here when that is done. Nothing is filed until you accept it.')
                asyncio.get_running_loop().create_task(wait_and_draft(update, document_id, result['filename']))
            else:
                lines.append('Stored and read only (caption "intake"). Ask for a draft in Health Assist, or send it again '
                             'with the caption "intake draft".')
            await message.reply_text('\n'.join(lines))
            raise ApplicationHandlerStop

        async def present_review(update, context):
            if not authorized(update):
                raise ApplicationHandlerStop
            if len(context.args) != 1 or not re.fullmatch(r'[0-9a-f-]{36}', context.args[0]):
                await update.effective_message.reply_text('Usage: /intake_review DOCUMENT_ID (the id from the upload reply)')
                raise ApplicationHandlerStop
            try:
                card = await asyncio.to_thread(call, '/v1/chat/review-card', {
                    'telegram_user_id': str(update.effective_user.id), 'document_id': context.args[0]})
                keyboard = InlineKeyboardMarkup([[
                    InlineKeyboardButton('Accept', callback_data=f"mi:r:{card['card_id']}:a"),
                    InlineKeyboardButton('Reject', callback_data=f"mi:r:{card['card_id']}:r")]])
                await update.effective_message.reply_text(review_text(card), reply_markup=keyboard, parse_mode=None)
            except IntakeRefused as refusal:
                await update.effective_message.reply_text('No review card: ' + str(refusal) + link_hint(refusal, update),
                                                          parse_mode=None)
            except Exception as error:
                await update.effective_message.reply_text(f'No review card ({type(error).__name__}).', parse_mode=None)
            raise ApplicationHandlerStop

        async def review_choice(update, context):
            query = update.callback_query
            match = re.fullmatch(REVIEW_CALLBACK, query.data or '')
            if not authorized(update) or match is None:
                await query.answer('Not authorized.', show_alert=True)
                raise ApplicationHandlerStop
            choice = {'a': 'accept', 'r': 'reject'}[match.group(2)]
            try:
                result = await asyncio.to_thread(call, '/v1/chat/review-intent', {
                    'telegram_user_id': str(update.effective_user.id), 'card_id': match.group(1), 'choice': choice})
                await query.answer('Choice recorded; not final.')
                again = ' (already recorded)' if result['duplicate'] else ''
                await query.message.reply_text(
                    f"Recorded your {result['choice']} for revision {result['revision']}{again}. It is NOT final: "
                    'confirm it in Health Assist (Clinical › Intake) to file it.', parse_mode=None)
            except IntakeRefused as refusal:
                await query.answer(str(refusal)[:190], show_alert=True)
            except Exception:
                await query.answer('Could not record this choice; nothing changed.', show_alert=True)
            raise ApplicationHandlerStop

        native.add_handler(MessageHandler((filters.Document.ALL | filters.PHOTO) & filters.CaptionRegex(CAPTION_ANY),
                                          receive), group=-10)
        native.add_handler(CommandHandler('intake_review', present_review), group=-10)
        native.add_handler(CallbackQueryHandler(review_choice, pattern=REVIEW_CALLBACK), group=-10)

    ctx.register_telegram_handler(factory)
