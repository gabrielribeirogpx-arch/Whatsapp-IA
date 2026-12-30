"use client";

import styles from "./InboxAccess.module.css";
import { useId, useEffect, useRef, useState } from "react";
import { SectorCalendar, type Hours } from "./SectorCalendar";
import { ContactPolicy, type Policy } from "./ContactPolicy";
import { Curation, Guidance } from "./Guidance";
import { SurveyReport } from "./SurveyReport";
import { ContractUsage } from "./ContractUsage";
import { SiaDemo } from "./SiaDemo";
import { PersonTimeline } from "./PersonTimeline";
import { SectorMenu, type Menu } from "./SectorMenu";
import { SectorNotice } from "./SectorNotice";
import { SectorReply } from "./SectorReply";
import { apiFetch, getMessagesByConversation, listWorkspaceUsers } from "@/lib/api";
import type { Message, WorkspaceUser } from "@/lib/types";

type Item = { id: string; name: string; line?: string | null };
type Ticket = Item & {
  guidance?: string; position: number | null; outside?: boolean; estimate?: string | null; preview?: string;
  sector: string; protocol: string; revision: number; owner: string | null };
type Board = { page: number; more: boolean; person_history: boolean; sia_enabled: boolean; meter_enabled: boolean; menu_enabled: boolean; menu: Menu | null; notices_enabled: boolean; calendars: Record<string, Hours>; teams: Record<string, string[]>; agent: string; manage: boolean; sectors: Item[]; triage: Item[]; tickets: Ticket[] };
const guidanceState: Record<string, string> = {
  authentication_required: "Confirme a identidade antes de tratar dados pessoais.",
  no_evidence: "Sem fonte aprovada. Atenda pessoalmente.",
  internal_only: "Orientação interna. O contato precisa de atendimento.",
  no_consent: "Sem autorização para resposta automática.",
  quoted: "Trecho reservado. Envio ainda não confirmado.",
  blocked: "Resposta suspensa. Verifique o histórico.",
  reconciling: "Envio em conciliação. Não repita a resposta.",
  accepted: "Resposta aceita pelo provedor. Entrega pendente.",
  sent: "Resposta enviada. Entrega pendente.",
  delivered: "Resposta institucional entregue.",
  read: "Resposta institucional lida.",
  failed: "Falha na entrega. Confira o histórico.",
};
const labels = { menu: "Escolha pelo menu", open: "Entrada", claim: "Atendimento assumido", transfer: "Transferência", close: "Encerramento" };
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
  const [view, setView] = useState<{ ticket: Ticket; policy: Policy; history: Movement[]; messages: Message[] }>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [filter, setFilter] = useState("");
  const [notice, setNotice] = useState("");
  const [closed, setClosed] = useState<Ticket>();
  const [editing, setEditing] = useState("");
  const generation = useRef(0);

  const panel = useRef<HTMLElement>(null);
  const detailsHeading = useRef<HTMLHeadingElement>(null);
  const alert = useRef<HTMLParagraphElement>(null);
  const listButton = useRef<HTMLButtonElement | null>(null);
  const focusDetails = useRef(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const title = useId();
  const prompt = useId();
  useEffect(() => {
    if (busy) return;
    if (error) alert.current?.focus();
    else if (focusDetails.current) (detailsHeading.current ?? listButton.current)?.focus();
    focusDetails.current = false;
  }, [busy, error, view]);
  const polling = useRef(false);

  async function refresh(mutation?: () => Promise<unknown>, selected?: Ticket, background = false, page = board?.page ?? 1, sector = filter) {
    const id = ++generation.current;
    if (!background) {
      focusDetails.current = !!selected;
      setBusy(true);
      setNotice("");
      setView(undefined);
    }
    setError("");
    try {
      if (mutation) await mutation();
      const next = await request<Board>("sectors?page=" + page + (sector ? "&sector=" + encodeURIComponent(sector) : ""));
      const ticket = next.tickets.find(t => t.protocol === selected?.protocol);
      const users = next.manage ? (background ? team : await listWorkspaceUsers()) : [];
      const details = ticket && {
        ticket,
        messages: await getMessagesByConversation(ticket.id),
        policy: await request<Policy>("tickets/" + ticket.protocol + "/policy"),
        history: await request<Movement[]>("tickets/" + ticket.protocol + "/history"),
      };
      if (id !== generation.current) return;
      setBoard(next);
      setTeam(users.filter(u => u.status === "active" && ["owner", "admin", "member"].includes(u.role)));
      setView(details);
    } catch (e) {
      if (id !== generation.current) return;
      setView(undefined);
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

  useEffect(() => {
    if (!board || busy) return;
    const poll = () => {
      if (polling.current || document.hidden || !panel.current?.getClientRects().length) return;
      polling.current = true;
      void refresh(undefined, view?.ticket, true).finally(() => { polling.current = false; });
    };
    const timer = window.setInterval(poll, 5000);
    window.addEventListener("focus", poll);
    document.addEventListener("visibilitychange", poll);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("focus", poll);
      document.removeEventListener("visibilitychange", poll);
    };
  }, [board, busy, view]);

  function move(item: Item, kind: Movement["kind"], fields?: FormData) {
    const ticket = "protocol" in item ? item as Ticket : undefined;
    const body = { kind, operation_id: crypto.randomUUID(), revision: ticket?.revision ?? 0,
      protocol: ticket?.protocol, sector_id: fields?.get("sector"), reason: fields?.get("reason") };
    void refresh(async () => {
      const receipt = await request<{ revision: number }>("conversations/" + item.id + "/actions", body);
      if (kind !== "close" || !ticket) return;
      try {
        const result = await request<{ preview: string | null }>("tickets/" + ticket.protocol + "/survey");
        if (result.preview) setClosed({ ...ticket, revision: receipt.revision });
        setNotice(result.preview ? "Protocolo encerrado. Confira o estado do convite · " + result.preview
          : "Protocolo encerrado. Pesquisa indisponível.");
      } catch {
        setNotice("Protocolo encerrado. Não foi possível consultar a pesquisa.");
      }
    }, kind === "claim" ? ticket : undefined);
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
    <section ref={panel} data-inbox-a11y aria-labelledby={title} className={styles.panel + " h-full overflow-y-auto bg-slate-50 p-4 text-slate-900 md:p-8"}>
      <header className="mb-5 flex flex-wrap items-center justify-between gap-3">
        <h1 id={title} className="text-xl font-semibold">Filas de atendimento</h1>
        <button className={field} disabled={busy} onClick={() => refresh()}>Atualizar</button>
      </header>
      {closed && board?.notices_enabled && <div className="rounded-lg border bg-white p-3">
        <p>Pesquisa de {closed.name} · {closed.protocol}</p>
        <SectorNotice key={closed.protocol} ticket={closed} kind="survey" />
        <button className={field} onClick={() => setClosed(undefined)}>Dispensar</button>
      </div>}
      {notice && <p role="status">{notice}</p>}
      {error && <p role="alert" ref={alert} tabIndex={-1} className="text-red-800">{error}</p>}
      <p role="status" aria-atomic="true">{busy ? "Atualizando…" : ""}</p>
      {board && <fieldset aria-busy={busy} disabled={busy} className="min-w-0 space-y-4">
        <legend className="sr-only">Atendimentos por setor</legend>
        {board.meter_enabled && <ContractUsage />}
        {board.sia_enabled && <SiaDemo key={board.agent} />}
        {board.manage && <Curation />}
        {board.manage && board.menu && <SectorMenu key={board.menu.revision} menu={board.menu}
          sectors={board.sectors} onRefresh={() => refresh()} />}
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
          <label className="grid gap-1 text-sm">Gerenciar vínculos e expediente
            <select className={field} value={editing} onChange={e => setEditing(e.target.value)}>
              <option value="">Selecione o setor</option>
              {board.sectors.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
            </select>
          </label>
          {board.teams[editing] && <form key={editing + board.teams[editing].slice().sort().join()}
            className="my-3 grid gap-2" onSubmit={e => {
              e.preventDefault();
              const agents = new FormData(e.currentTarget).getAll("members");
              const expected = board.teams[editing];
              if (expected.some(id => !agents.includes(id)) &&
                !window.confirm("Os atendimentos dos agentes removidos voltarão à fila humana. Confirmar?")) return;
              void refresh(async () => {
                const result = await apiFetch("/api/inbox/sectors/" + editing + "/members", {
                  method: "PUT", body: JSON.stringify({ expected, agents }),
                });
                if (!result.ok) throw new Error(String(result.status));
                setEditing("");
              });
            }}>
            <select className={field} multiple required name="members" aria-label="Agentes vinculados"
              defaultValue={board.teams[editing]}>
              {team.map(u => <option key={u.id} value={u.id}>{u.name || u.full_name}</option>)}
            </select>
            <button className={button}>Salvar vínculos</button>
          </form>}
          {board.teams[editing]?.includes(board.agent) && <SurveyReport key={editing} sector={editing} />}
          {editing && <SectorCalendar key={editing + "/" + (board.calendars[editing]?.revision ?? 0)}
            value={board.calendars[editing]} save={hours => {
              void refresh(async () => {
                const result = await apiFetch("/api/inbox/sectors/" + editing + "/calendar", {
                  method: "PUT", body: JSON.stringify(hours),
                });
                if (!result.ok) throw new Error(String(result.status));
                setNotice("Expediente salvo. A automação depende da autorização do setor e do contato.");
              });
            }} />}
          {board.triage.map(c => <form key={c.id} className="flex flex-wrap items-center gap-2 border-t py-3"
            onSubmit={e => { e.preventDefault(); move(c, "open", new FormData(e.currentTarget)); }}>
            <strong className="mr-auto">{c.name}{c.line && " · Linha " + c.line}</strong>{destinations()}
            <button className={button}>Abrir atendimento humano</button>
          </form>)}
        </details>}
        <div className="grid gap-4 lg:grid-cols-2">
          <div className="min-w-0 space-y-2">
            <select className={field} aria-label="Filtrar por setor" value={filter}
              onChange={e => { setFilter(e.target.value); void refresh(undefined, undefined, false, 1, e.target.value); }}>
              <option value="">Todos os setores</option>
              {board.sectors.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
            </select>
            <nav className="flex flex-wrap gap-2 items-center" aria-label="Páginas de atendimentos">
              <button className={field} disabled={busy || board.page <= 1}
                onClick={() => refresh(undefined, undefined, false, board.page-1)}>Página anterior</button>
              <span role="status">Página {board.page}</span>
              <button className={field} disabled={busy || !board.more}
                onClick={() => refresh(undefined, undefined, false, board.page+1)}>Próxima página</button>
            </nav>
            {!tickets.length && <p>Não há atendimentos visíveis nesta fila.</p>}
            {tickets.map(t => <button key={t.protocol} onClick={e => { listButton.current = e.currentTarget; void refresh(undefined, t); }}
              aria-pressed={t.protocol === ticket?.protocol}
              className="block w-full rounded-xl border bg-white p-4 text-left aria-pressed:border-teal-700">
              <strong>{t.name}</strong>{t.line && " · Linha " + t.line} · {name(t.sector)}
              <p className="text-sm text-teal-800">{!t.owner ? "Aguardando" : t.owner === board.agent ? "Com você" : "Em atendimento"}</p>
              {t.guidance && <p className="text-sm font-medium">{guidanceState[t.guidance] ?? "Revisão humana necessária."}</p>}
              {t.position && <p className="text-sm">Posição {t.position}
                {t.estimate && " · Início estimado em " + new Date(t.estimate).toLocaleString("pt-BR", {
                  timeZone: "America/Sao_Paulo", dateStyle: "short", timeStyle: "short",
                }) + " (Brasília)"}</p>}
              <p className="break-all font-mono text-xs text-slate-600">{t.protocol}</p>
            </button>)}
          </div>
          {ticket && view && <article key={ticket.protocol + "/" + ticket.revision} className="min-w-0 space-y-4 rounded-xl border bg-white p-4">
            <h2 ref={detailsHeading} tabIndex={-1} className="font-semibold">{ticket.name}{ticket.line && " · Linha " + ticket.line}</h2>
            <button className={field} onClick={() => listButton.current?.focus()}>Voltar à fila</button>
            <p className="break-all text-sm">Protocolo {ticket.protocol}</p>
            <ContactPolicy policy={view.policy} />
            {board.person_history && ticket.line && <PersonTimeline protocol={ticket.protocol} line={ticket.line} />}
            {board.notices_enabled && board.menu_enabled && !ticket.owner && view.policy.allowed &&
              <SectorNotice key={ticket.protocol + "/menu"} kind="menu" ticket={ticket} />}
            {board.notices_enabled && !ticket.owner && ticket.preview && view.policy.allowed &&
              <SectorNotice key={ticket.protocol + "/away"} kind="away" ticket={ticket} />}
            {board.notices_enabled && ticket.owner === board.agent && view.policy.template &&
              <SectorNotice key={ticket.protocol + "/resume"} kind="resume" ticket={ticket} />}
            {ticket.outside && <aside className="rounded-lg bg-amber-50 p-3 text-sm">
              <strong>Fora do expediente</strong>
              {ticket.preview && view.policy.allowed && <p>Texto previsto · {ticket.preview}</p>}
            </aside>}
            {view.messages.map(m => <p key={m.id} className="whitespace-pre-wrap break-words">{m.content || m.caption || "Anexo"}</p>)}
            <h3 className="border-t pt-3 font-medium">Histórico do atendimento</h3>
            <ol className="space-y-2 text-sm">{view.history.map(h => <li key={h.revision}>
              {new Date(h.at).toLocaleString("pt-BR")} · {labels[h.kind]} · {name(h.sector)}
              {h.reason && <p className="break-words text-slate-600">{h.reason}</p>}
            </li>)}</ol>
            {!ticket.owner && <button className={button} onClick={() => move(ticket, "claim")}>Assumir atendimento</button>}
            {ticket.owner === board.agent && <>
              <Guidance protocol={ticket.protocol} revision={ticket.revision} />
              <SectorReply allowed={view.policy.allowed} ticket={ticket} agent={board.agent} />
              <form className="grid gap-2" onSubmit={e => {
                e.preventDefault(); move(ticket, "transfer", new FormData(e.currentTarget));
              }}>
                {destinations(ticket.sector)}
                <textarea aria-label="Motivo da transferência" className={field} name="reason" placeholder="Motivo da transferência" required maxLength={400} />
                <button className={button}>Transferir</button>
              </form>
              <button ref={closeButton} className={field} aria-haspopup="dialog"
                onClick={() => dialog.current?.showModal()}>Encerrar protocolo e manter atendimento humano</button>
              <dialog ref={dialog} aria-labelledby={prompt} onClose={() => closeButton.current?.focus()}
                className="rounded-xl bg-white p-6 shadow-xl">
                <h3 id={prompt} className="font-semibold">Encerrar este protocolo?</h3>
                <p className="my-4 break-words">{ticket.name} · {ticket.protocol}. O atendimento continua humano.</p>
                <div className="flex flex-wrap gap-3">
                  <button type="button" className={field} onClick={() => dialog.current?.close()}>Cancelar</button>
                  <button type="button" className={button} onClick={() => {
                    dialog.current?.close();
                    move(ticket, "close");
                  }}>Confirmar encerramento</button>
                </div>
              </dialog>
            </>}
          </article>}
        </div>
      </fieldset>}
    </section>
  );
}
