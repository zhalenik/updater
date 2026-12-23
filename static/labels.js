'use strict';
(()=>{
  const $=s=>document.querySelector(s), root=$('#labels');
  if(!root)return;
  const items=JSON.parse($('#label-data').textContent), limit=Number(root.dataset.limit);
  const stores=$('#stocks'), extra=$('#extra'), list=$('#label-items'), search=$('#label-search');
  const pages=$('#label-pages'), note=$('#label-issue'), preview=$('#label-preview');
  const total=$('#sticker-total'), form=$('#label-download');
  const format=new Intl.NumberFormat('ru-RU',{maximumFractionDigits:3});
  const el=(tag,cls,text='')=>{const n=document.createElement(tag);n.className=cls;n.textContent=text;return n;};
  const pageSize=35;
  let page=0, matched=[], touched=false, storage=stores?.value;
  const amount=x=>stores?(x.balances[storage]||[null,null]):[x.count,x.amount];
  const visible=x=>x.changed||extra?.checked;
  const show=x=>{
    if(!x?.label){preview.textContent='—';return;}
    preview.textContent=x.label.slice(0,-2);
    const suffix=document.createElementNS('http://www.w3.org/2000/svg','tspan');
    suffix.setAttribute('font-size','62');suffix.textContent='р.';preview.append(suffix);
    preview.removeAttribute('textLength');preview.removeAttribute('lengthAdjust');
    if(preview.getComputedTextLength()>280){preview.setAttribute('textLength','280');preview.setAttribute('lengthAdjust','spacingAndGlyphs');}
    preview.setAttribute('y',x.label.includes(',')?'72':'76');
  };
  function update(){
    let n=0,goods=0,invalid=false,missing=0;
    for(const x of items){
      if(!visible(x))continue;
      if(!x.label||(!x.qty&&amount(x)[0]==null))missing++;
      if(!Number.isInteger(x.qty)||x.qty<0||x.qty>limit)invalid=true;
      else if(x.qty>0){goods++;n+=x.qty;}
    }
    total.replaceChildren(el('span','','Товаров · '+format.format(goods)),el('b','',format.format(n)+' шт.'));
    const issue=invalid?'Проверьте количество. Допустимы только целые числа от 0 до '+limit+'.':
      n>limit?'Максимум '+limit+' наклеек в одном файле. Уменьшите количество.':
      missing?'Без количества или цены — '+missing+'. Проверьте остатки и укажите целое число вручную.':
      n?'':'Выберите хотя бы один ценник.';
    note.textContent=issue;note.hidden=!issue;
    for(const b of form.querySelectorAll('button'))b.disabled=invalid||n>limit||n<1;
  }
  function render(){
    const q=search.value.trim().toLocaleLowerCase('ru');
    matched=items.filter(x=>visible(x)&&(!q||(x.name+' '+x.sku+' '+x.label).toLocaleLowerCase('ru').includes(q)));
    $('#label-filter').textContent=q?'Найдено позиций — '+matched.length+'. Кнопки изменяют найденные строки. В файл войдут все выбранные товары.':'';
    const slice=matched.slice(page*pageSize,page*pageSize+pageSize);
    list.replaceChildren();pages.replaceChildren();
    if(!matched.length)list.append(el('div','empty',q?'Ничего не найдено':'Нет товаров с изменением цены продажи.'));
    else{
      const head=el('div','label-row label-head');
      for(const value of ['Товар',stores?'Остаток':'Приход','Ценник','Копии'])head.append(el('span','',value));
      list.append(head);
    }
    for(const x of slice){
      const [count,original]=amount(x);
      const row=el('div','label-row'), name=el('div','sticker-name'), input=el('input','');
      name.append(el('b','',x.name),el('small','',['Строка '+x.row,x.sku?'Арт. '+x.sku:'',x.changed?'':'Только себестоимость'].filter(Boolean).join(' · ')));
      const stock=el('span',count===null?'warning-link':'muted',original!=null&&original!==''?format.format(Number(original)):'—');
      const price=el('button','plain label-value',x.label||'Нет цены');
      price.type='button';price.disabled=!x.label;price.title='Предпросмотр ценника';
      price.onclick=()=>show(x);
      input.type='number';input.inputMode='numeric';input.value=Number.isFinite(x.qty)?x.qty:'';input.step='1';input.min='0';input.max=String(limit);
      input.setAttribute('aria-label','Количество наклеек для '+x.name);input.disabled=!x.label;
      input.onfocus=()=>show(x);
      input.oninput=()=>{x.qty=input.valueAsNumber;touched=true;update();};
      row.append(name,stock,price,input);list.append(row);
    }
    if(matched.length>pageSize){
      const nav=el('div','actions');
      for(const [direction,text] of [[-1,'Назад'],[1,'Дальше']]){
        const btn=el('button','btn tiny',text);
        btn.type='button';btn.disabled=direction<0?page===0:(page+1)*pageSize>=matched.length;
        btn.onclick=()=>{page+=direction;render();list.scrollIntoView({block:'start'});};
        nav.append(btn);
      }
      pages.append(el('span','',(page*pageSize+1)+'–'+(page*pageSize+slice.length)+' из '+matched.length),nav);
    }
    show(slice.find(x=>x.qty>0)||slice.find(x=>x.label));
    update();
  }
  function set(rows,qty){
    for(const x of rows)x.qty=!x.label?0:qty??(amount(x)[0]??0);
    render();
  }
  if(extra){
    $('#extra-choice').hidden=!items.some(x=>!x.changed);
    extra.checked=!items.some(x=>x.changed);
    extra.onchange=()=>{page=0;render();};
  }
  if(stores)stores.onchange=()=>{
    const next=stores.value;
    const apply=()=>{stores.value=next;storage=next;touched=false;page=0;set(items,null);};
    if(touched){
      stores.value=storage;
      window.confirmAction('Заменить введённое количество остатками выбранного склада?',apply);
    }else apply();
  };
  for(const [id,n] of [['#by-amount',null],['#by-one',1],['#by-zero',0]]){
    $(id).onclick=()=>{touched=true;set(matched,n);};
  }
  search.oninput=()=>{page=0;render();};
  form.onsubmit=e=>{
    const counts=items.filter(x=>visible(x)&&x.qty>0&&x.label).map(x=>[x.id,x.qty]);
    if(!counts.length||e.submitter?.disabled){e.preventDefault();return;}
    $('#label-counts').value=JSON.stringify(counts);
  };
  set(items,null);
})();
