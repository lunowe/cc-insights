import { useMemo, useState } from "react"
import { format } from "date-fns"
import { Bar, BarChart, CartesianGrid, XAxis, YAxis } from "recharts"

import {
  ChartContainer,
  ChartTooltip,
  type ChartConfig,
} from "@/components/ui/chart"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import {
  formatCompact,
  formatCost,
  formatCostCompact,
  formatCount,
  formatDate,
  formatHours,
  formatPercent,
  formatSince,
  hostLabel,
} from "@/lib/format"
import type { Hosts, Meta } from "@/lib/types"

import { ChartFrame, type TableView } from "./chart-frame"
import { TipRow } from "./hover-tip"
import { OTHER_COLOR, PROJECT_SLOTS } from "./palette"
import { useMeasure } from "./use-measure"

const HOUR = 3_600_000

type Metric = "hours" | "cost"
type Bucket = { t: number; total: number } & Record<string, number>

const localDate = (date: string) => {
  const [y, m, d] = date.split("-").map(Number)
  return new Date(y, m - 1, d)
}

/** The Monday on or before a local day. */
const weekOf = (d: Date) =>
  new Date(d.getFullYear(), d.getMonth(), d.getDate() - ((d.getDay() + 6) % 7))

/**
 * One column per week from the first to the last, empty weeks included, so a
 * machine that went quiet or stopped syncing shows as a gap and not as a
 * shorter axis. Days would be a pixel wide over a year.
 */
function byWeek(days: Hosts["days"], metric: Metric): Bucket[] {
  if (days.length === 0) return []
  const buckets = new Map<number, Bucket>()
  const last = weekOf(localDate(days[days.length - 1].date)).getTime()
  for (
    let w = weekOf(localDate(days[0].date));
    w.getTime() <= last;
    w = new Date(w.getFullYear(), w.getMonth(), w.getDate() + 7)
  )
    buckets.set(w.getTime(), { t: w.getTime(), total: 0 })
  for (const d of days) {
    const b = buckets.get(weekOf(localDate(d.date)).getTime())
    if (b === undefined) continue
    const value = metric === "hours" ? d.activeMs / HOUR : d.cost
    b[d.hostId] = (b[d.hostId] ?? 0) + value
    b.total += value
  }
  return [...buckets.values()]
}

/**
 * The same work, split by the machine it ran on.
 *
 * A row per machine carries the totals, because with two or three machines
 * the numbers are the comparison. The columns beside them show when each one
 * was in use. Colour follows the machine through every filter: it is assigned
 * from the unfiltered roster, not from the rows in view.
 */
export function EnvironmentsChart({
  hosts,
  roster,
  costUnavailable,
}: {
  hosts: Hosts
  roster: Meta["hosts"]
  /** `DashboardData.eventFactsUnfiltered`: tokens and cost cannot be shown. */
  costUnavailable: boolean
}) {
  const [ref, width] = useMeasure<HTMLDivElement>()
  const [picked, setPicked] = useState<Metric>("hours")
  const metric = costUnavailable ? "hours" : picked
  const { currency } = hosts

  const known = useMemo(
    () =>
      new Map(
        roster.map((h, i) => [
          h.hostId,
          {
            ...h,
            color: i < PROJECT_SLOTS ? `var(--chart-${i + 1})` : OTHER_COLOR,
          },
        ]),
      ),
    [roster],
  )
  const colorOf = (id: string) => known.get(id)?.color ?? OTHER_COLOR

  const weeks = useMemo(() => byWeek(hosts.days, metric), [hosts.days, metric])
  const totalMs = hosts.hosts.reduce((n, h) => n + h.activeMs, 0)
  // Nothing priced is not the same as nothing spent.
  const priced = (h: (typeof hosts.hosts)[number]) =>
    !costUnavailable && (h.tokens === 0 || h.unpricedTokens < h.tokens)
  const priceOf = (h: (typeof hosts.hosts)[number]) =>
    priced(h) ? formatCost(h.cost, currency) : "—"
  const totalCost = hosts.hosts.reduce((n, h) => n + h.cost, 0)
  const show = (v: number) =>
    metric === "hours"
      ? `${formatHours(v * HOUR)} h`
      : formatCost(v, currency)

  // Stacked in roster order, so a machine keeps its place as well as its hue.
  const series = roster.filter((h) =>
    hosts.hosts.some(
      (x) => x.hostId === h.hostId && (metric === "hours" || priced(x)),
    ),
  )
  const config = Object.fromEntries(
    series.map((h) => [h.hostId, { label: h.hostname, color: colorOf(h.hostId) }]),
  ) satisfies ChartConfig

  const table: TableView = {
    columns: [
      { key: "name", label: "Environment" },
      { key: "hours", label: "Active", align: "right" },
      { key: "cost", label: "List price", align: "right" },
      { key: "tokens", label: "Tokens", align: "right" },
      { key: "unpriced", label: "Unpriced", align: "right" },
      { key: "sessions", label: "Sessions", align: "right" },
      { key: "threads", label: "Threads", align: "right" },
      { key: "first", label: "First activity", align: "right" },
      { key: "last", label: "Last activity", align: "right" },
    ],
    rows: hosts.hosts.map((h) => ({
      name: h.hostname,
      hours: `${formatHours(h.activeMs)} h`,
      cost: priceOf(h),
      tokens: costUnavailable ? "—" : formatCompact(h.tokens),
      unpriced: costUnavailable ? "—" : formatCompact(h.unpricedTokens),
      sessions: formatCount(h.sessions),
      threads: formatCount(h.threads),
      first: formatDate(h.firstTs),
      last: formatDate(h.lastTs),
    })),
    note: "List price at published API rates, not a bill. Unpriced tokens are unknown, not free.",
  }

  const tickEvery = Math.max(1, Math.ceil(weeks.length / (width < 480 ? 4 : 8)))

  return (
    <ChartFrame
      id="chart-environments"
      title="Usage by environment"
      description="Which machine the work ran on. Another machine is only as current as its last sync, so check its last activity before you compare."
      table={table}
      controls={
        costUnavailable ? null : (
          <ToggleGroup
            type="single"
            variant="outline"
            size="sm"
            value={metric}
            onValueChange={(v: string) => {
              if (v !== "") setPicked(v as Metric)
            }}
            aria-label="Weekly columns show"
          >
            <ToggleGroupItem value="hours" className="h-7 px-2 text-[0.6875rem]">
              Hours
            </ToggleGroupItem>
            <ToggleGroupItem value="cost" className="h-7 px-2 text-[0.6875rem]">
              List price
            </ToggleGroupItem>
          </ToggleGroup>
        )
      }
    >
      <div className="grid min-w-0 gap-x-8 gap-y-6 lg:grid-cols-[minmax(0,5fr)_minmax(0,6fr)]">
        <ul className="grid min-w-0 content-start divide-y">
          {hosts.hosts.map((h) => (
            <li key={h.hostId} className="grid gap-2 py-3 first:pt-0 last:pb-0">
              <div className="flex min-w-0 items-baseline gap-2">
                <span
                  aria-hidden
                  className="size-2.5 shrink-0 rounded-[2px]"
                  style={{ background: colorOf(h.hostId) }}
                />
                <span
                  className="truncate text-[0.875rem] font-medium"
                  title={h.hostname}
                >
                  {hostLabel(h.hostname)}
                </span>
                <span className="ml-auto shrink-0 text-[0.75rem] text-muted-foreground">
                  {known.get(h.hostId)?.isLocal ? "this machine" : null}
                  {known.get(h.hostId)?.isLocal ? " · " : null}
                  <span title={formatDate(h.lastTs)}>
                    last active {formatSince(h.lastTs)}
                  </span>
                </span>
              </div>
              <dl className="grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-4">
                <Figure
                  label="Active"
                  value={`${formatHours(h.activeMs)} h`}
                  sub={formatPercent(h.activeMs, totalMs)}
                />
                <Figure
                  label="List price"
                  value={priceOf(h)}
                  sub={priced(h) ? formatPercent(h.cost, totalCost) : null}
                />
                <Figure
                  label="Tokens"
                  value={costUnavailable ? "—" : formatCompact(h.tokens)}
                />
                <Figure label="Sessions" value={formatCount(h.sessions)} />
              </dl>
            </li>
          ))}
        </ul>

        <div ref={ref} className="min-w-0">
          <p className="mb-2 text-[0.6875rem] font-medium text-muted-foreground">
            {metric === "hours" ? "Active hours" : "List price"} per week
          </p>
          <ChartContainer config={config} className="aspect-auto h-44 w-full">
            <BarChart
              data={weeks}
              margin={{ top: 4, right: 8, left: 0, bottom: 0 }}
              barCategoryGap="18%"
            >
              <CartesianGrid vertical={false} stroke="var(--rule)" />
              <XAxis
                dataKey="t"
                tickLine={false}
                axisLine={false}
                interval={tickEvery - 1}
                tick={{ fontSize: 10 }}
                tickFormatter={(v: number) => format(v, "d MMM")}
                tickMargin={6}
              />
              <YAxis
                tickLine={false}
                axisLine={false}
                width={44}
                tick={{ fontSize: 10 }}
                tickFormatter={(v: number) =>
                  metric === "hours"
                    ? `${v} h`
                    : v === 0
                      ? "0"
                      : formatCostCompact(v, currency)
                }
              />
              <ChartTooltip
                cursor={{ fill: "var(--muted)", fillOpacity: 0.7 }}
                content={(p) => {
                  const week = p.payload?.[0]?.payload as Bucket | undefined
                  if (!p.active || week === undefined) return null
                  return (
                    <div className="grid min-w-48 gap-1 rounded-md border border-border/60 bg-popover px-2.5 py-2 text-[0.75rem] text-popover-foreground shadow-lg">
                      <p className="font-medium">
                        Week of {format(week.t, "d MMM yyyy")}
                      </p>
                      {series.map((h) => (
                        <TipRow
                          key={h.hostId}
                          swatch={colorOf(h.hostId)}
                          label={hostLabel(h.hostname)}
                          value={show(week[h.hostId] ?? 0)}
                        />
                      ))}
                      {series.length > 1 ? (
                        <TipRow label="Together" value={show(week.total)} />
                      ) : null}
                    </div>
                  )
                }}
              />
              {series.map((h) => (
                <Bar
                  key={h.hostId}
                  dataKey={h.hostId}
                  stackId="week"
                  fill={colorOf(h.hostId)}
                  stroke="var(--card)"
                  strokeWidth={1}
                  maxBarSize={24}
                  isAnimationActive={false}
                />
              ))}
            </BarChart>
          </ChartContainer>
        </div>
      </div>
    </ChartFrame>
  )
}

function Figure({
  label,
  value,
  sub,
}: {
  label: string
  value: string
  sub?: string | null
}) {
  return (
    <div className="min-w-0">
      <dt className="text-[0.6875rem] text-muted-foreground">{label}</dt>
      <dd className="num text-[0.9375rem] font-medium">
        {value}
        {sub ? (
          <span className="ml-1.5 text-[0.75rem] font-normal text-muted-foreground">
            {sub}
          </span>
        ) : null}
      </dd>
    </div>
  )
}
