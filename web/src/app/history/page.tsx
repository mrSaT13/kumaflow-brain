"use client";

import useSWR from "swr";
import { Badge, Card, EmptyState, PageHeader, Section } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, fmtProgress, PHASE_LABELS, STATUS_LABELS, STATUS_TONE } from "@/lib/format";

export default function HistoryPage() {
  const { data } = useSWR("/api/scan/runs", () => api.listRuns(), { refreshInterval: 5000 });

  return (
    <>
      <PageHeader title="История" subtitle="Все запуски фоновых задач" />
      <Section title={`Всего задач: ${data?.runs.length ?? 0}`}>
        {(data?.runs ?? []).length === 0 ? (
          <EmptyState message="История пуста." />
        ) : (
          <div className="kuma-card overflow-hidden">
            <table className="kuma-table w-full">
              <thead>
                <tr>
                  <th>Фаза</th>
                  <th>Статус</th>
                  <th>Прогресс</th>
                  <th>Старт</th>
                  <th>Финиш</th>
                  <th>Ошибка</th>
                </tr>
              </thead>
              <tbody>
                {(data?.runs ?? []).map((r) => (
                  <tr key={r.id}>
                    <td className="font-medium">
                      {PHASE_LABELS[r.phase] ?? r.phase}
                      {(r.batches ?? 0) > 1 && (
                        <span className="ml-2 text-[11px] font-normal text-muted">
                          пачек: {r.batches}
                        </span>
                      )}
                    </td>
                    <td>
                      <Badge tone={STATUS_TONE[r.status]}>{STATUS_LABELS[r.status]}</Badge>
                    </td>
                    <td className="tabular-nums text-muted">
                      {fmtProgress(r.processed_items, r.total_items)}
                    </td>
                    <td className="text-xs text-muted">{fmtDate(r.started_at)}</td>
                    <td className="text-xs text-muted">{fmtDate(r.finished_at)}</td>
                    <td className="text-xs text-rose-600 max-w-[240px] truncate">{r.error ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>
    </>
  );
}
