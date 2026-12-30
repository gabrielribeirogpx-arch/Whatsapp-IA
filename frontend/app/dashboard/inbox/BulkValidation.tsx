"use client";

import { useState } from "react";
import { apiFetch } from "@/lib/api";

type Page = { page: number; rows: number; digest: string };
type Series = {page: number; run: string | null; scheduled_at: string;
  accepted: number; blocked: number; rejected: number; issues: Record<string,number> };
type Receipt = { series: Series[];
  operation: string; state: string; digest: string; pages: Page[];
  report?: { total: number; accepted: number; fingerprint: string;
    pages: Array<Page & { accepted: number; errors: Record<string, number> }> };
};
const field = "rounded-lg border bg-white p-2 min-w-0";

async function sha(text: string) {
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(hash), x => x.toString(16).padStart(2, "0")).join("");
}

export function BulkValidation({ base, templates }: {
  base: string; templates: Array<{ id: string; name: string }>;
}) {
  const [current, setCurrent] = useState("");
  const [result, setResult] = useState<Receipt>();
  const [note, setNote] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function request<T>(suffix: string, body?: object): Promise<T> {
    const response = await apiFetch(base + "/bulk/" + suffix, body
      ? { method: "POST", body: JSON.stringify(body) } : { cache: "no-store" });
    if (!response.ok) throw Error(response.status === 409
      ? "Confira se todas as partes são da mesma lista." : "Confira a autorização, o prazo e o formato do CSV.");
    return response.json();
  }
  async function schedule(form: FormData) {
    if (!result?.report || result.operation !== current.trim() || result.state !== "validated") return;
    setBusy(true); setError(""); setNote("");
    try {
      const id = result.operation;
      const first = result.series[0]?.scheduled_at || new Date(String(form.get("first")) + ":00Z").toISOString();
      const file = form.get("confirmed") as File;
      if (!file.size || file.size > 20 * 131072) throw Error("Tamanho de lista inválido.");
      const rows = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer()).split(/\r?\n/);
      const header = rows.shift();
      if (rows[rows.length-1] === "") rows.pop();
      if (rows.length !== result.report.total) throw Error("Selecione a mesma lista validada.");
      const chunks = [];
      for (const part of result.pages) {
        const csv = [header,...rows.splice(0,part.rows)].join("\n")+"\n";
        if (await sha(csv) !== part.digest) throw Error("Lista divergente. Confira a parte " + part.page + ".");
        chunks.push(csv);
      }
      const series = [...result.series];
      for (const part of result.pages.slice(series.length)) {
        setNote("Confirmando parte " + part.page + " de " + chunks.length);
        const receipt = await request<Series>(id + "/schedule/" + part.page, {
          manifest: result.digest, fingerprint: result.report.fingerprint, first, csv: chunks[part.page-1]
        });
        if (receipt.page !== part.page) throw Error("Recibo divergente.");
        series.push(receipt);
        setResult({...result,series:[...series]});
      }
      setNote("Processamento dos lotes concluído. Confira agendamentos e bloqueios.");
    } catch {
      setNote(""); setError("Processamento interrompido. Consulte o resultado antes de retomar a mesma lista. Partes confirmadas continuam agendadas.");
    } finally {setBusy(false);}
  }
  async function run(form?: FormData, resume = false) {
    setBusy(true); setResult(undefined); setError(""); setNote("");
    try {
      const id = current.trim() || (form ? crypto.randomUUID() : "");
      if (!/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(id)) {
        throw Error("Informe o identificador da validação.");
      }
      setCurrent(id);
      if (form) {
        const file = form.get("bulk") as File;
        if (!file.size || file.size > 20 * 131072) throw Error("Tamanho de lista inválido.");
        const lines = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer()).split(/\r?\n/);
        const header = lines.shift();
        if (lines[lines.length - 1] === "") lines.pop();
        if (!header || !lines.length || lines.length > 10000 || lines.some(x => !x.trim())) {
          throw Error("Use cabeçalho e até 10.000 linhas preenchidas.");
        }
        const pages = Math.ceil(lines.length / 500);
        for (let i = 0; i < pages; i++) {
          setNote("Carregando parte " + (i + 1) + " de " + pages);
          const csv = [header, ...lines.slice(500*i, 500*(i+1))].join("\n") + "\n";
          const digest = await sha(csv);
          const part = await request<Page>(id + "/pages/" + (i+1), {
            csv, digest, pages, template: form.get("model"),
            mapping: { bill: form.get("bill"), holder: form.get("holder"), document: form.get("document") },
          });
          if (part.page !== i+1 || part.digest !== digest) throw Error("Confira a integridade da parte.");
        }
      }
      if (form || resume) await request(id + "/validate", {});
      const state = await request<Receipt>(id);
      setResult(state);
      setNote(state.report
        ? state.report.accepted + " de " + state.report.total + " registros válidos."
        : state.state === "uploading" ? "Reenvie a mesma planilha para completar as partes."
        : "Validação em fila. Consulte o resultado pelo identificador.");
    } catch (e) {
      setNote(""); setError(e instanceof Error ? e.message : "Falha na validação.");
    } finally { setBusy(false); }
  }
  return <details className="min-w-0 rounded-lg border p-3">
    <summary className="cursor-pointer font-semibold">Validar até 10.000 registros</summary>
    <p>Somente simulação. CSV UTF-8, três colunas separadas por ponto e vírgula, uma linha por destinatário.
      Até 20 partes de 500 registros e 128 KiB cada. Salve o identificador para retomar em até uma hora.</p>
    <fieldset disabled={busy} className="grid gap-2">
      <label className="grid">Identificador da validação
        <input className={field} value={current} onChange={e => {setCurrent(e.target.value); setResult(undefined); setNote("");}} /></label>
      <div className="flex flex-wrap gap-2">
        <button type="button" className={field} onClick={() => void run()}>Consultar resultado</button>
        <button type="button" className={field} onClick={() => void run(undefined,true)}>Retomar validação</button>
        <button type="button" className={field} onClick={() => {setCurrent(""); setResult(undefined); setNote(""); setError("");}}>Nova lista</button>
      </div>
      <form className="grid gap-2" onSubmit={e=>{e.preventDefault(); void run(new FormData(e.currentTarget));}}>
        <label className="grid">Lista em lotes<input name="bulk" type="file" required accept=".csv" /></label>
        <label className="grid">Modelo para validação<select className={field} name="model" required>
          <option value="">Selecione</option>{templates.map(t=><option key={t.id} value={t.id}>{t.name}</option>)}</select></label>
        {[["bill","Boleto","ref"],["holder","Titular","subject"],["document","PDF","pdf"]].map(([name,label,initial])=>
          <label className="grid" key={name}>Campo em lote · {label}<input name={name} defaultValue={initial} required className={field} /></label>)}
        <button className={field}>Validar lista sem agendar</button>
      </form>
    </fieldset>
    <p role="status">{note}</p>{error && <p role="alert">{error}</p>}
    {result && <div className="break-words text-sm">
      <p>Manifesto SHA-256 · {result.digest || "Em composição"}</p>
      {result.state === "validated" && <>
        <p role="status">Partes confirmadas {result.series.length} de {result.pages.length} · Agendados {result.series.reduce((n,r)=>n+r.accepted,0)} · Bloqueados {result.series.reduce((n,r)=>n+r.blocked,0)} · Rejeitados {result.series.reduce((n,r)=>n+r.rejected,0)}</p>
        {result.series.map(r=><p key={r.page}>Lote {r.page} · {r.run || "Sem agendamento"} · {r.scheduled_at}
          {Object.entries(r.issues).map(([k,v])=><span key={k}> · {k} ({v})</span>)}</p>)}
        {current.trim()===result.operation && result.series.length<result.pages.length &&
          <form className="grid gap-2 my-3" onSubmit={e=>{e.preventDefault(); void schedule(new FormData(e.currentTarget));}}>
            <fieldset disabled={busy} className="grid gap-2">
              <p>Uma ocorrência simulada por lote, em dia útil das 8h às 20h locais do contrato. Cada lote confirmado permanece ativo mesmo se a próxima parte falhar.</p>
              {!result.series.length && <label>Agendar em UTC <input className={field} type="datetime-local" name="first" required /></label>}
              <label>Reapresente o CSV validado <input type="file" name="confirmed" accept=".csv" required /></label>
              <button className={field}>Confirmar e agendar lotes simulados</button>
            </fieldset>
          </form>}
      </>}
      {result.report?.pages.map(p=><p key={p.page}>Parte {p.page} · {p.accepted} de {p.rows} válidos · {p.digest}
        {Object.entries(p.errors).map(([key,count])=><span key={key}> · {key} ({count})</span>)}</p>)}
    </div>}
  </details>;
}
