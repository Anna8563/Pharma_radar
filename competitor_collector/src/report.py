"""Build an offline HTML dashboard from collect.py's competitors.json output."""

import argparse
import html
import json
from pathlib import Path


OUTPUT_ROOT = Path(__file__).resolve().parents[1] / "output"


def latest_default_input():
    run_files = sorted(OUTPUT_ROOT.glob("run_*/competitors.json"), key=lambda path: path.parent.name, reverse=True)
    if run_files:
        return run_files[0]
    return OUTPUT_ROOT / "competitors.json"


def json_for_html(value):
    # Prevent JSON strings from closing the embedded script element.
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def render_report(data):
    payload = json_for_html(data)
    title = html.escape("Pharma Radar — " + str(data.get("indication", "сводка")))
    collected_at = html.escape(str(data.get("collectedAt", "не указано")))
    return r'''<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>''' + title + r'''</title>
<style>
:root{font:15px/1.45 "Segoe UI",Arial,sans-serif;color:#17252b;background:#f3f6f5}*{box-sizing:border-box}body{margin:0}header{background:#123b36;color:#fff;padding:28px max(24px,calc((100% - 1200px)/2))}header h1{font-size:25px;margin:0 0 5px}header p{margin:0;color:#c4d8d2}.wrap{max-width:1200px;padding:24px;margin:auto}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}.card,section{background:#fff;border:1px solid #dce6e2;border-radius:10px;padding:17px}.card span{display:block;color:#5c706b;font-size:13px}.card strong{font-size:25px}.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:14px}h2{font-size:18px;margin:0 0 12px}.chart{display:grid;gap:9px}.barrow{display:grid;grid-template-columns:minmax(110px,1fr) 3fr auto;gap:9px;align-items:center}.label{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:13px}.track{height:13px;background:#edf2ef;border-radius:9px;overflow:hidden}.bar{height:100%;background:#277c69;border-radius:9px}.bar.price{background:#dc8c32}.value{font-size:12px;white-space:nowrap}.toolbar{display:flex;gap:10px;flex-wrap:wrap;margin:18px 0 10px}.toolbar input,.toolbar select{padding:9px 11px;border:1px solid #cbd8d3;border-radius:7px;background:#fff;font:inherit}input{min-width:230px;flex:1} .tablebox{overflow:auto}table{width:100%;border-collapse:collapse;font-size:13px}th,td{text-align:left;padding:9px 10px;border-bottom:1px solid #e6ece9;vertical-align:top}th{position:sticky;top:0;background:#f5f8f7}a{color:#176b5b} .note{font-size:13px;color:#536661;background:#f7f9f8;padding:12px;border-radius:7px;margin-top:14px}.empty{color:#6c7d78;padding:12px}@media(max-width:750px){.grid{grid-template-columns:1fr}.barrow{grid-template-columns:minmax(90px,1fr) 2fr auto}}
</style></head><body><header><h1>''' + title + r'''</h1><p>Снимок данных: ''' + collected_at + r'''</p></header>
<main class="wrap"><section><div class="toolbar" style="margin:0"><label for="molecule"><strong>Показать препараты:</strong></label><select id="molecule"></select><span id="scope" class="note" style="margin:0;padding:8px 10px"></span></div></section>
<div class="cards" id="cards" style="margin-top:14px"></div>
<section style="margin-top:14px"><h2>Проверка кандидатов по источникам</h2><div class="tablebox"><table><thead><tr><th>Источник</th><th>Проверено</th><th>Найдено</th><th>Не найдено</th><th>Ошибки</th><th>Не проверялось</th></tr></thead><tbody id="candidateStats"></tbody></table></div></section>
<div class="grid"><section><h2>Максимальная предельная цена по МНН</h2><div id="priceChart" class="chart"></div></section><section><h2>Записи ГРЛС по МНН</h2><div id="grlsChart" class="chart"></div></section></div>
<section style="margin-top:14px"><h2>Реестр предельных цен</h2><div class="toolbar"><input id="search" placeholder="Поиск по МНН, названию, дозировке"><select id="status"><option value="">Все статусы</option></select></div><div class="tablebox"><table><thead><tr><th>МНН</th><th>Торговое название</th><th>Форма / дозировка / упаковка</th><th>Предельная цена без НДС, ₽</th><th>Дата</th><th>Статус</th><th>Источник</th></tr></thead><tbody id="prices"></tbody></table></div><button id="morePrices" hidden>Показать ещё</button></section>
<section style="margin-top:14px"><h2>Записи ГРЛС</h2><div class="tablebox"><table><thead><tr><th>МНН</th><th>Статус реестра</th><th>Поля записи</th></tr></thead><tbody id="grls"></tbody></table></div><button id="moreGrls" hidden>Показать ещё</button></section>
<section style="margin-top:14px"><h2>Закупки ЕИС</h2><div class="toolbar"><input id="purchaseSearch" placeholder="Поиск по МНН, заказчику, предмету или номеру"><button id="morePurchase" hidden>Показать ещё</button></div><div class="tablebox"><table><thead><tr><th>МНН</th><th>Закон</th><th>Реестр / договор</th><th>Заказчик</th><th>Предмет закупки</th><th>Сумма контракта</th><th>Дата</th><th>Карточка</th></tr></thead><tbody id="purchase"></tbody></table></div>
<div class="note">Сумма в карточке ЕИС относится ко всему контракту и не всегда равна стоимости конкретного препарата. В списке 223-ФЗ предмет лекарства может быть не показан, поэтому совпадение поискового запроса требует проверки по карточке закупки. Данные ЕИС не отражают коммерческие продажи, фактические поставки и долю рынка.</div></section>
<section style="margin-top:14px"><h2>Результаты по каждому кандидату</h2><div class="toolbar"><input id="candidateSearch" placeholder="Поиск по названию или MOL ID"></div><div class="tablebox"><table><thead><tr><th>MOL ID</th><th>Кандидат</th><th>ГРЛС</th><th>Реестр предельных цен</th><th>ЕИС закупок</th></tr></thead><tbody id="candidateSummary"></tbody></table></div><button id="moreCandidates" hidden>Показать ещё</button></section></main>
<script>
const data = ''' + payload + r''';
const prices=data.priceRecords||[], products=data.grlsProducts||[], purchase=data.purchaseSearches||[], contracts=data.purchaseContracts||[], candidateSummary=data.candidateSearchSummary||[];
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
const grouped=(rows,key)=>rows.reduce((o,r)=>((o[r[key]||"Не указано"]=(o[r[key]||"Не указано"]||0)+1),o),{});
const priceCounts=grouped(prices,"inn"), grlsCounts=grouped(products,"innConfigured"), contractCounts=grouped(contracts,"innConfigured");
const moleculeNames=[...new Set([...Object.keys(priceCounts),...Object.keys(grlsCounts),...Object.keys(contractCounts)])].sort((a,b)=>(priceCounts[b]||0)-(priceCounts[a]||0));
const rankedNames=moleculeNames.filter(n=>priceCounts[n]);
const topNames=(rankedNames.length?rankedNames:moleculeNames).slice(0,5);
const moleculeSelect=document.getElementById("molecule");
for(const [value,label] of [["top","Топ-5 по числу записей цен"],["all","Все молекулы"],...moleculeNames.map(n=>[n,n])]){const o=document.createElement("option");o.value=value;o.textContent=label;moleculeSelect.appendChild(o)}
function selectedNames(){return moleculeSelect.value==="all"?moleculeNames:moleculeSelect.value==="top"?topNames:[moleculeSelect.value]}
function inScope(row,field,names){return names.includes(row[field]||row.inn||row.innConfigured)}
function drawChart(id,counts,price=false){const entries=Object.entries(counts).sort((a,b)=>b[1]-a[1]).slice(0,8), max=Math.max(1,...entries.map(x=>x[1]));document.getElementById(id).innerHTML=entries.length?entries.map(([name,n])=>`<div class="barrow"><span class="label" title="${esc(name)}">${esc(name)}</span><div class="track"><div class="bar ${price?'price':''}" style="width:${n/max*100}%"></div></div><span class="value">${price?Number(n).toLocaleString('ru-RU',{maximumFractionDigits:0})+' ₽':n}</span></div>`).join(""):'<div class="empty">Нет данных</div>'}
const parsePrice=s=>{if(!s)return null;const n=Number(String(s).replace(/\s/g,"").replace(",","." ).replace(/[^\d.-]/g,""));return Number.isFinite(n)?n:null};
const status=document.getElementById("status"), statuses=[...new Set(prices.map(r=>r.recordStatus).filter(Boolean))];for(const s of statuses){const o=document.createElement("option");o.value=s;o.textContent=s;status.appendChild(o)}
let priceLimit=10, grlsLimit=10, purchaseLimit=10;
function render(){const names=selectedNames(), q=document.getElementById("search").value.toLocaleLowerCase("ru"), st=status.value;
 const scopedPrices=prices.filter(r=>inScope(r,"inn",names)), scopedProducts=products.filter(r=>inScope(r,"innConfigured",names)), scopedPurchase=purchase.filter(r=>names.includes(r.inn)), scopedContracts=contracts.filter(r=>names.includes(r.innConfigured));
 const scopedMax={};for(const r of scopedPrices){const n=parsePrice(r.maxPriceRubWithoutVat),k=r.inn||r.innConfigured||"Не указано";if(n!==null)scopedMax[k]=Math.max(scopedMax[k]||0,n)}
 drawChart("priceChart",scopedMax,true);drawChart("grlsChart",grouped(scopedProducts,"innConfigured"));
 document.getElementById("scope").textContent=`Показано ${names.length} из ${moleculeNames.length} молекул`;
 const cards=[["Кандидаты в списке",candidateSummary.length],["Молекулы с рыночными записями",names.length],["Записи ГРЛС",scopedProducts.length],["Записи предельных цен",scopedPrices.length],["Контракты ЕИС",scopedContracts.length],["Поисковые запросы ЕИС",scopedPurchase.length]];
 document.getElementById("cards").innerHTML=cards.map(([a,b])=>`<div class="card"><span>${esc(a)}</span><strong>${esc(b)}</strong></div>`).join("");
 const rows=scopedPrices.filter(r=>(!st||r.recordStatus===st)&&JSON.stringify(r).toLocaleLowerCase("ru").includes(q));
 document.getElementById("prices").innerHTML=rows.length?rows.slice(0,priceLimit).map(r=>`<tr><td>${esc(r.inn||r.innConfigured)}</td><td>${esc(r.tradeName)}</td><td>${esc(r.dosageAndPack)}</td><td>${esc(r.maxPriceRubWithoutVat)}</td><td>${esc(r.priceRegistrationDate)}</td><td>${esc(r.recordStatus)}</td><td>${r.detailUrl?`<a href="${esc(r.detailUrl)}" target="_blank" rel="noopener">Карточка</a>`:'—'}</td></tr>`).join(""):'<tr><td colspan="7" class="empty">Записей нет</td></tr>';
 document.getElementById("morePrices").hidden=rows.length<=priceLimit;document.getElementById("morePrices").textContent=`Показать ещё (${rows.length-priceLimit})`;
 document.getElementById("grls").innerHTML=scopedProducts.length?scopedProducts.slice(0,grlsLimit).map(r=>`<tr><td>${esc(r.innConfigured)}</td><td>${esc(r.registryFileStatus)}</td><td><details><summary>Показать поля (${Object.keys(r.fields||{}).length})</summary><pre>${esc(JSON.stringify(r.fields||{},null,2))}</pre></details></td></tr>`).join(""):'<tr><td colspan="3" class="empty">Записей нет</td></tr>';
 document.getElementById("moreGrls").hidden=scopedProducts.length<=grlsLimit;document.getElementById("moreGrls").textContent=`Показать ещё (${scopedProducts.length-grlsLimit})`;
 const pq=document.getElementById("purchaseSearch").value.toLocaleLowerCase("ru"), contractRows=scopedContracts.filter(r=>JSON.stringify(r).toLocaleLowerCase("ru").includes(pq));
 const body=contracts.length?contractRows.slice(0,purchaseLimit).map(r=>`<tr><td>${esc(r.innConfigured)}</td><td>${esc(r.law)}</td><td>${esc(r.registryNumber)}<br>${esc(r.contractNumber)}</td><td>${esc(r.customer)}</td><td>${esc((r.purchaseItems||[]).join("; ")||r.matchedSearchTerm)}</td><td>${esc(r.contractPriceRub)}</td><td>${esc(r.contractDate)}</td><td>${r.detailUrl?`<a href="${esc(r.detailUrl)}" target="_blank" rel="noopener">Карточка</a>`:'—'}</td></tr>`).join("") : scopedPurchase.map(r=>`<tr><td>${esc(r.inn)}</td><td>${esc(r.law||"—")}</td><td>${esc(r.collectionStatus)}</td><td colspan="4">${esc(r.searchTerm||"")}</td><td><a href="${esc(r.searchUrl)}" target="_blank" rel="noopener">Открыть поиск ЕИС</a></td></tr>`).join("");
 document.getElementById("purchase").innerHTML=body||'<tr><td colspan="8" class="empty">Записей ЕИС нет</td></tr>';
 const more=document.getElementById("morePurchase");more.hidden=contracts.length===0||contractRows.length<=purchaseLimit;more.textContent=`Показать ещё (${contractRows.length-purchaseLimit})`;
}
const candidateSourceNames=["ГРЛС","Реестр предельных цен","ЕИС закупок"];
function renderCandidateStats(){document.getElementById("candidateStats").innerHTML=candidateSourceNames.map(source=>{const counts={found:0,notFound:0,errors:0,unchecked:0};for(const row of candidateSummary){const value=row[source]||"не проверялся";if(value==="найдено")counts.found++;else if(value==="не найдено")counts.notFound++;else if(value==="ошибка источника")counts.errors++;else counts.unchecked++}const checked=counts.found+counts.notFound+counts.errors;return `<tr><td>${esc(source)}</td><td>${checked}</td><td>${counts.found}</td><td>${counts.notFound}</td><td>${counts.errors}</td><td>${counts.unchecked}</td></tr>`}).join("")||'<tr><td colspan="6" class="empty">Сводка по кандидатам отсутствует</td></tr>'}
let candidateLimit=10;
function renderCandidateSummary(){const q=document.getElementById("candidateSearch").value.toLocaleLowerCase("ru"), rows=candidateSummary.filter(r=>`${r.mol_id||""} ${r.candidateName||""}`.toLocaleLowerCase("ru").includes(q));document.getElementById("candidateSummary").innerHTML=rows.length?rows.slice(0,candidateLimit).map(r=>`<tr><td>${esc(r.mol_id)}</td><td>${esc(r.candidateName)}</td><td>${esc(r["ГРЛС"]||"—")}</td><td>${esc(r["Реестр предельных цен"]||"—")}</td><td>${esc(r["ЕИС закупок"]||"—")}</td></tr>`).join(""):'<tr><td colspan="5" class="empty">Сводка по кандидатам отсутствует</td></tr>';const more=document.getElementById("moreCandidates");more.hidden=rows.length<=candidateLimit;more.textContent=`Показать ещё (${rows.length-candidateLimit})`}
render();renderCandidateStats();renderCandidateSummary();document.getElementById("candidateSearch").addEventListener("input",()=>{candidateLimit=10;renderCandidateSummary()});document.getElementById("moreCandidates").addEventListener("click",()=>{candidateLimit+=10;renderCandidateSummary()});moleculeSelect.addEventListener("change",()=>{priceLimit=10;grlsLimit=10;purchaseLimit=10;render()});document.getElementById("search").addEventListener("input",()=>{priceLimit=10;render()});status.addEventListener("change",render);document.getElementById("purchaseSearch").addEventListener("input",()=>{purchaseLimit=10;render()});
document.getElementById("morePrices").addEventListener("click",()=>{priceLimit+=10;render()});document.getElementById("moreGrls").addEventListener("click",()=>{grlsLimit+=10;render()});document.getElementById("morePurchase").addEventListener("click",()=>{purchaseLimit+=10;render()});
</script></body></html>'''


def main():
    parser = argparse.ArgumentParser(description="Создать HTML-сводку по результатам сбора Pharma Radar.")
    parser.add_argument("--input", type=Path, help="competitors.json; по умолчанию результаты последнего запуска")
    parser.add_argument("--output", type=Path, help="Путь для HTML-отчёта; по умолчанию рядом с входным JSON")
    args = parser.parse_args()
    input_path = args.input or latest_default_input()
    output_path = args.output or input_path.parent / "report.html"
    data = json.loads(input_path.read_text(encoding="utf-8"))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render_report(data), encoding="utf-8")
    print("HTML-отчёт создан: {}".format(output_path.resolve()))


if __name__ == "__main__":
    main()
