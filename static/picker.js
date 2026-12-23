'use strict';
(()=>{
  const $=s=>document.querySelector(s);
  function el(tag,cls='',text=''){
    const n=document.createElement(tag);n.className=cls;n.textContent=text;return n;
  }
  async function send(url,data,raw=false){
    const headers={'Accept':raw?'image/png, application/json':'application/json'};
    if(data)headers['X-CSRFToken']=$('[name=csrfmiddlewaretoken]').value;
    let r;
    try{r=await fetch(url,{headers,method:data?'POST':'GET',body:data?new URLSearchParams(data):undefined});}
    catch{throw Error('Не удалось подключиться к сервису. Проверьте сеть и повторите.');}
    if(raw&&r.ok&&r.headers.get('content-type')==='image/png'){
      const blob=await r.blob();
      return new Promise((ok,fail)=>{
        const reader=new FileReader();reader.onload=()=>ok(reader.result);reader.onerror=()=>fail(Error('Не удалось получить пример.'));
        reader.readAsDataURL(blob);
      });
    }
    const result=await r.json().catch(()=>({}));
    if(!r.ok||result.error)throw Error(result.error||'Ошибка сервиса. Обновите страницу и повторите.');
    return result;
  }
  function catalog(branch,receive,chosen){
    const area=$('#catalog-area'),msg=$('#catalog-status'),refresh=$('#refresh-catalog'),error=$('#catalog-problem');
    if(!branch||!refresh)return;
    async function read(force){
      refresh.disabled=true;error.hidden=true;msg.textContent='Загружаем каталог…';area.hidden=true;
      try{
        let d=await send('/api/labels/catalog/',{branch,force:force?'1':'0'});
        for(let i=0;['reading','queued'].includes(d.state)&&i<160;i++){
          msg.textContent=d.message+'…';
          await new Promise(resolve=>setTimeout(resolve,i<6?950:1600));
          d=await send('/api/labels/status/?branch='+encodeURIComponent(branch));
        }
        if(d.state!=='ready')throw Error(d.state==='failed'?d.message:'Каталог загружается дольше обычного. Нажмите «Обновить каталог».');
        msg.textContent='Товаров — '+d.items.length+' · данные на '+d.at+' МСК';
        receive(d);area.hidden=false;
      }catch(e){error.textContent=e.message;error.hidden=false;msg.textContent='Каталог недоступен';}
      finally{refresh.disabled=false;}
    }
    refresh.onclick=()=>{
      if(chosen())window.confirmAction('Загрузить новые данные? Текущий выбор товаров будет сброшен.',()=>read(true),'Обновить');
      else read(true);
    };
    read(false);
  }
  function categories(select,rows,empty='Все категории'){
    const values=[...new Set(rows.map(x=>x.category||'Без категории'))].sort((a,b)=>a.localeCompare(b,'ru'));
    select.replaceChildren(new Option(empty,''),...values.map(v=>new Option(v,v)));
    select.closest('label').hidden=values.length<2;
  }
  function warehouses(select,stores,all=false){
    select.replaceChildren();
    select.disabled=!stores.length;
    if(all)select.append(new Option('Все товары филиала',''));
    else if(!stores.length)select.append(new Option('Остатки недоступны',''));
    for(const s of stores)select.append(new Option(s.title,s.id));
    const typical=stores.find(s=>s.title.trim().toLowerCase()==='товары');
    if(!all&&typical)select.value=String(typical.id);
  }
  const norm=s=>s.toLocaleLowerCase('ru').replace(/ё/g,'е').trim();
  function filter(q,cat=''){
    const words=norm(q).split(/\s+/);
    return x=>{
      if(cat&&(x.category||'Без категории')!==cat)return false;
      const hay=norm([x.name,x.sku,x.barcode,x.category,x.label].join(' '));
      return words.every(w=>hay.includes(w));
    };
  }
  function paginate(pages,page,size,count,go){
    pages.replaceChildren();
    if(count<=size)return;
    const nav=el('div','actions');
    for(const [delta,text] of [[-1,'Назад'],[1,'Дальше']]){
      const btn=el('button','btn tiny',text);
      btn.type='button';btn.disabled=delta<0?page===0:(page+1)*size>=count;
      btn.onclick=()=>go(page+delta);
      nav.append(btn);
    }
    pages.append(el('span','',(page*size+1)+'–'+Math.min(count,(page+1)*size)+' из '+count),nav);
  }
  window.CatalogPicker={el,send,catalog,categories,warehouses,filter,paginate};
})();
