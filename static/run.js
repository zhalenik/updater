"use strict";
(() => {
  const $=(selector,root=document)=>root.querySelector(selector);
  const $$=(selector,root=document)=>Array.from(root.querySelectorAll(selector));
  const root=$('#job');
  if(!root)return;
  const url='/api/runs/'+root.dataset.job+'/';
  const stock=root.dataset.kind==='receipt',undo=root.dataset.kind==='rollback';
  const csrf=$('[name=csrfmiddlewaretoken]').value;
  const main=$('#run-main'),head=$('#head-actions'),bar=$('#actionbar'),list=$('#list'),err=$('#run-error');
  const input=$('#query'),groups={matched:'Совпали',check:'Спорные',missing:'Не найдены',new:'К созданию',error:'Ошибки',same:'Без изменений',filtered:'Без повышения'};
  const methods={barcode:'Штрихкод',sku:'Артикул',title:'Название',manual:'Вручную',conflict:'Конфликт',similar:'Похожее название',catalog:'По ID',ai:'AI-подбор'};
  const results={ok:'Готово',unknown:'Сверить',created_only:'Карточка создана',failed:'Ошибка',skipped:'Пропущено',inflight:'Обработка',pending:'Ожидает',created:'Создано'};
  const fields={sku:'Артикул',barcode:'Штрихкод',title:'Название',retail:'Цена продажи',buy:stock?'Цена закупки':'Себестоимость',qty:'Количество',comment:'Комментарий',critical_amount:'Критичный остаток',desired_amount:'Желаемый остаток',new_title:'Новое название',new_sku:'Новый артикул',new_barcode:'Новый штрихкод'};
  const attributes=['title','sku','barcode','comment','critical_amount','desired_amount'];
  const hasColumn=k=>Object.values(d.selection||{}).some(s=>s.mapping[k]!=null||s.mapping['new_'+k]!=null);
  const fromFile=(src,k)=>src['new_'+k]??src[k];
  const checkedFields=()=>d.fields.filter(k=>hasColumn(k)||k==='retail'&&['markup','margin'].includes(d.pricing.source));
  const fieldLabel=()=>checkedFields().map(k=>fields[k]).join(', ');
  const cardChanges=r=>attributes.filter(k=>r.after[k]!=null).map(k=>'<div class="field-change"><small>'+fields[k]+'</small><span class="was">'+E(r.before[k]||'—')+'</span><b class="to">'+E(r.after[k])+'</b></div>').join('');
  const E=v=>String(v??'').replace(/[&<>"']/g,x=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[x]));
  const icon=(name,size=17)=>'<svg width="'+size+'" height="'+size+'" class="icon" aria-hidden="true"><use href="#i-'+name+'"></use></svg>';
  const nfmt=new Intl.NumberFormat('ru-RU',{maximumFractionDigits:3});
  const fmt=v=>v==null||v===''?'—':Number.isFinite(Number(v))?nfmt.format(Number(v)):E(v);
  const plural=new Intl.PluralRules('ru');
  const labelCount=(n,one,few,many)=>fmt(n)+' '+({one,few}[plural.select(n)]||many);
  const lineCount=n=>labelCount(n,'строка','строки','строк');
  const receiptSum=()=>{
    const [whole,cents]=d.amount.split('.');
    return new Intl.NumberFormat('ru-RU').format(BigInt(whole))+(cents==='00'?'':','+cents)+' ₽';
  };
  const money=v=>v==null||v===''?'—':fmt(v)+' ₽';
  const rowcodes=v=>[v.sku&&'Арт. '+E(v.sku),v.barcode&&E(v.barcode)].filter(Boolean).join(' · ');
  const action=(act,label,classes='',attrs='')=>'<button type="button" class="btn '+classes+'" data-action="'+act+'" '+attrs+'>'+label+'</button>';
  const row=(k,v)=>'<div class="pair"><span>'+k+'</span><b>'+v+'</b></div>';
  const close='<button type="button" class="plain" data-close aria-label="Закрыть">'+icon('close',21)+'</button>';
  const dialogTitle=t=>'<div class="dialog-top"><h2>'+t+'</h2>'+close+'</div>';
  const errorBox='<div class="notice error dialog-error" role="alert" hidden></div>';
  const mapBtn=()=>action('mapping',icon('tune')+'Столбцы');
  const empty=msg=>'<div class="panel empty small-empty">'+icon('search',25)+'<b>'+msg+'</b></div>';
  let d={},page=1,group='',query='',timeout,pollTimer,seq=0,busy=false;
  async function fetchJSON(path,body) {
    const res=await fetch(url+path,{method:body?'POST':'GET',credentials:'same-origin',cache:'no-store',
      headers:body?{'Content-Type':'application/json','X-CSRFToken':csrf}:{},body:body?JSON.stringify(body):undefined});
    let data;
    try{data=await res.json();}catch{throw new Error('Сервис не ответил. Обновите страницу для проверки результата.');}
    if(!res.ok){
      if(res.status===401){location.assign('/login/');throw new Error('Сеанс истёк.');}
      const ex=new Error(data.error||'Запрос не выполнен.'); ex.status=res.status;throw ex;
    }
    return data;
  }
  function showError(msg,dlg) {
    const slot=(dlg?.open?$('.dialog-error',dlg):null)||err;
    slot.hidden=false;slot.textContent=msg;slot.scrollIntoView({block:'nearest'});
  }
  function reset(){page=1;group='';query='';input.value='';}
  function later(ms=1300) {
    clearTimeout(pollTimer);
    pollTimer=setTimeout(()=>load(true),document.hidden?Math.max(ms,6000):ms);
  }
  async function load(light=false){
    clearTimeout(pollTimer);
    const ticket=++seq;
    try{
      const data=await fetchJSON('?'+new URLSearchParams({page,group,q:query,light:light?'1':'0'}));
      if(ticket!==seq)return;
      if(light && (data.finished||data.state==='review')){reset();return load();}
      d=data;
      err.hidden=true;
      render();
      if(!d.finished&&d.state!=='review')later();
    }catch(e){
      if(ticket!==seq)return;
      showError(e.message);
      if(!e.status||e.status>=500)later(4500);
    }
  }
  async function change(path,body,dlg,onSuccess) {
    if(busy)return;
    busy=true;seq++;clearTimeout(pollTimer);
    (dlg||root).setAttribute('aria-busy','true');
    try{
      await fetchJSON(path+'/',{...body,revision:d.revision});
      if(dlg?.open)dlg.close();
      if(onSuccess)onSuccess();
      await load();
    }catch(e){
      if(e.status===409){
        dlg?.close();
        await load();
      }
      showError(e.message,dlg);
      if(!e.status)later(2600);
    }finally{
      busy=false;(dlg||root).removeAttribute('aria-busy');
    }
  }
  function render(){
    list.hidden=true;bar.hidden=true;bar.innerHTML='';head.innerHTML='';
    root.classList.toggle('review-page',d.state==='review');
    if(d.state==='review'){if(undo)undoSummary();else review();return;}
    if(d.finished){protocol();return;}
    const running=d.started;
    const percent=d.progress||0;
    const title=running?(undo?'Восстанавливаем товары':stock?'Принимаем товары':'Обновляем товары'):d.state==='queued'?'Запуск в очереди':'Сверяем товары';
    if(!d.stopping&&!d.submitting)head.innerHTML=action('cancel',running?'Остановить':'Отменить');
    const info=running?'<div class="run-numbers">'+row('Выполнено',fmt(d.ok))+row('Ошибки',fmt(d.failed))+row('Осталось',fmt(Math.max(0,d.total-d.processed)))+'</div>':'';
    const recent=(d.recent||[]).map(r=>'<div class="recent-line"><span class="pill '+E(r.state)+'">'+E(results[r.state])+'</span><b>'+E(r.title)+'</b><small>'+E(r.note)+'</small></div>').join('');
    main.innerHTML='<section class="panel live"><div class="live-head"><span class="spinner"></span><h2>'+(d.stopping?'Останавливаем…':title)+'</h2><strong>'+(running?percent+'%':'')+'</strong></div>'+
      '<p aria-live="polite">'+E(d.message)+'</p><progress aria-label="Выполнение" max="100" '+(running?'value="'+percent+'"':'')+'></progress>'+
      (running?'<p class="small">Обработано позиций — '+fmt(d.processed)+' из '+fmt(d.total)+'</p>':'')+info+
      '<div class="safe">'+icon('info')+(d.stopping?'Новые запросы на изменение отправлять не будем. Проверим результат уже отправленного запроса и сохраним протокол.':'Страницу можно закрыть. Запуск продолжится, результат будет в истории.')+'</div></section>'+
      (recent?'<section class="section"><h2>Последние действия</h2><div class="panel recent-lines">'+recent+'</div></section>':'');
  }
  const normalized=()=>['ready','local'].includes(d.ai);
  function aiSummary(){
    if(d.ai==='fallback')return '<div class="notice warn mapping-note">'+icon('info')+'<span>'+E(d.notes[0])+'</span></div>';
    if(!normalized())return '';
    const insufficient=d.charge>d.available;
    const message=d.ai==='local'?E(d.notes[0]):'Токенов за выбранные позиции — '+fmt(d.charge)+' из '+fmt(d.available)+' доступных.';
    return '<div class="ai-summary"><div class="grow"><b>AI агент</b><small>'+message+'</small></div><div class="actions">'+
      action('clean',icon('sheet',16)+'Таблица AI','tiny')+'<a class="btn tiny" href="/app/runs/'+d.id+'/clean/">'+icon('download',16)+'TXT</a>'+
      (!d.pdf?action('regular','Перейти к Excel','plain'):'')+'</div></div>'+
      (insufficient?'<div class="notice warn mapping-note">'+icon('alert')+'<span>Выберите меньше товаров или пополните баланс. Не хватает токенов — '+fmt(d.charge-d.available)+'.</span><a class="btn" target="_blank" rel="noopener" href="/app/billing/#tokens">Пополнить</a>'+action('reload','Проверить баланс','plain')+'</div>':'');
  }
  function review(){
    const showFields=!stock&&!d.indexed;
    head.innerHTML=(d.indexed?'':action('source',icon('sheet')+'Исходник')+mapBtn())+
      (showFields?action('fields',icon('checkcircle')+'Что обновлять'):'')+
      action('pricing',icon('price')+'Цена продажи')+action('cancel','Отменить','ghost danger');
    const count=k=>d.stats[k]?.count||0;
    const warn=count('check')+count('error');
    const creates=d.stats.new?.selected||0;
    const store=stock?'<div class="warehouse-card panel">'+icon('warehouse',22)+'<div class="grow"><b>'+
      E(d.warehouse_name||'Склад не выбран')+'</b><small>'+(d.invoice?'Накладная № '+E(d.invoice):'Укажите склад и номер накладной')+
      '</small></div>'+action('warehouse',d.warehouse?'Изменить':'Выбрать склад',d.warehouse?'':'primary')+'</div>':'';
    const summary=[['matched','Совпали',count('matched'),'green','checkcircle'],['attention','Проверить',warn,'amber','search'],
      ['missing','Не найдены',count('missing'),'slate','link'],stock?['new','К созданию',count('new'),'blue','plus']:d.pricing.only_up?['filtered','Без повышения',count('filtered'),'blue','filter']:['same','Без изменений',count('same'),'blue','swap']];
    const mustChoose=showFields&&!checkedFields().length;
    const fieldInfo=showFields?(mustChoose?'<div class="notice warn mapping-note">'+icon('alert',20)+'<span><b>Выберите, что обновлять</b>Из файла можно перенести коды, название и другие поля без изменения цен.</span>'+action('fields','Выбрать поля')+'</div>':'<div class="write-summary"><b>Обновляем</b> '+E(fieldLabel())+'</div>'):'';
    main.innerHTML=aiSummary()+fieldInfo+(d.needs_mapping?'<div class="notice warn mapping-note">'+icon('alert',20)+'<span><b>Проверьте столбцы</b>Есть неоднозначные поля. Подтвердите выбор перед запуском.</span>'+action('mapping','Проверить')+'</div>':'')+store+
      (d.pricing.source?'<button type="button" class="rule-chip" data-action="pricing">'+icon('price')+'<span>'+(stock?'Новые карточки':'Цена продажи')+' · '+E(d.pricing_label)+'</span>'+icon('edit',15)+'</button>':'')+
      '<div class="metrics stats">'+summary.map(([k,label,n,tone,ico])=>'<button class="panel '+(group===k?'marked':'')+'" data-filter="'+k+'"><span class="tile '+tone+'">'+icon(ico,20)+'</span><div><span>'+label+'</span><strong>'+fmt(n)+'</strong></div></button>').join('')+'</div>'+
      '<details class="notes"><summary>'+icon('info',17)+' '+(d.indexed?'Как рассчитаны цены':'Как прочитан файл')+' · '+lineCount(d.total)+' '+icon('down',15)+'</summary>'+
      Object.entries(d.indexed?{}:d.selection).map(([i,s])=>{
        const tab=d.options.sheets[Number(i)];
        return '<p><b>'+E(tab.name)+'</b> · '+(s.header?'шапка до строки '+s.header:'без шапки')+'</p>'+
        '<div class="field-chips">'+Object.entries(s.mapping).map(([f,c])=>'<span>'+E(fields[f])+' · '+E(tab.columns.find(x=>x.value===c)?.letter)+'</span>').join('')+'</div>';
      }).join('')+'<ul>'+d.notes.map(n=>'<li>'+E(n)+'</li>').join('')+'</ul><small>В каталоге '+labelCount(d.catalog_count,'товар','товара','товаров')+'. Черновик доступен до '+E(d.expires)+' МСК.</small></details>';
    if(!d.total){
      main.innerHTML+='<div class="empty panel"><h2>Не удалось выделить позиции</h2><p>Проверьте лист, строку заголовков и соответствие столбцов.</p>'+mapBtn()+'</div>';
      return;
    }
    renderList();
    bar.hidden=false;
    const requireWarehouse=stock&&(!d.warehouse||!d.invoice);
    bar.innerHTML='<div><b>Выбрано '+fmt(d.selected)+' из '+fmt(d.total)+'</b><small>'+(stock?receiptSum()+' · Новых — '+fmt(creates):'Остальные строки будут пропущены')+'</small></div>'+
       (warn?'<button data-filter="attention" class="plain warning-link">'+icon('alert',16)+' Проверить '+fmt(warn)+'</button>':'')+
       (mustChoose?action('fields','Выбрать поля '+icon('right'),'primary'):d.needs_mapping?action('mapping','Подтвердить столбцы '+icon('right'),'primary'):requireWarehouse?action('warehouse','Склад и накладная '+icon('right'),'primary'):
       action('approve',(stock?'К приёмке':'К обновлению')+' '+icon('right'),'primary',d.selected&&!(d.charge>d.available)?'':'disabled'));
  }
  function undoSummary(){
    const u=d.rollback;
    const conflicts=d.stats.error?.count||0,already=d.stats.same?.count||0;
    const blocked=conflicts>0||d.selected!==d.total||!d.total;
    head.innerHTML=action('cancel','Отменить откат','ghost')+action('recheck',icon('refresh')+'Сверить заново');
    const info=u.receipt?
      (u.removed?'Документ уже отменён. Сверим остатки и завершим удаление созданных карточек.':
        'Отменим приход по накладной № '+E(d.invoice)+' на склад «'+E(d.warehouse_name)+'». Документ № '+E(d.document)+' будет удалён из YCLIENTS.') :
      'Вернём только те поля, которые менялись в исходной операции. Другие данные останутся прежними.';
    const scope=u.original_total>d.total?'<p>Подтверждённых позиций — '+fmt(d.total)+' из '+fmt(u.original_total)+'. Пропущенные и неподтверждённые записи не затрагиваются.</p>':'';
    const extra=u.source_uncertain?'<div class="notice warn">'+icon('alert')+'Сначала сверьте неподтверждённые изменения в YCLIENTS. Они не входят в этот откат.</div>':'';
    const remove=u.created?'<div class="notice warn">'+icon('alert')+'<span><b>При приёмке создано карточек — '+fmt(u.created)+'</b>После отмены прихода удалим только созданные тогда карточки. Изменённые и использованные товары блокируют откат.</span></div>':'';
    const title=blocked?'Есть расхождения':already===d.total?'Значения уже восстановлены':'Проверьте весь список';
    const status=blocked?'Изменений не будет, пока есть расхождения. Проверьте товары в YCLIENTS и повторите сверку.':already===d.total?'Проверим итог ещё раз и сохраним протокол без повторной записи.':info;
    main.innerHTML='<section class="panel summary undo-summary"><i class="tile '+(blocked?'amber':'blue')+'">'+icon(blocked?'alert':'undo',24)+'</i>'+
      '<div class="grow"><h2>'+title+'</h2><p>'+status+'</p>'+scope+
      '<small>Поиск и фильтры меняют только вид таблицы. Сверка доступна до '+E(d.expires)+' МСК.</small></div>'+
      '<div class="summary-result"><b>'+fmt(d.total)+'</b><small>всего в списке</small></div></section>'+extra+remove;
    renderList();
    bar.hidden=false;
    const label=blocked?'Расхождений — '+fmt(conflicts):'Весь список · '+fmt(d.total);
    bar.innerHTML='<div><b>'+label+'</b><small>'+(blocked?'Откат приостановлен':already?'Уже восстановлено — '+fmt(already):'Без списания токенов')+'</small></div>'+
      (blocked?action('issues',group==='error'?'Показать все':'К расхождениям','primary'):
        action('confirm-undo',(already===d.total?'Проверить итог':'К откату')+' '+icon('right'),'primary'));
  }
  function undoRow(r){
    const pre=d.state==='review',issue=r.group==='error',same=r.group==='same',u=d.rollback;
    const state=pre?(issue?'error':same?'same':'ok'):r.state;
    const label=pre?(issue?'Расхождение':same?'Восстановлено':'Сверено'):(results[r.state]||r.state);
    const item='<td class="item"><small>'+E(r.sheet)+' · '+fmt(r.row)+'</small><b>'+E(r.title)+'</b><small>'+rowcodes(r.source)+(r.good?' · № '+r.good:'')+'</small></td>';
    const value=(key,v)=>{
      if(v==null)return '—';
      if(v==='')return '<span class="muted">Пусто</span>';
      if(['retail','buy'].includes(key))return money(v);
      return ['qty','critical_amount','desired_amount'].includes(key)?fmt(v):E(v);
    };
    const expected=(key,after)=>{
      const reference=r.source?.expected;
      return pre&&issue&&!after&&reference&&Object.hasOwn(reference,key)?
        '<small class="protocol-value">По протоколу <strong>'+value(key,reference[key])+'</strong></small>':'';
    };
    const cell=(data,title,after=false)=>{
      let html='';
      if(u.receipt){
        if(after&&(data.remove||data.removed))html=pre&&!same?'<b>Карточка будет удалена</b>':'<b>Карточка удалена</b>';
        else if(data.qty!=null)html=fmt(data.qty)+(r.before.unit?' '+E(r.before.unit):'')+expected('qty',after);
      }else{
        html=Object.keys(r.after).filter(k=>fields[k]&&Object.prototype.hasOwnProperty.call(data,k)).map(k=>
          '<div class="undo-value"><small>'+E(fields[k])+'</small><span>'+value(k,data[k])+'</span>'+expected(k,after)+'</div>').join('');
      }
      return '<td data-label="'+title+'">'+(html||'—')+'</td>';
    };
    const current=cell(r.before,pre?'Сейчас':'Было');
    const next=cell(pre?r.after:r.observed,pre?'После отката':'Стало',true);
    return '<tr>'+item+current+next+'<td class="match"><span class="pill '+E(state)+'">'+E(label)+'</span><small>'+E(r.note)+'</small></td></tr>';
  }
  function confirmUndo(){
    if(d.state!=='review'||d.total!==d.selected||d.stats.error?.count||!d.total)return;
    const dlg=$('#approve'),u=d.rollback;
    const allSame=d.stats.same?.count===d.total;
    const title=allSame?'Завершить сверку?':u.receipt?'Откатить приёмку?':'Откатить обновление?';
    const details=u.receipt?row('Склад',E(d.warehouse_name))+row('Накладная',E(d.invoice))+row('Документ YCLIENTS','№ '+E(d.document))+
      row('Созданных карточек',fmt(u.created)):'';
    const msg=allSame?'Проверим все позиции повторно. Изменять значения не потребуется.':
        u.receipt?((u.removed?'Документ уже отменён.':'Удалим документ прихода в YCLIENTS и проверим остатки.')+
        (u.created?' Созданные при этой приёмке карточки будут удалены.':' Карточки товаров сохранятся.')):
        'Вернём прежние значения для всего списка, включая строки за пределами текущего фильтра. Если до начала записи обнаружатся расхождения, откат остановится.';
    const verify=u.receipt?'<label>Введите номер документа '+E(d.document)+'<input required name="document" autocomplete="off" inputmode="numeric" maxlength="32" placeholder="Номер документа YCLIENTS"></label>':'';
    dlg.innerHTML=dialogTitle(title)+'<div class="preflight">'+row('Филиал',E(root.dataset.branch))+details+
      row('Позиций в списке',fmt(d.total))+row('Уже восстановлено',fmt(d.stats.same?.count||0))+'</div>'+
      '<p>'+msg+'</p><form class="stack">'+verify+'<label class="check"><input type="checkbox" required><span>'+
      (allSame?'Проверил весь список.':u.created?'Подтверждаю откат всей приёмки и удаление созданных карточек.':'Подтверждаю откат всей операции.')+
      '</span></label>'+errorBox+'<div class="actions"><button type="button" class="btn" data-close>Назад</button>'+
      '<button class="btn '+(allSame?'primary':'undo-action')+'">'+(allSame?'Завершить сверку':'Откатить всё')+'</button></div></form>';
    $('form',dlg).onsubmit=e=>{
      e.preventDefault();
      const confirmation={confirm:true,count:d.total,rollback_of:u.source};
      if(u.receipt){
        const id=e.target.elements.namedItem('document').value.trim();
        if(id!==d.document)return showError('Укажите номер документа YCLIENTS из окна подтверждения.',dlg);
        confirmation.document=id;
        confirmation.remove_cards=u.created;
      }
      change('launch',confirmation,dlg,reset);
    };
    dlg.showModal();
  }
  function protocol(){
    head.innerHTML=(d.archive?action('source',icon('sheet')+'Исходник'):'')+(d.labels&&d.rollback?.state!=='done'?'<a class="btn" href="/app/runs/'+d.id+'/labels/">'+icon('price')+'Ценники</a>':'')+(d.started?'<a class="btn" href="/app/runs/'+d.id+'/export/">'+icon('download')+'Протокол XLSX</a>':'')+
       (undo?'<a href="/app/history/" class="btn primary">'+icon('history')+'Все операции</a>':'<a href="'+(stock?'/app/receipt/':d.indexed?'/app/indexing/':'/app/')+'" class="btn primary">'+icon('plus')+(d.indexed?'Новая индексация':'Новый файл')+'</a>');
    let state=d.state==='done'?'green':['failed','uncertain'].includes(d.state)?'red':'amber';
    const doc=stock||undo&&d.document?'<p class="small">'+[d.warehouse_name,d.invoice?'Накладная № '+d.invoice:'',d.document?'Документ YCLIENTS № '+d.document:'',stock&&d.amount&&d.state==='done'?receiptSum():''].filter(Boolean).map(E).join(' · ')+'</p>':'';
    main.innerHTML='<div class="panel summary"><i class="tile '+state+'">'+icon(d.state==='done'?'checkcircle':'info',25)+'</i>'+
      '<div class="grow"><h2>'+E(d.label)+'</h2><p>'+E(d.message)+'</p>'+(d.pricing.source?'<p class="small">'+E(d.pricing_label)+'</p>':'')+doc+(d.ai?'<p class="small">Токенов списано — '+fmt(d.charged)+'</p>':'')+'</div>'+
      (d.started?'<div class="summary-result"><b>'+fmt(d.ok)+' / '+fmt(d.total)+'</b><small>успешных позиций</small></div>':'')+'</div>';
    if(!undo&&d.rollback){
      const reverted=d.rollback.state==='done';
      const link=d.rollback.id?'<a class="btn tiny" href="/app/runs/'+E(d.rollback.id)+'/">'+(reverted?'Протокол отката':'К откату')+icon('right',15)+'</a>':
        '<button type="button" class="btn tiny" data-undo="'+E(d.id)+'" data-revision="'+d.revision+'">'+icon('undo',16)+'Откатить операцию</button>';
      const text=reverted?'Операция отменена. Ниже сохранён первоначальный протокол.':d.rollback.id?'Для этой операции уже открыт откат.':'Перед откатом сверим весь список с YCLIENTS. Запись начнётся только после подтверждения.';
      main.innerHTML+='<div class="undo-strip"><small>'+text+'</small>'+link+'</div>';
    }
    if(undo&&d.state!=='done'&&d.rollback?.source&&d.started){
      const unknown=d.state==='uncertain';
      main.innerHTML+='<div class="undo-strip"><small>'+(unknown?'Сверьте неподтверждённые операции в YCLIENTS.':'Подтверждённые изменения сохранены. Повторную сверку можно открыть из исходной операции.')+'</small><a class="btn tiny" href="/app/runs/'+E(d.rollback.source)+'/">Исходная операция '+icon('right',15)+'</a></div>';
    }
    if(d.archive){
      const archive=$('#archive-panel');
      if(archive){archive.hidden=false;$('#archive-date').textContent=new Date(d.archive).toLocaleDateString('ru-RU');}
    }
    if(d.started)renderList();
  }
  function renderList(){
    list.hidden=false;
    const review=d.state==='review';
    const tabs=review&&undo?[['','Все позиции',d.total],['matched','К восстановлению',d.stats.matched?.count],['error','Расхождения',d.stats.error?.count],['same','Уже восстановлены',d.stats.same?.count]].filter(([k,,n])=>!k||n>0):review?[['',d.pricing.only_up?'По правилу':'Все',d.total-(d.stats.filtered?.count||0)],...Object.entries(groups).filter(([k])=>d.stats[k]?.count>0).map(([k,v])=>[k,v,d.stats[k].count]),['selected','Выбраны',d.selected]]:
      [['','Все строки'],['ok','Успешно',d.ok],['issues','Проверить',d.failed],['skipped','Пропущено']];
    $('#tabs').innerHTML=tabs.map(([k,label,count])=>'<button data-filter="'+k+'" aria-pressed="'+(k===group)+'">'+label+(count!=null?' <span>'+fmt(count)+'</span>':'')+'</button>').join('');
    $('#bulk').innerHTML=review&&!undo?'<small>'+lineCount(d.found)+' по фильтру</small><button class="plain" data-action="include">Выбрать готовые</button><button class="plain" data-action="exclude">Снять выбор</button>':'';
    $('#bulk').hidden=!review||undo;
    const strip=$('#tabs'),chosen=$('[aria-pressed=true]',strip);
    if(chosen&&strip.scrollWidth>strip.clientWidth){
      const box=chosen.getBoundingClientRect(),wrap=strip.getBoundingClientRect();
      if(box.left<wrap.left||box.right>wrap.right)strip.scrollLeft+=box.left-wrap.left-12;
    }
    if(!d.rows?.length){$('#rows').innerHTML=empty('Нет строк по этому фильтру');$('#pages').innerHTML='';return;}
    let headers=review?['',d.indexed?'Товар':'Позиция в файле',d.indexed?'Карточка':'В YCLIENTS',...(stock?['Кол-во','Закупка']:['Продажа, ₽','Себест., ₽']),'Сверка','']:
       ['Товар',...(stock?['Остаток до','Приход','Расчётный остаток','Цена закупки']:['Было','Стало']),'Результат'];
    if(undo)headers=['Товар',review?'Сейчас':'Было',review?'После отката':'Стало',review?'Сверка':'Результат'];
    $('#rows').innerHTML='<div class="table-wrap panel"><table class="goods '+(undo?'report undo-report':review?'plan':'report')+'"><thead><tr>'+
      headers.map(t=>'<th>'+t+'</th>').join('')+'</tr></thead><tbody>'+d.rows.map(r=>undo?undoRow(r):review?previewRow(r):reportRow(r)).join('')+'</tbody></table></div>';
    $('#pages').innerHTML='<span>'+fmt((d.page-1)*40+1)+'–'+fmt((d.page-1)*40+d.rows.length)+' из '+fmt(d.found)+'</span>'+
      '<div class="actions">'+action('prev',icon('back'),'tiny','aria-label="Предыдущая страница" '+(d.page<=1?'disabled':''))+'<span>'+d.page+' / '+d.pages+'</span>'+action('next',icon('right'),'tiny','aria-label="Следующая страница" '+(d.page>=d.pages?'disabled':''))+'</div>';
  }
  function priceCell(r,field){
    const was=r.before[field],next=r.after[field],source=r.source[field];
    const value=next?'<span class="was">'+fmt(was)+'</span><b class="to">'+fmt(next)+'</b>':
     source && !was&&r.group==='error'?'<span class="danger">'+E(source)+'</span>':fmt(was);
    return '<td class="amount" data-label="'+fields[field]+'">'+value+'</td>';
  }
  function previewRow(r){
    const enabled=['matched','new'].includes(r.group);
    const id=r.id;
    const target=r.before?.title||r.new?.title;
    const label=r.group==='new'?'Новая карточка':methods[r.method]||'';
    const code=rowcodes(r.source);
    let status=({matched:'Совпало',check:'Проверить',error:'Ошибка',missing:'Не найден'})[r.group]||groups[r.group];
    if(stock&&r.group==='missing')status='Не найден';
    return '<tr class="'+(r.selected?'chosen':'')+'">'+
      '<td class="tick"><input type="checkbox" aria-label="Выбрать строку '+r.row+'" data-row="'+id+'" '+(r.selected?'checked ':'')+(enabled?'':'disabled')+'></td>'+
      '<td class="item"><small>'+E(r.sheet)+' · '+r.row+'</small><b>'+E(r.source.title||r.source.sku||r.source.barcode||'Без названия')+'</b><small>'+code+'</small></td>'+
      '<td class="item target" data-label="YCLIENTS">'+(target?(d.indexed?'<b>№ '+r.good+'</b>':'<b>'+E(target)+'</b>')+'<small>'+E(label)+(r.good&&!d.indexed?' · № '+r.good:'')+'</small>'+cardChanges(r):'<span class="muted">'+(r.candidates.length?'Есть варианты':'Нет совпадения')+'</span>')+'</td>'+
      (stock?'<td class="amount" data-label="Количество"><b>'+fmt(r.after.qty||r.source.qty)+'</b> '+E(r.before.unit||'')+'</td><td class="amount" data-label="Цена закупки">'+money(r.after.buy||r.source.buy)+'</td>':priceCell(r,'retail')+priceCell(r,'buy'))+
      '<td class="match"><span class="pill '+E(r.group)+'">'+E(status)+'</span>'+(r.note?'<small>'+E(r.note)+'</small>':'')+'</td>'+
      '<td class="edit"><button class="plain" title="Проверить строку" aria-label="Изменить строку '+r.row+'" data-edit="'+id+'">'+icon('edit',18)+'<span class="mobile">Изменить</span></button></td></tr>';
  }
  function reportRow(r){
    const val=r.observed||{},ok=r.state==='ok';
    const before=r.before||{};
    const prices=side=>[...['retail','buy'].filter(k=>d.fields.includes(k)),...attributes.filter(k=>r.after[k]!=null)].map(f=>'<div class="history-num"><small>'+fields[f]+'</small>'+(attributes.includes(f)?E(side[f]||'—'):money(side[f]))+'</div>').join('');
    return '<tr><td class="item"><small>'+E(r.sheet)+' · '+r.row+'</small><b>'+E(r.title)+'</b><small>'+rowcodes(r.source)+(r.good?' · № '+r.good:'')+'</small></td>'+
      (stock?'<td data-label="Остаток до">'+fmt(before.qty)+'</td><td data-label="Принято">'+(ok?'+'+fmt(val.received):'—')+'</td><td data-label="Расчётный остаток">'+fmt(val.balance)+'</td><td data-label="Закупка">'+money(val.buy)+'</td>':
        '<td data-label="Было">'+prices(before)+'</td><td data-label="Стало">'+(ok||Object.keys(val).length?prices(val):'—')+'</td>')+
      '<td class="match"><span class="pill '+E(r.state)+'">'+E(results[r.state]||r.state)+'</span><small>'+E(r.note)+'</small></td></tr>';
  }
  function option(value,label,selected){
    return '<option value="'+E(value)+'" '+(String(value)===String(selected)?'selected':'')+'>'+E(label)+'</option>';
  }
  // Widths are local presentation preferences. They never enter the import plan.
  const widths=new Map();
  function sizeSheet(table,index,columns,sort,changeSort){
    const heads=Array.from(table.tHead.rows[0].cells).slice(1);
    const id=String(index), store='sheet-width-'+root.dataset.job+'-'+id;
    if(!widths.has(id)){
      let existing={};try{existing=JSON.parse(sessionStorage.getItem(store)||'{}')||{};}catch{}
      widths.set(id,existing);
    }
    const sizes=widths.get(id);
    const save=()=>{try{sessionStorage.setItem(store,JSON.stringify(sizes));}catch{}};
    const measure=document.createElement('canvas').getContext('2d');
    measure.font='14px Inter, Arial, sans-serif';
    function fit(k,max){
      const heading=$('small',heads[k])?.textContent||'';
      let size=Math.max(116,Math.ceil(measure.measureText(heading).width)+43);
      for(const row of table.tBodies[0].rows){
        let cell=row.cells[k+1];
        if(row.cells.length!==heads.length+1)cell=row.querySelector('button[data-col="'+columns[k]+'"]')?.parentNode;
        if(!cell||cell.colSpan>1)continue;
        size=Math.max(size,Math.ceil(measure.measureText(cell.textContent.slice(0,200)).width)+34);
        if(size>=max)break;
      }
      return Math.min(size,max);
    }
    const group=document.createElement('colgroup');
    const fixed=document.createElement('col');fixed.style.width='58px';group.append(fixed);
    const cols=heads.map(()=>{const col=document.createElement('col');group.append(col);return col;});
    table.prepend(group);table.classList.add('sizable');table.dataset.widthSheet=id;
    const natural=heads.map((_,k)=>fit(k,335));
    function paint(){
      let total=58;
      cols.forEach((col,k)=>{
        const exact=sizes[columns[k]];
        const w=Number.isFinite(exact)?Math.min(1100,Math.max(58,exact)):natural[k];
        col.style.width=w+'px';total+=w;
        $('.resize-col',heads[k])?.setAttribute('aria-valuenow',Math.round(w));
      });
      table.style.width=total+'px';
    }
    table.refreshWidths=paint;
    heads.forEach((th,k)=>{
      const key=String(columns[k]),btn=$('button',th), letter=btn.querySelector('b')?.textContent||btn.textContent;
      const direction=sort?.sort===key?sort.direction:'';
      th.setAttribute('aria-sort',direction==='asc'?'ascending':direction==='desc'?'descending':'none');
      btn.title='Сортировать по '+letter+'. Третий щелчок вернёт исходный порядок.';
      btn.onclick=()=>changeSort(direction==='desc'?null:{sort:key,direction:direction?'desc':'asc'});
      const handle=document.createElement('span');handle.className='resize-col';handle.tabIndex=0;
      handle.title='Потяните границу. Двойной щелчок подберёт ширину.';
      handle.setAttribute('role','separator');handle.setAttribute('aria-orientation','vertical');
      handle.setAttribute('aria-valuemin','58');handle.setAttribute('aria-valuemax','1100');
      handle.setAttribute('aria-label','Ширина столбца '+letter);th.append(handle);
      const adjust=v=>{sizes[key]=Math.max(58,Math.min(1100,Math.round(v)));paint();};
      let start=null;
      handle.onpointerdown=e=>{
        if(e.button!==0)return;
        start={x:e.clientX,width:th.getBoundingClientRect().width};
        handle.setPointerCapture(e.pointerId);table.classList.add('resizing');
        e.preventDefault();e.stopPropagation();
      };
      handle.onpointermove=e=>{if(start)adjust(start.width+e.clientX-start.x);};
      const release=()=>{
        start=null;table.classList.remove('resizing');save();
        $$('table.sizable[data-width-sheet="'+id+'"]').forEach(t=>{if(t!==table)t.refreshWidths?.();});
      };
      handle.onlostpointercapture=release;
      handle.onpointercancel=release;
      handle.ondblclick=e=>{e.preventDefault();adjust(fit(k,1100));release();};
      handle.onkeydown=e=>{
        if(!['ArrowLeft','ArrowRight','Enter','Home'].includes(e.key))return;
        e.preventDefault();
        if(e.key==='Home'){delete sizes[key];paint();}
        else adjust(e.key==='Enter'?fit(k,1100):th.getBoundingClientRect().width+(e.key==='ArrowRight'?16:-16));
        release();
      };
    });
    paint();
  }
  function original(index, parent=null, at=null, clean=false, focusColumn=null, mappingOwner=parent){
    const dlg=$('#source-file'),grid=$('#src-grid'),sheet=$('#src-sheet'),field=$('#src-field'),search=$('#src-search');
    const address=$('#src-address'),value=$('#src-value'),assign=$('#src-assign'),previous=$('#src-prev'),next=$('#src-next');
    const count=$('#src-count'),hint=$('#src-hint'),zoom=$('#src-zoom');
    const title=clean?'Распознанная таблица':'Исходный файл';
    $('h2',dlg).textContent=title;
    dlg.setAttribute('aria-label',title);
    let ticket=0,timer,page=1,selected=null,data,sort=null;
    const jump=$('#src-switch');
    const paired=normalized()&&d.state==='review';
    const columnName=col=>{
      let value=Number(col)+1,out='';
      while(value>0){value--;out=String.fromCharCode(65+value%26)+out;value=Math.floor(value/26);}
      return out;
    };
    function pair(row=null,col=null){
      jump.hidden=!paired;
      if(!paired)return;
      const linked=col==null?null:data?.links?.[String(row)]?.[String(col)];
      const target=linked!=null?columnName(linked)+row:'';
      const text=(clean?'Исходник':'Таблица AI')+(target?' · '+target:'');
      $('span',jump).textContent=text;
      jump.title=target?'Перейти к ячейке '+target:'Открыть '+(clean?'исходный документ':'распознанную таблицу');
      jump.onclick=()=>{
        clearTimeout(timer);ticket++;
        grid.scrollLeft=0;
        original(index,clean?null:mappingOwner,row?Number(row):null,!clean,linked??null,mappingOwner);
      };
    }
    pair(at);
    function selectedSheet(){return parent&&$('.sheet-setup[data-sheet="'+index+'"]',parent);}
    function columns(){
      if(normalized()&&!clean)return {};
      const div=selectedSheet();
      if(!div)return d.selection?.[String(index)]?.mapping||{};
      return Object.fromEntries($$('[data-field]',div).filter(x=>x.value!=='').map(x=>[x.dataset.field,x.value]));
    }
    function titles(){
      const map=columns();
      $$('thead [data-col]',grid).forEach(btn=>{
        const entry=Object.entries(map).find(([,v])=>v===btn.dataset.col);
        $('small',btn).textContent=entry?fields[entry[0]]:(data.headings?.[Number(btn.dataset.col)]||'');
        btn.classList.toggle('has-field',!!entry);
      });
    }
    function select(btn){
      const col=btn.dataset.col;
      const ci=Number(col), r=btn.dataset.r;
      selected=ci;
      $$('.picked-source',grid).forEach(x=>x.classList.remove('picked-source'));
      btn.classList.add('picked-source');
      const letter=data.columns[ci],f=Object.keys(columns()).find(k=>columns()[k]===col);
      address.textContent=letter+(r||'');
      pair(r,col);
      value.textContent=r?[btn.textContent,data.formulas[r]?.[col]].filter(Boolean).join('   ·   '):f?fields[f]:'Столбец '+letter;
      if(parent){
        const valid=$('[data-field]',selectedSheet())?.querySelector('option[value="'+col+'"]');
        assign.disabled=!valid;
        assign.textContent='Назначить '+letter;
        field.value=f||'';
      }
    }
    function draw(target){
      const offset=grid.scrollLeft;
      selected=null;assign.disabled=true;assign.textContent='Назначить';
      pair(target);
      address.textContent='Ячейка';value.textContent='Выберите ячейку, чтобы увидеть полное значение.';
      const taken=new Set(),merged=new Map();
      for(const [a,b,c,e] of data.merges){
        const start=data.rows.findIndex(([n])=>n===a);
        if(start<0||taken.has(a+','+b))continue;
        const rows=data.rows.slice(start).filter(([n])=>n<=c);
        if(!rows.length)continue;
        let overlap=false;
        for(const [n] of rows)for(let k=b;k<=e;k++)if(taken.has(n+','+k))overlap=true;
        if(overlap)continue;
        merged.set(a+','+b,' colspan="'+(e-b+1)+'" rowspan="'+rows.length+'"');
        for(const [n] of rows)for(let k=b;k<=e;k++)taken.add(n+','+k);
      }
      const heads=data.columns.map((name,i)=>'<th scope="col"><button data-col="'+i+'"><b>'+E(name)+'</b><small></small></button></th>').join('');
      const body=data.rows.map(([n,values])=>'<tr data-number="'+n+'" '+(n===target?'class="src-focus"':'')+'><th scope="row">'+n+'</th>'+
        data.columns.map((name,k)=>{
          const id=n+','+k,span=merged.get(id);
          if(taken.has(id)&&!span)return '';
          const txt=values[k]||'';
          return '<td'+(span||'')+' class="'+(data.formulas[n]?.[k]?'computed ':'')+(/^[\d.,\s₽]+$/.test(txt)?'numeric':'')+'"><button data-col="'+k+'" data-r="'+n+'" tabindex="-1" aria-label="'+name+n+'">'+E(txt)+'</button></td>';
        }).join('')+'</tr>').join('');
      grid.innerHTML=body?'<table><thead><tr><th>№</th>'+heads+'</tr></thead><tbody>'+body+'</tbody></table>':empty('Совпадений нет');
      titles();
      if(body)sizeSheet($('table',grid),clean?'ai'+index:index,data.columns.map((_,k)=>String(k)),sort,choice=>{sort=choice;read();});
      grid.scrollTop=0;grid.scrollLeft=offset;
      if(target){
        const tr=$('tr[data-number="'+target+'"]',grid);
        const cell=tr&&focusColumn!=null?$('button[data-col="'+focusColumn+'"]',tr):null;
        if(cell){select(cell);cell.scrollIntoView({block:'center',inline:'center',behavior:'instant'});}
        else if(tr)tr.scrollIntoView({block:'center'});
        focusColumn=null;
      }
    }
    async function read(newPage=1,target=null){
      const my=++ticket;
      grid.setAttribute('aria-busy','true');
      assign.disabled=true;previous.disabled=true;next.disabled=true;
      count.textContent='Открываем файл…';jump.disabled=true;
      try{
        const header=selectedSheet()?Number($('.heading',selectedSheet()).value):d.selection?.[String(index)]?.header||0;
        const qp=new URLSearchParams({sheet:index,page:newPage,q:search.value.trim(),header,...sort});
        if(target)qp.set('at',target);
        if(clean)qp.set('clean','1');
        const result=await fetchJSON('source/?'+qp);
        if(my!==ticket||!dlg.open)return;
        data=result;
        sheet.innerHTML=data.sheets.map((title,i)=>option(i,title,index)).join('');
        for(const node of [$('#src-go'),search.closest('.search'),$('.source-current',dlg),previous,next])node.hidden=!!data.pdf;
        field.hidden=assign.hidden=!parent||!!data.pdf;
        if(data.pdf){
          grid.innerHTML='<img class="src-page-image" alt="Страница документа" src="'+url+'source/?sheet='+index+'&amp;image=1">';
          hint.textContent='Страница исходного PDF. Выберите страницу и масштаб для проверки.';
          count.textContent='Страниц — '+data.sheets.length;
          $('#src-page').textContent='';
          zoom.onchange();return;
        }
        page=data.page;
        previous.disabled=page<=1;next.disabled=page>=data.pages;
        count.textContent='Строк — '+fmt(data.found)+(data.found!==data.count?' из '+fmt(data.count):'')+' · Столбцов — '+data.columns.length;
        $('#src-page').textContent=page+' / '+data.pages;
        draw(target);
        zoom.onchange();
      }catch(e){if(my===ticket){grid.textContent=e.message;count.textContent='';}}
      finally{if(my===ticket){grid.removeAttribute('aria-busy');jump.disabled=false;}}
    }
    grid.onclick=e=>{
      const btn=e.target.closest('button[data-col]');
      if(btn?.dataset.r&&!grid.hasAttribute('aria-busy'))select(btn);
    };
    assign.onclick=()=>{
      if(selected==null||!parent)return;
      const div=selectedSheet(),name=field.value;
      for(const el of $$('[data-field]',div)){
        if(el.dataset.field===name)el.value=String(selected);
        else if(el.value===String(selected))el.value='';
        if(el.dataset.field===name)el.closest('label').classList.remove('unsure');
      }
      const check=$('.use-tab',div);
      if(!check.checked){check.checked=true;check.onchange();}
      titles();
      hint.textContent=data.columns[selected]+' · '+(fields[name]||'не использовать')+'. Нажмите «Применить и сверить» в окне столбцов, чтобы сохранить.';
    };
    search.value=$('#src-line').value='';
    sheet.innerHTML=(d.options?.sheets||[]).map((s,i)=>option(i,s.name,index)).join('');
    sheet.onchange=()=>{clearTimeout(timer);index=Number(sheet.value);grid.scrollLeft=0;sort=null;search.value=$('#src-line').value='';read();};
    previous.onclick=()=>read(page-1);next.onclick=()=>read(page+1);
    search.oninput=()=>{clearTimeout(timer);timer=setTimeout(()=>read(),340);};
    $('#src-go').onsubmit=e=>{e.preventDefault();clearTimeout(timer);search.value='';read(1,Number($('#src-line').value)||1);};
    zoom.value='1';
    zoom.onchange=()=>{
      const img=$('img',grid);
      if(img)img.style.width=(100*Number(zoom.value))+'%';
      grid.style.fontSize=13*Number(zoom.value)+'px';
    };
    field.innerHTML=option('','Не использовать','')+Object.entries(fields).filter(([k])=>stock||k!=='qty').map(([k,v])=>option(k,v,'')).join('');
    hint.textContent=parent?'Нажмите на ячейку для назначения поля. Буква сортирует, граница меняет ширину.':'Порядок файла сохраняется. Буква сортирует, граница меняет ширину. Пустые строки пропущены.';
    if(clean&&!parent)hint.textContent='Данные до ручных правок. В Excel номера строк сохранены. Для PDF строки нумеруются внутри каждой страницы.';
    if(paired&&!d.pdf&&!parent)hint.textContent='Выберите ячейку, чтобы перейти к ней в '+(clean?'исходнике.':'таблице AI.')+' Номера строк сохранены.';
    $('#src-exit').textContent=mappingOwner?'К столбцам':'Готово';
    field.hidden=assign.hidden=!parent;
    dlg.onclose=()=>{clearTimeout(timer);ticket++;data=null;grid.replaceChildren();value.textContent=search.value='';};
    if(!dlg.open)dlg.showModal();read(1,at);
  }
  function mapping(){
    const dlg=$('#mapping');
    const tabs=d.options.sheets.map((tab,i)=>{
      if(tab.empty)return '<section class="sheet-setup empty-sheet" data-sheet="'+i+'"><div class="row"><input type="checkbox" class="use-tab" disabled hidden><span>'+E(tab.name)+' · Позиции не найдены</span>'+action('source','Исходник','tiny','data-source-sheet="'+i+'"')+'</div></section>';
      const selected=d.selection[String(i)];
      const spec=selected||tab;
      const preview='<div class="table-wrap sample"><table><thead><tr><th>№</th>'+tab.columns.map(c=>'<th><button type="button">'+E(c.letter)+'</button></th>').join('')+'</tr></thead><tbody>'+
        tab.preview.map(([n,values])=>'<tr><th>'+n+'</th>'+tab.columns.map(c=>'<td>'+E(values[c.value])+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>';
      const selectors=Object.entries(fields).filter(([f])=>stock?['barcode','sku','title','retail','buy','qty'].includes(f):f!=='qty').map(([field,label])=>{
        const pick=spec.mapping[field];
        return '<label class="'+(spec.uncertain?.includes(field)?'unsure':'')+'">'+label+
          '<select data-field="'+field+'"><option value="">Не использовать</option>'+
          tab.columns.map(c=>option(c.value,c.letter+' · '+(c.label||c.sample[0]||'—')+(c.label&&c.sample[0]?' / '+c.sample[0]:''),pick)).join('')+'</select></label>';
      }).join('');
      return '<section class="sheet-setup" data-sheet="'+i+'"><div class="row"><label class="check">'+
        '<input type="checkbox" class="use-tab" '+(selected?'checked':'')+'>'+E(tab.name)+' <small> · '+lineCount(tab.count)+'</small></label>'+'<div class="actions">'+(normalized()?action('clean','Таблица AI','tiny','data-clean-sheet="'+i+'"'):'')+action('source',icon('sheet',16)+'Исходник','tiny','data-source-sheet="'+i+'"')+'</div></div>'+
        '<div class="sheet-options" '+(selected?'':'hidden')+'>'+(tab.price_note?'<div class="notice">'+icon('info')+'<span>'+E(tab.price_note)+'</span></div>':'')+'<div class="field-grid">'+selectors+
        '<label>Конец шапки, номер строки<input type="number" step="1" value="'+spec.header+'" min="0" max="'+Math.max(0,tab.last-1)+'" class="heading"></label></div>'+
        (stock?'':'<small>Поля «Новый артикул», «Новый штрихкод» и «Новое название» нужны, если старое и новое значения в разных столбцах. Что менять, укажите в меню «Что обновлять».</small>')+
        '<small>Без заголовков укажите 0. В образце ниже нажмите букву для сортировки или потяните границу столбца.</small>'+preview+'</div></section>';
    }).join('');
    dlg.innerHTML=dialogTitle('Столбцы и листы')+(normalized()?'<p class="notice">Буквы относятся к очищенной таблице AI. Откройте исходник, чтобы сверить значения.</p>':'')+'<p>Отметьте листы для сверки. Для поиска укажите хотя бы один признак товара. Выделенные поля требуют внимания.</p>'+
      '<form>'+tabs+'<div class="notice warn">'+icon('info')+'После пересчёта ручные правки и выбор строк будут сброшены.</div>'+errorBox+
      '<div class="actions dialog-bottom"><button type="button" class="btn" data-close>Отмена</button><button class="btn primary">Применить и сверить</button></div></form>';
    $$('[data-source-sheet]',dlg).forEach(btn=>btn.onclick=()=>original(Number(btn.dataset.sourceSheet),normalized()?null:dlg));
    $$('[data-clean-sheet]',dlg).forEach(btn=>btn.onclick=()=>original(Number(btn.dataset.cleanSheet),dlg,null,true));
    $$('.use-tab',dlg).forEach(btn=>btn.onchange=()=>{
      const area=$('.sheet-options',btn.closest('section'));
      area.hidden=!btn.checked;
      $$('input,select',area).forEach(i=>i.disabled=!btn.checked);
    });
    $('form',dlg).onsubmit=e=>{
      e.preventDefault();
      const sheets={};
      for(const div of $$('.sheet-setup',dlg)){
        if(!$('.use-tab',div).checked)continue;
        const mapping={};
        $$('[data-field]',div).forEach(el=>{if(el.value!=='')mapping[el.dataset.field]=el.value;});
        sheets[div.dataset.sheet]={mapping,header:Number($('.heading',div).value)};
      }
      change('edit',{action:'mapping',sheets},dlg,reset);
    };
    dlg.showModal();
    $$('.sheet-setup',dlg).forEach(div=>{
      const index=Number(div.dataset.sheet),tab=d.options.sheets[index],area=$('.sample',div);
      if(!area)return;
      let ticket=0;
      function mount(choice){
        const table=$('table',area);
        if(table)sizeSheet(table,normalized()?'ai'+index:index,tab.columns.map(c=>c.value),choice,async next=>{
          const my=++ticket;
          const header=Number($('.heading',div).value);
          try{
            const left=area.scrollLeft;
            area.setAttribute('aria-busy','true');
            const result=await fetchJSON('source/?'+new URLSearchParams({sheet:index,header,sample:1,...next}));
            if(ticket!==my||!dlg.open)return;
            $('tbody',table).innerHTML=result.rows.map(([n,values])=>'<tr><th>'+n+'</th>'+tab.columns.map(c=>'<td>'+E(values[c.value])+'</td>').join('')+'</tr>').join('');
            $('colgroup',table).remove();
            $$('.resize-col',table).forEach(handle=>handle.remove());
            mount(next);area.scrollLeft=left;
          }catch(e){if(dlg.open)showError(e.message,dlg);}
          finally{area.removeAttribute('aria-busy');}
        });
      }
      mount(null);
    });
  }
  function pickFields(){
    const dlg=$('#field-dialog');
    const chosen=checkedFields();
    function check(k){
      const calc=k==='retail'&&['markup','margin'].includes(d.pricing.source);
      const has=hasColumn(k)||calc;
      return '<label class="check field-check'+(has?'':' unavailable')+'"><input type="checkbox" name="fields" value="'+k+'" '+(has?'':'disabled ')+(chosen.includes(k)?'checked':'')+'><span>'+fields[k]+
        (has?(calc?'<small>По правилу расчёта</small>':hasColumn('new_'+k)?'<small>Из отдельного столбца нового значения</small>':''):'<small>Нет столбца</small>')+'</span></label>';
    }
    dlg.innerHTML=dialogTitle('Что обновлять')+
      '<p>Выберите поля, которые можно изменить в YCLIENTS. Для поиска используются все сопоставленные признаки. Пустые ячейки не стирают данные.</p>'+
      '<form class="stack"><div class="field-grid">'+['retail','buy',...attributes].map(check).join('')+'</div>'+
      '<small>Нужного столбца нет? Проверьте раздел «Столбцы». Если выключить продажу, её правило расчёта и фильтр повышения сбросятся.</small>'+
      errorBox+'<div class="actions"><button type="button" class="btn" data-close>Отмена</button><button type="submit" class="btn primary">Пересчитать в таблице</button></div></form>';
    $('form',dlg).onsubmit=e=>{
      e.preventDefault();
      const names=new FormData(e.target).getAll('fields');
      if(!names.length)return showError('Выберите хотя бы одно поле.',dlg);
      change('edit',{action:'fields',fields:names},dlg,reset);
    };
    dlg.showModal();
  }
  function pricing(){
    const dlg=$('#pricing'), p=d.pricing;
    dlg.innerHTML=dialogTitle('Цена продажи')+
      '<form class="stack"><div class="price-rule-grid">'+
      '<label>Откуда взять цену<select name="source">'+
      (d.indexed?option('index','Изменить текущую цену на %',p.source):option('file','Из таблицы',p.source))+option('markup',d.indexed?'Наценка на себестоимость':'Наценка на закупку',p.source)+option('margin','Маржа в цене продажи',p.source)+'</select></label>'+
      '<label data-percent><span>Процент, %</span><input name="percent" inputmode="'+(d.indexed?'text':'decimal')+'" maxlength="10" required placeholder="Например, 70" value="'+E(p.percent)+'"></label></div>'+
      '<small id="formula"></small>'+
      '<label>Как оформить цену<select name="adjust">'+option('none','Без округления до целых',p.adjust)+option('round','Округлить до шага',p.adjust)+option('pretty','Красивая цена',p.adjust)+'</select></label>'+
      '<div class="field-grid" data-round><label><span>Шаг</span><select name="step"></select></label>'+
      '<label>Направление<select name="direction">'+option('near','К ближайшей',p.direction)+option('up','Только вверх',p.direction)+'</select></label></div>'+
      (stock?'<small>Цена применяется только к новым карточкам. Продажа существующих товаров при приёмке не меняется.</small>':
       (d.indexed?'<small>Цена меняется для всего филиала. Себестоимость останется прежней.</small>':
       (hasColumn('buy')?'<div><label class="check"><input type="checkbox" name="buy" '+(d.fields.includes('buy')?'checked':'')+'>Обновлять и себестоимость в YCLIENTS</label><small class="price-hint">Значение из файла переносится без округления. Выбор действует на весь запуск.</small></div>':'')+
       (!d.fields.includes('retail')?'<div class="notice warn">Применение правила включит обновление цены продажи.</div>':''))+
       '<label class="check"><input type="checkbox" name="only_up" '+(p.only_up?'checked':'')+'>Обновлять только при повышении цены продажи</label><small class="price-hint">Сравниваем после округления. Если цена та же или ниже, пропускаем все поля товара.</small>')+
      '<div id="sample" aria-live="polite"></div><small>Считаем заново от исходных значений. Ручные правки включённых полей сохранятся. Запись только после подтверждения.</small>'+errorBox+
      '<div class="actions"><button type="button" class="btn" data-close>Отмена</button><button type="submit" class="btn primary">Пересчитать в таблице</button></div></form>';
    const form=$('form',dlg), f=form.elements, sample=$('#sample',dlg), submit=$('[type=submit]',dlg);
    const chosen=()=>({source:f.source.value,percent:f.percent.value.replace('−','-'),adjust:f.adjust.value,step:Number(f.step.value),direction:f.direction.value,update_buy:stock||!!f.buy?.checked,only_up:!!f.only_up?.checked});
    let last='',timer,ticket=0;
    function preview(){
      const n=++ticket;
      clearTimeout(timer);
      const adjust=f.adjust.value, file=f.source.value==='file', margin=f.source.value==='margin';
      $('[data-percent]',dlg).hidden=f.percent.disabled=file;
      $('.price-rule-grid',dlg).classList.toggle('single',file);
      $('#formula',dlg).textContent=f.source.value==='index'?'Положительный процент повышает цену, отрицательный снижает. Для одного округления введите 0.':file?'Возьмём столбец «Цена продажи» из файла.':margin?'Продажа = закупка ÷ (1 − маржа / 100). Маржа меньше 100%.':'Продажа = закупка × (1 + наценка / 100).';
      $('[data-round]',dlg).hidden=adjust==='none';
      if(adjust!==last){
        const pretty=adjust==='pretty';
        $('[data-round] span',dlg).textContent=pretty?'Окончание':'Шаг, ₽';
        f.step.innerHTML=(pretty?[99,999]:[1,10,100,1000]).map(k=>option(k,pretty?'…'+k:k,p.step||10)).join('');
        last=adjust;
      }
      $('.dialog-error',dlg).hidden=true;
      submit.disabled=true;
      if(!file&&!f.percent.value.trim()){sample.textContent='Укажите процент для предварительного расчёта.';return;}
      sample.textContent='Проверяем правило…';
      timer=setTimeout(async()=>{
        if(!dlg.open)return;
        try{
          const ex=await fetchJSON('edit/',{revision:d.revision,action:'sample',pricing:chosen()});
          if(n!==ticket||!dlg.open)return;
          submit.disabled=false;
          sample.innerHTML=ex.row?'<small>Пример · строка '+ex.row+' · '+E(ex.title)+'</small><div><span>'+(f.source.value==='index'?'Сейчас':file?'Цена в файле':d.indexed?'Себестоимость':'Закупка')+' '+money(ex.from)+'</span>'+icon('right',18)+'<b>'+money(ex.to)+'</b></div>':'Нет подходящего примера в первых строках. Проверьте столбцы.';
        }catch(e){if(n===ticket&&dlg.open){sample.textContent=e.message;}}
      },230);
    }
    form.oninput=preview;
    form.onsubmit=e=>{e.preventDefault();if(!submit.disabled)change('edit',{action:'pricing',pricing:chosen()},dlg,reset);};
    dlg.onclose=()=>{clearTimeout(timer);ticket++;};
    dlg.showModal();preview();
  }
  function warehouse(){
    const dlg=$('#warehouse');
    const stores=d.options.warehouses;
    dlg.innerHTML=dialogTitle('Склад и накладная')+'<form class="stack"><label>Склад для приёмки<select required name="warehouse"><option value="">Выберите склад</option>'+
      stores.map(s=>option(s.id,s.title,d.warehouse)).join('')+'</select></label>'+
      '<label>Номер накладной<input name="invoice" required maxlength="100" placeholder="Например, А-1059" value="'+E(d.invoice)+'"></label>'+
      '<small>Используйте уникальный номер. Если у поставщиков номера совпадают, добавьте название поставщика и дату.</small>'+errorBox+
      '<button class="btn primary">Сохранить</button></form>';
    $('form',dlg).onsubmit=e=>{
      e.preventDefault();
      change('edit',{action:'warehouse',...Object.fromEntries(new FormData(e.target))},dlg);
    };
    dlg.showModal();
  }
  function approval(){
    const dlg=$('#approve');
    const create=d.stats.new?.selected||0;
    const excluded=d.total-d.selected;
    dlg.innerHTML=dialogTitle(stock?'Подтвердите приёмку':'Подтвердите обновление')+
      '<div class="preflight">'+row('Филиал',E(root.dataset.branch))+(stock?row('Склад',E(d.warehouse_name))+row('Накладная',E(d.invoice))+row('Новых карточек',fmt(create)):'')+
      (!stock?row('Обновить',E(fieldLabel())):'')+(d.pricing.source?row(stock?'Цена новых карточек':'Цена продажи',E(d.pricing_label)):'')+row('Выбрано позиций',fmt(d.selected))+row('Будет пропущено',fmt(excluded))+(stock?row('Сумма приёмки',receiptSum()):'')+(normalized()?row('Резерв токенов AI',fmt(d.charge)):'')+'</div>'+
      '<p>'+(stock?'В YCLIENTS будет создан документ прихода.'+(create?' Сначала создадим новые карточки. Они сохранятся, даже если приход не пройдёт.':''):d.indexed?'Цена изменится во всём филиале YCLIENTS, включая другие склады.':'Updater изменит отмеченные поля в выбранных карточках YCLIENTS.')+' После завершения доступна проверка отката в истории.</p>'+
      '<form class="stack">'+(normalized()?'<label class="check"><input type="checkbox" name="verified" required><span>Сверил распознанные строки с оригиналом. За каждый подтверждённый товар из AI-таблицы спишется 1 токен, всего до '+fmt(d.charge)+'.</span></label>':'')+'<label class="check"><input type="checkbox" required>Я проверил филиал, товары и '+(stock?'количество. Подтверждаю приход.':'новые значения. Подтверждаю запись.')+'</label>'+errorBox+
      '<div class="actions"><button type="button" class="btn" data-close>Отмена</button><button class="btn primary">'+(stock?'Принять товары':'Обновить товары')+'</button></div></form>';
    $('form',dlg).onsubmit=e=>{
      e.preventDefault();
      change('launch',{confirm:true,verified:!!e.target.verified?.checked,charge:d.charge,count:d.selected,amount:d.amount,create,warehouse:d.warehouse,invoice:d.invoice},dlg,reset);
    };
    dlg.showModal();
  }
  function edit(r) {
    const dlg=$('#row-dialog');
    const canCreate=stock&&d.create&&Object.keys(d.options.categories).length&&Object.keys(d.options.units).length;
    const fresh=r.group==='new';
    const src=r.source;
    const usable=v=>v!=null&&!String(v).startsWith('⚠')?v:'';
    const numField=f=>{
      if(!stock&&!d.fields.includes(f))return '';
      const raw=r.after[f]??(r.method==='manual'?'':d.pricing.source?r.planned[f]:src[f]);
      const old=r.before[f];
      const must=stock&&f!=='retail';
      return '<label data-amount="'+f+'">'+fields[f]+(must?' *':'')+
        '<input inputmode="decimal" maxlength="40" name="'+f+'" '+(must?'required':'')+' placeholder="'+(f==='qty'?'0,000':must?'0,00':'Не менять')+'" value="'+E(usable(raw)==='0'?'':usable(raw))+'">'+
        (!stock?'<small data-old="'+f+'">Сейчас '+money(old)+'</small>':'')+'</label>';
    };
    const attrFields=attributes.filter(k=>d.fields.includes(k)).map(k=>{
      const val=r.after[k]??(r.method==='manual'?'':fromFile(src,k));
      return '<label class="span-2">'+fields[k]+'<input name="'+k+'" value="'+E(usable(val))+'" maxlength="'+({sku:80,barcode:100,title:200,comment:500}[k]||40)+'" placeholder="Не менять"><small data-old="'+k+'"></small></label>';
    }).join('');
    const newFields=['title','sku','barcode'].map(f=>'<label class="'+(f==='title'?'span-2':'')+'">'+fields[f]+
      '<input name="'+f+'" maxlength="'+(f==='title'?200:f==='sku'?80:100)+'" '+(f==='title'?'required':'')+' value="'+E(usable(r.new?.[f]??src[f]))+'"></label>').join('');
    const select=(k,label,options,selected)=>'<label>'+label+'<select name="'+k+'" required><option value="">Выберите</option>'+
      Object.entries(options).sort((a,b)=>a[1].localeCompare(b[1],'ru')).map(([id,title])=>option(id,title,selected)).join('')+'</select></label>';
    dlg.innerHTML=dialogTitle('Строка '+r.row+' · '+E(r.sheet))+(d.indexed?'':action('source',icon('sheet')+'Открыть в исходнике','tiny'))+
      '<div class="source"><small>'+(d.indexed?'В каталоге':'В файле')+'</small><b>'+E(src.title||r.title)+'</b><small>'+rowcodes(src)+'</small>'+
      '<div class="field-chips">'+['qty','buy','retail'].filter(k=>src[k]).map(k=>'<span>'+fields[k]+' · '+E(src[k])+'</span>').join('')+'</div></div>'+
      (r.note?'<p>'+E(r.note)+'</p>':'')+
      '<form class="stack"><div class="segments"><button type="button" data-mode="link">Сопоставить</button>'+
      (canCreate?'<button type="button" data-mode="new">Новая карточка</button>':'')+'</div>'+
      '<fieldset data-link><legend>Товар в YCLIENTS</legend><div class="chosen-target"></div>'+
      '<div class="search scan-search">'+icon('search')+'<input type="search" aria-label="Поиск товара в YCLIENTS" class="lookup" autocomplete="off" placeholder="Название, штрихкод, артикул"><button type="button" class="scan-btn" aria-label="Сканировать штрихкод" aria-haspopup="dialog" title="Сканировать штрихкод камерой" data-scan>'+icon('camera',20)+'</button></div><div class="lookup-items"></div></fieldset>'+
      '<fieldset data-create hidden class="field-grid">'+newFields+select('category','Категория',d.options.categories,r.new.category_id)+
      select('unit','Единица измерения',d.options.units,r.new.unit_id)+'<small class="span-2">У новой карточки единицы продажи и списания совпадут. Соотношение 1 к 1.</small></fieldset>'+
      '<div class="field-grid">'+(stock?numField('qty')+numField('buy')+numField('retail'):numField('retail')+numField('buy')+attrFields)+'</div>'+
      (stock&&!canCreate?'<small>Создание карточек недоступно. Проверьте права, справочники категорий и единиц измерения.</small>':'')+
      errorBox+'<div class="actions dialog-bottom">'+action('skip','Пропустить','ghost')+'<button class="btn primary" type="submit">Сохранить и выбрать</button></div></form>';
    let mode='link',selected=r.good||null,searchId=0;
    const choices=$('.lookup-items',dlg),target=$('.chosen-target',dlg),lookup=$('.lookup',dlg);
    function pick(g){
      selected=g?.id||null;
      target.innerHTML=g?'<div class="picked">'+icon('checkcircle',20)+'<div><b>'+E(g.title)+'</b><small>'+rowcodes(g)+' · № '+g.id+(g.unit?' · '+E(g.unit):'')+'</small></div></div>':'';
      $$('[data-old]',dlg).forEach(el=>{el.textContent=g?'Сейчас '+(attributes.includes(el.dataset.old)?(g[el.dataset.old]||'—'):money(g[el.dataset.old])):'';});
    }
    function chooseMode(next){
      mode=next;
      $$('[data-mode]',dlg).forEach(btn=>btn.setAttribute('aria-pressed',String(btn.dataset.mode===next)));
      for(const k of ['link','create']){
        const fs=$('[data-'+k+']',dlg);
        fs.hidden=fs.disabled=(k==='link')!==(next==='link');
      }
      if(stock){
        const retail=$('[data-amount=retail]',dlg);
        retail.hidden=$('input',retail).disabled=next!=='new';
      }
      $('[type=submit]',dlg).textContent=next==='new'?'Добавить к созданию':'Сохранить и выбрать';
    }
    function suggestions(rows) {
      choices.innerHTML=rows.length?rows.map((g,i)=>'<button type="button" data-index="'+i+'"><div><b>'+E(g.title)+'</b><small>'+
        rowcodes(g)+' · № '+g.id+(g.category?' · '+E(g.category):'')+'</small></div><strong>'+money(g.retail)+'</strong></button>').join(''):'<small>Совпадений нет. Измените запрос.</small>';
      $$('button',choices).forEach(b=>b.onclick=()=>{
        pick(rows[Number(b.dataset.index)]);choices.innerHTML='';lookup.value='';
      });
    }
    let timer;
    function search(){
      const id=++searchId;
      clearTimeout(timer);
      timer=setTimeout(async()=>{
        try{
          const answer=await fetchJSON('search/?q='+encodeURIComponent(lookup.value));
          if(id===searchId&&dlg.open)suggestions(answer.rows);
        }catch(e){if(dlg.open)showError(e.message,dlg);}
      },260);
    }
    lookup.oninput=()=>{pick(null);search();};
    lookup.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();search();}};
    if(selected)pick(r.before);
    if(d.indexed)lookup.closest('.search').hidden=true;
    else $('[data-action=source]',dlg).onclick=()=>original(Math.max(0,d.options.sheets.findIndex(s=>s.name===r.sheet)),null,r.row);
    const candidates=d.candidates.filter(g=>r.candidates.includes(g.id));
    if(candidates.length)suggestions(candidates);
    else if(!selected&&!fresh){
      lookup.value=src.sku||src.barcode||(src.title||'').slice(0,38);
      search();
    }
    $$('[data-mode]',dlg).forEach(btn=>btn.onclick=()=>chooseMode(btn.dataset.mode));
    chooseMode(fresh?'new':'link');
    $('[data-action=skip]',dlg).onclick=()=>change('edit',{action:'skip',id:r.id},dlg);
    $('form',dlg).onsubmit=e=>{
      e.preventDefault();
      if(mode==='link'&&!selected)return showError('Выберите товар из каталога.',dlg);
      const values=Object.fromEntries(new FormData(e.target));
      if(mode==='link'&&lookup.value.trim()&&choices.querySelector('button')&&!r.candidates.includes(selected)){
        return showError('Выберите товар из результатов поиска или очистите строку поиска.',dlg);
      }
      change('edit',{action:mode,id:r.id,good:selected,...values},dlg,()=>window.notify('Строка сохранена'));
    };
    dlg.showModal();
  }
  root.addEventListener('change',e=>{
    if(!e.target.matches('[data-row]'))return;
    if(busy){e.target.checked=!e.target.checked;return;}
    const checked=e.target.checked;
    e.target.checked=!checked;
    change('edit',{action:checked?'select':'skip',id:Number(e.target.dataset.row)});
  });
  root.addEventListener('click',e=>{
    const button=e.target.closest('button');
    if(!button||busy)return;
    const attrs=button.dataset;
    if('edit' in attrs)return edit(d.rows.find(r=>r.id===Number(attrs.edit)));
    if('filter' in attrs){
      group=group===attrs.filter?'':attrs.filter;page=1;load();return;
    }
    switch(attrs.action){
      case 'prev':page=Math.max(1,page-1);load();break;
      case 'next':page=Math.min(d.pages,page+1);load();break;
      case 'warehouse':warehouse();break;
      case 'source':original(Number(Object.keys(d.selection||{})[0]||0));break;
      case 'clean':original(Number(Object.keys(d.selection||{})[0]||0),null,null,true);break;
      case 'regular':window.confirmAction('Вернуться к исходным столбцам Excel? Ручные правки и правила будут сброшены. Повторный запуск AI потребует новой загрузки. Токены не спишутся.',()=>change('edit',{action:'regular'},null,reset),'Перейти к Excel');break;
      case 'reload':load();break;
      case 'mapping':mapping();break;
      case 'pricing':pricing();break;
      case 'fields':pickFields();break;
      case 'approve':approval();break;
      case 'recheck':change('edit',{action:'recheck'},null,reset);break;
      case 'issues':
        clearTimeout(timeout);
        group=group==='error'?'':'error';page=1;query='';input.value='';
        load().then(()=>{if(err.hidden&&!list.hidden)list.scrollIntoView({block:'start'});});
        break;
      case 'confirm-undo':confirmUndo();break;
      case 'cancel':window.confirmAction(d.started?'Остановить после текущей операции? Подтверждённые изменения останутся в YCLIENTS.':'Отменить запуск? Данные черновика будут удалены.',()=>change('cancel',{},null,reset),d.started?'Остановить':'Отменить запуск');break;
      case 'include':case 'exclude':
        change('edit',{action:'bulk',mode:attrs.action,group,q:query});break;
    }
  });
  input.oninput=()=>{
    clearTimeout(timeout);
    timeout=setTimeout(()=>{if(!busy){page=1;query=input.value;load();}},270);
  };
  document.addEventListener('visibilitychange',()=>{
    if(!document.hidden&&!busy&&d.state!=='review'&&!d.finished)load(true);
  });
  load();
})();
