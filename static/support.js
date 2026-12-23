'use strict';
(()=>{
  const $=s=>document.querySelector(s),root=$('#conversation');
  if(!root||root.dataset.closed==='1')return;
  const staff=root.dataset.operator==='1',feed=$('#chat-feed');
  let stopped=false,clock,active=false;
  async function poll(){
    if(active||stopped||document.hidden)return;
    active=true;
    let delay=7500;
    try{
      const latest=feed.lastElementChild?.dataset.message||'0';
      const r=await fetch('?refresh=1&since='+latest,{headers:{Accept:'application/json'}});
      if(!r.ok||r.redirected){delay=18000;return;}
      const data=await r.json();
      const near=root.getBoundingClientRect().bottom<window.innerHeight+90;
      for(const m of data.messages){
        const item=document.createElement('article'),from=document.createElement('span'),text=document.createElement('div');
        item.dataset.message=m.id;
        item.className=m.assistant?'bot-answer':m.staff===staff?'outgoing':'';
        from.textContent=(m.assistant?'Бот':m.staff===staff?'Вы':m.staff?'Сотрудник':'Пользователь')+' · '+m.time;
        text.textContent=m.body;item.append(from,text);feed.append(item);
      }
      $('#bot-busy').hidden=!data.pending;
      if(staff)$('#handoff').hidden=!data.bot;
      $('#support-person').hidden=data.bot&&!staff;
      if(!data.bot){
        $('#route-name').textContent=data.route==='escalated'?'Обращение передано сотруднику':'Сотрудник поддержки';
        if(!staff)$('#route-note').textContent='Ответ появится здесь.';
      }
      if(data.closed){
        stopped=true;$('#chat-closed').hidden=false;$('#chat-message').hidden=true;$('#support-person').hidden=true;
      }
      if(data.messages.length&&near&&document.activeElement?.tagName!=='TEXTAREA')root.scrollIntoView({block:'end'});
      delay=data.pending?1800:data.bot?12000:6000;
    }catch{delay=12000;}
    finally{
      active=false;clearTimeout(clock);if(!stopped)clock=setTimeout(poll,delay);
    }
  }
  document.addEventListener('visibilitychange',()=>{if(!document.hidden){clearTimeout(clock);poll();}});
  clock=setTimeout(poll,$('#bot-busy').hidden?6500:1500);
})();
