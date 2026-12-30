"use client";

import { useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";

const labels = { menu: "Enviar menu de setores", away: "Enviar aviso de ausência", survey: "Convidar para pesquisa", resume: "Enviar modelo de retomada" };
const states: Record<string, string> = {
  contract_blocked: "Cota indisponível. Consulte o gestor.", registered: "Registrado, aguardando fila", queued: "Na fila", accepted: "Aceito pelo provedor",
  sent: "Enviado", delivered: "Entregue", read: "Lido", failed: "Falhou", superseded: "Aviso bloqueado ou expirado",
  reconciling: "Em conciliação. Aguarde a confirmação.", unconfirmed: "Fila sem confirmação", absent: "Sem solicitação",
};
export function SectorNotice({ ticket, kind }: {
  ticket: { protocol: string; revision: number }; kind: keyof typeof labels;
}) {
  const [state, setState] = useState("");
  const [busy, setBusy] = useState(true);
  const path = "/api/inbox/tickets/" + ticket.protocol + "/notices/" + kind + "?revision=" + ticket.revision;
  async function check(send: boolean) {
    setBusy(true);
    try {
      const response = await apiFetch(path, { method: send ? "POST" : "GET", cache: "no-store" });
      if (!response.ok) throw Error();
      setState((await response.json()).state);
    } catch {
      setState("error");
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => { void check(false); }, [path]);
  return <div className="my-2 space-x-2 text-sm">
    <span role="status">{busy ? "Consultando…" : states[state] ?? "Confira as permissões e consulte novamente."}</span>
    {["absent", "registered", "unconfirmed", "contract_blocked"].includes(state) &&
      <button className="rounded-lg bg-teal-800 px-3 py-2 text-white" disabled={busy} onClick={() => check(true)}>
        {state === "absent" ? labels[kind] : "Retomar solicitação"}
      </button>}
    <button className="underline" disabled={busy} onClick={() => check(false)}>Consultar aviso</button>
  </div>;
}
