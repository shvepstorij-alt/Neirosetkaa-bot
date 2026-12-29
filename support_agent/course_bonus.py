"""Owner-approved course bonus intake. Never grants benefits or creates orders."""
import re


POLICY = {
    'source':'owner_confirmed_2026_11_03',
    'duration':'one_month',
    'service_choices':['ChatGPT','Claude'],
    'eligibility':'manual_owner_check_required',
    'required_field':'course_registration_email',
    'delivery_channel':'same_conversation',
    'plan_tier':'not_confirmed',
    'automatic_grant':False,
}


def named_course(text):
    return bool(re.search(r'завод[а-я]*\s*нейроагент|(?:аи|ай|ai)[ -]*эксперт|ai[ -]*expert',str(text),re.I))


def registration_email_message(text):
    text=str(text)
    has_email=bool(re.search(r'\[email скрыт\]|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}',text))
    account=bool(re.search(r'аккаунт|chat\s*gpt|claude|чат\s*гпт|клод',text,re.I))
    registration=bool(re.search(r'курс|обучени|регистрац',text,re.I))
    return has_email and (not account or registration)


def exited(text):
    text=str(text)
    if re.search(r'не\s+(?:с|из)\s+(?:курса|обучения)|бонус\s+не\s+нуж|вместо\s+бонус',text,re.I):return True
    return bool(re.search(r'(?:хочу|планирую)\s+(?:купить|оплатить)|платн[а-я]*\s+подпис',text,re.I)
                and not re.search(r'бонус|курс|обучени|куратор',text,re.I))


def explicit_choice(text):
    from .catalog_context import _families,_words
    text=str(text)
    choices=list(re.finditer(r'выбираю|выбрал[аи]?|хочу\s+в\s+подарок|пусть\s+будет|остановлюсь\s+на|передумал[аи]?[, ]*',text,re.I))
    if choices:
        part=text[choices[-1].end():]
        if re.search(r'\bне\s*$',text[:choices[-1].start()],re.I) or re.match(r'\s*не\b',part,re.I):
            return True,None
    elif re.fullmatch(r'\s*(?:Claude|Клод|Chat\s*GPT|чат\s*гпт)[.!?\s]*',text,re.I):
        part=text
    else:return False,None
    families=_families(_words(part)) & {'chatgpt','claude'}
    return True,({'chatgpt':'ChatGPT','claude':'Claude'}[next(iter(families))] if len(families)==1 else None)


def introduction(text):
    from .shop_services import bot_learning
    if bot_learning(text):return False
    text=str(text).casefold().replace('ё','е')
    if re.search(r'не\s+(?:с|из)\s+(?:курса|обучения)',text):return False
    named=named_course(text)
    course=bool(re.search(r'курс|обучени|куратор|\bвип\b|\bvip\b',text))  # «ВИП подписка» = курс (25.11.2026)
    benefit=bool(re.search(r'бонус|подар|бесплат|подписк[а-я]*\s+на\s+месяц|полож[а-я]*[^.!?\n]{0,35}месяц',text))
    # Owner 25.11.2026: course clients often skip the course — «как получить бонус», «бонусный тариф», «мне положена подписка».
    bonus_only=bool(re.search(r'бонус|подарочн\w*\s+(?:подписк|тариф|месяц)|положен\w*[^.!?\n]{0,30}(?:подписк|месяц|тариф)'
                              r'|бесплатн\w*\s+(?:месяц|подписк)',text)) and not re.search(r'монет|промокод|реферал|розыгрыш|кэшбэк|кешбэк',text)
    return (named and bool(re.search(r'подписк|бонус|подар|куратор|обучени|курс',text))) or (course and benefit) or bonus_only


def context(current,history):
    """Only course introductions and explicit followups; old topics do not spread."""
    text=str(current or '')
    if exited(text):return None
    direct=introduction(text)
    recent=history[-24:]
    boundaries=[i for i,m in enumerate(recent) if m.get('role')=='client' and exited(m.get('text',''))]
    if boundaries:recent=recent[boundaries[-1]+1:]
    anchors=[i for i,m in enumerate(recent) if m.get('role')=='client' and introduction(m.get('text',''))]
    prior=bool(anchors)
    follow=named_course(text) or bool(re.search(r'бонус|курс|куратор|обучени|выбира|выбрал|выбрала|сравн|отлич|лучше|'
        r'для\s+(?:работы|учебы|кода|документ)|почт|email|\[email скрыт\]|@|'
        r'chat\s*gpt|чат\s*гпт|claude|клод|как\s+(?:это\s+)?оформ|'
        r'что\s+(?:дальше|нужно|потребуется)|сколько\s+стоит',text,re.I))
    from .catalog_context import _families,_words
    if prior and any(m.get('role')=='client' and _families(_words(m.get('text','')))-{'chatgpt','claude'}
                     for m in recent[anchors[-1]+1:]):
        prior=False
    other=_families(_words(text))-{'chatgpt','claude'}
    if not direct and (not prior or not follow or other or re.search(r'теперь\s+(?:друг|не)|вместо\s+бонус|бонус\s+не\s+нуж',text,re.I)):
        return None
    compare=bool(re.search(r'сравн|отлич|лучше|(?:что|какой|помоги)\s+(?:мне\s+)?выбрать|'
                          r'посовету|возможност|функци|блокиров|\bрф\b|росси',text,re.I))
    email=registration_email_message(text)
    email_before=any(m.get('role')=='client' and registration_email_message(m.get('text',''))
                     for m in recent[anchors[-1]:]) if prior else False
    identified=named_course(text) or (prior and any(named_course(m.get('text','')) for m in recent[anchors[-1]:]))
    chosen,selected=explicit_choice(text)
    if not chosen and prior:
        for message in reversed(recent[anchors[-1]:]):
            if message.get('role')!='client':continue
            chosen,selected=explicit_choice(message.get('text',''))
            if chosen:break
    return dict(POLICY,comparison_requested=compare,email_already_provided=email or email_before,
                course_identity='named_program' if identified else 'unconfirmed',selected_service=selected)


def reply(policy):
    if policy.get('course_identity')=='unconfirmed':
        text=('Подскажите, пожалуйста, название курса. Условия бонуса нужно проверить именно по вашей программе. '
              +('Почту повторно отправлять не нужно.' if policy['email_already_provided'] else
                'Пришлите также почту регистрации на курсе, без пароля.'))
    elif policy['comparison_requested']:return None
    elif policy['email_already_provided']:
        choice=policy.get('selected_service')
        text=((f'Понял, вы выбрали {choice}. ' if choice else 'Спасибо! ')
              +'Доступность бонусной подписки проверю вручную по почте регистрации на курсе. '
              +('После проверки согласуем оформление на месяц. ' if choice else
                'После проверки согласуем оформление ChatGPT или Claude на месяц. ')
              +'Повторно отправлять почту не нужно.')
    else:
        text=((f"Понял, вы выбрали {policy['selected_service']}. " if policy.get('selected_service') else '')
              +'По условиям курса предусмотрена бонусная подписка на месяц: ChatGPT или Claude на выбор. '
              'Пришлите сюда почту, на которую регистрировались на курсе, я проверю, доступен ли вам бонус. '
              'Пароль от почты не нужен. Если ещё не определились с сервисом, помогу сравнить их под ваши задачи)')
    needs_owner=bool(policy.get('course_identity')!='unconfirmed' and policy['email_already_provided'])
    result={'reply':text,'summary':'Обращение по бонусу курса. Право на бонус не подтверждено; нужна ручная проверка владельца по почте регистрации. Тариф, выдача и активация не обещаны.',
            'handoff':needs_owner,'source_ids':[],
            'evidence':{'status':'owner_policy','sources':[],
                'handoff_reason':'Бонус курса: доступность проверяет владелец вручную. '+
                    ('В сообщениях есть почта; значение не включено в диагностику.' if policy['email_already_provided'] else 'Нужна почта регистрации на курсе.')}}
    if not needs_owner:
        from .auto_policy import consultation_evidence
        result['evidence']=consultation_evidence(text,'course',owner_action_required=False,
            diagnostic='Этап: сбор сведений по бонусу курса. Задан вопрос о программе или почте регистрации; право на бонус не подтверждено, проверку выполнит владелец после получения данных.')
    return result
