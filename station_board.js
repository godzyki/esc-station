// Підсумок і порівняння моторів борту: спільна розмітка для стенда (/load) та історії (/logs).
// Дані - відповідь /api/load/board. Функції повертають HTML; у контейнера має бути клас bv.
const BV=(()=>{
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const num=(v,d=0)=>v==null?"—":(+v).toLocaleString("uk",{minimumFractionDigits:d,maximumFractionDigits:d});
const sg=(v,d=1)=>{v=+(+v).toFixed(d)||0;return (v>0?"+":"")+num(v,d);};
const PL=["FL","FR","RL","RR"], NM={FL:"Передній лівий",FR:"Передній правий",RL:"Задній лівий",RR:"Задній правий"}, LEFT={FL:1,RL:1};
const uid=u=>esc(u.slice(0,6)+"…"+u.slice(-4)), tail=u=>"ESC "+uid(u);
const wires=s=>({L:"дроти лівої сторони",R:"дроти правої сторони"})[s]||"—";
document.head.insertAdjacentHTML("beforeend",`<style>
.ban{padding:11px 14px;border-radius:10px;margin:10px 0;background:var(--idle-bg)} .ban b{display:block}
.ban.ok{background:var(--ok-bg);color:var(--ok)} .ban.bad{background:var(--bad-bg);color:var(--bad)} .ban.warn{background:var(--warn-bg);color:var(--warn)}
.cmp{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:18px}
.lg{display:flex;gap:16px;font-size:12.5px;margin:4px 0 8px;flex-wrap:wrap} .lg i{display:inline-block;width:11px;height:11px;border-radius:3px;margin-right:6px;vertical-align:-1px}
.boards{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:18px}
.bd{display:grid;grid-template-columns:1fr 1fr;gap:8px;border:1px solid var(--line);border-radius:12px;padding:10px;max-width:360px}
.mt{border-radius:8px;background:var(--idle-bg);padding:8px 10px;font-size:13px} .mt.mv{outline:2px solid var(--s2)} .mt b{display:block;font-size:12px;color:var(--muted);font-weight:500}
.car{display:grid;grid-template-columns:minmax(0,1fr) minmax(110px,190px) minmax(0,1fr);gap:10px 14px;max-width:760px;margin:10px auto} .car>svg{grid-column:2;grid-row:1/4;align-self:stretch;height:100%}
.sd{text-align:center;align-self:end} .sd b{display:block;font-size:22px;font-weight:600;font-variant-numeric:tabular-nums;line-height:1.25}
.wh{border:1px solid var(--line);border-radius:10px;padding:9px 11px;font-size:13px} .wh b{font-size:14px;display:block} .sum{max-width:760px;margin:12px auto 0}
@media (max-width:640px){.car{grid-template-columns:1fr 1fr} .car>svg{grid-column:1/3!important;grid-row:1!important;height:300px} .car>div{grid-column:auto!important;grid-row:auto!important}}
.bv svg{display:block;width:100%;overflow:visible} .bv svg text{fill:var(--muted);font-size:11.5px} .bv svg text.v{fill:var(--text);font-variant-numeric:tabular-nums}
</style>`);

// ---------- виміри, за якими підбираються місця ----------
const WAY={1:"вперед","-1":"назад"};
const rowName=r=>r.kind==="start"?`рушання ${WAY[r.way]}`:r.kind==="low"?`газ ${r.pct} % ${WAY[r.way]}`:`${r.pct} % обертів ${WAY[r.way]}`;
const rowVal=(r,k="side")=>r[k]==null?"—":(k==="side"?sg:num)(r[k],r.kind==="start"?2:1)+(r.kind==="start"?" с":" %");
const faultText=s=>s.rows.filter(r=>r.fault.length).map(r=>`${rowName(r)}: ${r.fault.map(p=>NM[p].toLowerCase()).join(", ")}`).join("; ");
const partial=B=>B.partial?.length?`<div class="ban warn"><b>Підбір попередній, враховано не всі виміри</b>Немає руху назад, малого газу та рушань: ${B.partial.map(p=>NM[p].toLowerCase()).join(", ")}. Повторіть тест цих моторів у режимі «Обидві сторони». До цього розставлення не починається.</div>`:"";

// ---------- підсумкова схема борту ----------
const CAR=`<svg viewBox="0 0 190 340" preserveAspectRatio="xMidYMid meet" role="img" aria-label="Борт, вигляд зверху: чотири колеса, перед угорі"><path d="M95 4l-9 13h18z" fill="var(--muted)"/><text x="95" y="31" text-anchor="middle">перед</text>
  <g stroke="var(--muted)" stroke-width="5"><path d="M30 92H160M30 262H160"/></g><path d="M66 42h58q18 0 20 20v228q-2 20-20 20H66q-18 0-20-20V62q2-20 20-20z" fill="var(--idle-bg)" stroke="var(--muted)" stroke-width="2"/>
  ${[[8,58],[156,58],[8,228],[156,228]].map(([x,y])=>`<rect x="${x}" y="${y}" width="26" height="68" rx="8" fill="var(--text)"/>`).join("")}
  ${[["FL",70,92],["FR",120,92],["RL",70,262],["RR",120,262]].map(([p,x,y])=>`<circle cx="${x}" cy="${y}" r="19" fill="var(--card)" stroke="var(--ok)" stroke-width="2.5"/><text class="v" x="${x}" y="${y+4}" text-anchor="middle" style="font-size:12.5px;font-weight:600">${p}</text>`).join("")}</svg>`;
// "" - підсумку ще немає: не всі мотори випробувано або їх треба переставити
function final(B){
  const A=B?.analysis; if(!A||A.error||A.moves.length||B.active||B.partial.length)return "";
  const fw=A.now.rows.filter(r=>r.kind==="step"&&r.way===1);
  const side=(p)=>LEFT[p]?"L":"R",at=(p,q)=>B.units[p].run.results.find(r=>r.side===side(p)&&r.loaded&&r.target===q);
  const tg=[...new Set(B.units.FL.run.results.map(r=>r.target))].filter(q=>PL.every(p=>at(p,q))).sort((a,b)=>a-b),top=tg.at(-1);
  const mean=(s,q,k)=>{const v=PL.filter(p=>side(p)===s).map(p=>at(p,q)[k]);return (v[0]+v[1])/2;};
  const rows=tg.map((q,i)=>({q,pct:at("FL",q).pct,l:mean("L",q,"rpm_eq"),r:mean("R",q,"rpm_eq"),li:mean("L",q,"i_motor"),ri:mean("R",q,"i_motor"),d:fw[i].side}));
  const w=rows.reduce((a,r)=>Math.abs(r.d)>Math.abs(a.d)?r:a),okF=Math.abs(w.d)<=A.tol,oth=A.now.rows.filter(r=>!fw.includes(r)&&Math.abs(r.eq)>1),flt=faultText(A.now),ok=okF&&!oth.length&&!flt,last=rows.at(-1),bad=PL.filter(p=>B.units[p].vesc_id!==B.ids[p]);
  const wh=p=>{const u=B.units[p],r=at(p,top),idok=u.vesc_id===B.ids[p];return `<div class="wh"><b>${NM[p]}</b><span class="chip ${idok?"PASS":""}">VESC ID ${B.ids[p]}${idok?" ✓":""}</span> <span class="muted small">${tail(u.uuid)}</span>
    <div style="margin-top:4px">${num(r.rpm_eq)} об/хв · ${num(r.i_motor,1)} А</div><div class="muted small">${u.setup?"відкалібровано "+esc(u.setup.slice(0,16)):"калібрування для цього місця у звітах немає"}</div></div>`;};
  const sd=(t,rpm,i)=>`<div class="sd"><span class="muted small">${t}, ${last.pct} %</span><b>${num(rpm)} об/хв</b><span class="muted small">у середньому ${num(i,1)} А</span></div>`;
  return `<h2>Підсумок борту ${esc(B.vehicle)}</h2><div class="ban ${ok?"ok":"warn"}"><b>${ok?"Ліва і права сторони однакові":okF?"Вперед сторони однакові, але інші виміри відрізняються":"Сторони відрізняються"}</b>Найбільша різниця обертів уперед ${num(Math.abs(w.d),1)} % на ступені ${w.pct} %${okF?`, це в межах похибки стенда (${num(A.tol,1)} %)`:`, швидша ${w.d>0?"ліва":"права"}. Кращої розстановки цих моторів немає`}.${oth.length?`<div>Ліва мінус права: ${oth.map(r=>`${rowName(r)} ${rowVal(r)}`).join("; ")}. Кращої розстановки цих моторів немає.</div>`:""}${flt?`<div>Не рушив або смикнув у протилежний бік: ${flt}.</div>`:""}</div>
    ${bad.length?`<div class="ban warn">Інший VESC ID на ESC: ${bad.map(p=>`${NM[p].toLowerCase()} (${B.units[p].vesc_id??"не прочитано"}, потрібен ${B.ids[p]})`).join(", ")}. Підключіть його та запишіть ID.</div>`:""}
    <div class="car">${CAR}<div style="grid-column:1;grid-row:1">${sd("Ліва сторона",last.l,last.li)}</div><div style="grid-column:3;grid-row:1">${sd("Права сторона",last.r,last.ri)}</div>
      <div style="grid-column:1;grid-row:2">${wh("FL")}</div><div style="grid-column:3;grid-row:2">${wh("FR")}</div><div style="grid-column:1;grid-row:3">${wh("RL")}</div><div style="grid-column:3;grid-row:3">${wh("RR")}</div></div>
    <div class="tw sum"><table><thead><tr><th>Ступінь</th><th class="n">Ліва, об/хв</th><th class="n">Права, об/хв</th><th class="n">Різниця, %</th><th class="n">Ліва, А</th><th class="n">Права, А</th></tr></thead><tbody>${rows.map(r=>`<tr><td>${r.pct} %</td><td class="n">${num(r.l)}</td><td class="n">${num(r.r)}</td><td class="n"><b>${sg(r.d)}</b></td><td class="n">${num(r.li,1)}</td><td class="n">${num(r.ri,1)}</td></tr>`).join("")}</tbody></table></div>
    <p class="small muted sum">За тестами кожного мотора на стенді з дротами його сторони, зведено до однакової напруги. Струм на стенді залежить від натягу ланцюга й нагріву навантаження, тому показаний лише для довідки.</p>`;
}

// ---------- порівняння і підбір ----------
const MET={rpm_eq:["Оберти за однакової напруги","об/хв",0],i_motor:["Струм мотора","А",1],p_in:["Потужність від батареї","Вт",0],eff:["ККД (оцінка)","%",1]};
// горизонтальні стовпчики від нуля: rows=[{t,v:[..],tip}], кольори за серіями
function bars(rows,cols,ext,d=1){
  const W=360,L=112,Q=52,bh=rows[0].v.length>1?11:15,gap=11,rh=rows[0].v.length*(bh+2)+gap,H=rows.length*rh+4,x=v=>L+(v+ext)/(2*ext)*(W-L-Q);
  return `<svg viewBox="0 0 ${W} ${H}" role="img" style="max-width:390px"><line x1="${x(0)}" x2="${x(0)}" y1="0" y2="${H}" stroke="var(--muted)"/>${rows.map((r,i)=>`<g data-tip="${esc(r.tip)}"><rect x="0" y="${i*rh}" width="${W}" height="${rh}" fill="transparent"/><text x="${L-46}" y="${i*rh+rh/2+3}" text-anchor="end">${esc(r.t)}</text>${r.v.map((v,j)=>{const a=x(Math.min(0,v)),w=Math.max(1.5,Math.abs(x(v)-x(0))),yy=i*rh+gap/2+j*(bh+2);
    return `<rect x="${v<0?a:x(0)}" y="${yy}" width="${w}" height="${bh}" rx="3" fill="${cols[j]}"/><text class="v" x="${v<0?a-4:x(0)+w+4}" y="${yy+bh-2}" text-anchor="${v<0?"end":"start"}">${sg(v,d)}</text>`;}).join("")}</g>`).join("")}</svg>`;
}
function boardPic(B,title,as,moved){return `<div><h3>${title}</h3><div class="small muted" style="max-width:360px;text-align:center">↑ перед</div><div class="bd">${PL.map(p=>{const from=PL.find(q=>B.units[q].uuid===as[p]);
  return `<div class="mt ${moved&&from!==p?"mv":""}"><b>${NM[p]} · ID ${B.ids[p]}</b>${uid(as[p])}${moved?`<div class="small ${from===p?"muted":""}">${from===p?"залишається":"був: "+NM[from].toLowerCase()}</div>`:""}</div>`;}).join("")}</div></div>`;}
function compare(B,metric){
  const have=B?PL.filter(p=>B.units[p].run):[]; if(have.length<2)return "";
  const A=B.analysis; let h=`<h2>Порівняння моторів борту ${esc(B.vehicle)}</h2>`;
  if(!A) h+=`<div class="ban">Рекомендація з'явиться, коли буде випробувано всі чотири мотори. Залишилось: ${B.missing.map(p=>NM[p].toLowerCase()).join(", ")}.</div>`;
  else if(A.error) h+=partial(B)+`<div class="ban bad">${esc(A.error)}</div>`;
  else{
    const st=s=>s.rows.filter(r=>r.kind==="step"),worst=(s,k="side")=>Math.max(...st(s).map(r=>Math.abs(r[k]))),kinds=new Set(A.now.rows.map(r=>r.kind+r.way)).size,as0=Object.fromEntries(PL.map(p=>[p,B.units[p].uuid]));
    h+=partial(B)+(B.partial.length?`<div class="ban"><b>Попередньо, за наявними вимірами: ${A.moves.length?`переставити мотори (${A.moves.length})`:"мотори на своїх місцях"}</b>Найбільша різниця обертів лівої та правої сторін ${num(worst(A.now),1)} %. Після повторних тестів висновок може змінитися.</div>`:A.moves.length?`<div class="ban warn"><b>Рекомендація: переставити мотори (${A.moves.length}) разом з їхніми ESC</b>Найбільша різниця обертів лівої та правої сторін: ${num(worst(A.now),1)} % → ${num(worst(A.best),1)} %, моторів на одній осі: ${num(worst(A.now,"axle"),1)} % → ${num(worst(A.best,"axle"),1)} %. Загальна оцінка за всіма вимірами (менше — краще): ${num(A.now.cost,2)} → ${num(A.best.cost,2)}.${A.now.faults!==A.best.faults?` Відмов рушання: ${A.now.faults} → ${A.best.faults}.`:""}</div>`
      :`<div class="ban ok"><b>Рекомендація: залишити мотори на своїх місцях</b>Найбільша різниця обертів лівої та правої сторін ${num(worst(A.now),1)} %. ${A.both_ways?"Інші розстановки не дають виграшу, більшого за похибку":"Перестановка в межах однієї сторони не дає виграшу, більшого за похибку"} (${num(A.tol,1)}). Загальна оцінка за всіма вимірами ${num(A.now.cost,2)}.</div>`);
    if(!A.both_ways) h+=`<div class="ban warn">Не для всіх моторів є всі виміри з обома положеннями дротів, тому перевірено лише перестановки всередині однієї сторони (${A.variants} варіанти з 24). Щоб порівняти всі, повторіть тести в режимі «Обидві сторони».</div>`;
    h+=`<div class="boards">${boardPic(B,"Зараз",as0,false)}${A.moves.length?boardPic(B,"Рекомендовано",A.assign,true):""}`;
    if(A.moves.length) h+=`<div><h3>Кроки</h3><ol>${A.moves.map(m=>`<li>${B.done.includes(m.uuid)?"✓ ":""}ESC ${uid(m.uuid)}: ${NM[m.from].toLowerCase()} → <b>${NM[m.to].toLowerCase()}</b>, VESC ID ${B.ids[m.to]}. ${B.done.includes(m.uuid)?"Готово":m.cross?"Змінюється сторона: перестановка двох дротів і калібрування":"Лише запис нового ID"}</li>`).join("")}</ol></div>`;
    h+=`</div>`;
    const ser=A.moves.length?[A.now,A.best]:[A.now],cols=["var(--series)","var(--s2)"];
    const grp=[["Ступені вперед",r=>r.kind==="step"&&r.way===1],["Ступені назад",r=>r.kind==="step"&&r.way<0],["Малий газ уперед",r=>r.kind==="low"&&r.way===1],["Малий газ назад",r=>r.kind==="low"&&r.way<0],["Рушання: час розгону, с",r=>r.kind==="start"]]
      .map(([t,f])=>({t,start:t.startsWith("Руш"),it:A.now.rows.map((r,i)=>({r,s:ser.map(x=>x.rows[i])})).filter(o=>f(o.r)&&o.s.every(x=>x.side!=null))})).filter(g=>g.it.length);
    const ext=st=>Math.max(st?.05:1,...grp.filter(g=>g.start===st).flatMap(g=>g.it.flatMap(o=>o.s.map(x=>Math.abs(x.side)))))*1.05,tip=o=>`${rowName(o.r)}: ${o.s.map(x=>rowVal(x)).join(" → ")}; різниця на осях: ${o.s.map(x=>rowVal(x,"axle")).join(" → ")}${o.r.side_i==null?"":`; струм: ${o.s.map(x=>sg(x.side_i)+" %").join(" → ")}`}`;
    h+=`<h3>Ліва сторона мінус права, %</h3>${A.moves.length?`<div class="lg"><span><i style="background:var(--series)"></i>зараз</span><span><i style="background:var(--s2)"></i>рекомендовано</span></div>`:""}<div class="cmp">${grp.map(g=>`<div><div class="small muted">${g.t}</div>${bars(g.it.map(o=>({t:g.start?WAY[o.r.way]:o.r.pct+" %",v:o.s.map(x=>x.side),tip:tip(o)})),cols,ext(g.start),g.start?2:1)}</div>`).join("")}</div>`;
    const fl=ser.map(faultText); if(fl.some(Boolean)) h+=`<div class="ban warn"><b>Мотор не рушив або смикнув у протилежний бік</b>${A.moves.length?"Зараз — ":""}${fl[0]||"немає"}.${A.moves.length?` Після перестановки — ${fl[1]||"немає"}.`:""}</div>`;
    h+=`<p class="small muted">${kinds>1?"У підборі беруть участь ступені вперед, ступені назад, малий газ і рушання, кожна група з однаковою вагою. Спільна шкала: 1 — це 1 % обертів на ступені, 5 % на малому газі або 0,15 с розгону з місця. Розстановки, де мотор не рушає, відкидаються, якщо є кращі.":"У підборі враховано лише ступені вперед: інших вимірів для всіх чотирьох моторів немає."} Струм показано для довідки.</p>`;
    h+=`<p class="small muted">${A.spread!=null?`Повторюваність стенда за повторними прогонами: ${num(A.spread,1)} за спільною шкалою.`:"Повторюваність стенда ще не виміряна: випробуйте один із моторів двічі."} Датчики напруги цих ESC розходяться на ${num(Math.max(...PL.map(p=>B.units[p].run.sensor))-Math.min(...PL.map(p=>B.units[p].run.sensor)),1)} %, це враховано: порівняння вважає батарею однаковою для всіх тестів. Випробовуйте чотири мотори поспіль, не заряджаючи батарею між ними.</p>`;
  }
  const [mn,mu,md]=MET[metric],G=[];
  ["L","R"].forEach(d=>[...new Set(have.flatMap(p=>B.units[p].run.results.filter(r=>r.side===d&&r.loaded&&r.target).map(r=>r.target)))].sort((a,b)=>a-b).forEach(q=>{const it=have.map(p=>({p,r:B.units[p].run.results.find(r=>r.side===d&&r.target===q&&r.loaded)})).filter(o=>o.r&&o.r[metric]!=null);if(it.length>1)G.push({d,q,it,m:it.reduce((a,o)=>a+o.r[metric],0)/it.length});}));
  const ex=Math.max(1,...G.flatMap(g=>g.it.map(o=>Math.abs(100*(o.r[metric]/g.m-1)))))*1.05;
  h+=`<div class="row" style="margin-top:20px"><h3 style="margin:0">Відхилення кожного мотора від середнього, %</h3><select id="met" aria-label="Показник">${Object.entries(MET).map(([k,v])=>`<option value="${k}" ${k===metric?"selected":""}>${v[0]}</option>`).join("")}</select><span class="sp"></span><a href="/api/load/csv?vehicle=${B.vehicle}">Завантажити CSV</a></div>
    <div class="cmp" style="margin-top:8px">${G.map(g=>`<div><div class="small muted">${wires(g.d)[0].toUpperCase()+wires(g.d).slice(1)}, ${g.it[0].r.pct} % обертів · середнє ${num(g.m,md)} ${mu}</div>${bars(g.it.map(o=>({t:o.p,v:[100*(o.r[metric]/g.m-1)],tip:`${NM[o.p]}: ${num(o.r[metric],md)} ${mu}`})),["var(--series)"],ex)}</div>`).join("")}</div>`;
  return h;
}
// ---------- вперед і назад ----------
const stepName=r=>r.low?`газ ${r.pct} %`:`${r.pct} % обертів`;
function back(B){
  const K=B?.back; if(!K||!PL.some(p=>B.units[p].run))return "";
  const have=PL.filter(p=>K.motors[p]),miss=K.missing.filter(p=>B.units[p].uuid);
  if(!have.length&&B.partial.length)return ""; // про це вже сказано у порівнянні моторів
  let h=`<h2>Вперед і назад</h2>`;
  if(miss.length&&!B.partial.length) h+=`<div class="ban">Рух назад ще не випробувано: ${miss.map(p=>NM[p].toLowerCase()).join(", ")}. Повторіть тест цих моторів у режимі «Обидві сторони».</div>`;
  if(!have.length) return h;
  const lim=r=>r.low?K.low_tol:K.tol, d=(v,t)=>v==null?"—":Math.abs(v)>t?`<b style="color:var(--warn)">${sg(v)}</b>`:sg(v);
  if(K.rows.length){
    const w=K.rows.filter(r=>r.change!=null&&Math.abs(r.change)>lim(r)),st=K.rows.filter(r=>r.change==null),own=have.filter(p=>K.motors[p].notes.length),bad=w.length||st.length;
    h+=`<div class="ban ${bad||own.length?"warn":"ok"}"><b>${bad?"Борт може поводитися по-різному вперед і назад":own.length?"Сторони змінюються однаково, але є зауваження до моторів":"За моторами й ESC борт їхатиме вперед і назад однаково"}</b>${w.length?`Різниця сторін змінюється: ${w.map(r=>`${stepName(r)} — ${sg(r.fwd)} % вперед, ${sg(r.back)} % назад`).join("; ")}. `:""}${st.length?`Не всі мотори рушили: ${st.map(stepName).join(", ")}. `:""}${own.length?`<ul style="margin:4px 0;padding-left:20px">${own.map(p=>`<li>${NM[p]}: ${esc(K.motors[p].notes.join("; "))}</li>`).join("")}</ul>`:""}${bad||own.length?"":"Різниця лівої та правої сторін не змінюється. Якщо борт усе ж тягне, перевірте імпульси PPM, ланцюги та розподіл ваги."}</div>
      <div class="tw sum"><table><thead><tr><th>Ліва мінус права, %</th><th class="n">Вперед</th><th class="n">Назад</th><th class="n">Зміна</th></tr></thead><tbody>${K.rows.map(r=>`<tr><td>${stepName(r)}</td><td class="n">${r.fwd==null?"не рушив":sg(r.fwd)}</td><td class="n">${r.back==null?"не рушив":sg(r.back)}</td><td class="n">${d(r.change,lim(r))}</td></tr>`).join("")}</tbody></table></div>`;
  }
  const cols=K.motors[have[0]].rows, cell=(m,c)=>{const r=m.rows.find(x=>x.low===c.low&&x.pct===c.pct);return !r?"—":r.diff==null?`<b style="color:var(--bad)">не рушив ${[r.fwd==null&&"вперед",r.back==null&&"назад"].filter(Boolean).join(" і ")}</b>`:`<span data-tip="Вперед ${num(r.fwd)} об/хв, ${num(r.i_fwd,1)} А; назад ${num(r.back)} об/хв, ${num(r.i_back,1)} А">${d(r.diff,lim(r))}</span>`;};
  const go=x=>!x?"—":`${x.t==null?"не рушив":num(x.t,2)+" с"}, ${num(x.i_max)} А${x.ok<x.n?` <b style="color:var(--bad)">(${x.ok} з ${x.n})</b>`:""}${x.kick?' <b style="color:var(--warn)">ривок</b>':""}`;
  return h+`<h3>Кожен мотор: наскільки назад швидше (+) або повільніше (−), %</h3><div class="tw"><table><thead><tr><th>Місце</th>${cols.map(c=>`<th class="n">${stepName(c)}</th>`).join("")}<th>Рушання вперед</th><th>Рушання назад</th></tr></thead><tbody>${have.map(p=>`<tr><td>${NM[p]}</td>${cols.map(c=>`<td class="n">${cell(K.motors[p],c)}</td>`).join("")}<td>${go(K.motors[p].starts.fwd)}</td><td>${go(K.motors[p].starts.back)}</td></tr>`).join("")}</tbody></table></div>
    <p class="small muted">Дроти своєї сторони, рух назад — від'ємний duty, як від пульта. Рушання: час до 90 % швидкості та найбільший струм, 3 спроби в кожен бік. На малому газі навантаження стенда слабке, тому там видно роботу самого ESC за датчиками Холла. Усі ці виміри враховано в підборі місць.</p>`;
}
return {final,compare,back,wires,uid,num,sg,PL,NM,LEFT};
})();
