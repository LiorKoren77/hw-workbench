import type { SoCSpec } from "../../types/workspace";

export function SchemaView({ schema }: { schema: SoCSpec }) {
  return (
    <div className="schema-view">
      <h3>SoC: {schema.name}</h3>
      <div className="schema-section">
        <strong>Clock Domains:</strong>{" "}
        {schema.clocks.map((c) => `${c.name} (${c.freq_mhz} MHz)`).join(" | ")}
      </div>
      <div className="schema-blocks">
        {/* Not the id as key: a spec that is being changed can have one twice. */}
        {schema.blocks.map((b, i) => (
          <div key={i} className="schema-card">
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
