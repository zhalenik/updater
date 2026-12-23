'use strict';
(() => {
  const box=document.getElementById('scanner');
  if(!box)return;
  const $=s=>box.querySelector(s);
  const video=$('video'),message=$('#scan-message'),idle=$('#scan-idle'),tools=$('.scan-tools');
  const cameras=$('#scan-camera'),zoom=$('#scan-zoom'),light=$('#scan-light');
  const photo=$('#scan-image'),pick=$('#scan-photo'),retry=$('#scan-retry');
  const formats=['ean_13','ean_8','upc_a','upc_e','code_128','code_39','code_93','itf','codabar'];
  let input=null,current=null,remembered='';
  const active=s=>s===current&&box.open;
  const stop=stream=>stream?.getTracks().forEach(track=>track.stop());
  const status=(s,text)=>{if(active(s)&&message.textContent!==text)message.textContent=text;};
  function reset(){
    const s=current;
    current=null;
    if(s){
      clearTimeout(s.timer);clearTimeout(s.timeout);
      s.resolve?.(null);s.worker?.terminate();
      stop(s.stream);
      s.canvas.width=s.canvas.height=0;
    }
    video.pause();video.srcObject=null;
    idle.hidden=false;tools.hidden=true;cameras.hidden=true;
    light.hidden=true;light.setAttribute('aria-pressed','false');
    zoom.parentElement.hidden=true;cameras.replaceChildren();
    photo.value='';pick.disabled=false;retry.hidden=false;
  }
  function begin(){
    reset();
    const canvas=document.createElement('canvas');
    const s={canvas,ctx:canvas.getContext('2d',{willReadFrequently:true}),previous:'',streak:0,frame:0};
    current=s;
    retry.hidden=true;
    return s;
  }
  function fail(s,text){
    if(!active(s))return;
    reset();
    message.textContent=text;
  }
  function limit(promise,ms){
    let timer;
    return Promise.race([promise,new Promise((_,no)=>{timer=setTimeout(()=>no(new Error('timeout')),ms);})])
      .finally(()=>clearTimeout(timer));
  }
  function validate(hit){
    const type=hit?.format,v=hit?.rawValue;
    if(!formats.includes(type)||typeof v!=='string'||v.length>90||v.length<2)return '';
    if(!/^[a-zA-Z0-9][a-zA-Z0-9 ._$+%/:*-]*$/.test(v)||v.includes('://'))return '';
    const n={ean_13:13,ean_8:8,upc_a:12,upc_e:8}[type];
    if(n&&(!/^\d+$/.test(v)||v.length!==n))return '';
    if(n&&type!=='upc_e'){
      let sum=0;
      for(let i=0;i<n;i++)sum+=Number(v[n-i-1])*(i%2?3:1);
      if(sum%10)return '';
    }
    if(type==='itf'&&(!/^\d{6,}$/.test(v)||v.length%2))return '';
    return v;
  }
  function use(s,code){
    if(!active(s))return;
    const target=input;
    reset();box.close();
    if(!target?.isConnected||target.disabled)return;
    target.value=code;
    target.dispatchEvent(new Event('input',{bubbles:true}));
    target.dispatchEvent(new Event('change',{bubbles:true}));
    target.scrollIntoView({block:'nearest'});
    window.notify?.('Штрихкод · '+code);
  }
  async function detector(s){
    if(!window.BarcodeDetector)return;
    try{
      const supported=await limit(window.BarcodeDetector.getSupportedFormats(),1200);
      const allowed=formats.filter(f=>supported.includes(f));
      if(active(s)&&allowed.length)s.detector=new window.BarcodeDetector({formats:allowed});
    }catch{/* A local worker covers browsers without a native reader. */}
  }
  function workerRead(s){
    if(!active(s)||s.unavailable)return Promise.resolve(null);
    if(!s.worker){
      try{
        const url=new URL(box.dataset.reader,location.href);
        if(url.origin!==location.origin)throw new Error('origin');
        s.worker=new Worker(url,{name:'product-barcode'});
        s.worker.onmessage=event=>s.resolve?.(event.data);
        s.worker.onerror=()=>{s.unavailable=true;s.resolve?.(null);};
      }catch{s.unavailable=true;return Promise.resolve(null);}
    }
    const {width,height}=s.canvas;
    const pixels=s.ctx.getImageData(0,0,width,height).data;
    return new Promise(resolve=>{
      const timer=setTimeout(()=>{s.worker.terminate();s.unavailable=true;s.resolve?.(null);},4000);
      s.resolve=value=>{clearTimeout(timer);s.resolve=null;resolve(value);};
      try{s.worker.postMessage({pixels,width,height},[pixels.buffer]);}catch{s.unavailable=true;s.resolve(null);}
    });
  }
  async function read(s,still=false){
    if(s.detector){
      try{
        const hits=await limit(s.detector.detect(s.canvas),1100);
        const codes=[...new Set(hits.map(validate).filter(Boolean))];
        if(codes.length>1){
          s.multiple=true;
          status(s,'В кадре несколько кодов. Оставьте в рамке один штрихкод.');
          return '';
        }
        if(codes.length===1)return codes[0];
        if(!still&&s.frame%3!==0)return '';
      }catch{s.detector=null;}
    }
    const code=validate(await workerRead(s));
    if(active(s)&&s.unavailable&&!s.detector)fail(s,'Этот браузер не смог запустить сканер. Введите код вручную.');
    return code;
  }
  function frame(s,source,w,h,angle=0,still=false,band=.5){
    // Crop around the visible guide rather than analysing items elsewhere on the shelf.
    const portrait=angle%180!==0;
    const srcW=portrait?h:w,srcH=portrait?w:h;
    let cw=srcW,ch=srcH;
    if(!still){
      const ratio=video.clientWidth/Math.max(1,video.clientHeight);
      cw=Math.min(srcW,srcH*ratio)*.96;
      ch=Math.min(srcH,srcW/ratio)*.56;
    }
    const scale=Math.min(1,(still?1850:1280)/Math.max(cw,ch));
    const canvas=s.canvas,ctx=s.ctx;
    canvas.width=Math.max(2,Math.round(cw*scale));
    canvas.height=Math.max(2,Math.round(ch*scale));
    ctx.fillStyle='#fff';ctx.fillRect(0,0,canvas.width,canvas.height);
    ctx.save();ctx.translate(canvas.width/2,canvas.height/2);
    ctx.rotate(angle*Math.PI/180);
    ctx.scale(scale,scale);
    ctx.drawImage(source,-w/2,-h*band);
    ctx.restore();
  }
  async function loop(s){
    if(!active(s))return;
    try{
      if(video.readyState>=2&&video.videoWidth>0&&!video.paused){
        s.frame++;
        frame(s,video,video.videoWidth,video.videoHeight);
        const code=await read(s);
        if(!active(s))return;
        if(code){
          const now=performance.now();
          s.streak=s.previous===code&&now-s.when<1300?s.streak+1:1;
          s.previous=code;s.when=now;
          if(s.streak>=2){use(s,code);return;}
          status(s,'Удерживайте штрихкод в рамке…');
        }else if(!s.multiple&&s.frame%15===0){
          status(s,'Держите упаковку ровно. Подвиньте её ближе или дальше от камеры.');
        }
        s.multiple=false;
      }
    }catch{fail(s,'Не удалось обработать кадр. Выберите фотографию или введите код вручную.');return;}
    if(active(s))s.timer=setTimeout(()=>loop(s),125);
  }
  async function devices(s){
    let list=[];
    try{list=(await navigator.mediaDevices.enumerateDevices()).filter(d=>d.kind==='videoinput'&&d.deviceId);}catch{}
    if(!active(s))return;
    const caps=s.track.getCapabilities?.()||{},settings=s.track.getSettings?.()||{};
    if(list.length>1){
      list.forEach((d,i)=>cameras.add(new Option(d.label||'Камера '+(i+1),d.deviceId)));
      cameras.value=settings.deviceId||list[0].deviceId;cameras.hidden=false;
    }
    if(caps.torch===true)light.hidden=false;
    if(caps.zoom?.max>caps.zoom?.min){
      zoom.min=caps.zoom.min;zoom.max=Math.min(caps.zoom.max,Math.max(6,caps.zoom.min));
      zoom.step=caps.zoom.step||.1;zoom.value=settings.zoom||caps.zoom.min;
      zoom.parentElement.hidden=false;
    }
    tools.hidden=cameras.hidden&&light.hidden&&zoom.parentElement.hidden;
    if(caps.focusMode?.includes('continuous')){
      try{await s.track.applyConstraints({advanced:[{focusMode:'continuous'}]});}catch{}
    }
  }
  async function camera(id=''){
    const s=begin();
    status(s,'Запрашиваем камеру…');
    if(!window.isSecureContext||!navigator.mediaDevices?.getUserMedia){
      fail(s,'Камера недоступна. Откройте сервис по HTTPS в браузере или выберите фотографию.');
      return;
    }
    s.timeout=setTimeout(()=>fail(s,'Камера не ответила. Проверьте разрешение в браузере или выберите фото.'),30000);
    try{
      const constraints={width:{ideal:1920},height:{ideal:1080},...(id?{deviceId:{exact:id}}:{facingMode:{ideal:'environment'}})};
      const stream=await navigator.mediaDevices.getUserMedia({video:constraints,audio:false});
      if(!active(s)){stop(stream);return;}
      s.stream=stream;s.track=stream.getVideoTracks()[0];
      s.track.addEventListener('ended',()=>fail(s,'Камера отключилась. Включите её ещё раз.'),{once:true});
      video.muted=true;video.srcObject=stream;
      await video.play();
      if(!active(s))return;
      clearTimeout(s.timeout);
      s.timeout=setTimeout(()=>fail(s,'Камера выключена через минуту без результата. Можно повторить сканирование.'),60000);
      remembered=s.track.getSettings?.().deviceId||'';
      idle.hidden=true;
      status(s,'Наведите рамку на один линейный штрихкод. Полосы должны быть вертикальными.');
      devices(s).catch(()=>{});
      await detector(s);
      if(active(s))loop(s);
    }catch(e){
      if(!active(s))return;
      if(id&&['OverconstrainedError','NotFoundError'].includes(e.name)){remembered='';camera();return;}
      const reasons={
        NotAllowedError:'Нет разрешения на камеру. Разрешите доступ в настройках сайта или выберите фото.',
        NotFoundError:'Камера не найдена. Выберите фотографию штрихкода или введите его вручную.',
        NotReadableError:'Камера занята. Закройте другие приложения с камерой и повторите.'
      };
      fail(s,reasons[e.name]||'Не удалось начать сканирование. Выберите фото или введите код вручную.');
    }
  }
  async function fileRead(file){
    const s=begin();
    let image;
    pick.disabled=true;
    status(s,'Ищем штрихкод на фотографии…');
    try{
      if(!['image/jpeg','image/webp','image/png'].includes(file.type)||!file.size||file.size>15*1024*1024){
        fail(s,'Выберите изображение JPG, PNG или WebP до 15 МБ.');return;
      }
      if(window.createImageBitmap){
        image=await createImageBitmap(file);
      }else{
        const reader=new FileReader();
        const data=await new Promise((ok,no)=>{reader.onload=()=>ok(reader.result);reader.onerror=no;reader.readAsDataURL(file);});
        image=new Image();image.src=data;await image.decode();
      }
      if(!active(s))return;
      const w=image.width,h=image.height;
      if(w*h>52000000||Math.max(w,h)>14000){fail(s,'Слишком большое разрешение. Обрежьте снимок вокруг кода.');return;}
      await detector(s);
      for(const angle of [0,90]){
        if(!active(s))return;
        frame(s,image,w,h,angle,true);
        const code=await read(s,true);
        if(!active(s))return;
        if(s.multiple){fail(s,'На фото несколько кодов. Обрежьте снимок до одного товара.');return;}
        if(code){use(s,code);return;}
      }
      fail(s,'Штрихкод не найден. Снимите его целиком, без бликов и лишних предметов.');
    }catch{fail(s,'Не удалось прочитать фотографию. Выберите более чёткий снимок.');}
    finally{image?.close?.();}
  }
  document.addEventListener('click',e=>{
    const button=e.target.closest('[data-scan]');
    if(!button||button.disabled||box.open)return;
    const target=button.closest('.scan-search')?.querySelector('input[type=search]');
    if(!target||target.disabled||target.readOnly)return;
    input=target;
    box.showModal();
    camera(remembered);
  });
  retry.onclick=()=>camera(remembered);
  cameras.onchange=()=>camera(cameras.value);
  light.onclick=async()=>{
    const s=current;
    if(!s?.track)return;
    const desired=light.getAttribute('aria-pressed')!=='true';
    try{
      await s.track.applyConstraints({advanced:[{torch:desired}]});
      if(active(s))light.setAttribute('aria-pressed',String(desired));
    }catch{status(s,'Фонарик недоступен. Добавьте освещение.');}
  };
  zoom.onchange=async()=>{
    const s=current;
    if(!s?.track)return;
    try{await s.track.applyConstraints({advanced:[{zoom:Number(zoom.value)}]});}
    catch{status(s,'Не удалось изменить увеличение.');}
  };
  pick.onclick=()=>{
    reset();message.textContent='Выберите снимок одного линейного штрихкода.';
    photo.click();
  };
  photo.onchange=()=>{const file=photo.files?.[0];if(file&&box.open)fileRead(file);};
  $('#scan-manual').onclick=()=>{const target=input;box.close();target?.focus();};
  box.addEventListener('close',()=>{if(!box.open){reset();input=null;}});
  box.addEventListener('cancel',reset);
  window.addEventListener('pagehide',()=>{reset();if(box.open)box.close();});
  document.addEventListener('visibilitychange',()=>{
    if(document.hidden&&current){
      reset();message.textContent='Камера приостановлена. Нажмите «Включить камеру», чтобы продолжить.';
    }
  });
})();
