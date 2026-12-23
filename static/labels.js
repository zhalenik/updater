'use strict';
(()=>{
  const $=s=>document.querySelector(s),root=$('#labels');
  if(!root)return;
  const ui=window.CatalogPicker, {el}=ui, design=window.PrintDesigner;
  const manual=root.dataset.source==='catalog',limit=Number(root.dataset.limit);
  const stores=$('#stocks'),extra=$('#extra'),list=$('#label-items'),search=$('#label-search');
  const pages=$('#label-pages'),note=$('#label-issue'),only=$('#only-selected'),cat=$('#label-category');
  const total=$('#sticker-total'),form=$('#label-download'),download=form.querySelector('button');
  const format=new Intl.NumberFormat('ru-RU',{maximumFractionDigits:3});
  const pageSize=35;
  let page=0, items=[], matched=[], touched=false, storage=stores?.value, token='',busy=false;
  const amount=x=>stores?(x.balances[storage]||[null,null]):[x.count,x.amount];
  const visible=x=>x.changed||extra?.checked;
  const selected=()=>items.filter(x=>visible(x)&&x.qty>0&&x.label);
  function update(){
    let n=0,goods=0,invalid=false,missing=0;
    for(const x of items){
      if(!visible(x))continue;
      if(!x.label||(!x.qty&&amount(x)[0]==null))missing++;
      if(!Number.isInteger(x.qty)||x.qty<0||x.qty>limit)invalid=true;
      else if(x.qty>0){goods++;n+=x.qty;}
    }
    total.replaceChildren(el('span','','Товаров · '+format.format(goods)),el('b','',format.format(n)+' шт.'));
    const issue=invalid?'Проверьте количество. Допустимы целые числа от 0 до '+limit+'.':
      n>limit?'Максимум '+limit+' наклеек в одном файле. Уменьшите количество.':
      missing&&!manual?'Без количества или цены — '+missing+'. Проверьте остатки и укажите целое число вручную.':
      n||!items.length?'':'Выберите хотя бы один ценник.';
    note.textContent=issue;note.hidden=!issue;
    download.disabled=invalid||n>limit||n<1||busy;
    design.count(n);
  }
  function render(){
    const test=ui.filter(search.value,cat.value);
    matched=items.filter(x=>visible(x)&&test(x)&&(!only.checked||x.qty>0));
    const filtered=only.checked||search.value.trim()||cat.value;
    $('#label-filter').textContent=(filtered?'Для найденных · ':'Позиций · ')+matched.length;
    page=Math.min(page,Math.max(0,Math.ceil(matched.length/pageSize)-1));
    const slice=matched.slice(page*pageSize,page*pageSize+pageSize);
    list.replaceChildren();
    if(!matched.length)list.append(el('div','empty',filtered?'Ничего не найдено':manual?'Каталог пуст':'Нет товаров с изменением цены продажи.'));
    else{
      const head=el('div','label-row label-head');
      for(const value of ['Товар',stores?'Остаток':'Приход','Ценник','Копии'])head.append(el('span','',value));
      list.append(head);
    }
    for(const x of slice){
      const [count,original]=amount(x);
      const row=el('div','label-row'), name=el('label','sticker-name'), input=el('input'),pick=el('input'),title=el('span');
      pick.type='checkbox';pick.checked=x.qty>0;pick.disabled=!x.label;pick.setAttribute('aria-label','Выбрать '+x.name);
      title.append(el('b','',x.name),el('small','',[x.row?'Строка '+x.row:'',x.sku?'Арт. '+x.sku:'',x.barcode||'',x.changed?'':'Только себестоимость'].filter(Boolean).join(' · ')));
      name.append(pick,title);
      const stock=el('span',count===null?'warning-link':'muted',original!=null&&original!==''?format.format(Number(original)):'—');
      const price=el('button','plain label-value',x.label||'Нет цены');
      price.type='button';price.disabled=!x.label;price.title='Предпросмотр ценника';
      price.onclick=()=>{design.show(x);if(matchMedia('(max-width:990px)').matches)$('#print-edit').scrollIntoView({block:'center'});};
      input.type='number';input.inputMode='numeric';input.value=Number.isFinite(x.qty)?x.qty:'';input.step='1';input.min='0';input.max=String(limit);
      input.setAttribute('aria-label','Количество наклеек для '+x.name);input.disabled=!x.label;
      input.onfocus=()=>design.show(x);
      input.oninput=()=>{x.qty=input.valueAsNumber;pick.checked=x.qty>0;touched=true;update();};
      input.onchange=()=>{if(only.checked&&x.qty===0)render();};
      pick.onchange=()=>{
        x.qty=pick.checked?1:0;input.value=x.qty;touched=true;
        if(pick.checked)design.show(x);
        if(only.checked&&!pick.checked)render();else update();
      };
      row.append(name,stock,price,input);list.append(row);
    }
    ui.paginate(pages,page,pageSize,matched.length,k=>{page=k;render();list.scrollIntoView({block:'start'});});
    const preview=slice.find(x=>x.qty>0)||slice.find(x=>x.label);
    if(preview)design.show(preview);
    update();
  }
  function set(rows,qty){
    for(const x of rows)x.qty=!x.label?0:qty??(amount(x)[0]??0);
    render();
  }
  function setup(data){
    items=data.items;token=data.token||'';page=0;touched=false;
    search.value='';only.checked=false;
    if(manual){ui.warehouses(stores,data.stores);storage=stores.value;}
    ui.categories(cat,items);
    if(extra){
      $('#extra-choice').hidden=!items.some(x=>!x.changed);
      extra.checked=!items.some(x=>x.changed);
      extra.onchange=()=>{page=0;render();};
    }
    $('#by-amount').disabled=!!stores?.disabled;
    set(items,manual?0:null);
  }
  form.onsubmit=async e=>{
    const counts=selected().map(x=>[x.id,x.qty]);
    if(!counts.length||download.disabled){e.preventDefault();return;}
    const v=design.value();
    if(!v){e.preventDefault();return;}
    for(const [key,data] of Object.entries({...v,counts,catalog:token})){
      form.elements.namedItem(key).value=typeof data==='string'?data:JSON.stringify(data);
    }
    form.target=v.format==='print'?'_blank':'_self';
    if(v.format==='print')return;
    e.preventDefault();
    busy=true;update();
    const status=$('#download-name');status.textContent='Готовим файл…';
    try{
      const response=await fetch(form.action,{method:'POST',headers:{Accept:'application/json'},body:new FormData(form)});
      const match=/filename="([\w.-]+)"/i.exec(response.headers.get('Content-Disposition')||'');
      if(!response.ok||!match){
        const err=await response.json().catch(()=>({}));
        throw Error(err.error||'Сервис не выдал файл. Обновите страницу и повторите.');
      }
      const link=el('a'),url=URL.createObjectURL(await response.blob());
      link.href=url;link.download=match[1];
      document.body.append(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),60000);
      window.notify('Файл готов · '+match[1]);
      busy=false;update();
    }catch(error){
      busy=false;update();
      note.hidden=false;note.textContent=error instanceof TypeError?'Не удалось подключиться к сервису. Повторите выгрузку.':error.message;
    }
  };
  if(!list){update();return;}
  if(stores)stores.onchange=()=>{
    const next=stores.value;
    const apply=()=>{stores.value=next;storage=next;touched=false;page=0;set(manual?selected():items,null);};
    if(touched&&selected().length){
      stores.value=storage;
      window.confirmAction('Заменить введённое количество остатками выбранного склада'+(manual?' для отмеченных товаров?':'?'),apply);
    }else apply();
  };
  for(const [id,n] of [['#by-amount',null],['#by-one',1],['#by-zero',0]]){
    $(id).onclick=()=>{touched=true;set(matched,n);};
  }
  search.oninput=cat.onchange=only.onchange=()=>{page=0;render();};
  if(manual)ui.catalog(root.dataset.branch,setup,()=>!!selected().length);
  else setup({items:JSON.parse($('#label-data').textContent)});
})();
