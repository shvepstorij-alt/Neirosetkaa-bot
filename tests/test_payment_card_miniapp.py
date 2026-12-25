"""Offline browser tests. Run with unittest, Node.js and Playwright Chromium.
PC_SHOTS optionally names an output directory. All HTTP requests are intercepted.
"""
import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("node"), "Node.js is required")
class PaymentCardMiniApp(unittest.TestCase):
    def test_browser(self):
        env = os.environ.copy()
        installed = subprocess.run(["node", "-e", "require.resolve('playwright')"],
                                   cwd=ROOT, env=env, capture_output=True)
        if installed.returncode:
            self.skipTest("Install Playwright for Node.js to run the browser suite")
        result = subprocess.run(["node", "-"], input=BROWSER, cwd=ROOT, env=env,
                                encoding="utf8", timeout=240, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


BROWSER = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require('playwright');
const html = fs.readFileSync('shop_webapp.html','utf8');
const shots = process.env.PC_SHOTS;
if (shots) fs.mkdirSync(shots,{recursive:true});
const prices = Object.fromEntries(['issue','topup'].map(k=>[k,[10,20,30,50].map(amount=>({
  amount,price:amount*110+(k==='issue'?190:140)
}))]));
const serviceNames=['ChatGPT','Claude','Canva','Runway','Midjourney','Suno','Gamma'];
const services=serviceNames.map((name,i)=>({
  key:name.toLowerCase(),name,url:i===1?null:i===2?'http://example.test/blocked':'https://example.test/'+i,
  verified:i===5,hint:i===5?'Проверь, что выбран Monthly.':null
}));
const steps={
  issue:[
    ['Активируй код','Вставь код и подтверди свою почту.','root'],
    ['Выбери карту','Выбери Flex Mastercard в долларах.','new'],
    ['Заполни анкету','Укажи весь баланс.\nВведи свои настоящие данные.','new'],
    ['Проверь карту','Сверь остаток на карте.','store']
  ],
  topup:[
    ['Активируй код','Войди под той же почтой. Не создавай новую карту, это дороже.','root'],
    ['Выбери свою карту','Открой Reward Cards и нажми Add или Reload.','store'],
    ['Проверь остаток','Укажи весь баланс и проверь остаток.',null]
  ]
};
for (const k of Object.keys(steps)) steps[k]=steps[k].map(([title,text,url],i)=>({
  key:(k==='issue'?'s':'t')+(i+1),title,text,url
}));
const item=([icon,title,note])=>({icon,title,note});
const texts={
  checked:'26.12.2026',termsVersion:'v1',
  citizenship:'Гражданства РФ и РБ в анкете нет. Можно выбрать оплату по ссылке.',
  need:[
    ['mail','Почта','На неё придёт письмо'],
    ['user','Имя и фамилия','Латиницей, как в документе'],
    ['calendar','Дата рождения','Только с 18 лет'],
    ['globe','Гражданство','Своё настоящее'],
    ['home','Адрес','Свой адрес латиницей'],
    ['phone','Телефон','Свой действующий номер'],
    ['id','Документ','Если Rewarble попросит'],
    ['lock','Заполни анкету на Rewarble','Укажи свои настоящие данные. Мы их не видим и не храним.']
  ].map(item),
  terms:[
    ['card','Карту выпускает Rewarble','После выдачи код невозвратный.'],
    ['calendar','Обслуживание','$2.49 в месяц.'],
    ['globe','Конвертация','До 4.5 % при оплате не в долларах.'],
    ['id','Анкета','Могут попросить документы. Гражданства РФ и РБ в анкете нет.'],
    ['check','До оплаты','Проверь, принимает ли сервис предоплаченные Mastercard и работает ли он в твоей стране.']
  ].map(item)
};
const urls={root:'https://rewarble.com/',new:'https://rewarble.com/cards/new?brand=mastercard',store:'https://rewarble.com/store'};
const payGuide=['Войди в свой аккаунт. Открой тарифы.','Выбери месяц (Monthly), затем тариф.',
  'Введи данные карты, имя и адрес как в анкете.','Сверь итог с налогом и остаток.',
  'Оплати один раз. Отключи автопродление.'];
const states={
  wait_pay:['Счёт ждёт оплаты','Оплати счёт один раз.'],
  preparing:['Оплата получена','Готовим код.'],
  delayed:['Выдача задерживается','Проверяем заказ. Не плати повторно.'],
  review:['Заказ на проверке','Напишем в чат.'],
  refunded:['Возврат','Проверь баланс.'],
  closed:['Счёт закрыт','Можно оформить новый заказ.'],
  done:['Код готов','Продолжи в разделе «Моя карта».']
};
const topics=['Код не принимается','Нет письма','Просят документы','Карта не выпускается',
  'На карте меньше денег','Платёж отклонён','Сайт не открывается','Нет доступа к почте','Карта заморожена']
  .map((title,i)=>({key:String(i),title,text:i===8?'Тест <img src=x onerror=alert(1)>':
    'Скопируй код кнопкой. Проверь почту и баланс Rewarble. Если код уже зачислен, продолжи шаги.'}));
const fields={
  info:[],quote:['kind','amount'],pay:['kind','amount','expPrice','method','consent','termsVersion','checkout_id','useCoins','expCoins'],
  order:['orderId'],my:[],code:['cardId'],step:['cardId','step'],help:[],
  sub_add:['service','price','renewal'],sub_del:['id'],sub_remind:['id','on']
};
const secret='DEMO-XXXX-0000';
const payment='https://pay.example.test/invoice';
async function run(browser,width,theme,style='c',pilot=false){
  const page=await browser.newPage({viewport:{width,height:844},colorScheme:theme,
    reducedMotion:'reduce',serviceWorkers:'block',isMobile:true,hasTouch:true});
  page.setDefaultTimeout(3500);
  const errors=[],requests=[],logs=[],cards=[],history=[],subscriptions=[];
  const count=a=>requests.filter(x=>x.action===a).length;
  let state='wait_pay', fault='', version='v1', last, price, hasCard=false, denied=false;
  let delayCode=false, coins=0;
  const frames=[];
  function mock(action,b){
    assert.ok(Object.hasOwn(fields,action),action);
    assert.deepEqual(Object.keys(b).sort(),['initData',...fields[action]].sort());
    assert.equal(b.initData,'signed-test');
    requests.push({action,...b});
    if(fault===action+'-offline'){fault='';return null;}
    if(action==='info')return {ok:true,embeddedPreview:pilot,texts:{...texts,termsVersion:version},prices,monthly:'2.49',hasCard,services,urls,steps,payGuide};
    if(action==='help')return {ok:true,topics,supportUrl:'https://t.me/helpdesk?text=Order'};
    if(action==='my')return {ok:true,cards,subscriptions,history};
    if(action==='sub_add'){
      assert.equal(typeof b.price,'number');
      assert.match(b.renewal,/^\d{4}-\d\d-\d\d$/);
      subscriptions.push({id:subscriptions.length+1,service:b.service,name:services.find(x=>x.key===b.service)?.name||'Другой сервис',
        price:b.price,renewal:b.renewal,remind:true});
      return {ok:true};
    }
    if(action==='sub_remind'||action==='sub_del'){
      const i=subscriptions.findIndex(s=>s.id===b.id);
      assert.ok(i>=0);
      if(action==='sub_del')subscriptions.splice(i,1);
      else subscriptions[i].remind=b.on;
      return {ok:true};
    }
    if(action==='quote'||action==='pay'){
      assert.ok(b.kind==='issue'||(b.kind==='topup'&&hasCard));
      assert.ok(Number.isInteger(b.amount)&&b.amount>=10&&b.amount<=200);
      if(action==='quote'){
        if(fault==='unavailable'){fault='';return {ok:false,error:'unavailable',msg:'Нет в наличии'};}
        price=b.amount*110+(b.kind==='issue'?190:140);
        return {ok:true,kind:b.kind,amount:b.amount,price,coins};
      }
      assert.equal(b.consent,true);
      assert.equal(b.termsVersion,version);
      assert.equal(b.expPrice,price);
      assert.match(b.checkout_id,/^[a-f0-9-]{36}$/);
      assert.ok(['sbp','card','coins'].includes(b.method));
      assert.equal(b.expCoins,b.useCoins?Math.min(price,coins):0);
      assert.equal(b.method==='coins',b.useCoins&&b.expCoins===price);
      if(fault){
        const error=fault;fault='';
        if(error==='stale')return {ok:false,error,msg:'Цена изменилась',price:++price};
        if(error==='price_changed')return {ok:false,error,price,balance:coins=400,msg:'Баланс изменился'};
        if(error==='consent')version='v2';
        return {ok:false,error,msg:error==='limit'?'Достигнут лимит счетов':'Нужно согласие'};
      }
      const orderId='test-'+(history.length+1);
      history.unshift({orderId,date:'2026-12-26',kind:b.kind,amount:b.amount,price,state});
      last=history[0];
      return {ok:true,orderId,url:b.method==='coins'?null:payment,rest:price-b.expCoins};
    }
    if(action==='order'){
      assert.equal(b.orderId,last.orderId);
      last.state=state;
      const [title,text]=states[state],id=history.length;
      if(state==='done'&&!cards.some(c=>c.id===id))cards.unshift({id,kind:last.kind,amount:last.amount,created:last.date,
        step:'code',activated:false,codeAvailable:true});
      return {ok:true,title,text,state,url:state==='wait_pay'?payment:null,cardId:state==='done'?id:null};
    }
    const c=cards.find(x=>x.id===b.cardId);
    assert.ok(c);
    if(action==='code'){
      assert.ok(!c.activated&&c.codeAvailable);
      if(denied){denied=false;return {ok:false,error:'limit',msg:'Попробуй позже'};}
      return {ok:true,code:secret};
    }
    const keys=['code',...steps[c.kind].map(x=>x.key),'use'];
    assert.equal(b.step,keys[keys.indexOf(c.step)+1]);
    c.step=b.step;c.activated=keys.indexOf(c.step)>1;c.codeAvailable=!c.activated;
    if(c.step==='use')hasCard=true;
    return {ok:true,step:b.step};
  }
  page.on('pageerror',e=>errors.push(e.stack));
  page.on('console',m=>logs.push(m.text()));
  await page.route('**/*',async route=>{
    const req=route.request(),url=new URL(req.url());
    try{
      if(url.origin==='https://rewarble.com'){
        assert.equal(req.method(),'GET');
        assert.equal(req.headers().referer,undefined);
        assert.ok(['/store','/signin','/redeem','/cards/new?brand=mastercard'].includes(url.pathname+url.search));
        frames.push(url.pathname+url.search);
        return route.fulfill({status:url.pathname==='/store'?403:200,contentType:'text/html; charset=utf-8',
          body:'<!doctype html><body style="background:#101023;color:white;font:16px sans-serif;padding:14px"><p>Тестовое окно поставщика</p>'+
            '<input type="text" placeholder="Тест без входа"><script>parent.postMessage({ok:true,step:"use"},"https://shop.test")</script>'});
      }
      if(url.origin!=='https://shop.test')return route.fulfill({body:'',contentType:'text/javascript'});
      if(url.pathname==='/')return route.fulfill({contentType:'text/html; charset=utf-8',
        body:html.replace("PAYMENT_CARD_THEME='c'","PAYMENT_CARD_THEME='"+style+"'")});
      if(/^\/webapp\/assets\/[a-f0-9]+\.webp$/.test(url.pathname))
        return route.fulfill({path:'webapp_assets/'+url.pathname.split('/').pop()});
      if(url.pathname.startsWith('/api/tg/card/')){
        assert.equal(req.method(),'POST');assert.equal(url.search,'');
        assert.equal(req.headers()['content-type'],'application/json');
        const json=mock(url.pathname.split('/').pop(),req.postDataJSON());
        if(delayCode&&url.pathname.endsWith('/code'))await new Promise(resolve=>setTimeout(resolve,300));
        return json?route.fulfill({json,headers:{'Cache-Control':'no-store'}}):route.abort('internetdisconnected');
      }
      return route.fulfill({json:url.pathname==='/api/tg/prices'?{ok:true,visible:true}:{ok:false}});
    }catch(e){errors.push(e.stack);await route.abort();}
  });
  await page.addInitScript(theme=>{
    window.links=[];window.headers=[];window.backgrounds=[];
    window.__CATALOG__={chatgpt:{name:'ChatGPT',plans:[{name:'Plus',price:2300,idx:0}]}};
    window.Telegram={WebApp:{initData:'signed-test',colorScheme:theme,backgroundColor:'#abcdef',
      setHeaderColor:v=>headers.push(v),setBackgroundColor:v=>backgrounds.push(v),
      openLink:u=>links.push(u),openTelegramLink:u=>links.push(u),
      BackButton:{onClick:f=>window.tgBack=f,offClick:f=>{if(window.tgBack===f)window.tgBack=null},
        show:()=>window.shown=true,hide:()=>window.shown=false}}};
    Object.defineProperty(navigator,'clipboard',{value:{writeText:async t=>{window.copied=t}}});
  },theme);
  const pc=page.locator('.pc');
  const btn=name=>pc.getByRole('button',{name,exact:typeof name==='string'});
  const tap=name=>btn(name).first().click();
  const see=text=>pc.getByText(text,{exact:false}).first().waitFor();
  const back=()=>page.evaluate(()=>window.tgBack());
  const currentLink=()=>page.evaluate(()=>window.links.at(-1));
  const shot=async name=>{
    const issues=await pc.evaluate(el=>[
      document.documentElement.scrollWidth-innerWidth,
      ...[...el.querySelectorAll('button')].filter(b=>b.getClientRects().length&&(b.offsetWidth<44||b.offsetHeight<44)).map(b=>b.textContent)
    ]);
    assert.deepEqual(issues,[0],name+' '+JSON.stringify(issues));
    assert.deepEqual(errors,[]);
    if(shots){
      await page.mouse.move(0,0);
      await page.screenshot({path:shots+'/pc-'+width+'-'+theme+'-'+name+'.png',fullPage:true,animations:'disabled'});
    }
  };
  try{
    await page.goto('https://shop.test/?open=payment_card');
    await see('Сколько нужно');
    await pc.locator('img').evaluate(img=>img.decode());
    await page.locator('#nk-splash').waitFor({state:'detached'});
    assert.equal(await btn('Пополнить').isDisabled(),true);
    assert.equal(await page.evaluate(()=>window.shown),true);
    if(pilot){
      const inside=pc.frameLocator('iframe').locator('input');
      const frame=pc.locator('iframe');
      await shot('pilot-home');
      await tap(/Проверить окно карты/);await see('Только для администратора');await shot('pilot');
      for(const name of ['Проверить мою карту','Войти по почте','Открыть форму активации']){
        await tap(name);await inside.waitFor();
        assert.equal(await frame.getAttribute('sandbox'),'allow-forms allow-scripts allow-same-origin');
        assert.equal(await frame.getAttribute('referrerpolicy'),'no-referrer');
        assert.equal(count('step')+count('pay')+count('code'),0);
        if(name==='Войти по почте')await back();else await tap('Закрыть окно');
        assert.equal(await frame.count(),0);
      }
      assert.deepEqual(frames,['/store','/signin','/redeem']);
      await back();
      for(const kind of ['issue','topup']){
        const id=cards.length+1;
        cards.unshift({id,kind,amount:10,created:'2026-12-26',step:'code',activated:false,codeAvailable:true});
        if(kind==='topup')await back();
        await tap('Моя карта');
        await tap('Продолжить');await see(secret);await tap('Скопировать код');
        await tap('Продолжить в приложении');await inside.fill('same-form');
        assert.equal(await inside.inputValue(),'same-form');
        assert.equal(frames.at(-1),'/redeem');
        assert.equal(await page.evaluate(s=>document.documentElement.outerHTML.includes(s),secret),false);
        const initial=count('step'),loads=frames.length;
        await pc.locator('summary').click();
        await shot('pilot-'+kind);await pc.locator('summary').click();
        assert.equal(count('step'),initial);
        for(const [i,s] of steps[kind].entries()){
          await see(s.title);
          assert.equal(await inside.inputValue(),'same-form');
          assert.equal(count('step'),initial+i);
          assert.equal(frames.length,loads);
          await pc.locator('.portal .cta').click();
        }
        await see('История');
        assert.equal(cards[0].step,'use');
        assert.equal(await frame.count(),0);
      }
      assert.equal(count('pay'),0);
      assert.deepEqual(await page.evaluate(()=>window.links),[]);
      assert.deepEqual(errors,[]);
      return;
    }
    assert.equal(await btn(/Проверить окно карты/).count(),0);
    await shot(style==='c'?'home':'theme-'+style);
    if(style!=='c')return;
    assert.deepEqual(await page.evaluate(()=>[headers.at(-1),backgrounds.at(-1)]),['#ffcb2e','#ffcb2e']);
    await back();
    assert.deepEqual(await page.evaluate(()=>[headers.at(-1),backgrounds.at(-1),shown,tgBack]),
      [theme==='dark'?'#19112e':'#f0edff','#abcdef',false,null]);
    fault='info-offline';
    await page.locator('.product[data-key=payment_card]').click();
    await see('Нет связи');await tap('Повторить');await see('Сколько нужно');
    await page.keyboard.press('Tab');
    assert.ok(await pc.locator(':focus-visible').count());
    await tap('Цены и условия');await see('Конвертация');await shot('terms');await back();
    await tap('Моя карта');await see('Пока нет заказов');await back();
    await tap('Своя сумма');
    for(const value of ['9','201','1.5']){
      await pc.locator('input').fill(value);await tap('Узнать цену');await see('целое число');
    }
    assert.equal(count('quote'),0);
    await pc.locator('input').fill('200');fault='unavailable';
    await tap('Узнать цену');await see('Нет в наличии');await shot('unavailable');await back();
    await pc.locator('input').fill('200');
    fault='quote-offline';await tap('Узнать цену');await see('Нет связи');await shot('offline');
    await tap('Повторить');await see('Что понадобится');await back();await back();
    await tap('Рассчитать');await tap('$10');await see('Новая карта · $11');await back();
    await tap(/^\$10/);
    const consent=async ()=>{
      const ck=pc.getByRole('checkbox');
      await ck.waitFor();
      assert.ok(await btn('Дальше').isDisabled());
      assert.equal(await ck.getAttribute('aria-checked'),'false');
      for(const t of texts.need)await see(t.title);
      await see('предоплаченные Mastercard');
      await ck.click();await tap('Дальше');await see('Проверка заказа');
    };
    await see('Что понадобится');await shot('need');
    await tap('Оплата по ссылке');await see('ChatGPT');await back();
    await consent();
    await shot('checkout');
    fault='stale';await tap('Оплатить по СБП');await see('Цена изменилась');await shot('stale');
    fault='consent';await tap('Оплатить по СБП');await see('Условия обновились');await shot('consent');
    await consent();
    fault='limit';await tap('Картой РФ');await see('Достигнут лимит');await shot('limit');
    await tap('К выбору суммы');coins=5000;await tap(/^\$10/);await consent();await shot('coins-full');
    fault='price_changed';await tap(/^Оплатить монетками/);await see('Баланс монеток изменился');await shot('coins-mixed');
    fault='limit';await tap(/^400 монеток \+ СБП/);await see('Достигнут лимит');
    assert.equal(requests.at(-1).method,'sbp');assert.equal(requests.at(-1).expCoins,400);
    coins=0;await tap('К выбору суммы');await tap(/^\$10/);await consent();
    assert.equal(await pc.getByText('монет').count(),0);
    fault='pay-offline';await tap('Оплатить по СБП');await see('Нет связи');
    const checkout=requests.at(-1).checkout_id;
    await btn('Повторить').evaluate(b=>{b.click();b.click();});
    await see(states.wait_pay[0]);
    assert.equal(count('pay'),7);
    assert.equal(requests.filter(r=>r.action==='pay').at(-1).checkout_id,checkout);
    assert.equal(await currentLink(),payment);
    await shot('wait_pay');
    await tap('Открыть счёт');assert.equal(await currentLink(),payment);
    state='preparing';
    await pc.getByText(states.preparing[0]).waitFor({timeout:6500});
    await shot(state);
    for(state of ['delayed','review','refunded','closed','done']){
      if(['closed','done'].includes(state)){
        await tap('Моя карта');await see('История');
        await pc.locator('button.row').first().click();
      }else await tap('Обновить статус');
      await see(states[state][0]);await shot(state);
    }
    const noSecret=async()=>{
      assert.ok(await page.evaluate(secret=>![location.href,document.documentElement.outerHTML,
        JSON.stringify(localStorage),JSON.stringify(sessionStorage)].some(s=>s.includes(secret)),secret));
      assert.ok(!JSON.stringify([logs,requests]).includes(secret));
    };
    async function guide(kind){
      await tap('Продолжить');
      await see(secret);await shot(kind+'-code');
      assert.equal(await btn('Продолжить в приложении').count(),0);
      await tap('Скопировать код');await see('Код скопирован');
      assert.equal(await page.evaluate(()=>window.copied),secret);
      await tap('Не получается');await see('Написать в поддержку');await noSecret();
      assert.equal(await pc.locator('details').count(),9);
      await pc.locator('summary').last().click();await see('<img src=x');
      assert.equal(await pc.locator('img').count(),0);
      await pc.locator('summary').last().click();
      await pc.locator('summary').first().click();
      await shot('help');
      await tap('Написать в поддержку');
      assert.ok(new URL(await currentLink()).searchParams.get('text').includes(last.orderId));
      await back();await see(secret);
      if(kind==='issue'){
        await tap('Моя карта');await see('Показать код');await noSecret();
        delayCode=true;
        await Promise.all([page.waitForRequest('**/api/tg/card/code'),tap('Показать код')]);
        await back();await see('История');await page.waitForTimeout(350);await noSecret();
        delayCode=false;
        denied=true;await tap('Показать код');await see('Попробуй позже');await tap('Повторить');await see(secret);
        await page.evaluate(()=>{
          navigator.clipboard.writeText=()=>Promise.reject();
          document.execCommand=cmd=>cmd==='copy';
        });
        await tap('Скопировать код');await see('Код скопирован');
        await page.evaluate(()=>navigator.clipboard.writeText=async t=>{window.copied=t});
      }
      for(const s of steps[kind]){
        await see(s.title);
        if(s.url){await tap('Открыть Rewarble');assert.equal(await currentLink(),urls[s.url]);}
        else assert.equal(await btn('Открыть Rewarble').count(),0);
        if(s.key.endsWith('1'))await tap('Код активирован');
        else {await noSecret();await shot(s.key);await tap('Готово, дальше');}
      }
      await see('Что оплачиваем');await noSecret();
    }
    await guide('issue');
    await shot('services');await tap('Claude');await see('Войди в свой аккаунт');
    assert.equal(await btn('Открыть сайт').count(),0);
    await back();
    await tap('Canva');await see('Войди в свой аккаунт');
    assert.equal(await btn('Открыть сайт').count(),0);await back();
    const link=services[0].url;
    await tap('ChatGPT');await tap('Открыть сайт');assert.equal(await currentLink(),link);await back();
    await tap('Дальше →');await tap('Suno');await see('Оплата проверена');await see('Проверь, что выбран Monthly.');
    await tap('Открыть сайт');assert.equal(await currentLink(),services[5].url);
    await back();await tap('Другой сервис');await see('Сервис сам решает');
    assert.equal(await btn('Открыть сайт').count(),0);await shot('guide');
    await tap('Моя карта');await see('Добавить подписку');
    for(const name of ['ChatGPT','Claude']){
      await tap('Добавить подписку');
      await pc.locator('select').selectOption({label:name});
      await pc.locator('input[type=text]').fill('10,00');
      await pc.locator('input[type=date]').fill(await page.evaluate(()=>{
        const d=new Date();d.setDate(d.getDate()+3);
        return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,10);
      }));
      await tap('Сохранить');await see(name+' · $10');
    }
    await see('Пополнение обойдётся');await shot('my');
    await tap('Не напоминать');await see('Без напоминания');await tap('Напоминать');await see('Не напоминать');
    await tap('Удалить подписку');await tap('Удалить');await see('Claude · $10');
    assert.equal(subscriptions.length,1);
    await tap('Пополнить');await see('На сколько пополнить');await shot('topup');
    await tap('Рассчитать');await pc.locator('input').fill('10');await see('Пополнение · $13');
    await shot('calculator');await back();await back();
    await tap('Пополнить на $13');await see('Пополнение · $13');await consent();
    state='wait_pay';await tap('Картой РФ');await see(states.wait_pay[0]);
    const before=count('order');
    await tap('Моя карта');await see('История');
    await page.waitForTimeout(4200);
    assert.equal(count('order'),before);
    state='done';await pc.locator('button.row').first().click();await see(states.done[0]);
    await guide('topup');
    await tap('Моя карта');await see('История');await see('Пополнение обойдётся');await shot('history');
    assert.equal(await btn('Показать код').count(),0);
    assert.equal(count('step'),9);
    await tap('Главное меню');await noSecret();
    assert.deepEqual(errors,[]);
    console.log(width,theme,'OK');
  }catch(e){
    console.error(width,theme,style,errors,(await page.locator('body').innerText()).slice(0,1200));
    throw e;
  }finally{await page.close();}
}
(async()=>{
  const browser=await chromium.launch({executablePath:process.env.PW_CHROMIUM||undefined});
  try{
    await Promise.all([run(browser,360,'light','c',true),run(browser,390,'dark','c',true)]);
    for(const width of [360,390])await Promise.all(['light','dark'].map(theme=>run(browser,width,theme)));
    for(const style of ['a','b'])await run(browser,360,'light',style);
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
"""


if __name__ == "__main__":
    unittest.main()

