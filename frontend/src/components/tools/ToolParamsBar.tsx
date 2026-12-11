import type { ParamsSchema } from "../../types/workbench";

interface Props {
  schema?: ParamsSchema;
  values: Record<string, string>;
  onChange: (key: string, value: string) => void;
}

export function ToolParamsBar({ schema, values, onChange }: Props) {
  const entries = Object.entries(schema?.properties ?? {});
  if (entries.length === 0) {
    return <div className="params-bar muted">This tool has no configurable parameters.</div>;
  }

  return (
    <div className="params-bar">
      {entries.map(([key, prop]) => {
        const placeholder =
          prop.type === "array"
            ? "comma-separated list"
            : prop.default !== undefined
              ? String(prop.default)
              : "";
        return (
          <label key={key} className="param-field" title={prop.description ?? ""}>
            <span>{key}</span>
            <input
              type="text"
              value={values[key] ?? ""}
              placeholder={placeholder}
              onChange={(e) => onChange(key, e.target.value)}
            />
          </label>
        );
      })}
    </div>
  );
}
