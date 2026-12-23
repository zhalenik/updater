'use strict';
(()=>{
  const $=(s,node=document)=>node.querySelector(s), $$=(s,node=document)=>[...node.querySelectorAll(s)];
  const root=$('#labels');
  if(!root)return;
  const {el,send}=window.CatalogPicker;
  const clone=v=>JSON.parse(JSON.stringify(v));
  const read=id=>JSON.parse($(id).textContent);
  const base=read('#print-default'),tmpl=$('#template-list'),mode=$('#output-type');
  const dialog=$('#design-dialog'),params=$('#print-params'),output=$('#export-dialog');
  const board=$('#canvas-area'),frames=$('#frames'),layer=$('#current-tag'),add=$('#add-kind');
  const field=(kind,x,y,w,h,size,bold=true)=>({...base.fields[0],kind,x,y,w,h,size,bold});
  const factory=[
    ['Только цена · 30 × 10',base],
    ['Товар и цена · 40 × 25',{...base,width:40,height:25,fields:[field('name',2,1.3,36,9,3,false),field('price',2,10.8,36,12,8)]}],
    ['Штрихкод · 58 × 40',{...base,width:58,height:40,fields:[field('name',2,2,54,10,3.8),field('price',2,12,54,12,8),field('bars',2,25,54,9,3),field('barcode',2,34.2,54,4,2.4,false)]}],
    ['На полку · 70 × 45',{...base,width:70,height:45,currency:' ₽',fields:[field('name',3,2,64,13,4),field('line',3,15.5,64,.25,1),field('price',3,16,64,20,12),{...field('sku',3,37,35,5,3,false),align:'left'},{...field('date',38,37,29,5,3,false),align:'right'}]}],
    ['С QR-кодом · 58 × 30',{...base,width:58,height:30,fields:[field('name',2,2,54,8,2.8),field('price',2,11,34,16,8),field('qr',37,10,19,19,2)]}]
  ];
  const initial={paper:'roll',sheetWidth:210,sheetHeight:297,landscape:false,marginX:6,marginY:6,gapX:2,gapY:2,offset:0,outline:false,
    dpi:203,gap:2,threshold:160,mono:false,columns:['price'],repeat:true,header:true,numeric:false,delimiter:';'};
  const textModes=['niimbot','xlsx','csv'],paperModes=['print','pdf'];
  const files={niimbot:'Скачать для NIIMBOT',xlsx:'Скачать Excel',csv:'Скачать CSV',pdf:'Скачать PDF',print:'Открыть для печати',png:'Скачать ZIP',zpl:'Скачать ZPL',tspl:'Скачать PRN'};
  const details={
    niimbot:'Импортируйте Excel в NIIMBOT. Привяжите поля к столбцам в приложении. Графический макет и шрифты остаются в редакторе.',
    xlsx:'Таблица данных для шаблона вашего приложения. Для печати с оформлением выберите PDF или PNG.',
    csv:'Файл данных UTF-8 с BOM. Проверьте разделитель в программе импорта. Оформление задаётся в программе печати.',
    print:'Откроем PDF в новой вкладке. В окне печати выберите принтер, реальный размер и масштаб 100%.',
    pdf:'Размеры указаны в миллиметрах. Печатайте в масштабе 100% без подгонки под страницу.',
    zpl:'Zebra и совместимые принтеры. В файл ZPL попадёт растровое изображение с заданным числом копий. Сверьте DPI с принтером.',
    tspl:'Для принтеров с TSPL. Файл PRN содержит двоичные команды BITMAP и количество копий. Проверьте зазор и DPI.',
    png:'В ZIP будет по одному изображению каждого товара. Количество копий указано в имени файла после x.'
  };
  const names=Object.fromEntries([...add.options].map(opt=>[opt.value,opt.text]));
  const boxes=$$('[data-prop]',dialog);
  const mm=n=>Number(n.toFixed(2)).toLocaleString('ru');
  const dims=d=>mm(d.width)+' × '+mm(d.height)+' мм';
  const rounded=n=>Math.round(n*1000)/1000;
  const clamp=(n,lo,hi)=>rounded(Math.max(lo,Math.min(hi,n)));
  const printer=t=>['zpl','tspl'].includes(t);
  const str=v=>String(v||'').slice(0,350);
  let saved=read('#print-presets'),design=clone(base),adjust=clone(base),opts=clone(initial),active=0,count=0;
  let row={retail:'1990',old:'2190',sku:'A-01',barcode:'4600000000001',name:'Шампунь увлажняющий, 250 мл',category:'Уход за волосами',unit:'шт'};
  let previewTimer,serial=0,dirty=false,chosen='p0',lastType=mode.value;
  const optionsByMode={};
  function warn(node,msg=''){node.textContent=msg;node.hidden=!msg;}
  const stored=()=>saved.find(s=>'u'+s.id===chosen);
  function showPresets(){
    tmpl.replaceChildren();
    function group(name,list){
      const o=el('optgroup');o.label=name;
      for(const [text,key] of list)o.append(new Option(text,key));
      tmpl.append(o);
    }
    group('Готовые',factory.map(([name],i)=>[name,'p'+i]));
    if(saved.length)group('Мои шаблоны',saved.map(s=>[s.name,'u'+s.id]));
    if(dirty)tmpl.append(new Option('Свой макет · '+dims(design),'draft'));
    tmpl.value=dirty?'draft':chosen;
  }
  function loadPreset(id){
    if(id==='draft')return;
    chosen=id;dirty=false;
    const preset=stored();
    if(preset){
      design=clone(preset.content.layout);opts={...clone(initial),...clone(preset.content.params)};
      mode.value=lastType=preset.content.format;
    }else{
      design=clone(factory[Number(id.slice(1))][1]);
      if(textModes.includes(mode.value)&&id!=='p0')mode.value=lastType='pdf';
    }
    showPresets();refresh();
  }
  tmpl.onchange=()=>{
    const id=tmpl.value;
    if(dirty){tmpl.value='draft';window.confirmAction('Заменить текущий макет? Несохранённые изменения пропадут.',()=>loadPreset(id),'Заменить');}
    else loadPreset(id);
  };
  mode.onchange=()=>{
    optionsByMode[lastType]=clone(opts);
    opts=clone(optionsByMode[mode.value]||initial);
    lastType=mode.value;refresh();
  };
  function grid(layout,p){
    if(p.paper==='roll')return {title:'Рулон · '+dims(layout),capacity:1};
    const papers={a4:[210,297],a5:[148,210],a6:[105,148],letter:[215.9,279.4]};
    let [w,h]=papers[p.paper]||[p.sheetWidth,p.sheetHeight];
    if(p.landscape)[w,h]=[h,w];
    const x=Math.floor((w-2*p.marginX+p.gapX+.00001)/(layout.width+p.gapX));
    const y=Math.floor((h-2*p.marginY+p.gapY+.00001)/(layout.height+p.gapY));
    if(!(x>0&&y>0))return {error:'Этикетка не помещается на листе. Измените отступы, размер или ориентацию.'};
    if(p.offset>=x*y)return {error:'На листе '+x*y+' мест. Уменьшите число пропусков.'};
    return {title:(p.paper==='custom'?mm(w)+' × '+mm(h)+' мм':p.paper.toUpperCase())+' · '+x+' × '+y+' · '+(x*y)+' шт. на листе',capacity:x*y};
  }
  function summary(){
    const t=mode.value;
    let msg='';
    $('#download-name').textContent=files[t];
    $('#niimbot-help').hidden=t!=='niimbot';
    if(textModes.includes(t)){
      msg=opts.columns.map(k=>names[k]).join(', ')+' · '+(opts.repeat?'по строке на наклейку':'с количеством')+'. Шрифт и макет задаются в приложении печати.';
    }else if(paperModes.includes(t)){
      const g=grid(design,opts);
      msg=g.error||g.title+(count&&opts.paper!=='roll'?' · листов '+Math.ceil((count+opts.offset)/g.capacity):'')+'. Масштаб 100%.';
    }else{
      msg=opts.dpi+' DPI · '+(t==='png'?'по PNG на товар, копии в имени файла.':'команды для совместимого принтера.');
    }
    $('#print-summary').textContent=msg;
  }
  function requestImage(editor){
    clearTimeout(previewTimer);
    const k=++serial, field=editor?adjust:design, sample=$(editor?'#design-preview':'#print-sample');
    const t=mode.value, thermal=printer(t)||t==='png';
    const isMono=printer(t)||(t==='png'&&opts.mono);
    const error=$(editor?'#canvas-validation':'#print-error');
    const data={branch:str(root.dataset.title)};
    for(const key of ['name','retail','old','category','barcode','sku','unit'])data[key]=str(row[key]);
    if(editor)$('#live-name').textContent=data.name;
    sample.classList.add('updating');
    previewTimer=setTimeout(async()=>{
      try{
        const src=await send('/api/labels/preview/',{layout:JSON.stringify(field),params:JSON.stringify({...opts,mono:isMono}),thermal:thermal?'1':'0',example:JSON.stringify(data)},true);
        if(k!==serial)return;
        sample.src=src;sample.hidden=false;warn(error);
        if(!editor)$('#print-edit span').hidden=true;
      }catch(e){
        if(k!==serial)return;
        sample.hidden=true;warn(error,e.message);
        if(!editor){$('#print-edit span').hidden=false;$('#print-edit span').textContent='Настроить макет';}
      }finally{if(k===serial)sample.classList.remove('updating');}
    },editor?220:150);
  }
  function refresh(){
    $('#print-measure').textContent=dims(design)+(design.fields.length===1&&design.fields[0].kind==='price'?' · цифры до '+mm(design.fields[0].size)+' мм':'');
    summary();requestImage(false);
  }
  function collect(){
    const p={...opts},f=params.elements;
    for(const k of Object.keys(initial)){
      const c=f.namedItem(k);
      if(k==='columns')p.columns=$$('[name=columns]:checked',params).map(v=>v.value);
      else p[k]=c.type==='checkbox'?c.checked:typeof initial[k]==='number'?Number(c.value):c.value;
    }
    if(p.delimiter==='tab')p.delimiter='\t';
    return p;
  }
  function estimate(){
    const p=collect(),f=params.elements;
    $('#sheet-settings').hidden=p.paper==='roll';
    $('#custom-sheet').hidden=p.paper!=='custom';
    $('#threshold').hidden=mode.value==='png'&&!p.mono;
    const g=grid(design,p);
    $('#page-estimate').textContent=g.error||g.title;
    $('#page-estimate').classList.toggle('amber',!!g.error);
    $('#pixels').textContent=Math.round(design.width*p.dpi/25.4)+' × '+Math.round(design.height*p.dpi/25.4)+' пикселей · до 500 разных позиций';
    f.currency.disabled=f.cents.disabled=p.numeric;
    for(const c of $$('input[type=number]',params)){
      c.disabled=!!c.closest('[hidden]');c.required=!c.disabled;
    }
    warn($('.notice',params));
  }
  function configure(){
    $('#export-title').textContent=mode.selectedOptions[0].text;
    $('#export-desc').textContent=details[mode.value];
    for(const v of $$('[data-modes]',params))v.hidden=!v.dataset.modes.split(' ').includes(mode.value);
    for(const [k,v] of Object.entries({...opts,currency:design.currency,cents:design.cents})){
      const c=params.elements.namedItem(k);
      if(k==='columns')for(const check of $$('[name=columns]',params))check.checked=v.includes(check.value);
      else if(c.type==='checkbox')c.checked=v;
      else c.value=v==='\t'?'tab':String(v);
    }
    estimate();output.showModal();
  }
  $('#edit-output').onclick=configure;
  params.oninput=estimate;
  params.onsubmit=e=>{
    e.preventDefault();
    const p=collect(),f=params.elements;
    const error=paperModes.includes(mode.value)?grid(design,p).error:!p.columns.length?'Выберите хотя бы один столбец.':'';
    if(error){warn($('.notice',params),error);return;}
    opts=p;
    if(textModes.includes(mode.value)){
      design.currency=f.currency.value;
      design.cents=f.cents.checked;
    }
    output.close();refresh();
  };
  function sizeBoard(){
    const area=$('#canvas-frame'),maxW=Math.max(area.clientWidth-48,100),maxH=Math.max(200,Math.min(430,window.innerHeight*.48));
    const scale=Math.min(maxW/adjust.width,maxH/adjust.height);
    board.style.width=(adjust.width*scale)+'px';board.style.height=(adjust.height*scale)+'px';
  }
  new ResizeObserver(()=>{if(dialog.open)sizeBoard();}).observe($('#canvas-frame'));
  function bound(b){
    b.w=clamp(b.w,1,adjust.width);b.h=clamp(b.h,b.kind==='line'?.1:1,adjust.height);
    b.x=clamp(b.x,0,adjust.width-b.w);b.y=clamp(b.y,0,adjust.height-b.h);
    b.size=clamp(b.size,.5,120);
    return b;
  }
  function position(n,b){
    for(const [css,key,range] of [['left','x','width'],['top','y','height'],['width','w','width'],['height','h','height']]){
      n.style[css]=100*b[key]/adjust[range]+'%';
    }
  }
  function controls(){
    const b=adjust.fields[active];
    for(const c of boxes){
      const k=c.dataset.prop;
      if(c.type==='checkbox')c.checked=b[k];
      else c.value=String(b[k]);
    }
    const graphic=['bars','qr'].includes(b.kind);
    $('#tag-text').hidden=!graphic&&b.kind!=='text';
    $('#tag-text span').textContent=graphic?'Значение для кода':'Свой текст';
    $('#tag-text small').textContent=graphic?'Пустое поле берёт штрихкод товара либо артикул. Текст здесь заменит их у всех товаров.':'Одинаково на каждом ценнике.';
    $('#font-tools').hidden=graphic||['box','line'].includes(b.kind);
    $('#drop-tag').disabled=adjust.fields.length===1;
    $('#add-tag').disabled=adjust.fields.length>=20;
    $('#up-layer').disabled=active===adjust.fields.length-1;
    $('#down-layer').disabled=!active;
    layer.value=String(active);
    [...frames.children].forEach((n,i)=>n.classList.toggle('active',i===active));
  }
  function select(index){
    active=index;controls();
  }
  function move(e,n,index){
    if(e.button!==0||!e.isPrimary)return;
    e.preventDefault();select(index);
    n.focus({preventScroll:true});
    const b=adjust.fields[index],before={...b},area=board.getBoundingClientRect();
    const stretch=e.target.classList.contains('resize-tag');
    const x=e.clientX,y=e.clientY;
    n.setPointerCapture(e.pointerId);
    n.onpointermove=ev=>{
      if(ev.pointerId!==e.pointerId)return;
      const dx=(ev.clientX-x)*adjust.width/area.width;
      const dy=(ev.clientY-y)*adjust.height/area.height;
      const step=v=>Math.round(v*10)/10;
      if(stretch){
        b.w=Math.min(step(before.w+dx),adjust.width-before.x);
        b.h=Math.min(step(before.h+dy),adjust.height-before.y);
      }else{
        b.x=step(before.x+dx);b.y=step(before.y+dy);
      }
      bound(b);position(n,b);controls();
      n.classList.add('moving');
      $('#design-preview').classList.add('updating');
    };
    n.onlostpointercapture=()=>{
      n.onpointermove=null;n.onlostpointercapture=null;
      n.classList.remove('moving');
      requestImage(true);
    };
  }
  function paint(){
    sizeBoard();frames.replaceChildren();layer.replaceChildren();
    adjust.fields.forEach((b,index)=>{
      const name=(index+1)+' · '+names[b.kind];
      layer.append(new Option(name,index));
      const n=el('button','tag-frame'),handle=el('span','resize-tag');
      n.type='button';n.title=name;n.setAttribute('aria-label',name);handle.title='Потяните, чтобы изменить размер';
      n.append(handle);position(n,b);frames.append(n);
      n.onpointerdown=e=>move(e,n,index);
      n.onfocus=()=>select(index);
      n.onkeydown=e=>{
        const arrows={ArrowDown:[0,1],ArrowUp:[0,-1],ArrowLeft:[-1,0],ArrowRight:[1,0]};
        if(!Object.hasOwn(arrows,e.key))return;
        e.preventDefault();
        const [dx,dy]=arrows[e.key],k=e.shiftKey?1:.1;
        b.x+=k*dx;b.y+=k*dy;
        bound(b);position(n,b);controls();requestImage(true);
      };
    });
    controls();requestImage(true);
  }
  for(const dim of ['width','height']){
    const c=$('#tag-'+dim);
    c.onchange=()=>{
      const v=c.valueAsNumber;
      if(!Number.isFinite(v)){c.value=adjust[dim];return;}
      const next=clamp(v,Number(c.min),Number(c.max)),scale=next/adjust[dim];
      adjust[dim]=next;c.value=String(next);
      for(const b of adjust.fields){
        if(dim==='width'){b.x*=scale;b.w*=scale;}
        else{b.y*=scale;b.h*=scale;}
        bound(b);
      }
      paint();
    };
  }
  $('#tag-currency').onchange=e=>{adjust.currency=e.target.value;requestImage(true);};
  $('#tag-cents').onchange=e=>{adjust.cents=e.target.checked;requestImage(true);};
  $('#no-frames').onchange=e=>{frames.hidden=e.target.checked;};
  for(const c of boxes){
    const k=c.dataset.prop;
    c.oninput=()=>{
      if(c.type==='number'&&!Number.isFinite(c.valueAsNumber))return;
      const b=adjust.fields[active];
      b[k]=c.type==='number'?c.valueAsNumber:c.type==='checkbox'?c.checked:c.value;
      if(k==='w')b.w=Math.min(adjust.width-b.x,b.w);
      if(k==='h')b.h=Math.min(adjust.height-b.y,b.h);
      bound(b);position(frames.children[active],b);
      requestImage(true);
    };
    c.onchange=()=>controls();
  }
  layer.onchange=()=>select(Number(layer.value));
  $('#add-tag').onclick=()=>{
    if(adjust.fields.length>=20)return;
    const k=add.value,w=adjust.width,h=adjust.height;
    const height=k==='line'?.25:k==='box'?h-1:Math.max(h*.31,2);
    const b=field(k,.5,k==='box'?.5:(h-height)/2,w-1,height,Math.min(4,height*.60),k==='price');
    if(k==='text')b.text='Свой текст';
    adjust.fields.push(bound(b));active=adjust.fields.length-1;
    frames.hidden=$('#no-frames').checked=false;paint();
  };
  $('#drop-tag').onclick=()=>{
    if(adjust.fields.length<2)return;
    adjust.fields.splice(active,1);active=Math.max(0,active-1);paint();
  };
  for(const [btn,dir] of [['#down-layer',-1],['#up-layer',1]]){
    $(btn).onclick=()=>{
      const a=adjust.fields,b=a.splice(active,1)[0];active=dir<0?0:active+1;a.splice(active,0,b);paint();
    };
  }
  function editor(){
    adjust=clone(design);active=0;
    for(const key of ['width','height','currency'])$('#tag-'+key).value=String(adjust[key]);
    $('#tag-cents').checked=adjust.cents;
    $('#delete-template').hidden=!stored();
    frames.hidden=$('#no-frames').checked=false;
    $('#design-preview').hidden=true;
    warn($('#canvas-validation'));
    dialog.showModal();paint();
  }
  $('#print-edit').onclick=$('#edit-design').onclick=editor;
  dialog.onclose=()=>refresh();
  const save=$('#save-layout'),form=$('form',save);
  function validate(layout){
    if(!layout.fields.some(b=>['price','sku','barcode','name','category','unit','old','date','branch','qr','bars'].includes(b.kind)||(b.kind==='text'&&b.text.trim())))return 'Добавьте данные для печати.';
    return '';
  }
  $('#accept-design').onclick=()=>{
    const error=validate(adjust);
    if(error){warn($('#canvas-validation'),error);return;}
    if(JSON.stringify(adjust)!==JSON.stringify(design)){design=clone(adjust);dirty=true;showPresets();}
    dialog.close();
  };
  $('#delete-template').onclick=()=>{
    const selected=stored();if(!selected)return;
    window.confirmAction('Удалить шаблон «'+selected.name+'» из кабинета?',async()=>{
      try{
        const reply=await send('/api/labels/templates/',{action:'delete',id:selected.id});
        saved=reply.templates;dialog.close();loadPreset('p0');
      }catch(e){warn($('#canvas-validation'),e.message);}
    },'Удалить');
  };
  $('#save-template').onclick=()=>{
    const error=validate(adjust);
    if(error){warn($('#canvas-validation'),error);return;}
    const current=stored();
    form.elements.namedItem('name').value=current?current.name:'';
    form.elements.overwrite.checked=!!current;
    form.elements.overwrite.closest('label').hidden=!current;
    warn($('.notice',save));save.showModal();
  };
  form.onsubmit=async e=>{
    e.preventDefault();
    const btn=$('[type=submit]',form);btn.disabled=true;
    try{
      const data={name:form.elements.namedItem('name').value,format:mode.value,params:JSON.stringify(opts),layout:JSON.stringify(adjust)};
      if(form.elements.overwrite.checked&&stored())data.id=stored().id;
      const reply=await send('/api/labels/templates/',data);
      saved=reply.templates;save.close();dialog.close();loadPreset('u'+reply.selected);
    }catch(e){warn($('.notice',save),e.message);}
    finally{btn.disabled=false;}
  };
  window.PrintDesigner={
    show(x){row=x;requestImage(false);},
    count(n){count=n;summary();},
    value(){
      if(paperModes.includes(mode.value)&&grid(design,opts).error){configure();return null;}
      return {format:mode.value,layout:design,params:opts};
    }
  };
  showPresets();refresh();
})();
