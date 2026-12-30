"use client";

import { useState } from "react";
import { apiFetch } from "@/lib/api";

type Guide = { for_contact: boolean; question: string; excerpt: string; version: number; title: string; expired: boolean; published_at?: string; retired_at?: string };
type Library = {
  chunks: { id: string; index: number; title: string; content: string }[];
  guides: Guide[];
  audit: { protocol: string; consulted_at: string; decision: string; version?: number }[];
};
type Decision = {
  answer?: string;
  decision: string;
  citation?: { title: string; chunk: number; version: number; expires_at: string };
};
const field = "rounded-lg border bg-white p-2 min-w-0";
const action = "rounded-lg bg-teal-800 px-3 py-2 text-white disabled:opacity-50";
const messages: Record<string, string> = {
  authentication_required: "Confirme a identidade pelo canal institucional antes de tratar dados pessoais.",
  human_review: "É preciso revisar a solicitação.",
  no_evidence: "Não há orientação vigente para essa pergunta.",
  stale: "A fonte mudou. Peça uma revisão.",
  quoted: "Trecho localizado",
};

async function call<T>(url: string, data?: object): Promise<T> {
  const response = await apiFetch("/api/inbox/guidance" + url,
    data ? { method: "POST", body: JSON.stringify(data) } : { cache: "no-store" });
  if (!response.ok) throw Error();
  return response.json();
}

export function Curation() {
  const [data, setData] = useState<Library>();
  const [source, setSource] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const chapter = data?.chunks.find(x => x.id === source);
  async function update(path = "", body?: object) {
    setBusy(true);
    setError(false);
    try {
      if (path) await call(path, body);
      setData(await call<Library>(""));
    } catch {
      setError(true);
      setData(undefined);
    } finally {
      setBusy(false);
    }
  }
  return <details className="rounded-lg border bg-white p-4 text-sm" onToggle={e => {
    if (e.currentTarget.open) void update();
  }}>
    <summary className="cursor-pointer font-medium">Curadoria institucional</summary>
    <p className="my-2">Revise apenas informações públicas. Use trechos da <a href="/dashboard/knowledge" className="underline">base de conhecimento</a> com pelo menos dois termos da pergunta.</p>
    <button type="button" className={field} disabled={busy} onClick={() => update()}>Atualizar fontes</button>
    {error && <p role="alert">Não foi possível confirmar. Verifique a fonte, o trecho literal e as permissões.</p>}
    {data && <fieldset disabled={busy} className="min-w-0">
      <form className="my-3 grid gap-2" onSubmit={e => {
        e.preventDefault();
        const body = Object.fromEntries(new FormData(e.currentTarget));
        void update("/draft", { ...body, days: Number(body.days) });
      }}>
        <select className={field} name="chunk" aria-label="Trecho de origem" required value={source} onChange={e => setSource(e.target.value)}>
          <option value="">Selecione um dos últimos 100 trechos</option>
          {data.chunks.map(x => <option key={x.id} value={x.id}>{x.title} · {x.index + 1}</option>)}
        </select>
        {chapter && <p className="max-h-40 overflow-auto whitespace-pre-wrap break-words bg-slate-50 p-2">{chapter.content}</p>}
        <input className={field} aria-label="Pergunta pública" name="question" placeholder="Qual o horário de atendimento presencial?" required maxLength={300} />
        <textarea key={source} className={field} name="excerpt" aria-label="Citação literal" placeholder="Cole aqui o trecho exato da fonte" required maxLength={900} />
        <label>Validade em dias <input className={field} name="days" type="number" min="1" max="365" required defaultValue={30} /></label>
        <button className={action}>Salvar versão para revisão</button>
      </form>
      {data.guides.map(g => <article key={g.question + "/" + g.version} className="space-y-2 break-words border-t py-3">
        <strong>{g.question} · v{g.version}</strong>
        <p>{g.excerpt}</p>
        <p>{g.title} · {g.retired_at ? "Retirada" : g.expired ? "Expirada" : g.published_at ? (g.for_contact ? "Publicada também para resposta ao contato" : "Publicada para uso interno") : "Em revisão"}</p>
        {!g.retired_at && <>
          {!g.expired && !g.published_at && <form className="space-y-2" onSubmit={event => {
            event.preventDefault();
            const form = new FormData(event.currentTarget);
            void update("/review", { action: "publish", question: g.question, version: g.version,
              for_contact: form.has("contact") });
          }}>
            <label className="block"><input type="checkbox" name="contact" /> Autorizo que o contato receba automaticamente este trecho e o título da fonte nos setores habilitados.</label>
            <button className={action}>Aprovar e publicar</button>
          </form>}
          <button type="button" className={field} onClick={() =>
            update("/review", { action: "retire", question: g.question, version: g.version })}>Retirar versão</button>
        </>}
      </article>)}
      <h3 className="font-semibold">Consultas recentes nos seus setores</h3>
      {data.audit.map((a,i) => <p key={i} className="break-words">{new Date(a.consulted_at).toLocaleString("pt-BR")} · {a.protocol} · {messages[a.decision]} {a.version && "v" + a.version}</p>)}
    </fieldset>}
  </details>;
}

export function Guidance({ protocol, revision }: { protocol: string; revision: number }) {
  const [topics, setTopics] = useState<string[]>([]);
  const [result, setResult] = useState<Decision>();
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const cite = result?.citation;
  return <details className="rounded-lg bg-teal-50 p-3 text-sm" onToggle={e => {
    if (e.currentTarget.open) void call<string[]>("/topics").then(setTopics).catch(() => setTopics([]));
  }}>
    <summary className="cursor-pointer font-medium">Consultar orientação institucional</summary>
    <form className="my-2 grid gap-2" onSubmit={async e => {
      e.preventDefault();
      const question = new FormData(e.currentTarget).get("question");
      setBusy(true);
      setFailed(false);
      setResult(undefined);
      try {
        setResult(await call<Decision>("/ask", { protocol, revision, operation: crypto.randomUUID(), question }));
      } catch {
        setFailed(true);
      } finally {
        setBusy(false);
      }
    }}>
      <input name="question" className={field} aria-label="Consultar pergunta" placeholder="Escolha ou digite uma pergunta pública" required minLength={4} maxLength={300}
        list={"topics-" + protocol} disabled={busy} onChange={() => setResult(undefined)} />
      <datalist id={"topics-" + protocol}>{topics.map(q => <option value={q} key={q} />)}</datalist>
      <button className={action} disabled={busy}>Consultar fontes</button>
    </form>
    {failed && <p role="alert">Atualize o atendimento antes de consultar novamente.</p>}
    {cite && <blockquote className="break-words" role="status">{result?.answer}
      <footer className="mt-2 font-medium">{cite.title} · trecho {cite.chunk} · v{cite.version} · validade até {new Date(cite.expires_at).toLocaleString("pt-BR")}</footer>
      <p>Confira antes de responder. Esta consulta não envia mensagens.</p>
    </blockquote>}
    {result && !cite && <p role="status">{messages[result.decision]} Continue com atendimento humano ou transfira ao setor responsável.</p>}
  </details>;
}
