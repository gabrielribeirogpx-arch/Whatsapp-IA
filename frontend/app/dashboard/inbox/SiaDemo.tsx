"use client";

import { useId, useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";
import { CampaignDemo } from "./CampaignDemo";

type Profile = { id: string; campaign?: boolean; zone: string; columns: string[]; delimiter: string };
type Preview = { check: string; new: number; duplicates: number };
type State = "open" | "settled" | "cancelled";
type Report = {
  totals: Partial<Record<State, number>>;
  items: { handle: string; state: State }[];
  events: { event: string; total: number; keep_until: string }[];
};
const states = { open: "Em aberto", settled: "Conciliado", cancelled: "Cancelado" };
const labels: Record<string, string> = {
  validate: "Validáveis", import: "Importados", duplicate: "Repetidos", rejected: "Arquivos recusados",
  grant: "Permissões", withdraw: "Revogações", view: "Consultas", denied: "Consultas recusadas",
  settled: "Conciliações", cancelled: "Cancelamentos", reserved: "Reservas", simulated: "Simulações", blocked: "Bloqueios",
};
const style = "rounded-lg border px-3 py-2 text-sm disabled:opacity-50";
async function read<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await apiFetch("/api/sia-demo/" + path, { ...init, cache: "no-store" });
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    throw new Error(typeof error?.detail === "string" ? error.detail : "Operação indisponível.");
  }
  return response.json();
}

function Importer({ profile }: { profile: Profile }) {
  const [file, setFile] = useState<File>();
  const [preview, setPreview] = useState<Preview>();
  const [report, setReport] = useState<Report>();
  const instructions = useId();
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(true);
  const base = profile.id + "/";
  const refresh = async () => {
    setBusy(true);
    setError("");
    try {
      setReport(await read<Report>(base + "report"));
    } catch {
      setReport(undefined);
      setError("Relatório indisponível. Tente atualizar antes de repetir a operação.");
    } finally {
      setBusy(false);
    }
  };
  useEffect(() => { void refresh(); }, [base]);

  async function submit(confirm: boolean) {
    if (!file || busy || (confirm && !preview)) return;
    setBusy(true);
    setError("");
    setStatus("");
    setPreview(undefined);
    try {
      const result = await read<Preview>(base + "file/" + (confirm ? "import?check=" + preview!.check : "validate"),
        { method: "POST", headers: { "Content-Type": "text/csv" }, body: file });
      if (confirm) {
        setStatus(`Importados agora ${result.new} · repetidos ${result.duplicates}`);
        await refresh();
      } else {
        setPreview(result);
        setStatus(`Validação concluída · novos ${result.new} · repetidos ${result.duplicates}`);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Atualize o relatório para conferir o resultado.");
    } finally {
      setBusy(false);
    }
  }

  return <div className="space-y-3">
    <p>Use apenas dados fictícios. Nenhum pagamento ou mensagem será enviado.</p>
    <p id={instructions}>CSV UTF-8 · até 500 registros e 128 KiB · {profile.zone}</p>
    <code className="block break-all">{profile.columns.join(profile.delimiter === "\t" ? " ⇥ " : profile.delimiter)}</code>
    <fieldset className="flex flex-wrap items-center gap-2" aria-busy={busy} disabled={busy}>
      <legend className="font-medium">Importar arquivo de teste</legend>
      <input aria-describedby={instructions} type="file" className="max-w-full" aria-label="Arquivo de boletos de teste" accept=".csv,text/csv"
        onChange={e => { setFile(e.target.files?.[0]); setPreview(undefined); setStatus(""); setError(""); }} />
      <button type="button" className={style} disabled={!file} onClick={() => submit(false)}>Validar arquivo</button>
      <button type="button" className={style + " bg-teal-800 text-white"} disabled={!preview?.new}
        onClick={() => submit(true)}>Confirmar importação</button>
      <button type="button" className={style} onClick={refresh}>Atualizar relatório</button>
    </fieldset>
    <p role="status">{busy ? "Aguarde…" : status}</p>
    {error && <p role="alert" className="text-red-800">{error}</p>}
    {report && <>
      <h4 className="font-medium">Conciliação do contrato</h4>
      <p>{(Object.keys(states) as State[]).map(s => states[s] + " " + (report.totals[s] ?? 0)).join(" · ")}</p>
      <details><summary className="cursor-pointer">Últimos 100 registros por referência interna</summary>
        {report.items.map(row => <p key={row.handle} className="break-all">{row.handle} · {states[row.state]}</p>)}
      </details>
      <details><summary className="cursor-pointer">Auditoria e retenção mínima</summary>
        {report.events.map(row => <p key={row.event}>{labels[row.event]} {row.total} · até pelo menos {row.keep_until.slice(0, 10)}</p>)}
      </details>
    </>}
  </div>;
}

export function SiaDemo() {
  const [contracts, setContracts] = useState<Profile[]>([]);
  const [selected, setSelected] = useState("");
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    read<Profile[]>("contracts").then(setContracts).catch(() => setFailed(true));
  }, []);
  const current = contracts.find(item => item.id === selected);
  return <details className="space-y-3 rounded-xl border bg-white p-4 text-sm">
    <summary className="cursor-pointer font-medium">Boletos · demonstração SIA</summary>
    {failed ? <p role="alert">Falha ao listar contratos.</p> :
      <select aria-label="Contrato de demonstração" className={style + " max-w-full"} value={selected}
        onChange={e => setSelected(e.target.value)}>
        <option value="">Selecione o contrato</option>
        {contracts.map(item => <option key={item.id} value={item.id}>{item.id}</option>)}
      </select>}
    {current && <Importer key={selected} profile={current} />}
    {current?.campaign && <CampaignDemo key={"campaign-"+selected} contract={selected} zone={current.zone} />}
  </details>;
}
