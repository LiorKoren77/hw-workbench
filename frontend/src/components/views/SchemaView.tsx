import type { SoCSpec } from "../../types/workspace";

interface Props {
  schema: SoCSpec | null;
}

export function SchemaView({ schema }: Props) {
  if (!schema) {
    return <div className="muted">No spec/soc_spec.json found in workspace.</div>;
  }

  return (
    <div className="schema-view">
      <h3>SoC: {schema.name}</h3>
      <div className="schema-section">
        <strong>Clock Domains:</strong>{" "}
        {schema.clocks.map((c) => `${c.name} (${c.freq_mhz} MHz)`).join(" | ")}
      </div>
      <div className="schema-blocks">
        {schema.blocks.map((b) => (
          <div key={b.id} className="schema-card">
            <div>
              <strong>{b.id}</strong> <span className="muted">({b.type})</span>
            </div>
            <div className="muted">
              Role: {b.role} · Bus: {b.bus} · Clock: {b.clock}
            </div>
            {b.base_addr && (
              <div className="muted">
                Addr: {b.base_addr} ({b.size})
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}
