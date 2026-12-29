"use client";

import { useState } from "react";
import { apiFetch } from "@/lib/api";

export type Menu = { revision: number; enabled: boolean; options: string[]; fallback: string | null };
type Example = { prompt: string | null; destination: string | null; reason: string };
const field = "min-w-0 rounded-lg border bg-white p-2 text-sm";
const button = "rounded-lg bg-teal-800 px-3 py-2 text-sm font-medium text-white";

export function SectorMenu({ menu, sectors, onRefresh }: {
  menu: Menu; sectors: Array<{id: string; name: string}>; onRefresh: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [example, setExample] = useState<Example>();
  async function submit(form: FormData, simulate = false) {
    setBusy(true);
    setExample(undefined);
    setError("");
    const data = simulate ? { message: form.get("message") } : {
      enabled: form.has("enabled"), options: form.getAll("option"), fallback: form.get("fallback"),
    };
    try {
      const res = await apiFetch("/api/inbox/sector-menu" + (simulate ? "/simulate" : ""), {
        method: simulate ? "POST" : "PUT", body: JSON.stringify({ ...data, revision: menu.revision }),
      });
      if (!res.ok) {
        setError(res.status === 422 ? "Escolha seis setores diferentes com equipe e uma triagem entre eles."
          : "Confira a versão atual e suas permissões antes de repetir.");
      } else if (simulate) setExample(await res.json());
      else onRefresh();
    } catch {
      setError("Sem confirmação. Atualize para consultar a configuração.");
    } finally {
      setBusy(false);
    }
  }
  const options = sectors.map(s => <option value={s.id} key={s.id}>{s.name}</option>);
  return <details className="rounded-xl border bg-white p-4">
    <summary className="cursor-pointer font-medium">Menu de setores · {menu.enabled ? "Ativo" : "Inativo"} · versão {menu.revision}</summary>
    <p className="my-2 text-sm">Cadastre seis setores com atendentes na triagem. Ao salvar, os códigos mudam.
      Códigos inválidos seguem para triagem humana. A escolha mantém o protocolo e respeita o responsável.</p>
    <fieldset disabled={busy}>
      <form className="grid gap-3 sm:grid-cols-2" onSubmit={e => { e.preventDefault(); void submit(new FormData(e.currentTarget)); }}>
        {Array.from({length: 6}, (_, i) => <label key={i} className="grid gap-1 text-sm">Destino {i + 1}
          <select className={field} required name="option" defaultValue={menu.options[i] ?? ""}>
            <option value="">Escolha o setor</option>{options}
          </select>
        </label>)}
        <label className="grid gap-1 text-sm">Triagem humana
          <select className={field} required name="fallback" defaultValue={menu.fallback ?? ""}>
            <option value="">Escolha o setor</option>{options}
          </select>
        </label>
        <label className="flex items-center gap-2"><input name="enabled" type="checkbox" defaultChecked={menu.enabled} />
          Ativar roteamento por código</label>
        <button className={button}>Salvar menu</button>
      </form>
      {menu.enabled && <form className="mt-4 space-y-2 border-t pt-3" onSubmit={e => {
        e.preventDefault(); void submit(new FormData(e.currentTarget), true);
      }}>
        <p>Simular a versão salva sem enviar mensagens ou abrir protocolo</p>
        <label className="grid gap-1 text-sm">Resposta do contato
          <input className={field} required name="message" maxLength={120} defaultValue={"SETOR " + menu.revision + ".1"} />
        </label>
        <button className={button}>Simular escolha</button>
        {example && <div className="space-y-2 rounded-lg bg-teal-50 p-3">
          <p className="whitespace-pre-wrap">{example.prompt ?? "Menu indisponível. Confira as equipes."}</p>
          <p className="font-semibold" role="status">{example.reason} · {example.destination ?? "Atendimento normal"}</p>
        </div>}
      </form>}
    </fieldset>
    {error && <p role="alert" className="text-red-800">{error}</p>}
  </details>;
}
