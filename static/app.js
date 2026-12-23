"use strict";
(() => {
  const $ = (s, root=document) => root.querySelector(s);
  const $$ = (s, root=document) => Array.from(root.querySelectorAll(s));
  let toastTimer;
  function notify(msg) {
    const node=$('#toast');
    node.textContent=msg;
    node.hidden=false;
    clearTimeout(toastTimer);
    toastTimer=setTimeout(()=>{node.hidden=true;},4200);
  }
  window.notify=notify;
  document.addEventListener('click',async e=>{
    const button=e.target.closest('button[data-undo]');
    if(!button||button.disabled)return;
    const pk=button.dataset.undo,revision=Number(button.dataset.revision);
    if(!/^[a-f0-9-]{36}$/.test(pk)||!Number.isInteger(revision))return;
    const original=button.innerHTML;
    button.disabled=true;
    button.setAttribute('aria-busy','true');
    button.textContent='Сверяем…';
    try{
      const response=await fetch('/api/runs/'+pk+'/rollback/',{method:'POST',credentials:'same-origin',
        headers:{'Content-Type':'application/json','X-CSRFToken':$('[name=csrfmiddlewaretoken]').value},
        body:JSON.stringify({revision})});
      if(response.status===401){location.assign('/login/');return;}
      const data=await response.json();
      if(response.ok&&/^\/app\/runs\/[a-f0-9-]{36}\/$/.test(data.url))location.assign(data.url);
      else notify(data.error||'Перезагрузите страницу для повторной сверки.');
    }catch{notify('Не удалось начать проверку. Обновите историю запусков.');}
    finally{button.disabled=false;button.removeAttribute('aria-busy');button.innerHTML=original;}
  });
  const closeMenu=() => {
    document.body.classList.remove('menu-open');
    if ($('#shade')) $('#shade').hidden=true;
    $$('[data-menu]').forEach(x=>x.setAttribute('aria-expanded','false'));
  };
  document.addEventListener('keydown',e=>{if(e.key==='Escape')closeMenu();});
  document.addEventListener('click',e=>{
    const target=e.target;
    if (!target.closest('.branch-menu')) $('.branch-menu')?.removeAttribute('open');
    if (target.closest('[data-menu]')) {
      if (document.body.classList.contains('menu-open')) closeMenu();
      else {
        document.body.classList.add('menu-open');
        $('#shade').hidden=false;
        $$('[data-menu]').forEach(b=>b.setAttribute('aria-expanded','true'));
      }
    }
    if (target.id==='shade') closeMenu();
    if (target.closest('[data-close]')) target.closest('dialog')?.close();
    if (target.closest('[data-dismiss]')) target.closest('.notice')?.remove();
    const modal=target.closest('[data-dialog]');
    if(modal)document.getElementById(modal.dataset.dialog)?.showModal();
    const tab=target.closest('[data-tab]');
    if(tab) {
      $$('[data-tab]').forEach(b=>b.setAttribute('aria-pressed',String(tab===b)));
      $$('[data-tabpanel]').forEach(el=>{el.hidden=el.id!==tab.dataset.tab;});
    }
    const tr=target.closest('[data-href]');
    if(tr && !target.closest('a,button,input,select,textarea') && !window.getSelection().toString()) location.assign(tr.dataset.href);
  });
  document.querySelectorAll('dialog').forEach(el=>el.addEventListener('click',e=>{
    if(e.target!==el)return;
    const rect=el.getBoundingClientRect();
    if(e.clientX<rect.left||e.clientX>rect.right||e.clientY<rect.top||e.clientY>rect.bottom)el.close();
  }));
  function confirmAction(msg,fn,label='Подтвердить') {
    const modal=$('#question');
    $('p',modal).textContent=msg;
    const yes=$('[data-yes]',modal);
    yes.textContent=label;
    yes.onclick=()=>{modal.close();yes.onclick=null;fn();};
    modal.showModal();
  }
  window.confirmAction=confirmAction;
  document.addEventListener('submit',e=>{
    const f=e.target;
    if(f.dataset.confirm && f.dataset.approved!=='yes'){
      e.preventDefault();
      const btn=e.submitter;
      confirmAction(f.dataset.confirm,()=>{f.dataset.approved='yes';f.requestSubmit(btn);});
      return;
    }
    if (f.hasAttribute('data-once') || f.dataset.approved) {
      if (f.getAttribute('aria-busy')==='true') {e.preventDefault();return;}
      f.setAttribute('aria-busy','true');
    }
  });
  window.addEventListener('pageshow',()=>{
    $$('form[aria-busy]').forEach(el=>{el.removeAttribute('aria-busy');delete el.dataset.approved;});
  });
  const phone=$('[data-phone]');
  if(phone)phone.addEventListener('blur',()=>{
    let n=phone.value.replace(/\D/g,'');
    if(n.length===10&&n.startsWith('9'))n='7'+n;
    if(n.length===11 && /^[78]/.test(n))phone.value='+7 ('+n.slice(1,4)+') '+n.slice(4,7)+'-'+n.slice(7,9)+'-'+n.slice(9);
  });
  const topup=$('#topup [name=amount]');
  if(topup)topup.addEventListener('input',()=>{
    $('#token-sum').textContent=topup.validity.valid ? Number(topup.value).toLocaleString('ru-RU')+' ₽' : '—';
  });
  const f=$('#upload');
  if(f) {
    const drop=$('#drop'), input=$('#file'), loading=$('#uploading'), error=$('#upload-error');
    const mode=$('#ai-mode'),consent=$('#ai-consent');
    const syncMode=()=>{
      const active=!!mode?.checked;
      if(consent){
        if(!active)consent.checked=false;
        $('#ai-info').hidden=!active;
        consent.disabled=!active;
        mode.setAttribute('aria-expanded',String(active));
      }
      input.accept=active?'.xls,.xlsx,.pdf':'.xls,.xlsx';
      $('#formats').textContent=(active?'XLS, XLSX или PDF до ':'Одна книга XLS или XLSX до ')+f.dataset.limit+' МБ';
      $('#browse').disabled=active&&!consent.checked;
    };
    mode?.addEventListener('change',()=>{error.hidden=true;syncMode();});
    consent?.addEventListener('change',()=>{error.hidden=true;syncMode();});
    window.addEventListener('pageshow',syncMode);
    syncMode();
    let busy=false;
    const fail=(msg,url)=>{
      busy=false; drop.hidden=false;loading.hidden=true;error.hidden=false;input.value='';
      if(mode)mode.closest('.ai-mode').hidden=false;
      error.textContent=msg;
      if(url && /^\/app\/runs\/[a-f0-9-]+\/$/.test(url)){
        const a=document.createElement('a');a.textContent='Подробнее';a.href=url;error.append(a);
      }
    };
    function upload(files){
      if(busy||!files?.length)return;
      if(files.length!==1)return fail('Загрузите один документ за раз.');
      if(mode?.checked&&!consent.checked){consent.focus();return fail('Подтвердите передачу данных внешнему AI-агенту перед загрузкой.');}
      const file=files[0];
      if(/\.pdf$/i.test(file.name)&&!mode?.checked){
        input.value='';
        return fail(mode?'Для PDF включите AI-режим и подтвердите передачу документа.':'PDF доступен при включённом AI-режиме. Загрузите Excel.');
      }
      if(!/\.(?:xlsx?|pdf)$/i.test(file.name))return fail('Выберите XLS, XLSX или PDF для AI-режима.');
      if(!file.size||file.size>Number(f.dataset.limit)*1024*1024)return fail('Пустой или слишком большой файл. Лимит — '+f.dataset.limit+' МБ.');
      busy=true;drop.hidden=true;loading.hidden=false;error.hidden=true;
      if(mode)mode.closest('.ai-mode').hidden=true;
      $('#upload-name').textContent=file.name;
      const progress=$('progress',loading);
      progress.value=0;
      const data=new FormData(f);data.set('file',file);input.value='';
      const req=new XMLHttpRequest();
      req.open('POST',f.action);
      req.timeout=65000;req.responseType='json';
      req.upload.onprogress=e=>{
        if(e.lengthComputable){progress.value=Math.round(e.loaded/e.total*100);$('#upload-status').textContent='Загружено '+progress.value+'%';}
      };
      req.upload.onload=()=>{progress.removeAttribute('value');$('#upload-status').textContent='Проверяем содержимое документа…';};
      req.onerror=req.ontimeout=()=>fail('Потеряно соединение. Проверьте историю перед повторной загрузкой.');
      req.onload=()=>{
        if(req.status===201 && req.response?.url)location.assign(req.response.url);
        else fail(req.response?.error || (req.status===413?'Файл больше '+f.dataset.limit+' МБ.':'Ошибка загрузки. Обновите страницу.'),req.response?.url);
      };
      req.send(data);
    }
    $('#browse').onclick=()=>input.click();
    input.onchange=()=>upload(input.files);
    for(const ev of ['dragover','drop'])document.addEventListener(ev,e=>e.preventDefault());
    for(const ev of ['dragenter','dragover'])drop.addEventListener(ev,e=>{e.preventDefault();drop.classList.add('drag');});
    drop.ondragleave=()=>drop.classList.remove('drag');
    drop.ondrop=e=>{e.preventDefault();drop.classList.remove('drag');upload(e.dataTransfer.files);};
  }
  const demo=$('#demo');
  if(demo){
    const button=$('#demo-run'), text=$('#demo-state'), progress=$('#demo-progress');
    const products=$$('[data-product]');
    const price=products.map(row=>[$(':scope > span',row).textContent,$('strong',row).textContent]);
    const receipt=[['5 шт.','+8 шт.'],['2 шт.','+4 шт.'],['0 шт.','+6 шт.']];
    let mode='price',timer;
    const reset=()=>{
      clearInterval(timer);
      progress.hidden=true;button.disabled=false;
      text.textContent='Пример сверки';
      const stock=mode==='receipt';
      $('#demo-file').textContent=stock?'Накладная № 42.xlsx':'Прайс поставщика.xlsx';
      $('#demo-a').textContent=stock?'Остаток':'Было';
      $('#demo-b').textContent=stock?'Приход':'Стало';
      button.lastChild.textContent=stock?'Показать приёмку':'Показать обновление';
      products.forEach((row,i)=>{
        const [a,b]=(stock?receipt:price)[i];
        $(':scope > span',row).textContent=a;
        $('strong',row).textContent=b;
        row.classList.remove('processed');
      });
    };
    $$('[data-example]').forEach(tab=>tab.onclick=()=>{
      mode=tab.dataset.example;
      $$('[data-example]').forEach(x=>x.setAttribute('aria-pressed',String(tab===x)));
      reset();
    });
    button.onclick=()=>{
      reset();button.disabled=true;progress.hidden=false;progress.value=0;
      let i=0;
      text.textContent='Обработано 0 из 3';
      timer=setInterval(()=>{
        products[i].classList.add('processed');progress.value=++i;
        text.textContent='Обработано '+i+' из 3';
        if(i===3){clearInterval(timer);button.disabled=false;button.lastChild.textContent='Ещё раз';text.textContent='Готово · 3 из 3';}
      },550);
    };
  }
})();
