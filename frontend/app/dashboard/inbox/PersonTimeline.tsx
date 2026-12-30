"use client";
import { useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";

type Timeline = {
  source: string; limited: boolean;
  events: { id: string; line: string; at: string; content: string; sender: string }[];
  choices: { option: string; line: string; warning: boolean }[];
};

export function PersonTimeline({ protocol, line }: { protocol: string; line: string }) {
  const [opened, setOpened] = useState(false);
  const [value, setValue] = useState<Timeline>();
  const [selected, setSelected] = useState("");
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!opened) return;
    let active = true;
    let sequence = 0;
    async function update() {
      const n = ++sequence;
      try {
        const res = await apiFetch("/api/inbox/tickets/" + protocol + "/person", { cache: "no-store" });
        if (!res.ok) throw Error();
        const data: Timeline = await res.json();
        if (data.source !== line) throw Error();
        if (active && n === sequence) { setValue(data); setFailed(false); }
      } catch {
        if (active && n === sequence) { setValue(undefined); setFailed(true); }
      }
    }
    void update();
    const timer = window.setInterval(update, 5000);
    window.addEventListener("focus", update);
    return () => { active = false; clearInterval(timer); window.removeEventListener("focus", update); };
  }, [opened, protocol, line]);
  const route = value?.choices.find(c => c.line === selected);
  return <aside className="space-y-2 rounded-lg border bg-slate-50 p-3 text-sm">
    <label><input type="checkbox" checked={opened} onChange={e => {
      setOpened(e.target.checked); setValue(undefined); setSelected(""); setFailed(false);
    }} /> Ver histórico do contato nas linhas autorizadas</label>
    {opened && <>
      <p>Somente leitura · respostas continuam na linha {line}</p>
      {!value ? <p role="status">{failed ? "Visão indisponível" : "Consultando…"}</p> : <>
        {value.limited && <p>Exibindo os 200 eventos mais recentes.</p>}
        <ol className="max-h-64 space-y-2 overflow-auto" aria-label="Histórico entre linhas">
          {value.events.map(e => <li key={e.id} className="border-b py-1">
            <strong>Linha {e.line}</strong> · {new Date(e.at).toLocaleString("pt-BR")} · {e.sender === "customer" ? "Contato" : "Atendimento"}
            <p className="break-words whitespace-pre-wrap">{e.content || "Anexo"}</p>
          </li>)}
        </ol>
        {!!value.choices.length && <select aria-label="Simular redirecionamento" value={selected}
          className="max-w-full rounded border p-2" onChange={e => setSelected(e.target.value)}>
          <option value="">Simular redirecionamento</option>
          {value.choices.map(c => <option key={c.line} value={c.line}>Opção {c.option} · Linha {c.line}</option>)}
        </select>}
        {route && <p role="status">Simulação · destino {route.line}. {route.warning && "Qualidade baixa simulada. "}
          O contato precisa iniciar a conversa na linha de destino. Nenhuma permissão é transferida.</p>}
      </>}
    </>}
  </aside>;
}
