"use client";

import { useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";

type Row = {
  category: string; name: string; contract: string; unit: string; ceiling: number;
  allocated: number; confirmed: number; failed: number; estimated: string; unit_price: string;
  warning: boolean; alerted_at: string | null;
};
type Annual = {
  item: "utility" | "marketing" | "service"; contract: string; start_month: string;
  base_units: number; reserve_units: number; consumed: number; held: number; monthly: number;
  free: number; waived: number; invoice: string; warning: boolean; body?: string; notice?: string;
  allowance: Record<string, number>;
};
const names = { utility: "Utilidade", marketing: "Marketing", service: "Serviço" };
type Report = {
  annual: Annual[];
  period: string; rows: Row[]; categories: Record<string, string>;
  exempt: { meta_human: number; other_routing: number };
};
const field = "min-w-0 rounded-lg border p-2 text-sm";
const button = "rounded-lg bg-teal-800 px-3 py-2 text-sm text-white";
const path = "/api/inbox/contract";
const money = (n: string) => Number(n).toLocaleString("pt-BR", {
  style: "currency", currency: "BRL", maximumFractionDigits: 6,
});

export function ContractUsage() {
  const [selected, setSelected] = useState("");
  const [data, setData] = useState<Report>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function load(month = "") {
    const response = await apiFetch(path + (month ? "?period=" + month : ""), { cache: "no-store" });
    if (!response.ok) throw Error();
    return await response.json() as Report;
  }
  useEffect(() => {
    let live = true;
    const poll = () => load(selected).then(result => {
      if (live) { setData(result); setError(""); }
    }).catch(() => { if (live) setData(undefined); });
    void poll();
    const timer = setInterval(poll, 60000);
    return () => { live = false; clearInterval(timer); };
  }, [selected]);
  async function act(url: string, form: FormData) {
    setBusy(true);
    setError("");
    try {
      const period = form.get("month") + "-01";
      if (url === "report") {
        setData(await load(period));
        setSelected(period);
      } else if (url === "csv" || url === "annualCsv") {
        const result = await apiFetch(path + (url === "annualCsv" ? "/annual" : "") + "/events.csv?period=" + period, { cache: "no-store" });
        if (!result.ok) throw Error();
        const a = document.createElement("a");
        a.href = URL.createObjectURL(await result.blob());
        a.download = (url === "annualCsv" ? "entregas-" : "consumo-") + period + ".csv";
        a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 5000);
      } else {
        const values = Object.fromEntries(form);
        delete values.month;
        const body = url === "annual/revoke" ? values : { ...values, units: Number(values.units) };
        const response = await apiFetch(path + "/" + url, { method: "POST",
          body: JSON.stringify(url.startsWith("annual/") ? body : { ...body, period }) });
        if (!response.ok) throw Error();
        setData(await load(period));
        setSelected(period);
      }
    } catch {
      setError("Operação sem confirmação. Confira contrato, mês, categoria e OS antes de repetir.");
    } finally { setBusy(false); }
  }
  if (!data) return <p role="status">Consumo indisponível. Atualize a página para tentar novamente.</p>;
  const month = data.period.slice(0,7);
  return <section className="rounded-xl border bg-white p-4 text-sm">
    {data.annual?.filter(r => r.warning).map(r => <p role="status" key={r.item} className="mb-2 rounded bg-amber-100 p-2">
      {names[r.item]} · alerta anual de 80% · {r.consumed} de {r.base_units} unidades da base
    </p>)}
    {data.rows.filter(r => r.warning).map(r => <p key={r.category} role="status" className="mb-2 rounded bg-amber-100 p-2">
      {r.name} · {Math.floor(100*r.allocated/r.ceiling)}% da cota comprometida ({r.allocated} de {r.ceiling})
    </p>)}
    <details>
      <summary className="cursor-pointer font-semibold">Consumo por contrato · {month}</summary>
      <p className="my-2">Mês de Brasília. Reservas incluem tentativas pendentes. A apuração mensal do contrato anual separa entregas tarifadas de isenções. IA é custo interno sem repasse. Valores contratuais sujeitos a conciliação.</p>
      <fieldset disabled={busy} className="space-y-3">
        <form className="flex flex-wrap gap-2" key={month} onSubmit={e => {
          e.preventDefault();
          void act((e.nativeEvent as SubmitEvent).submitter?.getAttribute("value") ?? "report", new FormData(e.currentTarget));
        }}>
          <input aria-label="Mês do relatório" name="month" type="month" required defaultValue={month} className={field} />
          <button value="report" className={field}>Consultar consumo</button>
          {!!data.annual?.length && <button value="annualCsv" className={button}>Exportar entregas do mês</button>}
          <button value="csv" className={button}>Exportar conciliação CSV</button>
        </form>
        <p>Sem cobrança · Tentativas humanas {data.exempt.meta_human} · Entradas e mudanças de fila por menu {data.exempt.other_routing}</p>
        {data.annual?.map(r => <article className="space-y-1 rounded-lg border p-3" key={r.item}>
          <strong>{r.contract} · {names[r.item]} · 12 meses desde {r.start_month}</strong>
          <p>Acumulado {r.consumed} · pendências {r.held} · base {r.base_units} · reserva sob OS {r.reserve_units}</p>
          <p>Fatura do mês {money(r.invoice)} · tarifadas {r.monthly} · gratuitas {r.free} · isentas por franquia {r.waived}</p>
          {Object.entries(r.allowance).map(([line, n]) => <p key={line}>Franquia mensal da linha {line} · {n}</p>)}
          {r.notice && <p>Caixa de saída · sem envio · {r.body}</p>}
          <details><summary>Autorizações do item</summary>
            <form key={r.start_month} className="mt-2 flex flex-wrap gap-2" onSubmit={e => {
              e.preventDefault(); const form = new FormData(e.currentTarget);
              const revoke = (e.nativeEvent as SubmitEvent).submitter?.getAttribute("value") === "revoke";
              if (revoke) { form.delete("units"); form.delete("tier"); }
              if (window.confirm(revoke ? "Revogar o saldo desta referência?" : "Registrar autorização já formalizada para este item?"))
                void act(revoke ? "annual/revoke" : "annual/orders", form);
            }}>
              <input type="hidden" name="month" value={month}/><input type="hidden" name="start" value={r.start_month}/>
              <input type="hidden" name="contract" value={r.contract}/><input type="hidden" name="item" value={r.item}/>
              <select className={field} name="tier" aria-label="Tipo de instrumento">
                <option value="reserve">OS de reserva</option><option value="addendum">Aditivo</option>
              </select>
              <input className={field} required name="reference" aria-label="Referência do instrumento" placeholder="Referência"/>
              <input className={field} type="number" name="units" min={1} required aria-label="Unidades autorizadas" placeholder="Unidades"/>
              <button className={field}>Registrar autorização</button>
              <button className={field} value="revoke" formNoValidate>Revogar saldo</button>
            </form>
          </details>
        </article>)}
        {data.rows.map(r => <article key={r.category} className="rounded-lg bg-slate-50 p-3">
          <strong>{r.contract} · {r.name}</strong>
          <p>{r.allocated}/{r.ceiling} reservadas · {r.confirmed} confirmadas · {r.failed} falhas em análise</p>
          <p>{money(r.unit_price)} por {r.unit} · {r.category === "ai.guidance" ? "Custo interno sem repasse" : "Estimativa"} {money(r.estimated)}</p>
          {r.alerted_at && <p>Aviso de 80% registrado em {new Date(r.alerted_at).toLocaleString("pt-BR", { timeZone: "America/Sao_Paulo" })}</p>}
          <form className="mt-2 flex flex-wrap gap-2" onSubmit={e => {
            e.preventDefault(); void act("orders", new FormData(e.currentTarget));
          }}>
            <input type="hidden" name="category" value={r.category}/><input type="hidden" name="month" value={month}/>
            <input type="hidden" name="contract" value={r.contract}/>
            <input className={field} aria-label="Referência da OS" required name="reference" placeholder="Referência da OS"/>
            <input className={field} aria-label="Unidades adicionais" required name="units" min={1} type="number" placeholder="Unidades adicionais"/>
            <button className={field}>Registrar OS aprovada</button>
          </form>
        </article>)}
        <details><summary>Configurar rubrica mensal</summary>
          <form className="grid gap-2 sm:grid-cols-2" onSubmit={e => {
            e.preventDefault(); void act("rates", new FormData(e.currentTarget));
          }}>
            <input className={field} name="contract" placeholder="Contrato" aria-label="Contrato" required />
            <input className={field} name="month" type="month" aria-label="Mês de vigência" defaultValue={month} required />
            <select className={field} name="category" aria-label="Rubrica" required>
              {Object.entries(data.categories).map(([key,label]) => <option key={key} value={key}>{label}</option>)}
            </select>
            <input className={field} name="unit" placeholder="Unidade" aria-label="Unidade" required />
            <input className={field} type="number" min={1} name="units" placeholder="Quantidade" aria-label="Quantidade" required />
            <input className={field} type="number" min={0} step="0.000001" name="price" placeholder="Preço unitário em R$" aria-label="Preço unitário" required />
            <button className={button}>Salvar rubrica</button>
          </form>
        </details>
        {error && <p role="alert">{error}</p>}
      </fieldset>
    </details>
  </section>;
}
