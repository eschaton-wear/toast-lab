'use strict';

const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const page = $('#settings');
const resultHelp = 'Физический размер, время операций и вклад Python.';
const mib = 1024 ** 2;
const bounds = { rows_min:100, rows_max:100000, value_bytes_min:128, value_bytes_max:65536,
  max_logical_bytes:128*mib, warning_logical_bytes:64*mib, repeats_min:1, repeats_max:10 };
const ops = [
  ['insert','INSERT','Массовая запись'],
  ['index','SELECT по индексу','Получение одного значения'],
  ['range','SELECT диапазона','Получение диапазона значений'],
  ['scan','Полное чтение','Получение всех значений'],
  ['update','UPDATE','Изменение содержимого'],
];
const jobs = ['external','pglz','lz4',...Array.from({length:22},(_,i)=>'zstd-'+(i+1))];
const vocabulary = new Map([...ops.map(([k,n])=>[k,n]), ['plans','Проверка планов SQL'], ['generate','Генерация исходных данных'], ['error','Режим не измерен'], ['done','Завершено']]);
const typeNotes = { TEXT:'Текстовые значения', JSONB:'Структурированные объекты', BYTEA:'Бинарные значения' };
const header = $('#health');
let healthSequence = 0, healthTimer, running = false, ready = false, result = null, resultInput = null, runFailed = false;
let resultOrigin = null;
const formats = new Map();
const good = x => typeof x === 'number' && Number.isFinite(x);
const fmt = (x,d=3) => {
  if (!good(x)) return '—';
  if (!formats.has(d)) formats.set(d,new Intl.NumberFormat('ru-RU',{maximumFractionDigits:d}));
  return formats.get(d).format(x === 0 ? 0 : x);
};
const cnv = x => good(x) ? x/mib : null;
const el = (tag, cls, value) => {
  const x = document.createElement(tag);
  if (cls) x.className = cls;
  if (value !== undefined) x.textContent = String(value);
  return x;
};
function safeMessage(value,fallback='') {
  return typeof value === 'string' && value.trim()
    ? value.replace(/\bpostgres(?:ql)?:\/\/[^\s]+/gi,'[подключение скрыто]')
      .replace(/\b(?:password|passfile|sslpassword)\s*=\s*(?:'[^']*'|\S+)/gi,'[параметр скрыт]').trim().slice(0,320)
    : fallback;
}
async function request(path,options) {
  const res = await fetch(path,{cache:'no-store',...options});
  let data;
  try { data = await res.json(); } catch {}
  if (!res.ok || !data || typeof data !== 'object') throw new Error(safeMessage(data?.error || data?.message,'Стенд не ответил на запрос.'));
  return data;
}
const pause = ms => new Promise(resolve=>setTimeout(resolve,ms));
function buttons() {
  $('#run-button').disabled = running || !ready;
  $('#run-label').textContent = running ? 'Эксперимент выполняется' : 'Запустить эксперимент';
  $('#fields').disabled = running;
}
function paintHealth(data) {
  const allowed=['checking','offline','authentication','ready','not_ready'];
  const candidate=data.state || data.connection_state;
  const state=allowed.includes(candidate)?candidate:(data.ready===true?'ready':'offline');
  ready = state==='ready' && data.ready===true;
  header.dataset.state=state;
  $('#health-retry').hidden=state==='ready'||state==='checking';
  const version=typeof data.pg_version==='string' && /^\d{1,3}(?:\.\d{1,6}){0,2}$/.test(data.pg_version) ? data.pg_version:'';
  const titles={
    checking:'Проверяем PostgreSQL', offline:'PostgreSQL недоступен', authentication:'PostgreSQL: нужен пароль',
    ready:version?'PostgreSQL '+version:'PostgreSQL подключён', not_ready:'Стенд не готов',
  };
  const hints={
    checking:'', offline:'Запустите локальный PostgreSQL и нажмите «Проверить снова».',
    authentication:'Введите пароль в окне запуска (CMD). В браузере пароль не вводится.',
    not_ready:safeMessage(data.message,'Проверьте версию PostgreSQL и права на временные таблицы.'),
    ready:'',
  };
  const hint=$('#health-note');
  $('#health-label').textContent=titles[state];hint.textContent=hints[state];hint.hidden=!hints[state];
  if (data.limits && typeof data.limits==='object') {
    for (const key of Object.keys(bounds)) {
      if (Number.isSafeInteger(data.limits[key])&&data.limits[key]>0) bounds[key]=data.limits[key];
    }
  }
  refreshForm();
  buttons();
  return state;
}
async function health(retry=false) {
  clearTimeout(healthTimer);
  const sequence=++healthSequence;
  if (retry) paintHealth({state:'checking',ready:false});
  let status;
  try {
    status=await request(retry?'/api/health?retry=1':'/api/health');
  } catch {
    status={state:'offline',ready:false};
  }
  if (sequence!==healthSequence) return;
  const next=paintHealth(status);
  if (next==='checking'||next==='authentication') healthTimer=setTimeout(health,next==='checking'?900:1800);
}
function input() {
  return {
    rows:$('#rows').valueAsNumber, value_bytes:$('#value-bytes').valueAsNumber, data_type:$('#data-type').value,
    repeat_pct:Number($('#repeat-pct').value), seed:$('#seed').valueAsNumber, repeats:$('#repeats').valueAsNumber,
  };
}
function configure(field,low,high) {
  const target=$(field);target.min=low;target.max=high;
}
function refreshForm() {
  configure('#rows',bounds.rows_min,bounds.rows_max);
  configure('#value-bytes',bounds.value_bytes_min,bounds.value_bytes_max);
  configure('#seed',0,2**32-1);
  configure('#repeats',bounds.repeats_min,bounds.repeats_max);
  const spec=input();
  const raw=spec.rows*spec.value_bytes;
  $('#volume').textContent=good(raw)&&raw>=0?fmt(raw/mib,3)+' МиБ':'—';
  $('#advanced-summary').textContent=good(spec.repeats)?reps(spec.repeats):'Повторы не указаны';
  $('#type-note').textContent=typeNotes[spec.data_type]||'';
  const warning=$('#load-warning');
  const over=good(raw)&&raw>bounds.max_logical_bytes;
  warning.textContent=over?'Лимит исходного набора: '+fmt(bounds.max_logical_bytes/mib,0)+' МиБ.'
    :'Большой объём: эксперимент может занять больше времени и памяти.';
  warning.hidden=!good(raw)||raw<bounds.warning_logical_bytes;
  $$('.quick button').forEach(button=>button.setAttribute('aria-pressed',String(Number(button.dataset.value)=== $('#' + button.dataset.input).valueAsNumber)));
  if (resultInput) {
    const changed=Object.keys(resultInput).some(k=>spec[k]!==resultInput[k]);
    const note=$('#stale');
    note.textContent=running?'На экране предыдущий результат. Новый эксперимент выполняется.'
      :runFailed?'На экране предыдущий результат. Новый запуск не завершился.'
      :resultOrigin?'Открыт сохранённый результат. Параметры нового эксперимента в форме выше не менялись.':'Параметры изменились. Эти результаты относятся к предыдущему набору.';
    note.hidden=!(changed||running||runFailed);
  }
}
function message(text,target) {
  const msg=$('#input-message');msg.textContent=text;msg.hidden=!text;
  $$('[aria-invalid=true]').forEach(x=>x.removeAttribute('aria-invalid'));
  if (target) {
    $(target).setAttribute('aria-invalid','true');
    const advanced=$(target).closest('details'); if (advanced) advanced.open=true;
    $(target).focus();
  }
}
function validate(p) {
  const fields=[
    ['#rows',p.rows,bounds.rows_min,bounds.rows_max,'Количество записей'],
    ['#value-bytes',p.value_bytes,bounds.value_bytes_min,bounds.value_bytes_max,'Размер значения, байт'],
    ['#seed',p.seed,0,2**32-1,'Начальное число'],
    ['#repeats',p.repeats,bounds.repeats_min,bounds.repeats_max,'Количество повторов'],
  ];
  for (const [selector,value,min,max,label] of fields) if (!Number.isInteger(value)||value<min||value>max) {
    message(label+': укажите целое число от '+fmt(min,0)+' до '+fmt(max,0)+'.',selector);
    return false;
  }
  if (p.rows*p.value_bytes>bounds.max_logical_bytes) {
    message('Исходные данные превышают лимит '+fmt(bounds.max_logical_bytes/mib,0)+' МиБ. Уменьшите число записей или размер значения.','#value-bytes');
    return false;
  }
  if (!Object.hasOwn(typeNotes,p.data_type)||![0,2,3,25,35,36,50,75,100].includes(p.repeat_pct)) {
    message('Выберите тип данных и повторяемость.','#data-type');
    return false;
  }
  return true;
}
function modeName(id) {
  if (id==='external') return 'EXTERNAL';
  if (id==='pglz') return 'EXTENDED · PGLZ';
  if (id==='lz4') return 'EXTENDED · LZ4';
  if (/^zstd-(?:[1-9]|1\d|2[0-2])$/.test(id)) return 'ZSTD '+id.split('-')[1];
  return safeMessage(id,'Подготовка');
}
function modeKind(id) {
  return id==='external'?'base':id==='pglz'||id==='lz4'?'pg':'zstd';
}
function modeShort(row) {
  return row.id==='pglz'?'PGLZ':row.id==='lz4'?'LZ4':modeName(row.id);
}
function op(row,key,part='total_ms') { return row?.operations?.[key]?.[part]; }
function nativeLabel(row) {
  const ver=row.verification;
  if (!ver || typeof ver!=='object') return {short:'—',title:''};
  const counts=ver.actual_methods ?? ver.compression_counts ?? ver.column_compression_counts;
  if (!counts || typeof counts!=='object') return {short:'—',title:''};
  const names={none:'нет',pglz:'PGLZ',lz4:'LZ4'};
  const valid=Object.entries(counts).filter(([k,v])=>Object.hasOwn(names,k) && Number.isSafeInteger(v) && v>0);
  const text=valid.map(([k,v])=>names[k]+' '+fmt(v,0)).join(' · ');
  return {short:text||'—',title:'Фактически применённое серверное сжатие: количество значений'};
}
const C=(key,label,unit,get,digits=3)=>({key,label,unit,get,digits});
const stored=C('stored','Хранимые значения','МиБ',r=>cnv(r.stored_bytes),4);
const physical=C('physical','Таблица всего','МиБ',r=>cnv(r.total_bytes),4);
const ratio=C('ratio','Коэффициент','×',r=>r.ratio);
const saving=C('saving','Экономия','%',r=>r.saving_pct,2);
const totalOps=ops.map(([k,n])=>C(k+'-total',n,'мс · полное',r=>op(r,k)));
const tableGroups={
  toast:[['Обработка в PostgreSQL',[
    C('compressed','Сжато','значений',r=>r.verification?.native_compressed_rows,0),
    C('moved','Вынесено','значений',r=>r.verification?.out_of_line_rows,0)]],
    ['Размер таблицы',[physical,C('diskSaved','Экономия','к EXTERNAL, %',r=>r.physical_saving_pct,2)]],
    ['Полное время, мс',[C('insert','INSERT','весь набор',r=>op(r,'insert')),
      C('scan','Чтение','весь набор',r=>op(r,'scan')),C('update','UPDATE','10 % строк',r=>op(r,'update'))]]],
  core:[['Размер и сжатие',[stored,physical,ratio,saving]],['Операции с учётом Python',totalOps]],
  storage:[['Размер и сжатие',[stored,physical,ratio,saving,
    C('heap','Основная таблица','МиБ',r=>cnv(r.heap_bytes),4),C('toast','TOAST','МиБ',r=>cnv(r.toast_bytes),4),
    C('index','Индексы','МиБ',r=>cnv(r.index_bytes),4),C('actual','Применено в PostgreSQL','значений',r=>nativeLabel(r))]]],
  sql:[['Полное время операций',totalOps],['Запрос и обмен с PostgreSQL',ops.map(([k,n])=>C(k+'-db',n,'мс · запрос',r=>op(r,k,'db_ms')))],
    ['Фиксация', ['insert','update'].map(k=>C(k+'-commit',k.toUpperCase(),'мс · COMMIT',r=>op(r,k,'commit_ms')))]],
  python:[['Сжатие в Python',[C('frame','Сжатые кадры ZSTD','МиБ',r=>cnv(r.frame_bytes),4),
    C('encode','Сжатие при INSERT','мс',r=>op(r,'insert','encode_ms')),C('decode','Распаковка при полном чтении','мс',r=>op(r,'scan','decode_ms')),
    C('update-encode','Сжатие при UPDATE','мс',r=>op(r,'update','encode_ms'))]],['Полное время операций',totalOps]],
};
tableGroups.all=[...tableGroups.storage,...tableGroups.sql,tableGroups.python[0]];
function table() {
  if (!result) return;
  const groups=tableGroups[$('#table-group').value]||tableGroups.core;
  const thead=$('#result-table thead'), tbody=$('#result-table tbody');
  const first=el('tr'), next=el('tr');
  const identity=el('th','','Режим');identity.rowSpan=2;identity.scope='col';
  identity.append(el('small','','Стратегия и кодек'));
  first.append(identity);
  for (const [group,cols] of groups) {
    const head=el('th','',group);head.colSpan=cols.length;head.scope='colgroup';first.append(head);
    for (const c of cols) {
      const col=el('th','',c.label);col.scope='col';
      if (c.unit) col.append(el('small','',c.unit));
      next.append(col);
    }
  }
  thead.replaceChildren(first,next);
  const rows=result.rows.map((row,index)=>{
    const line=el('tr');
    if (row.id==='external') line.dataset.base='';
    if (index===3) line.dataset.groupStart='';
    if (row.status!=='ok') line.dataset.unavailable='';
    const name=el('th','',modeName(row.id));name.scope='row';
    if (row.id==='external') name.append(el('small','','Без сжатия'));
    else if (modeKind(row.id)==='zstd') name.append(el('small','','EXTERNAL · Python'));
    if (row.status!=='ok') {
      const why=safeMessage(row.reason,row.status==='error'?'Ошибка измерения.':'Режим недоступен.');
      const info=el('small','na',why);
      name.append(info);
    }
    line.append(name);
    for (const [,columns] of groups) for (const c of columns) {
      const val=row.status==='ok'?c.get(row):null;
      const isDiagnostic=val&&typeof val==='object';
      const noClientMetric=['frame','encode','decode','update-encode'].includes(c.key)&&row.status==='ok'&&modeKind(row.id)!=='zstd';
      let shown=good(val)?fmt(val,c.digits):isDiagnostic?val.short:'—';
      if(noClientMetric) shown=row.id==='external'?'Не применяется':'Внутри PostgreSQL';
      const td=el('td',shown==='—'?'dash':'',shown);
      if(noClientMetric) td.title=row.id==='external'?'EXTERNAL: сжатие не применяется':'Отдельно не измерялось внутри PostgreSQL';
      if(isDiagnostic) td.title=val.title;
      line.append(td);
    }
    return line;
  });
  const guide={
    toast:'Сжато и вынесено — два независимых счётчика. Одно значение может входить в оба. Сжатие ZSTD выполняется в Python. Экономия рассчитана по полному размеру таблицы.',
    core:'Коэффициент = исходный логический размер / сумма pg_column_size. Экономия относится к размеру значений. «Таблица всего» измерена отдельно.',
    storage:'Общий размер включает таблицу, TOAST и индексы. Сумма pg_column_size не равна полному размеру на диске.',
    sql:'Время запроса включает обмен с PostgreSQL; это не чистое серверное время. COMMIT вынесен отдельно и уже учтён в полном времени записи.',
    python:'ZSTD сжимает в Python. Для PGLZ и LZ4 отдельного замера кодека внутри PostgreSQL нет. Полное время уже включает показанные составляющие.',
    all:'Размеры значений измерены отдельно от физического размера. Времена запроса включают обмен с PostgreSQL, а полные времена уже учитывают Python и COMMIT для операций записи.',
  };
  $('#table-note').textContent=guide[$('#table-group').value];
  tbody.replaceChildren(...rows);
  $('.table-wrap').scrollLeft=0;
}
function numFact(label,value,detail) {
  const box=el('div');const description=el('dd','',value);
  if(detail) description.append(el('small','',detail));
  box.append(el('dt','',label),description);
  return box;
}
function minimum(rows,get,title,unit,digits) {
  const entries=rows.filter(r=>good(get(r)));
  if(!entries.length)return numFact(title,'—');
  const min=entries.reduce((a,b)=>get(a)<=get(b)?a:b);
  const tied=entries.filter(r=>get(r)===get(min)).length;
  return numFact(title,fmt(get(min),digits)+' '+unit,modeName(min.id)+(tied>1?' и ещё '+fmt(tied-1,0):''));
}
function overview(result) {
  const ok=result.rows.filter(x=>x.status==='ok');
  $('#facts').replaceChildren(
    numFact('Исходный объём',fmt(cnv(result.logical_bytes),4)+' МиБ'),
    numFact('Успешные конфигурации',fmt(ok.length,0)+' из '+fmt(result.rows.length,0)),
    minimum(ok,r=>cnv(r.total_bytes),'Минимум хранения','МиБ',4),
    minimum(ok,r=>op(r,'insert'),'Минимум INSERT','мс',3),
    minimum(ok,r=>op(r,'scan'),'Минимум полного чтения','мс',3)
  );
}

function nice(value) {
  if (!(value>0)) return 1;
  const exp=10**Math.floor(Math.log10(value));
  const n=value/exp;
  return ([1,2,2.5,5,10].find(x=>x>=n)||10)*exp;
}
function metricScale(values,signed) {
  const low=Math.min(0,...values),high=Math.max(0,...values);
  return {
    min:signed&&low<0?-nice(-low):0,
    max:high>0?nice(high):(low<0?0:1),
  };
}
function barPlot(rows,metric) {
  const panel=el('figure','panel chart');
  panel.append(el('h4','',metric.label),el('p','',metric.hint));
  const key=el('div','legend');
  const legend=[['base','Без сжатия'],['pg','PGLZ / LZ4'],['zstd','ZSTD']];
  for(const [kind,name] of legend) {
    const token=el('span',kind);const mark=el('i');mark.setAttribute('aria-hidden','true');
    token.append(mark,document.createTextNode(name));key.append(token);
  }
  const numbers=rows.filter(r=>r.status==='ok').map(metric.get).filter(good);
  const {min,max}=metricScale(numbers,metric.signed);
  const span=max-min||1;
  const base=(0-min)*100/span;
  const axis=el('div','chart-axis'),ticks=el('span','ticks');
  ticks.append(el('span','',fmt(min,metric.digits)),el('span','',fmt(max,metric.digits)));
  axis.append(el('span'),ticks,el('span','bar-value',metric.unit));
  panel.append(key,axis);
  rows.forEach((r,i)=>{
    const value=r.status==='ok'?metric.get(r):null;
    const line=el('div','chart-row');if(i===3)line.dataset.break='';
    const label=el('span','bar-label',modeShort(r));label.title=modeName(r.id);
    const rail=el('span','rail');rail.setAttribute('aria-hidden','true');
    if(good(value)){
      const end=(value-min)*100/span;
      const bar=el('span','bar '+(value<0?'negative':modeKind(r.id)));
      bar.style.left=Math.max(0,Math.min(base,end))+'%';
      bar.style.width=Math.max(0,Math.min(100,Math.abs(end-base)))+'%';
      rail.append(bar);
    }
    if(min<0){
      const zero=el('span','zero');zero.style.left=base+'%';rail.append(zero);
    }
    const shown=el('span','bar-value',fmt(value,metric.digits));
    shown.title=good(value)?fmt(value,8)+' '+metric.unit:safeMessage(r.reason,'Нет измерения');
    line.append(label,rail,shown);panel.append(line);
  });
  return panel;
}
function graphs(rows) {
  const cards=[{label:'Физический размер',hint:'Целиком: таблица, TOAST и индексы.',unit:'МиБ',digits:4,get:r=>cnv(r.total_bytes)},
    {label:'Коэффициент сжатия',hint:'Логический размер / хранимые значения.',unit:'×',digits:3,get:r=>r.ratio},
    {label:'Экономия места',hint:'Для значений; отрицательная экономия означает рост.',unit:'%',digits:2,get:r=>r.saving_pct,signed:true}];
  $('#storage-charts').replaceChildren(...cards.map(m=>barPlot(rows,m)));
  $('#sql-charts').replaceChildren(...ops.map(([key,label,detail])=>barPlot(rows,{label,hint:detail+' · полное время.',unit:'мс',digits:3,get:r=>op(r,key)})));
}
const svgNS='http://www.w3.org/2000/svg';
function svg(name,attrs,value) {
  const e=document.createElementNS(svgNS,name);
  for(const [k,v] of Object.entries(attrs))e.setAttribute(k,String(v));
  if(value!==undefined)e.textContent=String(value);
  return e;
}
function linePlot(rows,metric,controls) {
  const panel=el('figure','panel line-panel');
  const head=el('div','line-head'), text=el('div');
  text.append(el('h4','',metric.label),el('p','',metric.hint));head.append(text);
  if(controls)head.append(controls);
  const values=rows.map(r=>r.status==='ok'?metric.get(r):null);
  const finite=values.filter(good);
  const upper=nice(Math.max(...finite,0));
  const minimum=finite.length?Math.min(...finite):0;
  let lower=0;
  if(metric.zoom && minimum>upper*.45) {
    const step=nice(upper/8);
    lower=Math.max(0,Math.floor(minimum/step)*step);
    if(lower>=minimum) lower=Math.max(0,lower-step);
  }
  const range=upper-lower||1;
  const plot=svg('svg',{viewBox:'0 0 540 218',class:'graph',role:'group',tabindex:'0',
    'aria-label':metric.label+'; уровни ZSTD 1–22, стрелки для просмотра значений'});
  const scale=el('output');
  const guide=el('figcaption','point-guide');
  const x=i=>58+i*464/21, y=v=>172-(v-lower)*147/range;
  for(let j=0;j<=4;j++){
    const tick=lower+range*j/4, py=y(tick);
    plot.append(svg('line',{x1:58,x2:522,y1:py,y2:py,class:'grid'}),
      svg('text',{x:51,y:py+4,'text-anchor':'end',class:'tick'},fmt(tick,metric.digits)));
  }
  plot.append(svg('text',{x:58,y:14,class:'tick'},metric.unit));
  for (const i of [0,3,7,11,15,19,21]) plot.append(svg('text',{x:x(i),y:191,'text-anchor':'middle',class:'tick'},i+1));
  plot.append(svg('text',{x:522,y:213,'text-anchor':'end',class:'tick'},'Уровень ZSTD'));
  let open=false,d='';
  values.forEach((v,i)=>{ if(!good(v)){open=false;return;} d+=(open?'L':'M')+x(i)+' '+y(v)+' ';open=true; });
  if(d)plot.append(svg('path',{d,class:'line','aria-hidden':'true'}));
  const markers=[];
  let active=0;
  function show(i) {
    active=i;
    const value=values[i];
    scale.textContent='Уровень '+(i+1)+': '+(good(value)?fmt(value,metric.digits)+' '+metric.unit:'нет измерения');
    markers.forEach((p,k)=>{if(p)p.setAttribute('r',k===i?5.4:3.1);});
  }
  values.forEach((v,i)=>{
    if(!good(v)){markers.push(null);return;}
    const dot=svg('circle',{cx:x(i),cy:y(v),r:3.1,class:'point'});
    dot.append(svg('title',{},'Уровень '+(i+1)+': '+fmt(v,metric.digits)+' '+metric.unit));
    dot.addEventListener('pointerenter',()=>show(i));dot.addEventListener('click',()=>show(i));
    plot.append(dot);markers.push(dot);
  });
  plot.addEventListener('keydown',e=>{
    if(!['ArrowLeft','ArrowRight','Home','End'].includes(e.key))return;
    e.preventDefault();show(e.key==='Home'?0:e.key==='End'?21:Math.max(0,Math.min(21,active+(e.key==='ArrowRight'?1:-1))));
  });
  show(values.findIndex(good)>=0?values.findIndex(good):0);
  guide.append(el('span','',lower?'Вертикальная шкала начинается не с нуля.':'Наведите на точку или используйте стрелки.'),scale);
  panel.append(head,plot,guide);
  return panel;
}
function zstdCharts(rows) {
  const results=rows.filter(r=>modeKind(r.id)==='zstd');
  const panel=$('#zstd-charts');
  panel.replaceChildren(
    linePlot(results,{label:'Размер кадров после сжатия',hint:'Только данные ZSTD, без таблицы, TOAST и индексов.',unit:'МиБ',digits:4,zoom:true,get:r=>cnv(r.frame_bytes)}),
    linePlot(results,{label:'Время сжатия',hint:'Python: подготовка значений для INSERT.',unit:'мс',digits:3,get:r=>op(r,'insert','encode_ms')}),
    linePlot(results,{label:'Время распаковки',hint:'Python: распаковка полного набора после чтения.',unit:'мс',digits:3,get:r=>op(r,'scan','decode_ms')})
  );
  const field=el('label','picker','Операция'), select=el('select');select.id='zstd-operation';
  for(const [id,title] of ops){const option=el('option','',title);option.value=id;select.append(option);}
  select.value='insert';field.append(select);
  let host;
  function explain() {
    const next=linePlot(results,{label:'Полное время с Python',hint:'Запрос, обмен и соответствующая обработка в Python.',unit:'мс',digits:3,get:r=>op(r,select.value)},field);
    if(host) host.replaceWith(next); else panel.append(next);
    host=next;
  }
  select.addEventListener('change',()=>{
    const active=document.activeElement===select;explain();if(active)select.focus({preventScroll:true});
  });
  explain();
}
function render(data,id,spec,origin=null,persistence={}) {
  if (!data || !Array.isArray(data.rows) || data.rows.length!==25 || jobs.some(k=>!data.rows.some(r=>r?.id===k))) {
    throw new Error('В ответе нет полной матрицы из 25 конфигураций.');
  }
  result={...data,rows:jobs.map(k=>data.rows.find(r=>r.id===k))};
  resultInput={...spec,...Object.fromEntries(Object.entries(data.params||{}).filter(([k])=>Object.hasOwn(spec,k)))};
  runFailed=false;
  resultOrigin=origin;
  const p=resultInput;
  $('#result-context').textContent=fmt(p.rows,0)+' записей × '+fmt(p.value_bytes,0)+' байт · '+p.data_type
    +' · повторяемость '+fmt(p.repeat_pct,0)+'% · seed '+fmt(p.seed,0)+' · медианы, повторов: '+fmt(p.repeats,0);
  overview(result);
  table();
  graphs(result.rows);
  zstdCharts(result.rows);
  $('#empty').hidden=true;
  $('#result-body').hidden=false;
  const source=$('#result-origin');
  source.textContent=origin
    ? experimentTitle(origin)+' · '+historyDate(origin.created_at)+' · ID '+publicRunId(id)
    : data.experiment_name||'';
  source.hidden=!source.textContent;
  const saveNotice=$('#result-save-warning');
  saveNotice.textContent=persistence.warning||'';
  saveNotice.hidden=!persistence.warning;
  $('#csv').href=(origin||persistence.saved?'/api/history/':'/api/run/')+encodeURIComponent(id)+'/csv';$('#csv').hidden=false;
  $('#result-history').hidden=false;
  $('#result-close').hidden=false;
  $('#announce').textContent=origin?'Сохранённый прогон открыт.':'Эксперимент завершён. Результаты и графики готовы.';
  $('#results-title').focus({preventScroll:true});
  $('#results').scrollIntoView({block:'start',behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'auto':'smooth'});
}
function closeResult() {
  if(!result)return;
  const origin=resultOrigin;
  if(origin)history.replaceState(null,'','#history');
  // A saved result requested before the close must not reopen the panel.
  openSequence++;
  result=null;resultInput=null;resultOrigin=null;
  $('#result-body').hidden=true;
  for(const id of ['#result-close','#result-history','#csv','#stale','#result-origin','#result-save-warning'])$(id).hidden=true;
  $('#csv').removeAttribute('href');
  $('#result-context').textContent=resultHelp;
  $('#empty').hidden=false;
  $('#empty-title').textContent=running?'Эксперимент выполняется':'Результат закрыт';
  $('#empty-note').textContent=running?'Текущая конфигурация и операция указаны рядом с кнопкой.':'Чтобы посмотреть результат снова, откройте прогон в истории.';
  $('#announce').textContent='Результат закрыт.';
  let target;
  if(origin){
    const button=historyButton(origin.id);
    if(button){
      openButtonTokens.delete(button);
      button.disabled=false;button.textContent='Открыть';
    }
    target=button || $('#history-title');
  }else{
    target=$('#run-button').disabled?$('#experiment-title'):$('#run-button');
  }
  target.focus({preventScroll:true});
  target.scrollIntoView({block:'center',behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'auto':'smooth'});
}
function progress(job) {
  const mode=typeof job.mode==='string'&&job.mode?modeName(job.mode):'Подготовка';
  const operation=vocabulary.get(job.operation)||safeMessage(job.operation,'');
  const msg=safeMessage(job.message);
  if($('#run-mode').textContent!==mode)$('#run-mode').textContent=mode;
  if($('#run-operation').textContent!==operation)$('#run-operation').textContent=operation;
  if($('#run-message').textContent!==msg)$('#run-message').textContent=msg;
  const bar=$('#progress-bar');
  if(good(job.done)&&good(job.total)&&job.total>0) {
    bar.max=job.total;bar.value=Math.max(0,Math.min(job.done,job.total));
    $('#progress-count').textContent=fmt(job.done,0)+' из '+fmt(job.total,0);
  } else {
    bar.removeAttribute('value');
    $('#progress-count').textContent='';
  }
}
async function waitRun(id) {
  if (typeof id!=='string'||!/^[A-Za-z0-9_-]{8,80}$/.test(id)) throw new Error('Стенд не вернул идентификатор запуска.');
  let failures=0;
  for(;;) {
    let r;
    try{r=await request('/api/run/'+encodeURIComponent(id));failures=0;}
    catch(error){if(++failures>=4)throw error;progress({message:'Нет ответа. Проверяем ещё раз…'});await pause(950);continue;}
    progress(r);
    if(r.state==='done')return r;
    if(r.state==='error')throw new Error(safeMessage(r.error,'Эксперимент не завершился.'));
    if(r.state!=='running')throw new Error('Стенд вернул неизвестный статус.');
    await pause(280);
  }
}
async function submit(e) {
  e.preventDefault();
  if(!ready||running)return;
  const p=input();
  if(!validate(p))return;
  message('');
  running=true;runFailed=false;openSequence++;buttons();refreshForm();
  $('#run-progress').hidden=false;
  $('#csv').hidden=true;
  $('#announce').textContent='';
  $('#empty-title').textContent='Эксперимент выполняется';
  $('#empty-note').textContent='Текущая конфигурация и операция указаны рядом с кнопкой.';
  progress({});
  try {
    const payload={...p,experiment_name:$('#experiment-name').value.trim()};
    const job=await request('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    const complete=await waitRun(job.id);
    const warning=complete.history_saved===false?safeMessage(complete.history_warning,'Результат не удалось записать в историю. Скачайте CSV до закрытия приложения.'):'';
    history.replaceState(null,'','#results');
    render(complete.result,job.id,p,null,{saved:complete.history_saved===true,warning});
    if(complete.history_saved)$('#experiment-name').value='';
    await refreshHistory(warning);
  } catch(e) {
    runFailed=true;
    const error=e.message==='Переданы неизвестные параметры.'
      ? 'Перезапустите лабораторию через start.cmd для поддержки названий экспериментов.'
      : safeMessage(e.message,'Эксперимент не завершился.');
    message(error);
    $('#empty-title').textContent='Эксперимент не завершился';
    $('#empty-note').textContent='Проверьте сообщение рядом с настройками.';
    health();
  } finally {
    running=false;buttons();refreshForm();$('#run-progress').hidden=true;
    $('#csv').hidden=!result;
  }
}
$('#health-retry').addEventListener('click',()=>health(true));
$('#table-group').addEventListener('change',table);
$('#result-close').addEventListener('click',closeResult);
page.addEventListener('submit',submit);
page.addEventListener('input',()=>{refreshForm();if(!running)message('');});
$$('.quick button').forEach(e=>e.addEventListener('click',()=>{
  $('#' + e.dataset.input).value=e.dataset.value;refreshForm();message('');
}));

/* Saved experiments are backend-local. The browser only remembers the theme. */
const dayTime=new Intl.DateTimeFormat('ru-RU',{dateStyle:'short',timeStyle:'short'});
const validRunId=id=>typeof id==='string'&&/^[A-Za-z0-9_-]{8,80}$/.test(id);
let historyItems=[],historySequence=0,openSequence=0;
const openButtonTokens=new WeakMap();

function historyDate(iso){
  if (typeof iso!=='string') return 'Дата не указана';
  const date=new Date(iso);
  return Number.isNaN(date.valueOf())?'Дата не указана':dayTime.format(date);
}
function publicRunId(id){return id.replace(/^archive-(?:new-)?/i,'');}
function shortId(id){return publicRunId(id).slice(0,12);}
function compactParams(p){
  const count=fmt(p?.rows,0), size=good(p?.value_bytes)?fmt(p.value_bytes,0)+' байт':'—';
  const repetition=good(p?.repeat_pct)?fmt(p.repeat_pct,0)+'%':'—';
  return count+' × '+size+' · '+safeMessage(p?.data_type,'—')+' · повторяемость '+repetition;
}
// Curated report records. Full IDs prevent collisions with new experiments.
const courseRuns=new Map(Object.entries({
  "8360d526a4a1496aa2c893745ed2b4a1": "3.8 · TEXT, 4 КиБ, шаблон 50 %, 1 000 строк",
  "728ad39b56d54254a83a2d19fe3451b3": "3.8 · JSONB, 4 КиБ, шаблон 50 %, 1 000 строк",
  "665a1c6a68534488be1fd381ffb6a1f9": "3.8 · BYTEA, 4 КиБ, шаблон 50 %, 1 000 строк",
  "63c84d75c9824a89b5fdf2b67e2458ac": "3.8 · TEXT, 4 КиБ, шаблон 75 %, 1 000 строк",
  "92d6b053afcd4ad0ba56f130001435e2": "3.8 · JSONB, 4 КиБ, шаблон 75 %, 1 000 строк",
  "475213eee4164b73bdcd9405368bfaf8": "3.8 · BYTEA, 4 КиБ, шаблон 75 %, 1 000 строк",
  "50211c95e7d14d21ab704d2308ef09aa": "3.8 · TEXT, 8 КиБ, шаблон 50 %, 1 000 строк",
  "538040e438b049f4ba9e005f7b9ff4ca": "3.8 · JSONB, 8 КиБ, шаблон 50 %, 1 000 строк",
  "58822914f6794def9fc07e69ae1bc0b9": "3.8 · BYTEA, 8 КиБ, шаблон 50 %, 1 000 строк",
  "e6eb40f2afa0498aa87475659b33833b": "3.8 · TEXT, 8 КиБ, шаблон 75 %, 1 000 строк",
  "601578a56b874fd6ba4c83b5c6ba35f9": "3.8 · JSONB, 8 КиБ, шаблон 75 %, 1 000 строк",
  "36ec9bfb05d247f49ebc2b854bede2c8": "3.8 · BYTEA, 8 КиБ, шаблон 75 %, 1 000 строк",
  "8c3db9070f6040409a8c37d585241b31": "3.9 · TEXT, 4 КиБ, шаблон 50 %, 10 000 строк",
  "86fcdc0b2d3646d2b0deb5a938291b27": "3.7 · Масштаб, 100 000 строк",
  "cffb8c8d699b4efcbd724bbb3e486947": "3.7 · Масштаб, 10 000 строк",
  "87d294fd69184e2d945e0435d9ce0a0d": "3.3 · Кадр ZSTD вынесен в TOAST",
  "073b6331ca964edeb6fd87f4150695b4": "3.3 · Кадр ZSTD ещё в строке",
  "e02a5cdf1aa84c9f8e9792d8a6010a4e": "3.4 · PGLZ сжал все значения",
  "d0f75047005048508ddaab3a42d43a08": "3.4 · Порог PGLZ, до сжатия",
  "2c55ba1618af4b90a264af5194b265d2": "3.4 · LZ4 сжал все значения",
  "d33e3cd4d8464ea39c653bdc88855dc2": "3.4 · Порог LZ4, до сжатия",
  "06a4a32e804e43249c45b95e94f9c5b2": "3.5 · Полное чтение, 50 % шаблона",
  "9ef2ce07b5a14458a23629767f6cf0a4": "3.5 · Полное чтение, 25 % шаблона",
  "4f1a93a727c94e71b29cc2143fe1cfef": "3.5 · Полное чтение без шаблона",
  "aabd4fb249be42a890139d33da70d9f0": "3.3. EXTERNAL, граница выноса, BYTEA 2 000 байт",
  "41c059f4b1a84117a485b2dbc024dbf3": "3.3. EXTERNAL, граница выноса, BYTEA 2 001 байт",
  "7c9c73201c0446b8aea257de3903267a": "3.6. Лимит вставки и размера, JSONB 2 КиБ, шаблон 25 %",
  "087551393667465e8912b14354e66a8f": "3.6. Уровни ZSTD, JSONB 2 КиБ, шаблон 50 %"
}));
function reps(n){return fmt(n,0)+(n===1?' повтор':n>=2&&n<=4?' повтора':' повторов');}
function experimentTitle(item){
  return courseRuns.get(item.id)||item.experiment_name||'Эксперимент';
}
function historyEntry(item){
  const row=el('li','history-item');
  const text=el('div','history-entry'), p=item.params;
  text.append(el('span','course-title',experimentTitle(item)),el('strong','',compactParams(p)),
    el('small','',historyDate(item.created_at)+' · '+reps(p.repeats)+' · seed '+fmt(p.seed,0)+' · ID '+shortId(item.id)));
  const open=el('button','button secondary','Открыть');
  open.dataset.runId=item.id;
  open.type='button';
  open.setAttribute('aria-label','Открыть '+experimentTitle(item)+' · '+shortId(item.id)+' · '+compactParams(p));
  row.addEventListener('click',e=>{
    if(!open.disabled && (open.contains(e.target) || !window.getSelection()?.toString()))openHistory(item,open);
  });
  row.append(text,open);
  return row;
}
function historyButton(id){
  if(!id)return null;
  const buttons=$$('#history-list button[data-run-id]');
  return buttons.find(button=>button.dataset.runId===id)
    || buttons.find(button=>publicRunId(button.dataset.runId)===publicRunId(id));
}
function drawHistory(){
  const target=$('#history-list');
  const focusedId=target.contains(document.activeElement)?document.activeElement.dataset.runId:null;
  target.hidden=!historyItems.length;
  $('#history-status').hidden=historyItems.length>0;
  // The history API returns one list in descending created_at/id order.
  target.replaceChildren(...historyItems.map(historyEntry));
  if(focusedId)(historyButton(focusedId)||$('#history-title')).focus({preventScroll:true});
  $('#history-status').textContent=historyItems.length
    ? ''
    : 'Нет доступных прогонов курсовой работы.';
}
async function refreshHistory(extra=''){
  const sequence=++historySequence;
  const refresh=$('#history-refresh'), notice=$('#history-warning');
  refresh.disabled=true;
  notice.hidden=true;
  if(!historyItems.length)$('#history-status').textContent='Загружаем локальную историю…';
  try {
    const data=await request('/api/history');
    if(sequence!==historySequence)return;
    if(!Array.isArray(data.runs))throw new Error('В ответе нет списка истории.');
    const seen=new Set();
    historyItems=data.runs.filter(meta=>{
      if(!validRunId(meta?.id)||!meta.params||seen.has(meta.id))return false;
      if(!courseRuns.has(meta.id)&&!meta.experiment_name)return false;
      seen.add(meta.id);
      return true;
    });
    const courseOrder=[...courseRuns.keys()];
    historyItems.sort((a,b)=>courseOrder.indexOf(a.id)-courseOrder.indexOf(b.id));
    drawHistory();
    const missing=[...courseRuns.keys()].filter(id=>!seen.has(id)).length;
    const warning=[extra,missing?'Нет данных для '+missing+' из '+courseRuns.size+' прогонов. Проверьте папку history_archive.':'',safeMessage(data.warning)].filter(Boolean).join(' ');
    notice.textContent=warning;notice.hidden=!warning;
  } catch(e) {
    if(sequence!==historySequence)return;
    if(!historyItems.length)$('#history-status').textContent='Не удалось загрузить локальную историю.';
    notice.textContent=[extra,safeMessage(e.message,'Обновите список, чтобы повторить.')].filter(Boolean).join(' ');
    notice.hidden=false;
  } finally{
    if(sequence===historySequence)refresh.disabled=false;
  }
}
async function openHistory(item,button){
  const n=++openSequence, notice=$('#history-warning');
  if(running){
    notice.textContent='Дождитесь окончания текущего эксперимента, чтобы открыть старый результат.';
    notice.hidden=false;return;
  }
  openButtonTokens.set(button,n);
  button.disabled=true;button.textContent='Открываем…';
  try{
    const full=await request('/api/history/'+encodeURIComponent(item.id));
    if(!Array.isArray(full.rows)||!full.params||!full.environment)throw new Error('Неполный сохранённый результат.');
    if(n===openSequence&&!running){
      render(full,item.id,full.params,item);
      refreshForm();
      history.replaceState(null,'','#run-'+shortId(item.id));
    }
  }catch(error){
    if(n===openSequence){notice.textContent=safeMessage(error.message,'Не удалось открыть выбранный прогон.');notice.hidden=false;}
  }finally{
    if(openButtonTokens.get(button)===n){
      openButtonTokens.delete(button);
      button.disabled=false;button.textContent='Открыть';
    }
  }
}
function setTheme(dark,save){
  document.documentElement.dataset.theme=dark?'dark':'light';
  $('#theme-toggle').setAttribute('aria-pressed',String(dark));
  $('#theme-label').textContent=dark?'Тёмная тема':'Светлая тема';
  if(save)try{localStorage.setItem('volkov-toast-theme',dark?'dark':'light');}catch{}
}
function initHistory(){
  let theme='dark';
  try{if(localStorage.getItem('volkov-toast-theme')==='light')theme='light';}catch{}
  setTheme(theme==='dark',false);
  $('#theme-toggle').addEventListener('click',()=>setTheme(document.documentElement.dataset.theme!=='dark',true));
  $('#history-refresh').addEventListener('click',()=>refreshHistory());
  function followLink(){
    if(location.hash==='#history'){
      $('#history').scrollIntoView({block:'start'});return;
    }
    const token=/^#run-([a-f0-9]{12})$/.exec(location.hash)?.[1];
    if(!token || running)return;
    const item=historyItems.find(x=>shortId(x.id)===token);
    if(item)openHistory(item,historyButton(item.id));
  }
  refreshHistory().then(followLink);
  window.addEventListener('hashchange',followLink);
  document.addEventListener('visibilitychange',()=>{
    if(!document.hidden&&!running&&!$('#history-refresh').disabled)refreshHistory();
  });
}
refreshForm();
health();
initHistory();
