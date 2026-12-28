// Схема дротів мотора, спільна для всіх сторінок станції.
// Програмний реверс не використовується: напрямок правих моторів задає перестановка двох дротів.
(()=>{
const C={blue:["синій","#2563eb"],green:["зелений","#16a34a"],yellow:["жовтий","#eab308"]};
const SIDE={L:["blue","green","yellow"],R:["blue","yellow","green"]};  // клеми ESC A, B, C
const T=["A","B","C"], X=[78,148,218];
const side=p=>p==="FL"||p==="RL"?"L":"R";
const cap=o=>o.map((c,i)=>`${T[i]} — ${C[c][0]}`).join(", ");
const st=document.createElement("style");
st.textContent=".wr{display:flex;gap:22px;flex-wrap:wrap;align-items:flex-start;margin:8px 0}.wr figure{margin:0}"
  +".wr figcaption{font-size:12.5px;color:var(--muted);margin-top:2px;max-width:270px}.wr figcaption b{color:var(--text)}"
  +".wr svg{display:block;width:270px;height:auto;max-width:100%}.wr svg text{fill:var(--text);font-size:12.5px}.wr svg .m{fill:var(--muted)}";
document.head.appendChild(st);

function svg(order,mark){
  let s=`<svg viewBox="0 0 270 136" role="img" aria-label="Клеми ESC: ${cap(order)}${mark?". Стрілка: ці два дроти поміняти місцями":""}">`
    +`<text x="0" y="39" class="m">ESC</text><rect x="40" y="20" width="216" height="28" rx="6" fill="var(--idle-bg)" stroke="var(--line)"/>`
    +`<text x="0" y="96" class="m">мотор</text>`;
  order.forEach((c,i)=>{const x=X[i];
    s+=`<text x="${x}" y="39" text-anchor="middle" font-weight="700">${T[i]}</text>`
      +`<line x1="${x}" y1="50" x2="${x}" y2="108" stroke="var(--text)" stroke-opacity=".4" stroke-width="11" stroke-linecap="round"/>`
      +`<line x1="${x}" y1="50" x2="${x}" y2="108" stroke="${C[c][1]}" stroke-width="8" stroke-linecap="round"/>`
      +`<text x="${x}" y="130" text-anchor="middle">${C[c][0]}</text>`;});
  if(mark){const a=X[mark[0]]+11,b=X[mark[1]]-11,y=79;
    s+=`<line x1="${a+6}" y1="${y}" x2="${b-6}" y2="${y}" stroke="var(--warn)" stroke-width="2.5"/>`
      +`<path d="M${a} ${y} l8 -6 v12 z M${b} ${y} l-8 -6 v12 z" fill="var(--warn)"/>`;}
  return s+"</svg>";
}
const diff=(f,t)=>[0,1,2].filter(i=>SIDE[side(f)][i]!==SIDE[side(t)][i]);

window.wiringSide=side;
// схема для одного місця
window.wiringHtml=p=>{const s=side(p);return `<div class="wr"><figure>${svg(SIDE[s])}<figcaption><b>${s==="L"?"Ліва сторона":"Права сторона"}:</b> ${cap(SIDE[s])}</figcaption></figure></div>`;};
// обидві сторони поруч
window.wiringBoth=()=>`<div class="wr">${["L","R"].map(s=>`<figure>${svg(SIDE[s])}<figcaption><b>${s==="L"?"Ліва (передній і задній лівий)":"Права (передній і задній правий)"}:</b> ${cap(SIDE[s])}</figcaption></figure>`).join("")}</div>`;
// що переставити, коли мотор переходить з місця f на місце t; "" - якщо сторона та сама
window.swapText=(f,t)=>{const d=diff(f,t),a=SIDE[side(f)];if(!d.length)return "";const k=[0,1,2].find(i=>!d.includes(i));
  return `Поміняйте місцями ${C[a[d[0]]][0]} і ${C[a[d[1]]][0]} дроти мотора (клеми ${T[d[0]]} і ${T[d[1]]}). ${C[a[k]][0][0].toUpperCase()+C[a[k]][0].slice(1)} лишається на клемі ${T[k]}.`;};
window.swapHtml=(f,t)=>{const d=diff(f,t);if(!d.length)return "";
  return `<div class="wr"><figure>${svg(SIDE[side(f)],d)}<figcaption><b>Зараз</b> (${side(f)==="L"?"ліва":"права"} сторона): ${cap(SIDE[side(f)])}</figcaption></figure>`
    +`<figure>${svg(SIDE[side(t)],d)}<figcaption><b>Має бути</b> (${side(t)==="L"?"ліва":"права"} сторона): ${cap(SIDE[side(t)])}</figcaption></figure></div>`;};
})();
