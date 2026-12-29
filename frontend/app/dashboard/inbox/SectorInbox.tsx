"use client";

import { useEffect, useRef, useState } from "react";
import { apiFetch, getMessagesByConversation, listWorkspaceUsers } from "@/lib/api";
import type { Message, WorkspaceUser } from "@/lib/types";

type Item = { id: string; name: string };
type Ticket = Item & { sector: string; protocol: string; revision: number; owner: string | null };
type Board = { agent: string; manage: boolean; sectors: Item[]; triage: Item[]; tickets: Ticket[] };
const labels = { open: "Entrada", claim: "Atendimento assumido", transfer: "Transferência", close: "Encerramento" };
type Movement = { revision: number; sector: string; kind: keyof typeof labels; reason?: string; at: string };
const field = "min-w-0 rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm";
const button = "rounded-lg bg-teal-800 px-4 py-2 text-sm font-medium text-white disabled:opacity-50";

async function request<T>(path: string, data?: object): Promise<T> {
  const response = await apiFetch("/api/inbox/" + path, data
    ? { method: "POST", body: JSON.stringify(data) } : { cache: "no-store" });
  if (!response.ok) throw new Error(String(response.status));
  return response.json();
}

export default function SectorInbox() {
  const [board, setBoard] = useState<Board>();
  const [team, setTeam] = useState<WorkspaceUser[]>([]);
  const [view, setView] = useState<{ ticket: Ticket; history: Movement[]; messages: Message[] }>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [filter, setFilter] = useState("");
  const generation = useRef(0);

  async function refresh(mutation?: () => Promise<unknown>, selected?: Ticket) {
    const id = ++generation.current;
    setBusy(true);
    setView(undefined);
    setError("");
    try {
      if (mutation) await mutation();
      const next = await request<Board>("sectors");
      const ticket = next.tickets.find(t => t.protocol === selected?.protocol);
      const users = next.manage ? await listWorkspaceUsers() : [];
      const details = ticket && {
        ticket,
        messages: await getMessagesByConversation(ticket.id),
        history: await request<Movement[]>("tickets/" + ticket.protocol + "/history"),
      };
      if (id !== generation.current) return;
      setBoard(next);
      setTeam(users.filter(u => u.status === "active" && ["owner", "admin", "member"].includes(u.role)));
      setView(details);
    } catch (e) {
      if (id !== generation.current) return;
      setBoard(undefined);
      setTeam([]);
      setError(e instanceof Error && e.message === "409"
        ? "Conflito na fila. Atualize para conferir o estado atual."
        : "Não foi possível confirmar o estado da fila. Atualize antes de tentar outra operação.");
    } finally {
      if (id === generation.current) setBusy(false);
    }
  }
  useEffect(() => {
    void refresh();
    return () => { generation.current++; };
  }, []);

  function move(item: Item, kind: Movement["kind"], fields?: FormData) {
    const ticket = "protocol" in item ? item as Ticket : undefined;
    const body = { kind, operation_id: crypto.randomUUID(), revision: ticket?.revision ?? 0,
      protocol: ticket?.protocol, sector_id: fields?.get("sector"), reason: fields?.get("reason") };
    void refresh(() => request("conversations/" + item.id + "/actions", body), kind === "claim" ? ticket : undefined);
  }
  const name = (id: string) => board?.sectors.find(s => s.id === id)?.name;
  const destinations = (skip?: string) => (
    <select className={field} name="sector" required defaultValue="" aria-label="Setor de destino">
      <option value="" disabled>Setor de destino</option>
      {board?.sectors.filter(s => s.id !== skip).map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
    </select>
  );
  const tickets = board?.tickets.filter(t => !filter || t.sector === filter) ?? [];
  const ticket = view?.ticket;
  return (
    <section className="h-full overflow-y-auto bg-slate-50 p-4 text-slate-900 md:p-8" aria-busy={busy}>
      <header className="mb-5 flex items-center justify-between gap-3">
        <h1 className="text-xl font-semibold">Filas de atendimento</h1>
        <button className={field} disabled={busy} onClick={() => refresh()}>Atualizar</button>
      </header>
      {error && <p role="alert" className="text-red-800">{error}</p>}
      {busy && <p role="status">Atualizando…</p>}
      {board && <fieldset disabled={busy} className="min-w-0 space-y-4">
        {board.manage && <details className="rounded-xl border bg-white p-4">
          <summary className="cursor-pointer font-medium">Triagem ({board.triage.length}) e criação de setores</summary>
          <form className="my-4 flex flex-wrap items-end gap-3" onSubmit={e => {
            e.preventDefault();
            const data = new FormData(e.currentTarget);
            const form = e.currentTarget;
            void refresh(async () => {
              await request("sectors", { name: data.get("name"), agents: data.getAll("agent") });
              form.reset();
            });
          }}>
            <input className={field} name="name" aria-label="Novo setor" placeholder="Nome do setor" required maxLength={80} />
            <label className="grid gap-1 text-sm">Atendentes
              <select className={field} multiple required name="agent">
                {team.map(u => <option key={u.id} value={u.id}>{u.name || u.full_name}</option>)}
              </select>
            </label>
            <button className={button}>Criar setor</button>
          </form>
          {board.triage.map(c => <form key={c.id} className="flex flex-wrap items-center gap-2 border-t py-3"
            onSubmit={e => { e.preventDefault(); move(c, "open", new FormData(e.currentTarget)); }}>
            <strong className="mr-auto">{c.name}</strong>{destinations()}
            <button className={button}>Abrir atendimento humano</button>
          </form>)}
        </details>}
        <div className="grid gap-4 lg:grid-cols-2">
          <div className="min-w-0 space-y-2">
            <select className={field} aria-label="Filtrar por setor" value={filter}
              onChange={e => { setFilter(e.target.value); setView(undefined); }}>
              <option value="">Todos os setores</option>
              {board.sectors.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
            </select>
            {!tickets.length && <p>Não há atendimentos visíveis nesta fila.</p>}
            {tickets.map(t => <button key={t.protocol} onClick={() => refresh(undefined, t)}
              aria-pressed={t.protocol === ticket?.protocol}
              className="block w-full rounded-xl border bg-white p-4 text-left aria-pressed:border-teal-700">
              <strong>{t.name}</strong> · {name(t.sector)}
              <p className="text-sm text-teal-800">{!t.owner ? "Aguardando" : t.owner === board.agent ? "Com você" : "Em atendimento"}</p>
              <p className="break-all font-mono text-xs text-slate-600">{t.protocol}</p>
            </button>)}
          </div>
          {ticket && view && <article className="min-w-0 space-y-4 rounded-xl border bg-white p-4">
            <h2 className="font-semibold">{ticket.name}</h2>
            <p className="break-all text-sm">Protocolo {ticket.protocol}</p>
            {view.messages.map(m => <p key={m.id} className="whitespace-pre-wrap break-words">{m.content || m.caption || "Anexo"}</p>)}
            <h3 className="border-t pt-3 font-medium">Histórico do atendimento</h3>
            <ol className="space-y-2 text-sm">{view.history.map(h => <li key={h.revision}>
              {new Date(h.at).toLocaleString("pt-BR")} · {labels[h.kind]} · {name(h.sector)}
              {h.reason && <p className="break-words text-slate-600">{h.reason}</p>}
            </li>)}</ol>
            {!ticket.owner && <button className={button} onClick={() => move(ticket, "claim")}>Assumir atendimento</button>}
            {ticket.owner === board.agent && <>
              <form className="grid gap-2" onSubmit={e => {
                e.preventDefault(); move(ticket, "transfer", new FormData(e.currentTarget));
              }}>
                {destinations(ticket.sector)}
                <textarea aria-label="Motivo" className={field} name="reason" placeholder="Motivo da transferência" required maxLength={400} />
                <button className={button}>Transferir</button>
              </form>
              <button className={field} onClick={() => move(ticket, "close")}>Encerrar protocolo e manter atendimento humano</button>
            </>}
          </article>}
        </div>
      </fieldset>}
    </section>
  );
}
