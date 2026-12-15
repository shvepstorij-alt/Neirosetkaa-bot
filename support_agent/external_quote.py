"""Individual requests outside the catalogue require an owner quote."""
import re
from urllib.parse import urlsplit

POLICY = {'catalog_only': True, 'final_owner_approval_required': True,
          'absence_from_catalog_does_not_mean_unavailable': True}


def public_sites(text):
    """Persist only public homepage hosts, never checkout paths, query or credentials."""
    from .service_discovery import official_domain
    result=[]
    for url in re.findall(r'https://[^\s<>"\x27]+',str(text)):
        parts=urlsplit(url.rstrip('.,)'))
        # Account/checkout/session links are not public research input.
        if parts.query or parts.fragment or re.search(r'checkout|session|auth|login|account|token|invoice|pay/',parts.path,re.I):continue
        host=official_domain(url.rstrip('.,)'))
        if host and host not in result:result.append(host)
    return result[:2]


def intake_reply(facts,question):
    if facts.get('requested_catalog') or facts.get('public_service_sites'):return None
    if re.search(r'(?:сервис|сайт)[^.!?\n]{0,55}(?:нет|отсутств|не\s+наш[её]л)[^.!?\n]{0,25}каталог|'
                 r'(?:нет|отсутств)[^.!?\n]{0,25}каталог[^.!?\n]{0,45}(?:оформ|оплат)|'
                 r'(?:оформ|оплат)[^.!?\n]{0,40}(?:другой|любой|неизвестный)\s+сервис',question,re.I):
        return _answer('Пришлите сайт и название тарифа. Стоимость уточнит Александр.',
                       'Услуга вне каталога.')
    return None


def _answer(text,reason,sources=()):
    return {'reply':text,'summary':'Запрос услуги вне каталога; окончательное оформление и сумма не подтверждены.',
            'handoff':True,'source_ids':[],'research':{'topic':'none','products':[]},
            'evidence':{'status':'catalog_review','sources':list(sources),'diagnostic':reason,
                        'handoff_reason':'Возможность оформления и окончательную сумму подтверждает владелец.'}}


async def run(service,facts,question,plan,job):
    if facts.get('requested_catalog') or facts.get('catalog_selection', {}).get('mentioned_known_services'):
        return None
    if facts.get('public_service_sites') or re.search(r'оформ|оплат|купить|через\s+(?:вас|нас)|сколько|стоим|цен', question, re.I):
        return _answer('Александр проверит возможность оформления и уточнит стоимость. Укажите нужный тариф.',
                       'Нет подтверждённой позиции в каталоге.')
