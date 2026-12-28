// Схема дротів мотора, спільна для всіх сторінок станції: зверху сторона ESC, знизу сторона мотора.
// Програмний реверс не використовується: напрямок правих моторів задає з'єднання жовтого й зеленого навхрест.
(()=>{
const C={blue:["синій","#2563eb","#fff"],green:["зелений","#15803d","#fff"],yellow:["жовтий","#eab308","#1a1a1a"]};
const TO={blue:"синього",green:"зеленого",yellow:"жовтого"};
const M=["blue","green","yellow"];  // мотор завжди в цьому порядку
const SIDE={L:["blue","green","yellow"],R:["blue","yellow","green"]};  // дроти ESC, до яких приєднано дроти мотора з M
const X=[84,150,216];
const side=p=>p==="FL"||p==="RL"?"L":"R";
const cap=s=>s==="L"?"колір у колір":"жовтий і зелений навхрест";
const st=document.createElement("style");
st.textContent=".wr{display:flex;gap:16px;flex-wrap:wrap;align-items:flex-start;margin:8px 0}.wr figure{margin:0;flex:1 1 220px;max-width:300px}"
  +".wr figcaption{font-size:12.5px;color:var(--muted);margin-bottom:4px}.wr figcaption b{color:var(--text)}"
  +".wr svg{display:block;width:100%;height:auto}.wr svg text{font-size:12px}.wr svg .m{fill:var(--muted)}"
  +".wr svg .i{fill:none;stroke:var(--text);stroke-width:1.8;stroke-linejoin:round;stroke-linecap:round}.wr svg .f{fill:var(--text)}";
document.head.appendChild(st);

const ESC=`<g class="i"><path d="M135 18V5M165 18V5" stroke-width="5"/><rect x="104" y="18" width="92" height="76" rx="5"/>`
  +[128,150,172].map(x=>[33,51].map(y=>`<circle cx="${x}" cy="${y}" r="7.5"/><path d="M${x-3} ${y}h6"/>`).join("")).join("")
  +`<rect x="109" y="64" width="7" height="25" rx="1"/><path d="M109 70h7M109 76.5h7M109 83h7"/><rect x="124" y="64" width="16" height="6" rx="1"/><rect x="166" y="70" width="20" height="16" rx="2"/></g>`;
const MOTOR=`<g class="i"><rect x="122" y="204" width="56" height="13" rx="3"/><rect x="96" y="217" width="104" height="56"/>`
  +`<path d="M96 221c-9 0-13 5-13 13v22c0 8 4 13 13 13M200 213h8v64h-8zM208 219c10 0 15 6 15 15v22c0 9-5 15-15 15M83 241H62v8h21M112 273v8M184 273v8M104 281h88"/>`
  +[227,236,245,254,263].map(y=>`<path d="M106 ${y}h84"/>`).join("")+`</g>`;

function svg(s,mark){
  const o=SIDE[s], wire=(d,c)=>`<path d="${d}" fill="none" stroke="var(--text)" stroke-opacity=".4" stroke-width="8"/><path d="${d}" fill="none" stroke="${C[c][1]}" stroke-width="5.5"/>`;
  const plug=(x,y,c)=>`<rect x="${x-29}" y="${y}" width="58" height="21" rx="4" fill="${C[c][1]}"/><text x="${x}" y="${y+14.5}" text-anchor="middle" font-weight="600" style="fill:${C[c][2]}">${C[c][0]}</text>`;
  let h=`<svg viewBox="0 0 300 286" role="img" aria-label="Дроти ESC і мотора: ${M.map((m,i)=>`${C[o[i]][0]} ESC — ${C[m][0]} мотора`).join(", ")}">`
    +`<path d="M0 149H48M252 149H300" stroke="var(--line)" stroke-width="1.5" stroke-dasharray="4 4"/>`
    +`<text x="0" y="58" class="m">ESC</text><text x="0" y="249" class="m">мотор</text>`;
  M.forEach((m,i)=>{const x=X[i], a=126+24*i, b=134+16*i;
    h+=wire(`M${a} 95C${a} 112 ${x} 106 ${x} 127`,o[i])+wire(`M${x} 171C${x} 192 ${b} 184 ${b} 203`,m)+plug(x,127,o[i])+plug(x,150,m);});
  if(mark) h+=`<rect x="${X[1]-34}" y="122" width="${X[2]-X[1]+68}" height="54" rx="8" fill="none" stroke="var(--warn)" stroke-width="2.5"/>`;
  return h+ESC+MOTOR+"</svg>";
}
const fig=(s,title,mark)=>`<figure><figcaption><b>${title}:</b> ${cap(s)}</figcaption>${svg(s,mark)}</figure>`;

window.wiringSide=side;
// схема для одного місця
window.wiringHtml=p=>{const s=side(p);return `<div class="wr">${fig(s,s==="L"?"Ліва сторона":"Права сторона")}</div>`;};
// обидві сторони поруч
window.wiringBoth=()=>`<div class="wr">${fig("L","Ліва сторона")}${fig("R","Права сторона")}</div>`;
// що переставити, коли мотор переходить з місця f на місце t; "" - якщо сторона та сама
window.swapText=(f,t)=>{if(side(f)===side(t))return "";const o=SIDE[side(t)];
  return `Поміняйте місцями жовтий і зелений дроти мотора: ${[1,2].map(i=>`${C[M[i]][0]} мотора — до ${TO[o[i]]} ESC`).join(", ")}. Синій не чіпайте.`;};
window.swapHtml=(f,t)=>side(f)===side(t)?"":`<div class="wr">${fig(side(f),"Зараз",true)}${fig(side(t),"Має бути",true)}</div>`;
})();
