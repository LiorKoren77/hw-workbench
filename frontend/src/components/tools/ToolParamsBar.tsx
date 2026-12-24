import type { ParamProperty, ParamsSchema } from "../../types/workbench";

interface Props {
  schema?: ParamsSchema;
  values: Record<string, string>;
  onChange: (key: string, value: string) => void;
}

function placeholderOf(prop: ParamProperty, required: boolean): string {
  const hints = [];
  if (required) hints.push("required");
  if (prop.type === "array") hints.push("comma-separated list");
  else if (prop.default != null) hints.push(String(prop.default));
  return hints.join(", ");
}

export function ToolParamsBar({ schema, values, onChange }: Props) {
  const entries = Object.entries(schema?.properties ?? {});
  if (entries.length === 0) {
    return <div className="params-bar muted">This tool has no configurable parameters.</div>;
  }

  return (
    <div className="params-bar">
      {entries.map(([key, prop]) => {
        const required = schema?.required?.includes(key) ?? false;
        const field = {
          value: values[key] ?? "",
          required,
          onChange: (e: { target: { value: string } }) => onChange(key, e.target.value),
        };
        return (
          <label key={key} className="param-field" title={prop.description ?? ""}>
            <span>{required ? `${key} *` : key}</span>
            {prop.enum ? (
              <select {...field}>
                <option value="">{prop.default != null ? `${prop.default} (default)` : "(choose)"}</option>
                {prop.enum.map((value) => (
                  <option key={value}>{value}</option>
                ))}
              </select>
            ) : (
              <input type="text" placeholder={placeholderOf(prop, required)} {...field} />
            )}
          </label>
        );
      })}
    </div>
  );
}
