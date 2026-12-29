"use client";

const purposes = { service: "Atendimento", resume: "Retomada", survey: "Pesquisa", all: "Todas as finalidades" };
export type Policy = {
  allowed: boolean;
  window: "unverified" | "open" | "expired";
  expires_at?: number;
  permissions: Partial<Record<keyof typeof purposes, boolean>>;
  events: { receipt: number; purpose: keyof typeof purposes; granted: boolean; event_time: number | null }[];
  template: { name: string; language: { code: string } } | null;
};
const date = (stamp: number) => new Date(stamp * 1000).toLocaleString("pt-BR", { timeZone: "America/Sao_Paulo" });

export function ContactPolicy({ policy }: { policy: Policy }) {
  return <aside className="space-y-2 rounded-lg bg-slate-50 p-3 text-sm">
    <strong>{policy.allowed ? "Texto autorizado" : "Texto bloqueado"}</strong>
    <p>{policy.window === "expired" ? "Janela encerrada" :
      policy.window === "open" ? "Janela aberta" : "Sem janela comprovada"}
      {policy.expires_at && " · Limite em " + date(policy.expires_at) + " (Brasília)"}</p>
    {policy.template && <p>Prévia de retomada sem envio · {policy.template.name} ({policy.template.language.code})</p>}
    <details>
      <summary className="cursor-pointer">Consentimentos e últimas alterações</summary>
      {(["service", "resume", "survey"] as const).map(key =>
        <p key={key}>{purposes[key]} · {policy.permissions[key] ? "Autorizado" : "Sem autorização"}</p>)}
      <p className="my-2">Somente o contato pode autorizar por mensagem. SAIR revoga todas as finalidades.</p>
      <ol>{policy.events.map(event => <li key={event.receipt}>
        {event.event_time ? date(event.event_time) : "Sem data válida"} · {purposes[event.purpose]} · {event.granted ? "Autorizado" : "Revogado"}
      </li>)}</ol>
    </details>
  </aside>;
}
