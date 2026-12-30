"use client";

import { useId, useEffect, useRef, useState } from "react";
import { apiFetch } from "@/lib/api";

type Props = { allowed: boolean; agent: string; ticket: { id: string; protocol: string; revision: number } };
const labels: Record<string, string> = {
  pending: "Verificando resposta…",
  unconfirmed: "Sem confirmação. A consulta será repetida sem enviar novamente.",
  missing: "Registro ainda não localizado. Retome com a mesma intenção.",
  registered: "Resposta registrada. Retome a publicação na fila.",
  queued: "Na fila, aguardando confirmação.",
  reconciling: "Resultado incerto. Aguardando conciliação, sem novo envio.",
  superseded: "Responsável alterado. Resposta anterior bloqueada.",
  accepted: "Aceita pelo provedor. Entrega ainda não confirmada.",
  failed: "O provedor informou falha.",
  sent: "Enviada pelo provedor.",
  delivered: "Entrega confirmada.",
  read: "Leitura confirmada.",
  blocked: "Operação recusada. Atualize a fila.",
  unavailable: "Não foi possível preservar o identificador neste navegador.",
};
const terminal = new Set(["accepted", "sent", "delivered", "read", "failed", "superseded"]);

export function SectorReply({ agent, ticket, allowed }: Props) {
  const stateLabel = useId();
  const { protocol, revision, id } = ticket;
  const key = ["inbox", agent, protocol, revision].join("/");
  const [draft, setDraft] = useState("");
  const [intent, setIntent] = useState("");
  const [state, setState] = useState("pending");
  const [posting, setPosting] = useState(false);
  const active = useRef(false);
  const sequence = useRef(0);

  function apply(operation: string, status: string) {
    if (terminal.has(status)) {
      if (sessionStorage.getItem(key) === operation) sessionStorage.removeItem(key);
      setIntent("");
      setDraft("");
    }
    setState(status);
  }

  useEffect(() => {
    try {
      const saved = sessionStorage.getItem(key);
      setIntent(saved || "");
      setState(saved ? "unconfirmed" : "");
    } catch { setState("unavailable"); }
    return () => { sequence.current++; };
  }, [key]);

  useEffect(() => {
    if (!intent || posting || state === "blocked") return;
    let disposed = false;
    let timer: number;
    async function poll() {
      const version = sequence.current;
      try {
        const path = "/api/inbox/conversations/" + id + "/outbound/" + intent;
        const result = await apiFetch(path + "?protocol=" + protocol + "&revision=" + revision,
          { cache: "no-store", signal: AbortSignal.timeout(8000) });
        const data = result.ok ? await result.json() : null;
        if (disposed || version !== sequence.current) return;
        if (data?.id === intent) apply(intent, data.state);
        else if (result.status === 404) setState("missing");
        else setState(result.status < 500 ? "blocked" : "unconfirmed");
      } catch {
        if (!disposed && version === sequence.current) setState("unconfirmed");
      } finally {
        if (!disposed) timer = window.setTimeout(poll, 4000);
      }
    }
    void poll();
    return () => { disposed = true; window.clearTimeout(timer); };
  }, [intent, posting, id, protocol, revision, key, state === "blocked"]);

  async function send() {
    if (!allowed || active.current) return;
    active.current = true;
    const version = ++sequence.current;
    setPosting(true);
    try {
      const operation = intent || crypto.randomUUID();
      // Persist only the id before the first request. Never retry a write on a timer.
      try { sessionStorage.setItem(key, operation); }
      catch { setState("unavailable"); return; }
      setIntent(operation);
      setState("pending");
      const response = await apiFetch("/api/conversations/" + id + "/outbound/" + operation, {
        method: "PUT", signal: AbortSignal.timeout(12000),
        body: JSON.stringify({ protocol, revision, message: state === "registered" ? undefined : draft.trim() }),
      });
      const data = response.ok ? await response.json() : null;
      if (version !== sequence.current) return;
      if (data?.id === operation) apply(operation, data.state);
      else setState(response.status < 500 ? "blocked" : "unconfirmed");
    } catch {
      if (version === sequence.current) setState("unconfirmed");
    } finally {
      active.current = false;
      setPosting(false);
    }
  }
  const resume = state === "registered" || state === "missing";
  const locked = !allowed || posting || state === "unavailable" || state === "pending" || (!!intent && !resume);
  return (
    <form className="grid gap-2 border-y py-3" onSubmit={e => { e.preventDefault(); void send(); }}>
      <label className="grid gap-1 text-sm">Resposta ao contato
        <textarea aria-describedby={stateLabel} className="rounded-lg border border-slate-300 p-3" rows={3} maxLength={4096}
          disabled={locked || state === "registered"} value={draft} onChange={e => setDraft(e.target.value)} />
      </label>
      <p id={stateLabel} role={["failed", "blocked", "unavailable", "unconfirmed"].includes(state) ? "alert" : "status"} aria-atomic="true" className="text-sm text-slate-700">{labels[state]}</p>
      <button className="rounded-lg bg-teal-800 px-4 py-2 text-white disabled:opacity-50"
        disabled={locked || (state !== "registered" && !draft.trim())}>{resume ? "Retomar resposta" : "Enviar resposta"}</button>
    </form>
  );
}
