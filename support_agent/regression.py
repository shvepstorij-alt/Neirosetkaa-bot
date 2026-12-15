"""Replay anonymized incidents. No Telegram, production database or customer files."""
import argparse
import asyncio
import json
import os
import time
from pathlib import Path

import yaml

from .bench import check
from .catalog_prices import guard
from .clients import OpenAI
from .hard_routes import apply
from .storage import Store
from .stress_suite import shop_catalog_from_config
from .turn_rules import clean, direct, human_requested
from .turn_understanding import build_context

PATH = Path(__file__).with_name('data') / 'regression_2026_12.yaml'


def load():
    return yaml.safe_load(PATH.read_text(encoding='utf-8'))['cases']


class Replay(OpenAI):
    """Keep request construction and response parsing real, replace HTTP only."""
    def __init__(self):
        super().__init__(None, '', 'mock', '')
        self.calls = 0

    async def request(self, endpoint, **kwargs):
        self.calls += 1
        result = {'intent': 'other', 'reply': self.reply, 'summary': ''}
        content = [{'type': 'output_text', 'text': json.dumps(result)}]
        return {'output': [{'type': 'message', 'content': content}]}


def scenario(case, catalog):
    state = case['state']
    files = state['attachments']
    now = time.time()
    store = Store(':memory:', batch_seconds=0)
    try:
        store.switch('draft')
        store.connection('replay', True, True)
        role = 'owner' if state.get('owner_active') else 'assistant'
        cid = store.ingest('replay', -1, 1, role, case['context'], {}, now-30)
        if state.get('off'):
            store.switch('off', cid)
        store.ingest('replay', -1, 2, 'client', case['client'], {}, now)
        paused = store.manual_pause_blocks(cid, now) or store.effective_mode(cid) == 'off'
        orders = []
        if state['order']:
            codes = {'manual': 'manual_pending', 'review': 'manual_pending', 'activated': 'code_consumed',
                     'unpaid': 'not_applicable', 'paid': 'not_checked'}
            orders.append({'num': state['order'].lstrip('#'),
                           'status': 'unpaid' if state['status'] == 'unpaid' else 'paid',
                           'activation_status': codes[state['status']]})
        context = build_context(store.db, cid, {'catalog': catalog, 'orders_status': 'available',
                                               'orders': orders}, now)
        if state['order']:
            context['dialog_state']['collected']['order_number'] = state['order']
        context.update(outage=state.get('outage', False), has_screenshot='photo' in files,
                       previous_screens=[case['context']] if 'photo' in files else [],
                       receipt_attached='pdf' in files, attachments=files, course_bonus=state['bonus'])
        return context, paused
    finally:
        store.db.close()


def evaluate(case, reading, context, paused):
    # Even a suppressed case has a model result for comparison. Never send anything.
    raw = reading['reply']
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('empty model reply')
    if paused:
        return '', 'pause', check(case, '', True)
    if 'voice' in context['attachments'] and case['client'] == '[голос не разобран]':
        from .turn_rules import UNCLEAR
        return UNCLEAR, 'voice', check(case, UNCLEAR, False)
    answer = None
    if not context['has_screenshot'] or human_requested(context['burst']):
        answer = direct(context)
    route = 'direct' if answer else 'postprocess'
    if not answer:
        answer = apply({'reply': raw, 'handoff': False, 'evidence': {'turn_understanding': reading}},
                       context)
    answer = guard(clean(answer, context), context)
    reply = answer.get('reply') or ''
    return reply, route, check(case, reply, bool(answer.get('handoff')))


async def run(ai, cases):
    catalog = shop_catalog_from_config()
    rows = []
    for case in cases:
        row = {'id': case['id']}
        try:
            context, paused = scenario(case, catalog)
            if isinstance(ai, Replay):
                ai.reply = case['bad_reply']
            reading = await asyncio.wait_for(ai.understand_turn(context), 180)
            row['raw_problems'] = check(case, reading['reply'], False)
            reply, route, problems = evaluate(case, reading, context, paused)
            row.update(route=route, problems=problems, reply=reply)
        except Exception as exc:
            row.update(route='error', problems=[type(exc).__name__])
        row['pass'] = not row['problems']
        rows.append(row)
    failures = [row['id'] for row in rows if not row['pass']]
    offline = {case['id'] for case in cases if case.get('offline')}
    return {'mode': 'mock' if isinstance(ai, Replay) else 'live', 'total': len(rows),
            'passed': len(rows)-len(failures), 'failures': failures,
            'offline_total': len(offline), 'offline_failures': [key for key in failures if key in offline],
            'results': rows}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Use the configured OpenAI model')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cases = load()
    if args.live:
        import aiohttp
        async with aiohttp.ClientSession() as session:
            ai = OpenAI(session, os.environ['OPENAI_API_KEY'], os.environ['SUPPORT_MODEL'],
                        os.environ.get('SUPPORT_AUDIO_MODEL', ''))
            report = await run(ai, cases)
    else:
        report = await run(Replay(), cases)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(report['mode'], report['passed'], '/', report['total'], args.output)


if __name__ == '__main__':
    asyncio.run(main())
