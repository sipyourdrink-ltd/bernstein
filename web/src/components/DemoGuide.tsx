/** Links to existing demo evidence; does not perform checks. */
const EVIDENCE_STOPS = [
  { name: 'Tasks', href: '/ui/tasks', action: 'Inspect a task', observation: 'Open a row to inspect its state and available details. A missing plan or artifact stays missing.' },
  { name: 'Agents', href: '/ui/agents', action: 'Observe execution', observation: 'Compare agent and task states. The public demo runs mock agents; counters are not model-performance measurements.' },
  { name: 'Audit', href: '/ui/audit', action: 'Inspect audit events', observation: 'Read an event’s actor, action and resource. Open Verify chain for server status and entries checked. This is a server check, not an independently verified run receipt.' },
  { name: 'Review', href: '/dashboard/review-board', action: 'Inspect the review board', observation: 'Inspect the available changes and gate results. A mock note or a passing gate is not independent acceptance of real agent work.' },
] as const;

export function DemoGuide() {
  return (
    <details className="mt-1 border-t border-border-subtle text-[13px]">
      <summary className="min-h-11 cursor-pointer content-center rounded-sm py-2 font-medium text-foreground hover:text-primary focus-visible:ring-2 focus-visible:ring-ring">
        Explore run evidence
      </summary>
      <div className="max-h-[55dvh] overflow-auto overscroll-contain pb-3 pr-1">
        <p className="mb-3 max-w-3xl text-muted-foreground">Bernstein coordinates work and records what happened. Follow the public demo from a task to its evidence. No tests or approvals are performed by this guide.</p>
        <ol aria-label="From task to evidence" className="grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
          {EVIDENCE_STOPS.map((stop, index) => (
            <li key={stop.name} className="min-w-0 rounded-md border border-border bg-card px-3 pb-3">
              <a href={stop.href} className="flex min-h-11 items-center gap-2 rounded-sm font-medium text-foreground underline underline-offset-4 hover:text-primary focus-visible:ring-2 focus-visible:ring-ring">
                <span aria-hidden className="font-mono text-[11px] text-muted-foreground">{index + 1}</span>
                <span>{stop.name}: {stop.action}</span>
              </a>
              <p className="text-[12px] leading-relaxed text-muted-foreground">{stop.observation}</p>
            </li>
          ))}
        </ol>
        <p className="mt-3 max-w-3xl text-[12px] leading-relaxed text-muted-foreground">Public demo data: task transitions and audit events come from the mock run. Approvals and cost history are seeded examples. The board resets periodically; records may disappear. Nothing here measures production reliability.</p>
        <a href="https://github.com/sipyourdrink-ltd/bernstein#install-and-run" target="_blank" rel="noopener noreferrer" className="mt-1 inline-flex min-h-11 items-center rounded-sm font-medium text-foreground underline underline-offset-4 hover:text-primary focus-visible:ring-2 focus-visible:ring-ring">Run a local mock example and verify its receipt</a>
      </div>
    </details>
  );
}
