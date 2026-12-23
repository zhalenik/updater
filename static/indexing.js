'use strict';
(()=>{
  const $=s=>document.querySelector(s),root=$('#indexing');
  if(!root)return;
  const ui=window.CatalogPicker,{el}=ui,stores=$('#index-stores'),category=$('#index-category');
  const search=$('#index-search'),list=$('#index-items'),only=$('#index-only'),area=$('#index-rule'),f=area.elements;
  const submit=$('#index-rule [type=submit]'),err=$('#index-rule .notice'),limit=Number(root.dataset.limit);
  let page=0,all=[],matched=[],token='',busy=false;
  const selected=new Set(),size=35;
  const fmt=n=>n==null||n===''?'—':Number(n).toLocaleString('ru-RU',{maximumFractionDigits:3});
  const amount=x=>stores.value?x.balances[stores.value]?.[1]:null;
  function warn(msg=''){err.textContent=msg;err.hidden=!msg;}
  function summary(){
    const n=selected.size;
    $('#index-count').textContent=fmt(n)+' поз.';
    $('#index-status').textContent='Найдено · '+fmt(matched.length)+' / в списке · '+fmt(n);
    submit.disabled=!n||n>limit||busy;
    $('#index-see').disabled=$('#index-clear').disabled=!n;
    $('#index-add').disabled=!matched.some(x=>!selected.has(x.id));
    $('#index-remove').disabled=!matched.some(x=>selected.has(x.id));
    warn(n>limit?'Выберите не более '+limit+' товаров.':'');
  }
  function render(){
    const test=ui.filter(search.value,category.value);
    matched=all.filter(x=>test(x)&&(!only.checked||selected.has(x.id))&&(!stores.value||Number(amount(x))>0));
    page=Math.min(page,Math.max(0,Math.ceil(matched.length/size)-1));
    list.replaceChildren();
    if(!matched.length)list.append(el('div','empty','Ничего не найдено. Измените условия отбора.'));
    else{
      const head=el('div','label-row label-head index-row');
      for(const value of ['Товар',stores.value?'Остаток':'','Продажа'])head.append(el('span','',value));
      list.append(head);
    }
    for(const x of matched.slice(page*size,(page+1)*size)){
      const row=el('div','label-row index-row'),label=el('label','sticker-name'),name=el('span'),pick=el('input');
      pick.type='checkbox';pick.checked=selected.has(x.id);pick.setAttribute('aria-label','Выбрать '+x.name);
      name.append(el('b','',x.name),el('small','',[x.sku?'Арт. '+x.sku:'',x.barcode,x.category].filter(Boolean).join(' · ')));
      label.append(pick,name);
      pick.onchange=()=>{
        if(pick.checked)selected.add(x.id);else selected.delete(x.id);
        if(only.checked)render();else summary();
      };
      row.append(label,el('span','muted',stores.value?fmt(amount(x)):''),el('b','',x.label||'—'));
      list.append(row);
    }
    ui.paginate($('#index-pager'),page,size,matched.length,k=>{page=k;render();list.scrollIntoView({block:'start'});});
    summary();
  }
  function reset(){page=0;render();}
  category.onchange=stores.onchange=only.onchange=search.oninput=reset;
  $('#index-add').onclick=()=>{matched.forEach(x=>selected.add(x.id));render();};
  $('#index-remove').onclick=()=>{matched.forEach(x=>selected.delete(x.id));render();};
  $('#index-see').onclick=()=>{
    only.checked=true;search.value=stores.value=category.value='';reset();list.scrollIntoView({block:'start'});
  };
  $('#index-clear').onclick=()=>{selected.clear();only.checked=false;reset();};
  function params(){
    const source=f.source.value,adjust=f.adjust.value;
    $('#index-formula').textContent=source==='index'?'Плюс увеличит цену, минус уменьшит. Для одного округления введите 0.':source==='margin'?'Доля прибыли в цене продажи. Укажите от 0% до 99,9999%.':'На сколько процентов цена выше текущей себестоимости.';
    f.percent.placeholder=source==='index'?'Например, 7 или −5':source==='markup'?'Например, 70':'Например, 35';
    $('#index-round').hidden=adjust==='none';
    const pretty=adjust==='pretty';
    $('#index-round span').textContent=pretty?'Окончание':'Шаг, ₽';
    f.step.replaceChildren(...(pretty?[99,999]:[1,10,100,1000]).map(n=>new Option(pretty?'…'+n:String(n),n)));
    if(!pretty)f.step.value='10';
  }
  f.source.onchange=f.adjust.onchange=params;params();
  area.onsubmit=async e=>{
    e.preventDefault();if(busy||submit.disabled)return;
    const pricing={source:f.source.value,percent:f.percent.value.trim().replace('−','-'),only_up:f.only_up.checked,adjust:f.adjust.value,step:Number(f.step.value),direction:f.direction.value};
    busy=true;summary();area.setAttribute('aria-busy','true');
    try{
      const r=await fetch(location.pathname,{method:'POST',headers:{'X-CSRFToken':f.csrfmiddlewaretoken.value,'Content-Type':'application/json'},body:JSON.stringify({branch:root.dataset.branch,catalog:token,ids:[...selected],pricing})});
      const data=await r.json().catch(()=>({}));
      if(!r.ok||!data.url)throw Error(data.error||'Обновите страницу и повторите.');
      location.assign(data.url);
    }catch(error){busy=false;area.removeAttribute('aria-busy');summary();warn(error instanceof TypeError?'Проверьте подключение к сети.':error.message);}
  };
  ui.catalog(root.dataset.branch,data=>{
    all=data.items;token=data.token;selected.clear();search.value='';only.checked=false;
    ui.warehouses(stores,data.stores,true);ui.categories(category,all);reset();
  },()=>!!selected.size);
})();
