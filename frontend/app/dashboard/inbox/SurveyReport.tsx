"use client";

import { useState } from "react";
import { apiFetch } from "@/lib/api";

type Report = {
  eligible: number;
  csat_count: number;
  nps_count: number;
  csat_percent: number | null;
  nps: number | null;
};

export function SurveyReport({ sector }: { sector: string }) {
  const [report, setReport] = useState<Report>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const field = "rounded-lg border bg-white px-3 py-2";
  return (
    <section className="my-4 rounded-xl bg-slate-50 p-4 text-sm">
      <h2 className="font-semibold">Satisfação por setor</h2>
      <p>Data de encerramento do protocolo em Brasília. Escolha até 366 dias.</p>
      <form className="my-3 flex flex-wrap items-end gap-3" onChange={() => {
        setReport(undefined);
        setError(false);
      }} onSubmit={async e => {
        e.preventDefault();
        const data = new FormData(e.currentTarget);
        const params = new URLSearchParams({ start: String(data.get("start")), end: String(data.get("end")) });
        setReport(undefined);
        setError(false);
        setBusy(true);
        try {
          const response = await apiFetch("/api/inbox/sectors/" + sector + "/satisfaction?" + params, { cache: "no-store" });
          if (!response.ok) throw new Error();
          setReport(await response.json());
        } catch {
          setError(true);
        } finally {
          setBusy(false);
        }
      }}>
        <label className="grid gap-1">Encerrados de<input type="date" name="start" className={field} disabled={busy} required /></label>
        <label className="grid gap-1">Encerrados até<input type="date" name="end" className={field} disabled={busy} required /></label>
        <button disabled={busy} className={field}>{busy ? "Consultando…" : "Consultar satisfação"}</button>
      </form>
      {error && <p role="alert">Confira o período e seu vínculo com o setor.</p>}
      {report && <div role="status">
        <p>Protocolos elegíveis · {report.eligible}</p>
        <p>CSAT · {report.csat_percent === null ? "Sem notas" : report.csat_percent.toLocaleString("pt-BR") + "%"} ({report.csat_count})</p>
        <p>NPS · {report.nps === null ? "Sem notas" : report.nps.toLocaleString("pt-BR")} ({report.nps_count})</p>
        <p className="mt-2 text-xs">Notas 4 e 5 contam para o CSAT. O NPS subtrai o percentual de detratores (0 a 6) do de promotores (9 e 10). Os números entre parênteses indicam as respostas consideradas no momento da consulta.</p>
      </div>}
    </section>
  );
}
