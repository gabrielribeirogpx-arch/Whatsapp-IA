"use client";

import { useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";

type Status = { enrolled: boolean; required: boolean; manage: boolean };
const field = "mt-1 w-full rounded-lg border p-3";
const action = "rounded-lg bg-teal-800 px-4 py-3 font-semibold text-white disabled:opacity-50";

export default function SecondFactor() {
  const [status, setStatus] = useState<Status>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [secret, setSecret] = useState("");
  const [codes, setCodes] = useState<string[]>([]);
  const [password, setPassword] = useState("");
  const [factor, setFactor] = useState("");
  useEffect(() => {
    if (!localStorage.getItem("token")) {
      window.location.replace("/login");
      return;
    }
    apiFetch("/api/mfa", { cache: "no-store" }).then(r => {
      if (!r.ok) throw Error();
      return r.json();
    }).then(setStatus).catch(() => setError("Não foi possível consultar a conta."));
  }, []);

  async function submit(path: string) {
    if (!status || busy) return;
    setBusy(true);
    setError("");
    try {
      const response = await apiFetch("/api/mfa/" + path, {
        method: "POST", cache: "no-store",
        body: JSON.stringify({ password, factor, required: path === "policy" ? !status.required : undefined }),
      });
      if (!response.ok) {
        const detail = await response.json();
        setError(typeof detail.detail === "string" ? detail.detail : "Não foi possível confirmar esta operação.");
        return;
      }
      const result = await response.json();
      if (path === "start") {
        setSecret(result.secret);
      } else if (path === "confirm") {
        const tenant = JSON.parse(localStorage.getItem("tenant") || "{}");
        localStorage.setItem("tenant", JSON.stringify({ ...tenant, token: result.token, needs_enrollment: false }));
        localStorage.setItem("token", result.token);
        setStatus({ ...status, enrolled: true });
        setSecret("");
        setCodes(result.recovery);
      } else if (path === "policy") {
        setStatus({ ...status, required: result.required });
      } else {
        for (const k of ["tenant", "token", "tenant_id"]) localStorage.removeItem(k);
        window.location.replace("/login");
      }
    } catch {
      setError("Falha ao confirmar. Confira o estado da conta antes de repetir.");
    } finally {
      setBusy(false);
      setPassword("");
      setFactor("");
    }
  }

  return <main className="min-h-screen bg-slate-50 px-4 py-10 text-slate-900">
    <section className="mx-auto grid max-w-xl gap-4 rounded-2xl border bg-white p-6 shadow-sm">
      <h1 className="text-2xl font-semibold">Autenticação em duas etapas</h1>
      {error && <p role="alert" className="text-red-800">{error}</p>}
      {status && <p>{status.enrolled ? "Ativa na sua conta." : "Confirme a inscrição para ativar."} A empresa {status.required ? "exige o segundo fator." : "permite adesão voluntária."}</p>}
      {codes.length > 0 ? <>
        <h2 className="font-semibold">Guarde os oito códigos de recuperação</h2>
        <p>Cada código substitui o segundo fator uma vez. Esta é a única exibição. Guarde-os em um cofre privado antes de continuar. As sessões anteriores foram encerradas.</p>
        <ul className="grid gap-1 break-all rounded-lg bg-slate-100 p-3 font-mono text-sm">{codes.map((code, i) => <li key={i}>{code}</li>)}</ul>
        <a href="/dashboard" className={action}>Guardei os códigos</a>
      </> : status && <>
        {secret ? <>
          <p>No aplicativo autenticador, adicione uma conta por chave manual. Use TOTP, SHA-1, seis dígitos e intervalo de 30 segundos. Confirme em até dez minutos com sua senha e o novo código.</p>
          <code className="break-all rounded-lg bg-slate-100 p-3">{secret}</code>
        </> : <p>{status.enrolled ? "Para trocar de aplicativo, informe a senha e um código atual ou de recuperação. A confirmação substituirá os códigos antigos." : "Use um aplicativo autenticador. Para começar, confirme sua senha."}</p>}
        <form className="grid gap-3" onSubmit={e => { e.preventDefault(); void submit(secret ? "confirm" : "start"); }}>
          <label>Senha atual<input type="password" className={field} autoComplete="current-password" value={password} required onChange={e => setPassword(e.target.value)} /></label>
          {(secret || status.enrolled) && <label>{secret ? "Novo código" : "Código atual ou de recuperação"}
            <input type="password" className={field} autoComplete="one-time-code" required value={factor} onChange={e => setFactor(e.target.value.trim())} /></label>}
          <button className={action} disabled={busy}>{secret ? "Confirmar inscrição" : status.enrolled ? "Trocar autenticador" : "Configurar aplicativo"}</button>
          {!secret && status.enrolled && <>
            {status.manage && <button type="button" className={field} disabled={busy} onClick={() => {
              if (window.confirm("Mudar a política para toda a empresa? A exigência só pode ser ativada após a inscrição de todos os usuários ativos.")) void submit("policy");
            }}>{status.required ? "Tornar adesão opcional" : "Exigir segundo fator na empresa"}</button>}
            {!status.required && <button type="button" className={field} disabled={busy} onClick={() => {
              if (window.confirm("Desativar e encerrar todas as suas sessões?")) void submit("disable");
            }}>Desativar na minha conta</button>}
          </>}
        </form>
        <a className="text-teal-800 underline" href="/dashboard/account?tab=security">Voltar à conta</a>
      </>}
    </section>
  </main>;
}
