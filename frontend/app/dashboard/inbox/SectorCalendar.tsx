"use client";

import type { FormEvent } from "react";

export type Hours = {
  revision: number; weekdays: number[]; start: string; end: string;
  holidays: string[]; minutes: number; away: string;
};

const days = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"];
const initial: Hours = {
  revision: 0, weekdays: [0, 1, 2, 3, 4], start: "09:00", end: "17:00",
  holidays: [], minutes: 20, away: "Estamos fora do expediente.",
};
const input = "block w-full rounded-lg border px-3 py-2";

export function SectorCalendar({ value = initial, save }: { value?: Hours; save: (hours: Hours) => void }) {
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const holidays = String(data.get("holidays")).split(/[\s,]+/).filter(Boolean);
    save({
      revision: value.revision, weekdays: data.getAll("day").map(Number),
      holidays, minutes: Number(data.get("minutes")), away: String(data.get("away")),
      start: String(data.get("start")), end: String(data.get("end")),
    });
  }
  return (
    <form className="my-4 grid gap-3 border-t pt-4 text-sm" onSubmit={submit}>
      <h3 className="font-semibold">Expediente do setor · horário de Brasília</h3>
      <fieldset className="flex flex-wrap gap-3">
        <legend className="mb-2">Dias úteis</legend>
        {days.map((day, i) => <label key={day}>
          <input name="day" type="checkbox" defaultChecked={value.weekdays.includes(i)} value={i} /> {day}
        </label>)}
      </fieldset>
      <div className="flex flex-wrap gap-3">
        <label>Abertura<input className={input} name="start" type="time" required defaultValue={value.start} /></label>
        <label>Fechamento<input className={input} name="end" type="time" required defaultValue={value.end} /></label>
        <label>Minutos por atendimento
          <input className={input} name="minutes" type="number" min={1} max={480} required defaultValue={value.minutes} />
        </label>
      </div>
      <label>Feriados (AAAA-MM-DD, um por linha)
        <textarea className={input} name="holidays" defaultValue={value.holidays.slice().sort().join("\n")} />
      </label>
      <label>Texto fora do horário (somente prévia)
        <textarea className={input} name="away" maxLength={400} required defaultValue={value.away} />
      </label>
      <button className="rounded-lg bg-teal-800 p-2 text-white">Salvar expediente</button>
    </form>
  );
}
