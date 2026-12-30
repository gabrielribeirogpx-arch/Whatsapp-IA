"use client";

import { useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";
import { BulkValidation } from "./BulkValidation";

type Check = { accepted: number; dates: string[]; line: string; label: string;
  errors: { row: number; reason: string }[]; check: string | null };
type Run = { paused: boolean; low: boolean; id: string; occurrence: number; revision: number; at: string; line: string;
  category: string; counts: Record<string, number>; can_change: boolean };
type Report = { runs: Run[]; templates: { id: string; name: string }[] };
const field = "rounded-lg border bg-white px-3 py-2";
const primary = "rounded-lg bg-teal-800 px-4 py-2 text-white";
const reason: Record<string, string> = {
  pdf: "PDF ausente ou divergente", identity_or_consent: "Vínculo ou autorização indisponível",
  ambiguous: "Titular ambíguo", duplicate: "Destinatário repetido", mismatch: "Documento trocado",
  opt_out: "Contato recusou o recebimento", template: "Modelo indisponível",
  quality: "Aguarde a recuperação da qualidade da linha.", outside_hours: "Escolha um dia útil dentro do expediente", past: "Escolha um horário futuro",
  calendar: "Confira os horários e o intervalo", revision: "Atualize antes de alterar",
  preview_changed: "A lista mudou. Valide novamente.", terminal: "Sem pendências para alterar",
};
const states: Record<string, string> = {
  pending: "Pendentes", queued: "Na fila", blocked: "Bloqueados", uncertain: "Em conciliação",
  accepted: "Aceitos pelo simulador", sent: "Enviados", delivered: "Entregues", read: "Lidos",
  failed: "Falhas", cancelled: "Cancelados", replaced: "Substituídos",
};

export function CampaignDemo({ contract, zone }: { contract: string; zone: string }) {
  const [report, setReport] = useState<Report>();
  const [preview, setPreview] = useState<{ body: object; result: Check }>();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const base = "/api/sia-demo/" + contract + "/campaigns";
  async function request<T>(path: string, body?: object): Promise<T> {
    const res = await apiFetch(base + path, body ? { method: "POST", body: JSON.stringify(body) } : { cache: "no-store" });
    if (!res.ok) {
      const detail = (await res.json().catch(() => null))?.detail;
      throw new Error(reason[detail] || (res.status === 422 ? "Confira os campos e as linhas do CSV." : "Operação indisponível. Atualize a lista."));
    }
    return res.json();
  }
  async function update(work?: () => Promise<string>) {
    setBusy(true); setError(""); setMessage("");
    try {
      if (work) setMessage(await work());
      setReport(await request<Report>(""));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Confira a conexão.");
    } finally { setBusy(false); }
  }
  useEffect(() => { void update(); }, [contract]);
  const format = (at: string) => new Date(at).toLocaleString("pt-BR", { timeZone: zone });
  return <section className="space-y-3 border-t pt-4" aria-label="Campanha de demonstração">
    <h3 className="font-semibold">Campanha de documentos · simulação</h3>
    <BulkValidation base={base} templates={report?.templates ?? []} />
    <p>Somente referências fictícias de boletos, titulares e PDFs já verificados. Nenhum disparo real.</p>
    <p>CSV em UTF-8 separado por ponto e vírgula. Até 500 linhas, 128 KiB e 1.000 destinatários somando as ocorrências.</p>
    <p>O calendário segue {zone}. Informe o início em UTC e confira a prévia no fuso do contrato.</p>
    <form onChange={() => setPreview(undefined)} onSubmit={e => {
      e.preventDefault();
      const data = new FormData(e.currentTarget);
      void update(async () => {
        const file = data.get("file") as File;
        if (file.size > 131072) throw new Error("O arquivo excede 128 KiB.");
        const body = { series: crypto.randomUUID(), csv: new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer()),
          template: data.get("template"), first: data.get("first") + "Z",
          mapping: { bill: data.get("bill"), holder: data.get("holder"), document: data.get("document") },
          days: Number(data.get("days")), occurrences: Number(data.get("times")),
          opens: Number(data.get("opens")), closes: Number(data.get("closes")) };
        const result = await request<Check>("/import/preview", body);
        setPreview({ body, result });
        return "Prévia calculada. Confira antes de agendar.";
      });
    }}>
      <fieldset disabled={busy} className="grid gap-3 sm:grid-cols-2">
        <legend className="mb-2 font-medium">Lista de destinatários e calendário</legend>
        <label className="grid">Planilha de campanha<input name="file" type="file" accept=".csv" required /></label>
        <label className="grid">Modelo aprovado<select className={field} required name="template">
          <option value="">Selecione</option>
          {report?.templates.map(t => <option key={t.id} value={t.id}>{t.name}</option>)}
        </select></label>
        {[["bill","Boleto","ref"],["holder","Titular","subject"],["document","PDF","pdf"]].map(([id,label,value]) =>
          <label className="grid" key={id}>Coluna · {label}<input name={id} required className={field} defaultValue={value} /></label>)}
        <label className="grid">Início UTC<input className={field} type="datetime-local" name="first" required /></label>
        {([["times","Ocorrências",1,8,2],["days","Intervalo em dias",7,90,7],["opens","Início local em horas",8,19,8],
           ["closes","Fim local em horas",9,20,20]] as const).map(([id,label,min,max,value]) =>
          <label className="grid" key={id}>{label}<input name={id} className={field} required type="number" min={min} max={max} defaultValue={value} /></label>)}
        <button className={field}>Conferir campanha</button>
      </fieldset>
    </form>
    {preview && <div className="rounded-lg bg-slate-50 p-3">
      <p>{preview.result.accepted} válidos por ocorrência · {preview.result.label} · linha {preview.result.line}</p>
      <p>PDF individual, nome, valor, vencimento, botão de acesso e opção SAIR.</p>
      <p>{preview.result.dates.map(format).join(" · ")}</p>
      {preview.result.errors.map(x => <p key={x.row}>Linha {x.row} · {reason[x.reason] || "Revisar"}</p>)}
      {preview.result.check && <button className={primary} disabled={busy} onClick={() => update(async () => {
        await request("/import/confirm", { ...preview.body, check: preview.result.check });
        setPreview(undefined);
        return "Simulação agendada.";
      })}>Agendar simulação</button>}
    </div>}
    <p role="status">{busy ? "Processando…" : message}</p>
    {error && <p role="alert" className="text-red-800">{error}</p>}
    <button disabled={busy} className={field} onClick={() => update()}>Atualizar campanhas</button>
    {report && <button className={field} disabled={busy} onClick={() => {
      const url = URL.createObjectURL(new Blob([JSON.stringify(report.runs)], { type: "application/json" }));
      const a = document.createElement("a"); a.href = url; a.download = "campanhas-simuladas.json"; a.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    }}>Exportar últimos 50 lotes em JSON</button>}
    {report?.runs.map(run => <article key={run.id} className="space-y-2 border-t pt-2">
      <h4 className="font-medium">{format(run.at)} · linha {run.line} · {run.category} · ocorrência {run.occurrence}</h4>
      <p>{Object.entries(run.counts).map(([k,v]) => (states[k] || k) + " " + v).join(" · ")}</p>
      {run.paused && run.can_change && <p role="alert">{run.low ? "Qualidade baixa simulada. Envios suspensos." : "Qualidade recuperada. Revise antes de retomar."}</p>}
      {run.can_change && <form className="flex flex-wrap items-end gap-2" onSubmit={e => {
        e.preventDefault();
        const action = ((e.nativeEvent as SubmitEvent).submitter as HTMLButtonElement)?.value;
        if (!action) return;
        const date = new FormData(e.currentTarget).get("date");
        void update(async () => {
          await request("/" + run.id + "/" + action, { revision: run.revision, first: action === "reschedule" ? date + "Z" : undefined });
          return "Ocorrência atualizada.";
        });
      }}>
        <label className="grid">Nova data UTC<input className={field} type="datetime-local" name="date" required /></label>
        <button disabled={busy} value="reschedule" className={field}>Reagendar</button>
        <button disabled={busy} value="recover" formNoValidate className={field}>Retomar pendentes</button>
        <button disabled={busy} value="cancel" formNoValidate className={field}>Cancelar pendentes</button>
      </form>}
    </article>)}
  </section>;
}
